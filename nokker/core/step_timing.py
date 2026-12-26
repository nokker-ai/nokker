"""Chronomètres DEBUG des étapes d'un appel d'outil (logger `nokker.core.timing`, lignes `step <étape> <ms>`), sans aucun contenu : situent
les secondes perdues entre la fin de l'appel au modèle et l'envoi du résultat suivant. Coût nul hors DEBUG."""
from __future__ import annotations

import contextlib
import logging
import time
from collections.abc import Iterator

logger = logging.getLogger("nokker.core.timing")


@contextlib.contextmanager
def step_timer(step: str) -> Iterator[None]:
    if not logger.isEnabledFor(logging.DEBUG):
        yield
        return
    t0 = time.perf_counter()
    try:
        yield
    finally:
        logger.debug("step %s %.0f ms", step, (time.perf_counter() - t0) * 1000)
