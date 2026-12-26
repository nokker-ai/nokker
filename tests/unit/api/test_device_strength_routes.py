"""Routes d'ajout d'un appareil FORT (docs/APPROVALS.md §3.1ter) : co-signature, récupération différée, annulation. Vraies
requêtes HTTP en boucle locale. Compte `us_…` d'un testeur (MemoryTenancy), identité = clé Bearer du compte."""
from __future__ import annotations

import hashlib
import json
import threading
import urllib.error
from http.server import ThreadingHTTPServer

import pytest

from nokker.api.server import make_handler
from nokker.approvals.memory import InMemoryApprovals
from nokker.onboarding import http as onboarding_http
from nokker.tenancy.store import MemoryTenancy
from tests.unit.api.test_approvals_routes import _post, make_kernel_with_approvals
from tests.unit.api.test_server import _Server
from tests.unit.approvals.conftest import gen_keypair
from tests.unit.approvals.test_webauthn import ORIGIN, _assertion


class Codes:
    def __init__(self):
        self.sent, self.good = [], "123456"

    def start_recovery(self, account_id, email, lang, ip):
        self.sent.append((account_id, email, lang))

    def check_recovery(self, account_id, code):
        return code == self.good


@pytest.fixture
def world():
    tenancy = MemoryTenancy()
    acc = tenancy.create_account("alice@example.com")
    other = tenancy.create_account("bruno@example.com")
    approvals = InMemoryApprovals(webauthn_origin=ORIGIN)
    kernel, _ = make_kernel_with_approvals(approvals)
    codes = Codes()
    onboarding_http.configure(None, codes)
    handler = make_handler(kernel, {"key-alice": acc.account_id, "key-bruno": other.account_id}, None,
                           approvals=approvals, tenancy=tenancy)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    srv = _Server(httpd=httpd, thread=None, port=httpd.server_address[1])
    yield srv, approvals, acc, other, codes
    httpd.shutdown()
    onboarding_http.configure(None, None)


def status_of(fn):
    try:
        r = fn()
        return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def strong_device(approvals, user):
    priv, spki = gen_keypair()
    d = approvals.enroll_device(user=user, name="iPhone", public_key_spki=spki)
    return priv, approvals.confirm_device_cli(d.code)


def login_only_device(approvals, user):
    _p, spki = gen_keypair()
    d = approvals.enroll_device(user=user, name="Firefox", public_key_spki=spki)
    return approvals.confirm_device_by_email_code(d.id)


def test_cosign_over_http_makes_the_browser_a_deciding_device(world):
    srv, approvals, acc, _o, _c = world
    priv, strong = strong_device(approvals, acc.account_id)
    new = login_only_device(approvals, acc.account_id)
    new = approvals.enroll_device(user=acc.account_id, name="Chrome", public_key_spki=gen_keypair()[1])
    st, ch = status_of(lambda: _post(srv, f"/v1/devices/{new.id}/cosign/challenge", {"approver_device_id": strong.id}, bearer="key-alice"))
    assert st == 200 and hashlib.sha256(new.public_key_spki.encode()).hexdigest() in ch["challenge"]
    a = _assertion(priv, hashlib.sha256(f"{ch['challenge']}.cosign".encode()).digest())
    st, out = status_of(lambda: _post(srv, f"/v1/devices/{new.id}/cosign",
                                      {"approver_device_id": strong.id, "challenge": ch["challenge"], "webauthn": a}, bearer="key-alice"))
    assert st == 200 and out["status"] == "approved" and out["approved_via"] == f"device:{strong.id}"


def test_cosign_refuses_anonymous_and_another_accounts_device(world):
    srv, approvals, acc, other, _c = world
    priv, strong = strong_device(approvals, acc.account_id)
    new = approvals.enroll_device(user=acc.account_id, name="Chrome", public_key_spki=gen_keypair()[1])
    assert status_of(lambda: _post(srv, f"/v1/devices/{new.id}/cosign/challenge", {"approver_device_id": strong.id}))[0] == 401
    st, _ = status_of(lambda: _post(srv, f"/v1/devices/{new.id}/cosign/challenge", {"approver_device_id": strong.id}, bearer="key-bruno"))
    assert st == 403  # l'appareil à confirmer n'est pas celui de bruno
    assert approvals.get_device(new.id).status == "pending"


def test_recovery_needs_a_fresh_code_then_opens_a_24h_window_and_the_mail_token_cancels(world):
    srv, approvals, acc, _o, codes = world
    new = approvals.enroll_device(user=acc.account_id, name="Chrome", public_key_spki=gen_keypair()[1])
    notices = []
    approvals.device_notice = lambda kind, user, info: notices.append((kind, info))
    st, _ = status_of(lambda: _post(srv, "/v1/devices/recovery/code", {}, bearer="key-alice"))
    assert st == 200 and codes.sent[0][1] == "alice@example.com"
    st, body = status_of(lambda: _post(srv, f"/v1/devices/{new.id}/recovery", {"email_code": "000000"}, bearer="key-alice"))
    assert st == 401 and body["error"]["code"] == "invalid_code"
    assert approvals.device_events(acc.account_id)[-1]["detail"] == "bad_code"
    st, rec = status_of(lambda: _post(srv, f"/v1/devices/{new.id}/recovery", {"email_code": "123456"}, bearer="key-alice"))
    assert st == 201 and rec["state"] == "pending" and approvals.get_device(new.id).status == "pending"
    token = notices[0][1]["cancel_token"]
    # annulation par le lien du mail : AUCUNE identité, le jeton seul ; elle ne donne ni session ni confirmation
    st, out = status_of(lambda: _post(srv, f"/v1/devices/recoveries/{rec['id']}/cancel", {"token": token}))
    assert st == 200 and out["state"] == "cancelled"
    assert status_of(lambda: _post(srv, f"/v1/devices/recoveries/{rec['id']}/cancel", {"token": token}))[0] == 404
    assert approvals.get_device(new.id).status == "pending"


def test_recovery_is_refused_when_the_account_already_has_a_strong_device(world):
    srv, approvals, acc, _o, _c = world
    strong_device(approvals, acc.account_id)
    new = approvals.enroll_device(user=acc.account_id, name="Chrome", public_key_spki=gen_keypair()[1])
    st, body = status_of(lambda: _post(srv, f"/v1/devices/{new.id}/recovery", {"email_code": "123456"}, bearer="key-alice"))
    assert st == 409 and body["error"]["code"] == "strong_device_exists"


def test_listing_recoveries_is_scoped_to_the_account(world):
    srv, approvals, acc, other, _c = world
    new = approvals.enroll_device(user=acc.account_id, name="Chrome", public_key_spki=gen_keypair()[1])
    approvals.recovery_open(new.id, acc.account_id)
    assert [r["state"] for r in approvals.recoveries(acc.account_id)] == ["pending"]
    assert approvals.recoveries(other.account_id) == []
    assert "cancel_sha256" not in approvals.recoveries(acc.account_id)[0]  # jamais l'empreinte du jeton


def test_notifier_sends_the_mail_with_the_cancel_link_telegram_without_the_token_and_one_failure_blocks_nothing():
    from types import SimpleNamespace

    from nokker.approvals.device_notice import DeviceNotifier
    from nokker.onboarding.front import MemoryFront

    acc = SimpleNamespace(account_id="us_a", email="alice@example.com", lang="fr")
    chats = []
    tenancy = SimpleNamespace(account=lambda u: acc, identities_of=lambda a, k: ["42"])
    front, events = MemoryFront(), []
    bot = SimpleNamespace(send=lambda chat, text: chats.append((chat, text)))
    n = DeviceNotifier(tenancy=tenancy, front=front, bot=bot, app_url="https://app.nokker.ai",
                       on_event=lambda name, payload: events.append((name, payload)))
    n("recovery_opened", "us_a", {"recovery_id": "rc_1", "device_name": "Chrome", "code": "abc123", "ip": "198.51.100.9",
                                 "effective_at": 1_800_086_400.0, "cancel_token": "TOK"})
    mail = front.device_notices[0]
    assert mail["to"] == "alice@example.com" and mail["kind"] == "recovery_opened"
    assert mail["cancel_url"] == "https://app.nokker.ai/recover/cancel?id=rc_1&token=TOK" and mail["ip"] == "198.51.100.9"
    assert chats and "TOK" not in chats[0][1] and "Chrome" in chats[0][1]  # le jeton ne part que dans l'e-mail
    assert events[0][0] == "device.recovery" and "cancel_token" not in json.dumps(events[0][1])
    front.fail_send = True  # le mail échoue : Telegram et l'événement partent quand même
    n("recovery_done", "us_a", {"recovery_id": "rc_1", "device_name": "Chrome"})
    assert len(chats) == 2 and events[-1][1]["kind"] == "recovery_done"


def test_the_fresh_recovery_code_goes_by_the_dedicated_template_never_the_login_one():
    """Dev 06.12 : un mail « code de connexion » pour une récupération d'appareil fort est trompeur : kind `recovery_code` de
    /internal/device/notice, jamais `send_code`. Formats pour la validation stricte d'onboarding : code d'appareil = 6 hex
    minuscules, code de récupération = 6 chiffres."""
    import re
    from types import SimpleNamespace

    from nokker.onboarding.emailcode import EmailCodes, MemoryCodes
    from nokker.onboarding.front import MemoryFront

    front = MemoryFront()
    codes = EmailCodes(front=front, tenancy=SimpleNamespace(), approvals=SimpleNamespace(), store=MemoryCodes(),
                       dispatch=lambda fn: fn())
    codes.start_recovery("us_a", "alice@example.com", "fr", "198.51.100.4")
    assert front.codes == []  # le gabarit « connexion » n'est PAS utilisé
    (mail,) = front.device_notices
    assert mail["kind"] == "recovery_code" and mail["to"] == "alice@example.com" and mail["lang"] == "fr"
    assert re.fullmatch(r"\d{6}", mail["code"]) and mail["ttl_minutes"] == 10
    assert codes.check_recovery("us_a", mail["code"]) is True and codes.check_recovery("us_a", mail["code"]) is False  # usage unique
    approvals = InMemoryApprovals()
    d = approvals.enroll_device(user="us_a", name="Chrome", public_key_spki=gen_keypair()[1])
    assert re.fullmatch(r"[0-9a-f]{6}", d.code)


def test_cosign_notifies_with_the_name_of_the_approving_device():
    priv, _ = gen_keypair()
    approvals = InMemoryApprovals(webauthn_origin=ORIGIN)
    notices = []
    approvals.device_notice = lambda kind, user, info: notices.append((kind, info))
    spki_priv, strong = strong_device(approvals, "alice")
    new = approvals.enroll_device(user="alice", name="Chrome", public_key_spki=gen_keypair()[1])
    ch = approvals.cosign_challenge(new.id, strong.id)
    a = _assertion(spki_priv, hashlib.sha256(f"{ch.canonical()}.cosign".encode()).digest())
    approvals.cosign(new.id, strong.id, ch.canonical(), a, ip="198.51.100.4")
    kind, info = notices[-1]
    assert kind == "cosigned" and info["approver_device_name"] == "iPhone" and info["device_name"] == "Chrome" and info["ip"] == "198.51.100.4"
    assert priv  # (clé inutile : la co-signature vient de l'appareil fort)


def _delete(srv, path, bearer):
    import urllib.request

    req = urllib.request.Request(f"http://127.0.0.1:{srv.port}{path}", method="DELETE", headers={"Authorization": f"Bearer {bearer}"})
    return status_of(lambda: urllib.request.urlopen(req))


def test_the_last_deciding_device_is_never_revoked_without_confirm_true(world):
    """QA 06.12 : le SEUL appareil qui décidait du compte QA a été révoqué sans avertissement. 409 last_deciding_device, sauf confirm=true."""
    srv, approvals, acc, _o, _c = world
    _p, only = strong_device(approvals, acc.account_id)
    st, body = _delete(srv, f"/v1/devices/{only.id}", "key-alice")
    assert st == 409 and body["error"]["code"] == "last_deciding_device" and approvals.get_device(only.id) is not None
    st, _ = _delete(srv, f"/v1/devices/{only.id}?confirm=false", "key-alice")
    assert st == 409
    st, body = _delete(srv, f"/v1/devices/{only.id}?confirm=true", "key-alice")
    assert st == 200 and body["deleted"] is True and approvals.get_device(only.id) is None


def test_a_deciding_device_is_revoked_freely_when_another_one_decides_and_a_login_device_always(world):
    srv, approvals, acc, _o, _c = world
    _p1, a = strong_device(approvals, acc.account_id)
    _p2, b = strong_device(approvals, acc.account_id)
    login = login_only_device(approvals, acc.account_id)
    assert _delete(srv, f"/v1/devices/{login.id}", "key-alice")[0] == 200  # appareil de simple connexion : toujours libre
    assert _delete(srv, f"/v1/devices/{a.id}", "key-alice")[0] == 200  # un autre appareil décide encore
    assert _delete(srv, f"/v1/devices/{b.id}", "key-alice")[0] == 409  # le dernier : refusé


def _post_dismiss(srv, approval_id, bearer):
    return status_of(lambda: _post(srv, f"/v1/approvals/{approval_id}/dismiss", {}, bearer=bearer))


def test_dismiss_lets_a_login_session_refuse_any_card_but_never_approve(world):
    """Front 06.12 : depuis un navigateur connecté par code, même « Refuser » échouait (403). POST /v1/approvals/{id}/dismiss : la session du
    propriétaire refuse, sans preuve d'appareil, n'importe quelle force ; la route ne sait que refuser."""
    from nokker.core.turn import Decision, Gate, InputCheck, ToolCall, Turn, Verdict
    from nokker.tenancy.context import scoped_thread_id, tenant_scope

    srv, approvals, acc, other, _c = world
    with tenant_scope(acc.tenant_id):
        turn = Turn(thread_id=scoped_thread_id(acc.tenant_id, "w"), index=0, input=InputCheck(text="x"), sender=acc.account_id)
        strong = approvals.request(turn, ToolCall(id="c", name="lokkal_session", arguments={"cwd": "/x", "task": "t"}),
                                   Verdict(gate=Gate.ACTION, decision=Decision.HITL, layer=1, rule="lokkal:session", reason="r",
                                           strength="strong"), None)
    st, body = _post_dismiss(srv, strong.id, "key-bruno")
    assert st in (403, 404) and approvals.get(strong.id).status == "pending"  # le compte d'un AUTRE locataire ne refuse pas
    st, body = _post_dismiss(srv, strong.id, "key-alice")
    assert st == 200 and body["status"] == "rejected" and body["decided_via"] == "session-dismiss" and body["decided_by"] == acc.account_id
    assert _post_dismiss(srv, strong.id, "key-alice")[0] in (404, 409)  # déjà décidée
    st, _ = status_of(lambda: _post(srv, f"/v1/approvals/{strong.id}/dismiss", {"decision": "approve"}, bearer="key-alice"))
    assert approvals.get(strong.id).status == "rejected"  # aucune route de refus n'approuve : rien n'a changé


def test_a_card_carries_the_telegram_link_only_when_the_account_has_telegram(world, monkeypatch):
    from nokker.api import server as srv_mod
    from nokker.core.turn import Decision, Gate, InputCheck, ToolCall, Turn, Verdict
    from nokker.tenancy.context import scoped_thread_id, tenant_scope

    srv, approvals, acc, _o, _c = world
    with tenant_scope(acc.tenant_id):
        turn = Turn(thread_id=scoped_thread_id(acc.tenant_id, "w"), index=0, input=InputCheck(text="x"), sender=acc.account_id)
        card = approvals.request(turn, ToolCall(id="c", name="mail_send", arguments={"to": "x@y.ch"}),
                                 Verdict(gate=Gate.ACTION, decision=Decision.HITL, layer=1, rule="effect:send_external", reason="r",
                                         strength="standard"), None)
    monkeypatch.setattr(srv_mod, "_telegram_url_fn", None)
    assert "telegram_url" not in srv_mod.approval_to_json(card)
    monkeypatch.setattr(srv_mod, "_telegram_url_fn", lambda a: f"https://t.me/nokker_beta_bot/app?startapp={a.id}")
    assert srv_mod.approval_to_json(card)["telegram_url"] == f"https://t.me/nokker_beta_bot/app?startapp={card.id}"
    monkeypatch.setattr(srv_mod, "_telegram_url_fn", lambda a: None)  # compte sans Telegram relié : champ absent
    assert "telegram_url" not in srv_mod.approval_to_json(card)
