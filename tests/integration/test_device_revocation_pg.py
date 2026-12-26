"""Révocation sur un vrai Postgres : `delete_device` supprime ses sessions DANS LA MÊME TRANSACTION (connexion en autocommit : sans
`transaction()` chaque ordre serait la sienne), sans clé étrangère ni migration ; les sessions des autres appareils restent.
Ignoré sans `NOKKER_TEST_PG_DSN`."""
from __future__ import annotations

import time

import pytest

from tests.integration.test_rls import pg, requires_pg  # noqa: F401  (pg : fixture)

pytestmark = pytest.mark.integration


@requires_pg
def test_deleting_a_device_deletes_its_sessions_in_one_transaction_and_keeps_the_others(pg):  # noqa: F811
    import psycopg

    from nokker.approvals.pg import PgApprovals
    from nokker.approvals.types import Session

    ap = PgApprovals(dsn=pg["app"])
    try:
        bench, phone = ap.enroll_device("alice", "banc", "spki-a"), ap.enroll_device("alice", "iphone", "spki-b")
        now = time.time()
        for dev, tok in ((bench, "pg-t-bench"), (phone, "pg-t-phone")):
            ap._store_session(Session(token=tok, user="alice", device_id=dev.id, created_at=now, expires_at=now + 3600))
        assert ap.verify_session("pg-t-bench") is not None and ap.has_device(bench.id)
        ap.delete_device(bench.id)
        assert ap.verify_session("pg-t-bench") is None and not ap.has_device(bench.id)
        assert ap.verify_session("pg-t-phone") is not None  # l'autre appareil du même compte : intact
        with psycopg.connect(pg["su"]) as c:
            assert c.execute("SELECT count(*) FROM sessions WHERE device_id = %s", (bench.id,)).fetchone()[0] == 0
            assert c.execute("SELECT count(*) FROM sessions WHERE device_id = %s", (phone.id,)).fetchone()[0] == 1
    finally:
        ap.close()


@requires_pg
def test_pg_grouped_check_and_single_query_verify_session(pg):  # noqa: F811
    """`revoked_among` : UNE requête pour tous les flux ; vivant = session ET appareil non révoqué ; `verify_session` en une requête
    (jointure) donne le même verdict que le contrôle groupé, y compris pour un appareil `revoked` (statut posé en base)."""
    import psycopg

    from nokker.approvals.pg import PgApprovals
    from nokker.approvals.types import Session

    ap = PgApprovals(dsn=pg["app"])
    try:
        bench, phone = ap.enroll_device("alice", "banc", "spki-a"), ap.enroll_device("alice", "iphone", "spki-b")
        now = time.time()
        for dev, tok in ((bench, "pg-w-bench"), (phone, "pg-w-phone")):
            ap._store_session(Session(token=tok, user="alice", device_id=dev.id, created_at=now, expires_at=now + 3600))
        ap._store_session(Session(token="pg-w-orphan", user="alice", device_id="appareil-disparu", created_at=now, expires_at=now + 3600))
        tokens = ["pg-w-bench", "pg-w-phone", "pg-w-orphan", "pg-w-absent"]
        assert ap.revoked_among(tokens) == {"pg-w-orphan", "pg-w-absent"}  # l'orpheline et l'inconnue ; les deux vivantes restent
        assert ap.verify_session("pg-w-bench") is not None and ap.verify_session("pg-w-orphan") is None
        assert ap.revoked_among([]) == set()
        with psycopg.connect(pg["su"]) as c:  # statut `revoked` posé en base (aucun chemin du code ne le pose encore)
            c.execute("UPDATE devices SET status = 'revoked' WHERE id = %s", (bench.id,))
            c.commit()
        assert ap.revoked_among(tokens) == {"pg-w-bench", "pg-w-orphan", "pg-w-absent"}
        assert ap.verify_session("pg-w-bench") is None and ap.verify_session("pg-w-phone") is not None
    finally:
        ap.close()
