"""Passage de la 9.46 à la rc suivante sur une base REMPLIE (comptes, fils, tours, appareils) : la migration 108 (compteur d'usage) et la
colonne `devices.kind` s'ajoutent sans toucher une ligne existante, le sel est créé une fois et jamais remplacé, les droits du rôle
applicatif restent restreints après le rejeu des rôles (étape 4 de deploy/postgres/roles.sql). Vrai Postgres, `NOKKER_TEST_PG_DSN`.

L'état « 9.46 » est reconstruit depuis les fichiers actuels : toutes les migrations SAUF la 108, et `devices` sans la colonne `kind`
(posée par 0001 depuis le 23.12) : une base à la 9.46 n'a aucune des deux."""
from __future__ import annotations

import secrets
import uuid

import pytest

from tests.integration.test_erase import _seed
from tests.integration.test_rls import A, B, DSN, ROLES_SQL, requires_pg

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def old_base():
    import psycopg
    from psycopg.conninfo import make_conninfo

    from nokker.store.conn import migrate
    from nokker.store.pg import migration_files

    db = f"nokker_up946_{uuid.uuid4().hex[:8]}"
    pw_owner, pw_app = secrets.token_hex(12), secrets.token_hex(12)
    with psycopg.connect(DSN, autocommit=True) as su:
        su.execute(f'CREATE DATABASE "{db}"')
    su_db = make_conninfo(DSN, dbname=db)
    with psycopg.connect(su_db, autocommit=True) as su:
        su.execute(ROLES_SQL.read_text(encoding="utf-8"))
        su.execute(f"ALTER ROLE nokker_owner PASSWORD '{pw_owner}'")
        su.execute(f"ALTER ROLE nokker_app PASSWORD '{pw_app}'")
    owner = make_conninfo(DSN, dbname=db, user="nokker_owner", password=pw_owner)
    app = make_conninfo(DSN, dbname=db, user="nokker_app", password=pw_app)
    old = [p.read_text(encoding="utf-8") for p in migration_files() if not p.name.startswith("108_")]
    assert migrate(owner, *old, strict=True)  # la base de la 9.46 : sans 108
    with psycopg.connect(su_db, autocommit=True) as su:
        su.execute("ALTER TABLE devices DROP COLUMN IF EXISTS kind")  # 0001 de la 9.46 n'a pas la colonne
        su.execute(ROLES_SQL.read_text(encoding="utf-8"))  # étape 4
        su.execute("INSERT INTO tenants (id) VALUES (%s), (%s)", (A, B))
    yield {"owner": owner, "app": app, "su": su_db}
    with psycopg.connect(DSN, autocommit=True) as su:
        su.execute(f'DROP DATABASE "{db}" WITH (FORCE)')


def _counts(su: str, tables: list[str]) -> dict[str, int]:
    import psycopg

    with psycopg.connect(su) as c:
        return {t: c.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0] for t in tables}


@requires_pg
def test_the_9_46_database_keeps_every_row_and_gets_the_counter_tables_and_the_device_kind(old_base):
    import psycopg

    from nokker.store.pg import apply_migrations

    su = old_base["su"]
    with psycopg.connect(su) as c:  # état de départ : ni compteur, ni colonne
        assert c.execute("SELECT to_regclass('usage_distinct'), to_regclass('usage_salt')").fetchone() == (None, None)
        assert c.execute("SELECT count(*) FROM information_schema.columns WHERE table_name = 'devices' AND column_name = 'kind'"
                         ).fetchone()[0] == 0
    seeded = _seed(su)  # comptes, fils, tours, appareils… des deux locataires
    assert {"accounts", "devices"} <= set(seeded)
    before = _counts(su, seeded)
    assert all(n >= 2 for n in before.values()), before  # une ligne par locataire au moins

    assert apply_migrations(old_base["owner"], strict=True)  # le démarrage de la rc suivante
    after = _counts(su, seeded)
    assert after == before  # aucune ligne perdue, aucune dupliquée

    with psycopg.connect(su) as c:
        assert c.execute("SELECT to_regclass('usage_distinct') IS NOT NULL AND to_regclass('usage_salt') IS NOT NULL").fetchone()[0]
        salt = bytes(c.execute("SELECT salt FROM usage_salt WHERE id = 1").fetchone()[0])
        assert len(salt) == 32 and c.execute("SELECT count(*) FROM usage_salt").fetchone()[0] == 1
        kinds = {r[0] for r in c.execute("SELECT kind FROM devices").fetchall()}
        assert kinds == {"person"}  # les appareils existants restent des personnes : aucune part réservée ne les limite

    assert apply_migrations(old_base["owner"], strict=True)  # rejouée à chaque démarrage : le sel ne change JAMAIS
    with psycopg.connect(su) as c:
        assert bytes(c.execute("SELECT salt FROM usage_salt WHERE id = 1").fetchone()[0]) == salt
    assert _counts(su, seeded) == before


@requires_pg
def test_after_the_upgrade_and_the_step_4_roles_replay_the_app_role_keeps_restricted_rights(old_base):
    """Étape 4 (roles.sql rejoué APRÈS les migrations) : son GRANT global ne doit pas rendre UPDATE sur `usage_distinct` ni écriture sur le sel."""
    import psycopg

    from nokker.store.pg import apply_migrations

    assert apply_migrations(old_base["owner"], strict=True)
    with psycopg.connect(old_base["su"], autocommit=True) as c:
        c.execute(ROLES_SQL.read_text(encoding="utf-8"))
        c.execute(ROLES_SQL.read_text(encoding="utf-8"))  # idempotent
        def can(table: str, priv: str) -> bool:
            return c.execute("SELECT has_table_privilege('nokker_app', %s, %s)", (table, priv)).fetchone()[0]

        assert [can("usage_distinct", p) for p in ("SELECT", "INSERT", "DELETE", "UPDATE", "TRUNCATE")] == [True, True, True, False, False]
        assert [can("usage_salt", p) for p in ("SELECT", "INSERT", "UPDATE", "DELETE")] == [True, False, False, False]
    with psycopg.connect(old_base["app"], autocommit=True) as c:  # et en vrai, avec le rôle applicatif
        c.execute("INSERT INTO usage_distinct (day, event, who) VALUES (current_date, 'refused:x', 'w1') ON CONFLICT DO NOTHING")
        c.execute("INSERT INTO usage_distinct (day, event, who) VALUES (current_date, 'refused:x', 'w1') ON CONFLICT DO NOTHING")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute("UPDATE usage_distinct SET who = 'w2'")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute("UPDATE usage_salt SET salt = '\\x00'")
        c.execute("DELETE FROM usage_distinct WHERE who = 'w1'")
