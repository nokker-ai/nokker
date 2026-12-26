"""Textes du lot quota gelés par HPC : empreintes, et les promesses qu'ils font (nombres justes ; un programme refusé ne touche jamais
au compteur de la personne ; la notice 80 % une fois par fenêtre)."""
from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime

import pytest

from nokker.tenancy.context import tenant_scope
from nokker.tenancy.limits import MemoryUsage, TenantLimits
from nokker.tenancy.quota_texts import NON_PERSON_SHARE, NOTICE_USAGE

T = "tn_aaaaaaaaaaaa"


def fp(o) -> str:
    return hashlib.sha256(json.dumps(o, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def test_frozen_fingerprints():
    assert fp(NOTICE_USAGE) == "f22766eeed4021f2ff76652690684c624b66eccad0af292c7d8a6a945bf568ab"
    assert fp(NON_PERSON_SHARE) == "c7b256825ff6c32d048153ed3e019aebdb05448129f9bccf15e71484da7d0924"
    assert fp(NOTICE_USAGE["day"]["mixed"]) == "3f19998a9f9cc8a7f056c2158433a1b4a88fc2a8c749a73a4368239bdd5ff295"
    for window in NOTICE_USAGE.values():
        for mix in window.values():
            assert set(mix) == {"fr", "en", "de", "it"}


def rig(**kw):
    now = [datetime(2026, 10, 28, 9, 0, tzinfo=UTC)]
    return TenantLimits(counter=MemoryUsage(), clock=lambda: now[0], **kw)


def test_notice_80_once_per_window_with_a_correct_breakdown():
    limits = rig(mode="soft", turns_per_day=10, turns_per_week=1000, hard_turns_per_day=100, non_person_share=None)
    with tenant_scope(T):
        seen = []
        for origin in ("person",) * 4 + ("headless", "headless", "background", "person", "person"):
            assert limits.check_turn("us_a", origin=origin) is None
            seen.append(limits.usage_notice("us_a", "fr"))
        assert [n is not None for n in seen] == [False] * 7 + [True, False]  # 8e tour = 80 % de 10, une seule fois
        n = seen[7]
        assert "8 de tes 10 messages du jour" in n and "5 par toi, 2 par des programmes, 1 par des tâches de fond" in n
        assert "(heure suisse)" in n and "Le compteur repart à" in n


def test_solo_variant_when_nothing_automated_and_other_languages():
    limits = rig(mode="soft", turns_per_day=5, turns_per_week=1000, hard_turns_per_day=100)
    with tenant_scope(T):
        for _ in range(3):
            limits.check_turn("us_a")
        assert limits.usage_notice("us_a", "fr") is None
        limits.check_turn("us_a")  # 4/5 = 80 %
        out = limits.usage_notice("us_a", "de")
    assert "4 deiner 5 Nachrichten für heute verbraucht, alle von dir" in out


def test_a_wrong_count_is_never_shown():
    limits = rig(mode="soft", turns_per_day=5, turns_per_week=1000, hard_turns_per_day=100)
    with tenant_scope(T):
        for _ in range(4):
            limits.check_turn("us_a")
        day = limits._keys()[0][0].date()
        limits.counter.add(T, "us_a#hl", day, "turns", 9)  # répartition incohérente (programmes > total)
        assert limits.usage_notice("us_a", "fr") is None


def test_refused_program_never_consumes_a_message_of_the_person():
    limits = rig(mode="soft", turns_per_day=100, turns_per_week=1000, hard_turns_per_day=10, non_person_share=0.2)
    with tenant_scope(T):
        day = limits._keys()[0][0].date()
        for _ in range(2):
            assert limits.check_turn("us_a", origin="headless") is None
        before = [limits.counter.read(T, k, day, "turns") for k in ("us_a", "us_a#np", "us_a#hl", "us_a#bg")]
        for _ in range(5):
            refused = limits.check_turn("us_a", origin="headless")
            assert refused.rule == "limits:non_person_share"
        after = [limits.counter.read(T, k, day, "turns") for k in ("us_a", "us_a#np", "us_a#hl", "us_a#bg")]
        assert before == after == [2, 2, 2, 0]
        text = limits.reply(refused, "fr")
    assert text.startswith("Limite des programmes atteinte : 2 échanges automatisés par jour") and "pas à la personne" in text


@pytest.mark.parametrize("lang,start", [("en", "Program limit reached"), ("de", "Programmlimit erreicht"), ("it", "Limite dei programmi")])
def test_refusal_in_every_language(lang, start):
    limits = rig(mode="soft", hard_turns_per_day=10, non_person_share=0.1)
    with tenant_scope(T):
        limits.check_turn("us_a", origin="headless")
        assert limits.reply(limits.check_turn("us_a", origin="headless"), lang).startswith(start)


def test_the_kernel_adds_the_80_notice_for_a_person_only(tmp_path):
    from nokker.core.ports import Completion
    from nokker.core.turn import Message, Tier, TurnInput, Usage
    from tests.unit.bubbles.test_kernel_bubbles import _setup

    class Ok:
        def complete(self, messages, tools, *, reasoning, session_key, max_tokens=2048):
            return Completion(message=Message("assistant", content="ok"), usage=Usage(prompt=1, completion=1), model="m", latency_s=0)

    hub, k, _, _, _ = _setup(tmp_path, search=False)
    k.providers[Tier.SHIP] = Ok()
    k.limits = rig(mode="soft", turns_per_day=4, turns_per_week=1000, hard_turns_per_day=100)
    t = hub.create_thread("Infra", "alice")
    with tenant_scope(T):
        replies = [k.run_turn(TurnInput(t.id, f"m{i}", sender="alice")).reply for i in range(4)]
        program = k.run_turn(TurnInput(t.id, "banc", sender="alice", origin="headless")).reply
    assert replies[:3] == ["ok"] * 3 and "Tu as utilisé 4 de tes 4 messages du jour, tous par toi." in replies[3]
    assert "Tu as utilisé" not in program  # un programme ne reçoit jamais la notice faite pour la personne


def test_override_applies_to_one_account_only_and_is_validated():
    limits = rig(mode="soft", hard_turns_per_day=3, turns_per_day=None, turns_per_week=None,
                 overrides={"us_vip": {"hard_turns_per_day": 6}})
    with tenant_scope(T):
        assert [limits.check_turn("us_a") is None for _ in range(4)] == [True, True, True, False]
        assert [limits.check_turn("us_vip") is None for _ in range(7)] == [True] * 6 + [False]
        assert limits.snapshot("us_vip")["day"]["cap"] == 6 and limits.snapshot("us_a")["day"]["cap"] == 3
    for bad in ({"a": {"nope": 1}}, {"a": {"hard_turns_per_day": 0}}, {"a": {}}, {"a": {"deep_per_day": True}}, ["a"]):
        with pytest.raises(ValueError):
            TenantLimits.from_config({"overrides": bad})
    assert TenantLimits.from_config({"overrides": {"a": {"hard_turns_per_day": 9}}}).overrides == {"a": {"hard_turns_per_day": 9}}


def test_override_is_logged_without_the_account_id(caplog):
    import logging
    with caplog.at_level(logging.INFO, logger="nokker.tenancy.limits"):
        TenantLimits.from_config({"overrides": {"us_secret_account": {"hard_turns_per_day": 9}}})
    assert "1 compte" in caplog.text and "us_secret_account" not in caplog.text


def test_the_person_keeps_priority_at_the_hard_cap():
    """Les programmes sont coupés à leur part AVANT que la personne atteigne le plafond ; la personne, elle, va jusqu'au bout, puis son
    refus porte l'heure exacte de reprise."""
    limits = rig(mode="soft", hard_turns_per_day=10, turns_per_day=None, turns_per_week=None, non_person_share=0.3)
    with tenant_scope(T):
        programs = [limits.check_turn("us_a", origin="headless") for _ in range(6)]
        assert [p is None for p in programs] == [True] * 3 + [False] * 3  # coupés à 3 sur 10
        person = [limits.check_turn("us_a") for _ in range(8)]
        assert [p is None for p in person] == [True] * 7 + [False]  # 7 restants pour la personne, tous servis
        refused = person[-1]
        assert limits.resets_at(refused) == datetime(2026, 10, 28, 12, 0, tzinfo=UTC)  # heure exacte (fin de la fenêtre du jour)
        assert "13:00" in limits.reply(refused, "fr") or "14:00" in limits.reply(refused, "fr")
