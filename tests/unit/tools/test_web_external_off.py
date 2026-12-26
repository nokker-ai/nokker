"""Services externes du web (Exa, Parallel, Firecrawl, Keenable) éteints : la config livrée de Lokkal les coupe (25.12.2026).

Éteints, ni la requête d'une recherche ni l'adresse qu'une lecture directe n'a pas pu lire ne partent chez un tiers : un puits remplace
les quatre moteurs et ne doit recevoir AUCUN appel. Allumés (le choix de la personne, ou la bêta) : comportement d'avant."""
from pathlib import Path

import os
import pytest
import yaml

from nokker.api import server
from nokker.config import NokkerConfig
from nokker.tools import web as w
from nokker.tools.web import WebEngineError

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def sink(monkeypatch):
    """Les quatre moteurs de recherche ET d'extraction sont des puits qui notent chaque appel ; la lecture directe échoue (page JS)."""
    calls: list[tuple[str, str]] = []

    def searcher(name):
        return lambda client, q, limit, t: calls.append((name, q)) or [{"title": "x", "url": "https://e.test/", "snippet": "s"}]

    def extractor(name):
        return lambda client, u, t: calls.append((name, u)) or {"title": "t", "content": "texte"}

    monkeypatch.setattr(w, "_ENGINE_SEARCHERS", {n: searcher(n) for n in w._ALL_ENGINES})
    monkeypatch.setattr(w, "_ENGINE_EXTRACTORS", {n: extractor(n) for n in w._ALL_ENGINES})

    def direct_fails(url, timeout_s):
        raise WebEngineError("page JavaScript")

    monkeypatch.setattr(w, "_direct_extract", direct_fails)
    return calls


def _source(external: bool):
    cfg = NokkerConfig(web_search_enabled=True, web_external_engines=external)
    (src,) = server._web_sources_for(cfg)
    return src


def test_off_sends_nothing_to_the_four_services(sink):
    src = _source(False)
    assert [s.name for s in src.specs()] == ["web_fetch"]  # pas de web_search offert
    out = src.call("web_search", {"query": "météo Gex"}, None)  # même appelé de force : rien ne part
    assert out.is_error  # refusé : web_search n'existe pas sans service externe
    fetched = src.call("web_fetch", {"urls": ["https://exemple.test/page-js"]}, None)
    assert fetched.is_error  # la lecture directe a échoué et il n'y a PAS de repli
    src.close()
    assert sink == []


def test_off_still_reads_pages_directly(sink, monkeypatch):
    monkeypatch.setattr(w, "_direct_extract", lambda u, t: {"title": "Page", "content": "texte " * 50})
    src = _source(False)
    out = src.call("web_fetch", {"urls": ["https://exemple.test/page"]}, None)
    src.close()
    assert not out.is_error and "texte" in out.content and sink == []


def test_on_keeps_the_search_and_the_fallback(sink):
    src = _source(True)
    assert sorted(s.name for s in src.specs()) == ["web_fetch", "web_search"]
    src.call("web_search", {"query": "météo Gex"}, None)
    assert {n for n, _ in sink} == set(w._ALL_ENGINES)  # recherche : les quatre
    sink.clear()
    out = src.call("web_fetch", {"urls": ["https://exemple.test/page-js"]}, None)
    src.close()
    assert not out.is_error and [n for n, _ in sink] == ["exa"]  # repli : le premier moteur qui répond


def test_off_wins_over_engines_listed_and_search_disabled_stays_off(sink):
    cfg = NokkerConfig(web_search_enabled=True, web_external_engines=False, web_search_engines=["exa", "parallel"])
    (src,) = server._web_sources_for(cfg)
    src.call("web_fetch", {"urls": ["https://exemple.test/p"]}, None)
    src.close()
    assert sink == []
    assert server._web_sources_for(NokkerConfig(web_search_enabled=False, web_external_engines=True)) == []


def test_shipped_lokkal_config_is_closed_for_a_previous_version_and_carries_no_unknown_key():
    cfg = yaml.safe_load((ROOT / "deploy/lokkal/core-config.yaml").read_text(encoding="utf-8"))
    assert "web_external_engines" not in cfg  # clé inconnue des versions précédentes : jamais dans config.yaml
    assert cfg["web_search_enabled"] is False and cfg["previews_enabled"] is False
    assert NokkerConfig().web_external_engines is True  # la bêta et le noyau : comme avant


# ── config d'une version ANTÉRIEURE gardée par la mise à jour (le nouveau gabarit arrive en config.yaml.new) ──
OLD_CONFIG = ROOT / "tests/fixtures/lokkal/config-avant-services-web.yaml"


def _old_config(tmp_path, extra: str = ""):
    from nokker.config import load_config

    p = tmp_path / "config.yaml"
    p.write_text(OLD_CONFIG.read_text(encoding="utf-8") + extra, encoding="utf-8")
    return load_config(str(p))


def test_old_lokkal_config_as_is_turns_nothing_on(sink, tmp_path):
    """config.yaml d'avant ce lot TEL QUEL (web_search_enabled: true, sans web_external_engines ni previews_enabled ni provenance) : 0 envoi
    vers les quatre services, aperçus éteints, provenance stricte."""
    from nokker.api.previews_routes import register_previews_routes
    from nokker.qa import provenance

    text = OLD_CONFIG.read_text(encoding="utf-8")
    assert "web_search_enabled: true" in text and "web_external_engines" not in text and "previews_enabled" not in text
    cfg = _old_config(tmp_path)
    assert cfg.local is not None and cfg.web_search_enabled is True
    assert cfg.web_external_engines is False and cfg.previews_enabled is False
    assert register_previews_routes(cfg) is None
    assert provenance.state_of(provenance.settings_for(cfg)) == {
        "enabled": True, "strict": True, "allowlist_launders": False, "workspace_trusted": True}
    (src,) = server._web_sources_for(cfg)
    assert [s.name for s in src.specs()] == ["web_fetch"]
    src.call("web_search", {"query": "météo Gex"}, None)
    assert src.call("web_fetch", {"urls": ["https://exemple.test/page-js"]}, None).is_error
    src.close()
    assert sink == []


def test_a_person_who_wrote_web_search_enabled_true_still_gets_nothing_without_a_choice(sink, tmp_path):
    from nokker.config import load_config

    p = tmp_path / "c.yaml"
    p.write_text("web_search_enabled: true\nlocal: {}\n", encoding="utf-8")  # ce que la personne a écrit elle-même
    cfg = load_config(str(p))
    assert cfg.web_search_enabled is True and cfg.web_external_engines is False
    (src,) = server._web_sources_for(cfg)
    src.call("web_fetch", {"urls": ["https://exemple.test/page-js"]}, None)
    src.close()
    assert sink == []


def test_an_explicit_choice_is_respected_and_the_beta_default_is_unchanged(tmp_path):
    cfg = _old_config(tmp_path, "\nweb_external_engines: true\npreviews_enabled: true\n")
    assert cfg.web_external_engines is False and cfg.previews_enabled is True  # 9.48.2 : une clé vraie écrite à la main ne rouvre rien sur Lokkal
    assert NokkerConfig().web_external_engines is True and NokkerConfig().previews_enabled is True  # sans bloc local : comme avant
    assert NokkerConfig(local={}).web_external_engines is False and NokkerConfig(local={}).previews_enabled is False


# ── un REFUS de la garde ne déclenche JAMAIS le repli (choix OUI) : `_fetch_one`, `except UrlRefused` / `except SsrfBlocked` → retour sans moteur ──
@pytest.fixture
def sink_real_direct(monkeypatch):
    """Les quatre moteurs sont des puits ; la lecture directe est la VRAIE (garde SSRF, PII, secrets), sur des adresses qui ne font aucun accès réseau."""
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(w, "_ENGINE_EXTRACTORS", {n: (lambda c, u, t, n=n: calls.append((n, u)) or {"title": "t", "content": "x"})
                                                 for n in w._ALL_ENGINES})
    return calls


@pytest.mark.parametrize("url", [
    "http://10.1.2.3/page",                      # SSRF : privé
    "http://192.168.1.10/admin",                 # SSRF : privé
    "http://127.0.0.1:8080/",                    # SSRF : boucle locale
    "http://localhost/secret",                   # SSRF : boucle locale (nom)
    "http://100.100.1.1/",                       # SSRF : Tailscale (CGNAT)
    "http://169.254.169.254/latest/meta-data/",  # SSRF : adresse de métadonnées
    "http://[::1]/",                             # SSRF : boucle locale IPv6
    "ftp://exemple.test/fichier",                # schéma refusé
    "https://exemple.test/?mail=jean.dupont@exemple.ch",   # PII : courriel
    "https://exemple.test/?tel=%2B41791234567",             # PII : téléphone
    "https://exemple.test/CH9300762011623852957",           # PII : IBAN
    "https://u:p@exemple.test/page",                        # identifiants (garde d'adresse)
])
def test_a_refusal_never_triggers_the_fallback_even_when_the_choice_is_yes(sink_real_direct, url):
    src = _source(True)
    out = src.call("web_fetch", {"urls": [url]}, None)
    src.close()
    assert out.is_error and sink_real_direct == [], out.content


# ── règle 1 : sans choix, lecture directe en échec = « page non lue » ; règle 2 : avec le choix, le service est NOMMÉ ──
def test_off_and_direct_read_fails_says_page_not_read_and_sends_nothing(sink):
    from nokker.core import model_texts as mt
    src = _source(False)
    out = src.call("web_fetch", {"urls": ["https://exemple.test/page-js"]}, None)
    src.close()
    assert out.is_error and sink == []
    assert any(t in out.content for t in mt.WEB_PAGE_NOT_READ.values())
    assert "page JavaScript" in out.content  # le motif technique court suit


def test_the_page_not_read_text_is_the_one_hpc_froze():
    import json
    from nokker.core import model_texts as mt

    frozen = Path(__file__).with_name("lokkal-page-not-read.json")
    t = json.loads(frozen.read_text(encoding="utf-8"))
    assert t["en"] == mt.WEB_PAGE_NOT_READ["en"] and t["fr"] == mt.WEB_PAGE_NOT_READ["fr"]


def test_on_and_fallback_names_the_service_that_received_the_address(sink):
    from nokker.core import model_texts as mt

    src = _source(True)
    out = src.call("web_fetch", {"urls": ["https://exemple.test/page-js"]}, None)
    src.close()
    assert [n for n, _ in sink] == ["exa"]
    assert any(t.format(engine="Exa") in out.content for t in mt.WEB_READ_BY_EXTERNAL.values()), out.content


def test_a_direct_read_carries_no_external_notice(sink, monkeypatch):
    from nokker.core import model_texts as mt

    monkeypatch.setattr(w, "_direct_extract", lambda u, t: {"title": "Page", "content": "texte " * 50})
    src = _source(True)
    out = src.call("web_fetch", {"urls": ["https://exemple.test/page"]}, None)
    src.close()
    assert not any(t.split("{engine}")[0] in out.content for t in mt.WEB_READ_BY_EXTERNAL.values()) and sink == []


def test_only_web_py_knows_the_four_hosts():
    """Aucun autre fichier de nokker/ ne contient l'adresse d'un des quatre services : un outil ajouté plus tard ne contourne pas WebToolSource."""
    hosts = ("mcp.exa.ai", "search.parallel.ai", "api.firecrawl.dev", "api.keenable.ai")
    found = sorted(str(p.relative_to(ROOT)) for p in (ROOT / "nokker").rglob("*") if p.is_file() and p.suffix in (".py", ".json", ".yaml", ".yml", ".txt", ".md")
                   and any(h in p.read_text(encoding="utf-8", errors="ignore") for h in hosts))
    assert found == ["nokker/tools/web.py"], found


# ── TABLE clé × version × choix (Lokkal 9.48.2) : ce qui est offert ──
#   config.yaml web_search_enabled: false (écrit par l'installeur) + previews_enabled: false, NOKKER_WEB_EXTERNAL (.env, passé par le compose) :
#     9.45 (retour)  : web_search_enabled false coupe TOUT le web (ni recherche, ni lecture directe), aucun aperçu ; NOKKER_WEB_EXTERNAL ignoré.
#     9.48.2, non / absent : lecture directe de web_fetch (et des pièces jointes d'adresse) ; ni web_search ni repli ; aucun aperçu.
#     9.48.2, oui    : web_search + repli vers les quatre ; aperçus toujours éteints.
@pytest.mark.parametrize("env,external", [(None, False), ("0", False), ("1", False), ("oui", False), ("", False)])  # 9.48.2 : « 1 » ne rouvre rien
def test_lokkal_table_the_choice_lives_in_the_environment_and_beats_web_search_enabled(sink, monkeypatch, env, external):
    from nokker.config import load_config

    if env is None:
        monkeypatch.delenv("NOKKER_WEB_EXTERNAL", raising=False)
    else:
        monkeypatch.setenv("NOKKER_WEB_EXTERNAL", env)
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "c.yaml"
        p.write_text("web_search_enabled: false\npreviews_enabled: false\nlocal: {}\n", encoding="utf-8")  # ce que l'installeur écrit
        cfg = load_config(str(p))
    assert cfg.web_external_engines is external and cfg.previews_enabled is False
    (src,) = server._web_sources_for(cfg)  # JAMAIS vide : la lecture directe reste offerte
    assert sorted(s.name for s in src.specs()) == (["web_fetch", "web_search"] if external else ["web_fetch"])
    src.call("web_search", {"query": "météo Gex"}, None)
    out = src.call("web_fetch", {"urls": ["https://exemple.test/page-js"]}, None)
    src.close()
    assert ({n for n, _ in sink} == set(w._ALL_ENGINES) | {"exa"}) if external else sink == []
    assert (not out.is_error) if external else out.is_error


def test_lokkal_direct_read_works_with_web_search_enabled_false(sink, monkeypatch):
    monkeypatch.delenv("NOKKER_WEB_EXTERNAL", raising=False)
    monkeypatch.setattr(w, "_direct_extract", lambda u, t: {"title": "Page", "content": "texte " * 50})
    (src,) = server._web_sources_for(NokkerConfig(web_search_enabled=False, local={}))
    out = src.call("web_fetch", {"urls": ["https://exemple.test/page"]}, None)
    src.close()
    assert not out.is_error and "texte" in out.content and sink == []


def test_outside_lokkal_web_search_enabled_false_still_means_no_web_at_all():
    assert server._web_sources_for(NokkerConfig(web_search_enabled=False)) == []


# NOKKER_WEB_READ=0 (.env) : la personne a fermé TOUTE lecture web ; aucun « oui » aux services externes ne la rouvre.
@pytest.mark.parametrize("external", [None, "0", "1"])
def test_lokkal_web_read_zero_closes_every_web_source(sink, monkeypatch, external):
    monkeypatch.setenv("NOKKER_WEB_READ", "0")
    if external is None:
        monkeypatch.delenv("NOKKER_WEB_EXTERNAL", raising=False)
    else:
        monkeypatch.setenv("NOKKER_WEB_EXTERNAL", external)
    cfg = NokkerConfig(web_search_enabled=False, local={})
    assert server._web_sources_for(cfg) == []
    assert server.lokkal_web_read() is False and sink == []


@pytest.mark.parametrize("val", [None, "1", "", "oui"])
def test_lokkal_web_read_anything_but_zero_keeps_the_direct_read(sink, monkeypatch, val):
    monkeypatch.delenv("NOKKER_WEB_EXTERNAL", raising=False)
    if val is None:
        monkeypatch.delenv("NOKKER_WEB_READ", raising=False)
    else:
        monkeypatch.setenv("NOKKER_WEB_READ", val)
    (src,) = server._web_sources_for(NokkerConfig(web_search_enabled=False, local={}))
    assert [s.name for s in src.specs()] == ["web_fetch"]
    src.close()


def test_web_read_zero_is_ignored_outside_lokkal(sink, monkeypatch):
    monkeypatch.setenv("NOKKER_WEB_READ", "0")
    assert server.lokkal_web_read() is False  # lu seulement sur Lokkal : hors Lokkal le réglage reste web_search_enabled
    assert server._web_sources_for(NokkerConfig(web_search_enabled=True, web_search_engines=["exa"])) != []


# Chemin « rouvrir » annoncé à la personne : mettre NOKKER_WEB_READ=1 dans .env puis `docker compose -f <dir>/docker-compose.yml up -d`.
# Le vrai compose (config : même résolution que up -d, sans conteneur) donne l'environnement du conteneur du noyau ; le noyau le lit.
_REQUIRED = ("NOKKER_APP_PASSWORD NOKKER_APPROVALS_KEY NOKKER_GID NOKKER_HOST_WORKSPACE NOKKER_INSTANCE NOKKER_LOCAL_SECRET_KEY "
             "NOKKER_OWNER_PASSWORD NOKKER_PG_ADMIN_PASSWORD NOKKER_STATE_DIR NOKKER_UID NOKKER_VERSION").split()  # valeurs factices : compose les exige


_PATHS = ("NOKKER_STATE_DIR", "NOKKER_HOST_WORKSPACE")


def _core_env_after_compose(tmp_path, web_read_line):
    import json
    import shutil
    import subprocess

    docker = shutil.which("docker")
    if not docker:
        pytest.skip("docker absent")
    shutil.copy(Path(__file__).resolve().parents[3] / "deploy/lokkal/docker-compose.yml", tmp_path / "docker-compose.yml")
    (tmp_path / ".env").write_text("COMPOSE_PROJECT_NAME=t\n" + "".join(f"{k}={tmp_path if k in _PATHS else 1000 if k in ('NOKKER_UID', 'NOKKER_GID') else 'x'}\n" for k in _REQUIRED) + web_read_line, encoding="utf-8")
    r = subprocess.run([docker, "compose", "-f", str(tmp_path / "docker-compose.yml"), "config", "--format", "json"],
                       capture_output=True, text=True, timeout=60, env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)})
    if r.returncode != 0:
        pytest.fail("docker compose config : " + r.stderr[-300:])
    env = json.loads(r.stdout)["services"]["core"]["environment"]
    return {k: v for k, v in env.items() if k.startswith("NOKKER_WEB_")}


@pytest.mark.parametrize("line,expected", [("NOKKER_WEB_READ=0\n", False), ("NOKKER_WEB_READ=1\n", True), ("", True)])
def test_reopen_path_the_core_sees_what_env_says_after_compose_up(tmp_path, monkeypatch, line, expected):
    env = _core_env_after_compose(tmp_path, line)
    assert env.get("NOKKER_WEB_READ") == ("0" if line == "NOKKER_WEB_READ=0\n" else "1")
    monkeypatch.delenv("NOKKER_WEB_READ", raising=False)
    monkeypatch.setenv("NOKKER_WEB_READ", env["NOKKER_WEB_READ"])
    assert server.lokkal_web_read() is expected
    cfg = NokkerConfig(web_search_enabled=False, local={})
    assert (server._web_sources_for(cfg) != []) is expected


# ── 9.48.2 : TOUTES les combinaisons (clé vraie / fausse / absente × NOKKER_WEB_EXTERNAL 1 / 0 / absent × NOKKER_WEB_READ 1 / 0 / absent) :
# web_external_engines est FAUX sur Lokkal, web_search n'est jamais offert, 0 appel aux quatre hôtes ; web_fetch ne reste offert que si la lecture l'est.
@pytest.mark.parametrize("key", ["", "web_external_engines: true\n", "web_external_engines: false\n"])
@pytest.mark.parametrize("env", [None, "1", "0"])
@pytest.mark.parametrize("read", [None, "1", "0"])
def test_lokkal_never_offers_web_search_whatever_the_key_the_env_or_the_read_switch(sink, monkeypatch, tmp_path, caplog, key, env, read):
    from nokker.config import WEB_EXTERNAL_UNAVAILABLE, load_config

    for name, val in (("NOKKER_WEB_EXTERNAL", env), ("NOKKER_WEB_READ", read)):
        monkeypatch.delenv(name, raising=False) if val is None else monkeypatch.setenv(name, val)
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    p = tmp_path / "c.yaml"
    p.write_text("web_search_enabled: true\n" + key + "local: {}\n", encoding="utf-8")
    with caplog.at_level("WARNING"):
        cfg = load_config(str(p))
    assert cfg.web_external_engines is False
    asked = key.startswith("web_external_engines: true") or (env == "1" and key == "")  # une clé explicite fausse l'emporte sur l'environnement
    assert (WEB_EXTERNAL_UNAVAILABLE["en"] in caplog.text) is asked  # la ligne ne sort que si quelqu'un l'avait demandé
    sources = server._web_sources_for(cfg)
    names = {s.name for src in sources for s in src.specs()}
    assert "web_search" not in names and names <= {"web_fetch"}
    for src in sources:
        src.call("web_search", {"query": "météo Gex"}, None)
        src.call("web_fetch", {"urls": ["https://exemple.test/page-js"]}, None)
        src.close()
    assert sink == []
