"""Caviardage des appels au modèle HORS du noyau (retouches du pack Emploi, agent maison, parleur de la voix en deux temps).

Ces appels n'ont pas le noyau sous la main : ils reçoivent un texte venu de la personne, d'un document ou d'un résultat, et
le passent à un modèle. Avant ce garde, aucun ne caviardait par le coffre. `configure` est posé UNE fois par `build_kernel`
avec les invariants du noyau ; `scrub_messages` applique alors, juste avant l'appel, le même filet que le fil principal
(`DeterministicInvariants.redact_context` : coffre, motifs forts, séparateurs). Sans noyau construit (tests, outils isolés),
les messages sortent inchangés. Une erreur du caviardage n'est PAS avalée : l'appel ne part pas.
"""
from __future__ import annotations

from typing import Any

_invariants: Any = None


def configure(invariants: Any) -> None:
    global _invariants
    _invariants = invariants


def scrub_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    fn = getattr(_invariants, "redact_context", None)
    return fn(messages) if callable(fn) else messages


__all__ = ["configure", "scrub_messages"]
