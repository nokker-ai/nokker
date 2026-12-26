"""Noms d'outils internes dans un texte rendu à la personne (QA 06.12 : « je peux poser la question à la salle Maison via
l'outil ask_house »). Un identifiant d'outil (snake_case du registre) n'a rien à faire dans une réponse : on dit l'action en
langage clair. Détection seule (journal, bancs, tests) : jamais de réécriture de la réponse."""
from __future__ import annotations

import re
from collections.abc import Iterable


def tool_names_in(text: str, names: Iterable[str]) -> list[str]:
    """Les noms d'outils du registre (avec un `_`, donc pas des mots courants) cités dans `text`, dans l'ordre d'apparition,
    sans doublon. Mot entier : `ask_house` n'est pas trouvé dans `task_house_plan`."""
    found: dict[str, int] = {}
    for name in names:
        if "_" not in name:
            continue
        m = re.search(rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])", text or "")
        if m:
            found[name] = m.start()
    return sorted(found, key=found.__getitem__)


__all__ = ["tool_names_in"]
