"""« Venu du web » traverse tous les chemins qui engendrent un tour : vrai tunnel (en-tête du relais), puis le même fil repris en local
(reprise, tâche, carte exécutée plus tard), l'appel direct, l'app MCP, l'objectif posé par la passerelle, le tour enfant, l'agent."""
# ruff: noqa: F811 — la fixture `lokkal` est importée puis reçue en paramètre
from __future__ import annotations

import pytest

from nokker.core.turn import RELAY_CHANNEL, Decision, Gate, InputCheck, ToolCall, Turn, TurnInput
from nokker.qa import origin
from nokker.qa.permissions import RELAYED_STRONG_RULE, Mode
from tests.unit.qa.test_relayed_strong import CMD, GO_TEXT, TERMINAL, last_turn, lokkal, lokkal_gates  # noqa: F401 — `lokkal` : fixture réutilisée

DERIVED = ["subagent", "goal", "mcp-app", "agent", "house", "session", "kernel", "schedule", "api"]


def _strong(turn):
    vs = [v for v in turn.verdicts if v.gate is Gate.ACTION]
    return bool(vs) and all(v.decision is Decision.HITL and v.strength == "strong" for v in vs)


# ───────────── les gardes, pour tout canal, selon l'origine déclarée ─────────────

@pytest.mark.parametrize("channel", DERIVED)
@pytest.mark.parametrize("declared", [True, None])
@pytest.mark.parametrize("mode,allow", [(Mode.AUTO, ()), (Mode.ACCEPT_EDITS, ("terminal",))])
def test_a_derived_turn_of_relayed_or_unknown_origin_gets_the_strong_card_whatever_its_channel(channel, declared, mode, allow):
    t = Turn(thread_id="th", index=0, input=InputCheck(text=GO_TEXT), channel=channel, relayed=declared, sender="local-owner")
    v = lokkal_gates(mode, allow).action(ToolCall(id="c", name="terminal", arguments=CMD), TERMINAL, t)[0]
    assert v.decision is Decision.HITL and v.strength == "strong" and v.rule == RELAYED_STRONG_RULE, (channel, declared)


@pytest.mark.parametrize("channel", DERIVED)
def test_the_same_turn_declared_local_keeps_the_local_path(channel):
    t = Turn(thread_id="th", index=0, input=InputCheck(text=GO_TEXT), channel=channel, relayed=False, sender="local-owner")
    v = lokkal_gates(Mode.AUTO).action(ToolCall(id="c", name="terminal", arguments=CMD), TERMINAL, t)[0]
    assert v.rule != RELAYED_STRONG_RULE


def test_the_invite_card_is_strong_for_every_relayed_turn_whatever_its_channel():
    from nokker.qa.invariants import HOUSEHOLD_INVITE, HOUSEHOLD_SOURCE  # noqa: F401
    from tests.unit.qa.test_relayed_strong import invariants

    inv = invariants()
    for channel in DERIVED:
        t = Turn(thread_id="th", index=0, input=InputCheck(text="invite"), channel=channel, relayed=True, sender="local-owner")
        spec = type("S", (), {"source": HOUSEHOLD_SOURCE, "effect": TERMINAL.effect, "name": HOUSEHOLD_INVITE})()
        v = inv.check_action(ToolCall(id="c", name=HOUSEHOLD_INVITE, arguments={"email": "x@example.org"}), spec, t)
        assert v.strength == "strong" and v.rule == "household:invite:relayed", channel


# ───────────── vrai tunnel : le fil relayé le reste ─────────────

def test_a_thread_reached_by_the_tunnel_stays_relayed_for_a_later_local_turn(lokkal):
    api, signer, tools, store, chat = lokkal
    assert chat(signer.access_token("us_pierre", "tn_pierre"), "th_sticky", relayed=True) == 200
    assert _strong(last_turn(store))
    assert chat(api.token, "th_sticky", relayed=False) == 200  # reprise « locale » du même fil : le web y a écrit
    again = last_turn(store)
    assert again.relayed is True and _strong(again)


def test_the_origin_is_stored_with_the_turn_and_read_back():
    from nokker.store.pg import turn_from_dict, turn_to_dict

    for value, stored in ((True, True), (None, True), (False, False)):
        t = Turn(thread_id="th", index=0, input=InputCheck(text="x"), relayed=value)
        assert turn_from_dict(turn_to_dict(t)).relayed is stored
    old = turn_to_dict(Turn(thread_id="th", index=0, input=InputCheck(text="x")))
    old.pop("relayed", None)
    assert turn_from_dict(old).relayed is False  # un tour d'avant ce champ, local


def test_a_restarted_process_rereads_the_thread_from_the_store(lokkal, monkeypatch):
    api, signer, tools, store, chat = lokkal
    assert chat(signer.access_token("us_pierre", "tn_pierre"), "th_restart", relayed=True) == 200
    monkeypatch.setattr(origin, "_marked", set())
    monkeypatch.setattr(origin, "_checked", set())  # processus neuf : plus aucune marque en mémoire
    assert origin.thread_relayed(store, "th_restart") is True
    assert origin.thread_relayed(store, "th_jamais_vu") is False


# ───────────── appel direct, app MCP, objectif, tour enfant ─────────────

def test_a_direct_call_declared_relayed_or_unknown_takes_the_strong_card(lokkal):
    api, signer, tools, store, chat = lokkal
    import gc

    from nokker.core.loop import Kernel

    kernel = next(o for o in gc.get_objects() if isinstance(o, Kernel) and o.store is store)
    kernel.gates = lokkal_gates(Mode.AUTO, ("terminal",))
    for declared in (True, None):
        before = len(tools.called)
        out = kernel.direct_call(f"th_direct_{declared}", "terminal", dict(CMD), sender="local-owner", relayed=declared)
        assert len(tools.called) == before, declared  # rien n'est exécuté sans la carte
        assert isinstance(out, str) or getattr(out, "refused", False), declared  # carte ou refus : jamais un résultat
    out = kernel.direct_call("th_direct_local", "terminal", dict(CMD), sender="local-owner", relayed=False)
    assert len(tools.called) == before + 1  # témoin : le même appel déclaré local passe (règle allow, mode auto)


def test_a_goal_posted_by_the_gateway_continues_as_relayed():
    from nokker.goals.service import GoalService
    from nokker.goals.store import MemoryGoals
    from tests.unit.test_loop_approvals import make_kernel

    seen: list[TurnInput] = []
    k, _ = make_kernel([])
    svc = GoalService(store=MemoryGoals(), grader=None, outcomes_enabled=False, goals_enabled=True, submit=lambda fn, *a: None,
                      run_turn=lambda kern, inp: seen.append(inp) or Turn(thread_id=inp.thread_id, index=0, input=InputCheck(text="")))
    svc.kernel = k
    g = svc.start("th_goal", "local-owner", "fais le rapport", criteria=["rapport écrit"], channel=RELAY_CHANNEL)
    svc._continue_in_scope(g.id)  # noqa: SLF001
    local = svc.start("th_goal_local", "local-owner", "autre", criteria=["fait"], channel="api")
    svc._continue_in_scope(local.id)  # noqa: SLF001
    by = {i.thread_id: i for i in seen}
    assert by["th_goal"].relayed is True and by["th_goal_local"].relayed is False


def test_a_child_turn_inherits_the_origin_of_its_parent_and_cannot_be_safer():
    relay = Turn(thread_id="p", index=0, input=InputCheck(text=""), channel=RELAY_CHANNEL)
    derived = Turn(thread_id="p", index=0, input=InputCheck(text=""), channel="goal", relayed=True)
    local = Turn(thread_id="p", index=0, input=InputCheck(text=""), channel="api", relayed=False)
    unknown = Turn(thread_id="p", index=0, input=InputCheck(text=""), channel="agent", relayed=None)
    assert origin.inherit(relay) is True and origin.inherit(derived) is True and origin.inherit(local) is False and origin.inherit(unknown) is None
    assert origin.inherit(None) is None
    assert origin.is_relayed(unknown) and origin.is_relayed(relay) and not origin.is_relayed(local)
