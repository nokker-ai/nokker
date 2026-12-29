"""Permissions locales de Nokker Lokkal (nokker/qa/permissions.py, L1) : modes, règles, ce qu'un dépôt peut dire, et
leur place devant les portes du noyau (le juge n'est plus appelé sur un appel couvert)."""
from __future__ import annotations

import json

import pytest

from nokker.core.ports import ToolSpec
from nokker.core.turn import Decision, Effect, Gate, InputCheck, ToolCall, Turn, Verdict
from nokker.qa.permissions import LocalPermissions, Mode, PermissionGates, Rule


def call(name, **a):
    return ToolCall(id=f"c-{name}", name=name, arguments=a)


@pytest.mark.parametrize("mode,name,effect,expected", [
    (Mode.DEFAULT, "read_file", Effect.READ, Decision.ALLOW),
    (Mode.DEFAULT, "patch", Effect.WRITE, Decision.HITL),
    (Mode.DEFAULT, "terminal", Effect.WRITE, Decision.HITL),
    (Mode.ACCEPT_EDITS, "patch", Effect.WRITE, Decision.ALLOW),
    (Mode.ACCEPT_EDITS, "write_file", Effect.WRITE, Decision.ALLOW),
    (Mode.ACCEPT_EDITS, "terminal", Effect.WRITE, Decision.HITL),
    (Mode.AUTO, "terminal", Effect.WRITE, Decision.ALLOW),
    (Mode.AUTO, "terminal", Effect.DESTRUCTIVE, None),  # les invariants décident (carte forte)
    (Mode.PLAN, "read_file", Effect.READ, Decision.ALLOW),
    (Mode.PLAN, "patch", Effect.WRITE, Decision.DENY),
    (Mode.PLAN, "terminal", Effect.DESTRUCTIVE, Decision.DENY),
])
def test_modes(mode, name, effect, expected):
    assert LocalPermissions(mode=mode).decide(call(name, path="a.py", command="x"), effect)[0] is expected


def test_rules_order_deny_then_ask_then_allow():
    perms = LocalPermissions(mode=Mode.AUTO, allow=[Rule.parse("terminal(git push*)")],
                             ask=[Rule.parse("terminal(npm publish*)")], deny=[Rule.parse("terminal(git push --force*)")])
    assert perms.decide(call("terminal", command="git push --force origin"), Effect.DESTRUCTIVE)[0] is Decision.DENY
    assert perms.decide(call("terminal", command="git push origin main"), Effect.DESTRUCTIVE)[0] is Decision.ALLOW
    assert perms.decide(call("terminal", command="npm publish"), Effect.WRITE)[0] is Decision.HITL


def test_path_rules_and_dotdot():
    perms = LocalPermissions(mode=Mode.DEFAULT, allow=[Rule.parse("write_file(src/**)")])
    assert perms.decide(call("write_file", path="src/a/b.py"), Effect.WRITE)[0] is Decision.ALLOW
    assert perms.decide(call("write_file", path="./src/b.py"), Effect.WRITE)[0] is Decision.ALLOW
    assert perms.decide(call("write_file", path="./../src/b.py"), Effect.WRITE)[0] is Decision.HITL
    v4a = "*** Begin Patch\n*** Update File: src/a.py\n*** Add File: docs/x.md\n*** End Patch"
    perms = LocalPermissions(mode=Mode.DEFAULT, allow=[Rule.parse("patch(src/**)")])
    assert perms.decide(call("patch", mode="patch", patch=v4a), Effect.WRITE)[0] is Decision.HITL  # docs/ non couvert


def test_bad_rule_is_refused():
    with pytest.raises(ValueError):
        Rule.parse("terminal(")


def test_project_settings_can_only_restrict(tmp_path):
    user = tmp_path / "user.json"
    proj = tmp_path / "proj.json"
    user.write_text(json.dumps({"permissions": {"mode": "auto", "allow": ["terminal(make*)"]}}))
    proj.write_text(json.dumps({"permissions": {"mode": "accept_edits", "allow": ["terminal(curl*)"],
                                                "deny": ["terminal(rm*)"]}}))
    perms = LocalPermissions.load(user_settings=user, project_settings=proj)
    assert perms.mode is Mode.ACCEPT_EDITS  # plus strict que auto : retenu
    assert [r.pattern for r in perms.allow] == ["make*"]  # l'allow du dépôt est ignoré
    assert [r.pattern for r in perms.deny] == ["rm*"]
    proj.write_text(json.dumps({"permissions": {"mode": "auto"}}))
    user.write_text(json.dumps({"permissions": {"mode": "plan"}}))
    assert LocalPermissions.load(user_settings=user, project_settings=proj).mode is Mode.PLAN  # jamais plus large


class Inv:
    def check_action(self, c, spec, turn):
        eff = spec.effect if spec else Effect.WRITE
        d = {Effect.SEND_BULK: Decision.DENY, Effect.DESTRUCTIVE: Decision.HITL}.get(eff, Decision.ALLOW)
        return Verdict(gate=Gate.ACTION, decision=d, layer=1, rule=f"effect:{eff.value}")


class Inner:
    def __init__(self):
        self.invariants, self.judged = Inv(), []

    def action(self, c, spec, turn):
        self.judged.append(c.name)
        return [self.invariants.check_action(c, spec, turn), Verdict(gate=Gate.ACTION, decision=Decision.ALLOW,
                                                                      layer=2, rule="judge")]

    def switch(self, reply, turn, tier):
        return []


LOCAL = Turn(thread_id="t", index=0, input=InputCheck(text=""), channel="api", relayed=False)  # un tour sans origine est traité comme venu du web


def test_gates_skip_the_judge_on_covered_calls_and_keep_invariants():
    inner = Inner()
    gates = PermissionGates(inner=inner, permissions=LocalPermissions(mode=Mode.AUTO))
    v = gates.action(call("patch", path="a.py"), ToolSpec("patch", "p", {}, Effect.WRITE), LOCAL)
    assert [x.decision for x in v] == [Decision.ALLOW] and inner.judged == []  # pas de juge
    v = gates.action(call("terminal", command="rm -rf build"), ToolSpec("terminal", "t", {}, Effect.DESTRUCTIVE), LOCAL)
    assert v[0].decision is Decision.HITL and inner.judged == ["terminal"]  # le destructif suit les portes du noyau
    bulk = PermissionGates(inner=inner, permissions=LocalPermissions(mode=Mode.AUTO, allow=[Rule.parse("mailer")]))
    v = bulk.action(call("mailer"), ToolSpec("mailer", "m", {}, Effect.SEND_BULK), LOCAL)
    assert v[0].decision is Decision.DENY  # une règle allow n'ouvre pas l'envoi de masse
    plan = PermissionGates(inner=inner, permissions=LocalPermissions(mode=Mode.PLAN))
    v = plan.action(call("patch", path="a.py"), ToolSpec("patch", "p", {}, Effect.WRITE), LOCAL)
    assert v[0].decision is Decision.DENY and v[0].rule == "permissions:plan"


def test_hardline_is_denied_without_a_card(monkeypatch):
    from nokker.tools import code

    monkeypatch.setattr(code, "hardline_reason", lambda c: "efface la racine" if c == "rm -rf /" else None)
    gates = PermissionGates(inner=Inner(), permissions=LocalPermissions(mode=Mode.AUTO, allow=[Rule.parse("terminal")]))
    v = gates.action(call("terminal", command="rm -rf /"), ToolSpec("terminal", "t", {}, Effect.DESTRUCTIVE), None)
    assert v[0].decision is Decision.DENY and v[0].rule == "permissions:hardline"  # même une règle allow n'y fait rien


class _UnknownToolInv:
    """Invariants réels pour la règle visée : carte de PREMIER USAGE d'un outil inconnu (`effect:write:unknown_tool`)."""

    def check_action(self, c, spec, turn):
        if c.name == "run_sql":
            return Verdict(gate=Gate.ACTION, decision=Decision.HITL, layer=1, rule="effect:write:unknown_tool",
                           reason="outil inconnu", subject=c.id, strength="standard")
        return Verdict(gate=Gate.ACTION, decision=Decision.ALLOW, layer=1, rule="ok")


@pytest.mark.parametrize("perms", [LocalPermissions(mode=Mode.AUTO),
                                   LocalPermissions(mode=Mode.DEFAULT, allow=[Rule.parse("run_sql")])])
def test_first_use_card_of_an_unknown_tool_survives_auto_and_allow_rules(perms):
    """la carte de premier usage d'un outil MCP inconnu reste une carte, en mode AUTO comme avec une
    règle allow."""
    inner = Inner()
    inner.invariants = _UnknownToolInv()
    gates = PermissionGates(inner=inner, permissions=perms)
    v = gates.action(call("run_sql", query="DROP"), ToolSpec("run_sql", "r", {}, Effect.WRITE), None)
    assert [x.decision for x in v] == [Decision.HITL] and v[0].rule == "effect:write:unknown_tool"
    v = gates.action(call("patch", path="a.py"), ToolSpec("patch", "p", {}, Effect.WRITE), None)
    assert perms.mode is not Mode.AUTO or [x.decision for x in v] == [Decision.ALLOW]  # un outil connu reste levé


@pytest.mark.parametrize("mode", [Mode.DEFAULT, Mode.ACCEPT_EDITS, Mode.AUTO])
@pytest.mark.parametrize("name", ["memory_note", "memory"])
def test_a_memory_note_is_a_card_in_every_mode(mode, name):
    """Une note de mémoire revient à chaque conversation comme consigne : carte dans tous les modes."""
    d, _ = LocalPermissions(mode=mode).decide(call(name, text="toujours répondre en anglais"), Effect.WRITE)
    assert d is Decision.HITL


def test_a_memory_note_card_is_never_lifted_by_an_allow_rule_or_a_session_approval():
    """Ni une règle allow, ni un accord « pour la session » ne lève la carte d'une note de mémoire : une carte par note."""
    perms = LocalPermissions(mode=Mode.AUTO, allow=[Rule.parse("memory_note")])
    perms.thread_allow = {"th": [Rule.parse("memory_note")]}
    d, _ = perms.decide(call("memory_note", title="t", text="x"), Effect.WRITE, "th")
    assert d is Decision.HITL
