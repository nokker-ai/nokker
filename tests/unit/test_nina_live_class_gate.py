"""Garde de CLASSE de Nina en direct (`nokker/voice/class_gate.py`) aux DEUX routes d'entrée : ouverture de session et Custom LLM
de l'agent. Sous une politique armée, un fil non `standard` (restreint, confidentiel, sans classe connue, calcul impossible) est
refusé en 403 `dictation_class_refused` : aucune requête sortante (faux transport), aucun tour. Politique inerte : comportement d'avant."""
from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from nokker import nina_live as nl
from nokker.approvals.memory import InMemoryApprovals
from nokker.core import data_class as dcl
from nokker.tenancy.context import scoped_thread_id
from nokker.tenancy.store import MemoryTenancy
from nokker.voice.class_gate import DICTATION_REFUSED

from .test_nina_live import REPLY, SECRET, FakeUpstream, make

LLM = "/v1/nina-live/llm/chat/completions"
BODY = {"stream": True, "messages": [{"role": "user", "content": "Nina, le programme ?"}]}


@pytest.fixture
def world():
    from nokker.api.server import make_handler
    from tests.unit.api.test_server import make_kernel
    from tests.unit.team.test_http import _session

    tenancy = MemoryTenancy()
    ana = tenancy.create_account("ana@example.org")
    up = FakeUpstream()
    svc, _ = make(up)
    svc.account = ana.account_id
    nl.configure(svc)
    approvals = InMemoryApprovals()
    kernel = make_kernel(REPLY)
    turns = []
    real = kernel.run_turn
    kernel.run_turn = lambda inp, *a: (turns.append(inp), real(inp, *a))[1]
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(kernel, {}, approvals=approvals, tenancy=tenancy,
                                                               open_api=False, internal_tenant=False))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    token = _session(approvals, ana.account_id)
    port = httpd.server_address[1]

    def call(path, auth=None, body=None):
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method="POST", data=json.dumps(body or {}).encode(),
                                     headers={"Content-Type": "application/json", "Authorization": auth or f"Bearer {token}"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    thread = scoped_thread_id(ana.tenant_id, nl.THREAD)
    yield call, kernel, up, turns, thread
    httpd.shutdown()
    nl.configure(None)


def arm(kernel):
    kernel.data_class = dcl.DataClassPolicy.from_config({"restricted_tiers": ["astral"]})
    assert kernel.data_class is not None


def routes(call):
    return {"session": call("/v1/nina-live/session"), "llm": call(LLM, f"Bearer {SECRET}", BODY)}


@pytest.mark.parametrize("state", ["restricted", "confidential", "unknown", "incomputable"])
def test_both_entry_routes_refuse_a_non_standard_thread_and_nothing_leaves(world, state):
    call, kernel, up, turns, thread = world
    arm(kernel)
    if state == "restricted":
        kernel._turn_class[thread] = "restricted"
    elif state == "confidential":
        kernel._turn_class[thread] = "standard"
        kernel._turn_rating[thread] = dcl.CONFIDENTIAL
    elif state == "incomputable":
        kernel.turn_class_of = lambda t: 1 / 0
    got = routes(call)
    for name, (status, body) in got.items():
        assert status == 403 and json.loads(body)["error"]["code"] == DICTATION_REFUSED, (name, status, body)
    assert up.requests == [] and turns == []  # ni Runway/ElevenLabs, ni tour du noyau


def test_a_standard_thread_passes_on_both_routes(world):
    call, kernel, up, turns, thread = world
    arm(kernel)
    kernel._turn_class[thread] = "standard"
    st, body = call("/v1/nina-live/session")
    assert st == 201 and json.loads(body)["livekit"]["token"] == "lk_token" and up.requests
    st, body = call(LLM, f"Bearer {SECRET}", BODY)
    assert st == 200 and "[DONE]" in body and len(turns) == 1


def test_an_inert_policy_is_the_old_behaviour(world):
    call, kernel, up, turns, _thread = world
    assert kernel.data_class is None
    assert call("/v1/nina-live/session")[0] == 201
    st, body = call(LLM, f"Bearer {SECRET}", BODY)
    assert st == 200 and "[DONE]" in body and len(turns) == 1
