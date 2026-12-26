"""Telegram, compte sans langue posée (`accounts.lang` NULL), client Telegram en français (`language_code: fr`) : la
personne écrit en anglais, Nina répond en anglais (prod du 06.12). `language_code` n'est qu'un REPLI (message
ambigu, fil vierge) ; le message détecté, puis la langue du fil, passent avant."""
from __future__ import annotations

import pytest

from nokker.approvals import rule_labels
from nokker.core.turn import Message, TurnInput
from tests.unit.test_loop_contract import kernel

HELLO = "Hello"
WHY = "Why u don't have outlook on your first mail list?"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("NOKKER_LANG", raising=False)
    rule_labels.set_request_lang(None, None)
    yield
    rule_labels.set_request_lang(None, None)


def _k():
    k, *_ = kernel([Message("assistant", "ok")] * 8)
    k.account_lang = lambda sender: None  # accounts.lang = NULL
    return k


def _tg(text, hint="fr"):
    return TurnInput("tg-1", text, channel="telegram", sender="us_x", lang_hint=hint)


def test_the_exact_prod_message_follows_the_text_not_the_telegram_client_language():
    k = _k()
    turn = k.run_turn(_tg(WHY))
    assert turn.lang == "en" and turn.lang_seen == "en"


def test_hello_alone_falls_back_on_the_client_hint():
    assert _k().run_turn(_tg(HELLO)).lang == "fr"  # ambigu, fil vierge : repli = indice du client


def test_hello_after_english_stays_english():
    k = _k()
    k.run_turn(_tg(WHY))
    assert k.run_turn(_tg(HELLO)).lang == "en"  # le fil connaît l'anglais : l'indice ne le fait pas rebasculer


def test_a_posed_account_language_still_wins():
    k = _k()
    k.account_lang = lambda sender: "fr"
    assert k.run_turn(_tg(WHY)).lang == "fr"
