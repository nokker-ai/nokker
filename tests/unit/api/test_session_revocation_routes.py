"""Révocation par HTTP : un appareil supprimé ou révoqué ne laisse JAMAIS vivre ses sessions (requête suivante refusée), un flux `/v1/events`
déjà ouvert est coupé à sa prochaine vérification, les autres sessions du compte restent. La passerelle (`/v1/gateway/authorize`) prend son
identité par `approvals.verify_session` (server.py `identity`) : même contrôle, vérifié ici au niveau de `verify_session`."""
from __future__ import annotations

import time
import urllib.error
import urllib.request

import pytest

from nokker.api import server as server_mod
from nokker.api.events import EventBus
from nokker.approvals.memory import InMemoryApprovals
from nokker.approvals.types import Session
from tests.unit.api.test_approvals_routes import _http_error_status, make_kernel_with_approvals, start_full_server


def _login(ap, device, token):
    now = time.time()
    ap._store_session(Session(token=token, user=device.user, device_id=device.id, created_at=now, expires_at=now + 3600))


def _status(srv, path, token):
    try:
        return urllib.request.urlopen(urllib.request.Request(srv.url(path), headers={"Authorization": f"Bearer {token}"}), timeout=5).status
    except urllib.error.HTTPError as e:
        return e.code


def _setup():
    ap = InMemoryApprovals()
    bus = EventBus()
    ap.on_event = bus.publish
    kernel, _ = make_kernel_with_approvals(ap)
    bench, phone = ap.enroll_device("alice", "banc", "spki-a"), ap.enroll_device("alice", "iphone", "spki-b")
    for d in (bench, phone):
        d.status = "approved"
        ap._store_device(d)
    _login(ap, bench, "tok-bench")
    _login(ap, phone, "tok-phone")
    srv = start_full_server(kernel, approvals=ap, events=bus, api_keys={"cle": "carol"})
    return ap, srv, bench, phone


def test_a_deleted_device_is_refused_on_the_next_request_and_the_other_sessions_stay():
    ap, srv, bench, phone = _setup()
    try:
        assert _status(srv, "/v1/devices", "tok-bench") == 200 and _status(srv, "/v1/devices", "tok-phone") == 200
        ap.delete_device(bench.id)
        assert _status(srv, "/v1/devices", "tok-bench") == 401  # la requête suivante est refusée
        assert _status(srv, "/v1/devices", "tok-phone") == 200  # l'autre appareil du même compte : intact
    finally:
        srv.stop()


def test_an_orphan_session_already_in_the_base_and_a_revoked_device_are_refused_without_any_write():
    ap, srv, bench, phone = _setup()
    try:
        bench.status = "revoked"  # révocation SANS suppression : la session ne vit pas
        ap._store_device(bench)
        assert ap.verify_session("tok-bench") is None and _status(srv, "/v1/devices", "tok-bench") == 401
        assert ap._load_session("tok-bench") is not None  # aucune écriture : la ligne reste, elle est seulement refusée
        orphan = Session(token="tok-orphan", user="alice", device_id="appareil-disparu", created_at=time.time(), expires_at=time.time() + 3600)
        ap._store_session(orphan)  # session héritée d'avant la correction : appareil absent de la table
        assert ap.verify_session("tok-orphan") is None and _status(srv, "/v1/devices", "tok-orphan") == 401
        assert ap.verify_session("tok-phone") is not None
    finally:
        srv.stop()


def test_an_open_event_stream_is_closed_at_its_next_check_after_the_device_is_deleted(monkeypatch):
    monkeypatch.setattr(server_mod, "STREAM_REVALIDATE_S", 0.2)
    ap, srv, bench, phone = _setup()
    try:
        resp = urllib.request.urlopen(urllib.request.Request(srv.url("/v1/events"), headers={"Authorization": "Bearer tok-bench"}), timeout=10)
        other = urllib.request.urlopen(urllib.request.Request(srv.url("/v1/events"), headers={"Authorization": "Bearer tok-phone"}), timeout=10)
        ap.delete_device(bench.id)
        t0 = time.monotonic()
        body = resp.read()  # ne rend la main qu'à la FIN du flux : le serveur ferme (chunk final), il ne reste pas ouvert
        assert body.replace(b": keep-alive\n\n", b"") == b""  # rien que des battements avant la coupure, aucune donnée
        assert time.monotonic() - t0 < 5
        assert _status(srv, "/v1/events", "tok-bench") == 401  # la reconnexion est refusée
        assert other.fp is not None and not other.isclosed()  # le flux de l'autre appareil reste ouvert
        other.close()
    finally:
        srv.stop()


def test_a_static_key_stream_is_never_cut_by_the_session_check(monkeypatch):
    monkeypatch.setattr(server_mod, "STREAM_REVALIDATE_S", 0.2)
    ap, srv, bench, phone = _setup()
    try:
        resp = urllib.request.urlopen(urllib.request.Request(srv.url("/v1/events"), headers={"Authorization": "Bearer cle"}), timeout=10)
        ap.delete_device(bench.id)
        time.sleep(0.8)
        assert not resp.isclosed()
        resp.close()
    finally:
        srv.stop()


def test_no_renewal_token_exists_for_a_session():
    """Il n'y a que `create_session` pour émettre un jeton de session (`POST /v1/sessions` : défi signé par la clé de l'appareil) ; un appareil
    supprimé ne peut plus en obtenir (`DeviceNotFound`)."""
    from nokker.approvals.errors import DeviceNotFound

    ap = InMemoryApprovals()
    d = ap.enroll_device("alice", "banc", "spki-a")
    ap.delete_device(d.id)
    with pytest.raises(DeviceNotFound):
        ap.create_session(d.id, "defi", "signature")
    assert _http_error_status(lambda: (_ for _ in ()).throw(urllib.error.HTTPError("u", 401, "x", {}, None))) == 401


def test_the_capability_is_true_and_removing_the_device_then_gives_its_session_a_401():
    """Bout en bout, tel que le web le lit : la capacité `device_removal_cuts_sessions` vaut vrai, puis la suppression d'un appareil
    (par la route, avec sa session propre et celle d'un autre appareil du compte) : sa session reçoit 401 à la requête suivante."""
    import json

    ap, srv, bench, phone = _setup()
    try:
        req = urllib.request.Request(srv.url("/v1/capabilities"), headers={"Authorization": "Bearer tok-phone"})
        assert json.loads(urllib.request.urlopen(req, timeout=5).read())["features"]["device_removal_cuts_sessions"] is True
        assert _status(srv, "/v1/devices", "tok-bench") == 200
        # suppression PAR LA ROUTE, depuis l'autre appareil du compte (« ?confirm=true » : le garde du dernier appareil décisionnaire)
        delete = urllib.request.Request(srv.url(f"/v1/devices/{bench.id}?confirm=true"), method="DELETE",
                                        headers={"Authorization": "Bearer tok-phone"})
        assert urllib.request.urlopen(delete, timeout=5).status == 200
        assert _status(srv, "/v1/devices", "tok-bench") == 401  # sa session est coupée
        assert _status(srv, "/v1/devices", "tok-phone") == 200  # l'autre session du compte reste
    finally:
        srv.stop()
