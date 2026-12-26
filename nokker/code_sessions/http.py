"""Routes des sessions de code multi-utilisateur (docs/LOKKAL.md §7.28), derrière le bloc `code.enabled` :

    from nokker.code_sessions import http as code_http
    code_http.configure(CodeSessions(...))           # au démarrage, drapeau allumé seulement
    if code_http.handle(self, method, path): return  # dans le dispatcheur du serveur

`configure(None)` : `handle` rend False, le serveur répond comme avant (404).

Identité vérifiée d'un COMPTE (`us_…` : session d'appareil, y compris celle ouverte par le SSO), locataire fixé :
    GET    /v1/code/sessions                         → {sessions: [Session], limit, modes, default_mode, idle_ttl_s}
    POST   /v1/code/sessions {repo?: {url, credential?, ref?, depth?}, mode?}  → 201 Session
    GET    /v1/code/sessions/<cs_…>                  → Session
    PATCH  /v1/code/sessions/<cs_…> {mode}           → {mode, modes, effective} ; 400 bad_mode (hors `modes`) ou
           mode_above_project (plus large que le mode imposé par le dépôt ou une équipe) ; événement `session.mode`
    DELETE /v1/code/sessions/<cs_…>[?purge=1]        → {id, closed: true, purged}
    POST   /v1/code/sessions/<cs_…>/hooks/trust {sha256}   → {thread_id, root, sha256, trusted: true}
    POST   /v1/code/sessions/<cs_…>/skills/trust {sha256}  → {thread_id, root, sha256, trusted: true}  (code.project_skills)
    POST   /v1/code/sessions/<cs_…>/tools/call {name, arguments}  → 200 {content, is_error} | 202 {approval_id}
           liste blanche TOOLS_CALL (points de retour, skills en lecture, plan de travail `todo` en lecture seule,
           état et arrêt des sous-agents) ; corps 200 : `{content, is_error, reason?, reason_codes?}` ; mêmes portes
           que la boucle (`kernel.direct_call`), 409 si un tour est en cours sur le fil ; une carte se décide par
           /v1/approvals/{id}/decision
    GET    /v1/code/credentials                      → {credentials: [{name, updated_at}]}  (jamais de valeur)
    PUT    /v1/code/credentials/<nom> {value}        → {name, set: true}
    DELETE /v1/code/credentials/<nom>                → {name, deleted: true}
Erreurs : `{"error": {"code", "message"}}` ; la session d'un autre utilisateur ou d'un autre locataire n'existe pas (404).
"""
from __future__ import annotations

import re
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from nokker.code_sessions.service import CodeError, CodeSessions
from nokker.tenancy.context import tenant_scope
from nokker.tenancy.resolve import is_account

_RE_SESSION = re.compile(r"^/v1/code/sessions/([^/]+)(?:/(hooks/trust|skills/trust|tools/call))?$")
# Outils qu'un écran appelle hors tour sur SA session (§7.28) : les points de retour, les skills (lecture), l'état et
# l'arrêt des sous-agents. Jamais terminal, write_file, patch, delegate : ceux-là restent au modèle, sous ses portes.
TOOLS_CALL = frozenset({"checkpoint_list", "checkpoint_diff", "checkpoint_restore", "skill_list", "skill_view",
                        "delegate_status", "delegate_cancel", "todo"})
_RE_CRED = re.compile(r"^/v1/code/credentials/([^/]+)$")

_service: CodeSessions | None = None
_forge: Any = None  # ForgeTriggers (drapeau `code.forge_triggers`), None : routes /v1/code/forge-hooks* en 404
_RE_FORGE_EVENTS = re.compile(r"^/v1/code/forge-hooks/([^/]+)/events$")
_RE_FORGE_HOOK = re.compile(r"^/v1/code/forge-hooks/([^/]+)(?:/(sessions))?$")


def configure(service: CodeSessions | None, forge_triggers: Any = None) -> None:
    global _service, _forge
    _service = service
    _forge = forge_triggers if service is not None else None


def forge_triggers() -> Any:
    return _forge


def service() -> CodeSessions | None:
    return _service


def is_path(path: str) -> bool:
    return path in ("/v1/code/sessions", "/v1/code/credentials", "/v1/code/forge-hooks") or path.startswith(
        ("/v1/code/sessions/", "/v1/code/credentials/", "/v1/code/forge-hooks/"))


def _err(h: Any, status: int, code: str, message: str) -> None:
    h._json(status, {"error": {"code": code, "message": message}})


def handle(h: Any, method: str, path: str) -> bool:
    svc = _service
    if svc is None or not is_path(path):
        return False
    if path.startswith("/v1/code/forge-hooks"):
        if _forge is None:
            return False
        m = _RE_FORGE_EVENTS.match(path)
        if m and method == "POST":  # webhook de la forge : sans identité, la signature du hook en tient lieu
            length = int(h.headers.get("Content-Length", 0) or 0)
            raw = h.rfile.read(min(length, 2_000_000)) if length else b""
            h._json(*_forge.receive(m.group(1), h.headers, raw))
            return True
    body = h._read_json_body() if method in ("POST", "PUT", "PATCH") else {}
    body = body if isinstance(body, dict) else {}
    sender = h._resolve_identity(body)
    if sender is None:
        _err(h, 401, "unauthorized", "unauthorized")
        return True
    tid = h._tenant_for(sender)
    if tid is None:
        return True
    if not is_account(sender):
        _err(h, 403, "account_required", "sessions de code : compte requis")
        return True
    try:
        with tenant_scope(tid):
            out = _dispatch(svc, h, method, path, body, sender)
    except CodeError as e:
        _err(h, e.status, e.code, e.message)
        return True
    if out is None:
        _err(h, 404, "not_found", "not found")
    else:
        h._json(*out)
    return True


def _dispatch(svc: CodeSessions, h: Any, method: str, path: str, body: dict[str, Any], user: str
              ) -> tuple[int, Any] | None:
    if path.startswith("/v1/code/forge-hooks"):
        return _forge_dispatch(method, path, body, user)
    if path == "/v1/code/sessions":
        if method == "GET":
            return 200, svc.list(user)
        if method == "POST":
            return 201, svc.create(user, body)
        return None
    m = _RE_SESSION.match(path)
    if m:
        sid = m.group(1)
        if m.group(2) == "tools/call" and method == "POST":
            return _tool_call(svc, h, sid, body, user)
        if m.group(2) == "hooks/trust" and method == "POST":
            return 200, svc.trust_hooks(user, sid, str(body.get("sha256") or ""))
        if m.group(2) == "skills/trust" and method == "POST":
            return 200, svc.trust_skills(user, sid, str(body.get("sha256") or ""))
        if m.group(2):
            return None
        if method == "GET":
            return 200, svc.get(user, sid)
        if method == "PATCH":
            if set(body) != {"mode"}:
                raise CodeError(400, "bad_body", "PATCH : {mode} seulement")
            return 200, svc.set_mode(user, sid, body.get("mode"))
        if method == "DELETE":
            q = parse_qs(urlsplit(h.path).query)
            purge = (q.get("purge") or ["0"])[0] in ("1", "true")
            return 200, svc.close(user, sid, purge=purge)
        return None
    if path == "/v1/code/credentials":
        return (200, svc.credentials()) if method == "GET" else None
    m = _RE_CRED.match(path)
    if m:
        name = unquote(m.group(1))
        if method == "PUT":
            return 200, svc.put_credential(name, body.get("value"))
        if method == "DELETE":
            return 200, svc.delete_credential(name)
    return None


def _forge_dispatch(method: str, path: str, body: dict[str, Any], user: str) -> tuple[int, Any] | None:
    from nokker.code_sessions.forge_triggers import ForgeHookError

    try:
        if path == "/v1/code/forge-hooks":
            if method == "GET":
                return 200, _forge.list_hooks(user)
            if method == "POST":
                return 201, _forge.create_hook(user, body)
            return None
        m = _RE_FORGE_HOOK.match(path)
        if not m:
            return None
        if m.group(2) == "sessions" and method == "GET":
            return 200, _forge.list_prs(user, m.group(1))
        if not m.group(2) and method == "DELETE":
            return 200, _forge.delete_hook(user, m.group(1))
        return None
    except ForgeHookError as e:
        raise CodeError(e.status, e.code, e.message) from None


def _tool_call(svc: CodeSessions, h: Any, sid: str, body: dict[str, Any], user: str) -> tuple[int, Any]:
    s = svc._own(user, sid)
    name, arguments = str(body.get("name") or ""), body.get("arguments") or {}
    if name not in TOOLS_CALL:
        raise CodeError(403, "tool_not_allowed", f"outil non appelable directement : {name}")
    if not isinstance(arguments, dict):
        raise CodeError(400, "bad_arguments", "arguments : objet attendu")
    if name == "delegate_status" and arguments.get("wait_s"):  # le verrou du fil serait tenu pendant l'attente
        raise CodeError(400, "bad_arguments", "delegate_status hors tour : sans wait_s")
    if name == "todo" and arguments:  # lecture seule hors tour : écrire le plan reste au modèle
        raise CodeError(400, "bad_arguments", "todo hors tour : lecture seule, sans argument")
    if name == "todo":
        # LIRE le plan de travail (l'affichage de la page l'appelle) n'est ni une écriture ni une carte (QA 06.12 : une carte
        # « accept_edits_write » à chaque affichage, car la VOIX d'une session cloud n'a pas `todo` — voice_read_only —, donc l'appel
        # direct ne trouvait pas l'outil et le traitait en écriture). Lecture du plan de CETTE session, sous son propriétaire, sans porte.
        from nokker.core.ports import ToolContext
        from nokker.tools.checkpoints import direct_result_body

        out = svc.tools().call("todo", {}, ToolContext(thread_id=s.thread_id, turn_index=0, channel="api", sender=user))
        return 200, direct_result_body(name, out)
    out = h._code_tool_call(s.thread_id, name, arguments, user)
    if out is None:
        raise CodeError(409, "turn_running", "un tour est en cours sur ce fil")
    if isinstance(out, str):
        return 202, {"approval_id": out}
    from nokker.tools.checkpoints import direct_result_body

    return 200, direct_result_body(name, out)


__all__ = ["TOOLS_CALL", "configure", "handle", "is_path", "service"]
