"""Chemins qui créent une session : TOUS passent par `create_session` (appareil enrôlé ET confirmé, preuve signée), donc leur session a un
appareil réel et approuvé et n'est JAMAIS coupée par le contrôle de révocation de `verify_session`. Un test par mode de confirmation
(cli, invitation, Telegram, code e-mail, SSO, TOTP), plus la garde « seul `create_session` émet une session »."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from nokker.approvals.errors import DeviceNotFound
from nokker.approvals.memory import InMemoryApprovals
from tests.unit.approvals.conftest import gen_keypair, sign_p1363

ALICE = "alice"


def _login(ap, device, priv):
    ch = ap.login_challenge(device.id)
    return ap.create_session(device.id, ch.canonical(), sign_p1363(priv, f"{ch.canonical()}.login".encode()))


def _enroll(ap, **kw):
    priv, spki = gen_keypair()
    return priv, ap.enroll_device(ALICE, "appareil", spki, **kw)


def _assert_lives(ap, session):
    assert ap.verify_session(session.token) is not None and ap.verify_session(session.token).device_id == session.device_id


def test_session_of_a_cli_confirmed_device_lives():
    ap = InMemoryApprovals()
    priv, d = _enroll(ap)
    _assert_lives(ap, _login(ap, ap.confirm_device_cli(d.code), priv))


def test_session_of_an_invitation_confirmed_device_lives():  # onboarding/service.py : compte neuf
    ap = InMemoryApprovals()
    priv, d = _enroll(ap)
    _assert_lives(ap, _login(ap, ap.confirm_device_by_invitation(d.id, "inv_1"), priv))


def test_session_of_a_telegram_confirmed_device_lives():  # Mini App
    ap = InMemoryApprovals()
    priv, d = _enroll(ap, telegram_user_id="42")
    _assert_lives(ap, _login(ap, ap.confirm_device_by_telegram(d.id, "42"), priv))


def test_session_of_an_email_code_device_lives():  # onboarding/emailcode.py
    ap = InMemoryApprovals()
    priv, d = _enroll(ap)
    _assert_lives(ap, _login(ap, ap.confirm_device_by_email_code(d.id), priv))


def test_session_of_an_sso_device_lives():  # sso/service.py
    ap = InMemoryApprovals()
    priv, d = _enroll(ap)
    _assert_lives(ap, _login(ap, ap.confirm_device_by_sso(d.id, "conn_1"), priv))


def test_session_of_a_totp_confirmed_device_lives():
    from nokker.approvals.crypto import new_totp_secret, totp_code

    ap = InMemoryApprovals()
    secret = new_totp_secret()
    ap.enroll_totp_secret(ALICE, secret)
    ap.is_authorized = lambda user: True  # type: ignore[method-assign]
    priv, d = _enroll(ap)
    _assert_lives(ap, _login(ap, ap.confirm_device_totp(d.id, totp_code(secret), ALICE), priv))


def test_a_device_removed_by_a_failed_enrolment_never_had_a_session():
    """sso, emailcode, onboarding : `delete_device` n'est appelé qu'en cas d'ÉCHEC de la confirmation, donc avant toute session."""
    ap = InMemoryApprovals()
    priv, d = _enroll(ap)
    ap.delete_device(d.id)
    with pytest.raises(DeviceNotFound):
        ap.login_challenge(d.id)


def test_pruning_a_login_device_ends_its_sessions_and_only_its_sessions():
    """emailcode `_prune_login_devices` (au plus N appareils de connexion, les plus inactifs partent) : la session d'un appareil retiré part
    avec lui (c'est la révocation voulue) ; celles des appareils gardés restent."""
    ap = InMemoryApprovals()
    sessions = []
    for _ in range(3):
        priv, d = _enroll(ap)
        sessions.append(_login(ap, ap.confirm_device_by_email_code(d.id), priv))
    ap.delete_device(sessions[0].device_id)
    assert ap.verify_session(sessions[0].token) is None
    assert ap.verify_session(sessions[1].token) is not None and ap.verify_session(sessions[2].token) is not None


def test_only_create_session_issues_a_session_and_only_the_http_route_calls_it():
    """Garde STATIQUE : un nouveau chemin qui poserait une ligne `sessions` ou un objet `Session` hors de `create_session` casse ce test (il
    faut alors lui donner un appareil réel et approuvé, ou l'exclure du contrôle, et le dire)."""
    root = Path(__file__).resolve().parents[3] / "nokker"
    hits: dict[str, set[str]] = {"store": set(), "create": set(), "insert": set(), "object": set()}
    for path in root.rglob("*.py"):
        rel = str(path.relative_to(root))
        text = path.read_text(encoding="utf-8")
        if re.search(r"\._store_session\(", text):
            hits["store"].add(rel)
        if re.search(r"\.create_session\(", text):
            hits["create"].add(rel)
        if "INSERT INTO sessions" in text:
            hits["insert"].add(rel)
        if re.search(r"\bSession\(token=", text):
            hits["object"].add(rel)
    assert hits == {"store": {"approvals/base.py"}, "create": {"api/server.py"}, "insert": {"approvals/pg.py"}, "object": {"approvals/base.py", "approvals/pg.py"}}
