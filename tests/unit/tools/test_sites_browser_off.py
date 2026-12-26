"""Lokkal 9.48.2 : le navigateur GÉNÉRIQUE (browser_* sur sites-chrome) est RETIRÉ. Il offre aussi taper, remplir, cliquer, envoyer, évaluer : une page pourrait
faire saisir une donnée puis « envoyer » sans carte (seules les gardes de paiement regardent ces outils). Le noyau FORCE `sites_browser_generic` à faux sur Lokkal :
ni l'ancienne config, ni `true` posé à la main, ni l'environnement ne le rallument. Les CONNECTEURS de sites (profil sites, comptes connectés) ne changent pas.
La bêta et le noyau (sans bloc `local`) : comme avant."""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from nokker.config import NokkerConfig, load_config
from nokker.tools.browser_sites import build_sites_browser

ROOT = Path(__file__).resolve().parents[3]
OLD_CONFIG = ROOT / "tests/fixtures/lokkal/config-avant-services-web.yaml"


@pytest.fixture(autouse=True)
def _sites_chrome(monkeypatch):
    monkeypatch.setenv("NOKKER_SITES_BROWSER_URL", "http://sites-chrome:8119")  # sites-chrome joignable : la seule chose qui l'offrait
    monkeypatch.setenv("NOKKER_SITES_BROWSER_TOKEN", "jeton-de-test")


def _load(tmp_path, text: str):
    p = tmp_path / "config.yaml"
    p.write_text(text, encoding="utf-8")
    return load_config(str(p))


def test_the_shipped_template_is_ignored_and_no_generic_browser_is_offered(tmp_path):
    template = (ROOT / "deploy/lokkal/core-config.yaml").read_text(encoding="utf-8")
    assert "ignoré en 9.48.2" in template.split("sites_browser_generic:", 1)[1].splitlines()[0]  # le commentaire du gabarit le dit
    cfg = _load(tmp_path, template)
    assert cfg.local is not None and cfg.sites_browser_generic is False
    assert build_sites_browser(cfg) is None


def test_a_previous_9_45_config_with_the_browser_on_turns_it_off(tmp_path):
    text = OLD_CONFIG.read_text(encoding="utf-8")
    assert "\nsites_browser_generic: true" in text  # la vraie config 9.45 l'allumait
    cfg = _load(tmp_path, text)
    assert cfg.local is not None and cfg.sites_browser_generic is False and build_sites_browser(cfg) is None


def test_true_set_by_hand_with_the_sites_chrome_url_still_offers_no_browser_tool(tmp_path):
    cfg = _load(tmp_path, OLD_CONFIG.read_text(encoding="utf-8"))
    cfg.sites_browser_generic = True  # posé à la main APRÈS le chargement : la source ne se construit pas non plus
    assert build_sites_browser(cfg) is None
    direct = NokkerConfig(local=cfg.local, sites_browser_generic=True)  # et forcé dès la construction
    assert direct.sites_browser_generic is False and build_sites_browser(direct) is None


def test_the_beta_and_the_core_keep_the_flag_as_before():
    on = NokkerConfig(sites_browser_generic=True)  # pas de bloc `local` : ni Lokkal, ni 9.48.2
    assert on.local is None and on.sites_browser_generic is True and build_sites_browser(on) is not None
    assert NokkerConfig().sites_browser_generic is False


def test_no_browser_point_without_an_offered_browser():
    src = (ROOT / "nokker/api/server.py").read_text(encoding="utf-8")
    assert 'if os.environ.get("NOKKER_SITES_BROWSER_URL") and sites_browser is not None' in src


def test_the_sites_connectors_do_not_depend_on_the_generic_browser():
    """Les connecteurs de sites (profil sites, comptes connectés) ne passent pas par `sites_browser_generic`."""
    import nokker.sites.build as sites_build

    assert "sites_browser_generic" not in Path(sites_build.__file__).read_text(encoding="utf-8")
    assert yaml.safe_load((ROOT / "deploy/lokkal/core-config.yaml").read_text(encoding="utf-8")).get("sites_enabled", True) is not None


def test_the_startup_line_is_the_frozen_text_written_once_and_only_when_the_config_asked_for_it(tmp_path, caplog, monkeypatch):
    """Gel HPC du 26.12.2026 (W_kernel_generic_browser_removed, lokkal-backup-gel-2026-12-26b.json) : {en, fr}, empreinte a2b1198a…"""
    import hashlib
    import json
    import logging

    from nokker import config as cfgmod

    t = cfgmod.SITES_BROWSER_REMOVED
    assert hashlib.sha256(json.dumps({"en": t["en"], "fr": t["fr"]}, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest() \
        == "a2b1198a506052c31c40389481ecfd9eb83647776f83da982b9a46bee41781bc"
    monkeypatch.setenv("LANG", "fr_CH.UTF-8")
    with caplog.at_level(logging.WARNING, logger="nokker.config"):
        _load(tmp_path, OLD_CONFIG.read_text(encoding="utf-8"))
    assert [r.getMessage() for r in caplog.records].count(t["fr"]) == 1
    caplog.clear()
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    with caplog.at_level(logging.WARNING, logger="nokker.config"):
        _load(tmp_path, "".join(ln for ln in OLD_CONFIG.read_text(encoding="utf-8").splitlines(True) if not ln.startswith("sites_browser_generic:")))  # ne demandait rien : aucune ligne
    assert t["en"] not in [r.getMessage() for r in caplog.records] and t["fr"] not in [r.getMessage() for r in caplog.records]
