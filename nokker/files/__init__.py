"""Fichiers à télécharger proposés par l'agent (docs/FILE-OFFER.md) : outil `file_offer`, stockage sous RLS, routes `/v1/files*`."""
from __future__ import annotations

from typing import Any

from nokker.files.service import FileError, FileRow, Files, MemoryFileStore, PgFileStore  # noqa: F401

_service: Files | None = None


def configure(svc: Files | None) -> None:
    global _service
    _service = svc


def service() -> Files | None:
    return _service


def enabled() -> bool:
    return _service is not None


def from_config(cfg: dict[str, Any] | None, dsn: str | None, *, clock: Any = None, scrub: Any = None, tenant_of: Any = None,
                link_key: bytes | None = None) -> Files | None:
    """Drapeau `files.enabled` (éteint par défaut) ; Postgres si un DSN est donné, sinon mémoire (tests, Lokkal)."""
    cfg = cfg or {}
    if not cfg.get("enabled"):
        return None
    store = PgFileStore(dsn) if dsn else MemoryFileStore()
    return Files(store=store, link_key=link_key, scrub=scrub, tenant_of=tenant_of, **({"clock": clock} if clock else {}))
