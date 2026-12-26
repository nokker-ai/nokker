"""Les accès LÉGITIMES SANS APPAREIL restent ouverts après le contrôle de révocation, sur une vraie route qui passe par `_authenticate`
(`GET /v1/devices`) : clé Bearer statique, jeton local du Lokkal, session d'accès du web local, propriétaire par la passerelle ; et tout
jeton qui n'est PAS une session d'appareil fait seulement rendre `None` à `verify_session` (aucune exception, aucun refus nouveau). Le jeton
de passerelle (cloud/gateway_auth) et le SSO : voir les derniers tests."""
from __future__ import annotations

import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from nokker.api.server import make_handler
from nokker.approvals.memory import InMemoryApprovals
from nokker.local.api import LOCAL_OWNER
from tests.unit.api.test_approvals_routes import make_kernel_with_approvals
from tests.unit.test_local_api import _api


def _get(httpd, token, headers=None):
    h = {"Authorization": f"Bearer {token}", **(headers or {})}
    req = urllib.request.Request(f"http://127.0.0.1:{httpd.server_address[1]}/v1/devices", headers=h)
    try:
        return urllib.request.urlopen(req, timeout=5).status
    except urllib.error.HTTPError as e:
        return e.code


def test_static_key_local_token_access_session_and_relayed_owner_stay_open(tmp_path):
    api = _api(tmp_path)
    ap = InMemoryApprovals()
    kernel, _ = make_kernel_with_approvals(ap)
    handler = make_handler(kernel, {"cle-statique": "carol", api.token: LOCAL_OWNER}, local_api=api, open_api=False, approvals=ap)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    api.allowed_hosts = frozenset({f"127.0.0.1:{httpd.server_address[1]}"})
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        access_token = api.access_sessions.exchange(api.access_sessions.mint()["code"], "navigateur")["token"]
        assert _get(httpd, "cle-statique") == 200  # clé Bearer statique (api_keys)
        assert _get(httpd, api.token) == 200  # jeton local du Lokkal (is_local_token)
        assert _get(httpd, access_token) == 200  # session d'accès du web local (access_sessions, échangée contre un code)
        api.relayed_owner = lambda auth: {"sub": "owner"}  # type: ignore[method-assign]  # propriétaire par la passerelle (jeton signé)
        assert _get(httpd, "jeton-relaye", {"X-Nokker-Relay": "1"}) == 200
        assert _get(httpd, "inconnu") == 401  # contre-épreuve : un jeton inconnu reste refusé
        assert _get(httpd, "") == 401
        # le contrôle de révocation ne change RIEN pour eux, même quand un appareil a été supprimé
        d = ap.enroll_device("alice", "banc", "spki-a")
        ap.delete_device(d.id)
        assert _get(httpd, "cle-statique") == 200 and _get(httpd, api.token) == 200 and _get(httpd, access_token) == 200
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_every_non_session_credential_only_returns_none_from_verify_session(tmp_path):
    api = _api(tmp_path)
    ap = InMemoryApprovals()
    code = api.access_sessions.mint()["code"]
    access_token = api.access_sessions.exchange(code, "navigateur")["token"]
    fake_jwt = ".".join(["a" * 12, "b" * 14, "c" * 8])
    for token in ("", "cle-statique", api.token, access_token, fake_jwt,  # jeton de passerelle (forme d'un JWT signé, construit ici : rien d'un vrai jeton)
                  "x" * 300, "é\u0000"):
        assert ap.verify_session(token) is None  # comme avant : ni exception ni refus nouveau, juste « pas une session »
        assert ap.session_revoked(token) is True  # (flux : n'est appelé que pour un jeton qui était une session à l'ouverture)


def test_the_gateway_access_token_and_sso_never_depend_on_a_session_row(tmp_path):
    """Jeton d'ACCÈS de passerelle : signé par nokker.ai, vérifié par `relayed_owner` (jamais par `verify_session`). SSO : `sso/idp.py`
    n'émet aucune session ; il confirme un appareil (`confirm_device_by_sso`) et le client ouvre ensuite sa session par `create_session`
    (tests/unit/approvals/test_session_paths.py::test_session_of_an_sso_device_lives)."""
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[3] / "nokker"
    for rel in ("cloud/gateway_auth.py", "sso/idp.py", "sso/service.py"):
        text = (root / rel).read_text(encoding="utf-8")
        assert not re.search(r"verify_session|_store_session|create_session|Session\(token=", text), rel


def _chat(httpd, token, headers=None):
    h = {"Authorization": f"Bearer {token}", "Content-Type": "application/json", **(headers or {})}
    req = urllib.request.Request(f"http://127.0.0.1:{httpd.server_address[1]}/v1/chat/completions", data=b"{}", method="POST", headers=h)
    try:
        return urllib.request.urlopen(req, timeout=8).status
    except urllib.error.HTTPError as e:
        return e.code


def test_the_same_credentials_stay_open_on_a_route_that_goes_through_authenticate(tmp_path):
    """`POST /v1/chat/completions` passe par `_authenticate` (et non `_resolve_identity`, que le test ci-dessus exerce) : le jeton local du Lokkal,
    la clé statique, le propriétaire relayé et la session d'accès y valent toujours 200, AVANT comme APRÈS la suppression d'un appareil. Une garde
    d'appareil ajoutée dans `_authenticate` fait rougir ce test."""
    api = _api(tmp_path)
    ap = InMemoryApprovals()
    kernel, _ = make_kernel_with_approvals(ap)
    handler = make_handler(kernel, {"cle-statique": "carol", api.token: LOCAL_OWNER}, local_api=api, open_api=False, approvals=ap)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    api.allowed_hosts = frozenset({f"127.0.0.1:{httpd.server_address[1]}"})
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        access_token = api.access_sessions.exchange(api.access_sessions.mint()["code"], "navigateur")["token"]
        api.relayed_owner = lambda auth: {"sub": "owner"}  # type: ignore[method-assign]  # propriétaire par la passerelle (jeton signé)

        def all_four():
            return (_chat(httpd, "cle-statique"), _chat(httpd, api.token), _chat(httpd, access_token),
                    _chat(httpd, "jeton-relaye", {"X-Nokker-Relay": "1"}))

        assert all_four() == (200, 200, 200, 200)
        assert _chat(httpd, "inconnu") == 401 and _chat(httpd, "") == 401  # contre-épreuve : la route refuse bien un inconnu
        d = ap.enroll_device("alice", "banc", "spki-a")
        ap.delete_device(d.id)
        assert all_four() == (200, 200, 200, 200)  # APRÈS la suppression d'un appareil : rien ne bouge
    finally:
        httpd.shutdown()
        httpd.server_close()
