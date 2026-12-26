"""Arrêt du fil PENDANT un appel modèle (tour principal ou sous-agent) : aucun outil ne part après l'arrêt.

Vrais noyaux : l'enfant est une copie du parent (`dataclasses.replace`, comme le serveur) ; seul `Kernel.cancel` du fil
PARENT est appelé (aucun `cancel_children`) : l'arrêt du parent doit suffire à couper l'enfant."""
from __future__ import annotations

import dataclasses
import threading

from nokker.core.loop import Kernel
from nokker.core.ports import Completion, ToolSpec
from nokker.core.turn import Effect, Message, Tier, ToolCall, ToolResult, TurnInput, Usage
from nokker.tools.delegate import DelegateToolSource
from nokker.tools.registry import Registry
from tests.unit.test_loop_contract import Ctx, Esc, GatesFake, Inv, LedgerFake, Mem, Pol, StoreFake

WAIT = 5.0


class Base:
    def __init__(self):
        self.calls = []

    def specs(self):
        return [ToolSpec("calendar_list", "agenda", {"type": "object"}, Effect.READ)]

    def call(self, name, args, c):
        self.calls.append((name, c.thread_id))
        return ToolResult(call_id="", name=name, content="ok")


class Model:
    """Parent : délègue (ou, `direct`, demande l'outil lui-même). L'appel modèle `blocked_on` (« child » ou « parent »)
    attend le feu vert du test, puis demande `calendar_list`. Tout appel qui a déjà un résultat d'outil répond du texte."""

    model = "scripted"

    def __init__(self, blocked_on):
        self.blocked_on = blocked_on
        self.entered, self.go = threading.Event(), threading.Event()

    def complete(self, messages, tools, *, reasoning, session_key, max_tokens=2048):
        who = "child" if "/sa-" in session_key else "parent"
        if any(m["role"] == "tool" for m in messages):
            msg = Message("assistant", "fini")
        elif who == "parent" and self.blocked_on == "child":
            msg = Message("assistant", tool_calls=[ToolCall("d1", "delegate", {"tasks": [{"goal": "lis l'agenda"}],
                                                                                "isolate": False})])
        else:
            if who == self.blocked_on:
                self.entered.set()
                self.go.wait(WAIT)
            msg = Message("assistant", tool_calls=[ToolCall(f"c-{who}", "calendar_list", {})])
        return Completion(message=msg, usage=Usage(prompt=1), model="scripted", latency_s=0.0)


def world(model):
    inv, base = Inv(), Base()
    parent = Kernel(store=StoreFake(), context=Ctx(), memory=Mem(), invariants=inv, gates=GatesFake(inv),
                    escalator=Esc(), policy=Pol(), providers={Tier.SHIP: model}, tools=None, ledger=LedgerFake())
    src = DelegateToolSource(lambda registry, tid, observer: dataclasses.replace(parent, tools=registry,
                                                                                 observer=observer), None)
    parent.tools = Registry(sources=[base, src])
    src.bind(parent.tools)
    return parent, base


def _run(parent, model):
    out = {}
    th = threading.Thread(target=lambda: out.setdefault("turn", parent.run_turn(
        TurnInput(thread_id="t1", user_text="regarde mon agenda", channel="cli"))), daemon=True)
    th.start()
    assert model.entered.wait(WAIT)
    parent.cancel("t1")  # arrêt pendant l'appel modèle bloqué
    model.go.set()
    th.join(WAIT * 2)
    assert not th.is_alive(), "le tour ne finit pas"
    return out["turn"]


def test_stop_during_a_child_model_call_the_child_runs_no_tool():
    model = Model(blocked_on="child")
    parent, base = world(model)
    turn = _run(parent, model)
    assert base.calls == []  # ni l'enfant ni le parent n'ont exécuté d'outil après l'arrêt
    assert turn.error == "cancelled"


def test_stop_during_the_main_model_call_runs_no_tool():
    model = Model(blocked_on="parent")
    parent, base = world(model)
    turn = _run(parent, model)
    assert base.calls == [] and turn.error == "cancelled"
