"""« Prendre la main » (lot C du pool de navigateurs, docs/BROWSER-POOL.md §Prendre la main) : quand le navigateur d'un testeur
est bloqué (CAPTCHA, anti-bot, connexion, 2FA : `needs_human` du pool, posé par `browser_handoff` ou par la passation
automatique du moteur), le noyau demande l'écran de prise en main au pool, le range dans une bulle `browser_control` du fil du
testeur et dans son Telegram, puis attend la reprise au plus 120 s (`POST /sessions/{id}/wait`) pour dire au modèle « repris »
ou « toujours bloqué ».

SÉCURITÉ : l'URL d'écran est un IDENTIFIANT (quiconque la tient pilote le navigateur du testeur). Elle ne va que dans la bulle du
fil du testeur et son Telegram : jamais dans le texte rendu au modèle (qui apprend seulement « lien envoyé »), jamais dans un
journal, jamais dans une trace. Aucune passation vers un autre compte que le propriétaire du compte du locataire. Le noyau ne
résout JAMAIS un CAPTCHA et n'en confie pas la résolution à un tiers.

Autonome : ne dépend pas de la vue en direct (`browser_live`, éteinte en bêta cloud)."""
from __future__ import annotations

import hashlib
import logging
import threading
import time
from collections.abc import Callable
from typing import Any

from nokker.core import model_texts as mt

logger = logging.getLogger("nokker.browserlive.control")

KIND = "browser_control"
REASONS = ("captcha", "challenge", "login", "2fa")
WAIT_S = 120
SCREEN_TTL_S = 900  # TTL du lien d'écran (15 min, contrat du pool)
REWAIT_S = 30  # attente quand la personne n'a toujours pas rendu la main au prochain appel
SKIP_TOOLS = frozenset({"browser_close", "browser_status", "browser_pace", "browser_resize"})
HOST_MAX = 80
# Titre de la bulle (vu de la personne, dans la langue de son compte ; français par défaut)
TITLE = {"fr": "Prendre la main sur {host}", "en": "Take over on {host}", "de": "Auf {host} übernehmen", "it": "Prendi il controllo su {host}"}
TITLE_BARE = {"fr": "Prendre la main", "en": "Take over", "de": "Übernehmen", "it": "Prendi il controllo"}


def _host(url: str) -> str:
    from nokker.browserlive.live import url_host

    return url_host(url)[:HOST_MAX]


class TakeControl:
    """Un par noyau. `owner_ok(tenant, sender)` : l'expéditeur du tour est-il le propriétaire du compte de ce locataire ?
    `notify(tenant, host, url)` : message Telegram du testeur (au mieux, jamais bloquant). `hub` : BubbleHub (bulle)."""

    def __init__(self, *, hub: Any = None, owner_ok: Callable[[str, str | None], bool] | None = None,
                 notify: Callable[[str, str, str], None] | None = None, clock: Callable[[], float] = time.time,
                 wait_s: int = WAIT_S, lang_of: Callable[[str], str | None] | None = None) -> None:
        self.hub, self.owner_ok, self.notify, self.clock, self.wait_s = hub, owner_ok, notify, clock, wait_s
        self.lang_of = lang_of  # locataire → langue du compte (fr/en/de/it) ; None : français
        self._open: dict[tuple[str, str], dict[str, Any]] = {}  # (locataire, session du pool) → passation en cours
        self._lock = threading.Lock()

    # ── entrée : après un appel navigateur réussi ──
    def after_call(self, pool: Any, tenant: str, thread_id: str, sender: str | None, session_id: str, tool: str) -> str | None:
        """Note à ajouter au résultat de l'outil (jamais l'URL), ou None si rien ne bloque."""
        if tool in SKIP_TOOLS:
            return None
        info = pool.api("GET", f"/sessions/{session_id}", timeout=5.0)
        nh = info.get("needs_human") if isinstance(info, dict) else None
        key = (tenant, session_id)
        if not nh:
            self._clear(key, "resumed")
            return None
        since = str(nh.get("since") or "") if isinstance(nh, dict) else ""
        reason = str(nh.get("reason") or "").lower() if isinstance(nh, dict) else ""
        reason = reason if reason in REASONS else "challenge"
        host = _host(str(nh.get("url") or "")) if isinstance(nh, dict) else ""
        with self._lock:
            known = self._open.get(key)
        if known is not None and known["since"] == since:
            return self._wait(pool, key, session_id, reason, REWAIT_S)  # même blocage : pas de second lien
        if self.owner_ok is None or not self.owner_ok(tenant, sender):
            return mt.pick(mt.CONTROL_NOT_OWNER).format(reason=reason)
        scr = pool.api("POST", f"/sessions/{session_id}/screen", json={"mode": "control", "ttl_s": SCREEN_TTL_S}, timeout=10.0,
                       ok=(200, 201))
        url = str(scr.get("url") or "") if isinstance(scr, dict) else ""
        if not url:
            return mt.pick(mt.CONTROL_NO_SCREEN).format(reason=reason)
        expires = scr.get("expires_at")
        bubble_id = self._bubble_create(thread_id, session_id, reason, host, url, expires, self._lang(tenant))
        with self._lock:
            self._open[key] = {"since": since, "bubble": bubble_id, "thread": thread_id, "host": host, "reason": reason}
        if self.notify is not None:
            try:
                self.notify(tenant, host, url)
            except Exception:  # noqa: BLE001 — Telegram au mieux ; le message d'erreur n'est jamais journalisé avec l'URL
                logger.warning("prendre la main : Telegram non envoyé")
        return self._wait(pool, key, session_id, reason, self.wait_s)

    # ── attente de la reprise ──
    def _wait(self, pool: Any, key: tuple[str, str], session_id: str, reason: str, seconds: int) -> str:
        out = pool.api("POST", f"/sessions/{session_id}/wait", json={"timeout_s": int(seconds)}, timeout=float(seconds) + 15.0)
        state = str(out.get("state") or "") if isinstance(out, dict) else ""
        if state == "resumed":
            self._clear(key, "resumed")
            return mt.pick(mt.CONTROL_RESUMED).format(reason=reason)
        if state == "closed":
            self._clear(key, "closed")
            return mt.pick(mt.CONTROL_CLOSED).format(reason=reason)
        return mt.pick(mt.CONTROL_STILL).format(reason=reason)

    def still_blocked(self, pool: Any, tenant: str, session_id: str) -> bool:
        """Avant un appel du modèle pendant une passation : le blocage dure-t-il encore ? Faux (et bulle refermée) sinon."""
        info = pool.api("GET", f"/sessions/{session_id}", timeout=5.0)
        if isinstance(info, dict) and info.get("needs_human"):
            return True
        self._clear((tenant, session_id), "resumed")
        return False

    def waiting(self, tenant: str, session_id: str) -> bool:
        with self._lock:
            return (tenant, session_id) in self._open

    def _lang(self, tenant: str) -> str:
        try:
            code = (self.lang_of(tenant) if self.lang_of is not None else None) or "fr"
        except Exception:  # noqa: BLE001 — la langue est un confort
            code = "fr"
        code = str(code)[:2].lower()
        return code if code in TITLE else "fr"

    # ── bulle `browser_control` ──
    @staticmethod
    def control_id(session_id: str) -> str:
        return "ctl_" + hashlib.sha256(session_id.encode()).hexdigest()[:12]

    def _state(self, session_id: str, state: str, reason: str, host: str, url: str | None = None, expires: Any = None) -> dict[str, Any]:
        st: dict[str, Any] = {"control_id": self.control_id(session_id), "state": state, "reason": reason, "mode": "control"}
        if host:
            st["url_host"] = host
        if url:  # seulement tant que la passation attend : jamais gardée après la reprise, la fermeture ou l'expiration
            st["screen_url"] = url
            if expires is not None:
                st["expires_at"] = expires
        return st

    def _bubble_create(self, thread_id: str, session_id: str, reason: str, host: str, url: str, expires: Any,
                       lang: str = "fr") -> str | None:
        if self.hub is None:
            return None
        parent = thread_id.split("/sa-", 1)[0]  # un sous-agent travaille dans le fil de la personne
        try:
            if self._shared(parent):  # fil partagé : un autre membre verrait l'URL ; elle ne part alors que sur Telegram
                url = ""
            b = self.hub.create_kernel_bubble(parent, kind=KIND, title=(TITLE[lang].format(host=host) if host else TITLE_BARE[lang])[:200],
                                              state=self._state(session_id, "waiting", reason, host, url or None, expires),
                                              status="working")
            return b.id
        except Exception:  # noqa: BLE001 — une bulle ratée ne casse pas l'outil ; le Telegram reste
            logger.warning("prendre la main : bulle non posée", exc_info=False)
            return None

    def _shared(self, thread_id: str) -> bool:
        try:
            return len([a for a in self.hub.thread_audience(thread_id) if a]) > 1
        except Exception:  # noqa: BLE001 — audience illisible : on ne publie pas l'URL
            return True

    def _clear(self, key: tuple[str, str], state: str) -> None:
        with self._lock:
            rec = self._open.pop(key, None)
        if rec is None or self.hub is None or not rec.get("bubble"):
            return
        try:
            self.hub.update_from_kernel(rec["bubble"], state=self._state(key[1], state, rec["reason"], rec["host"]), status="done")
        except Exception:  # noqa: BLE001
            logger.warning("prendre la main : bulle non refermée", exc_info=False)


__all__ = ["KIND", "SCREEN_TTL_S", "TakeControl", "WAIT_S"]
