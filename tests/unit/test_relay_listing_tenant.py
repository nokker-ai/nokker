"""`ConnectorRelay.listing()` (GET /v1/gateway/connectors) : TOUTE la réponse est construite dans le `tenant_scope` de la
machine. Les sources d'un compte lisent le magasin (RLS) À LA DEMANDE, dans `specs()` : appelé hors du scope, ce
chemin levait `NoTenant` (« tenant_scope manquant à la frontière »). Prod 21.12 : une machine liée ne voyait pas ses
connecteurs mail et agenda."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from nokker.cloud.relay import ConnectorRelay
from nokker.core.ports import ToolSpec
from nokker.core.turn import Effect
from nokker.tenancy.context import NoTenant, current_tenant, current_tenant_or_none

MACHINE_A = SimpleNamespace(id="m_a", tenant="tn_a", account="us_a")


class LazySource:
    """Source paresseuse comme `BoxSource` : `specs()` interroge le magasin sous RLS, donc exige un locataire."""

    def __init__(self, kind: str, seen: list[str]):
        self.kind, self.seen = kind, seen

    def specs(self) -> list[ToolSpec]:
        self.seen.append(current_tenant())  # NoTenant hors tenant_scope, comme `connect()` sous RLS
        return [ToolSpec(name=f"{self.kind}_search", description="cherche", effect=Effect.READ,
                         source=f"connector:{self.kind}", parameters={"type": "object", "properties": {}})]


class FakeGrouped:
    """`ConnectorProvider` : `grouped` et `catalog` lisent le locataire (comme `store.statuses`)."""

    def __init__(self, seen: list[str]):
        self.seen = seen

    def grouped(self, account: str):
        current_tenant()
        return {"mail": LazySource("mail", self.seen), "calendar": LazySource("calendar", self.seen)}

    def catalog(self, account: str):
        current_tenant()
        return [SimpleNamespace(kind="mail", address="a@example.test", label="Perso"),
                SimpleNamespace(kind="calendar", address="", label="Agenda")]


class FakeStore:
    def get(self, account: str, kind: str):
        if kind != "mail":
            return None
        return SimpleNamespace(settings={"address": "a@example.test"}, secret="s", last_ok_at=None)


def _names(out: dict) -> dict[str, list[str]]:
    return {c["kind"]: [t["name"] for t in c["tools"]] for c in out["connectors"]}


def test_grouped_listing_reads_the_sources_inside_the_machine_tenant():
    seen: list[str] = []
    out = ConnectorRelay(store=FakeStore(), grouped=FakeGrouped(seen)).listing(MACHINE_A)
    assert _names(out) == {"mail": ["mail_search"], "calendar": ["calendar_search"]}
    assert seen == ["tn_a", "tn_a"]  # specs() a été appelé DANS le scope de la machine, une fois par nature


def test_ungrouped_listing_reads_the_sources_inside_the_machine_tenant():
    seen: list[str] = []
    relay = ConnectorRelay(store=FakeStore(), build=lambda kind, settings, secret, locality=None: LazySource(kind, seen))
    out = relay.listing(MACHINE_A)
    assert _names(out) == {"mail": ["mail_search"]}
    assert seen == ["tn_a"]


@pytest.mark.parametrize("grouped", [True, False])
def test_listing_leaves_no_tenant_scope_open(grouped):
    seen: list[str] = []
    relay = (ConnectorRelay(store=FakeStore(), grouped=FakeGrouped(seen)) if grouped else
             ConnectorRelay(store=FakeStore(), build=lambda kind, s, sec, locality=None: LazySource(kind, seen)))
    assert current_tenant_or_none() is None
    relay.listing(MACHINE_A)
    assert current_tenant_or_none() is None  # rien ne fuit vers la requête suivante du même fil
    with pytest.raises(NoTenant):  # et le contrôle reste réel : hors scope, la source refuse
        LazySource("mail", seen).specs()
