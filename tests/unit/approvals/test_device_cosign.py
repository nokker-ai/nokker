"""Ajout d'un appareil FORT par co-signature d'un appareil fort du même compte (docs/APPROVALS.md §3.1ter, chemin A).
Jamais la seule session e-mail : un appareil `email-code` ne devient fort que par la signature WebAuthn UV d'un appareil
déjà fort, sur un défi lié à l'empreinte de la clé du NOUVEL appareil."""
from __future__ import annotations

import hashlib

import pytest

from nokker.approvals.errors import ProofInvalid, StrongDeviceRequired
from nokker.approvals.memory import InMemoryApprovals
from tests.unit.approvals.conftest import gen_keypair
from tests.unit.approvals.test_memory_approvals import enroll_approved_device
from tests.unit.approvals.test_webauthn import ORIGIN, _assertion

ALICE, BOB = "alice", "bob"


def pending_login_device(backend, user=ALICE):
    priv, spki = gen_keypair()
    d = backend.enroll_device(user=user, name="Firefox (code e-mail)", public_key_spki=spki)
    return priv, d


def cosign(backend, new, approver, priv, *, sign_count=0, uv=True, tamper=None):
    ch = backend.cosign_challenge(new.id, approver.id)
    chal = ch.canonical()
    if tamper:
        chal = tamper(chal)
    challenge_bytes = hashlib.sha256(f"{chal}.cosign".encode("utf-8")).digest()
    a = _assertion(priv, challenge_bytes, uv=uv, sign_count=sign_count)
    return backend.cosign(new.id, approver.id, chal, a)


def test_a_strong_device_confirms_a_pending_device_of_the_same_account_and_it_then_decides():
    b = InMemoryApprovals(webauthn_origin=ORIGIN)
    priv, strong = enroll_approved_device(b)
    _p2, new = pending_login_device(b)
    out = cosign(b, new, strong, priv)
    assert out.status == "approved" and out.approved_via == f"device:{strong.id}"
    assert not (out.approved_via or "").startswith(("email-code", "google", "sso:"))  # décide : pas LOGIN_ONLY


def test_the_challenge_is_bound_to_the_public_key_of_the_new_device():
    b = InMemoryApprovals(webauthn_origin=ORIGIN)
    priv, strong = enroll_approved_device(b)
    _p2, new = pending_login_device(b)
    _p3, other = pending_login_device(b)  # un autre appareil en attente du même compte
    ch = b.cosign_challenge(new.id, strong.id)
    assert hashlib.sha256(new.public_key_spki.encode()).hexdigest() in ch.canonical()
    challenge_bytes = hashlib.sha256(f"{ch.canonical()}.cosign".encode("utf-8")).digest()
    a = _assertion(priv, challenge_bytes)
    with pytest.raises(ProofInvalid):  # le défi de `new` ne confirme pas `other`
        b.cosign(other.id, strong.id, ch.canonical(), a)
    assert b.get_device(other.id).status == "pending"


@pytest.mark.parametrize("why", ["other_account", "not_strong", "no_uv", "replay", "wrong_decision_suffix", "new_not_pending"])
def test_refusals(why):
    b = InMemoryApprovals(webauthn_origin=ORIGIN)
    priv, strong = enroll_approved_device(b)
    _p2, new = pending_login_device(b)
    if why == "other_account":
        _pb, bob_strong = enroll_approved_device(b, user=BOB)
        with pytest.raises((ProofInvalid, StrongDeviceRequired)):
            b.cosign_challenge(new.id, bob_strong.id)
    elif why == "not_strong":
        lp, login_only = pending_login_device(b)
        b.confirm_device_by_email_code(login_only.id)  # connexion seulement
        with pytest.raises(StrongDeviceRequired):
            b.cosign_challenge(new.id, login_only.id)
    elif why == "no_uv":
        with pytest.raises(ProofInvalid):
            cosign(b, new, strong, priv, uv=False)
    elif why == "replay":
        ch = b.cosign_challenge(new.id, strong.id)
        a = _assertion(priv, hashlib.sha256(f"{ch.canonical()}.cosign".encode()).digest())
        b.cosign(new.id, strong.id, ch.canonical(), a)
        with pytest.raises(ProofInvalid):
            b.cosign(new.id, strong.id, ch.canonical(), a)
    elif why == "wrong_decision_suffix":
        ch = b.cosign_challenge(new.id, strong.id)
        a = _assertion(priv, hashlib.sha256(f"{ch.canonical()}.approve".encode()).digest())
        with pytest.raises(ProofInvalid):
            b.cosign(new.id, strong.id, ch.canonical(), a)
    elif why == "new_not_pending":
        b.confirm_device_by_email_code(new.id)
        with pytest.raises(ProofInvalid):
            b.cosign_challenge(new.id, strong.id)
    if why != "replay":  # (le 1er envoi du rejeu est légitime : l'appareil est confirmé, c'est le 2e qui est refusé)
        assert b.get_device(new.id).approved_via != f"device:{strong.id}"


def test_refused_attempts_are_logged_with_the_ip():
    b = InMemoryApprovals(webauthn_origin=ORIGIN)
    priv, strong = enroll_approved_device(b)
    _p2, new = pending_login_device(b)
    with pytest.raises(ProofInvalid):
        cosign(b, new, strong, priv, uv=False)
    b.log_device_event("cosign_refused", ALICE, new.id, ip="198.51.100.4", detail="uv_missing")
    events = b.device_events(ALICE)
    assert events[-1]["event"] == "cosign_refused" and events[-1]["ip"] == "198.51.100.4"


# ═══════════════════ chemin B : récupération différée de 24 h ═══════════════════

H24 = 24 * 3600.0


def clocked(now=[1_800_000_000.0]):
    t = {"now": now[0]}
    b = InMemoryApprovals(webauthn_origin=ORIGIN, clock=lambda: t["now"])
    return b, t


def test_recovery_decides_only_after_24h_and_notifies_every_step():
    from nokker.approvals.errors import RecoveryRefused  # noqa: F401

    b, t = clocked()
    notices = []
    b.device_notice = lambda kind, user, info: notices.append((kind, user, info))
    _p, new = pending_login_device(b)
    rec, token = b.recovery_open(new.id, ALICE, ip="198.51.100.9")
    assert rec["effective_at"] == t["now"] + H24 and token
    assert notices[0][0] == "recovery_opened" and notices[0][2]["cancel_token"] == token and notices[0][2]["ip"] == "198.51.100.9"
    t["now"] += H24 - 1
    assert b.recovery_sweep() == [] and b.get_device(new.id).status == "pending"  # 23 h 59 : rien
    t["now"] += 2
    assert [r["id"] for r in b.recovery_sweep()] == [rec["id"]]
    d = b.get_device(new.id)
    assert d.status == "approved" and d.approved_via == f"recovery:{rec['id']}"
    assert not (d.approved_via or "").startswith(("email-code", "google", "sso:"))
    assert [n[0] for n in notices] == ["recovery_opened", "recovery_done"]
    assert b.recovery_sweep() == []  # une seule application


def test_a_cancelled_recovery_never_applies_and_the_token_only_cancels():
    b, t = clocked()
    _p, new = pending_login_device(b)
    rec, token = b.recovery_open(new.id, ALICE)
    from nokker.approvals.errors import RecoveryRefused

    with pytest.raises(RecoveryRefused):
        b.recovery_cancel(rec["id"], token="mauvais-jeton")
    b.recovery_cancel(rec["id"], token=token)  # le lien du mail : annule, c'est tout
    assert b.get_device(new.id).status == "pending"  # aucune confirmation, aucune session
    t["now"] += H24 + 60
    assert b.recovery_sweep() == [] and b.get_device(new.id).status == "pending"
    with pytest.raises(RecoveryRefused):
        b.recovery_cancel(rec["id"], token=token)  # usage unique : déjà annulée


def test_a_session_of_the_account_cancels_another_account_does_not():
    from nokker.approvals.errors import RecoveryRefused

    b, _t = clocked()
    _p, new = pending_login_device(b)
    rec, _token = b.recovery_open(new.id, ALICE)
    with pytest.raises(RecoveryRefused):
        b.recovery_cancel(rec["id"], user=BOB)
    assert b.recovery_cancel(rec["id"], user=ALICE)["state"] == "cancelled"


@pytest.mark.parametrize("why", ["strong_exists", "already_open", "limit", "not_pending", "wrong_account"])
def test_recovery_refusals_are_logged_with_the_ip(why):
    from nokker.approvals.errors import RecoveryRefused

    b, t = clocked()
    _p, new = pending_login_device(b)
    if why == "strong_exists":
        enroll_approved_device(b)
        expected = "strong_device_exists"
    elif why == "already_open":
        b.recovery_open(new.id, ALICE)
        _p2, other = pending_login_device(b)
        new, expected = other, "recovery_open"
    elif why == "limit":
        for _ in range(3):
            _px, d = pending_login_device(b)
            rec, _tok = b.recovery_open(d.id, ALICE)
            b.recovery_cancel(rec["id"], user=ALICE)
        expected = "recovery_limit"
    elif why == "not_pending":
        b.confirm_device_by_email_code(new.id)
        expected = "device_not_pending"
    else:
        expected = "wrong_account"
    user = BOB if why == "wrong_account" else ALICE
    with pytest.raises(RecoveryRefused) as e:
        b.recovery_open(new.id, user, ip="203.0.113.7")
    assert e.value.code == expected
    last = b.device_events(user)[-1]
    assert last["event"] == "recovery_refused" and last["ip"] == "203.0.113.7" and last["detail"] == expected
    t["now"] += 31 * 86400  # au-delà de 30 jours le plafond se libère
    if why == "limit":
        _py, fresh = pending_login_device(b)
        assert b.recovery_open(fresh.id, ALICE)[0]["state"] == "pending"


def test_a_strong_device_appearing_during_the_window_does_not_advance_it_but_can_cancel_it():
    b, t = clocked()
    _p, new = pending_login_device(b)
    rec, _tok = b.recovery_open(new.id, ALICE)
    enroll_approved_device(b)  # un appareil fort apparaît entre-temps
    t["now"] += 3600
    assert b.recovery_sweep() == [] and b.get_device(new.id).status == "pending"  # n'avance rien
    assert b.recovery_cancel(rec["id"], user=ALICE)["state"] == "cancelled"  # mais peut annuler
