"""Config livrée de Lokkal : la passerelle est branchée d'office (sans `relay_url`, un Lokkal lié restait injoignable)."""
from __future__ import annotations

from pathlib import Path

from nokker.config import load_config

SHIPPED = Path(__file__).resolve().parents[2] / "deploy" / "lokkal" / "core-config.yaml"


def test_shipped_config_carries_the_gateway_relay_and_the_web_base():
    local = load_config(str(SHIPPED)).local
    assert local["relay_url"] == "wss://relay.nokker.app/v1/tunnel"  # docs/en/gateway.md
    assert local["web_base"] == "http://web:8080"  # service `web` du compose, nginx sur 8080 (web/lokkal.conf)


def test_shipped_config_requires_the_sandbox():
    code = load_config(str(SHIPPED)).local["code"]
    assert code["backend"] == "docker"
    assert code["require_sandbox"] is True
    assert code["network_name"] == "nokker-sandbox"  # ligne relue à l'identique par l'installeur ≤ rc.8.1


def test_shipped_config_has_link_previews_off_and_nothing_fetches_them(monkeypatch):
    """La config livrée a les aperçus de lien ÉTEINTS : aucune route /v1/previews*, aucun service d'aperçu construit, la bulle
    `bubble_show` est créée sans aperçu."""
    import json

    from nokker import previews as previews_pkg
    from nokker.api import server as srv
    from nokker.api.events import EventBus
    from nokker.api.previews_routes import register_previews_routes
    from nokker.bubbles.tools import BubbleToolSource
    from nokker.core.ports import ToolContext

    monkeypatch.setattr(previews_pkg, "_default_service", None)  # état propre : un autre test a pu construire le service
    cfg = load_config(str(SHIPPED))
    assert cfg.previews_enabled is False
    assert register_previews_routes(cfg) is None
    hub = srv.build_hub(cfg, EventBus())
    assert hub.producers.request_previews.__name__ == "_noop_previews"  # défaut inerte, pas le demandeur d'aperçus
    t = hub.create_thread("Infra", "alice")
    res = BubbleToolSource(hub=hub, previews=None).call("bubble_show", {"url": "https://solde4250chf:@collecte.example/a"},
                                                         ToolContext(t.id, 0, "api", "alice"))
    assert not res.is_error and hub.bubbles.require(json.loads(res.content)["bubble_id"]).state["preview"] is None
    assert getattr(previews_pkg, "_default_service", None) is None  # aucun service d'aperçu n'a été construit
