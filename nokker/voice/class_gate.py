"""Garde de CLASSE de la voix (docs/DATA-CLASS.md, docs/VOICE.md) : ce que la voix reçoit (le texte d'une réponse, lu à voix haute par
un fournisseur de TTS tiers) ne part que si le fil est de classe `standard` ET que le texte lui-même ne l'est pas moins. Sous une
classe restreinte (palier hors zone de confiance), confidentielle, ou INCALCULABLE (fil sans classe connue, erreur de calcul : échec
fermé), le texte n'est PAS envoyé : aucune synthèse, la personne voit `UNAVAILABLE` à la place du bouton d'écoute, le texte reste là.

Le STT est refusé de la même manière : une dictée qui arrive au noyau pour un fil non `standard` n'est pas transcrite (code stable
`DICTATION_REFUSED`, jamais le contenu) ; la transcription par fournisseur n'existe pas côté noyau (faster-whisper local seulement).

Inerte quand aucune politique de classe n'est armée (`kernel.data_class` est None) : comportement d'avant, octet pour octet.
Les phrases d'attente PRÉENREGISTRÉES (`voice/ack.py`) n'en passent pas par là : elles ne contiennent rien de la conversation.

Primitives réutilisées, rien de dupliqué : `Loop.voice_class_of` (classe du fil calculée par `_class_gate`), `judge_class.texts_allowed`
(`DataClassPolicy.text`, échec fermé)."""
from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from nokker.core import data_class as dcl
from nokker.core import judge_class as jc
from nokker.core.person_texts import _l

logger = logging.getLogger("nokker.voice")

# Gelé HPC le 22.12.2026 (empreinte 14cc2a3a…, tests/unit/voice/test_class_gate.py) ; phrase sans pronom, patron de `judge_class.UNAVAILABLE`.
UNAVAILABLE = _l("Lecture à voix haute indisponible pour ce message.",
                 "Reading aloud is unavailable for this message.",
                 "Vorlesen ist für diese Nachricht nicht verfügbar.",
                 "Lettura ad alta voce non disponibile per questo messaggio.")

REFUSED_CODE = "speech_class_refused"  # code d'erreur stable d'une lecture refusée (jamais le contenu)
DICTATION_REFUSED = "dictation_class_refused"  # code d'erreur stable d'une dictée refusée


@dataclass(frozen=True)
class VoiceClassGate:
    """`policy()` : la politique armée du noyau, ou None (inerte) ; `thread_class(thread_id)` : la classe du fil pour la voix."""

    policy: Callable[[], Any]
    thread_class: Callable[[str], str]

    def active(self) -> bool:
        return self.policy() is not None

    def _standard(self, thread_id: str | None) -> bool:
        if thread_id is None:
            return False  # fil inconnu : échec fermé
        try:
            return dcl.norm(self.thread_class(thread_id)) == dcl.STANDARD
        except Exception:  # noqa: BLE001 — incalculable : confidentiel
            logger.warning("classe de données : calcul impossible pour la voix, pas de synthèse", exc_info=True)
            return False

    def speech_ok(self, thread_id: str | None, *texts: str) -> bool:
        """Le texte (et ce qui en est tiré) peut-il partir chez le fournisseur de voix ? Inerte : oui."""
        pol = self.policy()
        if pol is None:
            return True
        return self._standard(thread_id) and jc.texts_allowed(pol, texts)

    def dictation_ok(self, thread_id: str | None) -> bool:
        """Une dictée peut-elle entrer au noyau pour ce fil ? Inerte : oui."""
        return self.policy() is None or self._standard(thread_id)

    def tag(self, thread_id: str | None) -> str:
        """Étiquette de classe à mettre dans la clé d'un cache d'audio : vide si inerte (clé inchangée), sinon la classe du fil."""
        if self.policy() is None:
            return ""
        try:
            return str(self.thread_class(thread_id)) if thread_id is not None else "unknown"
        except Exception:  # noqa: BLE001
            return "unknown"


def for_kernel(kernel: Any) -> VoiceClassGate:
    """Porte liée au noyau, lue à l'appel (la politique est posée après la voix au démarrage)."""
    return VoiceClassGate(policy=lambda: getattr(kernel, "data_class", None),
                          thread_class=lambda t: kernel.voice_class_of(t))


__all__ = ["DICTATION_REFUSED", "REFUSED_CODE", "UNAVAILABLE", "VoiceClassGate", "for_kernel"]
