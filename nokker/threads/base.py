"""Logique commune des backends de fils (`memory.InMemoryThreads`, `pg.PgThreads`) — même découpage que
`nokker/approvals/base.py` : la sous-classe ne fournit que des primitives de stockage.

Boîte de contexte (`push_context`/`drain_context`, docs/BUBBLES.md §3-§4) : blocs système compacts
(« [Bulle reçue de …] », « [Message de la session …] ») mis en attente pour le PROCHAIN tour du fil, vidés
par le noyau au début de ce tour (`Kernel.observer.context_for`). Les blocs consommés sont gardés dans le
tour lui-même (`Turn.injected`, sérialisé par le store) : le fil est permanent, le contexte reçu aussi."""
from __future__ import annotations

import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass

from nokker.redact.markers import unmark
from nokker.threads.types import Thread, ThreadNotFound

TITLE_FROM_TEXT_CHARS = 48


def new_thread_id() -> str:
    return "th_" + secrets.token_hex(6)


# Titre d'un fil sans nom : « Nouvelle session » (fr, et langue inconnue), « New session » sinon. Le front reconnaît ces
# deux chaînes comme provisoires.
NEW_SESSION_TITLES = {"fr": "Nouvelle session", "en": "New session"}


def new_session_title(lang: str | None = None) -> str:
    """Titre provisoire d'un fil sans nom, selon la langue du COMPTE quand elle est connue (fr : « Nouvelle session » ;
    en, de, it : « New session »). Langue inconnue : « Nouvelle session » (comportement d'avant)."""
    code = (lang or "").strip().lower()[:2]
    if code and code != "fr":
        return NEW_SESSION_TITLES["en"]
    return NEW_SESSION_TITLES["fr"]


def provisional_title(text: str, lang: str | None = None) -> str:
    t = " ".join(unmark(text or "").split())
    return t[:TITLE_FROM_TEXT_CHARS] or new_session_title(lang)


@dataclass
class BaseThreads:
    clock: Callable[[], float] = time.time

    # ─────────── primitives de stockage ───────────
    def _load(self, thread_id: str) -> Thread | None:
        raise NotImplementedError

    def _store(self, thread: Thread) -> None:
        raise NotImplementedError

    def _list_all(self) -> list[Thread]:
        raise NotImplementedError

    def _set_tier(self, thread_id: str, tier_choice: str | None) -> None:
        raise NotImplementedError

    def _delete(self, thread_id: str) -> None:
        raise NotImplementedError

    def _cas_title(self, thread_id: str, expected: str, title: str) -> bool:
        """Écriture ATOMIQUE du titre automatique : `title = <title>` seulement si le fil existe, est encore `title_auto`
        et porte encore `expected`. Vrai si écrit. Ne touche ni `updated_at` ni `title_auto`."""
        raise NotImplementedError

    def _push(self, thread_id: str, block: str) -> None:
        raise NotImplementedError

    def _drain(self, thread_id: str) -> list[str]:
        raise NotImplementedError

    # ─────────── logique ───────────
    def get(self, thread_id: str) -> Thread | None:
        return self._load(thread_id)

    def require(self, thread_id: str) -> Thread:
        t = self._load(thread_id)
        if t is None:
            raise ThreadNotFound(thread_id)
        return t

    def create(self, title: str, owner: str | None, *, thread_id: str | None = None,
               members: list[str] | None = None, origin: dict | None = None, lang: str | None = None,
               title_auto: bool = False) -> Thread:
        now = self.clock()
        # Titre et extrait s'affichent HORS du fil (listes, notifications) : jamais de marqueur de l'appareil (P9b).
        named = unmark(title or "").strip()[:200]
        # Sans nom : titre provisoire (traduit selon la langue du compte quand elle est connue), `title_auto` vrai.
        t = Thread(id=thread_id or new_thread_id(), title=named or new_session_title(lang),
                   owner=owner, members=[m for m in (members or []) if m and m != owner],
                   created_at=now, updated_at=now, origin=dict(origin) if origin else None,
                   title_auto=title_auto or not named)
        self._store(t)
        return t

    def ensure(self, thread_id: str, owner: str | None, first_text: str,
               lang: str | None = None) -> tuple[Thread, bool]:
        """Fil à la volée pour un `X-Session-Id` inconnu (rétrocompatible passerelle amont) : (fil, créé ?). Le titre
        est celui d'un fil à la volée : `title_auto` vrai."""
        t = self._load(thread_id)
        if t is not None:
            return t, False
        return self.create(provisional_title(first_text, lang), owner, thread_id=thread_id, lang=lang,
                           title_auto=True), True

    def list_for(self, user: str | None) -> list[Thread]:
        items = [t for t in self._list_all() if t.is_member(user)]
        items.sort(key=lambda t: t.updated_at, reverse=True)
        return items

    def update(self, thread_id: str, *, title: str | None = None, members: list[str] | None = None,
               working: bool | None = None, last_snippet: str | None = None, touch: bool = True,
               pinned: bool | None = None, title_auto: bool | None = None) -> Thread:
        """`title` posé = une personne nomme ou renomme (même titre renvoyé) : `title_auto` passe à faux, sauf si l'appelant
        le pose lui-même (`title_auto=True` : titre provisoire écrit par le noyau). Un titre vide ne change rien."""
        t = self.require(thread_id)
        if title is not None:
            new = unmark(title).strip()[:200]
            if new:
                t.title = new
                t.title_auto = bool(title_auto)
        elif title_auto is not None:
            t.title_auto = title_auto
        if pinned is not None:
            t.pinned = bool(pinned)
        if members is not None:
            t.members = [m for m in dict.fromkeys(members) if m and m != t.owner]
        if working is not None:
            t.working = working
        if last_snippet is not None:
            t.last_snippet = " ".join(unmark(last_snippet).split())[:140]
        if touch:
            t.updated_at = self.clock()
        self._store(t)
        return t

    def set_tier(self, thread_id: str, tier_choice: str | None) -> Thread:
        """Palier choisi pour le fil (None = Auto). Ne touche ni la date de mise à jour ni l'ordre de la liste."""
        t = self.require(thread_id)
        self._set_tier(thread_id, tier_choice)  # écriture dédiée : une mise à jour concurrente du fil ne l'écrase jamais
        t.tier_choice = tier_choice
        return t

    def set_auto_title(self, thread_id: str, expected: str, title: str) -> Thread | None:
        """Titre automatique : écrit seulement si le fil est encore `title_auto` ET porte encore `expected` (le titre lu
        avant l'appel du modèle). Une personne qui a renommé entre-temps n'est jamais écrasée. Rend le fil, ou None."""
        clean = unmark(title).strip()[:200]
        if not clean or not self._cas_title(thread_id, expected, clean):
            return None
        return self._load(thread_id)

    def delete(self, thread_id: str) -> Thread:
        """Retire le fil (et sa boîte de contexte). L'historique des tours (store/ledger) n'est pas touché."""
        t = self.require(thread_id)
        self._delete(thread_id)
        return t

    def push_context(self, thread_id: str, block: str) -> None:
        self._push(thread_id, block)

    def drain_context(self, thread_id: str) -> list[str]:
        return self._drain(thread_id)


__all__ = ["BaseThreads", "NEW_SESSION_TITLES", "new_session_title", "new_thread_id", "provisional_title"]
