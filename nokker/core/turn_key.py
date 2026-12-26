"""Identifiant opaque du TOUR en cours, lu par le fournisseur pour le poser en en-tête `X-Nokker-Turn` d'un appel relayé par nokker.ai.

Le cloud compte UN tour de quota par identifiant nouveau, au lieu de deviner l'ouverture d'un tour au rôle du dernier message
(un message `user` injecté par le noyau en cours de tour — reprise après coupure, note d'enlisement, cartes tranchées —
passait pour un tour de plus). Posé par la boucle autour de chaque appel au modèle ; vide hors d'un tour."""
from __future__ import annotations

import contextlib
import hashlib
from collections.abc import Iterator
from contextvars import ContextVar

_current: ContextVar[str] = ContextVar("nokker_turn_key", default="")
_origin: ContextVar[str] = ContextVar("nokker_turn_origin", default="")
HEADER = "X-Nokker-Turn"
ORIGIN_HEADER = "X-Nokker-Origin"


def turn_id(session_key: str, turn_index: int) -> str:
    """Empreinte courte du fil ET de l'indice du tour : jamais l'identifiant du fil en clair, distincte d'un tour à l'autre."""
    return hashlib.sha256(f"{session_key}\x00{int(turn_index)}".encode()).hexdigest()[:24]


@contextlib.contextmanager
def current_turn(session_key: str, turn_index: int, origin: str = "") -> Iterator[None]:
    token, otoken = _current.set(turn_id(session_key, turn_index)), _origin.set(origin if origin in ("headless", "background") else "")
    try:
        yield
    finally:
        _origin.reset(otoken)
        _current.reset(token)


def current() -> str:
    return _current.get()


def current_origin() -> str:
    """`headless` | `background` pendant un tour qui n'est pas celui d'une personne ; vide sinon (une personne : aucun en-tête)."""
    return _origin.get()
