"""Garde de CLASSE du juge (docs/DATA-CLASS.md) : ce que le juge reçoit (avis sur une carte, relecture du diff, correcteur,
relecteur automatique, portes) part chez le modèle du juge, qui peut être servi hors d'Europe (DeepSeek par Azure Global). Une
charge utile CONFIDENTIELLE, ou dont la classe n'est pas calculable (échec fermé), n'y part donc pas : aucun appel, et la carte
forte s'affiche avec la mention `UNAVAILABLE` à la place de l'avis ; elle n'est jamais bloquée.

Inerte quand aucune politique de classe n'est armée : comportement d'avant, octet pour octet. Astral, le contexte hors tarif et
toute classe inconnue comptent comme confidentiels pour le juge."""
from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

from nokker.core.person_texts import _l

# Gelé HPC le 22.12.2026 (empreinte c61eddc5…) : reprend le libellé de carte « Avis du juge » (rule_labels.py `judge`).
UNAVAILABLE = _l("Avis du juge indisponible : la décision reste la tienne.",
                 "Judge's opinion unavailable: the decision remains yours.",
                 "Urteil des Prüfers nicht verfügbar: Die Entscheidung bleibt bei dir.",
                 "Parere del giudice non disponibile: la decisione resta tua.")


class JudgeClassRefused(RuntimeError):
    """La charge utile du juge est confidentielle ou de classe incalculable : l'appel n'est PAS parti."""


def texts_allowed(policy: Any, texts: Iterable[str]) -> bool:
    """Vrai si la politique est inerte (None) ou si AUCUN des textes n'est confidentiel ; une erreur de calcul vaut refus."""
    if policy is None:
        return True
    try:
        return not any(policy.text(t).confidential for t in texts if t)
    except Exception:  # noqa: BLE001 — incalculable : confidentiel (échec fermé)
        return False


def payload_texts(body: dict[str, Any]) -> list[str]:
    """Tous les textes d'une requête de juge (chaînes de `content`, ou blocs `text` d'un contenu en liste)."""
    out: list[str] = []
    for m in body.get("messages") or []:
        content = m.get("content") if isinstance(m, dict) else None
        if isinstance(content, str):
            out.append(content)
        elif isinstance(content, list):
            out += [str(b.get("text")) for b in content if isinstance(b, dict) and b.get("text")]
    return out


def transport_gate(policy: Any) -> Callable[[dict[str, Any]], bool] | None:
    """Porte du transport HTTP du juge : None si la politique est inerte (rien ne change, aucun en-tête)."""
    if policy is None:
        return None
    return lambda body: texts_allowed(policy, payload_texts(body))


__all__ = ["JudgeClassRefused", "UNAVAILABLE", "payload_texts", "texts_allowed", "transport_gate"]
