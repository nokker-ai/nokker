"""Titre automatique et arrêt du fil : un titre mis en file pour un tour dont le fil a été arrêté ne part pas, même si un
nouveau tour démarre aussitôt sur le fil (générations d'arrêt, `Kernel.stopped_since`)."""
from __future__ import annotations

from tests.unit.threads.test_autotitle import _blocked_first_title, _close_titlers, rig, settle, turn  # noqa: F401


def test_title_in_queue_then_stop_then_new_turn_makes_no_title_call(tmp_path):
    hub, k, model, _ = rig(tmp_path, timeout_s=5.0)
    _blocked_first_title(hub, k, model)
    t = hub.create_thread("", "alice")
    turn(k, t.id)  # titre mis en file derrière le premier
    k.cancel(t.id)
    turn(k, t.id, "et pour quatre personnes ?")  # nouveau tour aussitôt : il n'est pas annulé…
    assert model.turn_calls == 3
    model.gate.set()
    settle(hub)
    assert len(model.title_calls) == 1  # … mais le titre du tour arrêté ne part pas (aucun appel au Router)
    assert hub.threads.get(t.id).title == "Nouvelle session"
