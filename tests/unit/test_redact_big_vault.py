"""Un coffre de plus de 512 valeurs ne doit pas recompiler le caviardage à chaque passage (cache de `re` limité à 512 motifs)."""
from __future__ import annotations

import time

from nokker.qa import secrets as sec


def _vault(n: int) -> sec.KnownSecrets:
    known = sec.KnownSecrets()
    for i in range(n):
        known.add(f"S{i}", f"val{i:04d}" + "Zq" * 6 + "x" * (i % 7))  # valeurs factices distinctes
    return known


def test_spaced_patterns_are_compiled_once_per_value_even_above_512():
    known = _vault(700)
    text = "résultat de free -h : " + "total used free " * 20
    sec.redact(text, known)
    cached = dict(known._spaced)
    assert len(cached) == 700
    for _ in range(3):
        sec.redact(text, known)
    assert all(known._spaced[v] is p for v, p in cached.items())  # mêmes objets : aucune recompilation aux passages suivants


def test_cache_is_emptied_when_a_value_is_replaced_and_kept_when_one_is_added():
    known = _vault(10)
    sec.redact("x " * 40, known)
    assert len(known._spaced) == 10
    known.add("NEW", "brand-new-value-1234")
    assert len(known._spaced) == 10  # un ajout n'invalide aucun motif existant : pas de recompilation de tout le coffre
    known.add("S3", known._values["S3"])  # même valeur : rien
    assert len(known._spaced) == 10
    known.add("S0", "rotated-value-9999")  # valeur REMPLACÉE : cache vidé
    assert not known._spaced
    res = sec.redact("r o t a t e d - v a l u e - 9 9 9 9", known)
    assert "r o t a t e d" not in res.text
    known.merge(_vault(0))
    sec.redact("x " * 40, known)
    assert known._spaced
    known.reset_patterns()
    assert not known._spaced


def test_vault_keeps_old_values_masked_when_a_value_is_rotated():
    """VaultKnownSecrets n'oublie jamais une valeur vue : A puis remplacée par B, les deux restent masquées (le cache de motifs suit)."""
    from nokker.secrets.vault import VaultKnownSecrets

    class Prov:
        scope = "user"

        def __init__(self):
            self.current = "alpha-secret-AAAA1111"

        def values(self):
            return [("PROD_KEY", self.current)]

    prov = Prov()
    known = VaultKnownSecrets([prov], ttl_s=0.0)
    first = sec.redact("a l p h a - s e c r e t - A A A A 1 1 1 1 et alpha-secret-AAAA1111", known)
    assert "alpha-secret" not in first.text and "a l p h a" not in first.text
    prov.current = "bravo-secret-BBBB2222"
    known.refresh()  # échéance dépassée : relecture SYNCHRONE
    both = sec.redact("alpha-secret-AAAA1111 / b r a v o - s e c r e t - B B B B 2 2 2 2 / bravo-secret-BBBB2222 / a l p h a - s e c r e t - A A A A 1 1 1 1", known)
    assert "alpha-secret" not in both.text and "bravo-secret" not in both.text
    assert "a l p h a" not in both.text and "b r a v o" not in both.text  # même les formes espacées des DEUX


def test_cache_is_bounded(monkeypatch):
    known = _vault(30)
    monkeypatch.setattr(sec.KnownSecrets, "SPACED_CACHE_MAX", 8)
    sec.redact("x " * 40, known)
    assert len(known._spaced) <= 8


def test_no_secret_pattern_reaches_a_log_or_repr(caplog):
    import logging
    import pickle  # noqa: F401 — le cache n'a aucune raison d'être sérialisé : on vérifie seulement qu'il est hors repr/comparaison

    known = _vault(5)
    with caplog.at_level(logging.DEBUG):
        sec.redact("val0001ZqZqZqZqZqZq val0002 " * 3, known)
    secret = "val0001" + "Zq" * 6
    assert known._spaced and secret not in caplog.text
    assert "_spaced" not in repr(known) and known == _vault(5)  # hors repr et hors comparaison


def test_a_big_vault_redacts_in_bounded_time():
    known = _vault(600)
    text = "total used free " * 20
    sec.redact(text, known)  # chauffe
    t0 = time.perf_counter()
    for _ in range(10):
        sec.redact(text, known)
    assert (time.perf_counter() - t0) / 10 < 0.10  # mesuré ~10 ms ; 201 ms avant le correctif ; marge large pour une machine chargée


def test_spaced_secret_is_still_redacted():
    known = sec.KnownSecrets()
    known.add("K", "abcd-efgh-1234")
    res = sec.redact("a b c d - e f g h - 1 2 3 4", known)
    assert "a b c d" not in res.text and "K" in res.names


def test_a_due_refresh_is_waited_for_so_a_turn_never_runs_on_a_stale_set():
    """Changement de contrat (9.48.1, décision MASTER) : la relecture à l'échéance est SYNCHRONE. Un tour qui franchit l'échéance attend le
    coffre et voit la valeur ajoutée par un autre processus ; il ne part jamais avec l'ancien ensemble. Une valeur vue n'est jamais oubliée."""
    from nokker.secrets.vault import VaultKnownSecrets

    class P:
        scope = "user"

        def __init__(self):
            self.values_now = [("OLD", "old-secret-OOOO1111")]

        def values(self):
            return list(self.values_now)

    prov = P()
    known = VaultKnownSecrets([prov], ttl_s=0.0)
    first = sec.redact("old-secret-OOOO1111", known)
    assert "old-secret" not in first.text
    prov.values_now = [("NEW", "new-secret-NNNN2222")]  # le coffre change ; l'ancienne valeur disparaît du fournisseur
    during = sec.redact("old-secret-OOOO1111 new-secret-NNNN2222", known)  # le MÊME tour voit la nouvelle valeur
    assert "old-secret" not in during.text and "new-secret" not in during.text


def test_first_load_is_synchronous_and_force_is_synchronous():
    from nokker.secrets.vault import VaultKnownSecrets

    class P:
        scope = "user"

        def values(self):
            return [("K", "first-load-secret-1234")]

    known = VaultKnownSecrets([P()], ttl_s=3600.0)
    assert "first-load-secret-1234" in {v for _n, v in known.items_by_length_desc()}  # attendue : sinon rien n'est masqué
    known.refresh(force=True)


def test_the_vault_logs_only_counts_at_start_and_when_they_change(caplog):
    import logging

    from nokker.secrets.vault import VaultKnownSecrets

    class P:
        scope = "user"
        pairs = [("A", "count-secret-AAAA1111"), ("B", "count-secret-BBBB2222"), ("DUP", "count-secret-AAAA1111")]

        def values(self):
            return list(self.pairs)

    prov = P()
    known = VaultKnownSecrets([prov], ttl_s=0.0)
    with caplog.at_level(logging.INFO, logger="nokker.secrets"):
        known.refresh()  # démarrage
        known.refresh(force=True)  # rien n'a changé : pas de seconde ligne
        sec.redact("x " * 30, known)  # remplit les motifs
        known.refresh(force=True)  # les motifs ont changé : une ligne
        prov.pairs = prov.pairs + [("C", "count-secret-CCCC3333")]
        known.refresh(force=True)  # une valeur de plus : une ligne
    lines = [r.getMessage() for r in caplog.records if r.name == "nokker.secrets" and r.getMessage().startswith("caviardage")]
    assert lines == ["caviardage : valeurs=2 motifs=0", "caviardage : valeurs=2 motifs=2", "caviardage : valeurs=3 motifs=2"]  # dédoublonné
    assert "count-secret" not in caplog.text and "AAAA" not in caplog.text  # aucune valeur, aucun nom


def test_a_secret_written_by_another_process_is_masked_at_the_next_turn_for_a_file_vault(tmp_path, monkeypatch):
    """Coffre FICHIER : écriture d'un autre processus (deuxième instance sur le même fichier) vue au tour SUIVANT (un `stat`), sans attendre
    l'échéance de 30 s ; sans changement du fichier, aucune relecture."""
    from cryptography.fernet import Fernet

    from nokker.secrets.file import FileSecrets
    from nokker.secrets.vault import VaultKnownSecrets

    monkeypatch.setenv("NOKKER_LOCAL_SECRET_KEY", Fernet.generate_key().decode())
    path = tmp_path / "vault.bin"
    mine, other = FileSecrets(path), FileSecrets(path)
    mine.set("FAKE_A", "other-proc-secret-AAAA1111")
    known = VaultKnownSecrets([mine], ttl_s=3600.0)  # échéance lointaine : seul le tampon peut déclencher la relecture
    assert "other-proc" not in sec.redact("other-proc-secret-AAAA1111", known).text
    reads = {"n": 0}
    real = mine.values
    mine.values = lambda: (reads.__setitem__("n", reads["n"] + 1), real())[1]
    sec.redact("rien", known)
    sec.redact("rien", known)
    assert reads["n"] == 0  # fichier inchangé : un stat, aucune relecture
    other.set("FAKE_B", "late-write-secret-BBBB2222")  # un AUTRE processus écrit au coffre
    out = sec.redact("fuite late-write-secret-BBBB2222 et other-proc-secret-AAAA1111", known)
    assert "late-write" not in out.text and "other-proc" not in out.text and reads["n"] == 1  # masquée tout de suite, une seule relecture
    sec.redact("rien", known)
    assert reads["n"] == 1  # tampon à jour : plus de relecture
