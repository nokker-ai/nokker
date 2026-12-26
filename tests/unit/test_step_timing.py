"""Chronomètres du chemin de la boucle : DEBUG seulement, étapes nommées, aucun contenu."""
from __future__ import annotations

import logging

from nokker.core.step_timing import step_timer


def test_silent_unless_debug_and_no_content(caplog):
    with step_timer("gates"):
        pass
    assert not [r for r in caplog.records if r.name == "nokker.core.timing"]
    with caplog.at_level(logging.DEBUG, logger="nokker.core.timing"):
        with step_timer("gates"):
            pass
        try:
            with step_timer("redact_result"):
                raise ValueError("secret-value")
        except ValueError:
            pass
    lines = [r.getMessage() for r in caplog.records if r.name == "nokker.core.timing"]
    assert [x.split()[1] for x in lines] == ["gates", "redact_result"]  # même en cas d'erreur, l'étape est mesurée
    assert all(x.startswith("step ") and x.endswith(" ms") for x in lines) and "secret" not in " ".join(lines)
