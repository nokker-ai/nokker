"""Tour arrêté : aucun appel causé par lui (tâche de fond, sous-agent, titre) ne part APRÈS l'arrêt sur la clé de la
personne (`nokker/byok/context.py::halted`, lu par `ByokProvider.complete` avant tout appel réseau). Un tour demandé
après l'arrêt, lui, part normalement."""
from __future__ import annotations

import contextvars

import pytest

from nokker.byok.context import active as byok_active
from nokker.core import erasures
from nokker.core.loop import TurnCancelled
from nokker.core.turn import TurnInput
from nokker.tenancy.context import tenant_scope
from tests.unit.byok.conftest import FakeEndpoint, make_service
from tests.unit.byok.test_turn import A, EP, KEY_A, turn, world

THREAD = f"{A}:th"
MSG = [{"role": "user", "content": "salut"}]


class Spawn:
    """Point où un tour lance une tâche de fond (comme le titre ou la capture) : le contexte du tour et sa route."""

    def __init__(self) -> None:
        self.ctx: contextvars.Context | None = None
        self.route = None

    def after_turn(self, turn):
        self.ctx, self.route = contextvars.copy_context(), byok_active()
        return None


def chat(ep):
    return [s for s in ep.seen if s["path"].endswith("/chat/completions")]


def spawned_world():
    kernel, router, svc, ep = world()
    spawn = Spawn()
    kernel.learning = spawn
    turn(kernel, A)
    assert spawn.route is not None and len(chat(ep)) == 1
    return kernel, router, ep, spawn


def background_call(spawn):
    return spawn.ctx.run(spawn.route.provider.complete, MSG, [], reasoning=False, session_key="fond")


def test_background_call_after_the_stop_sends_nothing_on_the_persons_key():
    kernel, router, ep, spawn = spawned_world()
    kernel.cancel(THREAD)
    with pytest.raises(TurnCancelled):
        background_call(spawn)
    assert len(chat(ep)) == 1 and router.calls == []  # ni la clé de la personne, ni un repli


def test_background_call_of_a_turn_not_stopped_goes_out_with_the_persons_key():
    kernel, router, ep, spawn = spawned_world()
    kernel.cancel(f"{A}:autre")  # l'arrêt d'un autre fil ne vise pas ce tour
    assert background_call(spawn).message.content.startswith("réponse de api.example.com")
    calls = chat(ep)
    assert len(calls) == 2 and calls[-1]["auth"] == f"Bearer {KEY_A}"


def test_turn_requested_after_a_stop_is_not_refused():
    kernel, router, svc, ep = world()
    spawn = Spawn()
    kernel.learning = spawn
    kernel.cancel(THREAD)  # arrêt AVANT la demande du tour : il ne le vise pas
    t = turn(kernel, A)
    assert t.reply == "réponse de api.example.com (m-large)" and t.error != "cancelled"
    background_call(spawn)  # ni ses tâches de fond
    assert [c["auth"] for c in chat(ep)] == [f"Bearer {KEY_A}"] * 2


def test_subagent_turn_started_after_the_parents_stop_sends_nothing():
    kernel, router, ep, spawn = spawned_world()
    kernel.cancel(THREAD)
    # Sous-agent démarré APRÈS l'arrêt du parent, dans le contexte copié du tour parent (comme `delegate.py`) : sa propre
    # génération est plus récente que l'arrêt, mais le tour qui l'a causé, lui, est arrêté.
    child = spawn.ctx.run(kernel.run_turn, TurnInput(thread_id=f"{THREAD}/sa-1", user_text="tâche", channel="web",
                                                     sender=f"us_{A[3:]}"))
    assert child.error == "cancelled" and len(chat(ep)) == 1 and router.calls == []


def test_account_deleted_after_the_turn_sends_nothing_but_a_note_erasure_does():
    kernel, router, ep, spawn = spawned_world()
    erasures.erase(f"us_{A[3:]}")  # effacement d'une note : le compte reste, l'appel part
    background_call(spawn)
    assert len(chat(ep)) == 2
    erasures.erase(f"us_{A[3:]}", A)  # suppression du compte (`account/delete.py`) : plus rien sur sa clé
    with pytest.raises(TurnCancelled):
        background_call(spawn)
    assert len(chat(ep)) == 2


# ───────────────────────────── titre automatique (tâche de fond réelle) ─────────────────────────────


def test_title_started_after_the_stop_sends_nothing_on_the_persons_key(tmp_path):
    from tests.unit.threads.test_autotitle import _TITLERS, rig, settle

    hub, k, _, _ = rig(tmp_path, timeout_s=5.0)
    try:
        svc, ep = make_service({A}, FakeEndpoint(keys={"api.example.com": KEY_A}))
        k.byok = svc
        with tenant_scope(A):
            svc.put({"default": "byok:perso", "byok": [{"name": "perso", "base_url": EP, "model": "m-large",
                                                        "api_key": KEY_A}]})
            t = hub.create_thread("", "alice")
        titler = hub.autotitle
        checked = titler.still_wanted

        def racy(job, stage):  # l'arrêt arrive juste APRÈS le contrôle du titreur, avant le départ de l'appel
            ok = checked(job, stage)
            if stage == "avant l'appel":
                k.cancel(job.thread_id)
            return ok

        titler.still_wanted = racy
        with tenant_scope(A):
            k.run_turn(TurnInput(t.id, "Tu peux me donner une recette de gratin ?", channel="web", sender="alice"))
        assert len(chat(ep)) == 1  # le tour lui-même, sur la clé de la personne
        settle(hub)
        assert len(chat(ep)) == 1  # le titre n'est pas parti
        assert hub.threads.get(t.id).title_auto is True
    finally:
        while _TITLERS:
            _TITLERS.pop().close()
