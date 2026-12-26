"""Révocation : supprimer un appareil supprime AUSSI ses sessions (sinon l'appareil garde l'accès jusqu'à l'expiration) ; les sessions des
autres appareils du même compte restent. Mémoire ici ; Postgres : tests/integration/test_device_revocation_pg.py."""
from __future__ import annotations

import time

from nokker.approvals.memory import InMemoryApprovals
from nokker.approvals.types import Session


def _session(ap, device, token):
    now = time.time()
    ap._store_session(Session(token=token, user=device.user, device_id=device.id, created_at=now, expires_at=now + 3600))


def test_deleting_a_device_revokes_its_sessions_and_only_its_sessions():
    ap = InMemoryApprovals()
    bench, phone = ap.enroll_device("alice", "banc", "spki-a"), ap.enroll_device("alice", "iphone", "spki-b")
    other = ap.enroll_device("bob", "autre", "spki-c")
    for dev, tok in ((bench, "t-bench-1"), (bench, "t-bench-2"), (phone, "t-phone"), (other, "t-bob")):
        _session(ap, dev, tok)
    assert all(ap.verify_session(t) for t in ("t-bench-1", "t-bench-2", "t-phone", "t-bob"))
    ap.delete_device(bench.id)
    assert ap.verify_session("t-bench-1") is None and ap.verify_session("t-bench-2") is None  # révoquées avec l'appareil
    assert ap.verify_session("t-phone") is not None and ap.verify_session("t-bob") is not None  # les autres, intactes
    assert not ap.has_device(bench.id) and ap.has_device(phone.id)
    ap.delete_device(bench.id)  # idempotent : un second appel ne casse rien
    assert ap.verify_session("t-phone") is not None


def test_has_device_is_an_existence_check_and_device_kind_keeps_its_contract():
    ap = InMemoryApprovals()
    d = ap.enroll_device("alice", "banc", "spki-a")
    assert ap.has_device(d.id) and not ap.has_device("appareil-inconnu")
    assert ap.device_kind("appareil-inconnu") == "person"  # contrat inchangé pour les autres appelants
