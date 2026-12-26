"""Types des fils (docs/BUBBLES.md §1)."""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any


class ThreadError(Exception):
    """Erreur générique (400)."""


class ThreadNotFound(ThreadError):
    """Fil inconnu (404)."""


class ThreadForbidden(ThreadError):
    """L'identité n'est pas membre du fil (403)."""


class ThreadPinned(ThreadError):
    """Fil épinglé par le noyau (« Premiers pas ») : non supprimable (409 `pinned`)."""


class TierUnavailable(ThreadError):
    """Palier non disponible pour ce compte ou cette machine (409 `tier_unavailable`) ; `available` = ceux qui le sont."""

    def __init__(self, message: str, available: list[str]):
        super().__init__(message)
        self.available = list(available)


FIRST_STEPS_KIND = "first_steps"


@dataclass
class Thread:
    id: str
    title: str = ""
    owner: str | None = None
    members: list[str] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    working: bool = False
    last_snippet: str = ""
    # Fil d'un passage d'agent (docs/BUBBLES.md §9.5) : {"kind": "agent", "agent_id", "run_id"} ; None ailleurs.
    origin: dict[str, Any] | None = None
    # Palier choisi pour le fil (docs/THREAD-TIER.md) : None = Auto, "ship" ou "deep" = imposé.
    tier_choice: str | None = None
    # Titre provisoire (migration 104) : vrai quand le fil est né SANS nom ou « à la volée » (48 premiers caractères) ;
    # faux dès qu'une personne nomme ou renomme. Seul un fil `title_auto` reçoit un titre automatique.
    title_auto: bool = False
    # Fil épinglé PAR LA PERSONNE (propriétaire seulement, migration 104). Distinct de l'épinglage du noyau (« Premiers pas »).
    pinned: bool = False

    def is_member(self, user: str | None) -> bool:
        """Propriétaire ou membre. Un fil sans propriétaire (serveur ouvert, aucun `sender` vérifié) n'a
        aucun membre : il n'est listé pour personne (pas de « tout le monde » implicite)."""
        if not user:
            return False
        return user == self.owner or user in self.members

    def audience(self) -> set[str]:
        out = set(self.members)
        if self.owner:
            out.add(self.owner)
        return out


def _iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def thread_to_json(t: Thread, bubble_count: int = 0) -> dict[str, Any]:
    members = list(dict.fromkeys([*(m for m in [t.owner] if m), *t.members]))
    out = {"id": t.id, "title": t.title, "owner": t.owner, "members": members,
           "created_at": _iso(t.created_at), "updated_at": _iso(t.updated_at), "working": t.working,
           "unread": 0, "bubble_count": bubble_count, "last_snippet": t.last_snippet, "pinned": bool(t.pinned),
           "tier_choice": t.tier_choice if t.tier_choice in ("ship", "deep") else "auto"}
    if t.origin:
        out["origin"] = dict(t.origin)  # absent pour les fils ordinaires (§9.5)
        if t.origin.get("kind") == FIRST_STEPS_KIND:  # fil « Premiers pas » (docs/GUIDE.md §10) : épinglé par le noyau
            out["pinned"], out["kind"] = True, FIRST_STEPS_KIND
    if "/sa-" in t.id:  # fil d'un sous-agent : le noyau le MARQUE (le web ne le montre pas comme une session de plus)
        out["kind"], out["parent"] = "subagent", t.id.split("/sa-", 1)[0]
    return out


__all__ = ["FIRST_STEPS_KIND", "Thread", "ThreadError", "ThreadForbidden", "ThreadNotFound", "ThreadPinned", "TierUnavailable", "thread_to_json"]
