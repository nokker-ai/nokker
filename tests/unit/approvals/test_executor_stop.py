"""Cartes et arrêt du fil (`Kernel.cancel`, `ApprovalExecutor`) : une carte créée AVANT l'arrêt de son fil (ou de son
parent, pour un sous-agent en attente de la carte) et approuvée après ne s'exécute pas ; une carte DÉJÀ en cours
d'exécution au moment de l'arrêt va à son terme. Seul `Kernel.cancel` est appelé ici (pas le balayage du serveur)."""
from __future__ import annotations

import threading
import time

from nokker.approvals.executor import ApprovalExecutor
from nokker.approvals.memory import InMemoryApprovals
from nokker.core.loop import Kernel
from nokker.core.ports import Completion, ToolSpec
from nokker.core.turn import Decision, Effect, Gate, InputCheck, Message, Tier, ToolCall, ToolResult, Turn, Usage, Verdict
from tests.unit.test_loop_contract import Ctx, Esc, GatesFake, Inv, LedgerFake, Mem, Pol, StoreFake
from tests.unit.tools.test_delegate_cards import approve, child_card

WAIT = 5.0
CANCELLED = "annulé par l'utilisateur"


class Base:
    """`infra_lvextend` (carte) ; `gate` posé : l'outil attend le feu vert du test avant de rendre."""

    def __init__(self):
        self.calls = []
        self.entered, self.gate = threading.Event(), None

    def core(self):
        return []

    def spec(self, n):
        return ToolSpec(n, n, {}, Effect.DESTRUCTIVE) if n == "infra_lvextend" else None

    def find(self, q, limit=5):
        return []

    def index(self):
        return [("infra_lvextend", "lvm")]

    def call(self, name, args, c):
        self.entered.set()
        if self.gate is not None:
            self.gate.wait(WAIT)
        self.calls.append((name, c.thread_id))
        return ToolResult(call_id="", name=name, content="volume agrandi")


class Model:
    model = "scripted"

    def complete(self, messages, tools, *, reasoning, session_key, max_tokens=2048):
        return Completion(message=Message("assistant", "suite"), usage=Usage(prompt=1), model="scripted", latency_s=0.0)


def world():
    inv, approvals, base = Inv(), InMemoryApprovals(), Base()
    k = Kernel(store=StoreFake(), context=Ctx(), memory=Mem(), invariants=inv, gates=GatesFake(inv), escalator=Esc(),
               policy=Pol(), providers={Tier.SHIP: Model()}, tools=base, ledger=LedgerFake(), approvals=approvals)
    executor = ApprovalExecutor(kernel=k, approvals=approvals)
    published = []
    executor.on_result = lambda a, content, is_error, ms: published.append((a.id, content, is_error))
    return k, approvals, base, executor, published


def card(approvals, thread_id):
    turn = Turn(thread_id=thread_id, index=0, input=InputCheck(text="agrandis"))
    return approvals.request(turn, ToolCall(id="c1", name="infra_lvextend", arguments={"size": "50G"}),
                             Verdict(gate=Gate.ACTION, decision=Decision.HITL, layer=1, rule="permissions:default",
                                     strength="standard"), None, notify=False)


def test_card_created_then_thread_stopped_then_approved_the_executor_refuses():
    k, approvals, base, executor, published = world()
    c = card(approvals, "th_card")
    k.cancel("th_card")
    assert executor.run(approve(approvals)) is None
    assert base.calls == []
    a = approvals.get(c.id)
    assert (a.status, a.error) == ("failed", CANCELLED)
    assert published == [(c.id, CANCELLED, True)]  # le `tool.result` de l'appel en attente part en erreur


def test_card_created_after_the_stop_still_runs():
    k, approvals, base, executor, _ = world()
    k.cancel("th_card")
    c = card(approvals, "th_card")
    executor.run(approve(approvals))
    assert base.calls == [("infra_lvextend", "th_card")] and approvals.get(c.id).status == "executed"


def test_pending_card_of_a_parked_child_stop_of_the_parent_then_approval_nothing_runs():
    for background in (False, True):
        parent, approvals, base, src, executor, published, c, st = child_card(background)
        executor.subagent_kernel = src.kernel_for_card
        assert src.kernel_for_card(st["thread_id"]) is not None  # l'enfant attend encore sa carte (parqué)
        parent.cancel("t1")  # arrêt du PARENT seulement, après la création de la carte de l'enfant
        assert executor.run(c) is None
        assert base.calls == []
        a = approvals.get(c.id)
        assert (a.status, a.error) == ("failed", CANCELLED)


def test_card_already_running_when_the_thread_is_stopped_goes_to_its_end():
    k, approvals, base, executor, _ = world()
    base.gate = threading.Event()
    c = card(approvals, "th_card")
    th = threading.Thread(target=executor.run, args=(approve(approvals),), daemon=True)
    th.start()
    assert base.entered.wait(WAIT)
    k.cancel("th_card")  # l'outil de la carte tourne déjà
    base.gate.set()
    th.join(WAIT)
    assert not th.is_alive()
    assert base.calls == [("infra_lvextend", "th_card")]
    assert approvals.get(c.id).status == "executed"


def test_clock_set_back_between_card_creation_and_stop_the_card_is_still_stale(monkeypatch):
    k, approvals, base, executor, _ = world()
    c = card(approvals, "th_card")
    back = c.created_at - 3600
    monkeypatch.setattr(time, "time", lambda: back)  # horloge reculée d'une heure avant l'arrêt
    approvals.clock = lambda: back
    k.cancel("th_card")
    assert executor.run(approve(approvals)) is None
    assert base.calls == [] and approvals.get(c.id).status == "failed"


def test_clock_set_back_after_the_stop_a_card_created_after_still_runs(monkeypatch):
    k, approvals, base, executor, _ = world()
    k.cancel("th_card")
    back = time.time() - 3600
    monkeypatch.setattr(time, "time", lambda: back)  # horloge reculée après l'arrêt : la carte paraît « plus ancienne »
    approvals.clock = lambda: back
    c = card(approvals, "th_card")
    executor.run(approve(approvals))
    assert base.calls == [("infra_lvextend", "th_card")] and approvals.get(c.id).status == "executed"
