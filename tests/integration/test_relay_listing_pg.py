"""`ConnectorRelay.listing()` sur un vrai Postgres jetable, rôle `nokker_app` (RLS). Ignoré sans `NOKKER_TEST_PG_DSN`.

Prod 21.12 : `GET /v1/gateway/connectors` levait `NoTenant` car les sources de la machine lisaient le magasin à `specs()`,
hors du `tenant_scope`. Prouve, appelé SANS aucun scope ouvert (comme la route HTTP) : la machine du locataire A voit
SES connecteurs mail et agenda avec leurs outils ; la machine du locataire B n'en voit rien ; une machine du locataire B
qui nommerait le compte de A n'en voit rien non plus (la RLS filtre, pas l'argument) ; aucun scope ne reste ouvert."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from tests.integration.test_rls import pg, pod_env, requires_pg  # noqa: F401 — fixtures (base neuve, rôles, migrations)

pytestmark = pytest.mark.integration

TA, TB = "tn_" + "a" * 12, "tn_" + "b" * 12
ACC_A, ACC_B = "us_relaylista01", "us_relaylistb01"
MAIL = {"preset": "gmail", "address": "relay-a@example.test", "imap_host": "imap.example.test"}
ICAL = {"mode": "ical"}


@pytest.fixture()
def relay(pg):  # noqa: F811
    import psycopg

    from nokker.cloud.relay import ConnectorRelay
    from nokker.connectors.crypto import SecretBox
    from nokker.connectors.provider import ConnectorProvider
    from nokker.connectors.store import PgConnectorStore
    from nokker.tenancy.context import tenant_scope

    with psycopg.connect(pg["su"], autocommit=True) as su:
        for tid, acc in ((TA, ACC_A), (TB, ACC_B)):
            su.execute("INSERT INTO tenants (id) VALUES (%s) ON CONFLICT DO NOTHING", (tid,))
            su.execute("INSERT INTO accounts (id, tenant_id, email) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
                       (acc, tid, f"{acc}@example.test"))
    store = PgConnectorStore(pg["app"], SecretBox(SecretBox.generate_key()))
    with tenant_scope(TA):
        store.put(ACC_A, "mail", MAIL, "pw-a-0123456789")
        store.put(ACC_A, "calendar", ICAL, "https://calendar.example.test/a.ics")
    provider = ConnectorProvider(store, lambda tenant: {TA: ACC_A, TB: ACC_B}.get(tenant))
    return ConnectorRelay(store=store, grouped=provider)


def _machine(tenant: str, account: str):
    return SimpleNamespace(id=f"m_{tenant[3:6]}_{account[-3:]}", tenant=tenant, account=account)


def _tools(out: dict) -> dict[str, list[str]]:
    return {c["kind"]: [t["name"] for t in c["tools"]] for c in out["connectors"]}


@requires_pg
def test_machine_of_a_sees_its_own_connectors_without_any_open_scope(relay):
    from nokker.tenancy.context import current_tenant_or_none

    assert current_tenant_or_none() is None  # comme la route HTTP : aucun scope à l'arrivée
    out = relay.listing(_machine(TA, ACC_A))
    tools = _tools(out)
    assert tools.get("mail") and tools.get("calendar"), out  # les deux natures, avec leurs outils (avant : NoTenant)
    assert {c["label"] for c in out["connectors"]} >= {"relay-a@example.test"}
    assert current_tenant_or_none() is None  # rien ne reste ouvert


@requires_pg
def test_machine_of_b_sees_nothing_of_a(relay):
    out = relay.listing(_machine(TB, ACC_B))
    assert all(not t for t in _tools(out).values()), out
    assert "relay-a@example.test" not in str(out)


@requires_pg
def test_a_machine_of_b_naming_the_account_of_a_sees_nothing(relay):
    """Le filtre est la RLS (le locataire de la machine), pas l'identifiant de compte passé en argument."""
    out = relay.listing(_machine(TB, ACC_A))
    assert all(not t for t in _tools(out).values()), out
    assert "relay-a@example.test" not in str(out)
