"""« Pour la session » (ou « toujours ») sur une carte ssh ORDINAIRE vaut « une fois » : la commande part, aucune règle n'est posée, ni pour la
session ni dans les réglages ; la commande identique suivante a de nouveau sa carte. Cartes renforcées : comportement d'avant."""
from __future__ import annotations

import json

import pytest

from nokker.core.turn import Decision, Gate, InputCheck, ToolCall, Turn, Verdict
from tests.unit.test_decide_on_behalf_of import world  # noqa: F401 — fixture : noyau, jeton local, serveur HTTP
from tests.unit.test_local_api import _req


def _ssh_card(approvals, n, rule, strength, tool="ssh_run"):
    turn = Turn(thread_id="th_1", index=n, input=InputCheck(text="x"), channel="api", sender="local-owner")
    args = {"host": "leurre-dev", "command": "uptime"} if tool == "ssh_run" else {"host": "leurre-dev", "remote_path": "/etc/hostname"}
    return approvals.request(turn, ToolCall(id=f"c{n}", name=tool, arguments=args),
                             Verdict(gate=Gate.ACTION, decision=Decision.HITL, layer=1, rule=rule, strength=strength), None)


@pytest.mark.parametrize("scope", ["session", "always"])
@pytest.mark.parametrize("tool", ["ssh_run", "ssh_copy"])
def test_session_or_always_on_an_ordinary_ssh_card_is_once(world, monkeypatch, scope, tool):  # noqa: F811
    api, port, approvals, _card, _seen = world
    from nokker.api import server as server_module

    posted = []
    monkeypatch.setattr(server_module, "append_user_rule", lambda *a, **k: posted.append(a), raising=False)
    import nokker.local.approvals as local_approvals

    monkeypatch.setattr(local_approvals, "append_user_rule", lambda *a, **k: posted.append(a))
    first = _ssh_card(approvals, 1, "permissions:ssh", "standard", tool)
    status, body = _req(port, f"/v1/local/approvals/{first.id}/decide", token=api.token,
                        body={"decision": "approve", "scope": scope, "rule": f"{tool}(*)"})
    assert status in (200, 202), body
    assert body["scope"] == "once" and body["rule"] is None
    assert approvals.get(first.id).status in ("approved", "executed")
    assert not posted
    settings = getattr(api, "settings_path", None)
    if settings is not None and settings.exists():
        assert "ssh" not in json.dumps(json.loads(settings.read_text() or "{}"))
    # la commande identique suivante a de nouveau SA carte, en attente
    second = _ssh_card(approvals, 2, "permissions:ssh", "standard", tool)
    assert approvals.get(second.id).status == "pending"


def test_a_strengthened_ssh_card_keeps_its_old_answer(world):  # noqa: F811
    api, port, approvals, _card, _seen = world
    for n, rule in ((1, "effect:destructive"), (2, "provenance:exec")):
        c = _ssh_card(approvals, n, rule, "strong")
        status, body = _req(port, f"/v1/local/approvals/{c.id}/decide", token=api.token,
                            body={"decision": "approve", "scope": "session", "rule": f"{rule}"})
        assert status == 400 and "suggested_rules" in json.dumps(body), (rule, status, body)
        assert approvals.get(c.id).status == "pending"


def test_mini_app_cannot_approve_an_ssh_card_longer_than_the_face(world):  # noqa: F811
    from nokker.approvals.target import FACE_MAX

    api, port, approvals, _card, _seen = world

    def card(n, command):
        turn = Turn(thread_id="th_1", index=n, input=InputCheck(text="x"), channel="api", sender="local-owner")
        return approvals.request(turn, ToolCall(id=f"c{n}", name="ssh_run", arguments={"host": "leurre-dev", "command": command}),
                                 Verdict(gate=Gate.ACTION, decision=Decision.HITL, layer=1, rule="permissions:ssh", strength="standard"), None)

    short, long = card(1, "uptime"), card(2, "x" * (FACE_MAX + 5))
    # le drapeau de la carte
    assert "decide_on_computer" not in _req(port, f"/v1/approvals/{short.id}", token=api.token)[1]
    st, body = _req(port, f"/v1/approvals/{long.id}", token=api.token)
    assert st == 200 and body.get("decide_on_computer") is True
    # la décision venue de la Mini App (init_data) : refusée pour la longue (403, rien décidé), refus toujours permis
    st, body = _req(port, f"/v1/approvals/{long.id}/decision", token=api.token,
                    body={"decision": "approve", "device_id": "d", "challenge": "c", "signature": "s", "init_data": "query_id=x"})
    assert st == 403 and body["error"]["code"] == "decide_on_computer"
    assert approvals.get(long.id).status == "pending"
    st, body = _req(port, f"/v1/approvals/{long.id}/decision", token=api.token,
                    body={"decision": "reject", "device_id": "d", "challenge": "c", "signature": "s", "init_data": "query_id=x"})
    assert body.get("error", {}).get("code") != "decide_on_computer"  # le refus n'est pas barré par cette règle (la preuve factice l'est par la sienne)
    # la courte n'est pas concernée par ce refus
    st, body = _req(port, f"/v1/approvals/{short.id}/decision", token=api.token,
                    body={"decision": "approve", "device_id": "d", "challenge": "c", "signature": "s", "init_data": "query_id=x"})
    assert not (st == 403 and body.get("error", {}).get("code") == "decide_on_computer")
