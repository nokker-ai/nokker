"""nokker/tools/ssh_session.py — la carte de SESSION en lecture seule (docs/SSH-SESSION-CARD.md ; drapeau
`local.ops.diag_session`, ÉTEINT par défaut).

Ce module porte l'état et les bornes ; la grammaire des commandes est dans `ssh_grammar.py`, le câblage (outils,
plancher, exécution) dans `ssh.py`.

  - `DiagConfig` : le bloc `local.ops.diag_session`, validé au démarrage (une erreur de configuration = arrêt) ;
  - `DiagSessions` : les fenêtres, EN MÉMOIRE du noyau (bornées, jamais écrites : un redémarrage les efface), liées au
    fil ET à ses hôtes ; échéance et décompte vérifiés avant CHAQUE exécution, horloge injectable ;
  - `scrub_output` : caviardage de la sortie d'une commande avant qu'elle n'atteigne le modèle ;
  - `card_target` : la cible de la carte (hôtes, durée, maximum, commandes admises, raison caviardée).

Une fenêtre n'ouvre rien de plus que la grammaire : elle dispense seulement de la carte PAR COMMANDE pour les
commandes que la grammaire admet, sur les hôtes de la carte.
"""
from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from nokker.core import ssh_session_texts as T
from nokker.tools.ssh_grammar import (
    COMMAND_NAMES,
    DEFAULT_PATHS_ALLOW,
    DEFAULT_PATHS_DENY,
    Policy,
    check_config_path,
)

SESSION_RULE = "ops:prod:session"  # carte forte, clé d'appareil (`ssh.is_prod_card`), jamais « toujours », jamais relue
EVENT = "ssh.session"
HARD_MAX_MINUTES = 120
MAX_HOSTS = 8
MAX_REASON = 300
MAX_WINDOWS = 256
MAX_GRANTS = 512
MAX_REFUSED = 64
GRANT_TTL_S = 900.0
_KEYS = {"enabled", "minutes_default", "minutes_max", "max_commands", "output_bytes", "command_timeout_s",
         "paths_allow", "paths_deny", "db_allow", "over_user_ask"}


def _int(d: dict[str, Any], key: str, default: int, lo: int, hi: int) -> int:
    v = d.get(key, default)
    if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
        raise ValueError(f"local.ops.diag_session.{key} : un entier de {lo} à {hi}, reçu {v!r}")
    return v


def _paths(d: dict[str, Any], key: str, *, allow: bool) -> tuple[str, ...]:
    v = d.get(key, [])
    if not isinstance(v, list) or len(v) > 100:
        raise ValueError(f"local.ops.diag_session.{key} : une liste de chemins (100 au plus)")
    return tuple(check_config_path(e, allow=allow) for e in v)


@dataclass(frozen=True)
class DiagConfig:
    """Valeurs validées. `policy` : défauts NON retirables + listes de l'opérateur (qui s'ajoutent)."""

    minutes_default: int = 30
    minutes_max: int = 120
    max_commands: int = 100
    output_bytes: int = 65536
    command_timeout_s: int = 30
    over_user_ask: bool = False  # vrai : dans une fenêtre ouverte, une lecture admise passe malgré un `ask` de l'UTILISATEUR
    policy: Policy = field(default_factory=Policy)

    @classmethod
    def from_setting(cls, setting: Any) -> DiagConfig | None:
        """`None` si éteint (absent, `false`, `{enabled: false}`) ; sinon la configuration validée ; `ValueError` si
        invalide (le noyau ne démarre pas : jamais de repli silencieux vers une valeur plus large)."""
        if setting is None or setting is False:
            return None
        if setting is True:
            setting = {"enabled": True}
        if not isinstance(setting, dict):
            raise ValueError("local.ops.diag_session : un objet {enabled, minutes_default, …}")
        unknown = set(setting) - _KEYS
        if unknown:
            raise ValueError(f"local.ops.diag_session : clé inconnue {sorted(unknown)}")
        enabled = setting.get("enabled", False)
        if not isinstance(enabled, bool):
            raise ValueError("local.ops.diag_session.enabled : true ou false")
        over = setting.get("over_user_ask", False)
        if not isinstance(over, bool):
            raise ValueError("local.ops.diag_session.over_user_ask : true ou false")
        mx = _int(setting, "minutes_max", 120, 1, HARD_MAX_MINUTES)
        cfg = cls(minutes_default=_int(setting, "minutes_default", min(30, mx), 1, mx), minutes_max=mx,
                  max_commands=_int(setting, "max_commands", 100, 1, 500),
                  output_bytes=_int(setting, "output_bytes", 65536, 1024, 1_048_576),
                  command_timeout_s=_int(setting, "command_timeout_s", 30, 1, 120), over_user_ask=over,
                  policy=Policy(allow=(*DEFAULT_PATHS_ALLOW, *_paths(setting, "paths_allow", allow=True)),
                                deny=(*DEFAULT_PATHS_DENY, *_paths(setting, "paths_deny", allow=False)),
                                db_allow=_paths(setting, "db_allow", allow=True)))
        return cfg if enabled else None

    def minutes_for(self, asked: object) -> int:
        if asked is None:
            return self.minutes_default
        if isinstance(asked, bool) or not isinstance(asked, int) or asked < 1:
            raise ValueError("minutes : un entier positif")
        return min(asked, self.minutes_max)


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def clean_reason(text: object, known: Any = None) -> str:
    """La raison du modèle, pour la carte : une ligne, sans caractère de contrôle, bornée, CAVIARDÉE."""
    s = text if isinstance(text, str) else ""
    s = " ".join("".join(c if c.isprintable() else " " for c in s).split())[:MAX_REASON]
    try:
        from nokker.qa.secrets import redact

        s = redact(s, known).text
    except Exception:  # noqa: BLE001 — jamais d'échec d'affichage, mais jamais de texte non caviardé non plus
        s = "[secret:masqué]" if s else s
    return s


@dataclass
class Window:
    thread_id: str
    hosts: tuple[str, ...]
    opened: float
    until: float
    max: int
    used: int = 0
    reason: str = ""
    channel: str = ""  # canal du tour qui l'a ouverte : la dispense ne vaut que pour ce canal (vide = jamais de dispense)
    # Refus déjà donnés avec une forme admise dans CETTE fenêtre (hôte, commande normalisée) : le second essai à l'identique
    # suit le chemin normal (une carte). Borné ; ne compte pas dans `max`.
    refused: set = field(default_factory=set)

    def view(self) -> dict[str, Any]:
        return {"hosts": list(self.hosts), "until": iso(self.until), "used": self.used, "max": self.max}


class ActiveWindow(Exception):
    def __init__(self, window: Window) -> None:
        super().__init__("session déjà ouverte")
        self.window = window


@dataclass
class DiagSessions:
    """Les fenêtres de diagnostic : en mémoire, par fil (un sous-agent `<fil>/sa-…` a celle de son fil), jamais écrites.
    `clock` : secondes (injectable pour les tests) ; `emit(nom, charge)` : événement `ssh.session`, SANS contenu de
    commande."""

    cfg: DiagConfig
    clock: Callable[[], float] = time.time
    emit: Callable[[str, dict[str, Any]], None] | None = None
    _w: dict[str, Window] = field(default_factory=dict, init=False, repr=False)
    _grants: dict[tuple[str, str, str], tuple[int, float]] = field(default_factory=dict, init=False, repr=False)
    _lock: threading.RLock = field(default_factory=threading.RLock, init=False, repr=False)

    @staticmethod
    def thread_key(thread_id: str) -> str:
        return (thread_id or "").split("/sa-", 1)[0]

    def _publish(self, state: str, w: Window) -> None:
        if self.emit is None:
            return
        try:
            self.emit(EVENT, {"thread_id": w.thread_id, "state": state, **w.view()})
        except Exception:  # noqa: BLE001 — un abonné défaillant ne touche pas à la fenêtre
            pass

    def _drop(self, key: str, state: str) -> Window | None:
        # Les dispenses déjà posées par le plancher RESTENT (jusqu'à leur délai) : une commande dispensée dont la fenêtre
        # prend fin avant l'exécution trouve sa dispense, constate la fin (`take` : « ended ») et n'est pas lancée ;
        # sans elle, elle repartirait sur le chemin normal, tel quel.
        w = self._w.pop(key, None)
        if w is not None:
            self._publish(state, w)
        return w

    def _fresh(self, key: str) -> Window | None:
        """La fenêtre du fil si elle est encore valable ; une fenêtre échue est retirée (événement `expired`)."""
        w = self._w.get(key)
        if w is None:
            return None
        if self.clock() >= w.until:
            self._drop(key, "expired")
            return None
        if w.used >= w.max:
            self._drop(key, "exhausted")
            return None
        return w

    def get(self, thread_id: str) -> Window | None:
        with self._lock:
            return self._fresh(self.thread_key(thread_id))

    def open(self, thread_id: str, hosts: list[str], minutes: int, reason: str, channel: str = "") -> Window:
        """Ouvre UNE fenêtre ; refuse (`ActiveWindow`) s'il y en a une valable : elle ne se prolonge pas, le modèle
        ne la remplace pas (il doit la fermer, puis obtenir une nouvelle carte)."""
        key = self.thread_key(thread_id)
        with self._lock:
            live = self._fresh(key)
            if live is not None:
                raise ActiveWindow(live)
            while len(self._w) >= MAX_WINDOWS:  # bornée : la plus ancienne part
                self._drop(next(iter(self._w)), "closed")
            now = self.clock()
            for g in [g for g in self._grants if g[0] == key]:  # une dispense d'une fenêtre passée ne vaut pas pour la nouvelle
                self._grants.pop(g, None)
            w = Window(thread_id=key, hosts=tuple(dict.fromkeys(hosts)), opened=now,
                       until=now + min(minutes, self.cfg.minutes_max) * 60.0, max=self.cfg.max_commands,
                       reason=reason, channel=str(channel or ""))
            self._w[key] = w
            self._publish("opened", w)
            return w

    def close(self, thread_id: str) -> Window | None:
        with self._lock:
            key = self.thread_key(thread_id)
            self._fresh(key)
            return self._drop(key, "closed")

    # ── dispense de carte, commande par commande ──
    def admits(self, thread_id: str, host: str, channel: str = "") -> Window | None:
        """La fenêtre qui couvre `host` pour ce fil ET ce canal, ou None (autre fil, autre hôte, échue, épuisée, canal différent de celui qui l'a ouverte, absent ou inconnu)."""
        with self._lock:
            w = self._fresh(self.thread_key(thread_id))
            if w is None or host not in w.hosts or not channel or not w.channel or channel != w.channel:
                return None
            return w

    def first_refusal(self, thread_id: str, host: str, command: str) -> bool:
        """Vrai la PREMIÈRE fois que cette commande (même hôte, mêmes mots) est refusée avec une forme dans la fenêtre ouverte ;
        faux ensuite (le modèle redemande à l'identique : le chemin normal, une carte) et si la fenêtre n'est plus ouverte."""
        key = (host, " ".join(command.split()))
        with self._lock:
            w = self._fresh(self.thread_key(thread_id))
            if w is None or host not in w.hosts or key in w.refused:
                return False
            if len(w.refused) >= MAX_REFUSED:
                return False  # borne atteinte : plus de refus guidés dans cette fenêtre, la carte
            w.refused.add(key)
            return True

    def grant(self, thread_id: str, host: str, command: str) -> None:
        """Le plancher a dit ALLOW pour CETTE commande : une dispense à usage unique, que `take` consomme."""
        with self._lock:
            now = self.clock()
            for k in [k for k, (_, t) in self._grants.items() if now - t > GRANT_TTL_S]:
                self._grants.pop(k, None)
            while len(self._grants) >= MAX_GRANTS:
                self._grants.pop(next(iter(self._grants)))
            k = (self.thread_key(thread_id), host, command)
            n, _ = self._grants.get(k, (0, 0.0))
            self._grants[k] = (min(n + 1, 4), now)

    def take(self, thread_id: str, host: str, command: str) -> tuple[str, Window | None, str]:
        """À l'exécution, AVANT de lancer : ("none", None, "") si le plancher n'a rien dispensé (chemin normal, déjà
        décidé par une carte) ; ("ok", fenêtre, "") et le décompte avance ; ("ended", None, motif) si la fenêtre n'est
        plus valable : la commande n'est PAS lancée."""
        with self._lock:
            key = self.thread_key(thread_id)
            g = (key, host, command)
            n, _ = self._grants.get(g, (0, 0.0))
            if n <= 0:
                return "none", None, ""
            if n == 1:
                self._grants.pop(g, None)
            else:
                self._grants[g] = (n - 1, self.clock())
            w = self._w.get(key)
            if w is None:
                return "ended", None, "closed"
            if self.clock() >= w.until:
                self._drop(key, "expired")
                return "ended", None, "expired"
            if w.used >= w.max:
                self._drop(key, "exhausted")
                return "ended", None, "exhausted"
            if host not in w.hosts:
                return "ended", None, "closed"
            w.used += 1
            if w.used >= w.max:  # la dernière commande autorisée : la fenêtre se referme après elle
                self._drop(key, "exhausted")
            return "ok", w, ""


_WHY = {"expired": T.WHY_EXPIRED, "exhausted": T.WHY_EXHAUSTED, "closed": T.WHY_CLOSED}


def why_text(code: str) -> str:
    return T.pick(_WHY.get(code, T.WHY_CLOSED))


# ── la carte ──
_active_cfg: DiagConfig | None = None


def configure(cfg: DiagConfig | None) -> None:
    """Pose la configuration lue par l'extracteur de cible (`approvals/target.py`), sans état propre : valeurs par
    défaut du module quand aucune n'est posée."""
    global _active_cfg
    _active_cfg = cfg


def commands_text() -> str:
    return ", ".join(COMMAND_NAMES)


def card_fields(arguments: dict[str, Any], cfg: DiagConfig | None = None, known: Any = None) -> dict[str, str]:
    cfg = cfg or _active_cfg or DiagConfig()
    hosts = arguments.get("hosts")
    names = [h for h in hosts if isinstance(h, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", h)] \
        if isinstance(hosts, list) else []
    try:
        minutes = cfg.minutes_for(arguments.get("minutes"))
    except ValueError:
        minutes = cfg.minutes_default
    return {"hosts": ", ".join(dict.fromkeys(names)) or "?", "minutes": str(minutes), "max": str(cfg.max_commands),
            "commands": commands_text(), "reason": clean_reason(arguments.get("reason"), known)}


def card_target(arguments: dict[str, Any]) -> str | None:
    """Cible de la carte `ssh_session_open` (extracteur de `approvals/target.py`) : hôtes, durée, maximum, commandes
    admises, raison caviardée. Jamais tronquée par l'appelant (la raison vient en dernier et est déjà bornée)."""
    if not isinstance(arguments, dict) or not isinstance(arguments.get("hosts"), list):
        return None
    return T.pick(T.TARGET).format(**card_fields(arguments))


# ── caviardage de la sortie ──
_PEM = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)", re.S)
_AUTH = re.compile(r"(?i)(authorization\s*[:=]\s*)(?:(?:bearer|basic|token|digest)\s+)?[^\s\"',;]+")
_KV = re.compile(r"(?i)\b([A-Za-z0-9_.-]*(?:password|passwd|passphrase|secret|token|api[_-]?key|access[_-]?key|"
                 r"private[_-]?key)[A-Za-z0-9_.-]*)(\s*[=:]\s*)(\"[^\"\n]*\"|'[^'\n]*'|[^\s,;&\"']+)")
_TOKENS = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|xox[abprs]-[A-Za-z0-9-]{10,}|"
                     r"sk-[A-Za-z0-9_-]{20,}|AKIA[0-9A-Z]{16}|eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,})")
MASK = "[secret:masqué]"


def scrub_output(text: str, known: Any = None) -> tuple[str, bool]:
    """(texte caviardé, un secret a-t-il été trouvé ?). Dans l'ordre : valeurs connues du coffre et motifs du noyau
    (`qa/secrets.py`), puis notre filet de motifs (clés privées PEM, `Authorization:`, `password=`, jetons)."""
    out = text
    try:
        from nokker.qa.secrets import redact

        out = redact(out, known, weak=False, tool_keywords=True).text
    except Exception:  # noqa: BLE001 — en cas d'échec du caviardage, on ne rend rien d'autre que le filet ci-dessous
        out = text
    out = _PEM.sub(MASK, out)
    out = _AUTH.sub(lambda m: m.group(1) + MASK, out)
    out = _KV.sub(lambda m: m.group(1) + m.group(2) + MASK if MASK not in m.group(3) and "[secret:" not in m.group(3)
                  else m.group(0), out)
    out = _TOKENS.sub(MASK, out)
    return out, out != text


__all__ = ["ActiveWindow", "DiagConfig", "DiagSessions", "EVENT", "HARD_MAX_MINUTES", "MASK", "MAX_HOSTS",
           "SESSION_RULE", "Window", "card_fields", "card_target", "clean_reason", "commands_text", "configure", "iso",
           "scrub_output", "why_text"]
