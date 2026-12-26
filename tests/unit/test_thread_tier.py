"""Palier choisi par fil : Auto / Ship / Deep (docs/THREAD-TIER.md) — politique, plafonds, jamais de repli silencieux, API."""
from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from nokker.api.events import EventBus
from nokker.api.server import _wire_thread_tier, make_handler
from nokker.bubbles.hub import BubbleHub
from nokker.bubbles.memory import InMemoryBubbles
from nokker.byok.context import ByokRoute, turn_scope as byok_turn_scope
from nokker.config import NokkerConfig
from nokker.core import person_texts as ptx
from nokker.core.ports import RouteState
from nokker.core.turn import InputCheck, Message, Tier, Turn, TurnInput
from nokker.route import thread_tier
from nokker.route.policy import PolicyV1
from nokker.tenancy.context import INTERNAL_TENANT, tenant_scope
from nokker.tenancy.limits import LimitedPolicy, MemoryUsage, TenantLimits
from nokker.threads.memory import InMemoryThreads
from tests.unit.api.test_server import _Server, make_kernel
from tests.unit.test_loop_contract import Pol, ScriptedProvider, kernel

T = "tn_cloud"
ALL = (Tier.SMALL, Tier.SHIP, Tier.DEEP)


def _state(text="bonjour", thread="t1", index=0, call_index=0):
    turn = Turn(thread_id=thread, index=index, input=InputCheck(text=text))
    return RouteState(turn=turn, call_index=call_index)


def _limits(deep=2):
    return TenantLimits(counter=MemoryUsage(), mode="hard", turns_per_day=40, turns_per_week=200,
                        hard_turns_per_day=50, deep_per_day=deep)


def _world(choices, *, deep=2, uncapped=False, script=(), deep_script=()):
    k, _tools, ship, deep_p = kernel(list(script) or [Message("assistant", "réponse ship")], list(deep_script))
    k.limits = None
    limits = _limits(deep)
    inner = thread_tier.ThreadTierPolicy(inner=Pol(), choice=lambda tid: choices.get(tid),
                                         served=lambda: tuple(k.providers), uncapped=uncapped)
    k.policy = LimitedPolicy(inner=inner, limits=limits)
    return k, ship, deep_p, limits


def _run(k, tenant=T, text="salut", thread="t1"):
    with tenant_scope(tenant):
        return k.run_turn(TurnInput(thread, text))


def _used(limits, tenant=T):
    from nokker.tenancy.limits import day_window

    day, _ = day_window(limits.clock())
    return limits.counter.read(tenant, "", day.date(), "deep")


# ───────────────────────────── Auto : routage inchangé ─────────────────────────────
@pytest.mark.parametrize("text", ["bonjour", "merci !", "corrige le bug dans app.py", "résume ce document pour moi"])
def test_auto_is_the_old_routing_unchanged(text):
    old = PolicyV1(available=lambda: ALL)
    new = thread_tier.ThreadTierPolicy(inner=PolicyV1(available=lambda: ALL), choice=lambda tid: None, served=lambda: ALL)
    for call_index in (0, 1):
        a = old.choose(_state(text, thread="a", call_index=call_index))
        b = new.choose(_state(text, thread="b", call_index=call_index))
        assert (a.tier, a.reasoning, a.reason) == (b.tier, b.reasoning, b.reason) and not b.forced and not b.blocked


def test_auto_through_limited_policy_is_identical_to_before():
    limits = _limits(1)
    plain = LimitedPolicy(inner=Pol(), limits=limits)
    wrapped = LimitedPolicy(inner=thread_tier.ThreadTierPolicy(inner=Pol(), choice=lambda t: None, served=lambda: ALL), limits=limits)
    with tenant_scope(T):
        assert wrapped.choose(_state()) == plain.choose(_state())


def test_choice_unknown_value_in_store_is_auto():
    p = thread_tier.ThreadTierPolicy(inner=Pol(), choice=lambda tid: "astra", served=lambda: ALL)
    d = p.choose(_state())
    assert d.tier is Tier.SHIP and not d.forced


# ───────────────────────────── Ship / Deep imposés ─────────────────────────────
def test_ship_and_deep_are_chosen_by_the_policy():
    p = thread_tier.ThreadTierPolicy(inner=PolicyV1(available=lambda: ALL), choice={"s": "ship", "d": "deep"}.get,
                                     served=lambda: ALL)
    s = p.choose(_state("corrige le bug dans app.py", thread="s"))  # Auto irait en Deep
    d = p.choose(_state("merci !", thread="d"))  # Auto irait en petit palier
    assert (s.tier, s.forced) == (Tier.SHIP, True) and (d.tier, d.forced) == (Tier.DEEP, True)
    assert "palier ship choisi" in s.reason and "classe code" in s.reason  # motif du routage gardé à la suite
    assert d.reasoning is True and s.reasoning is False


def test_forced_deep_turn_runs_on_deep_only():
    k, ship, deep, _ = _world({"t1": "deep"}, deep_script=[Message("assistant", "réponse deep")])
    turn = _run(k)
    assert turn.reply == "réponse deep" and deep.seen and not ship.seen
    assert [c.tier for c in turn.calls] == [Tier.DEEP]


def test_forced_ship_ignores_the_redo_deep_escalation():
    k, ship, deep, _ = _world({"t1": "ship"}, script=[Message("assistant", "brouillon")], deep_script=[Message("assistant", "deep")])
    k.gates.redo_once = True
    turn = _run(k)
    assert turn.reply == "brouillon" and not deep.seen and [c.tier for c in turn.calls] == [Tier.SHIP]


# ───────────────────────────── plafonds ─────────────────────────────
def test_forced_deep_counts_in_deep_per_day_on_the_cloud():
    k, ship, deep, limits = _world({"t1": "deep"}, deep=2, deep_script=[Message("assistant", "d1"), Message("assistant", "d2")])
    assert _run(k).reply == "d1" and _used(limits) == 1
    assert _run(k).reply == "d2" and _used(limits) == 2


def test_forced_deep_at_the_cap_gives_a_message_never_free_deep_nor_ship():
    k, ship, deep, limits = _world({"t1": "deep"}, deep=1, deep_script=[Message("assistant", "d1")])
    assert _run(k).reply == "d1"
    turn = _run(k)
    assert turn.reply == ptx.THREAD_TIER_DEEP_CAP["fr"]
    assert turn.failure["code"] == "thread_tier_unavailable" and not ship.seen and len(deep.seen) == 1  # aucun Deep offert
    assert any(v.rule == "router:thread_tier" for v in turn.verdicts)


def test_forced_deep_with_no_deep_right_at_all_is_refused_not_served():
    k, ship, deep, limits = _world({"t1": "deep"}, deep=0, deep_script=[Message("assistant", "ne doit pas partir")])
    turn = _run(k)
    assert turn.reply == ptx.THREAD_TIER_DEEP_CAP["fr"] and not deep.seen and not ship.seen


def test_forced_deep_has_no_cap_on_lokkal():
    k, ship, deep, limits = _world({"t1": "deep"}, deep=0, uncapped=True,
                                   deep_script=[Message("assistant", "d1"), Message("assistant", "d2")])
    assert _run(k, INTERNAL_TENANT).reply == "d1" and _run(k, INTERNAL_TENANT).reply == "d2"
    assert _used(limits, INTERNAL_TENANT) == 0


# ───────────────────────────── jamais de repli silencieux ─────────────────────────────
@pytest.mark.parametrize("forced", ["ship", "deep"])
def test_forced_tier_not_served_gives_a_message_no_fallback_choice_kept(forced):
    choices = {"t1": forced}
    k, ship, deep, _ = _world(choices)
    k.providers = {t: p for t, p in k.providers.items() if t is not Tier(forced)}
    other = next(iter(k.providers.values()))
    turn = _run(k)
    assert turn.reply == ptx.THREAD_TIER_ABSENT["fr"].format(tier=forced.capitalize())
    assert not other.seen and turn.failure["code"] == "thread_tier_unavailable" and not turn.escalated
    assert choices == {"t1": forced}  # choix conservé


class _Boom:
    model = "boom"

    def __init__(self, exc):
        self.exc, self.n = exc, 0

    def complete(self, messages, tools, *, reasoning, session_key, max_tokens=2048):
        self.n += 1
        raise self.exc


def test_forced_deep_error_gives_a_message_no_fallback_to_ship():
    k, ship, deep, _ = _world({"t1": "deep"})
    k.providers[Tier.DEEP] = boom = _Boom(RuntimeError("HTTP 502 de https://amont.example.test/v1"))
    turn = _run(k)
    assert turn.reply == ptx.THREAD_TIER_DOWN["fr"].format(tier="Deep", why=ptx.FAILURE_LABELS["service"]["fr"])
    assert not ship.seen and boom.n >= 1 and not turn.escalated and "amont.example" not in turn.reply


def test_forced_deep_quota_reached_gives_the_message_no_fallback():
    k, ship, deep, _ = _world({"t1": "deep"})
    k.providers[Tier.DEEP] = _Boom(RuntimeError("HTTP 429 quota exceeded: retry_at 2026-12-23T00:00:00Z insufficient_quota"))
    turn = _run(k)
    assert turn.failure["code"] == "thread_tier_unavailable" and not ship.seen and turn.reply.startswith("Le palier « Deep »")


def test_auto_keeps_the_existing_fallback_deep_to_ship():
    from nokker.core.ports import RouteDecision as RD

    k, ship, deep, _ = _world({})
    k.providers[Tier.DEEP] = _Boom(RuntimeError("HTTP 502"))
    k._choose_route = lambda state: RD(tier=Tier.DEEP, reasoning=False, reason="auto")
    turn = _run(k)
    assert turn.reply == "réponse ship" and ship.seen


@pytest.mark.parametrize("lang", ["fr", "en", "de", "it"])
def test_down_texts_exist_in_four_languages(lang):
    from nokker.core.loop import thread_tier_down_reply

    exc = RuntimeError("HTTP 502")
    for out in (thread_tier_down_reply("deep", exc, lang), thread_tier_down_reply("ship", None, lang, blocked="unavailable"),
                thread_tier_down_reply("deep", None, lang, blocked="deep_per_day")):
        assert out.strip() and "{" not in out and "https" not in out


# ───────────────────────────── BYOK / modèle de fil prime ─────────────────────────────
def test_byok_or_thread_model_keeps_its_behaviour_over_the_tier():
    p = thread_tier.ThreadTierPolicy(inner=Pol(), choice=lambda tid: "deep", served=lambda: ALL)
    route = ByokRoute(name="perso", provider=ScriptedProvider([]), own_key=True, from_thread=True)
    with byok_turn_scope(route):
        d = p.choose(_state())
    assert d.tier is Tier.SHIP and not d.forced  # le choix ne touche pas un tour à modèle choisi
    assert p.choose(_state()).forced  # hors BYOK, il s'applique


# ───────────────────────────── stores : persistance ─────────────────────────────
def test_memory_store_persists_choice_and_other_updates_do_not_erase_it():
    th = InMemoryThreads()
    t = th.create("a", "alice")
    assert t.tier_choice is None
    th.set_tier(t.id, "deep")
    th.update(t.id, working=True)  # écriture concurrente d'un autre champ
    assert th.get(t.id).tier_choice == "deep"
    th.set_tier(t.id, None)
    assert th.get(t.id).tier_choice is None


def test_thread_json_carries_tier_choice_as_auto_ship_deep():
    th = InMemoryThreads()
    t = th.create("a", "alice")
    from nokker.threads.types import thread_to_json

    assert thread_to_json(t)["tier_choice"] == "auto"
    th.set_tier(t.id, "ship")
    assert thread_to_json(th.get(t.id))["tier_choice"] == "ship"


def test_normalize():
    assert thread_tier.normalize("AUTO") is None and thread_tier.normalize("ship") == "ship"
    for bad in ("astra", "", None, 3):
        with pytest.raises(ValueError):
            thread_tier.normalize(bad)


# ───────────────────────────── API ─────────────────────────────
KEYS = {"key-alice": "alice", "key-bruno": "bruno"}


def _start(*, tiers=(Tier.SHIP, Tier.DEEP), deep_per_day=20, same_model=False):
    bus = EventBus()
    hub = BubbleHub(threads=InMemoryThreads(), bubbles=InMemoryBubbles(), publish=bus.publish,
                    known_users=frozenset(KEYS.values()), spawn=lambda fn: fn())
    k = make_kernel("ok")
    base = next(iter(k.providers.values()))
    if not getattr(base, "model", None):
        base.model = "ship-model"  # le fournisseur factice de test n'a pas de modèle : sans lui, rien n'est comparable
    k.providers = {t: base for t in tiers}
    if Tier.DEEP in k.providers and not same_model:  # Deep sur un AUTRE modèle que Ship (sinon le sélecteur ne le propose pas)
        import copy

        deep = copy.copy(base)
        deep.model = "deep-model"
        k.providers[Tier.DEEP] = deep
    k.observer = hub
    hub.kernel = k
    hub.scrub = k.invariants.scrub_output
    cfg = NokkerConfig(model_names={"qwen/qwen3.8-27b": "Qwen 3.8 27B"})
    _wire_thread_tier(hub, k, cfg, _limits(deep_per_day))
    handler = make_handler(k, KEYS, None, approvals=None, events=bus, hub=hub, known_users=frozenset(KEYS.values()))
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    th = threading.Thread(target=httpd.serve_forever, daemon=True)
    th.start()
    return _Server(httpd=httpd, thread=th, port=httpd.server_address[1]), hub, bus, k


def _call(srv, method, path, body=None, key="key-alice"):
    h = {"Content-Type": "application/json", "Authorization": f"Bearer {key}"}
    req = urllib.request.Request(srv.url(path), data=json.dumps(body).encode() if body is not None else None,
                                 method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        raw = e.read()
        return e.code, (json.loads(raw) if raw else None)


@pytest.fixture
def api():
    srv, hub, bus, k = _start()
    yield srv, hub, bus, k
    srv.stop()


def test_put_tier_200_and_get_and_list_carry_the_fields(api):
    srv, hub, bus, k = api
    tid = _call(srv, "POST", "/v1/threads", {"title": "x"})[1]["id"]
    st, one = _call(srv, "GET", f"/v1/threads/{tid}")
    assert one["thread"]["tier_choice"] == "auto" and one["thread"]["tier_available"] == ["ship", "deep"]
    assert one["thread"]["tier_effective"] is None and "model_name" in one["thread"]
    st, out = _call(srv, "PUT", f"/v1/threads/{tid}/tier", {"tier": "deep"})
    assert st == 200 and out == {"thread_id": tid, "tier_choice": "deep", "tier_available": ["ship", "deep"]}
    assert _call(srv, "GET", f"/v1/threads/{tid}")[1]["thread"]["tier_choice"] == "deep"
    assert [t["tier_choice"] for t in _call(srv, "GET", "/v1/threads")[1]] == ["deep"]
    assert hub.threads.get(tid).tier_choice == "deep"
    st, out = _call(srv, "PUT", f"/v1/threads/{tid}/tier", {"tier": "auto"})
    assert st == 200 and out["tier_choice"] == "auto" and hub.threads.get(tid).tier_choice is None


def test_put_tier_emits_thread_tier_event(api):
    srv, hub, bus, k = api
    seen = []
    hub.publish = lambda name, data: seen.append((name, data))
    tid = _call(srv, "POST", "/v1/threads", {"title": "x"})[1]["id"]
    seen.clear()
    assert _call(srv, "PUT", f"/v1/threads/{tid}/tier", {"tier": "ship"})[0] == 200
    ev = [d for n, d in seen if n == "thread.tier"]
    assert len(ev) == 1 and ev[0]["thread_id"] == tid and ev[0]["tier_choice"] == "ship" and ev[0]["_audience"] == ["alice"]


def test_put_tier_400_unknown_and_missing(api):
    srv, *_ = api
    tid = _call(srv, "POST", "/v1/threads", {"title": "x"})[1]["id"]
    for body in ({"tier": "astra"}, {}, {"tier": 3}):
        assert _call(srv, "PUT", f"/v1/threads/{tid}/tier", body)[0] == 400
    assert _call(srv, "PUT", "/v1/threads/th_000000000000/tier", {"tier": "ship"})[0] == 404


def test_put_tier_403_for_a_member_who_is_not_the_owner_and_for_a_stranger(api):
    srv, *_ = api
    tid = _call(srv, "POST", "/v1/threads", {"title": "x"})[1]["id"]
    assert _call(srv, "PATCH", f"/v1/threads/{tid}", {"members": ["bruno"]})[0] == 200
    assert _call(srv, "PUT", f"/v1/threads/{tid}/tier", {"tier": "deep"}, key="key-bruno")[0] == 403
    stranger = _call(srv, "POST", "/v1/threads", {"title": "y"}, key="key-bruno")[1]["id"]
    assert _call(srv, "PUT", f"/v1/threads/{stranger}/tier", {"tier": "deep"})[0] == 403


def test_put_tier_unavailable_gives_409_with_the_list():
    srv, hub, _, _ = _start(tiers=(Tier.SHIP,))
    try:
        tid = _call(srv, "POST", "/v1/threads", {"title": "x"})[1]["id"]
        st, body = _call(srv, "PUT", f"/v1/threads/{tid}/tier", {"tier": "deep"})
        assert st == 409 and body["error"]["code"] == "tier_unavailable" and body["error"]["available"] == ["ship"]
        assert _call(srv, "GET", f"/v1/threads/{tid}")[1]["thread"]["tier_available"] == ["ship"]
        assert _call(srv, "PUT", f"/v1/threads/{tid}/tier", {"tier": "ship"})[0] == 200
        assert _call(srv, "PUT", f"/v1/threads/{tid}/tier", {"tier": "auto"})[0] == 200
    finally:
        srv.stop()


def test_deep_not_offered_to_an_account_without_deep_right():
    srv, *_ = _start(deep_per_day=0)
    try:
        # hors Lokkal, hors locataire interne : l'appelant des tests est le locataire interne ; on vérifie la fonction directe
        from nokker.route.thread_tier import available

        assert available((Tier.SHIP, Tier.DEEP), deep_enabled=False) == ["ship"]
        assert available((Tier.DEEP,), deep_enabled=True) == ["deep"] and available((Tier.SMALL,)) == []
    finally:
        srv.stop()


def test_threads_without_owner_agent_and_subagent_have_no_choice(api):
    srv, hub, *_ = api
    agent = hub.create_thread("passage", "alice", origin={"kind": "agent", "agent_id": "a", "run_id": "r"})
    st, _body = _call(srv, "PUT", f"/v1/threads/{agent.id}/tier", {"tier": "deep"})
    assert st == 400
    assert _call(srv, "GET", f"/v1/threads/{agent.id}")[1]["thread"]["tier_available"] == []
    orphan = hub.threads.create("sans propriétaire", None, thread_id="th_orphan", members=["alice"])
    assert _call(srv, "PUT", f"/v1/threads/{orphan.id}/tier", {"tier": "deep"})[0] in (403, 404)
    assert _call(srv, "PUT", "/v1/threads/th_aaaaaaaaaaaa/sa-x/tier", {"tier": "deep"})[0] == 404


def test_tier_effective_is_the_last_tier_really_served_and_model_name_is_readable(api):
    from nokker.core.model_line import SERVED

    srv, hub, bus, k = api
    SERVED.record("ship", "qwen/qwen3.8-27b")
    req = urllib.request.Request(srv.url("/v1/chat/completions"), method="POST", headers={
        "Authorization": "Bearer key-alice", "X-Session-Id": "sess-tier", "Content-Type": "application/json"},
        data=json.dumps({"model": "hermes-agent", "messages": [{"role": "user", "content": "bonjour à toi"}]}).encode())
    assert urllib.request.urlopen(req, timeout=5).status == 200
    one = _call(srv, "GET", "/v1/threads/sess-tier")[1]["thread"]
    assert one["tier_effective"] == "ship" and one["tier_choice"] == "auto"
    assert one["model_name"] == "Qwen 3.8 27B" and "/" not in one["model_name"]


def test_forced_tier_with_no_tier_effective_shows_the_chosen_model_name():
    from nokker.core.model_line import SERVED

    srv, hub, _, k = _start()
    try:
        SERVED.record("deep", "qwen/qwen3.8-27b")
        tid = _call(srv, "POST", "/v1/threads", {"title": "x"})[1]["id"]
        assert _call(srv, "PUT", f"/v1/threads/{tid}/tier", {"tier": "deep"})[0] == 200
        one = _call(srv, "GET", f"/v1/threads/{tid}")[1]["thread"]
        assert one["model_name"] == "Qwen 3.8 27B" and one["tier_effective"] is None
    finally:
        srv.stop()


def test_capability_thread_tier_follows_the_hub():
    from nokker.api import capabilities as caps

    caps.configure(None)
    f = caps.for_caller("alice", local=False, local_owner=False, ledger=False, hub=True, approvals=False, agents=False,
                        shares=False)["features"]
    assert f["thread_tier"] is True
    f = caps.for_caller("alice", local=False, local_owner=False, ledger=False, hub=False, approvals=False, agents=False,
                        shares=False)["features"]
    assert f["thread_tier"] is False


def test_tenant_isolation_a_thread_of_another_tenant_is_unreachable():
    hub = BubbleHub(threads=InMemoryThreads(), bubbles=InMemoryBubbles(), known_users=frozenset(),
                    spawn=lambda fn: fn())
    with tenant_scope("tn_a"):
        t = hub.create_thread("x", "us_a")
        hub.set_thread_tier(t.id, "us_a", "deep")
    with tenant_scope("tn_b"):
        from nokker.threads.types import ThreadNotFound

        with pytest.raises(ThreadNotFound):
            hub.set_thread_tier(t.id, "us_a", None)
    assert hub.threads.get(t.id).tier_choice == "deep"


# ── `tier_unavailable_reason` : champ explicite (contrat du sélecteur), jamais déduit de tier_effective ≠ tier_choice ──
def test_unavailable_reason_is_deep_cap_at_the_cap_and_none_before():
    k, ship, deep, limits = _world({"t1": "deep"}, deep=1, deep_script=[Message("assistant", "d1")])
    assert k.tier_unavailable_reason("t1") is None
    assert _run(k).reply == "d1" and k.tier_unavailable_reason("t1") is None
    _run(k)  # plafond atteint : le tour ne part pas
    assert k.tier_unavailable_reason("t1") == "deep_cap"


def test_unavailable_reason_is_unavailable_when_the_forced_tier_is_not_served():
    k, ship, deep, _ = _world({"t1": "deep"}, deep=0)
    _run(k)
    assert k.tier_unavailable_reason("t1") == "deep_cap"  # aucun droit Deep : même cause que le plafond
    k2, ship2, deep2, _ = _world({"t1": "deep"})
    k2.providers.pop(Tier.DEEP, None)  # palier non servi sur cette installation
    _run(k2)
    assert k2.tier_unavailable_reason("t1") == "unavailable"


def test_unavailable_reason_is_down_on_an_upstream_error_and_cleared_by_a_served_call():
    k, ship, deep, _ = _world({"t1": "deep"}, deep_script=[Message("assistant", "revenu")])
    good = k.providers[Tier.DEEP]
    k.providers[Tier.DEEP] = _Boom(RuntimeError("HTTP 502 de https://amont.example.test/v1"))
    _run(k)
    assert k.tier_unavailable_reason("t1") == "down"
    k.providers[Tier.DEEP] = good  # l'amont revient : le prochain appel servi efface la raison
    assert _run(k).reply == "revenu" and k.tier_unavailable_reason("t1") is None


def test_unavailable_reason_is_per_thread():
    k, ship, deep, _ = _world({"t1": "deep"}, deep=0)
    _run(k)
    assert k.tier_unavailable_reason("t1") == "deep_cap" and k.tier_unavailable_reason("autre") is None


def test_thread_view_carries_the_reason_only_for_a_forced_choice(api):
    srv, hub, bus, k = api
    req = urllib.request.Request(srv.url("/v1/chat/completions"), method="POST", headers={
        "Authorization": "Bearer key-alice", "X-Session-Id": "sess-reason", "Content-Type": "application/json"},
        data=json.dumps({"model": "hermes-agent", "messages": [{"role": "user", "content": "bonjour à toi"}]}).encode())
    assert urllib.request.urlopen(req, timeout=5).status == 200
    one = _call(srv, "GET", "/v1/threads/sess-reason")[1]["thread"]
    assert "tier_unavailable_reason" in one and one["tier_unavailable_reason"] is None
    k._tier_unavailable["sess-reason"] = "down"  # noqa: SLF001  (un palier forcé en panne)
    assert _call(srv, "GET", "/v1/threads/sess-reason")[1]["thread"]["tier_unavailable_reason"] is None  # Auto : jamais montré
    assert _call(srv, "PUT", "/v1/threads/sess-reason/tier", {"tier": "ship"})[0] == 200
    assert _call(srv, "GET", "/v1/threads/sess-reason")[1]["thread"]["tier_unavailable_reason"] == "down"
    assert _call(srv, "PUT", "/v1/threads/sess-reason/tier", {"tier": "auto"})[0] == 200
    assert _call(srv, "GET", "/v1/threads/sess-reason")[1]["thread"]["tier_unavailable_reason"] is None


def test_deep_is_neither_listed_nor_acceptable_when_it_is_the_same_model_as_ship():
    """Sélecteur honnête : une config où Deep = Ship ne propose pas Deep (liste) et refuse de le forcer (409 existant)."""
    srv, hub, _, _ = _start(same_model=True)
    try:
        tid = _call(srv, "POST", "/v1/threads", {"title": "x"})[1]["id"]
        assert _call(srv, "GET", f"/v1/threads/{tid}")[1]["thread"]["tier_available"] == ["ship"]
        st, body = _call(srv, "PUT", f"/v1/threads/{tid}/tier", {"tier": "deep"})
        assert st == 409 and body["error"]["code"] == "tier_unavailable" and body["error"]["available"] == ["ship"]
        assert _call(srv, "PUT", f"/v1/threads/{tid}/tier", {"tier": "ship"})[0] == 200
    finally:
        srv.stop()


def test_normal_config_keeps_deep_listed_and_acceptable():
    srv, *_ = _start()
    try:
        tid = _call(srv, "POST", "/v1/threads", {"title": "x"})[1]["id"]
        assert _call(srv, "GET", f"/v1/threads/{tid}")[1]["thread"]["tier_available"] == ["ship", "deep"]
        assert _call(srv, "PUT", f"/v1/threads/{tid}/tier", {"tier": "deep"})[0] == 200
    finally:
        srv.stop()


def test_same_model_needs_the_same_model_and_the_same_endpoint():
    from types import SimpleNamespace as P

    from nokker.route.thread_tier import same_model

    assert same_model({Tier.SHIP: P(model="m", base_url="u"), Tier.DEEP: P(model="m", base_url="u")}) is True
    assert same_model({Tier.SHIP: P(model="m", base_url="u"), Tier.DEEP: P(model="m", base_url="autre")}) is False
    assert same_model({Tier.SHIP: P(model="m", base_url="u"), Tier.DEEP: P(model="n", base_url="u")}) is False
    assert same_model({Tier.SHIP: P(model="m")}) is False and same_model({Tier.DEEP: P(model="m")}) is False
    assert same_model({Tier.SHIP: P(), Tier.DEEP: P()}) is False  # modèle illisible : Deep reste proposé
    assert same_model(None) is False
