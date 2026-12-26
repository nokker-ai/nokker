"""Réglages Lokkal attendus par une mise à jour qui retire des patchs locaux : durée des cartes déposées, notifications de fin,
`tiers.<nom>.sampling: {min_p}` jusqu'au corps envoyé, par la clé du palier et par le lien du compte. Aucun réseau réel."""
from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest

from nokker.config import load_config
from nokker.local.notify import MachineNotify, parse_notify_turn_done
from nokker.local.remote_approvals import parse_relay_ttl

_OK = {"model": "m", "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
       "usage": {"prompt_tokens": 3, "completion_tokens": 1}}
_TIER = "    base_url: https://router.sokkan.ch/v1\n    model: m-{n}\n    api_key_env: RC_SWITCHES_KEY\n    sampling: {{min_p: 0.005}}\n"


def _config(tmp_path, local: str = ""):
    f = tmp_path / "c.yaml"
    f.write_text("tiers:\n" + "".join(f"  {n}:\n" + _TIER.format(n=n) for n in ("ship", "deep", "small")) + local, encoding="utf-8")
    return load_config(str(f))


def _sent(provider) -> dict:
    seen: dict = {}

    def handler(request):
        seen.update(json.loads(request.content))
        return httpx.Response(200, json=_OK)

    provider._client = httpx.Client(transport=httpx.MockTransport(handler))
    provider.complete([{"role": "user", "content": "x"}], [], reasoning=False, session_key="t")
    return seen


def _notifier(notify_ends: bool):
    sent: list[dict] = []

    def handler(request):
        sent.append(json.loads(request.content))
        return httpx.Response(202, json={})

    n = MachineNotify(base_url="https://app.example", token=lambda: "tok", sync=True, burst_window_s=0, notify_ends=notify_ends,
                      client=httpx.Client(transport=httpx.MockTransport(handler)))
    return n, sent


def _play(n) -> None:
    n.observe("turn.done", {"thread_id": "t", "origin_kind": "web", "duration_s": 600.0, "waited": False})
    n.observe("approval.forwarded", {"thread_id": "t", "approval_id": "ap_1"})
    n.observe("agent.run", {"agent_id": "a", "run": {"status": "failed", "thread_id": "r1", "trigger": "schedule"}})
    n.observe("agent.run", {"agent_id": "a", "run": {"status": "succeeded", "thread_id": "r2", "trigger": "manual"}})


# ───────────────────────── patchs locaux ─────────────────────────

def test_relayed_card_lives_24h_without_any_setting(tmp_path):
    assert parse_relay_ttl((_config(tmp_path).local or {}).get("remote_approvals_ttl_s")) == (86400.0, None)


def test_turn_done_switch_from_the_config_keeps_approval_and_agent_failure(tmp_path):
    cfg = _config(tmp_path, "local:\n  notify_turn_done: false\n")
    ends, warning = parse_notify_turn_done(cfg.local.get("notify_turn_done"))
    assert (ends, warning) == (False, None)
    n, sent = _notifier(ends)
    _play(n)
    kinds = [x["kind"] for x in sent]
    assert "turn_done" not in kinds and {"awaiting_approval", "agent_failed"} <= set(kinds)


def test_turn_done_switch_keeps_agent_done():
    n, sent = _notifier(False)
    _play(n)
    assert "agent_done" in [x["kind"] for x in sent]


# ───────────────────────── tiers.<nom>.sampling: {min_p} ─────────────────────────

@pytest.mark.parametrize("tier", ["ship", "deep", "small"])
def test_min_p_read_from_the_config_and_sent(tmp_path, monkeypatch, tier):
    from nokker.api.server import config_tier_provider

    monkeypatch.setenv("RC_SWITCHES_KEY", "k")
    cfg = _config(tmp_path)
    assert cfg.tiers[tier].sampling == {"min_p": 0.005}
    assert _sent(config_tier_provider(cfg, tier))["min_p"] == 0.005


@pytest.mark.parametrize("tier", ["ship", "deep", "small"])
def test_min_p_sent_when_the_tiers_go_through_the_account_link(tmp_path, monkeypatch, tier):
    from nokker.api.server import default_model_applier
    from nokker.core.turn import Tier

    monkeypatch.delenv("RC_SWITCHES_KEY", raising=False)
    link = ("https://app.example/v1/local/inference", "cle-du-lien")
    kernel = SimpleNamespace(providers={}, reviewer=None, advisor=None)
    default_model_applier(_config(tmp_path), kernel, lambda: link)(*link, "")
    body = _sent(kernel.providers[Tier(tier)])
    assert body["model"] == f"m-{tier}"
    assert body.get("min_p") == 0.005
