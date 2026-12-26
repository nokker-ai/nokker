"""Langue d'un tour venu d'une surface NON humaine (cli, acp, vscode) : `Accept-Language` n'est PAS la langue de la personne.

Constat du 22.12.2026 (capture du CLI rc.9.46) : sans `--lang`, le CLI déduit `Accept-Language` du `LANG` du système
(`en_US.UTF-8` → `en`) ; le noyau le prenait pour un choix EXPLICITE, qui l'emportait sur le compte, le message écrit en français, le
fil et `NOKKER_LANG=fr`. Désormais : surface cli/acp/vscode → `Accept-Language` ignoré ; `?lang=` (choix explicite) reste prioritaire."""
from __future__ import annotations

import pytest

from nokker.approvals.rule_labels import (
    NON_HUMAN_SURFACES,
    request_lang,
    rule_label,
    set_request_lang,
)
from tests.unit.test_escalation_lang import RULE, _EscOnSwitch
from tests.unit.test_thread_serialization import _req, _server

EN, DE, IT, FR = (rule_label(RULE, lg) for lg in ("en", "de", "it", "fr"))


@pytest.fixture(autouse=True)
def _clean():
    set_request_lang(None)
    yield
    set_request_lang(None)


# ───────────────────────────── la règle, seule ─────────────────────────────

def test_non_human_surfaces_are_cli_acp_vscode():
    assert set(NON_HUMAN_SURFACES) == {"cli", "acp", "vscode"}


@pytest.mark.parametrize("surface", ["cli", "acp", "vscode", "CLI", "  Cli  ", "VsCode"])
def test_accept_language_is_ignored_on_a_non_human_surface(surface):
    set_request_lang("en-US,en;q=0.9", "/v1/chat/completions", None, surface)
    assert request_lang() is None


@pytest.mark.parametrize("surface", ["web", "pwa", "Web", None, "", "inconnue", "pwa "])
def test_accept_language_still_counts_on_a_human_or_unknown_surface(surface):
    set_request_lang("de-CH,de;q=0.9", "/v1/chat/completions", None, surface)
    assert request_lang() == "de"


@pytest.mark.parametrize("surface", ["cli", "acp", "vscode", "web", None])
def test_explicit_query_language_always_wins(surface):
    set_request_lang("en", "/v1/chat/completions?lang=it", None, surface)
    assert request_lang() == "it"


def test_ui_header_is_not_a_turn_language_on_any_surface():
    set_request_lang(None, "/v1/chat/completions", "fr", "cli")
    assert request_lang() is None  # `X-Nokker-Lang` règle les libellés de l'interface, pas la langue du tour


# ───────────────────────────── de bout en bout (vrai serveur, vrai noyau) ─────────────────────────────

def _chat(port, token, thread, text, *, accept=None, surface=None, query=""):
    headers = {"X-Session-Id": thread}
    if accept:
        headers["Accept-Language"] = accept
    if surface:
        headers["X-Nokker-Surface"] = surface
    return _req(port, "/v1/chat/completions" + query, token=token, headers=headers, timeout=20,
                body={"messages": [{"role": "user", "content": text}]})


def _run(tmp_path, monkeypatch, *, installation="de"):
    monkeypatch.setenv("NOKKER_LANG", installation)
    httpd, port, api, kernel, _approvals, _tools, model, _ = _server(tmp_path)
    model.release.set()
    kernel.gates = _EscOnSwitch(kernel.gates)
    return httpd, port, api


def test_cli_with_a_system_locale_does_not_override_the_installation_language(tmp_path, monkeypatch):
    httpd, port, api = _run(tmp_path, monkeypatch)
    try:
        # le cas réel : CLI, LANG=en_US.UTF-8 → `Accept-Language: en` ; l'installation est en `de`
        status, body = _chat(port, api.token, "th_cl1", "ok ?", accept="en", surface="cli")
        assert status == 200 and DE in str(body) and EN not in str(body), body
    finally:
        httpd.shutdown()


@pytest.mark.parametrize("surface", ["acp", "vscode"])
def test_other_non_human_surfaces_behave_the_same(tmp_path, monkeypatch, surface):
    httpd, port, api = _run(tmp_path, monkeypatch)
    try:
        status, body = _chat(port, api.token, f"th_{surface}", "ok ?", accept="en", surface=surface)
        assert status == 200 and DE in str(body) and EN not in str(body), body
    finally:
        httpd.shutdown()


def test_web_surface_keeps_accept_language_as_the_person_choice(tmp_path, monkeypatch):
    httpd, port, api = _run(tmp_path, monkeypatch)
    try:
        status, body = _chat(port, api.token, "th_web", "ok ?", accept="en", surface="web")
        assert status == 200 and EN in str(body) and DE not in str(body), body
        status, body = _chat(port, api.token, "th_nosurf", "ok ?", accept="it")  # sans surface : comme avant
        assert status == 200 and IT in str(body), body
    finally:
        httpd.shutdown()


def test_cli_explicit_query_language_still_wins_over_the_installation(tmp_path, monkeypatch):
    httpd, port, api = _run(tmp_path, monkeypatch)
    try:
        status, body = _chat(port, api.token, "th_q", "ok ?", accept="en", surface="cli", query="?lang=it")
        assert status == 200 and IT in str(body), body
    finally:
        httpd.shutdown()


def test_cli_message_written_in_french_is_answered_in_french_whatever_the_system_locale(tmp_path, monkeypatch):
    httpd, port, api = _run(tmp_path, monkeypatch, installation="en")
    try:
        status, body = _chat(port, api.token, "th_fr", "Bonjour, peux-tu me dire où en est le déploiement de la bêta ?",
                             accept="en", surface="cli")
        assert status == 200 and FR in str(body) and EN not in str(body), body
    finally:
        httpd.shutdown()
