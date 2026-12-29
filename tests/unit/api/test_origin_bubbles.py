"""L'origine « venu du web » traverse les deux chemins de bulles : un fil relayé qui écrit à un autre fil (`ask`) et le bouton d'une bulle, par de vraies
requêtes HTTP munies de l'en-tête du relais (la même requête sans l'en-tête reste locale)."""
from __future__ import annotations

import pytest

from tests.unit.api.test_bubbles_routes import call, chat, start

RELAY = {"X-Nokker-Relay": "1"}


def _dest_turns(hub, thread):
    return [t for t in hub.kernel.store.history(thread) if t.channel == "session"]


@pytest.mark.parametrize("headers,expected", [(RELAY, True), ({}, False)])
def test_a_message_with_ask_to_another_thread_keeps_the_origin(headers, expected):
    a, b = f"fil-a-{expected}", f"fil-b-{expected}"  # la marque d'un fil dure : un identifiant par cas
    srv, hub, _ = start("ok")
    try:
        chat(srv, "bonjour", a)
        chat(srv, "bonjour", b)
        st, out = call(srv, "POST", f"/v1/threads/{b}/messages", {"from_thread": a, "text": "fais-le", "ask": True}, headers=headers)
        assert st == 202, out
        turns = _dest_turns(hub, b)
        assert turns and all(t.relayed is expected for t in turns)
    finally:
        srv.stop()


@pytest.mark.parametrize("headers,expected", [(RELAY, True), ({}, False)])
def test_a_bubble_button_keeps_the_origin(headers, expected):
    srv, hub, _ = start("ok")
    try:
        thread = f"fil-c-{expected}"
        chat(srv, "bonjour", thread)
        b = hub.create_kernel_bubble(thread, kind="brief", title="t", state={}, status="idle", actions=[{"id": "go", "label": "Go"}])
        st, out = call(srv, "POST", f"/v1/bubbles/{b.id}/actions/go", {}, headers=headers)
        assert st in (200, 202), out
        turns = _dest_turns(hub, thread)
        assert turns and all(t.relayed is expected for t in turns)
    finally:
        srv.stop()


def test_a_relayed_thread_writing_to_another_marks_that_thread_for_good():
    from nokker.qa import origin

    srv, hub, _ = start("ok")
    try:
        chat(srv, "bonjour", "fil-d")
        chat(srv, "bonjour", "fil-e")
        call(srv, "POST", "/v1/threads/fil-e/messages", {"from_thread": "fil-d", "text": "x", "ask": True}, headers=RELAY)
        assert origin.thread_relayed(hub.kernel.store, "fil-e") is True
        chat(srv, "suite locale", "fil-e")  # reprise locale du même fil
        assert hub.kernel.store.history("fil-e")[-1].relayed is True
    finally:
        srv.stop()
