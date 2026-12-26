"""Migration 103 (`oauth_flows.return_to`, retour d'OAuth vers « Premiers pas », docs/GUIDE.md §10) sur un vrai Postgres. Ignoré sans
`NOKKER_TEST_PG_DSN` ; à rejouer à chaque déploiement par `pg-gate.sh` (trois passes : base neuve, rejeu, base d'avant 103).

La colonne est additive (défaut vide = comportement d'avant), le flux garde son code de retour de bout en bout (écriture au locataire,
lecture par l'empreinte du `state` SANS locataire, usage unique), et un flux écrit AVANT 103 (sans la colonne) se lit avec un retour vide."""
from __future__ import annotations

import psycopg
import pytest

from tests.integration.test_rls import A, pg, requires_pg  # noqa: F401  (pg : fixture)

pytestmark = pytest.mark.integration


@requires_pg
def test_103_return_to_is_a_non_null_text_column_defaulting_to_empty(pg):  # noqa: F811
    with psycopg.connect(pg["owner"]) as conn:
        r = conn.execute("SELECT data_type, is_nullable, column_default FROM information_schema.columns "
                         "WHERE table_schema = current_schema() AND table_name = 'oauth_flows' AND column_name = 'return_to'").fetchone()
    assert r is not None and r[0] == "text" and r[1] == "NO" and "''" in (r[2] or "")


@requires_pg
def test_103_replays_without_error_and_keeps_the_rls_of_the_table(pg):  # noqa: F811
    from nokker.store.pg import migration_files

    sql = next(f for f in migration_files() if f.name == "103_oauth_flow_return.sql").read_text(encoding="utf-8")
    with psycopg.connect(pg["owner"], autocommit=True) as conn:
        conn.execute(sql)  # rejeu : idempotent
        conn.execute(sql)
        rls = conn.execute("SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = 'oauth_flows'").fetchone()
    assert rls == (True, True)


@requires_pg
def test_103_the_flow_keeps_its_return_code_and_a_flow_without_one_reads_empty(pg):  # noqa: F811
    from cryptography.fernet import Fernet

    from nokker.connectors.crypto import SecretBox
    from nokker.connectors.oauth import Flow, PgOAuthStore
    from nokker.tenancy.context import tenant_scope

    st = PgOAuthStore(pg["app"], SecretBox(Fernet.generate_key()))
    with tenant_scope(A):
        st.put_flow(Flow(state_sha256="a" * 64, tenant_id=A, account_id="us_pga", provider="google", services=("mail",),
                         code_verifier="v", created_at=1.0, expires_at=9e9, return_to="first_steps"))
        st.put_flow(Flow(state_sha256="b" * 64, tenant_id=A, account_id="us_pga", provider="google", services=("mail",),
                         code_verifier="v", created_at=1.0, expires_at=9e9))
    got = st.take_flow("a" * 64)  # callback : sans locataire, par la clé du state
    assert got is not None and got.return_to == "first_steps" and got.tenant_id == A
    assert st.take_flow("a" * 64) is None  # usage unique
    other = st.take_flow("b" * 64)
    assert other is not None and other.return_to == ""
