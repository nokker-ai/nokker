"""Lien de compte Lokkal pris en compte SANS redémarrage (recette rc.8) : tunnel de la passerelle lancé à l'approbation
(une seule fois, arrêté au retrait du lien, `web_base` transmis) et clé du lien utilisée tout de suite par Ship, Deep,
le petit palier et les juges du Router. La clé n'apparaît dans aucune réponse ni aucun journal."""
from __future__ import annotations

import asyncio
import json
import logging
import threading
from pathlib import Path

import httpx
import pytest
from cryptography.fernet import Fernet

from nokker.api.server import build_kernel, default_model_applier, link_endpoint
from nokker.config import load_config
from nokker.core.turn import Tier
from nokker.local.api import LocalApi
from nokker.local.setup import LocalLink, LocalSetup, LocalVault
from nokker.local.tunnel import Tunnel

KEY = "rk-LINK-0123456789abcdef"
TOKEN = "mt-MACHINE-0123456789abcdef"
RELAY = "wss://relay.nokker.app/v1/tunnel"
SHIPPED = Path(__file__).resolve().parents[2] / "deploy" / "lokkal" / "core-config.yaml"


def _cloud(req: httpx.Request) -> httpx.Response:
    if req.url.path == "/v1/link/device":
        return httpx.Response(200, json={"device_code": "dc", "user_code": "ABCD-1234",
                                         "verification_uri": "https://app.nokker.ai/link", "expires_in": 600,
                                         "interval": 5})
    if req.url.path == "/v1/link/token":
        return httpx.Response(200, json={"state": "approved", "api_key": KEY, "machine_token": TOKEN,
                                         "relay_host": "atelier.nokker.app", "machine_id": "m1", "account": "us_abc",
                                         "inference_base": INFERENCE})
    if req.url.path == "/v1/gateway/machine":
        return httpx.Response(200, json={"pages_public": False})
    return httpx.Response(200, json={})


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setenv("NOKKER_LOCAL_SECRET_KEY", Fernet.generate_key().decode())
    monkeypatch.delenv("ROUTER_KEY", raising=False)
    root = tmp_path / "projets"
    root.mkdir()
    a = LocalApi.from_config({"state_dir": str(tmp_path / "etat"), "token_path": str(tmp_path / "tok"),
                              "code": {"roots": [str(root)], "backend": "local"}}, port=8742)
    a.setup = LocalSetup(state_path=tmp_path / "setup.json", vault=LocalVault(tmp_path / "vault.bin"), detect=lambda: [])
    a.link = LocalLink(setup=a.setup, client=httpx.Client(transport=httpx.MockTransport(_cloud)))
    return a


@pytest.fixture
def fake_tunnels(monkeypatch):
    """Pas de réseau : `start` ouvre un fil qui vit jusqu'à `stop`, comme le vrai tunnel (jamais deux en marche)."""
    started: list[Tunnel] = []

    def start(self: Tunnel) -> None:
        started.append(self)
        self._thread = threading.Thread(target=self._stop.wait, daemon=True)
        self._thread.start()

    monkeypatch.setattr(Tunnel, "start", start)
    return started


def _approve(api: LocalApi) -> dict:
    auth = f"Bearer {api.token}"
    assert api.handle("POST", "/v1/local/link/start", auth, {})[0] == 200
    status, body = api.handle("GET", "/v1/local/link/status", auth, {})
    assert status == 200 and body["state"] == "approved"
    return body


# ── tunnel ──

def test_tunnel_starts_when_the_link_is_approved_without_restart(api, fake_tunnels):
    api.tunnel_args = (RELAY, "http://127.0.0.1:8742", "http://web:8080")
    assert api.tunnel is None  # démarrage non lié : pas de tunnel
    _approve(api)
    [t] = fake_tunnels
    assert t is api.tunnel and t.running
    assert (t.url, t.local_base, t.web_base, t.machine_token) == (RELAY, "http://127.0.0.1:8742", "http://web:8080",
                                                                  TOKEN)
    assert api.relay_host == "atelier.nokker.app"


def test_no_second_tunnel_while_one_runs(api, fake_tunnels):
    api.tunnel_args = (RELAY, "http://127.0.0.1:8742", None)
    _approve(api)
    first = api.tunnel
    auth = f"Bearer {api.token}"
    for _ in range(3):  # le client sonde l'état tant que la page est ouverte : déjà lié, rien de relancé
        assert api.handle("GET", "/v1/local/link/status", auth, {})[1]["state"] == "approved"
    api.link_approved()  # même un second signal d'approbation
    assert api.start_tunnel(*api.tunnel_args) is False
    assert fake_tunnels == [first] and api.tunnel is first


def test_tunnel_stops_when_the_link_is_removed_and_restarts_on_a_new_link(api, fake_tunnels):
    api.tunnel_args = (RELAY, "http://127.0.0.1:8742", None)
    _approve(api)
    first = api.tunnel
    assert api.handle("DELETE", "/v1/local/link", f"Bearer {api.token}", {})[1] == {"state": "unlinked"}
    assert first._stop.is_set() and not first.running and first.state == "down"
    assert api.tunnel is None and api.relay_host is None
    first._thread.join(2)
    assert not first._thread.is_alive()
    _approve(api)  # nouveau lien : nouveau tunnel
    assert len(fake_tunnels) == 2 and api.tunnel is fake_tunnels[1] and api.tunnel.running


def test_no_tunnel_without_a_configured_relay(api, fake_tunnels):
    _approve(api)  # `local.relay_url` absent : aucune passerelle, rien ne part
    assert fake_tunnels == [] and api.tunnel is None


def test_stop_closes_an_open_connection():
    class WS:
        closed = False

        async def close(self):
            self.closed = True

    async def run():
        t = Tunnel(url=RELAY, machine_token="x", local_base="http://x")
        t._loop, t._ws, t.state = asyncio.get_running_loop(), WS(), "up"
        t.stop()
        await asyncio.sleep(0.05)
        return t

    t = asyncio.run(run())
    assert t._ws.closed and t.state == "down"


def test_tunnel_sends_non_api_paths_to_web_base():
    """Un GET / du navigateur sur <nom>.nokker.app va à l'interface web, /v1 et /healthz au noyau."""
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(str(req.url))
        return httpx.Response(200, content=b"ok")

    class WS:
        async def send(self, raw):
            pass

    async def run(web_base):
        t = Tunnel(url=RELAY, machine_token="x", local_base="http://core:8742", web_base=web_base)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            for path in ("/", "/assets/app.js", "/v1/local/sessions", "/healthz"):
                await t._forward(WS(), client, 1, {"method": "GET", "path": path, "headers": []}, b"")

    asyncio.run(run("http://web:8080"))
    assert seen == ["http://web:8080/", "http://web:8080/assets/app.js", "http://core:8742/v1/local/sessions",
                    "http://core:8742/healthz"]
    seen.clear()
    asyncio.run(run(None))  # sans web_base (config sans `local.web_base`) : tout part au noyau, d'où le 401
    assert set(u.split("/")[2] for u in seen) == {"core:8742"}


# ── clé d'inférence du lien ──

INFERENCE = "https://app.nokker.ai/v1/inference"  # `inference_base` rendu par nokker.ai au lien
ROUTER = "https://router.sokkan.ch/v1"


def _real_kernel(monkeypatch, caplog=None):
    """Noyau de `build_kernel` sur la config livrée : Ship, Deep, petit palier, reviewer et advisor RÉELS, tels que
    `serve` les a avant tout lien (ROUTER_KEY vide : paliers sans clé, juges sans clé)."""
    monkeypatch.delenv("ROUTER_KEY", raising=False)
    cfg = load_config(str(SHIPPED))
    cfg.pg_dsn_env = "TEST_NOKKER_ABSENT_DSN_VAR"
    cfg.mcp_tool_servers = []
    return cfg, build_kernel(cfg)


def _endpoint_fn(api):
    return lambda: link_endpoint(api.setup.state, api.setup.vault.get)


def _assert_all_on_the_link(kernel, cfg, base=INFERENCE):
    """Ship, Deep, petit palier, reviewer, advisor : base ET clé du lien (la clé du lien est refusée par le Router)."""
    for tier in (Tier.SHIP, Tier.DEEP, Tier.SMALL):
        assert (kernel.providers[tier].base_url, kernel.providers[tier].api_key) == (base, KEY), tier
    assert kernel.providers[Tier.SMALL].model == cfg.tiers["small"].model
    for role in (kernel.reviewer, kernel.advisor):  # l'avis de carte est kernel.advisor (une seule instance)
        assert (role.transport.base_url, role.transport.api_key) == (base, KEY)
        assert role.transport.model == cfg.judge.model  # le juge garde son modèle de la config


def test_hot_link_gives_the_link_endpoint_to_ship_small_and_both_judges(api, monkeypatch):
    cfg, kernel = _real_kernel(monkeypatch)
    assert kernel.reviewer.transport.api_key == "" and kernel.advisor.transport.api_key == ""
    assert kernel.reviewer.transport.base_url == ROUTER  # config livrée : le Router
    api.on_default_model = default_model_applier(cfg, kernel, _endpoint_fn(api))
    _approve(api)
    _assert_all_on_the_link(kernel, cfg)


def test_already_linked_startup_gives_the_link_endpoint_to_judges_too(api, monkeypatch):
    """Redémarrage d'un Lokkal déjà lié : `serve` appelle l'applier avec le défaut du coffre."""
    api.setup.vault.put("router", KEY)
    api.setup.state.update({"default": "router", "inference_base": INFERENCE})
    cfg, kernel = _real_kernel(monkeypatch)
    use = default_model_applier(cfg, kernel, _endpoint_fn(api))
    chosen = api.setup.provider_for_default()
    assert chosen[:2] == (INFERENCE, KEY)
    use(*chosen)
    _assert_all_on_the_link(kernel, cfg)


def test_old_link_without_inference_base_keeps_the_router(api, monkeypatch):
    api.setup.vault.put("router", KEY)
    api.setup.state["default"] = "router"
    cfg, kernel = _real_kernel(monkeypatch)
    default_model_applier(cfg, kernel, _endpoint_fn(api))(*api.setup.provider_for_default())
    _assert_all_on_the_link(kernel, cfg, base=ROUTER)


def test_env_router_key_wins_over_the_link_for_small_and_judges(api, monkeypatch):
    api.setup.vault.put("router", KEY)
    api.setup.state.update({"default": "router", "inference_base": INFERENCE})
    cfg, kernel = _real_kernel(monkeypatch)
    monkeypatch.setenv("ROUTER_KEY", "env-key-0123456789")
    default_model_applier(cfg, kernel, _endpoint_fn(api))(*api.setup.provider_for_default())
    assert kernel.providers[Tier.SHIP].api_key == KEY  # le défaut choisi (le lien) sert Ship et Deep, comme avant
    assert (kernel.providers[Tier.SMALL].base_url, kernel.providers[Tier.SMALL].api_key) == (ROUTER,
                                                                                            "env-key-0123456789")
    for role in (kernel.reviewer, kernel.advisor):
        assert (role.transport.base_url, role.transport.api_key) == (ROUTER, "env-key-0123456789")


def test_judges_follow_the_link_when_the_default_is_another_endpoint(api, monkeypatch):
    api.setup.vault.put("router", KEY)
    api.setup.state["inference_base"] = INFERENCE
    cfg, kernel = _real_kernel(monkeypatch)
    default_model_applier(cfg, kernel, _endpoint_fn(api))("https://byok.example/v1", "byok-key-0123456789", "autre")
    assert kernel.providers[Tier.SHIP].api_key == "byok-key-0123456789" and Tier.SMALL not in kernel.providers
    for role in (kernel.reviewer, kernel.advisor):  # juge de la config : le lien, pas la clé de l'autre point
        assert (role.transport.base_url, role.transport.api_key) == (INFERENCE, KEY)


def test_link_endpoint():
    get = lambda name: KEY if name == "router" else None  # noqa: E731
    assert link_endpoint({"inference_base": INFERENCE}, get) == (INFERENCE, KEY)
    assert link_endpoint({}, get) == (ROUTER, KEY)
    assert link_endpoint({}, lambda name: None) is None


def test_no_missing_key_warning_in_lokkal_config_and_one_when_still_keyless(api, monkeypatch, caplog):
    caplog.set_level(logging.WARNING)
    cfg, kernel = _real_kernel(monkeypatch)  # build_kernel : la clé du lien n'est pas encore lue
    assert "sans clé du juge" not in caplog.text
    api.setup.vault.put("router", KEY)
    api.setup.state.update({"default": "router", "inference_base": INFERENCE})
    default_model_applier(cfg, kernel, _endpoint_fn(api))(*api.setup.provider_for_default())
    assert all(r.transport.api_key for r in (kernel.reviewer, kernel.advisor))  # `serve` n'a rien à avertir


def test_non_lokkal_config_still_warns_without_a_judge_key(monkeypatch, caplog):
    caplog.set_level(logging.WARNING)
    monkeypatch.delenv("ROUTER_KEY", raising=False)
    cfg = load_config(str(SHIPPED))
    cfg.local = {}
    cfg.pg_dsn_env = "TEST_NOKKER_ABSENT_DSN_VAR"
    cfg.mcp_tool_servers = []
    build_kernel(cfg)
    assert "judge_review sans clé du juge" in caplog.text and "judge_advice sans clé du juge" in caplog.text


# ── la clé ne fuit pas ──

def test_the_link_key_never_leaks(api, fake_tunnels, caplog, monkeypatch):
    caplog.set_level(logging.DEBUG)
    api.tunnel_args = (RELAY, "http://127.0.0.1:8742", None)
    cfg = load_config(str(SHIPPED))
    api.on_default_model = default_model_applier(cfg, _real_kernel(monkeypatch)[1], _endpoint_fn(api))
    auth = f"Bearer {api.token}"
    body = _approve(api)
    outputs = [json.dumps(body), json.dumps(api.handle("GET", "/v1/local/setup", auth, {})[1]),
               json.dumps(api.handle("GET", "/v1/local/link/status", auth, {})[1]), caplog.text]
    for out in outputs:
        assert KEY not in out and TOKEN not in out
    names = dict((v, n) for n, v in api.vault.known.items_by_length_desc())
    assert names[KEY] == "nokker:router" and names[TOKEN] == "nokker:machine_token"  # caviardée sans attendre 30 s


def test_a_failing_effect_does_not_break_the_link_nor_log_the_key(api, caplog):
    caplog.set_level(logging.DEBUG)

    def boom(*a):
        raise RuntimeError(f"échec avec {a[1]}")  # une erreur qui porterait la clé

    api.on_default_model = boom
    body = _approve(api)
    assert body["state"] == "approved" and KEY not in caplog.text
    assert "RuntimeError" in caplog.text and api.setup.vault.get("router") == KEY


# ── modèle des paliers une fois lié (05.11 : le setup figeait le 397B sur Ship ET Deep) ──


def test_link_without_chosen_model_keeps_the_config_tiers_ship_27b_and_deep_nano(api, monkeypatch):
    """Lien du compte, aucun modèle choisi : Nina sur Ship (27B de la config livrée), Deep (Mistral 5 Nano, le 397B est retiré) en escalade, chacun
    sur le point d'accès et la clé du lien ; le setup affiche le modèle de Ship, et reste utilisable."""
    api.setup.vault.put("router", KEY)
    api.setup.state.update({"default": "router", "inference_base": INFERENCE})
    cfg, kernel = _real_kernel(monkeypatch)
    assert (cfg.tiers["ship"].model, cfg.tiers["deep"].model) == ("qwen/qwen3.8-27b", "mistral/mistral5-nano-95b-a7b")
    chosen = api.setup.provider_for_default()
    assert chosen == (INFERENCE, KEY, "")
    default_model_applier(cfg, kernel, _endpoint_fn(api))(*chosen)
    assert kernel.providers[Tier.SHIP].model == "qwen/qwen3.8-27b"
    assert kernel.providers[Tier.DEEP].model == "mistral/mistral5-nano-95b-a7b"
    _assert_all_on_the_link(kernel, cfg)
    assert api.setup.usable()
    api.setup.router_default = cfg.tiers["ship"].model
    assert api.setup.view()["models"]["router"]["model"] == "qwen/qwen3.8-27b"


def test_explicit_router_model_still_serves_both_tiers(api, monkeypatch):
    api.setup.vault.put("router", KEY)
    api.setup.state.update({"default": "router", "inference_base": INFERENCE, "router_model": "qwen/autre"})
    cfg, kernel = _real_kernel(monkeypatch)
    default_model_applier(cfg, kernel, _endpoint_fn(api))(*api.setup.provider_for_default())
    assert kernel.providers[Tier.SHIP].model == kernel.providers[Tier.DEEP].model == "qwen/autre"
    assert api.setup.view()["models"]["router"]["model"] == "qwen/autre"


def test_after_unlink_on_the_account_side_the_local_link_status_learns_it_and_the_tunnel_stops(api, fake_tunnels):
    """Recette E (06.12) : après « Délier » côté compte, le Lokkal local affichait encore link/status « approved ». Le contrôle du jeton de machine
    (GET /v1/gateway/machine → 401/403/404) ou la fermeture 4003 du relais le retire : « unlinked », coffre vidé, tunnel arrêté."""
    api.tunnel_args = (RELAY, "http://127.0.0.1:8742", None)
    _approve(api)
    first = api.tunnel
    api.link.CHECK_EVERY_S = 0.0
    assert api.handle("GET", "/v1/local/link/status", f"Bearer {api.token}", {})[1]["state"] == "approved"  # nokker.ai répond 200 : lien gardé
    state = {"code": 200, "body": {}}

    def revoked(req):
        if req.url.path == "/v1/gateway/machine":
            return httpx.Response(state["code"], json=state["body"]) if isinstance(state["body"], dict) else \
                httpx.Response(state["code"], text=state["body"], headers={"content-type": "text/html"})
        return _cloud(req)

    status = lambda: api.handle("GET", "/v1/local/link/status", f"Bearer {api.token}", {})[1]  # noqa: E731
    api.link.client = httpx.Client(transport=httpx.MockTransport(revoked))
    state["code"] = 503
    assert status()["state"] == "approved"  # panne de nokker.ai : RIEN n'est conclu
    for code, body in ((401, {}), (403, "<html>Cloudflare</html>"), (404, "<html>404 default backend</html>"),
                       (401, {"error": {"message": "jeton de machine requis"}}), (401, {"error": {"code": "autre"}})):
        state["code"], state["body"] = code, body  # ni HTML d'ingress, ni JSON sans code reconnu : jamais une révocation
        for _ in range(3):
            assert status()["state"] == "approved", (code, body)
    state["code"], state["body"] = 401, {"error": {"code": "machine_unknown"}}  # « Délier » : le noyau le dit explicitement
    assert status()["state"] == "approved"  # 1ʳᵉ réponse : annoncée, lien gardé
    state["code"], state["body"] = 200, {}
    assert status()["state"] == "approved" and api.link._revoke_seen is None  # une réponse saine annule l'annonce
    state["code"], state["body"] = 401, {"error": {"code": "machine_revoked"}}
    assert status()["state"] == "approved"
    out = status()  # 2ᵉ réponse explicite, au contrôle suivant : confirmée
    assert out["state"] == "unlinked" and out["revoked"] is True
    assert "router" not in api.setup.vault.names() and api.setup.vault.get("machine_token") is None
    kept = [n for n in api.setup.vault.names() if ".revoked-" in n]
    assert sorted(n.split(".revoked-")[0] for n in kept) == ["link_state", "machine_token", "router"]  # l'ancien lien est gardé à part
    assert status()["state"] == "unlinked"
    api.machine_revoked()  # le relais l'a dit aussi (4003) : idempotent, le tunnel s'arrête
    assert api.tunnel is None and first._stop.is_set()


def kept_names(api) -> list[str]:
    return [n for n in api.setup.vault.names() if ".revoked-" in n]


def test_a_confirmed_revocation_keeps_the_old_link_and_one_command_restores_it_and_reconnects(api, fake_tunnels):
    """L'ancien lien n'est pas détruit : clé, jeton ET compte / relais / machine / clés publiques sont gardés ; `POST /v1/local/link/restore`
    les remet et relance le tunnel avec le même jeton."""
    api.tunnel_args = (RELAY, "http://127.0.0.1:8742", None)
    _approve(api)
    before = {k: api.setup.state.get(k) for k in ("account", "relay_host", "machine_id", "inference_base", "jwks")}
    token, router = api.setup.vault.get("machine_token"), api.setup.vault.get("router")
    assert before["account"] and token and router
    api.link.CHECK_EVERY_S = 0.0

    def gone(req):
        if req.url.path == "/v1/gateway/machine":
            return httpx.Response(401, json={"error": {"code": "machine_revoked"}})
        return _cloud(req)

    api.link.client = httpx.Client(transport=httpx.MockTransport(gone))
    status = lambda: api.handle("GET", "/v1/local/link/status", f"Bearer {api.token}", {})[1]  # noqa: E731
    assert status()["state"] == "approved"
    assert status()["state"] == "unlinked" and api.setup.state.get("account") is None
    api.machine_revoked()  # le tunnel, lui, a vu le même refus explicite deux fois et s'est arrêté
    assert len(kept_names(api)) == 3  # idempotent : pas de seconde copie vide
    auth = f"Bearer {api.token}"
    api.link.client = httpx.Client(transport=httpx.MockTransport(_cloud))  # nokker.ai accepte de nouveau la machine
    assert api.handle("POST", "/v1/local/link/restore", auth, {})[1]["restored"] is True
    assert kept_names(api) == []  # le jeton est actif : plus aucune copie au coffre
    assert api.handle("POST", "/v1/local/link/restore", auth, {})[1]["restored"] is False  # déjà actif : rien de plus
    assert api.setup.vault.get("machine_token") == token and api.setup.vault.get("router") == router
    assert {k: api.setup.state.get(k) for k in before} == before
    assert api.tunnel is not None and api.tunnel.machine_token == token and api.tunnel.running  # reconnecté
    assert len(fake_tunnels) == 2


def test_restore_is_refused_while_nokker_ai_still_refuses_the_machine(api, fake_tunnels):
    api.tunnel_args = (RELAY, "http://127.0.0.1:8742", None)
    _approve(api)
    api.link.CHECK_EVERY_S = 0.0

    def gone(req):
        if req.url.path == "/v1/gateway/machine":
            return httpx.Response(401, json={"error": {"code": "machine_revoked"}})
        return _cloud(req)

    api.link.client = httpx.Client(transport=httpx.MockTransport(gone))
    status = lambda: api.handle("GET", "/v1/local/link/status", f"Bearer {api.token}", {})[1]  # noqa: E731
    status()
    assert status()["state"] == "unlinked"
    out = api.handle("POST", "/v1/local/link/restore", f"Bearer {api.token}", {})[1]
    assert out["restored"] is False and "révoquée" in out["reason"]
    assert api.setup.vault.get("router") is None and len(kept_names(api)) == 3  # rien remis, rien perdu


def test_restore_without_any_kept_link_says_so(api):
    out = api.handle("POST", "/v1/local/link/restore", f"Bearer {api.token}", {})[1]
    assert out["restored"] is False and out["state"] == "unlinked"


def test_a_revoked_close_code_from_the_relay_runs_the_revocation_callback_once_and_stops_retrying(monkeypatch):
    websockets = pytest.importorskip("websockets")
    called = []
    tunnel = Tunnel(url="wss://x.invalid/v1/tunnel", machine_token="t", local_base="http://127.0.0.1:1", on_revoked=lambda: called.append(1))
    monkeypatch.setattr("nokker.local.tunnel.REVOKE_CONFIRM_S", 0.0)
    monkeypatch.setattr("nokker.local.tunnel.random.uniform", lambda a, b: 0.0)
    monkeypatch.setattr("nokker.local.tunnel.asyncio.sleep", _no_sleep)

    class Closed(Exception):
        rcvd = type("R", (), {"code": 4003, "reason": "machine ou nom plus valable"})()

    async def run():
        async def boom(*a, **k):
            raise Closed()

        class Conn:
            async def __aenter__(self):
                raise Closed()

            async def __aexit__(self, *a):
                return False

        orig = websockets.connect
        websockets.connect = lambda *a, **k: Conn()
        try:
            await asyncio.wait_for(tunnel._run(), 5)
        finally:
            websockets.connect = orig

    asyncio.run(run())
    assert called == [1] and tunnel._stop.is_set() and tunnel.state == "down"


def test_factory_defaults_no_longer_point_at_the_retired_397b():
    """Le 397B est retiré (21.12) : ni le palier Deep d'usine, ni le modèle du routeur de delegate ne le visent ;
    `prices.yaml` le garde (historique de facturation)."""
    from nokker.config import NokkerConfig
    from nokker.tools.delegate import ROUTER_MODEL

    assert NokkerConfig().tiers["deep"].model == "mistral/mistral5-nano-95b-a7b"
    assert ROUTER_MODEL == "mistral/mistral5-nano-95b-a7b"


def test_no_factory_config_mentions_the_retired_397b():
    """Aucune config livrée (Lokkal, bêta, Helm) ni défaut du code ne vise ni ne cite le 397B retiré ; `prices.yaml` le garde
    exprès (historique de facturation). Le Nano est le défaut d'usine : rien ne part chez Azure Global sur un Lokkal neuf."""
    from pathlib import Path

    root = Path(__file__).parents[2]
    shipped = [root / "deploy/lokkal/core-config.yaml", root / "deploy/beta/core-config.yaml", root / "deploy/helm/nokker/values.yaml",
               root / "nokker/config.py", root / "nokker/tools/delegate.py"]
    assert [p.name for p in shipped if "397b" in p.read_text(encoding="utf-8").lower()] == []
    import yaml

    lokkal = yaml.safe_load((root / "deploy/lokkal/core-config.yaml").read_text(encoding="utf-8"))
    assert lokkal["tiers"]["deep"]["model"] == lokkal["judge"]["model"] == "mistral/mistral5-nano-95b-a7b"


def test_tier_sampling_survives_the_account_link(api, monkeypatch):
    """Panne silencieuse (22.12) : `tiers.<nom>.sampling` était perdu quand les paliers passaient par le lien du compte
    (Lokkal) : le corps envoyé n'avait plus ni `min_p` ni la température du palier."""
    api.setup.vault.put("router", KEY)
    api.setup.state.update({"default": "router", "inference_base": INFERENCE})
    cfg, kernel = _real_kernel(monkeypatch)
    want = {"ship": {"temperature": 0.3, "min_p": 0.005}, "deep": {"temperature": 0.6}, "small": {"min_p": 0.01}}
    for name, sampling in want.items():
        cfg.tiers[name].sampling = dict(sampling)
    default_model_applier(cfg, kernel, _endpoint_fn(api))(*api.setup.provider_for_default())
    for tier, name in ((Tier.SHIP, "ship"), (Tier.DEEP, "deep"), (Tier.SMALL, "small")):
        assert kernel.providers[tier].sampling_body == want[name], name


def test_tier_sampling_reaches_the_request_body_on_the_link_path(api, monkeypatch):
    import httpx

    api.setup.vault.put("router", KEY)
    api.setup.state.update({"default": "router", "inference_base": INFERENCE})
    cfg, kernel = _real_kernel(monkeypatch)
    cfg.tiers["ship"].sampling = {"temperature": 0.3, "min_p": 0.005}
    default_model_applier(cfg, kernel, _endpoint_fn(api))(*api.setup.provider_for_default())
    seen = {}

    def handler(req):
        import json as _json

        seen["body"] = _json.loads(req.content)
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                                         "usage": {}})

    p = kernel.providers[Tier.SHIP]
    p._client = httpx.Client(transport=httpx.MockTransport(handler))
    p.complete([{"role": "user", "content": "x"}], [], reasoning=False, session_key="t")
    assert seen["body"]["temperature"] == 0.3 and seen["body"]["min_p"] == 0.005


_REAL_SLEEP = asyncio.sleep


async def _no_sleep(_s):  # les attentes du tunnel ne durent pas (le vrai sleep, capturé avant le remplacement)
    await _REAL_SLEEP(0)


def _run_tunnel_refusals(monkeypatch, refusals, confirm_s):
    """Rejoue `Tunnel._run` face à une suite de refus de connexion (401/403 avec corps) ; rend (révocations, essais)."""
    websockets = pytest.importorskip("websockets")
    called, tries = [], []
    tunnel = Tunnel(url="wss://x.invalid/v1/tunnel", machine_token="t", local_base="http://127.0.0.1:1", on_revoked=lambda: called.append(1))
    monkeypatch.setattr("nokker.local.tunnel.REVOKE_CONFIRM_S", confirm_s)
    monkeypatch.setattr("nokker.local.tunnel.random.uniform", lambda a, b: 0.0)
    monkeypatch.setattr("nokker.local.tunnel.asyncio.sleep", _no_sleep)

    class Refused(Exception):
        def __init__(self, status, body):
            self.response = type("Resp", (), {"status_code": status, "body": body})()

    class Conn:
        async def __aenter__(self):
            status, body = refusals[len(tries)]
            tries.append(status)
            if len(tries) == len(refusals):
                tunnel._stop.set()  # dernier essai : le tunnel s'arrête après ce refus
            raise Refused(status, body)

        async def __aexit__(self, *a):
            return False

    async def run():
        orig = websockets.connect
        websockets.connect = lambda *a, **k: Conn()
        try:
            await asyncio.wait_for(tunnel._run(), 5)
        finally:
            websockets.connect = orig

    asyncio.run(run())
    return called, tries


def test_the_tunnel_never_drops_the_link_on_an_isolated_or_unexplained_refusal(monkeypatch):
    revoked = b'{"error":{"code":"machine_revoked","message":"jeton de machine refus\\xc3\\xa9"}}'
    html = b"<html><title>Attention Required! | Cloudflare</title></html>"
    for refusals in ([(401, b"")] * 4, [(403, html)] * 4, [(404, html)] * 4, [(401, b'{"error":{"message":"x"}}')] * 4,
                     [(401, revoked)],                      # un SEUL signal explicite, même isolé : lien gardé
                     [(401, revoked), (401, html), (401, revoked)]):  # annulé par un refus sans code entre les deux
        called, tries = _run_tunnel_refusals(monkeypatch, refusals, 0.0)
        assert called == [] and len(tries) == len(refusals), refusals


def test_the_tunnel_drops_the_link_only_after_two_explicit_revocations_spaced_in_time(monkeypatch):
    revoked = b'{"error":{"code":"machine_unknown"}}'
    called, tries = _run_tunnel_refusals(monkeypatch, [(401, revoked), (401, revoked)], 0.0)
    assert called == [1] and len(tries) == 2
    # deux signaux explicites trop rapprochés (moins de REVOKE_CONFIRM_S) : toujours rien
    called, tries = _run_tunnel_refusals(monkeypatch, [(401, revoked), (401, revoked), (403, revoked)], 3600.0)
    assert called == [] and len(tries) == 3
