"""Migration 104 (`nokker_threads.title_auto` et `pinned`, titres automatiques et épinglage) sur un vrai Postgres. Ignoré sans
`NOKKER_TEST_PG_DSN` ; à rejouer à chaque déploiement par `pg-gate.sh` (base neuve, rejeu, base d'avant 104).

Colonnes booléennes NOT NULL à faux : les fils d'avant restent à faux ; le magasin lit et écrit les deux ; l'écriture du titre
automatique est atomique (rien n'est écrasé si la personne a renommé) ; la RLS sépare les locataires."""
from __future__ import annotations

import psycopg
import pytest

from tests.integration.test_rls import A, B, pg, requires_pg  # noqa: F401  (pg : fixture)

pytestmark = pytest.mark.integration


def _sql() -> str:
    from nokker.store.pg import migration_files

    return next(f for f in migration_files() if f.name == "104_thread_titles.sql").read_text(encoding="utf-8")


@requires_pg
def test_104_columns_are_not_null_booleans_defaulting_to_false(pg):  # noqa: F811
    from nokker.threads.pg import PgThreads

    PgThreads(dsn=pg["app"]).close()  # crée nokker_threads puis rejoue 104
    with psycopg.connect(pg["owner"]) as conn:
        rows = conn.execute("SELECT column_name, data_type, is_nullable, column_default FROM information_schema.columns "
                            "WHERE table_schema = current_schema() AND table_name = 'nokker_threads' "
                            "AND column_name IN ('title_auto', 'pinned') ORDER BY column_name").fetchall()
    assert [r[0] for r in rows] == ["pinned", "title_auto"]
    assert all(r[1] == "boolean" and r[2] == "NO" and "false" in (r[3] or "") for r in rows)


@requires_pg
def test_104_replays_and_existing_threads_stay_false(pg):  # noqa: F811
    with psycopg.connect(pg["owner"], autocommit=True) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS nokker_threads (id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '', "
                     "owner TEXT, members JSONB NOT NULL DEFAULT '[]'::jsonb, created_at DOUBLE PRECISION NOT NULL, "
                     "updated_at DOUBLE PRECISION NOT NULL, working BOOLEAN NOT NULL DEFAULT false, "
                     "last_snippet TEXT NOT NULL DEFAULT '', origin JSONB)")
        conn.execute("ALTER TABLE nokker_threads DROP COLUMN IF EXISTS title_auto")
        conn.execute("ALTER TABLE nokker_threads DROP COLUMN IF EXISTS pinned")
        conn.execute("SELECT set_config('app.tenant_id', %s, false)", (A,))  # table sous RLS forcée (posée par PgThreads)
        conn.execute("INSERT INTO nokker_threads (id, title, created_at, updated_at) VALUES (%s, 'Avant', 1, 1) "
                     "ON CONFLICT DO NOTHING", (f"{A}/th_old",))
        conn.execute(_sql())
        conn.execute(_sql())  # rejeu : idempotent
        row = conn.execute("SELECT title_auto, pinned FROM nokker_threads WHERE id = %s",
                           (f"{A}/th_old",)).fetchone()
        rls = conn.execute("SELECT relrowsecurity FROM pg_class WHERE relname = 'nokker_threads'").fetchone()
    assert row == (False, False) and rls is not None


@requires_pg
def test_104_store_roundtrip_atomic_title_and_tenant_isolation(pg):  # noqa: F811
    from nokker.tenancy.context import tenant_scope
    from nokker.threads.pg import PgThreads

    th = PgThreads(dsn=pg["app"])
    try:
        with tenant_scope(A):
            t = th.create("", "alice", thread_id=f"{A}:th_t1")
            assert t.title_auto and th.get(t.id).title_auto is True and th.get(t.id).pinned is False
            th.update(t.id, pinned=True)
            assert th.get(t.id).pinned is True
            assert th.set_auto_title(t.id, "Autre titre lu", "Nouveau titre ici") is None  # titre lu différent
            assert th.set_auto_title(t.id, t.title, "Nouveau titre ici").title == "Nouveau titre ici"
            assert th.get(t.id).title_auto is True
            th.update(t.id, title="Choisi par moi")  # renommage : title_auto faux, plus d'écrasement possible
            assert th.get(t.id).title_auto is False
            assert th.set_auto_title(t.id, "Choisi par moi", "Écrasement refusé") is None
            named = th.create("Nommé", "alice", thread_id=f"{A}:th_t2")
            assert named.title_auto is False
        with tenant_scope(B):
            assert th.get(f"{A}:th_t1") is None
            assert th.set_auto_title(f"{A}:th_t1", "Choisi par moi", "Titre d'un autre locataire") is None
        with tenant_scope(A):
            assert th.get(f"{A}:th_t1").title == "Choisi par moi"
    finally:
        th.close()
