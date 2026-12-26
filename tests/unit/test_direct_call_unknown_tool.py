"""Appel direct d'un outil absent du jeu du fil (QA 06.12) : la VOIX d'une session de code cloud n'a pas `todo` (voice_read_only) ; l'appel
direct de la page trouvait spec = None et la porte des permissions (accept_edits) le prenait pour une ÉCRITURE : une carte « accept_edits_write »
fantôme à chaque affichage. Un outil inconnu est refusé (« outil inconnu »), jamais une carte ; lire le plan d'une session n'en pose aucune."""
from __future__ import annotations

from nokker.approvals.memory import InMemoryApprovals
from nokker.core.turn import ToolResult
from tests.unit.context.harness import make_session


def test_a_direct_call_of_a_tool_missing_from_the_thread_is_refused_without_any_card(tmp_path):
    s = make_session(tmp_path=tmp_path, thread="th_x")
    s.kernel.approvals = InMemoryApprovals()
    out = s.kernel.direct_call("th_x", "todo", {}, sender="alice")
    assert isinstance(out, ToolResult) and out.is_error and out.refused  # un refus, pas l'id d'une carte
    assert "todo" in out.content
    assert s.kernel.approvals.pending() == []


def test_a_known_tool_is_still_called_directly(tmp_path):
    s = make_session(tmp_path=tmp_path, thread="th_y")
    s.kernel.approvals = InMemoryApprovals()
    out = s.kernel.direct_call("th_y", "big_tool", {}, sender="alice")  # outil du banc, connu du jeu du fil
    assert isinstance(out, ToolResult) and "outil inconnu" not in out.content
