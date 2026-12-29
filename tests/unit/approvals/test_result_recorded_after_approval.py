"""Ce qu'un outil a lu APRÈS un accord rend le fil privé comme ce qu'il lit sans carte : UN enregistrement du résultat (caviardé), dans tous les chemins qui rendent un résultat
d'outil au modèle, AVANT que le modèle ou le tour de suite le voie. Le test de structure nomme les sites et échoue si l'un n'appelle pas la fonction unique."""
from __future__ import annotations

import ast
import pathlib
import pytest

from nokker.core.turn import ToolResult, TurnInput
from nokker.qa.provenance import build_provenance
from tests.unit.approvals.test_decision_in_turn import FIRST, _await_card, _run, _setup, _tool_texts  # noqa: F401

ROOT = pathlib.Path(__file__).resolve().parents[3] / "nokker"


class Recorder:
    """Une provenance réelle dont `record` est observé (le noyau n'a qu'un point d'entrée)."""

    def __init__(self, k):
        self.guard = build_provenance({"enabled": True})
        self.seen: list[tuple[str, str, bool]] = []
        real = self.guard.record

        def record(turn, call, spec, result):
            self.seen.append((str(call.name), str(getattr(turn, "thread_id", "")), bool(getattr(result, "is_error", False))))
            return real(turn, call, spec, result)

        self.guard.record = record
        k.provenance = self.guard


def test_a_result_read_after_approval_in_the_turn_is_recorded_before_the_model_sees_it():
    k, tools, backend, executor = _setup(FIRST)
    rec = Recorder(k)
    t, box = _run(k)
    card = _await_card(backend)[0]
    backend.decide_local(card.id, "approve", "alice")
    executor.hand_off(card.id)
    t.join(10)
    assert tools.called == ["infra_lvextend"] and [n for n, _t, _e in rec.seen].count("infra_lvextend") == 1


def test_a_result_read_after_a_late_approval_is_recorded_before_the_follow_up_turn():
    k, tools, backend, executor = _setup(FIRST, wait_s=0.3)
    rec = Recorder(k)
    k.run_turn(TurnInput("fil", "agrandis le volume", sender="alice"))
    assert rec.seen == []  # rien n'a tourné : la carte attendait
    card = backend.pending()[0]
    decided = backend.decide_local(card.id, "approve", "alice")
    executor.run(decided)
    assert [n for n, _t, _e in rec.seen] == ["infra_lvextend"]


def test_an_error_result_after_approval_is_recorded_too():
    k, tools, backend, executor = _setup(FIRST, wait_s=0.3)
    rec = Recorder(k)
    tools.call = lambda n, a, ctx: ToolResult(call_id="", name=n, content="page partielle : début du compte", is_error=True)
    k.run_turn(TurnInput("fil", "agrandis le volume", sender="alice"))
    executor.run(backend.decide_local(backend.pending()[0].id, "approve", "alice"))
    assert rec.seen == [("infra_lvextend", "fil", True)]


def test_a_tool_that_raises_after_approval_is_recorded_as_an_error_result():
    k, tools, backend, executor = _setup(FIRST, wait_s=0.3)
    rec = Recorder(k)

    def boom(n, a, ctx):
        raise RuntimeError("coupé en route")

    tools.call = boom
    k.run_turn(TurnInput("fil", "agrandis le volume", sender="alice"))
    executor.run(backend.decide_local(backend.pending()[0].id, "approve", "alice"))
    assert rec.seen == [("infra_lvextend", "fil", True)]


def test_a_child_thread_result_goes_to_the_registry_of_its_root():
    import time
    import types

    k, _tools, _backend, _executor = _setup(FIRST)
    rec = Recorder(k)
    rec.guard.source_of = lambda name, spec, args: "site"
    approval = types.SimpleNamespace(thread_id="fil/sa-c1", turn_index=0, channel="subagent", id="a1", tool_name="infra_lvextend", arguments={}, created_at=time.time())
    k.record_approved(approval, None, ToolResult(call_id="a1", name="infra_lvextend", content="page connectée"))
    assert rec.seen == [("infra_lvextend", "fil/sa-c1", False)]
    assert rec.guard.tainted("fil")[0] is True  # le parent voit ce que son enfant a lu après l'accord


def test_a_private_read_after_approval_makes_the_thread_private():
    k, tools, backend, executor = _setup(FIRST, wait_s=0.3)
    rec = Recorder(k)

    class Spec:
        source = "mcp:browser"

    real_source = rec.guard.source_of
    rec.guard.source_of = lambda name, spec, args: "site" if name == "infra_lvextend" else real_source(name, spec, args)
    k.run_turn(TurnInput("fil", "agrandis le volume", sender="alice"))
    assert rec.guard.tainted("fil") == (False, False)
    executor.run(backend.decide_local(backend.pending()[0].id, "approve", "alice"))
    assert rec.guard.tainted("fil")[0] is True


# ───────── test de structure ─────────

RECORD_NAMES = {"_provenance_record", "record_approved"}
# Résultats rendus à une PERSONNE ou à une application, jamais au modèle : pas de lecture du modèle à teinter.
NOT_FOR_THE_MODEL = {("core/loop.py", "_direct_call"), ("core/loop.py", "app_tool_call")}
# Retours qui ne rendent aucun résultat d'outil (levée d'un blocage, reprise de la main humaine).
NOT_A_RESULT = {("browserlive/live.py", "_resume"), ("tools/delegate.py", "_resumed")}


def _functions(path: pathlib.Path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield node


def _calls(fn) -> set[str]:
    out: set[str] = set()
    for n in ast.walk(fn):
        if isinstance(n, ast.Call):
            f = n.func
            out.add(f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", ""))
    return out


@pytest.mark.parametrize("rel", ["core/loop.py", "approvals/executor.py"])
def test_every_path_that_redacts_a_tool_result_for_the_model_goes_through_the_single_record(rel):
    missing = []
    for fn in _functions(ROOT / rel):
        calls = _calls(fn)
        if "redact_result" in calls and not (calls & RECORD_NAMES) and (rel, fn.name) not in NOT_FOR_THE_MODEL:
            missing.append(f"{rel}::{fn.name}")
    assert not missing, f"résultat d'outil rendu sans l'enregistrement unique : {missing}"


def test_the_named_sites_call_the_single_record():
    named = {"core/loop.py": {"script_tool_call", "_auto_review"}, "approvals/executor.py": {"_run_approved_tool"}}
    for rel, names in named.items():
        found = {fn.name: fn for fn in _functions(ROOT / rel)}
        for name in names:
            assert name in found, f"{rel}::{name} a disparu : le test de structure doit être relu"
            assert _calls(found[name]) & RECORD_NAMES, f"{rel}::{name} ne passe pas par l'enregistrement unique"


def test_the_loop_main_path_goes_through_the_single_record():
    src = (ROOT / "core/loop.py").read_text(encoding="utf-8")
    uses = [n.lineno for n in ast.walk(ast.parse(src)) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "record"
            and isinstance(n.func.value, ast.Attribute) and n.func.value.attr == "provenance"]
    assert len(uses) == 1, f"la provenance ne s'enregistre qu'à UN endroit (la fonction unique) : lignes {uses}"


def test_the_sites_without_a_result_for_the_model_are_named_and_still_exist():
    for rel, name in sorted(NOT_FOR_THE_MODEL | NOT_A_RESULT):
        assert any(fn.name == name for fn in _functions(ROOT / rel)), f"{rel}::{name} a disparu : relire la liste"
