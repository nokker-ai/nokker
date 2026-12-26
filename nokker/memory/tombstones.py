"""Pierre tombale de la mémoire (docs/MEMORY-TENANCY.md §10.5) : une note effacée par la personne ne revient JAMAIS.

Ce que la personne efface (`LongMemory.delete`, `DELETE /v1/memory/long/notes/{nom}`) laisse une pierre tombale PAR
COMPTE ET PAR LOCATAIRE : l'empreinte du NOM de la note (son titre, tel que la personne le voit) et celle de son
CONTENU, plus la date et la génération de l'effacement (`nokker/core/erasures.py`). La suppression d'un compte (carte
approuvée, `nokker erase`) pose un effacement GÉNÉRAL du compte (ni nom ni contenu). Les écrivains DIFFÉRÉS ou
automatiques (consolidation nocturne, approbation après coup d'une proposition au foyer, faits proposés) consultent la
pierre tombale avant d'écrire : `is_tombstoned` est vrai si le nom OU le contenu est enterré, ou si leur source est
antérieure au dernier effacement GÉNÉRAL du compte (l'effacement d'une note ne bloque que son nom et son contenu). Une écriture EXPLICITE de la personne (route, `provenance = person`) n'est
jamais refusée et LÈVE l'enterrement de ce nom et de ce contenu (`lift`) : elle a choisi de le redire.

Jamais de nom ni de contenu en clair : HMAC-SHA256 avec une clé PROPRE AU LOCATAIRE, dérivée par HKDF-SHA256 d'un sel
PROPRE à la pierre tombale (`NOKKER_TOMBSTONE_SALT`, posé une fois, jamais changé : sinon les anciennes pierres
deviennent muettes ; distinct du sel des poignées de caviardage), `info = "nokker-memory-tombstone-v1|" + locataire`. La même note donne deux empreintes
différentes dans deux locataires : rien ne se recoupe d'un locataire à l'autre. Normalisation avant l'empreinte :
NFKC, casse repliée (`casefold`), blancs réduits à une espace (`normalize`).

Deux magasins, mêmes règles : `MemoryTombstoneStore` (tests, instance sans base : garde tout l'historique, par clé) et
`PgTombstoneStore` (migration 107, table `nokker_memory_tombstones` sous RLS du locataire, effacée avec lui par
`ON DELETE CASCADE` sur `tenants`). La génération est un instant en nanosecondes (`erasures`), la date en secondes.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import threading
import unicodedata
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger("nokker.memory.tombstones")

KEY_ENV = "NOKKER_TOMBSTONE_SALT"
_INFO = "nokker-memory-tombstone-v1|"
_warned = False


def normalize(text: str | None) -> str:
    """NFKC, casse repliée, blancs réduits : « Code  Wi‑Fi » et « code wi-fi » donnent la même empreinte."""
    return " ".join(unicodedata.normalize("NFKC", str(text or "")).casefold().split())


def tenant_key(tenant_id: str) -> bytes:
    """Clé HMAC du locataire : HKDF-SHA256(secret du noyau, info = version | locataire)."""
    global _warned
    from nokker.sites.crypto import _hkdf

    root = os.environ.get(KEY_ENV, "").encode()
    if not root and not _warned:
        _warned = True
        log.warning("pierre tombale : %s absent, clé dérivée du seul locataire", KEY_ENV)
    return _hkdf(root, _INFO + str(tenant_id))


def digest(tenant_id: str, part: str, text: str | None) -> str | None:
    """Empreinte d'un nom (`part = name`) ou d'un contenu (`part = content`) normalisé ; None si vide."""
    norm = normalize(text)
    if not norm:
        return None
    return hmac.new(tenant_key(tenant_id), f"{part}\0{norm}".encode(), hashlib.sha256).hexdigest()


def _gen(generation: int | None, at: float) -> int:
    return int(generation) if generation is not None else int(at * 1e9)


@dataclass
class MemoryTombstoneStore:
    """En mémoire : une ligne par effacement, comme la table ; `rows` est ce qui serait persisté (aucun texte en
    clair). Jamais d'éviction : l'historique d'un compte ne se perd pas à cause d'un autre."""

    rows: list[dict[str, Any]] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def tombstone(self, account_id: str, tenant_id: str, name: str | None, content: str | None, at: float,
                  generation: int | None = None) -> None:
        """Enterre un nom et un contenu ; les deux absents = effacement GÉNÉRAL du compte."""
        row = {"tenant_id": tenant_id, "account_id": account_id, "name_hmac": digest(tenant_id, "name", name),
               "content_hmac": digest(tenant_id, "content", content), "erased_at": float(at),
               "generation": _gen(generation, at)}
        row["general"] = row["name_hmac"] is None and row["content_hmac"] is None
        with self._lock:
            self.rows.append(row)

    def is_tombstoned(self, account_id: str, tenant_id: str, name: str | None = None, content: str | None = None,
                      source_date: float | None = None) -> bool:
        nh, ch = digest(tenant_id, "name", name), digest(tenant_id, "content", content)
        with self._lock:
            mine = [r for r in self.rows if r["tenant_id"] == tenant_id and r["account_id"] == account_id]
        if any((nh and r["name_hmac"] == nh) or (ch and r["content_hmac"] == ch) for r in mine):
            return True
        last = max((r["generation"] for r in mine if r["general"]), default=None)  # effacement général seulement
        return source_date is not None and last is not None and float(source_date) * 1e9 < last

    def last_erasure(self, key: str) -> int | None:
        """Génération du dernier effacement d'un compte (`us_…` : toute note effacée ou effacement général) ou d'un
        locataire (`tn_…` : effacement GÉNÉRAL seulement, l'effacement d'une note n'arrête pas un tour) ; None : aucun."""
        with self._lock:
            return max((r["generation"] for r in self.rows
                        if r["account_id"] == key or (r["tenant_id"] == key and r["general"])), default=None)

    def lift(self, account_id: str, tenant_id: str, name: str | None = None, content: str | None = None) -> int:
        """Écriture explicite de la personne : ce nom et ce contenu ne sont plus enterrés (la date reste)."""
        nh, ch = digest(tenant_id, "name", name), digest(tenant_id, "content", content)
        n = 0
        with self._lock:
            for r in self.rows:
                if r["tenant_id"] != tenant_id or r["account_id"] != account_id:
                    continue
                if nh and r["name_hmac"] == nh:
                    r["name_hmac"], n = None, n + 1
                if ch and r["content_hmac"] == ch:
                    r["content_hmac"], n = None, n + 1
        return n

    def erase_tenant(self, tenant_id: str) -> None:
        """Ce que fait `ON DELETE CASCADE` quand le locataire part."""
        with self._lock:
            self.rows = [r for r in self.rows if r["tenant_id"] != tenant_id]


class PgTombstoneStore:
    """Migration 107, sous RLS du locataire (`app.tenant_id`, `nokker/store/conn.py::connect`) : une connexion courte par
    opération, toujours dans le locataire du compte. Chaque requête filtre AUSSI par compte."""

    def __init__(self, dsn: str, *, migrate_now: bool = True) -> None:
        if not dsn:
            raise ValueError("PgTombstoneStore requiert un DSN Postgres")
        self.dsn = dsn
        if migrate_now:
            from pathlib import Path

            from nokker.store.conn import migrate

            migs = Path(__file__).parent.parent / "store" / "migrations"
            migrate(dsn, (migs / "107_memory_tombstones.sql").read_text(encoding="utf-8"))

    def _conn(self, tenant_id: str):
        from nokker.store.conn import connect_tenant

        return connect_tenant(self.dsn, tenant_id, autocommit=True)

    def tombstone(self, account_id: str, tenant_id: str, name: str | None, content: str | None, at: float,
                  generation: int | None = None) -> None:
        nh, ch = digest(tenant_id, "name", name), digest(tenant_id, "content", content)
        with self._conn(tenant_id) as c:
            c.execute("INSERT INTO nokker_memory_tombstones (tenant_id, account_id, name_hmac, content_hmac, general, "
                      "erased_at, generation) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                      (tenant_id, account_id, nh, ch, nh is None and ch is None, float(at), _gen(generation, at)))

    def is_tombstoned(self, account_id: str, tenant_id: str, name: str | None = None, content: str | None = None,
                      source_date: float | None = None) -> bool:
        nh, ch = digest(tenant_id, "name", name), digest(tenant_id, "content", content)
        with self._conn(tenant_id) as c:
            row = c.execute(
                "SELECT bool_or((%s::text IS NOT NULL AND name_hmac = %s) OR (%s::text IS NOT NULL AND content_hmac = %s)),"
                " max(generation) FILTER (WHERE general) FROM nokker_memory_tombstones WHERE tenant_id = %s AND account_id = %s",
                (nh, nh, ch, ch, tenant_id, account_id)).fetchone()
        if row and row[0]:
            return True
        last = row[1] if row else None
        return source_date is not None and last is not None and float(source_date) * 1e9 < int(last)

    def last_erasure(self, key: str) -> int | None:
        """Comme `MemoryTombstoneStore.last_erasure`. Un locataire (`tn_…`) : lu dans SON locataire ; un compte : dans le
        locataire courant (hors scope : rien)."""
        from nokker.tenancy.context import current_tenant_or_none

        tenant = key if key.startswith("tn_") else current_tenant_or_none()
        if not tenant:
            return None
        with self._conn(tenant) as c:
            row = c.execute("SELECT max(generation) FROM nokker_memory_tombstones WHERE tenant_id = %s "
                            "AND (account_id = %s OR (tenant_id = %s AND general))", (tenant, key, key)).fetchone()
        return int(row[0]) if row and row[0] is not None else None

    def lift(self, account_id: str, tenant_id: str, name: str | None = None, content: str | None = None) -> int:
        nh, ch = digest(tenant_id, "name", name), digest(tenant_id, "content", content)
        n = 0
        with self._conn(tenant_id) as c:
            if nh:
                n += c.execute("UPDATE nokker_memory_tombstones SET name_hmac = NULL WHERE tenant_id = %s "
                               "AND account_id = %s AND name_hmac = %s", (tenant_id, account_id, nh)).rowcount
            if ch:
                n += c.execute("UPDATE nokker_memory_tombstones SET content_hmac = NULL WHERE tenant_id = %s "
                               "AND account_id = %s AND content_hmac = %s", (tenant_id, account_id, ch)).rowcount
        return n


__all__ = ["MemoryTombstoneStore", "PgTombstoneStore", "digest", "normalize", "tenant_key"]
