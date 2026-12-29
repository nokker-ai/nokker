"""`BubbleHub` — orchestration des fils et des bulles (docs/BUBBLES.md §1-§4, §6).

Un seul endroit pour :
  - les DROITS (membre du fil = lecture + écriture ; `shared_with.members` ou membre d'un fil de
    `shared_with.threads` = lecture seule ; bulle `notify` sans fil = ses destinataires) ;
  - le transfert Déplacer/Copier et l'injection de contexte au prochain tour du fil d'arrivée ;
  - les sessions qui se parlent (`send_message`, `ask` en tâche de fond, bulle `notify` fermée à la première
    action ou au bout de `notify_ttl_s`) ;
  - les événements `/v1/events` (`turn.*`, `tool.*`, `thread.updated`, `bubble.*`, `session.message`),
    chacun avec son AUDIENCE (`_audience` : utilisateurs qui ont le droit de le recevoir ; le serveur
    filtre et retire ce champ avant l'envoi) ;
  - l'observateur du noyau (`core.ports.TurnObserver`) : contexte reçu, événements du tour, producteurs.

Les routes HTTP (`nokker/api/server.py`) et les outils du modèle (`nokker/bubbles/tools.py`) appellent les
mêmes méthodes : une règle de droit ne peut pas diverger entre les deux chemins."""
from __future__ import annotations

import contextvars
import json
import logging
import re
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from nokker.agents.hub import AgentsHub
from nokker.agents.types import AgentError, agent_to_json
from nokker.bubbles.base import BaseBubbles
from nokker.bubbles.context import render_for_context, render_sent, render_session_message
from nokker.bubbles.producers import Producers
from nokker.bubbles.types import (
    KINDS, MODES, Bubble, BubbleError, BubbleForbidden, BubbleNotFound, bubble_to_json,
)
from nokker.core import person_texts as ptx
from nokker.core.internal_tiers import FailureLimiter, is_failure_event
from nokker.core.loop import failure_person_text
from nokker.core.ports import ToolSpec, call_effect
from nokker.ledger.turn_cost import is_subagent_thread
from nokker.core.turn import Decision, Gate, ToolCall, ToolResult, Turn, TurnInput
from nokker.core.turn_lock import TurnLock, TurnLocks
from nokker.ledger.prices import load as load_prices
from nokker.ledger.turn_cost import root_thread, row_from_call, turn_cost
from nokker.tenancy.context import (
    INTERNAL_TENANT, current_tenant_or_none, scoped_thread_id, tenant_of_thread, tenant_scope,
)
from nokker.threads.base import BaseThreads, new_thread_id, provisional_title
from nokker.threads.types import (FIRST_STEPS_KIND, Thread, ThreadError, ThreadForbidden, ThreadNotFound, ThreadPinned,
                                  TierUnavailable, thread_to_json)

logger = logging.getLogger("nokker.bubbles.hub")

NOTIFY_TTL_S = 600.0
# Bulles que seul le noyau pose (un client reçoit 400 s'il essaie) : notifications, épisodes, pages, relais, plan (X18).
# `pack_agents` (pack retiré, ses agents créés : désarmer / supprimer / garder) : ses actions touchent des agents.
KERNEL_KINDS = frozenset({"notify", "episode", "artifact", "handoff", "plan_split", "brief", "pack_agents", "home",
                          "home_watch", "cast", "pointer", "approval", "screen", "browser", "task"})
SESSION_CHANNEL = "session"
# Titre provisoire d'un fil de session de code, posé à l'ouverture (nokker/code_sessions/service.py) ; remplacé par le PREMIER message.
SESSION_TITLE_PLACEHOLDER = "session de code"
ARGS_PREVIEW_CHARS = 200
STARTED_MESSAGE_BYTES = 16 * 1024  # `turn.started.user_message` : borne en octets UTF-8 (au-delà : `truncated: true`)
TOOL_ARG_CHARS = 2000  # une valeur d'argument dans tool.call (§7.4.2), caviardée puis bornée
TOOL_PREVIEW_CHARS = 1200  # début du résultat dans tool.result


def _spawn_thread(fn: Callable[[], None]) -> None:
    # Le contexte (locataire courant, docs/TENANCY.md §2) suit la tâche de fond : tour `ask`, aperçu de `bubble_show`.
    ctx = contextvars.copy_context()
    threading.Thread(target=ctx.run, args=(fn,), daemon=True, name="nokker-session-ask").start()


def _tenant_ok(thread_id: str | None) -> bool:
    """Le fil appartient-il au locataire courant ? Hors de tout `tenant_scope` (tests du hub seul) : pas de filtre,
    la frontière est ailleurs. Un objet d'un autre locataire est traité comme inexistant (404, jamais 403)."""
    tid = current_tenant_or_none()
    return tid is None or (bool(thread_id) and tenant_of_thread(str(thread_id)) == tid)


def bubble_tenant(b: Bubble) -> str:
    """Locataire d'une bulle : celui de son fil ; une `notify` sans fil, celui du fil destinataire."""
    tid = b.thread_id or (b.state or {}).get("to_thread") or (b.state or {}).get("from_thread")
    return tenant_of_thread(str(tid)) if tid else INTERNAL_TENANT


SEARCH_MERGED_MAX = 15


def _merge_search(old: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    """Fusionne une 2e recherche du même tour : requêtes listées, résultats dédoublonnés par URL (aperçus déjà
    posés conservés), moteurs unis, durée cumulée."""
    state = dict(old)
    queries = list(old.get("queries") or [old.get("query")])
    if new.get("query") and new["query"] not in queries:
        queries.append(new["query"])
    state["queries"] = [q for q in queries if q]
    seen = {r.get("url") for r in old.get("results") or []}
    results = list(old.get("results") or [])
    for r in new.get("results") or []:
        if r.get("url") not in seen:
            results.append(r)
            seen.add(r.get("url"))
    state["results"] = results[:SEARCH_MERGED_MAX]
    state["engines"] = sorted(set(old.get("engines") or []) | set(new.get("engines") or []))
    if old.get("took_ms") is not None or new.get("took_ms") is not None:
        state["took_ms"] = (old.get("took_ms") or 0) + (new.get("took_ms") or 0)
    return state


def _scrub_deep(value: Any, scrub: Callable[[str], str]) -> Any:
    """Caviarde chaque chaîne d'une structure JSON (clés comprises) sans en casser la forme."""
    if isinstance(value, str):
        return scrub(value)
    if isinstance(value, dict):
        return {scrub(str(k)): _scrub_deep(v, scrub) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub_deep(v, scrub) for v in value]
    return value


def _turn_id(turn: Turn) -> str:
    return f"{turn.thread_id}:{turn.index}"


# Identifiant que nokker.ai donne à une machine liée (`nokker/cloud/link.py`) ; seul ce format entre dans l'état d'une bulle.
_MACHINE_ID = re.compile(r"^mc_[0-9a-f]{16}$")


def _keep_machine(state: dict[str, Any] | None) -> dict[str, Any]:
    """`machine_id` d'une bulle `approval` : conservé quand un état est RECONSTRUIT (révocation, relecteur automatique)."""
    mid = (state or {}).get("machine_id")
    return {"machine_id": mid} if isinstance(mid, str) and _MACHINE_ID.match(mid) else {}


def _known_rule_label(rule: str | None) -> str | None:
    """Libellé de `rule` s'il en existe un (`rule_label` rend la règle elle-même en repli : alors rien)."""
    from nokker.approvals.rule_labels import rule_label

    if not rule:
        return None
    label = rule_label(rule)
    return label if label and label != rule else None


class _BusStream:
    """Morceaux d'un tour sur `/v1/events` : `turn.chunk {thread_id, turn_id, seq, call_index, text}` (ou `{reset: true}` : le texte
    des morceaux de cet appel n'est pas la réponse), et `turn.thinking {thread_id, turn_id, call_index, state}` (`start` au premier morceau de
    réflexion de l'amont, `end` au premier morceau visible ou à la fin de l'appel) : JAMAIS un texte, ni la réflexion. `seq` croît de 1 par
    événement `turn.chunk` du tour (rejeu sans doublon). `turn.delta` reste la réponse qui fait foi. Même audience que `turn.delta`."""

    def __init__(self, hub: BubbleHub, turn: Turn) -> None:
        self._hub, self._tid, self._thread = hub, _turn_id(turn), turn.thread_id
        self._seq = 0
        self.call_index = 0  # rang de l'appel modèle en cours (posé par le noyau)
        self._lock = threading.Lock()

    def _emit(self, kind: str, data: dict[str, Any]) -> None:
        self._hub._emit(kind, {"thread_id": self._thread, "turn_id": self._tid, **data}, self._hub.thread_audience(self._thread))

    def thinking(self, state: str, call_index: int) -> None:
        """`start` / `end`, jamais de texte : le noyau (`_CallStream`) décide quand."""
        if state in ("start", "end"):
            self._emit("turn.thinking", {"call_index": int(call_index), "state": state})

    def delta(self, text: str) -> None:
        if not text:
            return
        with self._lock:
            self._seq += 1
            seq, call = self._seq, self.call_index
        self._emit("turn.chunk", {"seq": seq, "call_index": call, "text": self._hub._scrub(text)})

    def reset(self) -> None:
        with self._lock:
            self._seq += 1
            seq, call = self._seq, self.call_index
        self._emit("turn.chunk", {"seq": seq, "call_index": call, "reset": True})


@dataclass
class BubbleHub:
    threads: BaseThreads
    bubbles: BaseBubbles
    publish: Callable[[str, dict], Any] | None = None  # EventBus.publish
    scrub: Callable[[str], str] | None = None  # DeterministicInvariants.scrub_output
    known_users: frozenset[str] = frozenset()
    # Multi-locataire : locataire d'un compte `us_…` (`nokker.tenancy.resolve.account_tenant_fn`, posé par `serve`).
    # Chez un testeur, seuls les comptes de SON locataire sont des membres ou destinataires possibles.
    user_tenant: Callable[[str | None], str | None] | None = None
    producers: Producers = field(default_factory=Producers)
    kernel: Any = None  # posé après construction du noyau (dépendance circulaire : outils ↔ hub)
    # Fil « connu » sans ligne au hub (session de code ouverte, tour rangé) : `(fil, appelant) -> bool`, posé par
    # `serve` ; vrai seulement pour le propriétaire local. Sert aux seules LECTURES (`read_thread`) ; `None` = seules les lignes du hub existent.
    session_known: Callable[[str, str | None], bool] | None = None
    # Crew minimal (docs/BUBBLES.md §9.4) : posé après construction (même raison que `kernel` ci-dessus,
    # `nokker/api/server.py::serve`) — `None` = activation d'un `agent_draft` refusée (400).
    agents_hub: AgentsHub | None = None
    # Never clear (docs/NEVER-CLEAR.md §3) : `nokker.context.manager.ContextManager` ; posé par `build_kernel`.
    # `None` = les bulles `episode` ne sont pas créées et leur transfert ne copie pas de transcription.
    context_manager: Any = None
    # Drapeau `approval_bubbles` (posé par `serve`) : bulle `approval` de chaque carte qui revient aux humains, et
    # bulles `approval` réservées au noyau (ni créées par un client, ni modifiées par le modèle).
    approval_bubbles: bool = False
    # Relecture d'une carte par son id (`Approvals.get`, posée par `serve` avec le drapeau) : une bulle `approval` restée
    # `working` alors que sa carte n'attend plus (expiration que personne n'a lue, mise à jour de bulle perdue) est
    # recalée à la lecture des bulles du fil. `None` = pas de recalage.
    card_lookup: Callable[[str], Any] | None = None
    spawn: Callable[[Callable[[], None]], None] = _spawn_thread
    # Événements d'échec d'un palier interne (`<module>.failed`, `home.judge_failed`) : au plus un par minute, par module et
    # par raison ; les répétitions supprimées sont comptées dans le suivant (`repeats`). Horloge injectable.
    failure_limiter: FailureLimiter = field(default_factory=FailureLimiter)
    # Titre automatique du fil après son premier tour (`nokker/threads/autotitle.py::AutoTitler`, posé par `build_kernel`) ; None = jamais.
    autotitle: Any = None
    notify_ttl_s: float = NOTIFY_TTL_S
    clock: Callable[[], float] = time.time
    _locks: TurnLocks = field(default_factory=TurnLocks)  # sans noyau branché seulement (sinon ceux du noyau)
    _tool_t0: dict[tuple[str, str], float] = field(default_factory=dict)
    # Une seule bulle `search` par tour (canari 18.10 : 3 web_search d'un même tour = 3 bulles violettes) :
    # les recherches suivantes du tour fusionnent leurs résultats dans la première.
    _turn_search: dict[str, str] = field(default_factory=dict)
    _turn_bus: dict[str, _BusStream] = field(default_factory=dict)  # puits `turn.chunk` du tour en cours (un par tour)
    # Bulles `artifact` touchées pendant le tour : `working` pendant le tour, `done` à `turn_done` (§10.2).
    _turn_artifacts: dict[str, set[str]] = field(default_factory=dict)
    # Début de chaque tour en cours (horloge du hub) et nombre de requêtes qui ATTENDENT la réponse d'un fil
    # (`/v1/chat/completions`, synchrone ou flux SSE) : `turn.done.duration_s` et `turn.done.waited`.
    _turn_t0: dict[str, float] = field(default_factory=dict)
    _waiting: dict[str, int] = field(default_factory=dict)
    # Palier par fil (docs/THREAD-TIER.md), posés par `serve` : `tier_available(fil) -> ['ship', 'deep']` (servis ET autorisés pour
    # l'appelant) et `tier_view(fil) -> {tier_available, tier_effective, model_name}` ajoutés à `thread_json`.
    tier_available: Callable[[Thread], list[str]] | None = None
    tier_view: Callable[[Thread], dict[str, Any]] | None = None
    pages: Any = None  # nokker.pages.store.PageStore du noyau local (None ailleurs)
    # Relais web → Lokkal (X21, docs/LOKKAL.md §7.16) : nokker.cloud.handoff.HandoffService de nokker.ai (None ailleurs)
    handoffs: Any = None
    # Plan (X18, docs/LOKKAL.md §7.18) : nokker.plan.service.Plan (bulles `plan_split` : accepter / refuser) ; None ailleurs
    plan: Any = None
    # Écrans du foyer (docs/SCREEN-CAST.md, drapeau `local.cast.enabled`) : nokker.cast.service.CastService ; None ailleurs
    cast: Any = None
    # Écrans du mur (docs/SCREENS.md, lot V7, `ambient.screens.enabled`) : nokker.screens.service.ScreenService
    screens: Any = None
    # Mode « montre-moi » (docs/SHOW-ME.md, drapeau `show_me`) : nokker.showme.tool.ShowMeSource ; None = éteint, aucune
    # bulle `pointer`
    show_me: Any = None
    # Bureau, mode session (B2, docs/DESKTOP.md §12) : nokker.desktop.steps.DesktopSteps ; ses pas ouvrent une bulle
    # `pointer` à cible `desktop`, dont les réponses (Vas-y, moi-même, Arrête) vont au service, jamais en tour du modèle.
    desktop_steps: Any = None
    # Écriture en direct (X22, §10.7) : (fil, call_id) → bulles `artifact` passées « en cours d'écriture » par cet appel.
    _live_writes: dict[tuple[str, str], set[str]] = field(default_factory=dict)
    _live_guard: threading.Lock = field(default_factory=threading.Lock)
    # Coût par tour (X2, docs/LOKKAL.md §7.8) : grille de prix de `turn.cost` ; None = celle du ledger du noyau, sinon
    # la grille versionnée. Les appels des sous-agents d'un fil s'accumulent ici jusqu'à la fin du tour qui les a lancés.
    prices: Any = None
    _subagent_calls: dict[str, list] = field(default_factory=dict)  # fil de session -> [UsageRow]
    _cost_guard: threading.Lock = field(default_factory=threading.Lock)

    # ─────────────────────────────── utilitaires ───────────────────────────────

    def thread_lock(self, thread_id: str) -> TurnLock:
        """Un tour à la fois par fil, dans l'ordre d'arrivée (le store attribue l'index du tour au début du tour) : le
        verrou du NOYAU (`Kernel.turn_locks`), le même que prend `run_turn`, docs/LOKKAL.md §7.4.9."""
        locks = getattr(self.kernel, "turn_locks", None) if self.kernel is not None else None
        return (locks if isinstance(locks, TurnLocks) else self._locks).get(thread_id)

    def _scrub(self, text: str) -> str:
        return self.scrub(text) if self.scrub is not None else text

    def _emit(self, event_type: str, data: dict[str, Any], audience: set[str]) -> None:
        if self.publish is None:
            return
        payload = dict(data)
        payload["_audience"] = sorted(a for a in audience if a)
        try:
            self.publish(event_type, payload)
        except Exception:  # noqa: BLE001
            logger.exception("publication de %s impossible", event_type)

    def host_event(self, event_type: str, data: dict[str, Any], thread_id: str | None = None) -> None:
        """Événement hôte d'un palier interne (`<module>.failed {reason}`, `home.judge_failed`) : `thread_id` posé = les
        membres du fil ; sinon tout abonné du locataire (aucun filtre de membre). Les champs sont rendus tels quels :
        l'appelant n'y met jamais d'adresse, de jeton ni de message brut. Un événement d'échec est limité (`failure_limiter`)."""
        if is_failure_event(event_type):
            ok, repeats = self.failure_limiter.allow(event_type, str(data.get("reason", "")))
            if not ok:
                return
            if repeats:
                data = {**data, "repeats": repeats}
        if thread_id:
            self._emit(event_type, {"thread_id": thread_id, **data}, self.thread_audience(thread_id))
        elif self.publish is not None:
            try:
                self.publish(event_type, dict(data))
            except Exception:  # noqa: BLE001
                logger.exception("publication de %s impossible", event_type)

    def thread_audience(self, thread_id: str | None) -> set[str]:
        if not thread_id:
            return set()
        t = self.threads.get(thread_id)
        return t.audience() if t is not None else set()

    def bubble_audience(self, b: Bubble) -> set[str]:
        out = self.thread_audience(b.thread_id) | set(b.shared_members)
        for tid in b.shared_threads:
            out |= self.thread_audience(tid)
        return out

    def _bubble_count(self, thread_id: str) -> int:
        return len(self.bubbles.list_thread(thread_id))

    def thread_json(self, t: Thread) -> dict[str, Any]:
        out = thread_to_json(t, self._bubble_count(t.id))
        if self.tier_view is not None and out.get("kind") != "subagent":  # palier par fil (docs/THREAD-TIER.md)
            try:
                out.update(self.tier_view(t))
            except Exception:  # noqa: BLE001 — l'affichage du palier ne casse jamais la lecture d'un fil
                logger.warning("palier du fil illisible", exc_info=True)
        return out

    def set_thread_tier(self, thread_id: str, user: str | None, choice: str | None) -> Thread:
        """Palier choisi pour le fil (None = Auto) : PROPRIÉTAIRE seulement, pas pour un fil sans propriétaire, de sous-agent
        ni de passage d'agent. Un palier non servi ou non autorisé pour l'appelant : `TierUnavailable` (409). Émet `thread.tier`."""
        from nokker.route import thread_tier

        t = self.require_member(thread_id, user)
        if t.owner is None or user != t.owner:
            raise ThreadForbidden("seul le propriétaire choisit le palier du fil")
        if not thread_tier.eligible_thread(thread_id, t.origin):
            raise ThreadError("pas de choix de palier pour ce fil (sous-agent ou passage d'agent)")
        have = self.tier_available(t) if self.tier_available is not None else list(thread_tier.FORCEABLE)
        if choice is not None and choice not in have:
            raise TierUnavailable(f"palier {choice} non disponible", have)
        t = self.threads.set_tier(thread_id, choice)
        self._emit("thread.tier", {"thread_id": thread_id, "tier_choice": thread_tier.choice_label(choice),
                                   "tier_available": have}, t.audience())
        return t

    def _emit_thread(self, t: Thread) -> None:
        self._emit("thread.updated", {"thread": self.thread_json(t)}, t.audience())

    def _emit_bubble(self, event_type: str, b: Bubble, extra_audience: set[str] | None = None) -> None:
        self._emit(event_type, {"bubble": bubble_to_json(b)}, self.bubble_audience(b) | (extra_audience or set()))

    # ─────────────────────────────── droits ───────────────────────────────

    def is_known_user(self, user: str) -> bool:
        """Membre ou destinataire possible dans le locataire courant : jamais un utilisateur d'un autre locataire."""
        tid = current_tenant_or_none()
        if tid is None or tid == INTERNAL_TENANT:
            return user in self.known_users and not user.startswith("us_")
        return user.startswith("us_") and self.user_tenant is not None and self.user_tenant(user) == tid

    def require_member(self, thread_id: str, user: str | None) -> Thread:
        t = self.threads.get(thread_id) if _tenant_ok(thread_id) else None
        if t is None:
            raise ThreadNotFound(thread_id)
        if not t.is_member(user):
            raise ThreadForbidden(thread_id)
        return t

    def read_thread(self, thread_id: str, user: str | None, *, owner_scope: bool = False) -> Thread:
        """Fil à LIRE : celui du hub (membres seulement, comme `require_member`) ; à défaut, un fil connu du noyau local
        (session de code ouverte ou tour rangé) mais sans ligne au hub, rendu VIDE et propriétaire inconnu : transitoire,
        jamais créé ni écrit. Réservé à l'appelant de portée `owner` (`owner_scope`, posé par le serveur d'après le jeton :
        `present`, `kiosk` ou toute autre portée sont refusés), au locataire interne ET à l'appelant que `session_known` admet (le propriétaire
        local) ; tout autre cas, fil d'un autre locataire ou autre appelant compris, lève le même `ThreadNotFound`
        qu'un fil inconnu."""
        t = self.threads.get(thread_id) if _tenant_ok(thread_id) else None
        if t is not None:
            if not t.is_member(user):
                raise ThreadForbidden(thread_id)
            return t
        if (owner_scope and self.session_known is not None and _tenant_ok(thread_id)
                and tenant_of_thread(str(thread_id)) == INTERNAL_TENANT and self.session_known(thread_id, user)):
            return Thread(id=thread_id)
        raise ThreadNotFound(thread_id)

    def can_write_bubble(self, user: str | None, b: Bubble) -> bool:
        if b.thread_id is None:  # notify sans fil : ses destinataires seulement
            return bool(user) and user in b.shared_members
        t = self.threads.get(b.thread_id)
        return t is not None and t.is_member(user)

    def can_read_bubble(self, user: str | None, b: Bubble) -> bool:
        if not user:
            return False
        tid = current_tenant_or_none()
        if tid is not None and bubble_tenant(b) != tid:
            return False
        if self.can_write_bubble(user, b) or user in b.shared_members:
            return True
        return any(user in self.thread_audience(tid) for tid in b.shared_threads)

    def _readable(self, bubble_id: str, user: str | None) -> Bubble:
        self.sweep_expired()
        b = self.bubbles.require(bubble_id)
        if not self.can_read_bubble(user, b):
            raise BubbleNotFound(bubble_id)  # ne révèle pas l'existence d'une bulle illisible
        return b

    def _writable(self, bubble_id: str, user: str | None) -> Bubble:
        b = self._readable(bubble_id, user)
        if not self.can_write_bubble(user, b):
            raise BubbleForbidden("lecture seule : bulle partagée")
        return b

    # ─────────────────────────────── fils ───────────────────────────────

    def list_threads(self, user: str | None) -> list[Thread]:
        return [t for t in self.threads.list_for(user) if _tenant_ok(t.id)]

    def create_thread(self, title: str, user: str | None, origin: dict | None = None) -> Thread:
        if not user:
            raise ThreadError("identité requise")
        tid = current_tenant_or_none()
        t = self.threads.create(title, user, thread_id=scoped_thread_id(tid, new_thread_id()) if tid else None,
                                origin=origin, lang=self.account_lang_of(user))
        self._emit_thread(t)
        return t

    def account_lang_of(self, user: str | None) -> str | None:
        """Langue du COMPTE de `user` (fr/en/de/it) quand elle est connue, sinon None : sert au titre provisoire d'un fil sans nom."""
        fn = getattr(self.kernel, "account_lang", None) if self.kernel is not None else None
        if fn is None or not user:
            return None
        try:
            return fn(user) or None
        except Exception:  # noqa: BLE001 — langue illisible : titre par défaut
            logger.debug("langue du compte illisible", exc_info=True)
            return None

    def patch_thread(self, thread_id: str, user: str | None, *, title: str | None = None,
                     members: list[str] | None = None, pinned: bool | None = None) -> Thread:
        t = self.require_member(thread_id, user)
        if pinned is not None and user != t.owner:
            raise ThreadForbidden("seul le propriétaire épingle la session")
        if members is not None:
            if user != t.owner:
                raise ThreadForbidden("seul le propriétaire change les membres")
            unknown = [m for m in members if not self.is_known_user(m)]
            if unknown:
                raise ThreadError(f"membre(s) inconnu(s) : {', '.join(unknown)}")
        old_audience = t.audience()
        t = self.threads.update(thread_id, title=title, members=members, pinned=pinned)
        self._emit("thread.updated", {"thread": self.thread_json(t)}, old_audience | t.audience())
        return t

    def delete_thread(self, thread_id: str, user: str | None) -> Thread:
        """Suppression d'une session : propriétaire seulement. Ses bulles ouvertes sont fermées (les copies
        partagées ailleurs restent lisibles), le fil disparaît des listes, l'historique des tours est conservé."""
        t = self.require_member(thread_id, user)
        if user != t.owner:
            raise ThreadForbidden("seul le propriétaire supprime la session")
        if (t.origin or {}).get("kind") == FIRST_STEPS_KIND:
            raise ThreadPinned("pinned")
        audience = t.audience()
        for b in self.bubbles.list_thread(thread_id):
            self._close(b.id)
        self.threads.delete(thread_id)
        # Images jointes (X7) : les octets partent avec le fil (ceux qu'un autre fil du locataire référence restent).
        images = getattr(self.kernel, "images", None) if self.kernel is not None else None
        if images is not None:
            try:
                images.erase_thread(thread_id)
            except Exception:  # noqa: BLE001 — le fil est supprimé ; le reste est journalisé pour l'opérateur
                logger.exception("images du fil %s non effacées", thread_id)
        self._emit("thread.deleted", {"thread_id": thread_id}, audience)
        return t

    def ensure_thread_for_turn(self, thread_id: str, sender: str | None, first_text: str) -> Thread:
        """`X-Session-Id` inconnu → fil créé à la volée (titre = 48 premiers caractères). Fil connu :
        `sender` doit en être membre (403 sinon) — sauf `sender` None (serveur ouvert, dev). Fil d'un autre
        locataire : 404."""
        if not _tenant_ok(thread_id):
            raise ThreadNotFound(thread_id)
        t, created = self.threads.ensure(thread_id, sender, first_text, self.account_lang_of(sender))
        if created:
            self._emit_thread(t)
            return t
        if sender is not None and t.owner is not None and not t.is_member(sender):
            raise ThreadForbidden(thread_id)
        # Fil de session de code encore titré par le libellé provisoire : le premier vrai message le remplace (une seule fois ;
        # un titre choisi par la personne, ou déjà tiré d'un message, n'est jamais touché).
        if t.title.startswith(SESSION_TITLE_PLACEHOLDER) and not (first_text or "").strip().lower().startswith(SESSION_TITLE_PLACEHOLDER):
            t = self.threads.update(thread_id, title=provisional_title(first_text), touch=False, title_auto=True)
            self._emit_thread(t)
        return t

    def messages(self, thread_id: str, *, before: int | None = None, limit: int = 50) -> list[dict[str, Any]]:
        """Derniers tours (user/assistant) ; `before` = index de tour exclu, `limit` = nombre de TOURS."""
        if self.kernel is None:
            return []
        turns = [t for t in self.kernel.store.history(thread_id) if before is None or t.index < before]
        turns = turns[-max(1, min(200, limit)):]
        out: list[dict[str, Any]] = []
        for t in turns:
            user = {"index": t.index, "role": "user", "content": t.input.text, "sender": t.sender,
                    "channel": t.channel}
            if getattr(t.input, "origin", ""):  # « approval » : bloc du noyau (suite d'une carte), pas la personne
                user["origin"] = t.input.origin
            if t.images:  # X7 : références ; octets par GET /v1/threads/{id}/images/{sha256}
                user["images"] = [i.to_dict() for i in t.images]
            if getattr(t, "texts", None):  # P9 : pièces de l'appareil ; texte par GET …/attachments/{att_id}
                user["attachments"] = [{k: x[k] for k in ("id", "kind", "source", "name", "chars")} for x in t.texts]
            out.append(user)
            assistant = {"index": t.index, "role": "assistant", "content": t.reply}
            from nokker.cloud import egress as egress_mod

            ex = egress_mod.service()
            if ex is not None:  # P11 : offres (phone_fetch_offers) et pages par le téléphone (phone_fetched) du tour
                assistant.update(ex.message_fields(thread_id, t.index))
            from nokker.cloud import phone_tools

            fw = phone_tools.follow()
            if fw is not None:  # P7b : tâches du téléphone au-delà de 20 s (bulle phone_task chez le client)
                assistant.update(fw.message_fields(thread_id, t.index))
            from nokker.desktop import steps as desktop_steps_mod

            dfw = desktop_steps_mod.follow()
            if dfw is not None:  # B2 : pas du bureau au-delà de 20 s (même mécanisme, champ desktop_tasks)
                assistant.update(dfw.message_fields(thread_id, t.index))
            out.append(assistant)
        return out

    # ─────────────────────────────── bulles ───────────────────────────────

    def list_bubbles(self, thread_id: str, user: str | None, include_closed: bool = False,
                     owner_scope: bool = False) -> list[tuple[Bubble, bool]]:
        self.read_thread(thread_id, user, owner_scope=owner_scope)
        self.sweep_expired()
        self.reconcile_cards(thread_id)
        own = [(b, False) for b in self.bubbles.list_thread(thread_id, include_closed)]
        shared = [(b, True) for b in self.bubbles.list_shared_with_thread(thread_id, include_closed)
                  if b.thread_id != thread_id and _tenant_ok(b.thread_id)]
        return own + shared

    def get_bubble(self, bubble_id: str, user: str | None) -> tuple[Bubble, bool]:
        b = self._readable(bubble_id, user)
        return b, not self.can_write_bubble(user, b)

    def list_notifications(self, user: str | None) -> list[Bubble]:
        """Bulles `notify` OUVERTES adressées à `user` (sans fil, §4) — `GET /v1/notifications`, pour
        qu'un rechargement de page ne les perde pas."""
        if not user:
            return []
        self.sweep_expired()
        tid = current_tenant_or_none()
        return [b for b in self.bubbles.list_open_notify()
                if user in b.shared_members and (tid is None or bubble_tenant(b) == tid)]

    def create_bubble(self, thread_id: str, user: str | None, *, kind: str, title: str = "",
                      state: dict[str, Any] | None = None, status: str = "idle",
                      actions: list[dict[str, Any]] | None = None) -> Bubble:
        self.require_member(thread_id, user)
        if kind not in KINDS or kind in KERNEL_KINDS:
            raise BubbleError(f"kind non créable par un client : {kind}")
        if state is not None and not isinstance(state, dict):
            raise BubbleError("state doit être un objet")
        b = self.bubbles.create(thread_id=thread_id, kind=kind, title=title, state=state, status=status,
                                actions=actions, created_by=user or "nina")
        self._emit_bubble("bubble.created", b)
        return b

    def create_kernel_bubble(self, thread_id: str, *, kind: str, title: str = "", state: dict[str, Any] | None = None,
                             status: str = "idle", actions: list[dict[str, Any]] | None = None) -> Bubble:
        """Bulle posée par le noyau (pas par un client) dans un fil existant : `plan_split`, `brief` (X18)."""
        if kind not in KINDS:
            raise BubbleError(f"kind inconnu : {kind}")
        b = self.bubbles.create(thread_id=thread_id, kind=kind, title=title, state=state, status=status,
                                actions=actions, created_by="nina")
        self._emit_bubble("bubble.created", b)
        return b

    # ── bulle `approval` d'une décision du relecteur automatique (docs/APPROVALS.md §8) ──

    @staticmethod
    def _approval_state(a: Any, rollback_applied: bool | None = None) -> dict[str, Any]:
        rec = dict(getattr(a, "auto_review", None) or {})
        state: dict[str, Any] = {"approval_id": a.id, "tool_name": a.tool_name, "status": a.status,
                                 "decision": rec.get("decision"), "decided_via": a.decided_via,
                                 "reason": rec.get("reason") or "", "revoked": bool(rec.get("revoked_by"))}
        if rollback_applied is not None:
            state["rollback_applied"] = rollback_applied
        return state

    def auto_review_decided(self, turn: Turn, approval: Any) -> None:
        """Le relecteur automatique a approuvé une carte (et l'outil a tourné) : bulle `approval` dans le fil, état
        de la décision (`decided_via: auto-review`, raison) ; on la voit et on la révoque depuis le fil. Pas de
        notification push ; rien de vu par le modèle (bulle du noyau, aucun texte ajouté au tour)."""
        if approval is None or (approval.auto_review or {}).get("decision") != "approve":
            return
        own = self._card_bubble(approval) if self.approval_bubbles else None  # la bulle de la carte, si elle existe
        if own is not None:
            self.update_from_kernel(own.id, status="done",
                                    state={**_keep_machine(own.state), **self._approval_state(approval)})
            return
        self.create_kernel_bubble(turn.thread_id, kind="approval", title=str(approval.tool_name)[:200],
                                  status="done", state=self._approval_state(approval))

    # ── bulle `approval` de chaque carte qui revient aux humains (drapeau `approval_bubbles`) ──

    def _card_bubble(self, approval: Any) -> Bubble | None:
        return next((b for b in self.bubbles.list_thread(approval.thread_id)
                     if b.kind == "approval" and (b.state or {}).get("approval_id") == approval.id), None)

    @staticmethod
    def _card_bubble_status(status: str) -> str:
        """Carte en attente ou en cours d'exécution : `working` ; décidée (approuvée, exécutée, refusée) : `done` ;
        expirée, en échec ou interrompue (issue inconnue) : `failed`."""
        return "working" if status in ("pending", "executing") else \
            "failed" if status in ("expired", "failed", "interrupted") else "done"

    def approval_pending(self, approval: Any) -> None:
        """La carte part aux humains (`Approvals.notify_pending`, à la pose ou à l'escalade du relecteur) : bulle
        `approval` dans SON fil, état minimal `{approval_id, tool_name, status}` (la carte se relit par GET), sans
        notification push. Fil inconnu des bulles (crew, sous-agent…) : rien. Aucun texte vu par le modèle."""
        if not self.approval_bubbles:
            return
        with tenant_scope(tenant_of_thread(approval.thread_id)):
            if self.threads.get(approval.thread_id) is None:
                return
            state = {"approval_id": approval.id, "tool_name": approval.tool_name, "status": approval.status}
            own = self._card_bubble(approval)
            if own is not None:
                self.update_from_kernel(own.id, state={**(own.state or {}), **state},
                                        status=self._card_bubble_status(approval.status))
                return
            self.create_kernel_bubble(approval.thread_id, kind="approval", title=str(approval.tool_name)[:200],
                                      status=self._card_bubble_status(approval.status), state=state)

    def approval_forwarded(self, approval: Any, machine_id: str) -> None:
        """La carte est déposée chez nokker.ai par CETTE machine liée (`note_forwarded`) : l'identifiant de la machine entre
        dans l'état de sa bulle `approval`, pour que le web de nokker.ai lise et décide la carte par la route des machines
        (docs/RELAYED-CARDS-FRONT.md). Pas de bulle (drapeau éteint, fil inconnu) : rien. Aucun texte vu par le modèle."""
        if not self.approval_bubbles or not _MACHINE_ID.match(str(machine_id or "")):
            return
        with tenant_scope(tenant_of_thread(approval.thread_id)):
            own = self._card_bubble(approval)
            if own is None or (own.state or {}).get("machine_id") == machine_id:
                return
            self.update_from_kernel(own.id, state={**(own.state or {}), "machine_id": machine_id})

    def approval_card_changed(self, approval: Any) -> None:
        """Décision, exécution, échec, expiration : `bubble.updated` de la bulle de la carte (statut, moyen de la
        décision). Pas de bulle (drapeau éteint, carte jamais passée aux humains) : rien."""
        if not self.approval_bubbles:
            return
        with tenant_scope(tenant_of_thread(approval.thread_id)):
            own = self._card_bubble(approval)
            if own is None:
                return
            state = {**(own.state or {}), "status": approval.status}
            if getattr(approval, "decided_via", None):
                state["decided_via"] = approval.decided_via
            if approval.status == "interrupted":  # texte vu de la personne seulement (langue du contexte, sinon français)
                state["note"] = ptx.pick(ptx.APPROVAL_INTERRUPTED)
            self.update_from_kernel(own.id, state=state, status=self._card_bubble_status(approval.status))

    def reconcile_cards(self, thread_id: str) -> int:
        """Filet de la bulle `approval` : celles encore `working` dont la carte n'est plus `pending` (la relecture fait
        elle-même expirer une carte périmée) sont recalées sur l'état de la carte. Idempotent (une bulle terminée n'est
        jamais relue), silencieux si la carte ou la bulle manque, et n'élève jamais : la lecture des bulles passe
        toujours. Rend le nombre de bulles recalées."""
        if not self.approval_bubbles or self.card_lookup is None:
            return 0
        n = 0
        try:
            with tenant_scope(tenant_of_thread(thread_id)):
                for b in self.bubbles.list_thread(thread_id):
                    aid = (b.state or {}).get("approval_id")
                    if b.kind != "approval" or b.status != "working" or not aid:
                        continue
                    try:
                        card = self.card_lookup(str(aid))
                        if card is None or card.status in ("pending", "executing"):
                            continue
                        self.approval_card_changed(card)
                        n += 1
                    except Exception:  # noqa: BLE001 — une bulle ratée ne bloque ni les autres ni la lecture
                        logger.exception("recalage de la bulle de la carte %s en échec", aid)
        except Exception:  # noqa: BLE001 — le recalage ne bloque jamais la lecture des bulles
            logger.exception("recalage des bulles de carte du fil %s en échec", thread_id)
        return n

    def approval_changed(self, approval: Any, *, rollback_applied: bool | None = None) -> int:
        """Révocation ou restauration : met à jour les bulles `approval` de cette carte dans son fil
        (`bubble.updated`). Rend le nombre de bulles touchées."""
        n = 0
        for b in self.bubbles.list_thread(approval.thread_id):
            if b.kind == "approval" and (b.state or {}).get("approval_id") == approval.id:
                prev = (b.state or {}).get("rollback_applied")
                self.update_from_kernel(b.id, state={**_keep_machine(b.state), **self._approval_state(
                    approval, rollback_applied if rollback_applied is not None else prev)})
                n += 1
        return n

    def notify_user(self, user: str, *, title: str, text: str, from_thread: str | None = None,
                    extra: dict[str, Any] | None = None) -> Bubble:
        """Notification (`notify`, sans fil, §4) à une identité, venue du noyau (brief du matin, X18). `extra` : clés
        de plus dans l'état (notification d'une machine liée : `event`, `origin`, `origin_thread`, `link`), sans
        jamais remplacer les clés de base."""
        src = self.threads.get(from_thread) if from_thread else None
        state = {"from_thread": from_thread, "from_title": src.title if src else title,
                 "to_thread": None, "text": self._scrub(text)[:280], "actions": []}
        state = {**{k: v for k, v in (extra or {}).items() if k not in state}, **state}
        b = self.bubbles.create(thread_id=None, kind="notify", title=title[:200], status="done",
                                state=state,
                                created_by="nina", shared_members=[user])
        self._emit_bubble("bubble.created", b)
        return b

    def create_episode_bubble(self, ep: Any) -> str | None:
        """Bulle `episode` à la clôture d'un épisode (callback de `ContextManager.on_episode_closed`) : la
        représentation VISIBLE de ce qui sort de la fenêtre. `Recharger` l'épingle dans le contexte, `Archiver`
        la ferme ; déplacée/copiée vers un autre fil, elle emporte la mémoire (cf. `transfer`)."""
        turns = (ep.last_turn - ep.first_turn + 1) if ep.last_turn is not None else 0
        b = self.bubbles.create(
            thread_id=ep.thread_id, kind="episode", title=ep.title, status="done", created_by="nina",
            state={"episode_id": ep.id, "title": ep.title, "summary": ep.summary, "turns": turns,
                   "from_turn": ep.first_turn, "to_turn": ep.last_turn, "tokens_raw": ep.raw_tokens,
                   "closed_reason": ep.closed_reason, "day": ep.day, "keywords": list(ep.keywords)},
            actions=[{"id": "reload", "label": "Recharger dans le contexte", "primary": True},
                     {"id": "archive", "label": "Archiver"}])
        self._emit_bubble("bubble.created", b)
        return b.id

    def patch_bubble(self, bubble_id: str, user: str | None, *, title: str | None = None,
                     state: dict[str, Any] | None = None, status: str | None = None,
                     if_version: int | None = None) -> Bubble:
        self._writable(bubble_id, user)
        b = self.bubbles.update(bubble_id, title=title, state=state, status=status, if_version=if_version)
        self._emit_bubble("bubble.updated", b)
        return b

    def update_from_kernel(self, bubble_id: str, *, title: str | None = None, state: dict[str, Any] | None = None,
                           status: str | None = None, if_version: int | None = None) -> Bubble:
        """Mise à jour par le noyau lui-même (aperçus §5, producteurs) — pas de contrôle d'identité."""
        b = self.bubbles.update(bubble_id, title=title, state=state, status=status, if_version=if_version)
        self._emit_bubble("bubble.updated", b)
        return b

    def page_changed(self, meta: Any) -> int:
        """Publication ou localité d'une page changée hors d'un tour (docs/LOKKAL.md §7.26) : les bulles `artifact` de son
        fil suivent (`public`, `public_version`, `public_index`, `locality`), une `bubble.updated` chacune. Rend leur
        nombre."""
        n = 0
        keys = ("public", "public_version", "public_index", "locality", "moderated_at", "moderation")
        fresh = {k: v for k, v in meta.state().items() if k in keys}
        for b in self.bubbles.list_thread(meta.thread_id):
            if b.kind == "artifact" and b.closed_at is None and (b.state or {}).get("page_id") == meta.page_id:
                state = {**(b.state or {}), **fresh}
                if "moderation" not in fresh:  # rendue par l'opérateur : l'exposé des motifs disparaît
                    state.pop("moderation", None)
                self.update_from_kernel(b.id, state=state)
                n += 1
        return n

    def cast_changed(self, cast_id: str, thread_id: str) -> int:
        """Affichage sur un écran changé hors d'un tour (approbation, expiration, arrêt) : la bulle `cast` suit."""
        if self.cast is None:
            return 0
        n = 0
        with tenant_scope(tenant_of_thread(thread_id)):
            state = self.cast.bubble_state(cast_id)
            if state is None:
                return 0
            for b in self.bubbles.list_thread(thread_id):
                if b.kind == "cast" and b.closed_at is None and (b.state or {}).get("cast_id") == cast_id:
                    self.update_from_kernel(b.id, state=state, status=state.get("bubble_status"))
                    n += 1
        return n

    def screen_changed(self, screen_id: str, thread_id: str) -> int:
        """Écran du mur changé hors d'un tour (carte décidée, retrait) : la bulle `screen` suit."""
        if self.screens is None:
            return 0
        n = 0
        tenant = tenant_of_thread(thread_id)
        with tenant_scope(tenant):
            state = self.screens.bubble_state(self.screens.tenant(), screen_id)
            if state is None:
                return 0
            for b in self.bubbles.list_thread(thread_id):
                if b.kind == "screen" and b.closed_at is None and (b.state or {}).get("screen_id") == screen_id:
                    self.update_from_kernel(b.id, state=state, status=state.get("bubble_status"))
                    n += 1
        return n

    def page_moderated(self, meta: Any, *, fallback_user: str | None = None) -> int:
        """Page retirée par la modération de nokker.ai (§7.26 point 6), vue pour la PREMIÈRE fois par la machine : une
        bulle `notify` à chaque personne du fil de la page (sinon `fallback_user`) — motif, identifiant de la page et
        comment contester (le détail complet reste dans `moderation` de la bulle `artifact`). Rend leur nombre."""
        mod = getattr(meta, "moderation", None) or {}
        audience = self.thread_audience(meta.thread_id) or ({fallback_user} if fallback_user else set())
        appeal = (mod.get("appeal") or {}).get("fr") or ""
        reason = mod.get("reason") or "non précisé"
        text = f"Identifiant : {meta.page_id}. {appeal} Motif : {reason}".strip()
        for user in sorted(audience):
            self.notify_user(user, title=f"Page retirée par la modération : {meta.title or meta.path}", text=text,
                             from_thread=meta.thread_id if self.threads.get(meta.thread_id) else None)
        return len(audience)

    def close_bubble(self, bubble_id: str, user: str | None) -> Bubble:
        self._writable(bubble_id, user)
        return self._close(bubble_id)

    def _close(self, bubble_id: str) -> Bubble:
        b = self.bubbles.require(bubble_id)
        if b.closed_at is not None:
            return b
        b = self.bubbles.update(bubble_id, close=True)
        self._emit("bubble.closed", {"bubble_id": b.id, "thread_id": b.thread_id}, self.bubble_audience(b))
        return b

    def transfer(self, bubble_id: str, user: str | None, to_thread: str, mode: str) -> dict[str, Any]:
        if mode not in MODES:
            raise BubbleError("mode ∈ move | copy")
        src = self._writable(bubble_id, user)
        if src.thread_id is None:
            raise BubbleError("une notification sans fil ne se transfère pas")
        dest = self.require_member(to_thread, user)
        if dest.id == src.thread_id:
            raise BubbleError("même fil")
        from_t = self.threads.require(src.thread_id)
        origin = {"thread_id": src.thread_id, "bubble_id": src.id, "mode": mode}
        old_audience = self.bubble_audience(src)
        if mode == "move":
            out = self.bubbles.update(src.id, thread_id=dest.id, origin=origin)
            if src.kind == "artifact" and self.pages is not None:  # la page suit le fil d'arrivée (§10.5)
                self.pages.update(str((src.state or {}).get("page_id") or ""), thread_id=dest.id)
        else:
            out = self.bubbles.clone(src, thread_id=dest.id, origin=origin)
        # Contexte : au PROCHAIN tour du fil d'arrivée (et du fil de départ en move).
        block = render_for_context(out, from_t.title, self._scrub)
        if src.kind == "episode" and self.context_manager is not None:
            # La mémoire voyage avec la bulle : transcription copiée (caviardée) dans le RÉSERVOIR du fil d'arrivée,
            # relisible par `recall_context` là-bas seulement (aucune lecture inter-fils).
            item = self.context_manager.export_episode(str((src.state or {}).get("episode_id") or ""), dest.id)
            if item is not None:
                block += f' — transcription : recall_context("{item.id}")'
        self.threads.push_context(dest.id, block)
        if mode == "move":
            self.threads.push_context(from_t.id, render_sent(out, dest.title))
        data = {"bubble_id": src.id, "new_bubble_id": out.id, "from_thread": from_t.id, "to_thread": dest.id,
                "mode": mode}
        audience = from_t.audience() | dest.audience()
        self._emit("bubble.transferred", data, audience)
        self._emit_bubble("bubble.created" if mode == "copy" else "bubble.updated", out, old_audience)
        self._emit_thread(self.threads.update(dest.id, touch=False))
        self._emit_thread(self.threads.update(from_t.id, touch=False))
        return {**data, "bubble": out}

    def share(self, bubble_id: str, user: str | None, *, members: list[str] | None = None,
              threads: list[str] | None = None) -> Bubble:
        b = self._writable(bubble_id, user)
        if b.thread_id is None:
            raise BubbleError("une notification ne se partage pas")
        if members is not None:
            unknown = [m for m in members if not self.is_known_user(m)]
            if unknown:
                raise BubbleError(f"membre(s) inconnu(s) : {', '.join(unknown)}")
        if threads is not None:
            for tid in threads:
                self.require_member(tid, user)  # on ne pousse pas une bulle dans un fil qu'on ne voit pas
        old_audience = self.bubble_audience(b)
        b = self.bubbles.update(bubble_id, shared_members=members, shared_threads=threads)
        self._emit_bubble("bubble.updated", b, old_audience)
        return b

    def action(self, bubble_id: str, user: str | None, action_id: str, relayed: bool | None = None) -> dict[str, Any]:
        b = self._writable(bubble_id, user)
        if b.kind == "notify":
            # Fermée à la première action (§4) ; `goto` est implicite, le client navigue lui-même.
            known = {"goto", *(a.get("id") for a in (b.state.get("actions") or []) if isinstance(a, dict))}
            if action_id not in known:
                raise BubbleNotFound(f"action inconnue : {action_id}")
            self._close(b.id)
            return {"closed": True, "goto": b.state.get("from_thread") if action_id == "goto" else None}
        if b.kind == "episode":
            if self.context_manager is None:
                raise BubbleError("mémoire de session non configurée")
            ep_id = str((b.state or {}).get("episode_id") or "")
            if action_id == "reload":
                if b.thread_id is None or not self.context_manager.pin(b.thread_id, ep_id):
                    raise BubbleError("épisode introuvable dans ce fil")
                return {"pinned": True, "episode_id": ep_id}
            if action_id == "archive":
                if b.thread_id is not None:
                    self.context_manager.unpin(b.thread_id, ep_id)
                self._close(b.id)
                return {"closed": True, "episode_id": ep_id}
            raise BubbleNotFound(f"action inconnue : {action_id}")
        if b.kind == "handoff":
            # Relais web → Lokkal (X21) : `accept` / `refuse` sont la décision de l'UTILISATEUR (membre du fil,
            # contrôlé par `_writable`, et compte de la demande, contrôlé par le service) ; jamais un tour du modèle.
            if action_id not in ("accept", "refuse"):
                raise BubbleNotFound(f"action inconnue : {action_id}")
            if self.handoffs is None:
                raise BubbleError("relais vers Lokkal non configuré")
            from nokker.cloud.handoff import HandoffError, view

            try:
                tenant = current_tenant_or_none() or tenant_of_thread(b.thread_id or "")
                h = self.handoffs.decide(tenant, user or "", str((b.state or {}).get("handoff_id") or ""),
                                         action_id)
            except HandoffError as e:
                raise (BubbleNotFound(str(e)) if e.status == 404 else BubbleError(str(e))) from None
            return {"handoff": view(h)}
        if b.kind == "plan_split":
            # Proposition de découpe (X18) : la créer ou la refuser est la décision de l'UTILISATEUR (membre du fil,
            # contrôlé par `_writable`), jamais un tour du modèle.
            if action_id not in ("accept", "refuse"):
                raise BubbleNotFound(f"action inconnue : {action_id}")
            if self.plan is None:
                raise BubbleError("plan non configuré")
            from nokker.plan.types import PlanError

            try:
                return self.plan.decide(str((b.state or {}).get("proposal_id") or ""), action_id, user or "")
            except PlanError as e:
                raise (BubbleNotFound(e.message) if e.status == 404 else BubbleError(e.message)) from None
        if b.kind == "pack_agents":
            return self._pack_agents_action(b, user, action_id)
        if b.kind == "cast":
            # Écran du foyer (docs/SCREEN-CAST.md §6) : approuver un écran, donner son accord, arrêter. Décision de
            # l'UTILISATEUR qui clique (contrôlée par le service : le membre dont c'est le contenu), jamais un tour.
            if action_id not in ("approve", "refuse", "stop"):
                raise BubbleNotFound(f"action inconnue : {action_id}")
            if self.cast is None:
                raise BubbleError("écrans non configurés")
            try:
                state = self.cast.bubble_action(dict(b.state or {}), action_id, user)
            except LookupError as e:
                raise BubbleNotFound(str(e)) from None
            except PermissionError as e:
                raise BubbleForbidden(str(e)) from None
            if state:
                self.update_from_kernel(b.id, state=state, status=state.get("bubble_status"))
            return {"cast": {k: v for k, v in state.items() if k != "html"}}
        if b.kind == "pointer" and ((b.state or {}).get("target") or {}).get("kind") == "desktop":
            return self._desktop_step_action(b, user, action_id)
        if b.kind == "screen":
            # Écran du mur (docs/SCREENS.md) : « Publier sur le mur » pose une carte forte ; « Retirer du mur ». Geste
            # de la personne qui a composé l'écran (contrôlé par le service), jamais un tour.
            if action_id not in ("publish", "unpublish"):
                raise BubbleNotFound(f"action inconnue : {action_id}")
            if self.screens is None:
                raise BubbleError("écrans du mur non configurés")
            try:
                state = self.screens.bubble_action(self.screens.tenant(), dict(b.state or {}), action_id, user)
            except LookupError as e:
                raise BubbleNotFound(str(e)) from None
            except PermissionError as e:
                raise BubbleForbidden(str(e)) from None
            if state:
                self.update_from_kernel(b.id, state=state, status=state.get("bubble_status"))
            return {"screen": {k: v for k, v in state.items() if k != "html"}}
        if b.kind == "pointer":
            return self._pointer_action(b, user, action_id, relayed)
        if b.kind == "agent_draft":
            # Seule action : `activate` (§9.4) — crée l'agent (Crew), ferme la bulle, publie `agent.created`. Pas de
            # carte ici : armer une règle d'écriture reste un geste à part, avec la carte forte (§9.5).
            if action_id != "activate":
                raise BubbleNotFound(f"action inconnue : {action_id}")
            if self.agents_hub is None:
                raise BubbleError("crew (agents) non configuré")
            s = dict(b.state or {})
            s["name"] = s.get("name") or b.title or ""
            # `needs` (X15) : posé par un pack sur sa carte (`gpu` du pack video) ; sans lui, le placement ne voit
            # jamais le besoin. Validé comme dans POST /v1/agents (noms, `gpu` booléen).
            body = {k: s.get(k) for k in ("name", "role", "model", "tools", "instructions", "trigger", "secrets",
                                          "budget", "auto_approve", "placement", "needs", "project") if k in s}
            # Mêmes règles que POST /v1/agents (§9.5) : manuel sans écriture → armé, sinon au repos (à armer).
            # Carte posée par un pack (lot X16) : l'agent garde son origine, que `pack_remove` relit.
            origin = {"pack": s.get("pack"), "template": s.get("template")} if s.get("pack") else None
            try:
                agent = self.agents_hub.create_from_body(body, user or b.created_by,
                                                         **({"origin": origin} if origin else {}))
            except AgentError as e:
                raise BubbleError(f"carte d'agent invalide : {e}") from None
            self._close(b.id)
            return {"activated": True, "agent": agent_to_json(agent)}
        action = next((a for a in b.actions if isinstance(a, dict) and a.get("id") == action_id), None)
        if action is None:
            raise BubbleNotFound(f"action inconnue : {action_id}")
        # Jamais en direct : l'action devient un tour du fil, soumis aux portes et aux approbations.
        text, meta = self._action_text(b, action, action_id)
        self._run_background_turn(b.thread_id, text, user, attached=meta, relayed=relayed)
        return {"accepted": True, "thread_id": b.thread_id}

    @staticmethod
    def _action_text(b: Bubble, action: dict[str, Any], action_id: str) -> tuple[str, str]:
        """(texte du fil, bloc du modèle) d'une action de bulle : la personne lit le libellé de SON bouton, sans
        identifiant ni titre (le titre vient d'un outil, pas de sa langue) ; l'id et le titre vont au modèle dans le bloc
        joint (`TurnInput.attached`), qu'il lit mais que le fil n'affiche pas."""
        label = re.sub(r"[«»\[\]]", "", str(action.get('label') or action_id)).strip() or action_id  # ne casse pas le format
        return (f"[Action « {label} » demandée sur la bulle]",
                f"[Bulle « {b.title} » ({b.id})]")

    def _pointer_action(self, b: Bubble, user: str | None, action_id: str, relayed: bool | None = None) -> dict[str, Any]:
        """Réponse de la personne à un repère (docs/SHOW-ME.md §3) : « Fait » ou « Je ne trouve pas ». Membre du fil en
        écriture seulement (`_writable`, appelé par `action`) ; la réponse devient un tour du fil, comme toute action de
        bulle, et Nina pose l'étape suivante. « Fait » sur la dernière étape annoncée ferme la bulle."""
        if self.show_me is None:
            raise BubbleError("mode montre-moi éteint")
        action = next((a for a in b.actions if isinstance(a, dict) and a.get("id") == action_id), None)
        if action is None:
            raise BubbleNotFound(f"action inconnue : {action_id}")
        st = b.state or {}
        last = action_id == "done" and bool(st.get("steps")) and st.get("step") == st.get("steps")
        if last:
            self._close(b.id)
        else:
            self.update_from_kernel(b.id, state={"waiting": True, "answer": action_id})
        text, meta = self._action_text(b, action, action_id)
        self._run_background_turn(b.thread_id, text, user, attached=meta, relayed=relayed)
        return {"accepted": True, "thread_id": b.thread_id, "closed": last}

    def _desktop_step_action(self, b: Bubble, user: str | None, action_id: str) -> dict[str, Any]:
        """Réponse à un pas du bureau (docs/DESKTOP.md §12.1) : membre du fil en écriture seulement (`_writable`, appelé
        par `action`) ; la décision va au service des pas — jamais un tour du modèle (le résultat arrive dans le tour
        en cours, ou dans le tour de suite écrit par le noyau)."""
        if self.desktop_steps is None:
            raise BubbleError("bureau en mode session éteint")
        step_id = str((b.state or {}).get("step_id") or "")
        try:
            return self.desktop_steps.answer(step_id, user, action_id)
        except LookupError as e:
            raise BubbleNotFound(str(e)) from None

    def desktop_step_opened(self, step: Any, state: dict[str, Any]) -> str:
        """Le service ouvre un pas : UNE bulle `pointer` par pas (cible `desktop`), créée par le noyau."""
        from nokker.desktop.steps import ACTIONS

        if self.threads.get(step.thread_id) is None:
            self.threads.ensure(step.thread_id, step.sender, "", self.account_lang_of(step.sender))
        title = str(state.pop("title", "") or "")
        b = self.bubbles.create(thread_id=step.thread_id, kind="pointer", title=title, state=state, status="idle",
                                actions=[dict(a) for a in ACTIONS], created_by="nina")
        self._emit_bubble("bubble.created", b)
        return b.id

    def desktop_step_update(self, bubble_id: str, state: dict[str, Any], close: bool) -> None:
        self.update_from_kernel(bubble_id, state=state, status="working" if state.get("waiting") else "idle")
        if close:
            self._close(bubble_id)

    def task_flow_opened(self, flow: Any) -> str:
        """Flux d'étapes d'une tâche (Bureau, Atelier) : UNE bulle `task` par tâche, créée par le noyau, sans bouton
        (Arrête et Guide sont des routes du fil, pas des actions de bulle)."""
        if self.threads.get(flow.thread_id) is None:
            self.threads.ensure(flow.thread_id, flow.sender, "", self.account_lang_of(flow.sender))
        b = self.bubbles.create(thread_id=flow.thread_id, kind="task", title=flow.title, state=flow.state(),
                                status="working", actions=[], created_by="nina")
        self._emit_bubble("bubble.created", b)
        return b.id

    def task_flow_update(self, bubble_id: str, state: dict[str, Any], close: bool) -> None:
        status = "working" if state.get("status") in ("running", "waiting") else "done"
        self.update_from_kernel(bubble_id, state=state, status=status)
        if close:
            self._close(bubble_id)

    def _pointer_shown(self, turn: Turn) -> str | None:
        """Repère posé par `point_at` dans ce tour → LA bulle `pointer` du fil (créée, ou mise à jour à chaque étape)."""
        st = self.show_me.take(turn.thread_id)
        if st is None:
            return None
        from nokker.showme import texts as SM

        if self.threads.get(turn.thread_id) is None:
            self.threads.ensure(turn.thread_id, turn.sender, turn.input.text, self.account_lang_of(turn.sender))
        title = str(st.pop("title", "") or SM.TITLE)
        same = next((b for b in self.bubbles.list_thread(turn.thread_id)
                     if b.kind == "pointer" and b.closed_at is None), None)
        if same is not None:
            b = self.update_from_kernel(same.id, title=title, state=st, status="idle")
            return SM.BUBBLE_UPDATED.format(id=b.id)
        b = self.bubbles.create(thread_id=turn.thread_id, kind="pointer", title=title, state=st, status="idle",
                                actions=[dict(a) for a in SM.ACTIONS], created_by="nina")
        self._emit_bubble("bubble.created", b)
        return SM.BUBBLE_SHOWN.format(id=b.id)

    def _pack_agents_action(self, b: Bubble, user: str | None, action_id: str) -> dict[str, Any]:
        """Carte `pack_agents` (pack retiré, `pack_remove`) : `disarm` désarme, `delete` supprime, `keep` garde les
        agents qu'elle nomme — et seulement ceux qui existent encore ET viennent toujours de ce pack (relus ici) : un
        agent supprimé entre-temps est sauté, un agent d'un autre pack n'est jamais touché. La décision est celle de
        l'utilisateur (membre du fil, `_writable`), jamais un tour du modèle ; la carte se ferme."""
        if action_id not in ("disarm", "delete", "keep"):
            raise BubbleNotFound(f"action inconnue : {action_id}")
        if self.agents_hub is None:
            raise BubbleError("crew (agents) non configuré")
        state = dict(b.state or {})
        pack = str(state.get("pack") or "")
        named = {str(a.get("id")) for a in state.get("agents") or [] if isinstance(a, dict)}
        owner = state.get("owner")
        targets = [a for a in self.agents_hub.from_pack(pack) if a.id in named
                   and (not owner or a.created_by == owner)] if pack else []
        by = user or "inconnu"
        done: list[str] = []
        for a in targets:
            if action_id == "disarm" and a.armed:
                self.agents_hub.disarm(a.id, by)
            elif action_id == "delete":
                self.agents_hub.delete_agent(a.id, by)
            done.append(a.id)
        self._close(b.id)
        key = {"disarm": "disarmed", "delete": "deleted", "keep": "kept"}[action_id]
        return {"closed": True, key: done}

    # ─────────────────────────────── sessions qui se parlent ───────────────────────────────

    def send_message(self, from_thread: str, to_thread: str, text: str, *, ask: bool = False,
                     sender: str | None, allow_ask: bool = True, relayed: bool | None = None) -> dict[str, Any]:
        src = self.require_member(from_thread, sender)
        dest = self.require_member(to_thread, sender)
        if src.id == dest.id:
            raise ThreadError("un fil ne s'écrit pas à lui-même")
        text = str(text or "").strip()
        if not text:
            raise ThreadError("texte vide")
        ask = ask and allow_ask
        block = render_session_message(src.title, text, self._scrub)
        # `ask` : le bloc est l'ENTRÉE du tour lancé dans `dest` — pas aussi dans sa boîte (doublon).
        self._deliver(src, dest, block, text, from_inbox=ask)
        if ask:
            self._run_background_turn(dest.id, block, sender, reply_to=src.id, relayed=relayed)
        return {"delivered": True, "ask": ask}

    def _deliver(self, src: Thread, dest: Thread, block: str, text: str, *, from_inbox: bool = False) -> None:
        if not from_inbox:
            self.threads.push_context(dest.id, block)
        clean = self._scrub(text)[:2000]
        self._emit("session.message", {"from_thread": src.id, "to_thread": dest.id, "text": clean},
                   src.audience() | dest.audience())
        self._notify(dest, src, clean)

    def _notify(self, recipient_thread: Thread, from_thread: Thread, text: str) -> Bubble:
        recipients = sorted(recipient_thread.audience())
        b = self.bubbles.create(thread_id=None, kind="notify", title=from_thread.title, status="done",
                                state={"from_thread": from_thread.id, "from_title": from_thread.title,
                                       "to_thread": recipient_thread.id, "text": text[:280], "actions": []},
                                created_by="nina", shared_members=recipients)
        self._emit_bubble("bubble.created", b)
        return b

    def _run_background_turn(self, thread_id: str, text: str, sender: str | None, *,
                             reply_to: str | None = None, attached: str = "", relayed: bool | None = None) -> None:
        """Tour en tâche de fond dans `thread_id` (canal `session`) ; si `reply_to`, la réponse revient à ce
        fil comme un message de session. Un tour lancé ainsi ne peut pas relancer `ask` (pas de ping-pong)."""
        kernel = self.kernel
        if kernel is None:
            raise ThreadError("noyau non branché")

        def run() -> None:
            try:
                with self.thread_lock(thread_id):
                    turn = kernel.run_turn(TurnInput(relayed=relayed, thread_id=thread_id, user_text=text, channel=SESSION_CHANNEL,
                                                     sender=sender, attached=attached))
                if reply_to:
                    dest = self.threads.get(reply_to)
                    src = self.threads.get(thread_id)
                    if dest is not None and src is not None and turn.reply:
                        block = render_session_message(src.title, turn.reply, self._scrub, reply=True)
                        self._deliver(src, dest, block, turn.reply)
            except Exception:  # noqa: BLE001
                logger.exception("tour de fond dans %s en échec", thread_id)

        self.spawn(run)

    def sweep_expired(self) -> int:
        """Ferme les bulles `notify` ouvertes depuis plus de `notify_ttl_s` (§4 : 10 min). Dans une requête : celles
        du locataire courant. Balayeur de fond (hors scope) : un passage par locataire connu, chacun dans son
        `tenant_scope`, donc sous sa propre RLS (docs/TENANCY.md §4) ; backend mémoire : un passage."""
        tenants = getattr(self.bubbles, "tenants", None)
        if current_tenant_or_none() is not None or tenants is None:
            return self._sweep_expired()
        n = 0
        for tid in tenants():
            try:
                with tenant_scope(tid):
                    n += self._sweep_expired()
            except Exception:  # noqa: BLE001 — un locataire en échec n'arrête pas le balayage des autres
                logger.exception("balayage des notifications en échec pour %s", tid)
        return n

    def _sweep_expired(self) -> int:
        n = 0
        cutoff = self.clock() - self.notify_ttl_s
        for b in self.bubbles.list_open_notify():
            if b.created_at <= cutoff:
                self._close(b.id)
                n += 1
        return n

    # ─────────────────────────────── outils du modèle ───────────────────────────────

    def tool_bubble_update(self, thread_id: str, bubble_id: str, *, title: str | None = None,
                           state: dict[str, Any] | None = None, status: str | None = None) -> Bubble:
        b = self.bubbles.require(bubble_id)
        if b.kind == "approval":
            # Bulle d'une carte : tenue par le noyau seul. Pour le modèle, elle n'existe pas, dans son fil comme ailleurs
            # (classe et texte EXISTANTS, aucun mot nouveau vu par le modèle) ; il n'en voit jamais l'id (les bulles du
            # fil n'entrent pas dans son contexte, bubble_show ne rend que la bulle qu'il crée).
            raise BubbleNotFound(bubble_id)
        if b.thread_id != thread_id:
            raise BubbleForbidden("cette bulle n'appartient pas au fil courant")
        return self.update_from_kernel(bubble_id, title=title, state=state, status=status)

    # ─────────────────────────────── observateur du noyau ───────────────────────────────

    def context_for(self, thread_id: str) -> list[str]:
        return self.threads.drain_context(thread_id)

    @contextmanager
    def waiting(self, thread_id: str) -> Iterator[None]:
        """Une requête attend la réponse du fil `thread_id` (corps d'un `/v1/chat/completions`, flux compris) : le tour
        qui finit pendant ce temps porte `turn.done.waited = true`. Limite : un flux `/v1/events` n'est pas compté (il est
        par membre, pas par fil : il ne dit pas qu'on attend CE tour)."""
        with self._live_guard:
            self._waiting[thread_id] = self._waiting.get(thread_id, 0) + 1
        try:
            yield
        finally:
            with self._live_guard:
                n = self._waiting.get(thread_id, 0) - 1
                if n > 0:
                    self._waiting[thread_id] = n
                else:
                    self._waiting.pop(thread_id, None)

    def turn_started(self, turn: Turn) -> None:
        self._turn_t0[_turn_id(turn)] = self.clock()
        t = self.threads.get(turn.thread_id)
        if t is None:
            t, _ = self.threads.ensure(turn.thread_id, turn.sender, turn.input.text, self.account_lang_of(turn.sender))
        audience = t.audience()
        data: dict[str, Any] = {"thread_id": turn.thread_id, "turn_id": _turn_id(turn)}
        data.update(self._started_message(turn))
        self._emit("turn.started", data, audience)
        self._emit_thread(self.threads.update(turn.thread_id, working=True))

    def _started_message(self, turn: Turn) -> dict[str, Any]:
        """Champs `user_message` (et `truncated`) de `turn.started` : le texte de la personne TEL QUE le fil le garde
        (`turn.input.text`, déjà caviardé à l'entrée par le noyau, puis recaviardé ici comme tout texte publié), borné à
        `STARTED_MESSAGE_BYTES` octets UTF-8 (coupe sur une frontière de caractère, `truncated: true`). Rien pour un
        sous-agent (`<fil>/sa-…`, la consigne vient du modèle), pour un tour écrit par le noyau (`input.origin`
        non vide : carte décidée, page jointe, suite d'une tâche) ni pour un message vide. Jamais le contenu des pièces."""
        if is_subagent_thread(turn.thread_id) or getattr(turn.input, "origin", ""):
            return {}
        text = self._scrub(str(turn.input.text or ""))
        if not text.strip():
            return {}
        raw = text.encode("utf-8")
        if len(raw) <= STARTED_MESSAGE_BYTES:
            return {"user_message": text}
        return {"user_message": raw[:STARTED_MESSAGE_BYTES].decode("utf-8", errors="ignore"), "truncated": True}

    def attachment_skipped(self, turn: Turn, count: int, reason: str) -> None:
        """Images jointes non lues par le modèle (X7, docs/LOKKAL.md §7.6) : `reason` = `no_vision`, `too_small` ou `unreadable`, UN événement par raison."""
        self._emit("attachment.skipped", {"thread_id": turn.thread_id, "turn_id": _turn_id(turn), "count": count,
                                          "reason": reason}, self.thread_audience(turn.thread_id))

    def turn_reasoning(self, turn: Turn, data: dict[str, Any]) -> None:
        """Réflexion d'un appel modèle (drapeau `host_reasoning_stream`, docs/NOKKAN-HOST-API.md §3) : `turn.reasoning`
        `{thread_id, turn_id, call_index, text}`, texte déjà caviardé par le noyau (recaviardé ici, comme tout texte
        publié). Un champ à part : `turn.delta` ne porte jamais de réflexion. Appelé seulement drapeau allumé."""
        self._emit("turn.reasoning", {"thread_id": turn.thread_id, "turn_id": _turn_id(turn),
                                      "call_index": int(data.get("call_index") or 0),
                                      "text": self._scrub(str(data.get("text") or ""))},
                   self.thread_audience(turn.thread_id))

    def question_asked(self, turn: Turn, question: dict[str, Any]) -> None:
        """Question à choix posée par `clarify` (drapeau `host_clarify_options`, docs/NOKKAN-HOST-API.md §1) :
        `question.asked`, avec ses options et l'option « Autre ». Appelé par le noyau seulement quand le drapeau est
        allumé ; textes déjà caviardés par le tableau des questions."""
        self._emit("question.asked", dict(question), self.thread_audience(turn.thread_id))

    def question_closed(self, question: dict[str, Any]) -> None:
        """Question répondue (route, bouton, ou message de la personne) ou remplacée : `question.answered` porte
        `status` (`answered` | `superseded`) et la réponse."""
        self._emit("question.answered", dict(question), self.thread_audience(str(question.get("thread_id") or "")))

    def tool_call(self, turn: Turn, call: ToolCall) -> None:
        self._tool_t0[(turn.thread_id, call.id)] = time.monotonic()
        preview = json.dumps(call.arguments, ensure_ascii=False, sort_keys=True)[:ARGS_PREVIEW_CHARS]
        # §7.4.2 (Nokker Lokkal) : l'effet de CET appel et les arguments, caviardés et bornés, pour que le client
        # terminal montre ce qui part ; `args_preview` reste pour les clients existants.
        spec = None
        try:
            spec = self.kernel.tools.spec(call.name) if self.kernel is not None else None
        except Exception:  # noqa: BLE001 — l'événement part sans l'effet
            spec = None
        effect = call_effect(spec, call.arguments).value
        args = {k: (self._scrub(v)[:TOOL_ARG_CHARS] if isinstance(v, str) else v) for k, v in call.arguments.items()}
        self._emit("tool.call", {"thread_id": turn.thread_id, "turn_id": _turn_id(turn), "call_id": call.id,
                                 "name": call.name, "args_preview": self._scrub(preview), "effect": effect,
                                 "args": args},
                   self.thread_audience(turn.thread_id))

    # Pause et steer (docs/CLIENT-API.md §Pause et steer) : `turn.paused {at: model|tool, tool?}` quand le tour s'arrête
    # VRAIMENT à un point de contrôle, `turn.resumed {at, tool?, paused_ms}` quand il repart, `turn.steered {steer_id}`
    # quand un steer entre dans le contexte, `turn.steer_dropped {steer_id, text}` quand le tour a fini avant.
    def turn_paused(self, turn: Turn, data: dict[str, Any]) -> None:
        self._turn_event("turn.paused", turn, data)

    def turn_resumed(self, turn: Turn, data: dict[str, Any]) -> None:
        self._turn_event("turn.resumed", turn, data)

    def turn_steered(self, turn: Turn, data: dict[str, Any]) -> None:
        self._turn_event("turn.steered", turn, data)

    def mcp_server_unavailable(self, turn: Turn, data: dict[str, Any]) -> None:
        """Un serveur MCP ne répond pas : ses outils sont retirés pour ce tour (`{server, reason}`, raison sans secret)."""
        self._turn_event("mcp.server_unavailable", turn, {"server": str(data.get("server", "")),
                                                          "reason": self._scrub(str(data.get("reason", "")))})

    def route_model_mismatch(self, turn: Turn, data: dict[str, Any]) -> None:
        """Le modèle renvoyé par l'amont n'est pas celui du palier (repli d'un routeur, docs/HOST-EMBED.md §11) :
        `route.model_mismatch` `{tier, model_expected, model_served, call_id, upstream?}`. Information seulement, le tour continue."""
        self._turn_event("route.model_mismatch", turn, {
            "tier": str(data.get("tier", ""))[:40], "model_expected": str(data.get("model_expected", ""))[:200],
            "model_served": str(data.get("model_served", ""))[:200], "call_id": str(data.get("call_id", ""))[:40],
            **({"upstream": str(data["upstream"])[:200]} if data.get("upstream") else {})})

    def turn_class(self, turn: Turn, data: dict[str, Any]) -> None:
        """Classe de données d'un appel vers un palier RESTREINT (docs/DATA-CLASS.md) : `turn.class` `{tier, class, labels, refused}`.
        `labels` = codes fermés (`note`, `marker`, `source`…), JAMAIS un extrait, un marqueur ou un nom de note. Information seulement."""
        self._turn_event("turn.class", turn, {
            "tier": str(data.get("tier", ""))[:40], "class": "standard" if data.get("class") == "standard" else "confidential",
            "labels": [str(c)[:20] for c in (data.get("labels") or [])][:12], "refused": bool(data.get("refused"))})

    def recall_filtered(self, turn: Turn, data: dict[str, Any]) -> None:
        """Notes confidentielles du rappel retirées du contexte d'un palier restreint (docs/DATA-CLASS.md) : `turn.recall_filtered`
        `{count, notice}`. Un nombre et la phrase d'avis, jamais un extrait ni un nom de note. Information seulement."""
        self._turn_event("turn.recall_filtered", turn, {"count": int(data.get("count") or 0),
                                                         "notice": str(data.get("notice", ""))[:200]})

    def route_fallback(self, turn: Turn, data: dict[str, Any]) -> None:
        """Palier demandé indisponible, le noyau a répondu avec un autre (docs/CLIENT-API.md) : `route.fallback`
        `{from, to, reason}` (`reason` courte, caviardée). Information seulement, le tour continue."""
        self._turn_event("route.fallback", turn, {
            "from": str(data.get("from", ""))[:40], "to": str(data.get("to", ""))[:40],
            "reason": self._scrub(str(data.get("reason", "")))[:200]})

    def mcp_required_unavailable(self, turn: Turn, data: dict[str, Any]) -> None:
        """Un serveur MCP INDISPENSABLE à la session (`mcp_required`) ne répond pas : le tour échoue avant le modèle
        (`{servers: [{server, reason}]}`, raisons sans secret). La bulle d'erreur est celle de `turn.done` (même code)."""
        servers = [{"server": str(s.get("server", "")), "reason": self._scrub(str(s.get("reason", "")))}
                   for s in (data.get("servers") or []) if isinstance(s, dict)]
        self._turn_event("mcp.required_unavailable", turn, {"servers": servers})

    def turn_text_toolcall_retry(self, turn: Turn, data: dict[str, Any]) -> None:
        """Le modèle a écrit un appel d'outil en texte : le noyau relance l'appel UNE fois (`turn.text_toolcall_retry`
        `{thread_id, turn_id, kind}`, `kind` = `tool_input` | `appel_outil`). Jamais le contenu. Information seulement."""
        self._turn_event("turn.text_toolcall_retry", turn, {"kind": str(data.get("kind", ""))[:20]})

    def turn_truncated(self, turn: Turn, data: dict[str, Any]) -> None:
        """Réponse coupée par la limite de longueur, relances épuisées : `turn.truncated` `{thread_id, turn_id, reasoning,
        retries}` (`reasoning` : la réflexion était active, le tour échoue en `length_truncated` sans afficher le texte).
        Une fois par tour, information seulement."""
        self._turn_event("turn.truncated", turn, {"reasoning": bool(data.get("reasoning")),
                                                  "retries": int(data.get("retries") or 0)})

    def tool_loop_guard(self, turn: Turn, data: dict[str, Any]) -> None:
        """Garde-fou contre les boucles d'outils de lecture (docs/HOST-EMBED.md §14) : `tool.loop_guard`
        `{thread_id, turn_id, tool, n, action}` (`action` = `note` | `suspend`) ; jamais d'argument ni de résultat."""
        self._turn_event("tool.loop_guard", turn, {"tool": str(data.get("tool", ""))[:80], "n": int(data.get("n") or 0),
                                                   "action": str(data.get("action", ""))})

    def turn_steer_dropped(self, turn: Turn, data: dict[str, Any]) -> None:
        self._turn_event("turn.steer_dropped", turn, data)

    def _turn_event(self, event_type: str, turn: Turn, data: dict[str, Any]) -> None:
        self._emit(event_type, {"thread_id": turn.thread_id, "turn_id": _turn_id(turn), **data},
                   self.thread_audience(turn.thread_id))

    def tool_input_delta(self, turn: Turn, data: dict[str, Any]) -> None:
        """Écriture en direct (X22, docs/BUBBLES.md §6 et §10.7) : ce que le modèle est en train d'écrire dans les
        arguments de `write_file`/`patch`/`page_create`, texte déjà caviardé avec retenue par le noyau
        (`core/live_input.py`). Rien n'est écrit : le `tool.result` du même `call_id` clôt le bloc. Le fichier d'une
        page du fil passe sa bulle `artifact` « en cours d'écriture » (`state.writing`), jusqu'au recalage."""
        tid = _turn_id(turn)
        event = {"thread_id": turn.thread_id, "turn_id": tid, **data}
        self._emit("tool.input.delta", event, self.thread_audience(turn.thread_id))
        call_id = str(data.get("call_id") or "")
        if not call_id:
            return
        if data.get("discarded"):
            self._clear_live(turn.thread_id, call_id)
            return
        path = data.get("path")
        if self.pages is None or data.get("name") not in ("write_file", "patch") or not path:
            return
        try:
            self._mark_writing(turn, call_id, str(data["name"]), str(path))
        except Exception:  # noqa: BLE001 — la bulle ne suit pas, le direct du chat continue
            logger.debug("bulle artifact non passée en écriture", exc_info=True)

    def _mark_writing(self, turn: Turn, call_id: str, name: str, path: str) -> None:
        from nokker.pages.tools import _relative
        from nokker.tools.checkpoints import WORKSPACE_MOUNT

        meta = self.pages.by_path(turn.thread_id, _relative(path, WORKSPACE_MOUNT))
        if meta is None:
            return
        for b in self.bubbles.list_thread(turn.thread_id):
            if (b.kind != "artifact" or b.closed_at is not None or (b.origin or {}).get("mode") == "copy"
                    or (b.state or {}).get("page_id") != meta.page_id):
                continue
            if ((b.state or {}).get("writing") or {}).get("call_id") == call_id:
                continue  # déjà « en cours d'écriture » pour cet appel : le texte suit par `tool.input.delta`
            writing = {"call_id": call_id, "turn_id": _turn_id(turn), "name": name, "since": self.clock()}
            self.update_from_kernel(b.id, state={**(b.state or {}), "writing": writing}, status="working")
            with self._live_guard:
                self._live_writes.setdefault((turn.thread_id, call_id), set()).add(b.id)
            self._turn_artifacts.setdefault(_turn_id(turn), set()).add(b.id)

    def _clear_live(self, thread_id: str, call_id: str) -> None:
        """Recalage sur la version enregistrée : `writing` retiré si c'est encore CET appel qui écrit (un `write_file`
        exécuté a déjà remplacé l'état par la nouvelle version ; un refus, une carte ou un abandon le laisse)."""
        with self._live_guard:
            ids = self._live_writes.pop((thread_id, call_id), set())
        for bid in ids:
            try:
                b = self.bubbles.get(bid)
                st = dict(b.state or {}) if b is not None else {}
                if b is None or (st.get("writing") or {}).get("call_id") != call_id:
                    continue
                st.pop("writing", None)
                self.update_from_kernel(bid, state=st)
            except Exception:  # noqa: BLE001 — bulle fermée ou retirée entre-temps
                logger.debug("bulle artifact %s non recalée", bid, exc_info=True)

    def tool_result(self, turn: Turn, call: ToolCall, result: ToolResult, ms: int) -> None:
        self._tool_t0.pop((turn.thread_id, call.id), None)
        self._clear_live(turn.thread_id, call.id)
        data: dict[str, Any] = {"thread_id": turn.thread_id, "turn_id": _turn_id(turn), "call_id": call.id,
                                "name": call.name, "ok": not result.is_error, "ms": ms, "is_error": result.is_error,
                                "preview": self._scrub(result.content or "")[:TOOL_PREVIEW_CHARS]}
        if getattr(result, "reason", None):  # refus d'office : motif stable (`plan_mode`…), hors du texte du modèle
            data["reason"] = result.reason
        if getattr(result, "refused", False):  # refus d'une porte : l'hôte lit `status`, pas `ok` (le modèle garde son résultat)
            data["status"] = "refused"
            label = _known_rule_label(getattr(result, "reason", None))
            if label:  # libellé gelé de la règle (langue de la requête) : absent si la règle n'en a pas, jamais une chaîne vide
                data["reason_label"] = label
        if getattr(result, "decision_reason", None):  # carte refusée PENDANT le tour, avec le motif de la personne (`reason` = declined)
            data["decision_reason"] = self._scrub(result.decision_reason)
        self._emit("tool.result", data, self.thread_audience(turn.thread_id))

    def direct_result(self, thread_id: str, approval_id: str, name: str, content: str, is_error: bool,
                      owner: str | None = None) -> None:
        """Résultat d'un appel direct du propriétaire décidé sur une carte (POST /v1/local/tools/call, §7.4.8) : le
        contenu entier (le client terminal l'affiche tel quel), caviardé comme le reste. Un fil sans tour encore n'a pas
        d'audience au hub : l'événement va alors au propriétaire qui a décidé (sinon personne ne le reçoit)."""
        self._emit("tool.result", {"thread_id": thread_id, "approval_id": approval_id, "name": name,
                                   "ok": not is_error, "is_error": is_error, "content": self._scrub(content or ""),
                                   "preview": self._scrub(content or "")[:TOOL_PREVIEW_CHARS]},
                   self.thread_audience(thread_id) or ({owner} if owner else set()))

    def approval_result(self, thread_id: str, turn_index: int, call_id: str | None, approval_id: str, name: str,
                        content: str, is_error: bool, ms: int | None = None, owner: str | None = None,
                        refused_reason: str | None = None, decision_reason: str | None = None) -> None:
        """Sortie d'un outil exécuté après sa carte (`ApprovalExecutor`, docs/LOKKAL.md §7.4.9) : `tool.result` du MÊME
        `call_id` que l'appel resté « en attente » dans le tour qui a posé la carte, avec `approval_id` ; le client le
        ferme avec la vraie sortie. `turn_id` = ce tour-là. Caviardé et tronqué comme un `tool.result` de la boucle ;
        même repli d'audience que `direct_result` (fil encore sans tour au hub : le propriétaire qui a décidé)."""
        data: dict[str, Any] = {"thread_id": thread_id, "turn_id": f"{thread_id}:{turn_index}",
                                "approval_id": approval_id, "name": name, "ok": not is_error, "is_error": is_error,
                                "preview": self._scrub(content or "")[:TOOL_PREVIEW_CHARS]}
        if call_id:
            data["call_id"] = call_id
            self._clear_live(thread_id, call_id)
        if ms is not None:
            data["ms"] = ms
        if refused_reason:  # carte refusée par la personne (n°27 b) : l'hôte lit `status`/`reason`, comme un refus de porte
            data["status"], data["reason"] = "refused", refused_reason
            if decision_reason:  # motif donné par la personne avec le refus (champ distinct : `reason` vaut « declined »)
                data["decision_reason"] = self._scrub(decision_reason)
        self._emit("tool.result", data, self.thread_audience(thread_id) or ({owner} if owner else set()))

    def _emit_app(self, turn: Turn, call: ToolCall, app: dict[str, Any]) -> None:
        """MCP Apps (drapeau `mcp_apps`, docs/MCP-NEXT.md §3) : `tool.app` porte l'interface `ui://` d'un outil au
        client, avec sa provenance et ses contraintes. L'app est enregistrée (`app_id`) pour ses `tools/call`, qui
        repassent par les portes du noyau. Tout le texte est caviardé comme le reste du flux."""
        reg = getattr(self.kernel, "mcp_apps", None) if self.kernel is not None else None
        if reg is None:
            return
        from nokker.tenancy.context import current_tenant_or_none

        rec = reg.register(tenant=current_tenant_or_none(), thread_id=turn.thread_id, server=str(app.get("server")),
                           tool=call.name, call_id=call.id)
        data = {**_scrub_deep(app, self._scrub), "thread_id": turn.thread_id, "turn_id": _turn_id(turn),
                "call_id": call.id, "app_id": rec.app_id}
        self._emit("tool.app", data, self.thread_audience(turn.thread_id))

    def tool_executed(self, turn: Turn, call: ToolCall, spec: ToolSpec | None, result: ToolResult) -> str | None:
        if getattr(result, "app", None):
            try:
                self._emit_app(turn, call, result.app)
            except Exception:  # noqa: BLE001 — une app non affichée ne casse pas le tour
                logger.exception("tool.app non émis")
        if call.name == "todo" and call.arguments.get("todos") is not None and not result.is_error:
            self._emit_todo(turn.thread_id, result.content)
        if self.show_me is not None and call.name == "point_at" and not result.is_error:
            return self._pointer_shown(turn)
        t0 = self._tool_t0.get((turn.thread_id, call.id))
        took_ms = int((time.monotonic() - t0) * 1000) if t0 is not None else None
        produced = self.producers.produce(call, spec, result, took_ms)
        if produced is None:
            return None
        if self.threads.get(turn.thread_id) is None:
            self.threads.ensure(turn.thread_id, turn.sender, turn.input.text, self.account_lang_of(turn.sender))
        if produced.kind == "artifact":  # une bulle par page et par fil (docs/BUBBLES.md §10.2)
            page_id = produced.state.get("page_id")
            same = next((b for b in self.bubbles.list_thread(turn.thread_id)
                         if b.kind == "artifact" and b.closed_at is None and (b.origin or {}).get("mode") != "copy"
                         and (b.state or {}).get("page_id") == page_id), None)
            self._turn_artifacts.setdefault(_turn_id(turn), set())
            if same is not None:
                b = self.update_from_kernel(same.id, state=produced.state, status="working")
                self._turn_artifacts[_turn_id(turn)].add(b.id)
                return f"\n[bulle {b.id} (artifact) mise à jour : version {produced.state.get('version')}]"
        if produced.kind == "cast":  # une bulle par affichage (docs/SCREEN-CAST.md §7)
            cast_id = produced.state.get("cast_id")
            same = next((b for b in self.bubbles.list_thread(turn.thread_id)
                         if b.kind == "cast" and b.closed_at is None
                         and (b.state or {}).get("cast_id") == cast_id), None)
            if same is not None:
                b = self.update_from_kernel(same.id, state=produced.state, status=produced.status)
                from nokker.cast.texts import BUBBLE_UPDATED

                return BUBBLE_UPDATED.format(id=b.id)
        if produced.kind == "screen":  # une bulle par écran : une retouche met la même bulle à jour (docs/SCREENS.md)
            screen_id = produced.state.get("screen_id")
            same = next((b for b in self.bubbles.list_thread(turn.thread_id)
                         if b.kind == "screen" and b.closed_at is None
                         and (b.state or {}).get("screen_id") == screen_id), None)
            if same is not None:
                b = self.update_from_kernel(same.id, state=produced.state, status=produced.status)
                from nokker.screens.texts import BUBBLE_UPDATED as SCREEN_UPDATED

                return SCREEN_UPDATED.format(id=b.id, version=produced.state.get("version"))
        prev_id = self._turn_search.get(_turn_id(turn)) if produced.kind == "search" else None
        prev = self.bubbles.get(prev_id) if prev_id else None
        if prev is not None and prev.closed_at is None:
            b = self.update_from_kernel(prev.id, state=_merge_search(prev.state, produced.state))
            try:
                self.producers.after_create(b)
            except Exception:  # noqa: BLE001
                logger.exception("request_previews a levé")
            return f"\n[résultats ajoutés à la bulle {b.id} (search) de ce tour]"
        b = self.bubbles.create(thread_id=turn.thread_id, kind=produced.kind, title=produced.title,
                                state=produced.state, status=produced.status, actions=produced.actions,
                                created_by="nina")
        self._emit_bubble("bubble.created", b)
        if b.kind == "search":
            self._turn_search[_turn_id(turn)] = b.id
        if b.kind == "artifact":
            self._turn_artifacts.setdefault(_turn_id(turn), set()).add(b.id)
        try:
            self.producers.after_create(b)
        except Exception:  # noqa: BLE001 — un aperçu en panne ne casse pas le tour
            logger.exception("request_previews a levé")
        return f"\n[bulle {b.id} ({b.kind}) affichée dans le fil — bubble_update pour la modifier]"

    def _emit_todo(self, thread_id: str, content: str) -> None:
        """`todo.updated {thread_id, items}` (docs/LOKKAL.md §7.4.8) quand le modèle ÉCRIT le plan de travail : la liste
        complète après l'écriture (déjà caviardée par la boucle), comme la rend `todo` en lecture."""
        try:
            items = json.loads(content or "{}").get("todos")
        except (ValueError, AttributeError):
            return
        if isinstance(items, list):
            self._emit("todo.updated", {"thread_id": thread_id, "items": items}, self.thread_audience(thread_id))

    def _refused(self, turn: Turn) -> bool:
        """Au moins un effet refusé d'office pendant le tour : refus d'une porte (règle deny, mode plan, hardline,
        invariant), ou carte du tour déjà rejetée (client sans surveillance `-p`, qui refuse toute carte)."""
        if any(v.gate is Gate.ACTION and v.decision is Decision.DENY for v in turn.verdicts):
            return True
        approvals = getattr(self.kernel, "approvals", None) if self.kernel is not None else None
        if approvals is None or not turn.approval_ids:
            return False
        for aid in turn.approval_ids:
            try:
                a = approvals.get(aid)
            except Exception:  # noqa: BLE001 — un magasin de cartes en panne ne casse pas la fin du tour
                logger.debug("carte %s illisible", aid, exc_info=True)
                continue
            if a is not None and a.status == "rejected":
                return True
        return False

    def turn_stream(self, turn: Turn) -> _BusStream:
        """Puits du bus pour UN tour (`turn.chunk`, `turn.thinking`, docs/CLIENT-API.md) : appelé par le noyau, drapeau
        `Kernel.bus_chunks`. Il ne reçoit que des morceaux DÉJÀ caviardés par `ScrubbedDeltas`."""
        with self._live_guard:  # UN puits par tour : `seq` croît sur tous ses appels modèle, pas par appel
            return self._turn_bus.setdefault(_turn_id(turn), _BusStream(self, turn))

    def turn_done(self, turn: Turn) -> None:
        audience = self.thread_audience(turn.thread_id)
        tid = _turn_id(turn)
        self._turn_search.pop(tid, None)
        with self._live_guard:
            self._turn_bus.pop(tid, None)  # appels jamais exécutés (annulés, abandonnés) : leurs bulles se recalent aussi
            left = [cid for (th, cid) in self._live_writes if th == turn.thread_id]
        for cid in left:
            self._clear_live(turn.thread_id, cid)
        for bid in self._turn_artifacts.pop(tid, set()):  # la page a fini de bouger pour ce tour
            try:
                self.update_from_kernel(bid, status="done")
            except Exception:  # noqa: BLE001 — bulle fermée ou retirée entre-temps
                logger.debug("bulle artifact %s non close", bid, exc_info=True)
        if turn.reply:
            self._emit("turn.delta", {"thread_id": turn.thread_id, "turn_id": tid, "text": turn.reply}, audience)
        prompt = sum(c.usage.prompt for c in turn.calls)
        completion = sum(c.usage.completion for c in turn.calls)
        chf = [c.chf for c in turn.calls if c.chf is not None]
        data: dict[str, Any] = {"thread_id": turn.thread_id, "turn_id": tid,
                                "usage": {"prompt_tokens": prompt, "completion_tokens": completion,
                                          "total_tokens": prompt + completion}}
        if turn.calls:
            data["tier"] = turn.calls[-1].tier.value
        if chf:
            data["cost_chf"] = round(sum(chf), 6)
        if turn.failure:  # le tour a échoué (D7) : code stable + message caviardé
            data["error"] = {"code": str(turn.failure.get("code") or "internal_error"),
                             "message": self._scrub(failure_person_text(turn.failure, getattr(turn, "lang", None) or None))[:500]}
            if turn.failure.get("retry_at"):  # quota d'inférence atteint (`quota_exceeded`) : fin de la période, ISO 8601 UTC
                data["error"]["retry_at"] = str(turn.failure["retry_at"])
            if "retry" in turn.failure:  # refus de plafond de session (docs/NOKKAN-HOST-API.md §2) : ne pas réessayer
                data["error"]["retry"] = bool(turn.failure["retry"])
                if turn.failure.get("limit"):
                    data["error"]["limit"] = str(turn.failure["limit"])
        if turn.fallback:  # repli de palier (Deep -> Ship) : additif, absent sans repli
            data["fallback"] = {"from": str(turn.fallback.get("from", "")), "to": str(turn.fallback.get("to", ""))}
        if turn.notice:  # ligne d'état pour la personne, affichée à part par le client ; jamais dans `reply` ni l'historique
            data["notice"] = turn.notice
        t0 = self._turn_t0.pop(tid, None)
        if t0 is not None:  # durée mesurée du tour (additif ; absente si le début n'a pas été vu)
            data["duration_s"] = round(max(0.0, self.clock() - t0), 1)
        with self._live_guard:
            data["waited"] = self._waiting.get(turn.thread_id, 0) > 0  # un client attendait la réponse (additif)
        data["origin_kind"] = self._origin_kind(turn)  # d'où vient le tour : sans contenu, pour les notifications de fin
        if turn.error == "cancelled":
            data["cancelled"] = True
        if self._refused(turn):
            data["refused"] = True
        # Le coût part AVANT `turn.done` : un client qui cesse d'écouter à `turn.done` (mode non interactif) l'a déjà.
        self._emit_turn_cost(turn, tid, audience)
        self._emit("turn.done", data, audience)
        if self.threads.get(turn.thread_id) is not None:
            self._emit_thread(self.threads.update(turn.thread_id, working=False, last_snippet=turn.reply or ""))
        if self.autotitle is not None:  # titre automatique du fil : fil de fond borné, le tour ne l'attend jamais
            try:
                self.autotitle.after_turn(turn)
            except Exception:  # noqa: BLE001 — un titre manqué ne casse jamais la fin du tour
                logger.exception("titre automatique non lancé")

    def _origin_kind(self, turn: Turn) -> str:
        """D'où vient le tour, en un mot de la liste fermée `docs/NOTIFY-RULES.md` (`turn.done.origin_kind`) : le fil d'un
        passage d'agent (`agent`) ; sinon le canal du tour, et pour le canal `api` la surface déclarée par le client
        (`web`, `pwa`, `cli`, `acp`, `vscode`) ; `api` quand le client n'a rien déclaré (terminal, script, sonde, banc :
        indistinguables d'une requête directe). Un canal interne (automate, objectif, forge…) garde son nom."""
        t = self.threads.get(turn.thread_id)
        if t is not None and (t.origin or {}).get("kind") == "agent":
            return "agent"
        channel = str(getattr(turn, "channel", "") or "") or "api"
        if channel == "api":
            from nokker.core.self_context import normalize_surface

            return normalize_surface(getattr(turn, "surface", None)) or "api"
        return channel[:32]

    def _price_catalog(self) -> Any:
        if self.prices is None:
            self.prices = getattr(getattr(self.kernel, "ledger", None), "prices", None) or load_prices()
        return self.prices

    def _emit_turn_cost(self, turn: Turn, tid: str, audience: set[str]) -> None:
        """`turn.cost` (X2), juste avant `turn.done`. Un tour de sous-agent ne publie rien : ses appels comptent dans le tour
        du fil de session qui l'a lancé (un tour humain = un `turn.cost`, sous-agents compris)."""
        try:
            if is_subagent_thread(turn.thread_id):
                with self._cost_guard:
                    self._subagent_calls.setdefault(root_thread(turn.thread_id), []).extend(
                        row_from_call(c) for c in turn.calls)
                return
            with self._cost_guard:
                children = self._subagent_calls.pop(turn.thread_id, [])
            body = turn_cost(turn.calls, self._price_catalog(), subagents=children)
        except Exception:  # noqa: BLE001 — un coût manqué ne casse jamais la fin du tour
            logger.exception("turn.cost non calculé")
            return
        self._emit("turn.cost", {"thread_id": turn.thread_id, "turn_id": tid, **body}, audience)


__all__ = ["NOTIFY_TTL_S", "SESSION_CHANNEL", "BubbleHub"]
