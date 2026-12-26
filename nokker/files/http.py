"""Routes `/v1/files*` (docs/FILE-OFFER.md §4). Session ou clé du compte (locataire fixé par `_account_route`) ; le téléchargement par lien signé
(`?t=`) ne demande AUCUNE session : le jeton, valable pour CE fichier seulement et 2 minutes, nomme le compte."""
from __future__ import annotations

import json
from typing import Any
from urllib.parse import parse_qs, quote

from nokker import files as files_mod
from nokker.files.service import FileError, FileRow, is_file_id

_RESERVED_TYPES = ("text/html", "image/svg+xml", "application/xhtml+xml")


def is_path(path: str) -> bool:
    return path == "/v1/files" or path.startswith("/v1/files/")


def enabled() -> bool:
    return files_mod.service() is not None


def _file_id(path: str) -> str:
    return path[len("/v1/files/"):] if path.startswith("/v1/files/") else ""


def _error(handler: Any, status: int, code: str, message: str = "") -> None:
    body = json.dumps({"error": {"code": code, "message": message or code}}).encode()
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(body)


def send_file(handler: Any, row: FileRow, content: bytes) -> None:
    """Réponse de téléchargement : TOUJOURS `attachment`, `nosniff`, CSP sandbox, jamais mise en cache, `Content-Type` = le type STOCKÉ de la liste fermée."""
    ctype = row.media_type
    if ctype in _RESERVED_TYPES or ctype not in ("text/markdown", "text/plain", "text/csv", "application/json"):
        ctype = "application/octet-stream"  # défense en profondeur : une ligne altérée ne sert jamais du HTML
    ascii_name = row.name.encode("ascii", "replace").decode().replace("?", "_").replace('"', "")
    handler.send_response(200)
    handler.send_header("Content-Type", f"{ctype}; charset=utf-8" if ctype.startswith("text/") or ctype == "application/json" else ctype)
    handler.send_header("Content-Length", str(len(content)))
    handler.send_header("Content-Disposition", f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(row.name, safe='')}")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("Content-Security-Policy", "sandbox; default-src 'none'")
    handler.send_header("Cache-Control", "private, no-store")
    handler.end_headers()
    handler.wfile.write(content)


def serve_link(handler: Any, path: str, query: str, tenant_scope: Any) -> bool:
    """`GET /v1/files/{id}?t=<jeton>` : sans session. `tenant_scope(account)` rend le gestionnaire de contexte du locataire du compte ; jeton invalide,
    échu, d'un autre fichier : 404 uniforme (jamais la cause)."""
    svc = files_mod.service()
    fid = _file_id(path)
    token = (parse_qs(query).get("t") or [""])[0]
    if svc is None or not token or not is_file_id(fid):
        return False
    account = svc.verify_link(fid, token)
    scope = tenant_scope(account) if account else None
    if account is None or scope is None:
        _error(handler, 404, "not_found", "fichier introuvable")
        return True
    try:
        with scope:
            row, content = svc.get(account, fid)
    except FileError as e:
        _error(handler, 404 if e.status != 410 else 410, e.code, e.message)
        return True
    send_file(handler, row, content)
    return True


def handle(handler: Any, method: str, path: str, account: Any, tenant_id: str) -> bool:
    svc = files_mod.service()
    if svc is None or not is_path(path):
        return False
    acc = account.account_id
    try:
        if path == "/v1/files" and method == "GET":
            handler._json(200, {"files": svc.listing(acc)})
            return True
        fid = _file_id(path)
        if fid.endswith("/link") and method == "POST":
            out = svc.link(acc, fid[: -len("/link")])
            handler._json(200, out)
            return True
        if method == "GET" and "/" not in fid:
            row, content = svc.get(acc, fid)
            send_file(handler, row, content)
            return True
        if method == "DELETE" and "/" not in fid:
            svc.delete(acc, fid)
            handler._json(200, {"deleted": True})
            return True
        handler._json(404, {"error": {"message": "not found"}})
    except FileError as e:
        _error(handler, e.status, e.code, e.message)
    return True


__all__ = ["enabled", "handle", "is_path", "send_file", "serve_link"]
