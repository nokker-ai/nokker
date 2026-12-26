"""Notifications sans contenu de la machine (nokker/local/notify.py) : `awaiting_approval` seulement APRÈS le dépôt de la
carte chez nokker.ai (avec `approval_id`), `turn_done` seulement pour un tour long que personne n'attendait
(`local.notify_min_turn_s`), et ce que porte `turn.done` (`duration_s`, `waited`)."""
from __future__ import annotations

import httpx
import pytest

from nokker.approvals.memory import InMemoryApprovals
from nokker.local.notify import DEFAULT_MIN_TURN_S, MachineNotify, parse_min_turn_s
from nokker.local.remote_approvals import RemoteApprovals
from nokker.tenancy.context import INTERNAL_TENANT, tenant_scope
from tests.unit.approvals.test_memory_approvals import make_call, make_turn, make_verdict
from tests.unit.bubbles.conftest import Recorder, scrub

MID = "mc_0123456789abcdef"


class Net:
    """nokker.ai simulé : dépôt (statut réglable) et notifications (corps gardés)."""

    def __init__(self, deposit_status: int = 201, error: bool = False) -> None:
        self.deposit_status, self.error = deposit_status, error
        self.notified: list[dict] = []
        self.deposits: list[dict] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        import json
        body = json.loads(request.content or b"{}")
        if request.url.path == "/v1/gateway/notify":
            self.notified.append(body)
            return httpx.Response(202, json={})
        if request.url.path == "/v1/gateway/approvals":
            if self.error:
                raise httpx.ConnectError("réseau coupé")
            self.deposits.append(body)
            return httpx.Response(self.deposit_status, json={})
        return httpx.Response(200, json={"decisions": []})


def _rig(net: Net, ra: dict | None = None, **kw):
    client = httpx.Client(transport=httpx.MockTransport(net.handler))
    notify = MachineNotify(base_url="https://app.nokker.ai", token=lambda: "tok", client=client, sync=True,
                           title_of=lambda tid: "Titre", mirrored=lambda: False, burst_window_s=0, **kw)
    local = InMemoryApprovals()
    local.on_event = lambda k, d: notify.observe(k, {**d, "_tenant": INTERNAL_TENANT})
    worker = RemoteApprovals(base_url="https://app.nokker.ai", token=lambda: "tok", account=lambda: "us_x",
                             approvals=local, apply=lambda a: None, client=client, state={"machine_id": MID},
                             **(ra or {}))
    return notify, local, worker


def _card(local, strength="strong", **args):
    with tenant_scope(INTERNAL_TENANT):
        return local.request(make_turn(), make_call(**args), make_verdict(strength), None)


def test_strong_card_notifies_once_after_deposit_with_approval_id():
    net = Net()
    _, local, worker = _rig(net)
    card = _card(local)
    assert net.notified == []  # posée, pas encore déposée : aucune notification
    assert worker.sync_once() == 1
    assert net.notified == [{"kind": "awaiting_approval", "thread_id": card.thread_id, "approval_id": card.id,
                             "title": None}]
    assert worker.sync_once() == 0 and len(net.notified) == 1  # relance : jamais deux fois


@pytest.mark.parametrize("status", [409, 400, 413, 500])
def test_refused_deposit_notifies_nothing(status):
    net = Net(deposit_status=status)
    _, local, worker = _rig(net)
    _card(local)
    assert worker.sync_once() == 0 and net.notified == []


def test_network_error_on_deposit_notifies_nothing_then_retry_notifies_once():
    net = Net(error=True)
    _, local, worker = _rig(net)
    _card(local)
    assert worker.sync_once() == 0 and net.notified == []
    net.error = False
    assert worker.sync_once() == 1 and len(net.notified) == 1


def test_undeposited_cards_do_not_notify():
    net = Net()
    _, local, worker = _rig(net)
    _card(local, "standard")  # standard, option éteinte
    _card(local)  # forte mais « à payer » : jamais déposée
    worker.local_only = lambda a: True
    assert worker.sync_once() == 0 and net.notified == []


def test_standard_card_notifies_when_option_on():
    net = Net()
    _, local, worker = _rig(net, ra={"standard": True})
    card = _card(local, "standard")
    assert worker.sync_once() == 1
    assert [n["approval_id"] for n in net.notified] == [card.id] and net.deposits[0]["title"] == card.tool_name


# ───────────────────────── turn_done : durée et attente ─────────────────────────

def _turn_done(notify, tid="th1", duration=None, waited=False, **extra):
    data = {"thread_id": tid, "waited": waited, "origin_kind": "web", **extra}
    if duration is not None:
        data["duration_s"] = duration
    notify.observe("turn.done", data)


def _plain(net, **kw):
    kw.setdefault("burst_window_s", 0)  # regroupement : tests/unit/test_notify_rules.py
    return MachineNotify(base_url="https://app.nokker.ai", token=lambda: "tok", sync=True,
                         client=httpx.Client(transport=httpx.MockTransport(net.handler)), **kw)


def test_short_waited_turn_nothing():
    net = Net()
    _turn_done(_plain(net), duration=5.0, waited=True)
    assert net.notified == []


def test_long_turn_without_client_notifies():
    net = Net()
    _turn_done(_plain(net), duration=120.5, waited=False)
    assert [n["kind"] for n in net.notified] == ["turn_done"]


def test_short_turn_without_client_nothing():
    net = Net()
    _turn_done(_plain(net), duration=30.0, waited=False)
    assert net.notified == []


def test_long_waited_turn_nothing():
    net = Net()
    _turn_done(_plain(net), duration=300.0, waited=True)
    assert net.notified == []


def test_approval_notifies_after_deposit_and_agent_notifies():
    net = Net()
    notify, local, worker = _rig(net)
    _card(local)
    worker.sync_once()
    notify.observe("agent.run", {"agent_id": "ag", "run": {"status": "succeeded", "thread_id": "tha", "trigger": "manual"}})
    notify.observe("agent.run", {"run": {"status": "failed", "thread_id": "thb"}})
    assert [n["kind"] for n in net.notified] == ["awaiting_approval", "agent_done", "agent_failed"]


def test_min_turn_zero_is_old_behaviour_and_debounce_stays():
    net = Net()
    n = _plain(net, min_turn_s=0)
    _turn_done(n, duration=1.0, waited=True)
    _turn_done(n, duration=500.0)  # débounce 60 s du même fil
    assert [x["kind"] for x in net.notified] == ["turn_done"]


def test_skipped_short_turn_does_not_consume_the_debounce():
    net = Net()
    n = _plain(net)
    _turn_done(n, duration=3.0)
    _turn_done(n, duration=200.0)
    assert len(net.notified) == 1


def test_missing_duration_counts_as_short():
    net = Net()
    _turn_done(_plain(net))
    assert net.notified == []


def test_parse_min_turn_s():
    assert parse_min_turn_s(None) == (DEFAULT_MIN_TURN_S, None) and DEFAULT_MIN_TURN_S == 120.0
    assert parse_min_turn_s(0) == (0.0, None) and parse_min_turn_s(90) == (90.0, None)
    for bad in (-1, "60", True, float("nan")):
        v, w = parse_min_turn_s(bad)
        assert v == 120.0 and w and "notify_min_turn_s" in w


# ───────────────────────── ce que porte turn.done ─────────────────────────

def test_hub_turn_done_carries_duration_and_waited():
    from nokker.bubbles.hub import BubbleHub
    from nokker.bubbles.memory import InMemoryBubbles
    from nokker.core.turn import InputCheck, Turn
    from nokker.threads.memory import InMemoryThreads
    from tests.unit.bubbles.conftest import Clock

    clk, rec = Clock(1000.0), Recorder()
    hub = BubbleHub(threads=InMemoryThreads(), bubbles=InMemoryBubbles(), publish=rec, scrub=scrub,
                    known_users=frozenset({"alice"}), spawn=lambda fn: fn(), clock=clk)
    t = hub.create_thread("T", "alice")

    def mk(idx):
        return Turn(thread_id=t.id, index=idx, input=InputCheck(text="x"), channel="api", sender="alice")

    a = mk(0)
    hub.turn_started(a)
    clk.t += 125.4
    hub.turn_done(a)
    b = mk(1)
    hub.turn_started(b)
    clk.t += 2.0
    with hub.waiting(t.id):
        hub.turn_done(b)
    done = rec.of("turn.done")
    assert done[0]["duration_s"] == 125.4 and done[0]["waited"] is False
    assert done[1]["duration_s"] == 2.0 and done[1]["waited"] is True
    assert hub._waiting == {}  # compteur relâché
