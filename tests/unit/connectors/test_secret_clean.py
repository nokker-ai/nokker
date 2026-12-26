"""Mot de passe d'application collé depuis la page du fournisseur (Google l'affiche en 4 groupes séparés par des espaces
INSÉCABLES) : le noyau le nettoie avant l'essai ; un secret qui reste non ASCII est un refus d'identifiants (422), jamais un
« protocol_error » (424). Constat de la bêta (06.12) : POST /v1/connectors → 424 sur Gmail, aucune ligne de journal."""
from __future__ import annotations

import logging
import smtplib


from nokker.connectors import http as chttp
from nokker.connectors import mail
from nokker.connectors.errors import ConnectorError

NBSP_PW = "abcd\xa0efgh\xa0ijkl\xa0mnop"


def test_clean_secret_removes_all_whitespace_for_a_preset_and_keeps_inner_spaces_for_custom():
    assert mail.clean_secret(NBSP_PW, "gmail") == "abcdefghijklmnop"
    assert mail.clean_secret(" abcd efgh​ ijkl﻿ mnop \n", "gmail") == "abcdefghijklmnop"
    assert mail.clean_secret("pass word\xa0x", "custom") == "pass word x"  # perso : espaces internes gardés, insécable → espace
    assert mail.clean_secret("tok​en", None) == "token"


def test_a_non_ascii_secret_is_an_auth_refusal_not_a_protocol_error():
    exc = UnicodeEncodeError("ascii", "é", 0, 1, "ordinal not in range(128)")
    err = mail._auth_or_protocol(exc, "sécret")
    assert err.code == "auth_failed" and chttp.STATUS[err.code] == 422
    assert "sécret" not in err.message


def test_smtp_disconnect_during_login_is_not_reported_as_a_protocol_error():
    err = mail._auth_or_protocol(smtplib.SMTPServerDisconnected("Connection unexpectedly closed"), "x")
    assert err.code in ("unreachable", "auth_failed")  # jamais protocol_error


def test_http_logs_the_exact_reason_of_a_third_party_failure(caplog):
    caplog.set_level(logging.INFO)
    chttp.log_connector_error("POST", ConnectorError("tls_failed", "TLS refusé par imap.gmail.com (SSLCertVerificationError)"))
    assert any("tls_failed" in r.getMessage() and "imap.gmail.com" in r.getMessage() for r in caplog.records)
    caplog.clear()
    chttp.log_connector_error("POST", ConnectorError("auth_failed", "identifiants refusés"))
    assert caplog.records == []  # un mot de passe faux est attendu : pas de bruit
