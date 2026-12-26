"""Côté machine : Lokkal prévient nokker.ai, SANS contenu (docs/LOKKAL-PHONE.md §1.2 point 5, contrat C4 ; règles de fond :
docs/NOTIFY-RULES.md).

`MachineNotify` observe le bus d'événements de la machine (`EventBus.observers`, comme la présence) et envoie
`POST /v1/gateway/notify {kind, thread_id, title|null, count?}` avec le jeton de machine :
- `turn.done` → `turn_done` (une « fin »), SEULEMENT si : le réglage `local.notify_turn_done` est vrai (défaut) ; le tour
  vient d'une origine humaine connue (`turn.done.origin_kind` dans `HUMAN_ORIGINS` : application web ou mobile, passerelle,
  Telegram, Slack, WhatsApp ; toute autre origine, ou absente : rien, le terminal, une sonde, un banc ou un automate ne
  sonnent jamais) ; il a duré PLUS de `local.notify_min_turn_s` (défaut 120 ; 0 = tout tour) et personne n'attendait la
  réponse (`duration_s`, `waited`) ; ni annulé ni refusé, ni fil de passage d'agent (il a `agent_done`) ;
- `agent.run` terminé → `agent_done` (`succeeded`, passage lancé à la main ou une fois, durée comme ci-dessus si connue,
  même interrupteur) ou `agent_failed` (`failed`, toujours), titre = nom de l'agent ;
- `approval.forwarded` → `awaiting_approval {thread_id, approval_id}`, APRÈS le dépôt réussi de la carte chez nokker.ai
  (une carte jamais déposée ne notifie pas : rien sur `approval.requested`). TOUJOURS envoyée : ni seuil, ni
  regroupement, ni interrupteur de fin.

Regroupement des fins : une fenêtre par machine et par genre (`local.notify_burst_window_s`, défaut 300 s ; 0 = pas de
regroupement). La première fin ouvre la fenêtre ; `local.notify_burst_delay_s` (défaut 30 s) plus tard UNE notification part
avec le nombre de fins vues entre-temps (`count`, titre du fil si une seule) ; les fins qui suivent dans la même fenêtre
sont comptées et NON annoncées (jamais plus d'une notification de fin par fenêtre et par machine) ; la fenêtre suivante
s'ouvre à la fin d'après. L'état tient en une entrée par genre : borné, et perdu au redémarrage (un regroupement en
attente à l'arrêt n'est jamais envoyé).

Règles :
- **Aucun extrait** : seulement le genre, l'id du fil et, sous la règle du miroir, un titre. Le titre n'est envoyé que
  si les fils de la machine sont en miroir (`mirrored()`), sinon `null`.
- **30 par minute au plus** (la limite de nokker.ai) : au-delà, la notification est abandonnée ici, jamais mise en
  file sans fin. Un 429 de nokker.ai suspend l'envoi jusqu'à `Retry-After`.
- L'envoi passe par un fil de fond borné (64 en attente) : le bus n'attend jamais le réseau. Machine non liée (pas de
  jeton) : rien.
- La présence de la personne dans l'application et son interrupteur de compte se décident CÔTÉ nokker.ai (réponse 200
  `{sent: false, reason}` : ce n'est pas une erreur).
"""
from __future__ import annotations

import logging
import queue
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

logger = logging.getLogger("nokker.local.notify")

RATE_MAX = 30
RATE_WINDOW_S = 60.0
TURN_DEBOUNCE_S = 60.0
DEFAULT_MIN_TURN_S = 120.0
DEFAULT_BURST_WINDOW_S = 300.0
DEFAULT_BURST_DELAY_S = 30.0
COUNT_MAX = 9999
# Origines HUMAINES (`turn.done.origin_kind`) dont la fin peut notifier : liste fermée ; tout le reste (`cli`, `acp`,
# `vscode`, `api`, `agent`, `goal`, `forge`, `subagent`, absent, inconnu) ne notifie PAS la fin.
HUMAN_ORIGINS = frozenset({"web", "pwa", "relay", "telegram", "slack", "whatsapp", "webchat", "voice"})
AGENT_RUN_TRIGGERS = frozenset({"manual", "once"})  # passage lancé par la personne ; `schedule` et `event` : automate
MAX_APPROVALS_SEEN = 500
QUEUE_MAX = 64
_DONE = {"succeeded": "agent_done", "failed": "agent_failed"}


@dataclass
class MachineNotify:
    base_url: str  # https://app.nokker.ai
    token: Callable[[], str | None]  # jeton de machine ; None ou vide : machine non liée, rien n'est envoyé
    title_of: Callable[[str], str | None] = field(default=lambda tid: None)  # titre d'un fil local
    agent_name: Callable[[str], str | None] = field(default=lambda aid: None)  # nom d'un agent local
    mirrored: Callable[[], bool] = field(default=lambda: False)  # règle du miroir : seule condition d'un titre
    is_agent_thread: Callable[[str], bool] = field(default=lambda tid: False)
    client: Any = None  # httpx.Client injectable (tests)
    min_turn_s: float = DEFAULT_MIN_TURN_S  # `local.notify_min_turn_s` : un tour notifié dure PLUS que ça ; 0 = tous
    notify_ends: bool = True  # `local.notify_turn_done` : interrupteur machine des fins de SESSION (turn_done)
    notify_agents: bool = True  # `local.notify_agent_done` : interrupteur machine des fins d'AGENT réussies (agent_done), séparé
    burst_window_s: float = DEFAULT_BURST_WINDOW_S  # `local.notify_burst_window_s` ; 0 = pas de regroupement
    burst_delay_s: float = DEFAULT_BURST_DELAY_S  # `local.notify_burst_delay_s` : attente avant l'envoi du regroupement
    sync: bool = False  # tests : envoi tout de suite, sans fil de fond
    clock: Callable[[], float] = time.monotonic
    _sent: deque = field(default_factory=deque, init=False, repr=False)
    _last_turn: dict[str, float] = field(default_factory=dict, init=False, repr=False)
    _approvals_seen: dict[str, None] = field(default_factory=dict, init=False, repr=False)
    _paused_until: float = field(default=0.0, init=False, repr=False)
    _bursts: dict[str, dict[str, Any]] = field(default_factory=dict, init=False, repr=False)  # par genre de fin
    _q: queue.Queue = field(default_factory=lambda: queue.Queue(maxsize=QUEUE_MAX), init=False, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _worker: threading.Thread | None = field(default=None, init=False, repr=False)

    # ── observateur du bus (hors de son verrou ; ne lève jamais) ──
    def observe(self, event_type: str, data: dict[str, Any]) -> None:
        from nokker.tenancy.context import INTERNAL_TENANT, tenant_scope

        try:
            with tenant_scope(data.get("_tenant") or INTERNAL_TENANT):  # titres lus dans le locataire de l'événement
                event = self._event(event_type, data)
            if event is not None:
                self._enqueue(event)
        except Exception:  # noqa: BLE001 — une notification ne casse jamais le bus
            logger.debug("notification : événement %s ignoré", event_type, exc_info=True)
        self.flush_due()  # un regroupement échu part (sans fil de fond : à chaque événement ; sinon aussi par le minuteur)

    def _event(self, event_type: str, data: dict[str, Any]) -> dict[str, Any] | None:
        if event_type == "turn.done":
            tid = str(data.get("thread_id") or "")
            if not tid or data.get("cancelled") or data.get("refused") or self.is_agent_thread(tid):
                return None
            if not self.notify_ends or data.get("origin_kind") not in HUMAN_ORIGINS:  # échec fermé : origine inconnue = rien
                return None
            if self.min_turn_s > 0:  # tour court ou attendu devant l'écran : pas de notification (et pas de débounce consommé)
                if data.get("waited") or _num(data.get("duration_s")) <= self.min_turn_s:
                    return None
            now = self.clock()
            with self._lock:
                if now - self._last_turn.get(tid, -1e18) < TURN_DEBOUNCE_S:
                    return None
                self._last_turn[tid] = now
                if len(self._last_turn) > 2000:  # mémoire bornée
                    for k in sorted(self._last_turn, key=self._last_turn.get)[:1000]:
                        del self._last_turn[k]
            return self._burst("turn_done", tid, lambda: self.title_of(tid), data)
        if event_type == "approval.forwarded":  # déposée chez nokker.ai : seul moment où le téléphone peut la décider
            tid = str(data.get("thread_id") or "")
            aid = str(data.get("approval_id") or "")
            if not tid or not aid:
                return None
            with self._lock:
                if aid in self._approvals_seen:
                    return None
                self._approvals_seen[aid] = None
                while len(self._approvals_seen) > MAX_APPROVALS_SEEN:
                    self._approvals_seen.pop(next(iter(self._approvals_seen)))
            return self._with_title({"kind": "awaiting_approval", "thread_id": tid, "approval_id": aid},
                                    lambda: self.title_of(tid))
        if event_type == "agent.run":
            run = data.get("run") or {}
            kind = _DONE.get(str(run.get("status") or ""))
            tid = str(run.get("thread_id") or "")
            if kind is None or not tid:
                return None
            aid = str(data.get("agent_id") or run.get("agent_id") or "")
            if kind == "agent_done":  # une fin : mêmes règles que la fin de session, l'origine étant l'agent
                if not self.notify_agents or run.get("trigger") not in AGENT_RUN_TRIGGERS:
                    return None
                if self.min_turn_s > 0:
                    took = _run_seconds(run)
                    if took is not None and took <= self.min_turn_s:
                        return None
                return self._burst("agent_done", tid, lambda: self.agent_name(aid), data)
            return self._with_title({"kind": kind, "thread_id": tid}, lambda: self.agent_name(aid))
        return None

    # ── regroupement des fins ──
    def _burst(self, kind: str, tid: str, title: Callable[[], str | None], data: dict[str, Any]) -> dict[str, Any] | None:
        """Compte une fin. Sans regroupement (`burst_window_s` ≤ 0) : l'événement tout de suite. Sinon None : la fin est
        comptée dans la fenêtre du genre, la notification partira par `flush_due`."""
        if self.burst_window_s <= 0:
            return self._with_title({"kind": kind, "thread_id": tid}, title)
        now = self.clock()
        with self._lock:
            b = self._bursts.get(kind)
            if b is None or now - b["start"] >= self.burst_window_s:  # fenêtre échue : celle-ci en ouvre une autre
                self._bursts[kind] = {"start": now, "due": now + max(self.burst_delay_s, 0.0), "count": 1, "tid": tid,
                                      "title": title, "sent": False, "tenant": data.get("_tenant")}
                arm = True
            else:
                b["count"] = min(b["count"] + 1, COUNT_MAX)  # compté, jamais annoncé de nouveau
                b["tid"] = tid
                arm = False
        if arm and not self.sync and self.burst_delay_s > 0:
            timer = threading.Timer(self.burst_delay_s + 0.05, self.flush_due)
            timer.daemon = True
            timer.start()
        return None

    def flush_due(self) -> int:
        """Envoie les regroupements échus (une notification par genre, jamais deux dans la même fenêtre) ; rend leur nombre.
        Ne lève jamais."""
        from nokker.tenancy.context import INTERNAL_TENANT, tenant_scope

        now = self.clock()
        due: list[tuple[str, dict[str, Any]]] = []
        with self._lock:
            for kind, b in self._bursts.items():
                if not b["sent"] and now >= b["due"]:
                    b["sent"] = True
                    due.append((kind, dict(b)))
        sent = 0
        for kind, b in due:
            try:
                event: dict[str, Any] = {"kind": kind, "thread_id": b["tid"]}
                if b["count"] > 1:
                    event["title"] = None
                    event["count"] = b["count"]
                else:
                    with tenant_scope(b["tenant"] or INTERNAL_TENANT):
                        self._with_title(event, b["title"])
                self._enqueue(event)
                sent += 1
            except Exception:  # noqa: BLE001
                logger.debug("notification : regroupement %s ignoré", kind, exc_info=True)
        return sent

    def _with_title(self, event: dict[str, Any], title: Callable[[], str | None]) -> dict[str, Any]:
        t = None
        if self.mirrored():
            try:
                t = title()
            except Exception:  # noqa: BLE001
                t = None
        event["title"] = " ".join(str(t).split())[:80] or None if t else None
        return event

    # ── envoi ──
    def _enqueue(self, event: dict[str, Any]) -> None:
        if self.sync:
            self.send(event)
            return
        try:
            self._q.put_nowait(event)
        except queue.Full:
            logger.debug("notification abandonnée : file pleine")
            return
        with self._lock:
            if self._worker is None or not self._worker.is_alive():
                self._worker = threading.Thread(target=self._drain, name="nokker-notify", daemon=True)
                self._worker.start()

    def _drain(self) -> None:
        while True:
            try:
                event = self._q.get(timeout=30)
            except queue.Empty:
                return
            self.send(event)

    def _allowed(self) -> bool:
        now = self.clock()
        with self._lock:
            if now < self._paused_until:
                return False
            while self._sent and now - self._sent[0] > RATE_WINDOW_S:
                self._sent.popleft()
            if len(self._sent) >= RATE_MAX:
                return False
            self._sent.append(now)
            return True

    def send(self, event: dict[str, Any]) -> bool:
        """Un envoi ; True si nokker.ai l'a accepté (202). Jamais d'exception."""
        try:
            token = self.token()
        except Exception:  # noqa: BLE001
            token = None
        if not token or not self._allowed():
            return False
        if self.client is None:
            self.client = httpx.Client(timeout=10.0)
        try:
            r = self.client.post(self.base_url.rstrip("/") + "/v1/gateway/notify", json=event,
                                 headers={"Authorization": f"Bearer {token}"})
        except httpx.HTTPError as e:
            logger.debug("notification non remise (%s)", type(e).__name__)
            return False
        if r.status_code == 429:
            try:
                wait = float(r.headers.get("Retry-After") or RATE_WINDOW_S)
            except ValueError:
                wait = RATE_WINDOW_S
            with self._lock:
                self._paused_until = self.clock() + min(max(wait, 1.0), 3600.0)
        return r.status_code == 202


def parse_min_turn_s(value: Any) -> tuple[float, str | None]:
    """`local.notify_min_turn_s` : (secondes, avertissement ou None). Absent : 120. 0 : tout tour notifie (ancien
    comportement). Non numérique, booléen ou négatif : 120 + avertissement."""
    if value is None:
        return DEFAULT_MIN_TURN_S, None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or value < 0 \
            or value == float("inf"):
        return DEFAULT_MIN_TURN_S, f"local.notify_min_turn_s invalide ({value!r}) : défaut {int(DEFAULT_MIN_TURN_S)} s"
    return float(value), None


def parse_burst_s(value: Any, default: float, name: str) -> tuple[float, str | None]:
    """`local.notify_burst_window_s` / `local.notify_burst_delay_s` : (secondes, avertissement ou None). Absent : `default`.
    0 est permis (pas de regroupement / pas d'attente). Non numérique, booléen, négatif ou infini : `default` + avertissement."""
    if value is None:
        return default, None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or value < 0 \
            or value == float("inf"):
        return default, f"local.{name} invalide ({value!r}) : défaut {int(default)} s"
    return float(value), None


def parse_notify_turn_done(value: Any) -> tuple[bool, str | None]:
    """`local.notify_turn_done` : (booléen, avertissement ou None). Absent : vrai. Autre chose qu'un booléen : vrai + avertissement."""
    if value is None:
        return True, None
    if isinstance(value, bool):
        return value, None
    return True, f"local.notify_turn_done invalide ({value!r}) : défaut true"


def parse_notify_agent_done(value: Any) -> tuple[bool, str | None]:
    """`local.notify_agent_done` : (booléen, avertissement ou None). Absent : vrai. Autre chose qu'un booléen : vrai + avertissement.
    Réglage SÉPARÉ de `notify_turn_done` : couper les fins de session ne coupe plus la fin d'un agent réussie."""
    if value is None:
        return True, None
    if isinstance(value, bool):
        return value, None
    return True, f"local.notify_agent_done invalide ({value!r}) : défaut true"


def _run_seconds(run: dict[str, Any]) -> float | None:
    from datetime import datetime

    try:
        a, b = datetime.fromisoformat(str(run["started_at"])), datetime.fromisoformat(str(run["ended_at"]))
        return max(0.0, (b - a).total_seconds())
    except (KeyError, TypeError, ValueError):
        return None


def _num(v: Any) -> float:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0.0


__all__ = ["MachineNotify", "RATE_MAX", "TURN_DEBOUNCE_S", "DEFAULT_MIN_TURN_S", "DEFAULT_BURST_WINDOW_S",
           "DEFAULT_BURST_DELAY_S", "HUMAN_ORIGINS", "parse_min_turn_s", "parse_burst_s", "parse_notify_turn_done", "parse_notify_agent_done"]
