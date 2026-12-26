"""Migration 105 (`nokker_threads.tier_choice`, palier choisi par fil, docs/THREAD-TIER.md) sur un vrai Postgres. Ignoré sans
`NOKKER_TEST_PG_DSN`.

Colonne additive (NULL = Auto), rejouable ; une base d'AVANT la 105, avec des fils existants, les lit tous en Auto ; le choix
survit à un redémarrage (autre instance du store) et aux mises à jour des autres champs ; le locataire voisin ne le voit pas."""
from __future__ import annotations

import psycopg
import pytest

from tests.integration.test_rls import A, B, pg, requires_pg  # noqa: F401  (pg : fixture)

pytestmark = pytest.mark.integration


def _sql():
    from nokker.store.pg import migration_files

    return next(f for f in migration_files() if f.name == "105_thread_tier_choice.sql").read_text(encoding="utf-8")


@requires_pg
def test_105_adds_a_nullable_text_column(pg):  # noqa: F811
    with psycopg.connect(pg["owner"]) as conn:
        r = conn.execute("SELECT data_type, is_nullable, column_default FROM information_schema.columns "
                         "WHERE table_schema = current_schema() AND table_name = 'nokker_threads' "
                         "AND column_name = 'tier_choice'").fetchone()
    assert r == ("text", "YES", None)


@requires_pg
def test_105_on_a_base_with_existing_threads_reads_them_all_as_auto_and_replays(pg):  # noqa: F811
    from nokker.threads.pg import PgThreads
    from nokker.tenancy.context import tenant_scope

    with psycopg.connect(pg["owner"], autocommit=True) as conn:
        conn.execute("ALTER TABLE nokker_threads DROP COLUMN IF EXISTS tier_choice")  # base d'avant la 105
        conn.execute("SELECT set_config('app.tenant_id', %s, false)", (A,))
        for i in range(3):
            conn.execute("INSERT INTO nokker_threads (id, title, owner, members, created_at, updated_at) "
                         "VALUES (%s, 'avant', 'us_x', '[]'::jsonb, 1, 1)", (f"{A}/old{i}",))
        conn.execute(_sql())
        conn.execute(_sql())  # rejeu : idempotent
        assert conn.execute("SELECT count(*), count(tier_choice) FROM nokker_threads").fetchone() == (3, 0)
        rls = conn.execute("SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = 'nokker_threads'").fetchone()
    assert rls == (True, True)
    th = PgThreads(dsn=pg["app"])
    try:
        with tenant_scope(A):
            got = th.list_for("us_x")
            assert len(got) == 3 and all(t.tier_choice is None for t in got)
    finally:
        th.close()


@requires_pg
def test_tier_choice_survives_a_restart_and_other_updates_and_is_tenant_scoped(pg, monkeypatch):  # noqa: F811
    from nokker.tenancy.context import scoped_thread_id, tenant_scope
    from nokker.threads.pg import PgThreads
    from nokker.threads.types import ThreadNotFound

    monkeypatch.setenv("NOKKER_PG_OWNER_DSN", pg["owner"])
    tid = scoped_thread_id(A, "tier1")
    first = PgThreads(dsn=pg["app"])
    try:
        with tenant_scope(A):
            first.create("t", "us_a", thread_id=tid)
            assert first.set_tier(tid, "deep").tier_choice == "deep"
            first.update(tid, working=True, last_snippet="x")  # une autre mise à jour ne l'efface pas
    finally:
        first.close()
    second = PgThreads(dsn=pg["app"])  # « redémarrage »
    try:
        with tenant_scope(A):
            assert second.get(tid).tier_choice == "deep"
            assert [t.tier_choice for t in second.list_for("us_a")] == ["deep"]
            second.set_tier(tid, None)
            assert second.get(tid).tier_choice is None
            second.set_tier(tid, "ship")
        with tenant_scope(B):
            assert second.get(tid) is None  # RLS : le locataire voisin ne voit pas le fil
            with pytest.raises(ThreadNotFound):
                second.set_tier(tid, "deep")
        with tenant_scope(A):
            assert second.get(tid).tier_choice == "ship"
    finally:
        second.close()
