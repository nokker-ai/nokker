"""Le numéro de carte, dans les DEUX sens : les numéros de test officiels des réseaux (jamais une vraie carte), avec et sans espaces, tirets et points, sont arrêtés ;
ce qui n'en est pas un (horodatage de message, millisecondes, colis, identifiant de 16 chiffres hors réseau) passe. Saisie de navigateur : refus sec ; tout autre outil d'un
serveur connecté : carte FORTE posée avant le mode et avant toute règle `allow`, qui ne montre que les 4 derniers chiffres (ni carte, ni texte au modèle, ni journal)."""
from __future__ import annotations

import logging

import pytest

from nokker.api.server import approval_to_json
from nokker.core.ports import Approval, ToolSpec
from nokker.core.turn import Decision, Effect, InputCheck, ToolCall, Turn
from nokker.payments.detect import looks_like_pan
from nokker.qa.invariants import DeterministicInvariants
from nokker.qa.permissions import LocalPermissions, Mode, PermissionGates, Rule
from nokker.tenancy.context import tenant_scope

TEST_NUMBERS = ["4242424242424242", "4111111111111111", "4000056655665556", "5555555555554444", "5105105105105100", "2223003122003222", "378282246310005",
                "371449635398431", "30569309025904", "6011111111111117", "3530111333300000", "6200000000000005", "5019717010103742", "6759649826438453"]
NOT_CARDS = ["1735350000.123456", "1735350000123", "1735350000123456", "99.00.123456.12345678", "9900123456123456", "1234567890123456",
             "+41 79 123 45 67", "CH93 0076 2011 6238 5295 7", "756.1234.5678.97", "ORD-2026-000123456", "00340434161094032956"]


def _spaced(n, sep):
    if len(n) == 15:
        cuts = (0, 4, 10, 15)
    elif len(n) == 14:
        cuts = (0, 4, 10, 14)
    else:
        cuts = tuple(range(0, len(n), 4)) + (len(n),)
    return sep.join(n[a:b] for a, b in zip(cuts, cuts[1:]))


@pytest.mark.parametrize("n", TEST_NUMBERS)
def test_official_test_numbers_are_stopped_plain_or_with_spaces_dashes_dots(n):
    assert looks_like_pan(n) and looks_like_pan(_spaced(n, " ")) and looks_like_pan(_spaced(n, "-")) and looks_like_pan(_spaced(n, "."))


@pytest.mark.parametrize("text", NOT_CARDS)
def test_slack_timestamps_milliseconds_parcels_and_other_identifiers_pass(text):
    assert not looks_like_pan(text)


class _Inner:
    def __init__(self):
        self.invariants = DeterministicInvariants()

    def action(self, call, spec, turn):
        return []


def _verdicts(name, source, args, mode=Mode.AUTO, allow=True):
    rules = [Rule.parse(name)] if allow else []
    gates = PermissionGates(inner=_Inner(), permissions=LocalPermissions(mode=mode, allow=rules))
    spec = ToolSpec(name=name, description="d", parameters={}, effect=Effect.WRITE, source=source)
    turn = Turn(thread_id="tn_a:t1", index=0, input=InputCheck(text="x"), channel="api")
    with tenant_scope("tn_a"):
        return gates.action(ToolCall(id="c", name=name, arguments=args), spec, turn)


@pytest.mark.parametrize("n", TEST_NUMBERS[:6])
@pytest.mark.parametrize("mode", [Mode.DEFAULT, Mode.AUTO])
@pytest.mark.parametrize("allow", [False, True])
def test_another_tool_gets_a_strong_card_before_the_mode_and_any_allow_rule(n, mode, allow):
    v = _verdicts("slack_send_message", "mcp:slack", {"channel": "C1", "text": f"voici {_spaced(n, ' ')}"}, mode, allow)
    cards = [x for x in v if x.rule == "payments:card_field" and x.decision is Decision.HITL]
    assert cards and cards[0].decision is Decision.HITL and cards[0].strength == "strong"
    assert not any(x.decision is Decision.ALLOW for x in v) and not any(x.decision is Decision.DENY for x in v)  # pas un refus : la personne peut accepter


@pytest.mark.parametrize("text", NOT_CARDS)
def test_a_message_tool_carrying_a_non_card_identifier_gets_no_card_of_this_kind(text):
    v = _verdicts("slack_send_message", "mcp:slack", {"channel": "C1", "thread_ts": text, "text": "bonjour"})
    assert not any(x.rule in ("payments:card_field", "payments:card_field") for x in v)


@pytest.mark.parametrize("n", TEST_NUMBERS[:5])
def test_a_browser_typing_gesture_is_refused_outright_with_the_clear_sentence(n):
    from nokker.core import model_texts as mt

    for name in ("browser_type", "mcp__serveur__browser_fill"):
        v = _verdicts(name, "mcp:browser", {"ref": "e1", "element": "Recherche", "text": _spaced(n, " "), "value": _spaced(n, " ")}, Mode.AUTO, True)
        deny = [x for x in v if x.decision is Decision.DENY and x.rule == "payments:card_field"]
        assert deny and deny[0].reason == mt.pick(mt.CARD_LIKE_REFUSED)


def test_only_the_last_four_digits_appear_on_the_card_in_the_model_text_the_api_and_the_logs(caplog):
    n = "4242 4242 4242 4242"
    with caplog.at_level(logging.DEBUG):
        v = _verdicts("slack_send_message", "mcp:slack", {"channel": "C1", "text": n})
    card = [x for x in v if x.rule == "payments:card_field" and x.decision is Decision.HITL][0]
    assert "4242" in card.reason and "4242 4242 4242 4242" not in card.reason and "4242424242424242" not in card.reason
    assert "slack_send_message" in card.reason and "slack" in card.reason
    import time

    now = time.time()
    a = Approval(id="a1", thread_id="th", turn_index=0, channel="api", tool_name="slack_send_message", arguments={"channel": "C1", "text": n},
                 args_sha256="x", strength="strong", rule=card.rule, reason=card.reason, advice=None, status="pending", created_at=now, expires_at=now + 60)
    blob = str(approval_to_json(a)) + "\n".join(r.getMessage() for r in caplog.records)
    assert "4242 4242 4242 4242" not in blob and "4242424242424242" not in blob and "4242-4242" not in blob


@pytest.mark.parametrize("prefix", ["voici ", "numéro ", "ma carte : ", "ici: ", "no ", "Visa "])
def test_a_card_number_after_ordinary_words_is_still_stopped(prefix):
    assert looks_like_pan(prefix + "4242 4242 4242 4242")


@pytest.mark.parametrize("iban", ["CH93 0076 2011 6238 5295 7", "CH56 0483 5012 3456 7800 9", "DE89 3704 0044 0532 0130 00", "FR14 2004 1010 0505 0001 3M02 606",
                                  "GB29 NWBK 6016 1331 9268 19", "IT60 X054 2811 1010 0000 0123 456"])
def test_european_and_swiss_ibans_are_not_cards(iban):
    assert not looks_like_pan(iban)


@pytest.mark.parametrize("n", TEST_NUMBERS)
@pytest.mark.parametrize("sep", [" ", "-", ".", "\u00a0"])
def test_the_person_message_masks_what_the_refusal_stops_one_recognition_for_both(n, sep):
    from nokker.payments.cardmask import mask_pans

    masked = mask_pans(f"ma carte {_spaced(n, sep)} merci")
    assert not any(c.isdigit() for c in masked.split("merci")[0].replace("ma carte", ""))


@pytest.mark.parametrize("text", NOT_CARDS)
def test_a_pasted_slack_timestamp_or_parcel_number_is_no_longer_masked(text):
    from nokker.payments.cardmask import mask_pans

    assert mask_pans(f"voir {text} ok") == f"voir {text} ok"


@pytest.mark.parametrize("prefix", ["voici ", "carte ", "Visa ", "no ", "XX", "ID"])
def test_one_word_or_two_letters_before_a_test_number_never_hide_it(prefix):
    assert looks_like_pan(prefix + "4111 1111 1111 1111") and looks_like_pan(prefix + "4242424242424242")


@pytest.mark.parametrize("iban", ["CH93 0076 2011 6238 5295 7", "CH9300762011623852957", "DE89 3704 0044 0532 0130 00", "GB29 NWBK 6016 1331 9268 19",
                                  "FR14 2004 1010 0505 0001 3M02 606", "CH56 0483 5012 3456 7800 9"])
def test_a_real_iban_is_set_aside_and_masking_leaves_it_alone(iban):
    from nokker.payments.cardmask import mask_pans

    assert not looks_like_pan(f"mon IBAN {iban}")
    assert mask_pans(f"mon IBAN {iban}") == f"mon IBAN {iban}"



@pytest.mark.parametrize("iban", ["CH93 0076 2011 6238 5295 7", "DE89 3704 0044 0532 0130 00"])
def test_an_iban_typed_in_a_page_is_refused_with_the_typing_sentence_not_the_url_one(iban):
    from nokker.core import model_texts as mt

    for name in ("browser_type", "mcp__serveur__browser_fill"):
        v = _verdicts(name, "mcp:browser", {"ref": "e1", "element": "Recherche", "text": iban, "value": iban})
        deny = [x for x in v if x.decision is Decision.DENY and x.rule == "permissions:browser_secret"]
        assert deny and deny[0].reason == mt.pick(mt.BROWSER_TYPED_SECRET_REFUSED), [(x.rule, x.reason) for x in v]
        assert "URL" not in deny[0].reason


def test_an_address_carrying_a_secret_keeps_the_address_sentence():
    v = _verdicts("browser_navigate", "mcp:browser", {"url": "https://a.example/?k=sk-ant-api03-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"})
    deny = [x for x in v if x.rule == "permissions:browser_secret"]
    assert deny and "URL" in deny[0].reason


IBANS = ["CH93 0076 2011 6238 5295 7", "CH9300762011623852957", "CH05 6503 8501 5046 0403 0", "DE89 3704 0044 0532 0130 00", "FR14 2004 1010 0505 0001 3M02 606",
         "IT60 X054 2811 1010 0000 0123 456", "GB29 NWBK 6016 1331 9268 19", "DE89370400440532013000"]


@pytest.mark.parametrize("iban", IBANS)
@pytest.mark.parametrize("frame", ["{}", "mon IBAN {} merci", "{} merci", "voici {}", "IBAN: {}.", "x {}\nsuite"])
def test_an_iban_alone_or_in_a_sentence_is_set_aside_and_left_intact(iban, frame):
    from nokker.payments.cardmask import mask_pans

    text = frame.format(iban)
    assert not looks_like_pan(text)
    assert mask_pans(text) == text


def test_a_card_number_glued_right_after_a_valid_iban_is_still_recognised():
    assert looks_like_pan("CH93 0076 2011 6238 5295 7 4242 4242 4242 4242")
    assert looks_like_pan("CH9300762011623852957 4242424242424242")


def test_the_word_after_an_iban_is_never_swallowed_into_it():
    from nokker.payments.detect import inside_valid_iban

    t = "CH05 6503 8501 5046 0403 0 merci"
    assert inside_valid_iban(t, 2, t.index(" merci"))
    t2 = "CH93 0076 2011 6238 5295 7x"
    assert not inside_valid_iban(t2, 2, 26)  # un caractère collé après l'IBAN : pas un IBAN de la bonne longueur


def test_false_positive_rate_of_ibans_in_a_sentence_is_zero():
    import random

    rnd = random.Random(7)
    bad = 0
    for _ in range(4000):
        cc, ln = rnd.choice([("CH", 21), ("DE", 22), ("FR", 27), ("IT", 27)])
        body = "".join(rnd.choice("0123456789") for _ in range(ln - 4))
        raw = cc + "00" + body
        # clé mod 97 juste
        num = "".join(str(int(c, 36)) for c in raw[4:] + raw[:4])
        key = 98 - int(num) % 97
        iban = f"{cc}{key:02d}{body}"
        spaced = " ".join(iban[i:i + 4] for i in range(0, len(iban), 4))
        if looks_like_pan(f"mon iban {spaced} merci") or looks_like_pan(f"{spaced} merci"):
            bad += 1
    assert bad == 0


HAND_WRITTEN_CASES = ["4111 1111 1111 1111 12/28", "4111 1111 1111 1111 123", "facture 28 4111 1111 1111 1111", "3782 822463 10005 12/28", "carte 4111-1111-1111-1111 exp 1228",
                "numéro 5555 5555 5555 4444 cvc 123 merci"]


@pytest.mark.parametrize("text", HAND_WRITTEN_CASES)
def test_a_card_written_with_its_date_or_a_neighbouring_number_is_recognised_and_masked(text):
    from nokker.payments.cardmask import mask_card_text

    assert looks_like_pan(text)
    masked = mask_card_text(text)
    assert masked != text and "4111 1111" not in masked and "5555 5555" not in masked and "822463" not in masked


@pytest.mark.parametrize("text", HAND_WRITTEN_CASES[:3])
def test_the_three_paths_stop_the_card_with_its_date(text):
    from nokker.core import model_texts as mt

    v = _verdicts("browser_type", "mcp:browser", {"ref": "e1", "element": "Recherche", "text": text})
    assert any(x.decision is Decision.DENY and x.rule == "payments:card_field" and x.reason == mt.pick(mt.CARD_LIKE_REFUSED) for x in v)
    v2 = _verdicts("slack_send_message", "mcp:slack", {"channel": "C1", "text": text})
    assert any(x.rule == "payments:card_field" and x.decision is Decision.HITL and x.strength == "strong" for x in v2)


def test_false_positives_of_group_shapes_stay_rare_and_slack_stamps_stay_intact():
    import random

    rnd = random.Random(11)
    hits = sum(looks_like_pan(" ".join(str(rnd.randint(1000, 9999)) for _ in range(8))) for _ in range(40000))
    assert hits / 40000 < 0.2  # huit montants de 4 chiffres à la suite : rare et sans danger (mesuré ~16 %)
    stamps = sum(looks_like_pan(f"{rnd.randint(1735000000, 1736000000)}.{rnd.randint(100000, 999999)}") for _ in range(20000))
    assert stamps == 0


@pytest.mark.parametrize("text,last4", [("4111 1111 1111 1111 12/28", "1111"), ("4111 1111 1111 1111 123", "1111"), ("3782 822463 10005 12/28", "0005"),
                                        ("facture 28 4111 1111 1111 1111", "1111"), ("5555 5555 5555 4444 cvc 123", "4444"), ("4242 4242 4242 4242", "4242")])
def test_the_last_four_shown_are_those_of_the_recognised_card_not_of_the_date_or_code(text, last4):
    from nokker.qa.invariants import pan_last4

    assert pan_last4({"text": text}) == last4


def _iban_with_length(country: str, length: int) -> str:
    body = "1234567890123456789012345678901234"[: length - 4]
    raw = country + "00" + body
    key = 98 - int("".join(str(int(c, 36)) for c in raw[4:] + raw[:4])) % 97
    return f"{country}{key:02d}{body}"


def test_a_mod97_valid_run_of_a_non_standard_length_is_not_an_iban():
    from nokker.payments.detect import inside_valid_iban

    for country, length in (("CH", 24), ("DE", 24), ("FR", 20), ("CH", 21), ("DE", 22)):
        iban = _iban_with_length(country, length)
        t = f"mon iban {iban} merci"
        expected = (country, length) in (("CH", 21), ("DE", 22))
        assert inside_valid_iban(t, t.index(iban) + 4, t.index(iban) + len(iban)) is expected, (country, length)


GLUED = [("4111111111111111 12/28", "1111"), ("4111111111111111 123", "1111"), ("378282246310005 12/28", "0005"), ("5555555555554444-01-27", "4444")]


@pytest.mark.parametrize("text,last4", GLUED)
def test_a_glued_number_followed_by_its_date_is_stopped_in_the_three_paths(text, last4):
    from nokker.core import model_texts as mt
    from nokker.payments.cardmask import mask_card_text
    from nokker.qa.invariants import pan_last4

    assert looks_like_pan(text) and pan_last4({"t": text}) == last4
    masked = mask_card_text(text)
    assert masked != text and "41111111" not in masked and "55555555" not in masked and "3782822" not in masked
    v = _verdicts("browser_type", "mcp:browser", {"ref": "e1", "element": "Recherche", "text": text})
    assert any(x.decision is Decision.DENY and x.reason == mt.pick(mt.CARD_LIKE_REFUSED) for x in v)
    v2 = _verdicts("slack_send_message", "mcp:slack", {"channel": "C1", "text": text})
    assert any(x.rule == "payments:card_field" and x.decision is Decision.HITL for x in v2)


def test_long_texts_are_judged_in_linear_time():
    import random
    import time

    from nokker.payments.cardmask import mask_card_text

    rnd = random.Random(5)

    def table(size):
        return " ".join(str(rnd.randint(1000, 9999)) for _ in range(size // 5))

    def best(text, fn):
        t = []
        for _ in range(3):
            t0 = time.perf_counter()
            fn(text)
            t.append(time.perf_counter() - t0)
        return min(t)

    half, full = table(50_000), table(100_000)
    for fn in (mask_card_text, looks_like_pan):
        t_half, t_full = best(half, fn), best(full, fn)
        assert t_full < max(3 * t_half, 0.05), (fn.__name__, t_half, t_full)
        assert t_full < 5.0
