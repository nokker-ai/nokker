"""Générations d'effacement (nokker/core/erasures.py) : monotones, par compte, relues depuis la pierre tombale au
redémarrage et à l'éviction, sans plancher commun."""
from __future__ import annotations

import time

import pytest

from nokker.core import erasures
from nokker.memory.tombstones import MemoryTombstoneStore


@pytest.fixture
def tomb():
    t = MemoryTombstoneStore()
    erasures.configure(t)
    yield t
    erasures.configure(None)


def test_an_erasure_targets_what_was_retained_before_it_only():
    before = erasures.current()
    erasures.erase("us_erase1", "tn_erase1")
    assert erasures.erased_since(before, "us_erase1") and erasures.erased_since(before, None, "tn_erase1")
    assert not erasures.erased_since(before, "us_other1")  # un autre compte n'est pas visé
    assert not erasures.erased_since(erasures.current(), "us_erase1")  # retenu après : écrit normalement


def test_without_a_store_an_evicted_key_is_still_known(monkeypatch):
    monkeypatch.setattr(erasures, "MAX_KEYS", 4)
    before = erasures.current()
    for i in range(5):  # dépasse la borne : les plus anciennes clés quittent le cache
        erasures.erase(f"us_bound{i}")
    assert erasures.erased_since(before, "us_bound0")  # l'historique du processus la garde
    assert not erasures.erased_since(erasures.current(), "us_bound0")


def test_generation_is_a_monotonic_instant():
    a = erasures.current()
    g = erasures.erase("us_mono1")
    assert g > a and erasures.current() >= g and erasures.erase("us_mono1") > g
    assert abs(g / 1e9 - time.time()) < 60  # un instant : comparable d'un démarrage à l'autre


def test_restart_reloads_the_generation_from_the_tombstone(tomb):
    before = erasures.current()
    gen = erasures.erase("us_restart1", "tn_restart1")
    tomb.tombstone("us_restart1", "tn_restart1", None, None, gen / 1e9, gen)  # ce que persiste l'appelant
    erasures.configure(MemoryTombstoneStore(rows=list(tomb.rows)))  # « redémarrage » : cache vide, magasin relu
    assert erasures.erased_since(before, "us_restart1") and erasures.erased_since(before, "tn_restart1")
    assert not erasures.erased_since(erasures.current(), "us_restart1")
    assert erasures.last("us_restart1") == gen and erasures.last("us_jamais1") == 0


def test_an_evicted_key_is_reread_for_itself_without_a_common_floor(tomb, monkeypatch):
    monkeypatch.setattr(erasures, "MAX_KEYS", 4)
    held = erasures.current()  # tâche de fond d'un AUTRE compte, retenue avant
    gen = erasures.erase("us_evict0")
    tomb.tombstone("us_evict0", "tn_evict0", None, None, gen / 1e9, gen)
    for i in range(1, 9):  # évince us_evict0 du cache
        g = erasures.erase(f"us_evict{i}")
        tomb.tombstone(f"us_evict{i}", "tn_evict0", None, None, g / 1e9, g)
    assert "us_evict0" not in erasures._cache
    assert erasures.erased_since(held, "us_evict0")  # relue depuis la pierre tombale
    assert not erasures.erased_since(held, "us_autre1")  # aucun plancher : l'autre compte écrit


def test_another_process_erasure_is_seen_after_reload(tomb, monkeypatch):
    held = erasures.current()
    assert not erasures.erased_since(held, "us_cli1")  # lu : jamais effacé
    tomb.tombstone("us_cli1", "tn_cli1", None, None, held / 1e9, held + 1)  # `nokker erase`, autre processus
    monkeypatch.setattr(erasures, "RELOAD_S", 0.0)
    assert erasures.erased_since(held, "us_cli1")


def test_an_unreadable_store_forgets_nothing_already_known(tomb):
    before = erasures.current()
    erasures.erase("us_broken1")

    def broken(_k):
        raise OSError("base injoignable")

    tomb.last_erasure = broken
    erasures._cache["us_broken1"] = (erasures._cache["us_broken1"][0], -1e9)  # lecture trop ancienne : relue
    assert erasures.erased_since(before, "us_broken1")  # ce qu'on savait reste


# ─────────────────────────────── déni de service croisé et débit ───────────────────────────────


@pytest.mark.parametrize("persisted", [True, False])
def test_tenant_a_erasing_6000_times_never_refuses_tenant_b(persisted, monkeypatch):
    """Le locataire A pose 6000 effacements (plus que `MAX_KEYS`, des clés évincées) ; un tour BYOK en vol du locataire B
    (garde de nokker/core/loop.py : `erased_since(retenue, locataire)`) et une tâche de fond de B retenue avant ne sont
    PAS refusés. Témoin : un effacement de B après le départ de son tour le refuse toujours."""
    tomb = MemoryTombstoneStore() if persisted else None
    erasures.configure(tomb)
    try:
        tenant_b, acc_b = "tn_dosb00000001", "us_dosb00000001"
        held_turn = erasures.current()  # départ du tour BYOK de B
        held_job = erasures.current()  # tâche de fond de B, mise en file avant
        for i in range(6000):
            acc = f"us_dosa{i:08d}"
            g = erasures.erase(acc, "tn_dosa00000001" if i % 2 else f"tn_dosa{i:08d}")
            if tomb is not None:
                tomb.tombstone(acc, "tn_dosa00000001", None, None, g / 1e9, g)
        assert len(erasures._cache) <= erasures.MAX_KEYS
        assert not erasures.erased_since(held_turn, tenant_b)
        assert not erasures.erased_since(held_job, acc_b, tenant_b)
        erasures.erase(acc_b, tenant_b)  # témoin : B supprime son compte pendant le tour
        assert erasures.erased_since(held_turn, tenant_b) and erasures.erased_since(held_job, acc_b)
    finally:
        erasures.configure(None)


def test_erasures_of_one_account_are_rate_limited_with_the_existing_429(monkeypatch):
    from nokker.memory.tenant_long import HashEmbedder, LongMemory, LongMemoryError, MemoryLongStore
    from nokker.tenancy.context import tenant_scope

    monkeypatch.setattr(erasures, "_limiter", None)
    monkeypatch.setattr(erasures, "RATE_BURST", 3)
    monkeypatch.setattr(erasures, "RATE_PER_MINUTE", 0.001)
    svc = LongMemory(store=MemoryLongStore(lambda _a: None), embedder=HashEmbedder())
    with tenant_scope("tn_rate00000001"):
        names = [svc.write("us_rate00000001", scope="user", title=f"Note {i}", text=f"Texte numéro {i} de la note.")
                 ["note"]["name"] for i in range(5)]
        for n in names[:3]:
            assert svc.delete("us_rate00000001", n)
        with pytest.raises(LongMemoryError) as e:
            svc.delete("us_rate00000001", names[3])
        assert (e.value.status, e.value.code) == (429, "rate_limited")
        assert svc.get_note("us_rate00000001", names[3]) is not None  # refusé : rien n'est effacé
        # un autre compte n'est pas freiné
        other = svc.write("us_rate00000002", scope="user", title="Autre", text="Une autre note du second compte.")
        assert svc.delete("us_rate00000002", other["note"]["name"])
    monkeypatch.setattr(erasures, "_limiter", None)
