"""Pierre tombale de la mémoire (nokker/memory/tombstones.py, migration 107) : empreintes par locataire, jamais de texte
en clair, normalisation, migration sous RLS du locataire (statique, sans base)."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from nokker.memory import tombstones as T

ACC, TEN = "us_tomb000001", "tn_tomb000001"
# contenus de test en deux morceaux (garde des secrets) : aucune valeur réelle
NAME = "Casier " + "du club"
CONTENT = "Mon code de casier est " + "4471, vestiaire nord"
MIGRATIONS = Path(T.__file__).parent.parent / "store" / "migrations"


@pytest.fixture(autouse=True)
def _root(monkeypatch):
    monkeypatch.setenv(T.KEY_ENV, "racine-de-test-" + "non-secrete")


def test_normalize_nfkc_case_and_blanks():
    assert T.normalize("  Code\u00a0 WI-FI\tdu   Salon ") == "code wi-fi du salon"
    assert T.normalize("ﬁchier Ⅻ") == "fichier xii"  # NFKC : ligature et chiffre romain compatibles
    assert T.normalize("STRASSE") == T.normalize("straße")  # casefold
    assert T.normalize(None) == "" and T.digest(TEN, "name", "   ") is None
    assert T.digest(TEN, "name", "Casier  DU club") == T.digest(TEN, "name", NAME)


def test_own_salt_only_the_redaction_handle_salt_changes_nothing(monkeypatch):
    before = T.digest(TEN, "content", CONTENT)
    monkeypatch.setenv("NOKKER_HANDLE_SALT", "sel-des-poignees-" + "de-test")  # sel des poignées de caviardage
    assert T.KEY_ENV == "NOKKER_TOMBSTONE_SALT" and T.digest(TEN, "content", CONTENT) == before
    monkeypatch.setenv(T.KEY_ENV, "autre-racine-" + "de-test")
    assert T.digest(TEN, "content", CONTENT) != before


def test_without_its_salt_the_key_comes_from_the_tenant_alone_with_a_warning(monkeypatch, caplog):
    monkeypatch.delenv(T.KEY_ENV)
    monkeypatch.setattr(T, "_warned", False)
    with caplog.at_level("WARNING", logger="nokker.memory.tombstones"):
        a = T.digest(TEN, "content", CONTENT)
    assert a and "NOKKER_TOMBSTONE_SALT" in caplog.text


def test_t5_hmac_differs_from_one_tenant_to_another():
    a, b = T.digest("tn_aaaaaaaaaaaa", "content", CONTENT), T.digest("tn_bbbbbbbbbbbb", "content", CONTENT)
    assert a and b and a != b
    assert T.digest(TEN, "name", NAME) != T.digest(TEN, "content", NAME)  # un nom n'est pas un contenu


def test_t4_nothing_in_clear_in_what_the_store_persists():
    s = T.MemoryTombstoneStore()
    s.tombstone(ACC, TEN, NAME, CONTENT, 1_700_000_000.0, 1_700_000_000 * 10**9)
    dumped = json.dumps(s.rows, ensure_ascii=False).casefold()
    words = {w for w in re.findall(r"\w{3,}", (NAME + " " + CONTENT).casefold()) if not w.isdigit() or len(w) > 3}
    for piece in words | {NAME.casefold(), CONTENT.casefold(), T.normalize(CONTENT)}:
        assert piece not in dumped, piece
    assert s.is_tombstoned(ACC, TEN, name=NAME) and s.is_tombstoned(ACC, TEN, content="mon CODE de casier est 4471,"
                                                                                       "  vestiaire nord")


def test_store_rules_name_or_content_or_older_source():
    s = T.MemoryTombstoneStore()
    at = 1_700_000_000.0
    s.tombstone(ACC, TEN, NAME, CONTENT, at, int(at * 1e9))
    assert s.is_tombstoned(ACC, TEN, name=NAME, content="autre chose")
    assert s.is_tombstoned(ACC, TEN, name="autre", content=CONTENT)
    assert not s.is_tombstoned(ACC, TEN, name="autre", content="autre chose")
    # l'effacement d'UNE note ne bloque que son nom et son contenu, pas les sources plus anciennes
    assert not s.is_tombstoned(ACC, TEN, name="autre", source_date=at - 60)
    s.tombstone(ACC, TEN, None, None, at + 10, int((at + 10) * 1e9))  # effacement général
    assert s.is_tombstoned(ACC, TEN, name="autre", source_date=at - 60)  # source d'avant l'effacement général
    assert not s.is_tombstoned(ACC, TEN, name="autre", source_date=at + 60)
    assert not s.is_tombstoned("us_autre000001", TEN, name=NAME)  # un autre compte n'est pas visé
    assert not s.is_tombstoned(ACC, "tn_autre000001", name=NAME)  # ni un autre locataire
    assert s.last_erasure(ACC) == int((at + 10) * 1e9)
    assert s.last_erasure(TEN) == int((at + 10) * 1e9)
    assert s.last_erasure("us_jamais00001") is None


def test_lift_unburies_name_and_content_but_keeps_the_date():
    s = T.MemoryTombstoneStore()
    s.tombstone(ACC, TEN, NAME, CONTENT, 100.0)
    assert s.lift(ACC, TEN, name=NAME) == 1
    assert not s.is_tombstoned(ACC, TEN, name=NAME) and s.is_tombstoned(ACC, TEN, content=CONTENT)
    assert s.last_erasure(ACC) == 100 * 10**9


def test_general_erasure_has_neither_name_nor_content():
    s = T.MemoryTombstoneStore()
    s.tombstone(ACC, TEN, None, None, 200.0)
    assert s.rows[0]["general"] and s.rows[0]["name_hmac"] is None and s.rows[0]["content_hmac"] is None
    assert s.is_tombstoned(ACC, TEN, name="nouvelle", source_date=199.0)
    assert s.last_erasure(TEN) == 200 * 10**9
    s.erase_tenant(TEN)
    assert s.last_erasure(ACC) is None


# ─────────────────────────────── T7 : migration, sans base ───────────────────────────────


def test_t7_migration_is_the_next_number_with_forced_rls_policy_and_cascade():
    files = sorted(p.name for p in MIGRATIONS.glob("*.sql"))
    nums = [int(n.split("_", 1)[0]) for n in files]
    path = MIGRATIONS / "107_memory_tombstones.sql"
    # 107 suit 106 et n'existe qu'une fois ; une migration POSTÉRIEURE (108…) ne casse rien : le numéro est celui d'une suite continue.
    assert path.exists() and max(nums) >= 107 and nums.count(107) == 1 and 106 in nums
    assert len(nums) == len(set(nums))  # aucun numéro en double dans ce répertoire
    assert sorted(n for n in nums if n >= 106) == list(range(106, max(nums) + 1))  # suite continue à partir de 106
    sql = path.read_text(encoding="utf-8")
    flat = " ".join(sql.split())
    assert "CREATE TABLE IF NOT EXISTS nokker_memory_tombstones" in flat
    assert "ENABLE ROW LEVEL SECURITY" in flat and "FORCE ROW LEVEL SECURITY" in flat
    assert re.search(r"CREATE POLICY tenant_isolation ON nokker_memory_tombstones USING \(tenant_id = "
                     r"current_setting\('app.tenant_id', true\)\) WITH CHECK \(tenant_id = "
                     r"current_setting\('app.tenant_id', true\)\)", flat)
    assert "REFERENCES tenants (id) ON DELETE CASCADE" in flat
    assert "DEFAULT current_setting('app.tenant_id')" in flat
    # aucune colonne de texte en clair : seulement des empreintes
    cols = re.findall(r"^\s+(\w+)\s+(?:text|bigserial|boolean|double|bigint)", sql, re.M)
    assert set(cols) == {"id", "tenant_id", "account_id", "name_hmac", "content_hmac", "general", "erased_at",
                         "generation"}


def test_pg_store_reads_the_same_migration_file():
    src = Path(T.__file__).read_text(encoding="utf-8")
    assert "107_memory_tombstones.sql" in src
