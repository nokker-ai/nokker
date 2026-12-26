"""Routes « Premiers pas » (docs/GUIDE.md §10), derrière le drapeau `first_steps` (indépendant de `guide`) :

    GET  /v1/first-steps                 → {thread_id, steps: [{id, status, feature?, screen?, action?, confirmable?}], next, done, total}
    POST /v1/first-steps/{id}/confirm    → {id, status: "done"}      (étape confirmable seulement)
    POST /v1/first-steps/{id}/skip       → {id, status: "skipped"}

Compte `us_…` vérifié, dans son locataire. `configure(None)` (drapeau éteint, défaut) : 404 comme avant."""
from __future__ import annotations

import re
from typing import Any

PREFIX = "/v1/first-steps"
_svc: Any = None
_RE_ACTION = re.compile(r"^/v1/first-steps/([a-z_]{1,40})/(confirm|skip)$")


def configure(service: Any) -> None:
    global _svc
    _svc = service


def enabled() -> bool:
    return _svc is not None


def service() -> Any:
    return _svc


def is_first_steps_path(path: str) -> bool:
    route = path.split("?", 1)[0].rstrip("/")
    return route == PREFIX or route.startswith(PREFIX + "/")


def _err(h: Any, status: int, code: str) -> None:
    h._json(status, {"error": {"code": code, "message": code}})


def handle(h: Any, method: str, path: str, sender: str) -> None:
    from nokker.first_steps.service import StepError

    svc = _svc
    route = path.split("?", 1)[0].rstrip("/")
    try:
        if route == PREFIX:
            if method != "GET":
                _err(h, 405, "method_not_allowed")
                return
            surface = ""
            headers = getattr(h, "headers", None)
            if headers is not None:
                surface = str(headers.get("X-Nokker-Surface") or "")
            h._json(200, svc.view(sender, surface=surface))
            return
        m = _RE_ACTION.match(route)
        if m is None:
            _err(h, 404, "unknown_step" if route.startswith(PREFIX + "/") else "not_found")
            return
        if method != "POST":
            _err(h, 405, "method_not_allowed")
            return
        step_id, action = m.groups()
        h._json(200, svc.confirm(sender, step_id) if action == "confirm" else svc.skip(sender, step_id))
    except StepError as e:
        _err(h, e.status, e.code)


__all__ = ["PREFIX", "configure", "enabled", "handle", "is_first_steps_path", "service"]
