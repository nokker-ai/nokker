"""Arrêt d'un fil par la personne (`Kernel.cancel`, générations d'arrêt de nokker/core/stops.py) : un arrêt vise le tour en
cours ET le tour en file à ce moment, jamais un tour demandé après lui."""
from __future__ import annotations

import threading
import time

from nokker.core.ports import Completion
from nokker.core.turn import Message, TurnInput, Usage
from tests.unit.test_pause_steer import WAIT, finish, kernel, run_bg, tc

TH = "th_stop"


class GatedProvider:
    """Le PREMIER appel attend le feu vert du test (`go`) et demande un outil ; les suivants répondent du texte."""

    def __init__(self):
        self.calls = 0
        self.entered, self.go = threading.Event(), threading.Event()

    def complete(self, messages, tools, *, reasoning, session_key, max_tokens=2048):
        self.calls += 1
        if self.calls == 1:
            self.entered.set()
            self.go.wait(WAIT)
            msg = Message(role="assistant", content=None, tool_calls=[tc("calendar_list")])
        else:
            msg = Message(role="assistant", content="voilà")
        return Completion(message=msg, usage=Usage(prompt=1, completion=1), model="m", latency_s=0)


def _wait_queued(k, n=1):
    lock = k.turn_locks.get(TH)
    deadline = time.monotonic() + WAIT
    while lock.waiting() < n:
        assert time.monotonic() < deadline, "le second tour n'est jamais entré dans la file"
        time.sleep(0.005)


def test_stop_while_a_turn_is_queued_the_queued_turn_never_reaches_the_model():
    prov = GatedProvider()
    k, tools, _ = kernel([], provider=prov)
    th_a, out_a = run_bg(k, TurnInput(thread_id=TH, user_text="premier", channel="cli"))
    assert prov.entered.wait(WAIT)
    th_b, out_b = run_bg(k, TurnInput(thread_id=TH, user_text="second, en file", channel="cli"))
    _wait_queued(k)
    k.cancel(TH)  # le premier est dans son appel modèle, le second attend sa place
    prov.go.set()
    a, b = finish(th_a, out_a), finish(th_b, out_b)
    assert a.error == "cancelled" and tools.called == []  # l'outil demandé pendant l'arrêt ne part pas
    assert b.error == "cancelled"
    assert prov.calls == 1  # le tour en file n'a fait AUCUN appel modèle
    assert not k.cancel_requested(TH)  # l'arrêt est consommé : rien ne colle au fil


def test_a_turn_submitted_after_a_stop_is_not_cancelled():
    k, tools, _ = kernel([Message(role="assistant", content="bonjour")])
    k.cancel(TH)  # arrêt sans tour en cours
    turn = k.run_turn(TurnInput(thread_id=TH, user_text="salut", channel="cli"))
    assert turn.error is None and turn.reply == "bonjour"


def test_a_turn_submitted_after_a_stop_while_the_previous_runs_is_not_cancelled():
    prov = GatedProvider()
    k, tools, _ = kernel([], provider=prov)
    th_a, out_a = run_bg(k, TurnInput(thread_id=TH, user_text="premier", channel="cli"))
    assert prov.entered.wait(WAIT)
    k.cancel(TH)
    th_b, out_b = run_bg(k, TurnInput(thread_id=TH, user_text="demandé après l'arrêt", channel="cli"))
    _wait_queued(k)
    prov.go.set()
    a, b = finish(th_a, out_a), finish(th_b, out_b)
    assert a.error == "cancelled" and tools.called == []
    assert b.error is None and b.reply == "voilà" and prov.calls == 2
