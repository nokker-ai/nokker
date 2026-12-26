"""Tout 503 des routes `/v1/local/sessions*` a son motif au journal (code d'erreur et cause technique), le même code et
message que dans le corps de la réponse, et jamais une valeur reçue (en-têtes d'amont, corps)."""
from __future__ import annotations

import logging

from nokker.local.api import LocalApi
from nokker.tools.code import SandboxUnavailable

SECRET = "sess" + "-valeur-a1b2"


def _api(tmp_path):
    root = tmp_path / "projets"
    (root / "app").mkdir(parents=True)
    api = LocalApi.from_config({"token_path": str(tmp_path / "tok"), "code": {"roots": [str(root)], "backend": "local"}},
                               port=8742)
    return api, str(root / "app")


def _logs(caplog):
    return [r.getMessage() for r in caplog.records if r.name == "nokker.local.api" and r.levelno >= logging.WARNING]


def test_sandbox_unavailable_at_check_logs_code_and_cause(tmp_path, monkeypatch, caplog):
    api, cwd = _api(tmp_path)

    def down():
        raise SandboxUnavailable("ConnectionRefusedError: proxy du socket injoignable")

    monkeypatch.setattr(api.code, "check", down)
    with caplog.at_level(logging.WARNING, logger="nokker.local.api"):
        st, out = api.handle("POST", "/v1/local/sessions", f"Bearer {api.token}", {"cwd": cwd})
    assert st == 503 and out["error"]["code"] == "sandbox_unavailable" and out["error"]["message"]
    logs = _logs(caplog)
    assert any("sandbox_unavailable" in m and "proxy du socket injoignable" in m for m in logs)
    assert any(m.startswith("503 POST /v1/local/sessions") and "code=sandbox_unavailable" in m
               and out["error"]["message"][:40] in m for m in logs)


def test_sandbox_unavailable_at_open_without_detail_still_logs_a_cause(tmp_path, monkeypatch, caplog):
    api, cwd = _api(tmp_path)

    def refuse(*_a, **_k):
        raise SandboxUnavailable()

    monkeypatch.setattr(api.code, "open", refuse)
    with caplog.at_level(logging.WARNING, logger="nokker.local.api"):
        st, out = api.handle("POST", "/v1/local/sessions", f"Bearer {api.token}", {"cwd": cwd})
    assert st == 503 and out["error"]["code"] == "sandbox_unavailable"
    assert any("cause=SandboxUnavailable: aucun détail" in m for m in _logs(caplog))


def test_other_503_logs_its_code_and_never_a_header_value(tmp_path, caplog):
    api, cwd = _api(tmp_path)
    api.has_gate_tier = False
    with caplog.at_level(logging.WARNING, logger="nokker.local.api"):
        st, out = api.handle("POST", "/v1/local/sessions", f"Bearer {api.token}",
                             {"cwd": cwd, "upstream_headers": {"gate_session": SECRET}})
    assert st == 503 and out["error"]["code"] == "no_gate_tier"
    logs = _logs(caplog)
    assert any("code=no_gate_tier" in m for m in logs)
    assert not any(SECRET in r.getMessage() for r in caplog.records)


def test_non_503_answers_are_not_logged_as_503(tmp_path, caplog):
    api, _ = _api(tmp_path)
    with caplog.at_level(logging.WARNING, logger="nokker.local.api"):
        st, _ = api.handle("POST", "/v1/local/sessions", f"Bearer {api.token}", {"cwd": "/nulle-part"})
    assert st == 403 and not any(m.startswith("503 ") for m in _logs(caplog))
