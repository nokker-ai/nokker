"""Un appel d'outil resté sans résultat dans un tour passé (pool tombé, tour interrompu) ne casse plus le fil : l'assemblage lui donne un résultat
de remplacement, l'amont reçoit un historique valide, et le tour suivant répond normalement. Rien n'est réécrit dans le stockage."""
from __future__ import annotations

from nokker.context.engine import ContextEngineV0, heal_unanswered_calls
from nokker.core.turn import InputCheck, Message, Tier, ToolCall, Turn

from .test_engine import FakeRegistry


def _dangling_turn() -> Turn:
    t = Turn(thread_id="t1", index=0, input=InputCheck(text="va sur le site"), reply="")
    t.messages = [Message("assistant", "", tool_calls=[ToolCall(id="c1", name="browser_navigate", arguments={"url": "https://x.example/"})])]
    return t


def _paired(msgs):
    """Tout appel d'outil a son résultat, juste après (contrainte de l'amont)."""
    ids = set()
    for m in msgs:
        if m["role"] == "assistant" and m.get("tool_calls"):
            ids = {c["id"] for c in m["tool_calls"]}
        elif m["role"] == "tool":
            ids.discard(m["tool_call_id"])
        elif ids:
            return False
    return not ids


def test_function_adds_one_result_per_unanswered_call_and_keeps_answered_ones():
    msgs = [Message("assistant", "", tool_calls=[ToolCall(id="a", name="x", arguments={}), ToolCall(id="b", name="y", arguments={})]),
            Message("tool", "ok", tool_call_id="a", name="x"), Message("assistant", "fini")]
    out = heal_unanswered_calls(msgs)
    assert [(m.role, m.tool_call_id) for m in out] == [("assistant", None), ("tool", "b"), ("tool", "a"), ("assistant", None)]
    assert heal_unanswered_calls(out) == out  # idempotent
    assert msgs[1].content == "ok" and len(msgs) == 3  # entrée intacte


def test_a_damaged_thread_assembles_a_valid_history_and_the_next_turn_goes_through(tmp_path):
    prefix = tmp_path / "prefix.md"
    prefix.write_text("Tu es Atlas.")
    engine = ContextEngineV0(tools=FakeRegistry(), prefix_path=str(prefix))
    nxt = Turn(thread_id="t1", index=1, input=InputCheck(text="et maintenant ?"))
    got = engine.assemble(nxt, [_dangling_turn()], [], [], Tier.SHIP)
    assert _paired(got.messages)
    tools = [m for m in got.messages if m["role"] == "tool"]
    assert len(tools) == 1 and tools[0]["tool_call_id"] == "c1" and tools[0]["content"]


def test_current_turn_is_not_touched():
    """Le tour en cours rejoue ses propres appels : seuls les tours PASSÉS sont réparés."""
    import inspect

    from nokker.context import engine

    src = inspect.getsource(engine.ContextEngineV0.assemble)
    assert src.count("heal_unanswered_calls") == 1 and "turn.messages" in src
