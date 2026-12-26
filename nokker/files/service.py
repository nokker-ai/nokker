"""Service des fichiers à télécharger (docs/FILE-OFFER.md) : validation (liste fermée de types, 2 Mo), assainissement du nom, quota, durée de vie
30 jours, lien signé court, propriétaire seulement. Le contenu ne quitte jamais le locataire du compte."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import threading
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

MAX_BYTES = 2 * 1024 * 1024
MAX_FILES = 50
MAX_TOTAL = 20 * 1024 * 1024
TTL_S = 30 * 86400.0
LINK_TTL_S = 120.0
# Liste FERMÉE : type → (Content-Type servi, extension). Jamais text/html, svg, xhtml : un fichier ne s'exécute jamais dans le navigateur.
TYPES: dict[str, tuple[str, str]] = {"md": ("text/markdown", ".md"), "txt": ("text/plain", ".txt"), "csv": ("text/csv", ".csv"),
                                      "json": ("application/json", ".json")}
_EXT_TYPE = {ext: t for t, (_m, ext) in TYPES.items()}
_BAD_NAME_CHARS = re.compile(r'[\x00-\x1f\x7f"\\/:*?<>|]')
_ID_RE = re.compile(r"^fl_[0-9a-f]{16}$")


class FileError(Exception):
    def __init__(self, status: int, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.status, self.code, self.message = status, code, message or code


@dataclass
class FileRow:
    id: str
    account_id: str
    thread_id: str
    name: str
    media_type: str
    size: int
    sha256: str
    created_at: float
    expires_at: float

    def public(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "type": _type_of(self.media_type), "media_type": self.media_type, "size": self.size,
                "created_at": self.created_at, "expires_at": self.expires_at}


def _type_of(media_type: str) -> str:
    for t, (m, _e) in TYPES.items():
        if m == media_type:
            return t
    return ""


def is_file_id(value: str) -> bool:
    return bool(_ID_RE.match(value or ""))


def clean_name(name: str, type_: str) -> str:
    """Nom de fichier ASSAINI : une ligne, sans séparateur de chemin ni caractère de contrôle, ≤ 80 caractères, extension = celle du TYPE (un `.html`
    demandé en `md` devient `….md`). Jamais vide."""
    ext = TYPES[type_][1]
    text = unicodedata.normalize("NFC", str(name or ""))
    text = text.replace("\\", "/").rsplit("/", 1)[-1]  # le dernier composant seulement
    text = _BAD_NAME_CHARS.sub("", text)
    text = " ".join(text.split()).lstrip(". ")
    stem, dot, tail = text.rpartition(".")
    if dot and ("." + tail.lower()) in _EXT_TYPE or (dot and len(tail) <= 5 and tail.isalnum()):
        text = stem  # une extension déjà là (la bonne ou non) est remplacée par celle du type
    text = text.rstrip(". ")[: 80 - len(ext)] or "fichier"
    return text + ext


class MemoryFileStore:
    def __init__(self) -> None:
        self._rows: dict[str, tuple[FileRow, bytes]] = {}
        self._lock = threading.Lock()

    def put(self, row: FileRow, content: bytes) -> None:
        with self._lock:
            self._rows[row.id] = (row, content)

    def get(self, file_id: str) -> tuple[FileRow, bytes] | None:
        with self._lock:
            return self._rows.get(file_id)

    def list(self, account_id: str) -> list[FileRow]:
        with self._lock:
            return sorted((r for r, _ in self._rows.values() if r.account_id == account_id), key=lambda r: -r.created_at)

    def delete(self, file_id: str) -> bool:
        with self._lock:
            return self._rows.pop(file_id, None) is not None

    def delete_expired(self, now: float) -> int:
        with self._lock:
            gone = [k for k, (r, _) in self._rows.items() if r.expires_at <= now]
            for k in gone:
                del self._rows[k]
            return len(gone)

    def stats(self, account_id: str, now: float) -> tuple[int, int]:
        with self._lock:
            live = [r for r, _ in self._rows.values() if r.account_id == account_id and r.expires_at > now]
        return len(live), sum(r.size for r in live)


class PgFileStore:
    """Table `nokker_offered_files` (migration 102), RLS forcée par locataire : la connexion porte le locataire courant."""

    _COLS = "id, account_id, thread_id, name, media_type, size, sha256, created_at, expires_at"

    def __init__(self, dsn: str) -> None:
        self.dsn = dsn

    def _conn(self):
        from nokker.store.conn import connect

        return connect(self.dsn)

    @staticmethod
    def _row(r: Any) -> FileRow:
        return FileRow(id=r[0], account_id=r[1], thread_id=r[2], name=r[3], media_type=r[4], size=int(r[5]), sha256=r[6],
                       created_at=float(r[7]), expires_at=float(r[8]))

    def put(self, row: FileRow, content: bytes) -> None:
        with self._conn() as conn:
            conn.execute(f"INSERT INTO nokker_offered_files ({self._COLS}, content) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                         (row.id, row.account_id, row.thread_id, row.name, row.media_type, row.size, row.sha256, row.created_at,
                          row.expires_at, content))

    def get(self, file_id: str) -> tuple[FileRow, bytes] | None:
        with self._conn() as conn:
            r = conn.execute(f"SELECT {self._COLS}, content FROM nokker_offered_files WHERE id = %s", (file_id,)).fetchone()
        return (self._row(r), bytes(r[9])) if r else None

    def list(self, account_id: str) -> list[FileRow]:
        with self._conn() as conn:
            rows = conn.execute(f"SELECT {self._COLS} FROM nokker_offered_files WHERE account_id = %s ORDER BY created_at DESC",
                                (account_id,)).fetchall()
        return [self._row(r) for r in rows]

    def delete(self, file_id: str) -> bool:
        with self._conn() as conn:
            return conn.execute("DELETE FROM nokker_offered_files WHERE id = %s", (file_id,)).rowcount > 0

    def delete_expired(self, now: float) -> int:
        with self._conn() as conn:
            return conn.execute("DELETE FROM nokker_offered_files WHERE expires_at <= %s", (now,)).rowcount

    def stats(self, account_id: str, now: float) -> tuple[int, int]:
        with self._conn() as conn:
            r = conn.execute("SELECT count(*), coalesce(sum(size), 0) FROM nokker_offered_files WHERE account_id = %s AND expires_at > %s",
                             (account_id, now)).fetchone()
        return int(r[0]), int(r[1])


@dataclass
class Files:
    store: Any
    link_key: bytes | None = None  # NOKKER_FILE_LINK_KEY : sans elle, la route /link répond 503 (le reste fonctionne)
    scrub: Callable[[str], str] | None = None
    tenant_of: Callable[[str], str | None] | None = None  # compte → locataire (lien signé : aucune session, le jeton nomme le compte)
    clock: Callable[[], float] = time.time
    bubbles: bool = False  # drapeau `files.bubbles` : la bulle `file` n'est émise que lorsque front la sait afficher
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    # ── écriture ──
    def offer(self, account_id: str, thread_id: str, name: str, type_: str, content: str | bytes) -> FileRow:
        if not (account_id or "").startswith("us_"):
            raise FileError(403, "account_required", "un fichier à télécharger est réservé à un compte")
        t = str(type_ or "").strip().lower()
        if t not in TYPES:
            raise FileError(400, "type_not_allowed", f"type de fichier non autorisé : {t or '?'} (md, txt, csv, json)")
        data = content.encode("utf-8") if isinstance(content, str) else bytes(content)
        if isinstance(content, str) and self.scrub is not None:
            data = self.scrub(content).encode("utf-8")  # valeurs du coffre masquées avant tout stockage
        if len(data) > MAX_BYTES:
            raise FileError(413, "too_large", f"fichier trop gros : {len(data)} octets (2 Mo au plus)")
        if not data:
            raise FileError(400, "empty", "contenu vide")
        if t == "json":
            try:
                json.loads(data.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                raise FileError(400, "invalid_json", "le contenu n'est pas un JSON valide") from None
        else:
            try:
                data.decode("utf-8")
            except UnicodeDecodeError:
                raise FileError(400, "not_text", "le contenu n'est pas du texte UTF-8") from None
        now = float(self.clock())
        with self._lock:  # quota relu et fichier écrit sous le même verrou : deux offres concurrentes ne dépassent pas
            count, total = self.store.stats(account_id, now)
            if count >= MAX_FILES:
                raise FileError(409, "quota_files", "50 fichiers au plus : supprime d'anciens fichiers ou attends leur expiration")
            if total + len(data) > MAX_TOTAL:
                raise FileError(409, "quota_bytes", "20 Mo au plus par compte : supprime d'anciens fichiers ou attends leur expiration")
            row = FileRow(id="fl_" + secrets.token_hex(8), account_id=account_id, thread_id=thread_id or "", name=clean_name(name, t),
                          media_type=TYPES[t][0], size=len(data), sha256=hashlib.sha256(data).hexdigest(), created_at=now,
                          expires_at=now + TTL_S)
            self.store.put(row, data)
        return row

    # ── lecture (propriétaire seulement) ──
    def _own(self, account_id: str, file_id: str) -> tuple[FileRow, bytes]:
        got = self.store.get(file_id) if is_file_id(file_id) else None
        if got is None or got[0].account_id != account_id:
            raise FileError(404, "not_found", "fichier introuvable")
        if got[0].expires_at <= float(self.clock()):
            raise FileError(410, "expired", "ce fichier a expiré (30 jours)")
        return got

    def get(self, account_id: str, file_id: str) -> tuple[FileRow, bytes]:
        return self._own(account_id, file_id)

    def listing(self, account_id: str) -> list[dict[str, Any]]:
        now = float(self.clock())
        return [r.public() for r in self.store.list(account_id) if r.expires_at > now]

    def delete(self, account_id: str, file_id: str) -> None:
        self._own_row(account_id, file_id)
        self.store.delete(file_id)

    def _own_row(self, account_id: str, file_id: str) -> FileRow:
        got = self.store.get(file_id) if is_file_id(file_id) else None
        if got is None or got[0].account_id != account_id:
            raise FileError(404, "not_found", "fichier introuvable")
        return got[0]

    def sweep(self) -> int:
        return int(self.store.delete_expired(float(self.clock())))

    # ── lien signé à usage court (iOS : pas d'en-tête sur un <a download>) ──
    def link(self, account_id: str, file_id: str) -> dict[str, Any]:
        if not self.link_key:
            raise FileError(503, "link_disabled", "les liens de téléchargement ne sont pas configurés")
        self._own(account_id, file_id)
        exp = int(float(self.clock()) + LINK_TTL_S)
        who = base64.urlsafe_b64encode(account_id.encode()).decode().rstrip("=")
        sig = hmac.new(self.link_key, f"{file_id}.{who}.{exp}".encode(), hashlib.sha256).hexdigest()[:40]
        return {"path": f"/v1/files/{file_id}?t={exp}.{who}.{sig}", "expires_in": int(LINK_TTL_S)}

    def verify_link(self, file_id: str, token: str) -> str | None:
        """Compte nommé par un jeton valide POUR CE FICHIER et non échu, sinon None (jamais d'indication de la cause)."""
        if not self.link_key or not is_file_id(file_id):
            return None
        try:
            exp_s, who, sig = (token or "").split(".")
            exp = int(exp_s)
            good = hmac.new(self.link_key, f"{file_id}.{who}.{exp}".encode(), hashlib.sha256).hexdigest()[:40]
            if not hmac.compare_digest(good, sig) or exp < float(self.clock()):
                return None
            return base64.urlsafe_b64decode(who + "=" * (-len(who) % 4)).decode()
        except (ValueError, UnicodeDecodeError):
            return None


__all__ = ["FileError", "FileRow", "Files", "LINK_TTL_S", "MAX_BYTES", "MAX_FILES", "MAX_TOTAL", "MemoryFileStore", "PgFileStore", "TTL_S",
           "TYPES", "clean_name", "is_file_id"]
