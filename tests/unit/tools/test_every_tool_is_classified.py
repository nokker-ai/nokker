"""Règle cible (24.12.2026) : un outil NON CLASSÉ ne passe jamais sans carte, et un nouvel outil sans classement FAIT ÉCHOUER cette suite.

(1) Statique : tout `ToolSpec(...)` écrit dans `nokker/` déclare son effet (argument `effect=` ou 4e positionnel) ; sinon le défaut WRITE
passerait en silence (sans carte dans une conversation de la bêta). (2) Dynamique : un outil MCP/tiers sans effet déclaré ni entrée de
`DEFAULT_EFFECTS` est marqué `effect_inferred == "unknown"`, ce qui pose une carte à chaque premier usage (`invariants._unknown_tool_needs_card`).
(Le pool navigateur de la bêta n'existe pas dans cette ligne.)"""
from __future__ import annotations

import ast
from pathlib import Path

from nokker.core.ports import ToolSpec
from nokker.core.turn import Effect
from nokker.tools.effects import DEFAULT_EFFECTS, EffectsTable

ROOT = Path(__file__).resolve().parents[3] / "nokker"
# Appels qui construisent un ToolSpec à partir d'un autre (dataclasses.replace, copies) ne sont pas des déclarations : ils n'ont pas de `ToolSpec(`.
KNOWN_WITHOUT_EFFECT: set[str] = {
    # catalogue lu d'un fichier par la commande hors ligne `improve` (banc d'évaluation) : jamais un outil appelable par le modèle en service.
    "nokker/improve/cli.py:t['name']",
}  # ne jamais l'allonger sans justification écrite ici


def _unclassified_calls() -> list[str]:
    bad = []
    for path in sorted(ROOT.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", "")) == "ToolSpec":
                has_effect = len(node.args) >= 4 or any(k.arg == "effect" or k.arg is None for k in node.keywords)
                if not has_effect:
                    name = ast.unparse(node.args[0]) if node.args else next(
                        (ast.unparse(k.value) for k in node.keywords if k.arg == "name"), "?")
                    ident = f"{path.relative_to(ROOT.parent)}:{name}"
                    if ident not in KNOWN_WITHOUT_EFFECT:
                        bad.append(ident)
    return bad


def test_every_declared_tool_spec_states_its_effect():
    assert _unclassified_calls() == [], "outil déclaré sans effet : classe-le (READ/WRITE/DESTRUCTIVE/SEND_*) avant de l'ajouter"


def test_a_tool_with_no_declared_effect_is_marked_unknown_and_so_asks_a_card():
    spec = ToolSpec(name="outil_de_demain", description="fait quelque chose", parameters={"type": "object"})
    got = EffectsTable.load().annotate(spec)
    assert "outil_de_demain" not in DEFAULT_EFFECTS and got.effect_inferred == "unknown"
    classed = EffectsTable.load().annotate(ToolSpec(name="mail_read", description="lit", parameters={}))
    assert classed.effect is Effect.READ and classed.effect_inferred is None  # un outil classé n'est pas marqué inconnu
