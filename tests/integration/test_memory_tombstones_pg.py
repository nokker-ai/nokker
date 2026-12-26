"""Pierre tombale en base (migration 107, nokker/memory/tombstones.py::PgTombstoneStore) : vrai Postgres jetable, service
connecté en `nokker_app` (ni propriétaire, ni BYPASSRLS). Ignoré sans `NOKKER_TEST_PG_DSN`.

Prouve : aucune sous-chaîne du nom ni du contenu dans les lignes ; empreintes différentes d'un locataire à l'autre ; un
locataire ne voit pas les pierres tombales d'un autre (RLS forcée) ; la génération relue après « redémarrage » ; la table
part avec le locataire (ON DELETE CASCADE)."""
from __future__ import annotations

import pytest

from tests.integration.test_rls import pg, pod_env, requires_pg  # noqa: F401 — fixtures (base neuve, rôles, migrations)

pytestmark = [pytest.mark.integration, requires_pg]

TA, TB = "tn_tombaaaaaaaa", "tn_tombbbbbbbbb"
AA, AB = "us_tombaaaaaaaa", "us_tombbbbbbbbb"
NAME = "Casier " + "du club"
CONTENT = "Mon code de casier est " + "4471, vestiaire nord"


@pytest.fixture(scope="module")
def store(pg):  # noqa: F811
    import psycopg

    from nokker.memory.tombstones import PgTombstoneStore
    from nokker.store.pg import apply_migrations

    with psycopg.connect(pg["su"], autocommit=True) as su:
        for t, a in ((TA, AA), (TB, AB)):
            su.execute("INSERT INTO tenants (id) VALUES (%s) ON CONFLICT DO NOTHING", (t,))
            su.execute("INSERT INTO accounts (id, tenant_id, email) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
                       (a, t, f"{a}@example.com"))
    assert apply_migrations(pg["owner"], strict=True)
    return PgTombstoneStore(pg["app"], migrate_now=False)


def test_rows_hold_no_clear_text_and_differ_by_tenant(pg, store):  # noqa: F811
    import psycopg

    store.tombstone(AA, TA, NAME, CONTENT, 1000.0, 1000 * 10**9)
    store.tombstone(AB, TB, NAME, CONTENT, 1000.0, 1000 * 10**9)
    with psycopg.connect(pg["su"]) as su:
        rows = su.execute("SELECT tenant_id, row_to_json(t)::text, name_hmac, content_hmac "
                          "FROM nokker_memory_tombstones t WHERE tenant_id = ANY(%s)", ([TA, TB],)).fetchall()
    assert len(rows) == 2
    for _, dumped, _, _ in rows:
        low = dumped.casefold()
        for piece in ("casier", "club", "vestiaire", "4471", "nord"):
            assert piece not in low
    by = {r[0]: r for r in rows}
    assert by[TA][2] != by[TB][2] and by[TA][3] != by[TB][3]  # T5 en base


def test_tenant_isolation_and_reads(store):
    from nokker.tenancy.context import tenant_scope

    assert store.is_tombstoned(AA, TA, name=NAME) and store.is_tombstoned(AA, TA, content=CONTENT)
    assert not store.is_tombstoned(AA, TA, name="autre", content="autre")
    assert not store.is_tombstoned(AA, TA, source_date=999.0)  # une note effacée ne date rien
    # depuis le locataire B, la ligne de A ne se lit pas (RLS), même en nommant le compte de A
    with tenant_scope(TB):
        assert store.last_erasure(AA) is None
    assert store.last_erasure(TA) is None  # locataire : effacement général seulement
    store.tombstone(AA, TA, None, None, 2000.0, 2000 * 10**9)
    assert store.last_erasure(TA) == 2000 * 10**9
    assert store.is_tombstoned(AA, TA, source_date=1999.0) and not store.is_tombstoned(AA, TA, source_date=2001.0)
    with tenant_scope(TA):
        assert store.last_erasure(AA) == 2000 * 10**9


def test_generation_reloaded_after_restart(pg, store):  # noqa: F811
    from nokker.core import erasures
    from nokker.memory.tombstones import PgTombstoneStore

    erasures.configure(PgTombstoneStore(pg["app"], migrate_now=False))  # « redémarrage » : cache vide
    try:
        assert erasures.erased_since(1999 * 10**9, TA) and not erasures.erased_since(2001 * 10**9, TA)
    finally:
        erasures.configure(None)


def test_lift_then_cascade_with_the_tenant(pg, store):  # noqa: F811
    import psycopg

    assert store.lift(AA, TA, name=NAME) == 1
    assert not store.is_tombstoned(AA, TA, name=NAME) and store.is_tombstoned(AA, TA, content=CONTENT)
    with psycopg.connect(pg["su"], autocommit=True) as su:
        su.execute("DELETE FROM accounts WHERE id = %s", (AB,))
        su.execute("DELETE FROM tenants WHERE id = %s", (TB,))
        assert su.execute("SELECT count(*) FROM nokker_memory_tombstones WHERE tenant_id = %s",
                          (TB,)).fetchone()[0] == 0
