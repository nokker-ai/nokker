"""Routes Arrête et Guide dans le VRAI `make_handler` (boucle locale, port éphémère, jeton, Host) :
docs/DESKTOP-DIRECT.md §2.2. Drapeau éteint : la route n'existe pas (404) et aucune bulle `task` n'est émise."""
from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from nokker.api.server import make_handler
from nokker.local.api import LOCAL_OWNER, LocalApi
from tests.unit.api.test_server import make_kernel


def _serve(tmp_path, desktop: bool):
    conf = {"token_path": str(tmp_path / "tok"), "state_dir": str(tmp_path / "state")}
    if desktop:
        conf["desktop"] = {"enabled": True, "mode": "session", "apps": {"session": ["gnome-text-editor"]}}
    api = LocalApi.from_config(conf, port=8742)
    kernel = make_kernel()
    api.kernel_for_test = kernel  # type: ignore[attr-defined]  (le test pose « un tour tourne » sur le fil)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(kernel, {api.token: LOCAL_OWNER}, local_api=api))
    port = httpd.server_address[1]
    api.allowed_hosts = frozenset({f"127.0.0.1:{port}"})
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    return api, port, httpd, t


@pytest.fixture
def on(tmp_path):
    api, port, httpd, t = _serve(tmp_path, True)
    yield api, port
    httpd.shutdown()
    t.join(timeout=5)


@pytest.fixture
def off(tmp_path):
    api, port, httpd, t = _serve(tmp_path, False)
    yield api, port
    httpd.shutdown()
    t.join(timeout=5)


def _req(port, path, *, token=None, host=None, body=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers=headers,
                                 data=json.dumps(body).encode() if body is not None else None)
    if host:
        req.add_unredirected_header("Host", host)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def test_guide_route_auth_host_and_codes(on):
    api, port = on
    path = "/v1/threads/th_x/guide"
    assert _req(port, path, body={"text": "plus vite"})[0] == 401                       # sans jeton
    assert _req(port, path, token="faux", body={"text": "plus vite"})[0] == 401          # mauvais jeton
    assert _req(port, path, token=api.token, host="attaquant.example", body={"text": "x"})[0] == 403  # Host étranger
    assert _req(port, path, token=api.token, body={"text": 5})[0] == 400                 # pas un texte
    assert _req(port, path, token=api.token, body={"text": "   "})[0] == 400             # vide
    status, body = _req(port, path, token=api.token, body={"text": "plus vite"})
    assert status == 409 and body["error"]["code"] == "no_task"                          # rien en cours
    api.desktop.flow.begin_step("th_x", "alice", "desktop.snapshot", turn=1)
    api.kernel_for_test.controls.begin("th_x")                                            # un tour tourne sur le fil
    for i in range(3):
        assert _req(port, path, token=api.token, body={"text": f"consigne {i}"}) == (202, {"accepted": True})
    status, body = _req(port, path, token=api.token, body={"text": "une de trop"})
    assert status == 429 and body["error"]["code"] == "too_many_guides"                  # au-delà de 3 en attente
    assert api.desktop.flow.take_guide("th_x") == ["consigne 0", "consigne 1", "consigne 2"]


def test_guide_route_refuses_when_the_task_is_open_but_no_turn_is_running(on):
    api, port = on
    path = "/v1/threads/th_y/guide"
    api.desktop.flow.begin_step("th_y", "alice", "desktop.snapshot", turn=1)               # bulle « en cours »…
    status, body = _req(port, path, token=api.token, body={"text": "trop tard"})           # …mais aucun tour ne tourne
    assert status == 409 and body["error"]["code"] == "no_task"
    assert api.desktop.flow.take_guide("th_y") == []                                        # rien n'a été mis en file
    assert _req(port, path, token=api.token, body={"text": "   "})[0] == 400                # vide : 400 avant 409
    api.kernel_for_test.controls.begin("th_y")
    assert _req(port, path, token=api.token, body={"text": "maintenant"}) == (202, {"accepted": True})


def test_cancel_route_stops_the_task(on):
    api, port = on
    assert _req(port, "/v1/threads/th_x/cancel", body={})[0] == 401
    api.desktop.flow.begin_step("th_x", "alice", "desktop.click", turn=1)
    status, body = _req(port, "/v1/threads/th_x/cancel", token=api.token, body={})
    assert status == 202 and body["desktop_cancelled"] == {"flow": 1, "steps": 0, "tasks": 0}
    assert api.desktop.flow.stopped("th_x", 1)


def test_flag_off_means_no_route_no_field_no_flow(off):
    api, port = off
    assert api.desktop is None
    assert _req(port, "/v1/threads/th_x/guide", token=api.token, body={"text": "x"})[0] == 404
    status, body = _req(port, "/v1/threads/th_x/cancel", token=api.token, body={})
    assert status == 202 and "desktop_cancelled" not in body  # la réponse d'Arrête est identique à l'octet près
