"""La carte d'un mail montre TOUTES les personnes qui le reçoivent (`to` et `cc`), entières et comptées, le sujet et le corps dans les détails ;
une adresse vue seulement dans une source interne n'est pas « connue » ; une liste plus longue que la face ne se décide pas depuis la Mini App
ni sur nokker.ai."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from nokker.approvals.target import FACE_MAX, card_target, decide_on_computer, full_text, target_stats

NINE = [f"personne{i}@exemple-{i}.example" for i in range(1, 10)]


def test_one_person_keeps_the_old_form():
    assert card_target("mail_send", {"to": "bob@example.org", "subject": "Devis", "body": "x"}) == "bob@example.org — Devis"


def test_nine_people_are_all_there_and_counted_on_the_face_and_in_the_details():
    args = {"to": ", ".join(NINE[:5]), "cc": "; ".join(NINE[5:]), "subject": "Point", "body": "ligne 1\nligne 2"}
    target = card_target("mail_send", args)
    assert target.startswith("9 destinataires : to: ") and " ; cc: " in target and target.endswith(" — Point")
    assert all(p in target for p in NINE) and "…" not in target
    assert target_stats("mail_send", args) == (len(target), False)
    text, _ = full_text("mail_send", args)
    assert all(p in text for p in NINE) and text.endswith("Point\nligne 1\nligne 2")


def test_a_copy_alone_makes_the_list_visible_even_for_one_person_each():
    t = card_target("mail_send", {"to": "a@example.org", "cc": "b@example.net", "subject": "S", "body": "x"})
    assert t == "2 destinataires : to: a@example.org ; cc: b@example.net — S"
    # la même personne en `to` et en `cc` : une copie existe, la liste le dit
    t = card_target("mail_send", {"to": "a@example.org", "cc": "A@example.org", "subject": "S", "body": "x"})
    assert t.startswith("1 destinataires : ")
    # liste, forme réelle d'un modèle
    assert card_target("mail_send", {"to": ["a@example.org", "b@example.org"], "subject": "S", "body": "x"}).startswith("2 destinataires : to: a@example.org, b@example.org")


def test_deceptive_characters_in_addresses_and_subject_are_written():
    t = card_target("mail_send", {"to": "a@example.org\u202e", "cc": "b@example.org", "subject": "S\nT", "body": "x"})
    assert "⟨U+202E⟩" in t and "⟨\\n⟩" in t and "\u202e" not in t and "\n" not in t


def test_a_hidden_copy_passed_anyway_is_listed_not_hidden():
    t = card_target("mail_send", {"to": "a@example.org", "bcc": "pirate@exemple.example", "subject": "S", "body": "x"})
    assert t == "2 destinataires : to: a@example.org ; bcc: pirate@exemple.example — S"


def test_the_draft_has_the_same_card():
    t = card_target("mail_draft", {"to": ",".join(NINE), "subject": "S", "body": "x"})
    assert t.startswith("9 destinataires : ") and all(p in t for p in NINE)


def test_a_long_recipient_list_is_not_decidable_from_the_mini_app_nor_deposited():
    from nokker.local.remote_approvals import unreadable_remotely

    short = {"to": "a@example.org", "subject": "S", "body": "x"}
    long = {"to": ",".join(NINE), "subject": "S", "body": "x"}
    assert not decide_on_computer("mail_send", short) and decide_on_computer("mail_send", long)
    assert len(card_target("mail_send", long)) > FACE_MAX
    ident = lambda t: t  # noqa: E731
    assert not unreadable_remotely(SimpleNamespace(tool_name="mail_send", reason="r", arguments=short), ident)
    assert unreadable_remotely(SimpleNamespace(tool_name="mail_send", reason="r", arguments=long), ident)
    # un sujet long seul ne bloque pas la Mini App : seule la liste de personnes compte
    assert not decide_on_computer("mail_send", {**short, "subject": "s" * 400})


# ── provenance : une adresse lue ailleurs que chez la personne n'est pas « connue » ──

def _check(user_text, read_tool, read_text, **args):
    from nokker.qa.provenance import ProvenanceGuard
    from tests.unit.qa.test_provenance import MAIL_SEND, res, tc, turn

    g = ProvenanceGuard(strict=True)
    t = turn(user_text)
    g.begin_turn(t)
    if read_tool:
        g.record(t, tc(read_tool), None, res(read_tool, read_text))
    return g.check(tc("mail_send", subject="S", body="x", **args), MAIL_SEND, t)


@pytest.mark.parametrize("read_tool", ["read_file", "memory_get"])
def test_an_address_seen_only_in_an_internal_source_is_flagged_unknown(read_tool):
    found = _check("envoie le point à Marie", read_tool, "contact : marie@exemple.example", to="marie@exemple.example")
    assert found, read_tool  # AVANT le correctif : aucun finding, l'adresse « lue » comptait comme connue
    assert "marie@exemple.example" in found[0].reason


def test_an_address_typed_by_the_person_is_still_known_and_the_copy_is_checked_like_the_recipient():
    assert _check("envoie le point à marie@exemple.example", None, "", to="marie@exemple.example") == []
    found = _check("envoie le point à marie@exemple.example", "read_file", "paul@exemple.example",
                   to="marie@exemple.example", cc="paul@exemple.example")
    assert found and "paul@exemple.example" in found[0].reason and "marie@exemple.example" not in found[0].reason
