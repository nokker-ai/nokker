"""Consigne de brièveté de la réflexion (drapeau `reasoning_brevity`, ÉTEINT par défaut), à la fin de la partie STABLE du préfixe.

Texte gelé (un seul texte, en français comme le reste du préfixe, sans variante par langue : le préfixe reste invariant,
`reply_language` gère la langue de la réponse). L'empreinte est testée (tests/unit/context/test_reasoning_brevity.py). Le
drapeau reste éteint par défaut, jusqu'à des mesures dans le préfixe réel."""
from __future__ import annotations

TEXT = "Réfléchis brièvement : quelques phrases au plus avant de répondre. Ne refais pas plusieurs fois la même vérification."


def apply(prefix: str) -> str:
    """Le préfixe suivi de la consigne (après une ligne vide) ; le préfixe vide reste vide."""
    if not prefix.strip():
        return prefix
    return f"{prefix.rstrip()}\n\n{TEXT}\n"
