"""Un tour du noyau Lokkal = UN tour de quota côté cloud, quel que soit le nombre d'appels au modèle et de messages `user`
que le noyau injecte en cours de route (note d'enlisement, cartes tranchées, reprise). Le cloud compte un tour par appel dont
le dernier message est de rôle `user` (`cloud/http.py::_opens_turn`) : les appels d'un même tour doivent être reconnus."""
from __future__ import annotations

from nokker.cloud.http import _opens_turn
from nokker.core.ports import Completion
from nokker.core.turn import Message, Tier, TurnInput, Usage
from tests.unit.bubbles.test_kernel_bubbles import _setup


class Cutter:
    """1er appel : réponse coupée (`length`) → le noyau injecte une consigne de reprise de rôle `user` ; 2e appel : la fin."""

    def __init__(self):
        self.seen: list[list[dict]] = []

    def complete(self, messages, tools, *, reasoning, session_key, max_tokens=2048):
        self.seen.append(messages)
        if len(self.seen) == 1:
            return Completion(message=Message("assistant", content="début de réponse"), usage=Usage(prompt=3, completion=2), model="m",
                              latency_s=0, finish_reason="length")
        return Completion(message=Message("assistant", content="la suite"), usage=Usage(prompt=7, completion=2), model="m", latency_s=0)


def test_an_injected_user_message_is_taken_for_a_new_turn_by_the_cloud_rule(tmp_path):
    hub, k, _, _, _ = _setup(tmp_path, search=False)
    ship = Cutter()
    k.providers[Tier.SHIP] = ship
    t = hub.create_thread("Infra", "alice")
    k.run_turn(TurnInput(t.id, "écris long", sender="alice"))
    assert len(ship.seen) == 2
    opens = [_opens_turn({"messages": m}) for m in ship.seen]
    # DÉFAUT PROUVÉ : UN tour du noyau, DEUX « ouvertures de tour » pour la règle « dernier message = user ».
    assert opens == [True, True]


def test_with_a_turn_id_the_cloud_counts_one_turn_per_new_id():
    from nokker.cloud import http as cloud_http
    from nokker.core.turn_key import turn_id

    cloud_http._turn_ids_seen.clear()
    tid = turn_id("th", 4)
    ends_on_user = {"messages": [{"role": "assistant", "content": "début"}, {"role": "user", "content": "reprends"}]}
    ends_on_tool = {"messages": [{"role": "tool", "content": "résultat"}]}
    assert cloud_http._opens_turn(ends_on_tool, tid, "m1") is True  # 1er appel de ce tour (même sans message user en dernier)
    assert cloud_http._opens_turn(ends_on_user, tid, "m1") is False  # message user injecté en cours de tour : PAS un tour de plus
    assert cloud_http._opens_turn(ends_on_user, turn_id("th", 5), "m1") is True  # tour suivant
    assert cloud_http._opens_turn(ends_on_user, tid, "m2") is True  # un autre appareil : son propre compte
    cloud_http._forget_turn_id(turn_id("th", 5), "m1")
    assert cloud_http._opens_turn(ends_on_user, turn_id("th", 5), "m1") is True  # refus : la nouvelle tentative repasse les portes


def test_without_a_valid_id_the_old_rule_applies():
    from nokker.cloud import http as cloud_http

    user_last = {"messages": [{"role": "user", "content": "salut"}]}
    tool_last = {"messages": [{"role": "tool", "content": "x"}]}
    for bad in ("", "../etc", "ZZZ", "a" * 80):
        assert cloud_http._opens_turn(user_last, bad, "m1") is True and cloud_http._opens_turn(tool_last, bad, "m1") is False


def test_the_provider_sends_the_turn_header_only_inside_a_turn():
    from nokker.core import turn_key

    assert turn_key.current() == ""
    with turn_key.current_turn("th", 3):
        assert turn_key.current() == turn_key.turn_id("th", 3) and "th" not in turn_key.current()
    assert turn_key.current() == ""


class KeySpy(Cutter):
    def __init__(self):
        super().__init__()
        self.keys: list[str] = []

    def complete(self, messages, tools, **kw):
        from nokker.core import turn_key

        self.keys.append(turn_key.current())
        return super().complete(messages, tools, **kw)


def test_the_loop_gives_every_model_call_of_a_turn_the_same_key_and_a_new_turn_a_new_one(tmp_path):
    from nokker.core import turn_key

    hub, k, _, _, _ = _setup(tmp_path, search=False)
    spy = KeySpy()
    k.providers[Tier.SHIP] = spy
    t = hub.create_thread("Infra", "alice")
    k.run_turn(TurnInput(t.id, "écris long", sender="alice"))  # 2 appels (coupure puis suite) : UN tour
    spy.seen.clear()
    k.run_turn(TurnInput(t.id, "encore", sender="alice"))  # tour suivant : 1er appel coupé aussi
    assert len(spy.keys) >= 3 and spy.keys[0] == spy.keys[1] != spy.keys[2]
    assert all(spy.keys) and turn_key.current() == ""


def test_the_kernel_gives_the_turn_origin_to_the_provider_and_the_share_to_the_limits(tmp_path):
    from nokker.core import turn_key
    from nokker.tenancy.context import tenant_scope
    from nokker.tenancy.limits import MemoryUsage, TenantLimits

    hub, k, _, _, _ = _setup(tmp_path, search=False)
    seen: list[str] = []

    class Spy(Cutter):
        def complete(self, messages, tools, **kw):
            seen.append(turn_key.current_origin())
            return Completion(message=Message("assistant", content="ok"), usage=Usage(prompt=1, completion=1), model="m", latency_s=0)

    k.providers[Tier.SHIP] = Spy()
    k.limits = TenantLimits(counter=MemoryUsage(), mode="soft", hard_turns_per_day=10, non_person_share=0.1)
    t = hub.create_thread("Infra", "alice")
    with tenant_scope("tn_aaaaaaaaaaaa"):
        k.run_turn(TurnInput(t.id, "bonjour", sender="alice", origin="headless"))  # 1 tour hors personne : 10 % de 10 = 1
        second = k.run_turn(TurnInput(t.id, "encore", sender="alice", origin="headless"))
        person = k.run_turn(TurnInput(t.id, "moi", sender="alice"))
    assert seen[0] == "headless" and len(seen) == 2 and seen[1] == ""  # le 2e headless est refusé AVANT le modèle ; la personne passe
    assert "limite" in second.reply.lower() and person.reply == "ok"
