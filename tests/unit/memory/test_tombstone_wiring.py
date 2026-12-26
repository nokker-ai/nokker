"""Pierre tombale posée par les effacements (nokker/memory/tombstones.py) : `LongMemory.delete` (nom ET contenu), la
suppression d'un compte (effacement général), `nokker erase` (effacement général validé avant l'effacement)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from nokker.core import erasures
from nokker.memory.tenant_long import HashEmbedder, LongMemory, MemoryLongStore
from nokker.memory.tombstones import MemoryTombstoneStore
from nokker.tenancy.context import tenant_scope

ACC, TEN = "us_wire000001", "tn_wire000001"
TITLE, TEXT = "Casier " + "du club", "Mon code de casier est " + "4471, vestiaire nord"


@pytest.fixture
def tomb():
    t = MemoryTombstoneStore()
    erasures.configure(t)
    yield t
    erasures.configure(None)


def _svc(tomb):
    return LongMemory(store=MemoryLongStore(lambda _a: None), embedder=HashEmbedder(), tombstones=tomb)


def test_delete_buries_name_and_content_with_its_generation(tomb):
    svc = _svc(tomb)
    with tenant_scope(TEN):
        name = svc.write(ACC, scope="user", title=TITLE, text=TEXT)["note"]["name"]
        before = erasures.current()
        assert svc.delete(ACC, name)
    assert len(tomb.rows) == 1 and tomb.rows[0]["generation"] > before
    assert tomb.is_tombstoned(ACC, TEN, name=TITLE) and tomb.is_tombstoned(ACC, TEN, content=TEXT)
    assert erasures.erased_since(before, ACC)


def test_a_tombstone_that_cannot_be_written_keeps_the_note(tomb):
    svc = _svc(tomb)
    with tenant_scope(TEN):
        name = svc.write(ACC, scope="user", title=TITLE, text=TEXT)["note"]["name"]

        def broken(*_a, **_k):
            raise OSError("base injoignable")

        tomb.tombstone = broken
        with pytest.raises(OSError):
            svc.delete(ACC, name)
        assert svc.get_note(ACC, name) is not None  # rien n'est retiré sans sa pierre tombale


def test_account_deletion_posts_a_general_erasure(tomb):
    from nokker.account import delete
    from nokker.tenancy.store import MemoryTenancy

    tenancy = MemoryTenancy()
    acc = tenancy.create_account("t@example.org")
    run = delete.executor_action(tenancy)
    run(SimpleNamespace(arguments={"account_id": acc.account_id}, decided_by=acc.account_id, id="ap_1"))
    row = tomb.rows[-1]
    assert row["general"] and row["account_id"] == acc.account_id and row["tenant_id"] == acc.tenant_id
    assert tomb.last_erasure(acc.tenant_id) == row["generation"]


def test_nokker_erase_commits_a_general_tombstone_first(monkeypatch):
    from nokker.admin import erase as erase_mod

    seen: list[tuple[str, tuple]] = []

    class Conn:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=()):
            seen.append((" ".join(sql.split()), params))
            return SimpleNamespace(fetchone=lambda: ("nokker_memory_tombstones",))

    monkeypatch.setattr(erase_mod.psycopg, "connect", lambda dsn, autocommit=False: Conn() if autocommit else None)
    erase_mod._general_tombstone("postgresql://x", ACC, TEN)
    ins = [p for s, p in seen if s.startswith("INSERT INTO nokker_memory_tombstones")]
    assert len(ins) == 1 and ins[0][:2] == (TEN, ACC)
    assert any("set_config('app.tenant_id'" in s and p == (TEN,) for s, p in seen)
