"""`PATCH /v1/threads/{id}` accepte `pinned` (propriétaire seulement, booléen) et rend `pinned` dans la lecture et la liste ;
un titre posé par la personne (même renvoyé) éteint `title_auto`. Vraies requêtes HTTP en boucle locale."""
from __future__ import annotations

from tests.unit.api.test_bubbles_routes import call, start


def _thread_with_member(srv):
    st, t = call(srv, "POST", "/v1/threads", {"title": "Infra"})
    assert st == 201 and t["pinned"] is False
    assert call(srv, "PATCH", f"/v1/threads/{t['id']}", {"members": ["bruno"]})[0] == 200
    return t["id"]


def test_owner_pins_and_it_persists_in_read_and_list():
    srv, hub, bus = start()
    try:
        tid = _thread_with_member(srv)
        st, out = call(srv, "PATCH", f"/v1/threads/{tid}", {"pinned": True})
        assert st == 200 and out["pinned"] is True and hub.threads.get(tid).pinned is True
        st, one = call(srv, "GET", f"/v1/threads/{tid}")
        assert one["thread"]["pinned"] is True
        st, lst = call(srv, "GET", "/v1/threads")
        assert [x["pinned"] for x in lst if x["id"] == tid] == [True]
        st, out = call(srv, "PATCH", f"/v1/threads/{tid}", {"pinned": False})
        assert out["pinned"] is False and call(srv, "GET", f"/v1/threads/{tid}")[1]["thread"]["pinned"] is False
    finally:
        srv.stop()


def test_member_cannot_pin_and_non_boolean_is_400():
    srv, hub, _ = start()
    try:
        tid = _thread_with_member(srv)
        assert call(srv, "PATCH", f"/v1/threads/{tid}", {"pinned": True}, key="key-bruno")[0] == 403
        assert hub.threads.get(tid).pinned is False
        for bad in ("true", 1, "yes", [True]):
            assert call(srv, "PATCH", f"/v1/threads/{tid}", {"pinned": bad})[0] == 400
        assert hub.threads.get(tid).pinned is False
    finally:
        srv.stop()


def test_pin_emits_thread_updated_to_the_audience():
    srv, hub, bus = start()
    try:
        tid = _thread_with_member(srv)
        seen = []
        hub.publish = lambda t, d: seen.append((t, d))
        call(srv, "PATCH", f"/v1/threads/{tid}", {"pinned": True})
        ev = [d for t, d in seen if t == "thread.updated"]
        assert ev and ev[-1]["thread"]["pinned"] is True and set(ev[-1]["_audience"]) == {"alice", "bruno"}
    finally:
        srv.stop()


def test_title_patch_clears_title_auto_even_with_same_title():
    srv, hub, _ = start()
    try:
        st, t = call(srv, "POST", "/v1/threads", {"title": ""})
        assert hub.threads.get(t["id"]).title_auto is True
        assert call(srv, "PATCH", f"/v1/threads/{t['id']}", {"title": t["title"]})[0] == 200
        assert hub.threads.get(t["id"]).title_auto is False
        st, t2 = call(srv, "POST", "/v1/threads", {"title": "Nommé"})
        assert hub.threads.get(t2["id"]).title_auto is False
    finally:
        srv.stop()


def test_capability_thread_pin_follows_the_hub():
    from nokker.api import capabilities as caps

    on = caps.for_caller("alice", local=False, local_owner=False, ledger=False, hub=True, approvals=False, agents=False,
                         shares=False)["features"]
    off = caps.for_caller("alice", local=False, local_owner=False, ledger=False, hub=False, approvals=False, agents=False,
                          shares=False)["features"]
    assert on["thread_pin"] is True and off["thread_pin"] is False


def test_capability_over_http_with_the_hub():
    srv, _, _ = start()
    try:
        st, body = call(srv, "GET", "/v1/capabilities")
        assert st == 200 and body["features"]["thread_pin"] is True and body["features"]["threads"] is True
    finally:
        srv.stop()
