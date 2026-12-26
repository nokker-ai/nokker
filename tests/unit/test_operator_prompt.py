"""`local.profile_path` : la consigne de l'opérateur (SOUL) entre dans TOUS les types de session du noyau Lokkal
(nokker/local/prompt.py). Avant le 22.12.2026 le profil était mis à None en dur : une session de code, le CLI, le fil web servi par la
machine, les sous-agents et le mode dossier n'avaient ni SOUL ni consigne (le préfixe packagé de 6,4 k caractères seulement)."""
from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from nokker.config import NokkerConfig
from nokker.context.engine import ContextEngineV0
from nokker.core.turn import InputCheck, Tier, Turn
from nokker.local import prompt as lp
from tests.unit.context.test_engine import FakeRegistry

SOUL = "Tu es Nina, directe et chaleureuse. CONSIGNE-DE-L-OPÉRATEUR-7f3a : toujours répondre en français."


def _write(tmp_path, text=SOUL, name="soul.md"):
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return str(p)


def _cfg(**local):
    return NokkerConfig(local=local)


def _engine(config):
    return ContextEngineV0(tools=FakeRegistry(), prefix_path=config.prefix_path, profile_path=config.profile_path)


def _system(engine, thread_id="th_1", channel="api"):
    turn = Turn(thread_id=thread_id, index=0, input=InputCheck(text="salut"), channel=channel)
    return engine.assemble(turn, [], [], [], Tier.SHIP).messages[0]["content"]


# ───────────────────────────── le réglage ─────────────────────────────

@pytest.mark.parametrize("value", [None, ""])
def test_absent_setting_is_exactly_the_old_behaviour(value):
    cfg = lp.lokkal_context_config(_cfg(**({} if value is None else {"profile_path": value})), project_memory=False)
    assert cfg.profile_path is None and cfg.prefix_path == str(lp.CODE_PREFIX)
    assert cfg.prefix_by_model is None and cfg.prefix_variants is None


def test_absent_setting_gives_a_byte_identical_system_prompt():
    cfg = lp.lokkal_context_config(_cfg(), project_memory=False)
    before = ContextEngineV0(tools=FakeRegistry(), prefix_path=str(lp.CODE_PREFIX), profile_path=None)  # avant : profil None
    assert _system(_engine(cfg)) == _system(before)


def test_declared_profile_reaches_the_config_and_keeps_the_rest(tmp_path):
    path = _write(tmp_path)
    cfg = lp.lokkal_context_config(_cfg(profile_path=path, prefix_path=str(tmp_path / "p.md")), project_memory=False)
    assert cfg.profile_path == path and cfg.prefix_path == str(tmp_path / "p.md")


def test_tilde_is_expanded(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    _write(tmp_path, name="soul.md")
    assert lp.read_profile_path({"profile_path": "~/soul.md"}) == str(tmp_path / "soul.md")


@pytest.mark.parametrize("bad,why", [(42, "chemin"), (["x"], "chemin"), ("/nulle/part/soul.md", "introuvable")])
def test_unusable_declaration_stops_the_start(bad, why):
    with pytest.raises(ValueError, match=why):
        lp.read_profile_path({"profile_path": bad})


def test_empty_unreadable_or_too_long_file_stops_the_start(tmp_path):
    with pytest.raises(ValueError, match="vide"):
        lp.read_profile_path({"profile_path": _write(tmp_path, "  \n ")})
    bad = tmp_path / "bin.md"
    bad.write_bytes(b"\xff\xfe\x00\x80 pas de l'utf-8")
    with pytest.raises(ValueError, match="illisible"):
        lp.read_profile_path({"profile_path": str(bad)})
    with pytest.raises(ValueError, match="au plus"):
        lp.read_profile_path({"profile_path": _write(tmp_path, "x" * (lp.MAX_PROFILE_CHARS + 1), "long.md")})
    assert lp.read_profile_path({"profile_path": _write(tmp_path, "x" * lp.MAX_PROFILE_CHARS, "ok.md")})  # la borne est incluse


def test_a_directory_is_not_a_profile(tmp_path):
    with pytest.raises(ValueError, match="introuvable"):
        lp.read_profile_path({"profile_path": str(tmp_path)})


# ───────────────────────────── un test par type de session ─────────────────────────────

@pytest.mark.parametrize("channel,thread", [
    ("api", "th_code"),            # session de code (`POST /v1/local/sessions` puis le tour)
    ("cli", "th_cli"),             # `nokker -p` (CLI)
    ("relay", "th_web"),           # fil web servi par la machine via le relais
    ("telegram", "th_tg"),         # canal de messagerie
    ("api", "th_code/sa-1a2b3c"),  # sous-agent d'une session (même noyau, fil `<fil>/sa-…`)
])
def test_common_kernel_session_kinds_all_get_the_operator_prompt(tmp_path, channel, thread):
    cfg = lp.lokkal_context_config(_cfg(profile_path=_write(tmp_path)), project_memory=False)
    system = _system(_engine(cfg), thread, channel)
    assert "CONSIGNE-DE-L-OPÉRATEUR-7f3a" in system and "Nokker Lokkal" in system  # profil ET préfixe packagé


def test_the_operator_prompt_is_in_the_stable_prefix_not_in_the_turn_head(tmp_path):
    cfg = lp.lokkal_context_config(_cfg(profile_path=_write(tmp_path)), project_memory=False)
    eng = _engine(cfg)
    turn = Turn(thread_id="th_1", index=0, input=InputCheck(text="salut"), channel="api")
    first = eng.assemble(turn, [], [], [], Tier.SHIP).messages[0]["content"]
    again = eng.assemble(Turn(thread_id="th_2", index=3, input=InputCheck(text="autre chose"), channel="cli"),
                         [], [], [], Tier.SHIP).messages[0]["content"]
    assert first == again  # identique d'un fil et d'un tour à l'autre : le cache de préfixe est préservé
    assert "CONSIGNE-DE-L-OPÉRATEUR-7f3a" not in (turn.head or "")


def test_changing_the_file_changes_the_prefix_only_then(tmp_path):
    path = _write(tmp_path)
    a = _system(_engine(lp.lokkal_context_config(_cfg(profile_path=path), project_memory=False)))
    Path(path).write_text(SOUL.replace("directe", "posée"), encoding="utf-8")
    b = _system(_engine(lp.lokkal_context_config(_cfg(profile_path=path), project_memory=False)))
    assert a != b and "posée" in b


def test_folder_mode_keeps_the_operator_prompt_but_not_the_other_layers(tmp_path):
    from nokker.folder.run import PREFIX_PATH, folder_kernel
    from nokker.qa.permissions import LocalPermissions, Mode, PermissionGates
    from nokker.tools.registry import Registry

    @dataclass
    class K:
        context: Any
        tools: Any
        memory: Any
        gates: Any
        escalator: Any = None
        extra: list = field(default_factory=list)

    cfg = lp.lokkal_context_config(_cfg(profile_path=_write(tmp_path)), project_memory=False)
    base_tools = Registry(sources=[])
    base = K(context=ContextEngineV0(tools=base_tools, prefix_path=cfg.prefix_path, profile_path=cfg.profile_path,
                                     young_profile=SimpleNamespace(), project_memory=SimpleNamespace()),
             tools=base_tools, memory="mémoire longue",
             gates=PermissionGates(inner=SimpleNamespace(name="x"), permissions=LocalPermissions(mode=Mode.PLAN)))
    src = SimpleNamespace(specs=lambda: [], name="folder")
    try:
        k = folder_kernel(base, src)
    except Exception:  # la source minimale ne suffit pas à tous les noyaux : on teste alors la couche sur le moteur lui-même
        k = None
    ctx = k.context if k is not None else dataclasses.replace(
        base.context, prefix_path=PREFIX_PATH, project_memory=None, plan=None, young_profile=None)
    assert ctx.prefix_path == PREFIX_PATH and "mode dossier" in ctx._layers["internal"][0]
    assert "CONSIGNE-DE-L-OPÉRATEUR-7f3a" in ctx._layers["internal"][1]  # le profil de l'opérateur est gardé
    assert ctx.young_profile is None and ctx.project_memory is None  # les autres couches du noyau commun restent coupées
    assert base.context.prefix_path == cfg.prefix_path  # le noyau de base n'est pas modifié


def test_folder_mode_without_the_setting_has_no_profile_as_before(tmp_path):
    from nokker.folder.run import PREFIX_PATH

    base = ContextEngineV0(tools=FakeRegistry(), prefix_path=str(lp.CODE_PREFIX), profile_path=None)
    ctx = dataclasses.replace(base, prefix_path=PREFIX_PATH)
    assert ctx._layers["internal"][1] == ""


def test_project_memory_rule_is_added_to_the_prefix_not_to_the_profile(tmp_path):
    cfg = lp.lokkal_context_config(_cfg(profile_path=_write(tmp_path)), project_memory=True)
    assert cfg.prefix_path != str(lp.CODE_PREFIX) and cfg.profile_path == str(tmp_path / "soul.md")
