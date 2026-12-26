"""Effacement d'un compte : ses lignes du compteur d'usage (`usage_distinct`, 108) partent avec lui ; le sel global reste ; les droits du
rôle applicatif sont restreints. Nécessite Postgres (fixture `pg` de test_rls)."""
from __future__ import annotations

from tests.integration.test_erase import ACC, _seed
from tests.integration.test_rls import A, pg, requires_pg  # noqa: F401  (pg : fixture)


def _seed_a(su: str) -> None:
    """Le locataire A, avec ses lignes, quel que soit l'état laissé par un test précédent : `erase_account` supprime la ligne `tenants`
    du compte effacé (nokker/admin/erase.py), donc un second semis sans elle viole `accounts_tenant_id_fkey`. Seul A est semé : les
    lignes de B, déjà là, ne sont pas dupliquées."""
    import psycopg

    with psycopg.connect(su, autocommit=True) as c:
        c.execute("INSERT INTO tenants (id) VALUES (%s) ON CONFLICT DO NOTHING", (A,))
    _seed(su, tenants=(A,))


@requires_pg
def test_erasing_an_account_deletes_its_usage_rows_and_only_its_rows(pg):  # noqa: F811
    import psycopg

    from nokker.admin.erase import erase_account
    from nokker.tenancy import usage_stats as us

    _seed_a(pg["su"])
    with psycopg.connect(pg["su"], autocommit=True) as c:
        salt = bytes(c.execute("SELECT salt FROM usage_salt WHERE id = 1").fetchone()[0])
        gone, kept = us.digest_with(salt, "acc_a"), us.digest_with(salt, "acc_other")
        for who in (gone, kept):
            c.execute("INSERT INTO usage_distinct (day, event, who) VALUES (current_date, 'refused:turns_per_day', %s) "
                      "ON CONFLICT DO NOTHING", (who,))
    # le compte de la graine : son identifiant est celui de `ACC[A]` dans test_erase ; on pose ses lignes sous SON empreinte
    mine = us.digest_with(salt, ACC[A])
    with psycopg.connect(pg["su"], autocommit=True) as c:
        c.execute("INSERT INTO usage_distinct (day, event, who) VALUES (current_date, 'warned80:day', %s) ON CONFLICT DO NOTHING", (mine,))
    r = erase_account(pg["app"], email=f"{A}@recette.test", apply=True, confirm=ACC[A])
    assert r.applied and r.deleted["usage_distinct"] == 1 and not r.unscoped
    with psycopg.connect(pg["su"]) as c:
        assert c.execute("SELECT count(*) FROM usage_distinct WHERE who = %s", (mine,)).fetchone()[0] == 0
        assert c.execute("SELECT count(*) FROM usage_distinct WHERE who = %s", (kept,)).fetchone()[0] == 1  # un autre compte : intact
        assert c.execute("SELECT count(*) FROM usage_salt").fetchone()[0] == 1  # le sel global reste


@requires_pg
def test_app_role_has_only_the_rights_the_counter_needs(pg):  # noqa: F811
    import psycopg

    with psycopg.connect(pg["su"]) as c:
        def can(table: str, priv: str) -> bool:
            return c.execute("SELECT has_table_privilege('nokker_app', %s, %s)", (table, priv)).fetchone()[0]

        assert [can("usage_distinct", p) for p in ("SELECT", "INSERT", "DELETE", "UPDATE", "TRUNCATE")] == [True, True, True, False, False]
        assert [can("usage_salt", p) for p in ("SELECT", "INSERT", "UPDATE", "DELETE")] == [True, False, False, False]


@requires_pg
def test_erasure_without_salt_still_succeeds_and_says_so(pg, monkeypatch):  # noqa: F811
    """Panne du sel : l'effacement RÉUSSIT (obligation légale), `usage_distinct` n'est pas touché, la mention est au rapport ET à l'audit."""
    import json

    import psycopg

    from nokker.admin.erase import USAGE_NOT_ERASED, erase_account

    monkeypatch.delenv("NOKKER_USAGE_SALT", raising=False)
    _seed_a(pg["su"])
    with psycopg.connect(pg["su"], autocommit=True) as c:
        saved = c.execute("SELECT id, salt FROM usage_salt").fetchall()
        c.execute("DELETE FROM usage_salt")  # sel perdu
    try:
        r = erase_account(pg["app"], email=f"{A}@recette.test", apply=True, confirm=ACC[A])
        assert r.applied and r.tenant_id == A and USAGE_NOT_ERASED in r.notes and "usage_distinct" not in r.deleted
        with psycopg.connect(pg["su"]) as c:
            audit = c.execute("SELECT after FROM admin_audit WHERE action = 'account.erase' ORDER BY id DESC LIMIT 1").fetchone()[0]
            audit = audit if isinstance(audit, dict) else json.loads(audit)
            assert USAGE_NOT_ERASED in audit["notes"]
            assert c.execute("SELECT count(*) FROM accounts WHERE id = %s", (ACC[A],)).fetchone()[0] == 0  # le compte est bien parti
    finally:
        with psycopg.connect(pg["su"], autocommit=True) as c:
            for i, salt in saved:
                c.execute("INSERT INTO usage_salt (id, salt) VALUES (%s, %s) ON CONFLICT DO NOTHING", (i, salt))
