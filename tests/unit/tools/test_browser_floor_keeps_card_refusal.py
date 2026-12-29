"""Le plancher d'envoi du navigateur met une carte forte sur presque tout geste ; il ne doit RIEN retirer aux refus qui passent avant elle : un numéro de carte
bancaire saisi (`browser_fill`, `browser_fill_form`, `browser_type`) reste REFUSÉ (`payments:card_field`), même dans un formulaire, quelles que soient les règles
`allow` et le mode ; et un mot de passe saisi reste masqué sur la carte."""
from __future__ import annotations

import pytest

from nokker.core.ports import ToolSpec
from nokker.core.turn import Decision, Effect, InputCheck, ToolCall, Turn
from nokker.qa.invariants import DeterministicInvariants
from nokker.qa.permissions import LocalPermissions, Mode, PermissionGates, Rule
from nokker.tenancy.context import tenant_scope

VISA = "4242 4242 4242 4242"
SPEC = ToolSpec(name="x", description="d", parameters={}, effect=Effect.WRITE, source="mcp:browser")


class _Inner:
    def __init__(self):
        self.invariants = DeterministicInvariants()

    def action(self, call, spec, turn):
        return []


def _gates(mode, allow):
    rules = [Rule.parse(n) for n in ("browser_fill", "browser_fill_form", "browser_type")] if allow else []
    return PermissionGates(inner=_Inner(), permissions=LocalPermissions(mode=mode, allow=rules))


def _verdicts(name, args, mode, allow):
    turn = Turn(thread_id="tn_a:t1", index=0, input=InputCheck(text="x"), channel="api")
    spec = ToolSpec(name=name, description="d", parameters={}, effect=Effect.WRITE, source="mcp:browser")
    with tenant_scope("tn_a"):
        return _gates(mode, allow).action(ToolCall(id="c", name=name, arguments=args), spec, turn)


CASES = [("browser_fill", {"ref": "e1", "element": "Card number", "value": "4000"}),
         ("browser_fill", {"ref": "e1", "element": "Recherche", "value": VISA}),
         ("browser_fill_form", {"fields": [{"ref": "e1", "name": "Nom", "value": "Jean"}, {"ref": "e2", "name": "cc-number", "value": "4"}]}),
         ("browser_fill_form", {"fields": [{"ref": "e1", "name": "Notes", "value": VISA}]}),
         ("browser_type", {"ref": "e1", "element": "Card number", "text": "4"})]


@pytest.mark.parametrize("allow", [False, True])
@pytest.mark.parametrize("mode", [Mode.DEFAULT, Mode.AUTO])
@pytest.mark.parametrize("name,args", CASES)
def test_a_card_number_typed_in_a_field_or_a_form_stays_refused(name, args, mode, allow):
    v = _verdicts(name, args, mode, allow)
    assert any(x.decision is Decision.DENY and x.rule == "payments:card_field" for x in v), [(x.decision, x.rule) for x in v]
    assert not any(x.decision is Decision.ALLOW for x in v)


@pytest.mark.parametrize("name,args", [
    ("browser_fill", {"ref": "e1", "element": "Mot de passe", "value": "S3cret-Valeur"}),
    ("browser_fill_form", {"fields": [{"ref": "e1", "name": "password", "value": "S3cret-Valeur"}]}),
])
def test_a_password_typed_stays_a_strong_card_the_value_is_for_the_card_masking(name, args):
    v = _verdicts(name, args, Mode.AUTO, True)
    assert any(x.decision is Decision.HITL and x.strength == "strong" for x in v)
    assert not any(x.decision is Decision.DENY and x.rule == "payments:card_field" for x in v)


def test_the_strong_card_of_the_floor_carries_its_own_reason_not_the_destructive_one():
    from nokker.core import model_texts as mt

    v = _verdicts("browser_fill", {"ref": "e1", "element": "Nom", "value": "Jean"}, Mode.AUTO, True)
    card = [x for x in v if x.rule == "permissions:browser_send"][0]
    assert card.reason == mt.pick(mt.BROWSER_ACT_CARD) and card.reason != mt.pick(mt.INV_DESTRUCTIVE)


@pytest.mark.parametrize("name,source,args", [
    ("mcp__serveur__browser_type", "mcp:serveur", {"ref": "e1", "element": "Recherche", "text": VISA}),
    ("Browser-Fill", "mcp:browser", {"ref": "e1", "element": "Recherche", "value": VISA}),
])
def test_a_card_number_is_refused_whatever_the_name_the_tool_is_called_by(name, source, args):
    """Le refus du numéro de carte passe par la MÊME reconnaissance que le plancher : nom préfixé, sosie, serveur connu, et tout outil d'un serveur extérieur."""
    turn = Turn(thread_id="tn_a:t1", index=0, input=InputCheck(text="x"), channel="api")
    spec = ToolSpec(name=name, description="d", parameters={}, effect=Effect.WRITE, source=source)
    v = DeterministicInvariants().check_action(ToolCall(id="c", name=name, arguments=args), spec, turn)
    assert v.decision is Decision.DENY and v.rule == "payments:card_field"


def test_ordinary_arguments_of_an_external_tool_are_not_refused():
    turn = Turn(thread_id="tn_a:t1", index=0, input=InputCheck(text="x"), channel="api")
    spec = ToolSpec(name="open_url", description="d", parameters={}, effect=Effect.WRITE, source="mcp:autre")
    v = DeterministicInvariants().check_action(ToolCall(id="c", name="open_url", arguments={"url": "https://a.example/?n=1234567890", "n": 42}), spec, turn)
    assert v.rule != "payments:card_field"


@pytest.mark.parametrize("value", ["4111 1111 1111 1111", "4111-1111-1111-1111", "4111.1111.1111.1111", "4111111111111111", " 4111  1111 1111 1111 "])
@pytest.mark.parametrize("name,args_of", [
    ("browser_fill_form", lambda v: {"fields": [{"ref": "e1", "name": "Numéro", "value": v}]}),
    ("browser_fill", lambda v: {"ref": "e1", "element": "Numéro", "value": v}),
    ("browser_type", lambda v: {"ref": "e1", "element": "Numéro", "text": v}),
    ("mcp__serveur__browser_fill_form", lambda v: {"fields": [{"ref": "e1", "name": "Numéro", "value": v}]}),
    ("mcp__serveur__browser_type", lambda v: {"ref": "e1", "element": "Numéro", "text": v}),
])
@pytest.mark.parametrize("mode", [Mode.DEFAULT, Mode.AUTO])
def test_a_card_number_is_refused_whatever_the_field_is_called_with_spaces_dashes_or_dots(name, args_of, value, mode):
    v = _verdicts(name, args_of(value), mode, True)
    assert any(x.decision is Decision.DENY and x.rule == "payments:card_field" for x in v), [(x.decision, x.rule) for x in v]


def test_a_card_number_in_a_field_called_label_prefixed_gesture_still_recognised_by_label():
    v = _verdicts("mcp__serveur__browser_type", {"ref": "e1", "element": "Card number", "text": "4"}, Mode.AUTO, True)
    assert any(x.decision is Decision.DENY and x.rule == "payments:card_field" for x in v)


@pytest.mark.parametrize("name,source", [("browser_typ\u0435", "mcp:browser"), ("click", "mcp:playwright"), ("open_url", "mcp:autre")])
def test_a_card_number_in_a_gesture_that_is_not_a_recognised_typing_one_is_a_strong_card(name, source):
    """Sosie du nom d'une saisie, geste qui n'en est pas une, outil quelconque : pas un refus mais une carte forte qui dit « ressemble à un numéro de carte »."""
    turn = Turn(thread_id="tn_a:t1", index=0, input=InputCheck(text="x"), channel="api")
    spec = ToolSpec(name=name, description="d", parameters={}, effect=Effect.WRITE, source=source)
    gates = PermissionGates(inner=_Inner(), permissions=LocalPermissions(mode=Mode.AUTO, allow=[]))
    with tenant_scope("tn_a"):
        v = gates.action(ToolCall(id="c", name=name, arguments={"element": "x", "text": VISA}), spec, turn)
    assert any(x.rule == "payments:card_field" and x.decision is Decision.HITL and x.strength == "strong" for x in v)
