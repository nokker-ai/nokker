"""`tool.result` d'un refus d'office : `reason_label` = libellé gelé de la règle (langue de la requête), pour que le client l'affiche à la
personne ; absent quand la règle n'a pas de libellé (jamais une chaîne vide)."""
from __future__ import annotations

from nokker.approvals.rule_labels import rule_label
from nokker.bubbles.hub import BubbleHub
from nokker.bubbles.memory import InMemoryBubbles
from nokker.core.turn import InputCheck, ToolCall, ToolResult, Turn
from nokker.threads.memory import InMemoryThreads
from tests.unit.bubbles.conftest import Recorder, scrub


def _result(reason, refused=True):
    rec = Recorder()
    hub = BubbleHub(threads=InMemoryThreads(), bubbles=InMemoryBubbles(), publish=rec, scrub=scrub,
                    known_users=frozenset({"alice"}), spawn=lambda fn: fn())
    turn = Turn(thread_id="th1", index=0, input=InputCheck(text="x"))
    call = ToolCall(id="c1", name="terminal", arguments={})
    hub.tool_result(turn, call, ToolResult(call_id="c1", name="terminal", content="Refusé", refused=refused, reason=reason), 5)
    [data] = rec.of("tool.result")
    return data


def test_refusal_by_rule_carries_the_frozen_label():
    d = _result("command:too_long")
    assert d["status"] == "refused" and d["reason"] == "command:too_long"
    assert d["reason_label"] == rule_label("command:too_long") and d["reason_label"] != "command:too_long"
    assert d["reason_label"].startswith("Commande trop longue")


def test_refusal_without_a_known_label_has_no_field_not_an_empty_string():
    for reason in ("plan_mode_inconnu_xyz", None, ""):
        d = _result(reason)
        assert "reason_label" not in d, reason


def test_non_refused_result_never_has_the_field():
    assert "reason_label" not in _result("command:too_long", refused=False)
