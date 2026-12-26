"""Ligne « modèle » du bloc `[Environnement]` (`core/model_line.py`, docs/SELF-MODEL.md) : le modèle SERVI d'abord, la config
en repli, noms de `model_names`, quatre langues, discrétion (aucun mot interne, lieu, carte, URL ni adresse)."""
from __future__ import annotations

import re
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from nokker.api.server import self_context_hook
from nokker.config import NokkerConfig, TierConfig, load_config
from nokker.core import model_line as ml
from nokker.core import self_context as sc
from nokker.core.turn import InputCheck, Turn

NANO = "Mistral 5 Nano (95B-A7B, Mistral AI)"
QWEN = "Qwen3.5-397B-A17B (Alibaba)"
NAMES = {"mistral/mistral5-nano-95b-a7b": NANO, "qwen/qwen3.5-397b-a17b": QWEN}
GUARD_FILE = Path(__file__).resolve().parents[1] / "guard-words.txt"
# Mots génériques qui ne sont pas internes mais n'ont rien à faire dans ce bloc.
GENERIC_WORDS = ("aws", "stockholm", "sagemaker", "router", "http", "https", "localhost", "bedrock", "ovh", "rog")
URL_OR_IP = re.compile(r"https?://|www\.|\b\d{1,3}(\.\d{1,3}){3}\b|\b[\w-]+\.(com|ch|ai|net|org|io)\b", re.IGNORECASE)


def _guard_words() -> list[str]:
    if not GUARD_FILE.exists():  # export public : le fichier est retiré, les mots génériques restent
        return []
    lines = GUARD_FILE.read_text(encoding="utf-8").splitlines()
    return [w.strip().lower() for w in lines if w.strip() and not w.lstrip().startswith("#")]


def _cfg(ship="mistral/mistral5-nano-95b-a7b", deep="qwen/qwen3.5-397b-a17b", names=NAMES) -> SimpleNamespace:
    tiers = {}
    if ship:
        tiers["ship"] = TierConfig(base_url="x", model=ship)
    if deep:
        tiers["deep"] = TierConfig(base_url="x", model=deep)
    return SimpleNamespace(tiers=tiers, model_names=dict(names))


def _turn(lang="fr") -> Turn:
    return Turn(thread_id="t", index=0, input=InputCheck(text="Quel modèle es-tu ?"), channel="telegram", sender="us_a", lang=lang)


def _hook(cfg, reg):
    return self_context_hook(models=lambda: ml.model_names_for(cfg, reg))


# ── la ligne dit le modèle SERVI, la config en repli ──

def test_served_differs_from_config_the_line_says_the_served_one():
    reg = ml.ServedRegistry()
    reg.record("ship", "qwen/qwen3.5-397b-a17b")  # repli : le ship a été servi par le 397B
    block = _hook(_cfg(), reg)(_turn())
    assert f"Tu tournes sur {QWEN}" in block and "Mistral 5 Nano" not in block.split("tâches")[0]


def test_config_fallback_when_nothing_was_served():
    block = _hook(_cfg(), ml.ServedRegistry())(_turn())
    assert f"Tu tournes sur {NANO} ; pour le code et les tâches lourdes : {QWEN}." in block
    assert block.startswith("[Environnement]\n") and block.endswith("\n[/Environnement]")


def test_two_tiers_each_use_their_last_served():
    reg = ml.ServedRegistry()
    reg.record("ship", "mistral5-nano-95b-a7b")  # sans préfixe de fournisseur : même modèle (forme normalisée)
    reg.record("deep", "qwen/qwen3.5-397b-a17b-20261101")
    assert ml.model_names_for(_cfg(), reg) == (NANO, QWEN)
    reg.record("deep", "")  # une valeur vide n'efface rien
    assert reg.last("deep") == "qwen/qwen3.5-397b-a17b-20261101"


def test_no_deep_tier_means_no_second_member():
    block = _hook(_cfg(deep=None), ml.ServedRegistry())(_turn())
    assert f"Tu tournes sur {NANO}." in block and "tâches" not in block
    same = ml.model_names_for(_cfg(deep="mistral/mistral5-nano-95b-a7b"), ml.ServedRegistry())
    assert same == (NANO, None)  # même nom des deux côtés : une seule mention


def test_unknown_id_is_shown_as_is_but_cleaned():
    reg = ml.ServedRegistry()
    assert ml.model_names_for(_cfg(ship="vendor/some-model-7b", names={}), reg)[0] == "some-model-7b"
    reg.record("ship", "https://api.example.com/v1/models/Other-Model-9B")
    assert ml.model_names_for(_cfg(names={}), reg)[0] == "Other-Model-9B"
    reg.record("ship", "us.anthropic.claude-x")
    assert ml.model_names_for(_cfg(names={}), reg)[0] == "claude-x"
    for bad in ("10.0.0.5", "http://10.1.2.3:8000", "router.sokkan.ch", "accounts/x/models/api.host.com"):
        assert ml.showable_id(bad) is None, bad


@pytest.mark.parametrize("lang,start", [("fr", "Tu tournes sur "), ("en", "You run on "), ("de", "Du läufst auf "), ("it", "Giri su ")])
def test_language_follows_the_turn(lang, start):
    block = _hook(_cfg(), ml.ServedRegistry())(_turn(lang))
    assert f"\n{start}{NANO}" in block
    assert block.splitlines()[-2].startswith(start)


def test_second_member_text_per_language():
    out = {lang: _hook(_cfg(), ml.ServedRegistry())(_turn(lang)).splitlines()[-2] for lang in ("fr", "en", "de", "it")}
    assert out["fr"] == f"Tu tournes sur {NANO} ; pour le code et les tâches lourdes : {QWEN}."
    assert out["en"] == f"You run on {NANO}; for code and heavy tasks: {QWEN}."
    assert out["de"] == f"Du läufst auf {NANO}; für Code und aufwendige Aufgaben: {QWEN}."
    assert out["it"] == f"Giri su {NANO}; per il codice e i compiti impegnativi: {QWEN}."


# ── discrétion ──

def test_the_block_never_carries_an_internal_word_a_place_a_card_or_an_address():
    reg = ml.ServedRegistry()
    reg.record("deep", "https://router.sokkan.ch/aws-sagemaker/stockholm/qwen/qwen3.5-397b-a17b")
    blocks = [_hook(_cfg(), reg)(_turn(lang)) for lang in ("fr", "en", "de", "it")]
    blocks.append(_hook(_cfg(ship="aws/stockholm/some-model", deep="http://10.0.0.5/m", names={}), ml.ServedRegistry())(_turn()))
    banned = [*GENERIC_WORDS, *_guard_words()]
    for block in blocks:
        low = block.lower()
        assert not [w for w in banned if re.search(rf"(?<![a-z0-9]){re.escape(w)}(?![a-z0-9])", low)]
        assert not URL_OR_IP.search(block)


# ── rien configuré : comportement d'avant, à l'octet ──

def test_nothing_configured_changes_nothing():
    reg = ml.ServedRegistry()
    assert ml.model_names_for(_cfg(ship=None, deep=None, names={}), reg) == (None, None)
    plain = sc.render(channel="telegram", place="cloud", machines=["atelier"], lang="fr")
    assert sc.render(channel="telegram", place="cloud", machines=["atelier"], lang="fr", models=(None, None)) == plain
    assert sc.render(channel="telegram", place="cloud", machines=["atelier"], lang="fr", models=None) == plain
    assert self_context_hook()(_turn()) == sc.render(channel="telegram", lang="fr")  # sans crochet de modèle : comme avant
    silent = Turn(thread_id="t", index=0, input=InputCheck(text="x"), channel="kernel", sender="us_a", lang="fr")
    assert _hook(_cfg(ship=None, deep=None, names={}), reg)(silent) == self_context_hook()(silent) == ""  # rien de connu : pas de bloc
    assert _hook(_cfg(ship=None, deep=None, names={}), reg)(_turn()) == sc.render(channel="telegram", lang="fr")


def test_the_environment_block_is_otherwise_unchanged_the_model_line_comes_last():
    plain = sc.render(channel="telegram", place="cloud", machines=["atelier"], lang="fr").splitlines()
    withm = sc.render(channel="telegram", place="cloud", machines=["atelier"], lang="fr", models=(NANO, None)).splitlines()
    assert withm[:-2] == plain[:-1] and withm[-1] == plain[-1] == "[/Environnement]"
    assert withm[-2] == f"Tu tournes sur {NANO}."


def test_an_unreadable_model_source_drops_only_the_line():
    def boom():
        raise RuntimeError("config illisible")

    block = self_context_hook(models=boom)(_turn())
    assert block == sc.render(channel="telegram", lang="fr")


# ── registre ──

def test_registry_is_bounded_and_thread_safe():
    reg = ml.ServedRegistry()
    threads = [threading.Thread(target=lambda i=i: [reg.record(f"t{i}", f"m{j}" * 100) for j in range(50)]) for i in range(40)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(reg._last) <= ml.REGISTRY_MAX
    assert all(len(v) <= 200 for v in reg._last.values())
    reg.record(None, "x")
    reg.record("ship", None)
    assert reg.last("ship") is None


def test_the_loop_feeds_the_registry_with_the_served_model():
    from tests.unit.test_model_served import _run

    ml.SERVED.clear()
    try:
        _run(["vendor/fallback-397b", None, "vendor/last-served"])
        assert ml.SERVED.last("ship") == "vendor/last-served"  # le dernier non vide ; jamais le modèle de la config
        ml.SERVED.clear()
        _run([None, None, None])
        assert ml.SERVED.last("ship") is None
    finally:
        ml.SERVED.clear()


# ── isolation entre locataires (BYOK / modèle de fil) ──

CFG = _cfg()

def _route(model):
    from nokker.byok.context import ByokRoute

    return ByokRoute(name="byok:acme", provider=None if model is None else SimpleNamespace(model=model))


def test_a_client_route_never_feeds_nor_reads_the_process_registry():
    from nokker.byok.context import turn_scope

    ml.SERVED.clear()
    try:
        ml.SERVED.record("ship", "vendor/config-ship-served")
        with turn_scope(_route("acme-private-1")):
            ml.SERVED.record("ship", "acme-private-1")  # l'appel du tour BYOK passe par la même méthode
            assert ml.model_names_for(CFG) == ("acme-private-1", None)  # le modèle de SA route, sans palier ni deep
        assert ml.SERVED.last("ship") == "vendor/config-ship-served"  # rien écrit par le tour BYOK
        assert ml.model_names_for(CFG)[0] != "acme-private-1"  # hors route : le registre du processus
    finally:
        ml.SERVED.clear()


def test_two_tenants_one_byok_each_sees_its_own_model_even_concurrently():
    from nokker.byok.context import turn_scope

    ml.SERVED.clear()
    ml.SERVED.record("ship", "vendor/shared-ship")
    seen: dict[str, tuple] = {}
    gate = threading.Barrier(2)

    def byok_tenant():
        with turn_scope(_route("acme-private-1")):
            gate.wait()
            ml.SERVED.record("ship", "acme-private-1")
            gate.wait()
            seen["byok"] = ml.model_names_for(CFG)

    def plain_tenant():
        gate.wait()
        gate.wait()
        seen["plain"] = ml.model_names_for(CFG)

    try:
        ts = [threading.Thread(target=byok_tenant), threading.Thread(target=plain_tenant)]
        [t.start() for t in ts]
        [t.join(10) for t in ts]
        assert seen["byok"] == ("acme-private-1", None)
        assert seen["plain"][0] is not None and "acme-private-1" not in str(seen["plain"])
    finally:
        ml.SERVED.clear()


def test_a_refused_client_route_has_no_model_line_and_a_thread_model_shows_its_own():
    from nokker.byok.context import turn_scope

    with turn_scope(_route(None)):
        assert ml.model_names_for(CFG) == (None, None)
    with turn_scope(_route("vendor/thread-chosen-model")):  # modèle choisi pour le fil : sa route aussi
        assert ml.model_names_for(CFG)[0] == "thread-chosen-model"


def test_the_client_model_line_stays_discreet():
    from nokker.byok.context import turn_scope

    for hostile in ("https://api.acme.example/v1", "10.1.2.3", "acme.internal.lan"):
        with turn_scope(_route(hostile)):
            assert ml.model_names_for(CFG) == (None, None)


# ── config ──

def test_model_names_default_empty_and_validated(tmp_path):
    assert NokkerConfig().model_names == {}
    for bad in ({"": "x"}, {"a": ""}, {"a": 3}, {3: "x"}, {"a": "x\ny"}, {"a": "x" * 500}, {f"k{i}": "v" for i in range(40)}):
        with pytest.raises(ValueError, match="model_names"):
            NokkerConfig(model_names=bad).check_model_names()
    NokkerConfig(model_names=NAMES).check_model_names()
    p = tmp_path / "c.yaml"
    p.write_text('model_names:\n  "a/b": "Nom (Éditeur)"\n', encoding="utf-8")
    assert load_config(p).model_names == {"a/b": "Nom (Éditeur)"}
    p.write_text('model_names:\n  "a/b": ""\n', encoding="utf-8")
    with pytest.raises(ValueError, match="model_names"):
        load_config(p)


def test_beta_config_names_the_two_models():
    # 21.12.2026 (décision du responsable) : le 397B est retiré de la bêta, palier lourd = DeepSeek V4.1 Flash.
    deepseek = "DeepSeek V4.1 Flash (DeepSeek)"
    cfg = load_config(Path(__file__).resolve().parents[2] / "deploy" / "beta" / "core-config.yaml")
    assert cfg.model_names == {"mistral/mistral5-nano-95b-a7b": NANO, "deepseek/deepseek-v4.1-flash": deepseek}
    assert ml.model_names_for(cfg, ml.ServedRegistry()) == (NANO, deepseek)
