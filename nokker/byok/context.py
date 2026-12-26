"""Tour servi par le point d'accès d'un client (BYOK cloud, docs/CLOUD-BYOK.md §5) : posé par `Kernel.run_turn` pour
la durée du tour, lu par le noyau (fournisseur de CHAQUE appel, pas de repli de palier), par `LimitedPolicy` (pas de
plafond Deep) et par les plafonds (`tenancy/limits.py`, compteur `byok_turns`). Une ContextVar : un sous-agent lancé
par `submit_in_context` dans le même tour l'emporte avec lui."""
from __future__ import annotations

import contextvars
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ByokRoute:
    """`name` : l'entrée choisie (`byok:<name>`) ; `provider` : fournisseur compatible OpenAI du locataire, déjà construit
    (base_url, modèle et clé de CE locataire), ou None si le tour est refusé (`blocked`)."""

    name: str
    provider: Any
    # Formule sans inférence Nokker et aucun point d'accès utilisable : le tour est refusé avant tout appel de modèle
    # (`byok:not_configured`), `provider` vaut None. `blocked` = le motif (journal, jamais montré tel quel).
    blocked: str | None = None
    # Vrai : la clé est celle de la personne (point d'accès BYOK), le tour compte dans `byok_turns`, hors du quota du
    # Router. Faux : choix d'un modèle pour un fil (Lokkal) servi par le compte relié au Router, qui garde son quota.
    own_key: bool = True
    # Vrai : la route vient du choix d'un modèle pour CE fil (posé par `Kernel.run_turn`), pas du BYOK cloud : la réponse d'un
    # point d'accès muet n'emploie alors pas le vocabulaire de « Mon compte → Modèles ».
    from_thread: bool = False


_active: contextvars.ContextVar[ByokRoute | None] = contextvars.ContextVar("nokker_byok_route", default=None)


def active() -> ByokRoute | None:
    return _active.get()


@contextmanager
def turn_scope(route: ByokRoute | None) -> Iterator[ByokRoute | None]:
    token = _active.set(route)
    try:
        yield route
    finally:
        _active.reset(token)


# Garde de départ sur la clé de la personne : un contrôle par tour qui a causé l'appel (posé par
# `Kernel._run_turn_serial` : arrêt du fil depuis la génération retenue par le tour, effacement du compte). Les contrôles
# s'ajoutent (un sous-agent garde ceux de son parent) et suivent les tâches de fond qui copient le contexte (titre,
# capture, juge, délégation). Lu par `ByokProvider.complete` avant tout appel réseau.
_halts: contextvars.ContextVar[tuple[Callable[[], bool], ...]] = contextvars.ContextVar("nokker_byok_halts", default=())


def halted() -> bool:
    """Vrai : un tour qui a causé l'appel a été arrêté (ou son compte effacé) depuis. Un contrôle illisible refuse."""
    for check in _halts.get():
        try:
            if check():
                return True
        except Exception:  # noqa: BLE001 — contrôle en panne : rien ne part sur la clé de la personne
            return True
    return False


@contextmanager
def halt_scope(check: Callable[[], bool]) -> Iterator[None]:
    token = _halts.set(_halts.get() + (check,))
    try:
        yield
    finally:
        _halts.reset(token)


__all__ = ["ByokRoute", "active", "halt_scope", "halted", "turn_scope"]
