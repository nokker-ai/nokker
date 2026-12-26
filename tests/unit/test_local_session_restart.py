"""Redémarrage du noyau et sessions de code du Lokkal (`POST /v1/local/sessions`) : la racine (dossier monté) d'un fil n'existe qu'en
MÉMOIRE (`SessionCodeTools._by_thread`). Après un redémarrage, un fil de code rechargé n'a plus de racine : ses outils doivent être
REFUSÉS (échec fermé), jamais exécutés sans racine, à la racine du processus ou à $HOME. Le dossier d'origine n'est retrouvé que si
l'hôte rouvre la session (`POST /v1/local/sessions`), comme à une reprise."""
from __future__ import annotations

import os

import pytest

from nokker.core.ports import ToolContext
from nokker.local.api import SessionCodeTools
from nokker.tools.checkpoints import NO_WORKSPACE

try:
    import tools.file_operations  # noqa: F401 — amont épinglé (docs/REPO.md) : sans lui, les LECTURES réelles ne tournent pas

    UPSTREAM = True
except Exception:  # noqa: BLE001
    UPSTREAM = False
needs_upstream = pytest.mark.skipif(not UPSTREAM, reason="amont (tools.file_operations) non importable")

TOOLS = [("read_file", {"path": "secret.txt"}), ("write_file", {"path": "x.txt", "content": "pwned"}),
         ("terminal", {"command": "touch pwned && echo done"}), ("search_files", {"pattern": "needle"}),
         ("patch", {"mode": "replace", "path": "secret.txt", "old_string": "needle", "new_string": "x"}),
         ("process_start", {"command": "touch pwned"})]


def _ctx(thread="th_code1"):
    return ToolContext(thread_id=thread, turn_index=0, channel="api")


def _open(tmp_path):
    work = tmp_path / "proj"
    work.mkdir()
    (work / "secret.txt").write_text("needle")
    tools = SessionCodeTools(backend="local")
    tools.open("th_code1", str(work), str(tmp_path))
    return tools, work


@needs_upstream
def test_before_the_restart_the_thread_reads_its_folder(tmp_path):
    tools, _ = _open(tmp_path)
    r = tools.call("read_file", {"path": "secret.txt"}, _ctx())
    assert not r.is_error and "needle" in r.content
    assert tools.sessions() == {"th_code1": os.path.realpath(tmp_path / "proj")}


@pytest.mark.parametrize("name,args", TOOLS)
def test_after_a_restart_every_code_tool_is_refused_and_nothing_runs(tmp_path, monkeypatch, name, args):
    _open(tmp_path)
    cwd_probe = tmp_path / "elsewhere"
    cwd_probe.mkdir()
    monkeypatch.chdir(cwd_probe)  # racine du PROCESSUS : rien ne doit y être écrit
    monkeypatch.setenv("HOME", str(cwd_probe))
    restarted = SessionCodeTools(backend="local")  # redémarrage simulé : plus aucun état en mémoire
    assert restarted.sessions() == {}
    r = restarted.call(name, args, _ctx())
    assert r.is_error and r.content == NO_WORKSPACE
    assert list(cwd_probe.iterdir()) == []  # ni fichier créé à la racine du processus, ni dans $HOME
    assert not (tmp_path / "proj" / "pwned").exists() and not (tmp_path / "proj" / "x.txt").exists()


def test_a_sub_agent_thread_of_a_lost_session_is_refused_too(tmp_path):
    _open(tmp_path)
    restarted = SessionCodeTools(backend="local")
    r = restarted.call("terminal", {"command": "echo hi"}, _ctx("th_code1/sa-abc"))
    assert r.is_error and r.content == NO_WORKSPACE


def test_hooks_and_workspace_copies_of_a_lost_session_are_refused(tmp_path):
    _open(tmp_path)
    restarted = SessionCodeTools(backend="local")
    with pytest.raises(LookupError):
        restarted.run_hook("th_code1", "echo hi", "", 5)
    with pytest.raises(LookupError):
        restarted.workspace_path("th_code1", "x")


@needs_upstream
def test_reopening_the_session_restores_the_original_folder_only(tmp_path):
    _, work = _open(tmp_path)
    restarted = SessionCodeTools(backend="local")
    restarted.open("th_code1", str(work), str(tmp_path))  # l'hôte rouvre à la reprise
    assert "needle" in restarted.call("read_file", {"path": "secret.txt"}, _ctx()).content
    out = restarted.call("read_file", {"path": "../../etc/passwd"}, _ctx())
    assert out.is_error or "root:" not in out.content  # la racine est le dossier d'origine, pas au-dessus


# ───────────── contraintes restrictives persistées (`<state_dir>/local-sessions.json`, docs/HOST-EMBED.md §4.1) ─────────────
import json  # noqa: E402
import stat  # noqa: E402
from types import SimpleNamespace  # noqa: E402

from nokker.core import session_opts  # noqa: E402
from nokker.core.turn import Decision, Effect, ToolCall  # noqa: E402
from nokker.ledger.session_budget import SessionBudgets  # noqa: E402
from nokker.local.api import LocalApi  # noqa: E402
from nokker.local.session_registry import FILE_NAME  # noqa: E402
from nokker.memory import session_mode  # noqa: E402
from nokker.providers import gate  # noqa: E402
from nokker.qa.permissions import LocalPermissions, PermissionGates  # noqa: E402

BENCH = "th_" + "bench" + "deny01"
SESS_VAL, ORG_VAL = "sess" + "-secret-7f3a", "org" + "-secret-91bc"
HOST_TEXT = "consigne" + "-de-l-hote-unique"


class _Ledger:
    prices = None

    def fetch_calls(self, **_):
        return []


def _boot(tmp_path, *, restore=True):
    """Un noyau Lokkal neuf sur le même `state_dir` : registres en mémoire vidés (redémarrage), rappels posés, relecture."""
    for reg in (gate.registry(),):
        reg.clear(BENCH)
    session_mode.registry().set(BENCH, None)
    session_opts.escalate_registry().clear(BENCH)
    root = tmp_path / "projets"
    (root / "app").mkdir(parents=True, exist_ok=True)
    api = LocalApi.from_config({"token_path": str(tmp_path / "tok"), "state_dir": str(tmp_path / "state"),
                                "code": {"roots": [str(root)], "backend": "local"}}, port=8742)
    perms = LocalPermissions()
    api.on_session_deny = lambda tid, names: perms.restrict_with(tid, {"deny": list(names)}) if names else None
    api.has_gate_tier = True
    api.session_budget = SessionBudgets(ledger=_Ledger(), path=None)  # plafond en mémoire : seul l'enregistrement le garde
    if restore:
        api.restore_sessions()
    return api, perms, str(root / "app")


def _post(api, body):
    return api.handle("POST", "/v1/local/sessions", f"Bearer {api.token}", body)


def _get(api):
    return api.handle("GET", "/v1/local/sessions", f"Bearer {api.token}", {})


def _denied(perms, name, thread=BENCH):
    return perms.decide(ToolCall(id="c1", name=name, arguments={}), Effect.READ, thread)[0] is Decision.DENY


def _open_bench(tmp_path, **extra):
    api, perms, cwd = _boot(tmp_path)
    st, out = _post(api, {"cwd": cwd, "thread_id": BENCH, "deny_tools": ["web_search"], "memory": "off",
                          "upstream_headers": {"gate_session": SESS_VAL, "gate_org": ORG_VAL, "gate_class": "confidential"},
                          "escalate": False, "budget": {"max_total_tokens": 1000}, **extra})
    assert st == 201, out
    return api, perms, cwd


def test_bench_thread_with_deny_tools_keeps_its_constraints_after_a_restart(tmp_path):
    _, perms, cwd = _open_bench(tmp_path)
    assert _denied(perms, "web_search") and _denied(perms, "memory_search")
    api2, perms2, _ = _boot(tmp_path)  # redémarrage : nouveau processus, rien en mémoire, l'hôte n'a pas rouvert
    assert _denied(perms2, "web_search") and _denied(perms2, "memory_search")  # deny_tools + outils de mémoire
    assert _denied(perms2, "web_search", BENCH + "/sa-1")  # sous-agents du fil compris
    assert not _denied(perms2, "web_search", "th_other0001")
    assert session_mode.registry().mode(BENCH) == "off"
    assert gate.registry().get(BENCH) == {"X-Gate-Class": "confidential"}  # la classe seule, jamais session ni org
    assert session_opts.escalate_registry().get(BENCH) is False
    assert api2.session_budget.limits_of(BENCH)["max_total_tokens"] == 1000
    r = api2.code.call("terminal", {"command": "echo hi"}, _ctx(BENCH))  # outils de code : toujours refusés
    assert r.is_error and r.content == NO_WORKSPACE and api2.code.sessions() == {}
    st, out = _get(api2)
    assert st == 200 and out["registry"] == "ok"
    (row,) = out["sessions"]
    assert row["thread_id"] == BENCH and row["state"] == "to_reopen" and row["kind"] == "code"
    assert row["cwd"] == os.path.realpath(cwd) and row["workspace"] is None
    assert BENCH in api2.code_thread_ids()
    assert api2.session_floor(ToolCall(id="c", name="web_search", arguments={}), None,
                              SimpleNamespace(thread_id=BENCH)) is None  # enregistrement lisible : pas de refus total


def test_without_the_restore_the_constraints_are_lost(tmp_path):
    """Témoin : sans relecture de l'enregistrement, le redémarrage perd `deny_tools` (échec ouvert d'avant)."""
    _open_bench(tmp_path)
    _, perms2, _ = _boot(tmp_path, restore=False)
    assert not _denied(perms2, "web_search") and session_mode.registry().mode(BENCH) is None


def test_reopening_replaces_the_record_and_delete_removes_it(tmp_path):
    _open_bench(tmp_path)
    api2, perms2, cwd = _boot(tmp_path)
    st, out = _post(api2, {"cwd": cwd, "thread_id": BENCH})  # la nouvelle ouverture fait foi : options absentes effacées
    assert st == 201, out
    rec = json.loads((tmp_path / "state" / FILE_NAME).read_text())["threads"][BENCH]
    assert rec["deny_tools"] == [] and rec["memory"] is None and rec["upstream_headers"] is None and rec["escalate"] is None
    assert rec["budget"] == {"max_cost_chf": None, "max_cost_usd": None, "max_total_tokens": 1000}  # plafond : règle d'avant
    (row,) = _get(api2)[1]["sessions"]
    assert row["state"] == "open"
    st, _ = api2.handle("DELETE", f"/v1/local/sessions/{BENCH}", f"Bearer {api2.token}", {})
    assert st == 200 and json.loads((tmp_path / "state" / FILE_NAME).read_text())["threads"] == {}
    api3, _, _ = _boot(tmp_path)
    assert _get(api3)[1]["sessions"] == []


def test_delete_of_a_session_still_to_reopen_removes_its_record(tmp_path):
    _open_bench(tmp_path)
    api2, _, _ = _boot(tmp_path)
    assert api2.handle("DELETE", f"/v1/local/sessions/{BENCH}", f"Bearer {api2.token}", {})[0] == 200
    assert _get(api2)[1]["sessions"] == []
    assert api2.handle("DELETE", f"/v1/local/sessions/{BENCH}", f"Bearer {api2.token}", {})[0] == 404


def test_file_is_0600_holds_no_header_value_and_no_relaxing_option(tmp_path):
    _open_bench(tmp_path, system_prompt=HOST_TEXT, lang_hint=False, deep_reasoning=False, tool_loop_guard=False,
                context_blocks={"project": "bloc" + "-texte-unique"})
    path = tmp_path / "state" / FILE_NAME
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    text = path.read_text()
    for value in (SESS_VAL, ORG_VAL, HOST_TEXT, "bloc-texte-unique"):
        assert value not in text
    rec = json.loads(text)["threads"][BENCH]
    assert set(rec) == {"thread_id", "cwd", "root", "opened_at", "deny_tools", "memory", "upstream_headers", "escalate",
                        "budget"}
    assert rec["upstream_headers"] == {"names": ["X-Gate-Class", "X-Gate-Org", "X-Gate-Session"], "class": "confidential"}
    assert "web_search" in rec["deny_tools"] and "memory_search" in rec["deny_tools"]
    assert [p.name for p in path.parent.iterdir() if p.name.endswith(".tmp")] == []


def test_corrupt_record_refuses_every_tool_of_that_thread(tmp_path):
    _open_bench(tmp_path)
    path = tmp_path / "state" / FILE_NAME
    data = json.loads(path.read_text())
    data["threads"][BENCH]["memory"] = 42
    path.write_text(json.dumps(data))
    api2, perms2, cwd = _boot(tmp_path)
    gates = PermissionGates(inner=object(), permissions=perms2, floors=[api2.session_floor])
    for name in ("memory_search", "todo", "bubble_show"):  # outils non-code compris
        (v,) = gates.action(ToolCall(id="c", name=name, arguments={}), None, SimpleNamespace(thread_id=BENCH))
        assert v.decision is Decision.DENY and v.rule == "permissions:session_registry"
    (v,) = gates.action(ToolCall(id="c", name="todo", arguments={}), None, SimpleNamespace(thread_id=BENCH + "/sa-2"))
    assert v.decision is Decision.DENY
    assert api2.session_floor(ToolCall(id="c", name="todo", arguments={}), None,
                              SimpleNamespace(thread_id="th_plain0001")) is None
    (row,) = _get(api2)[1]["sessions"]
    assert row["state"] == "to_reopen" and row["cwd"] is None
    assert _post(api2, {"cwd": cwd, "thread_id": BENCH})[0] == 201  # réouverture : le fil est de nouveau servi
    assert api2.session_floor(ToolCall(id="c", name="todo", arguments={}), None, SimpleNamespace(thread_id=BENCH)) is None


@pytest.mark.parametrize("content", ["{tronqué", json.dumps({"version": 99, "threads": {}})])
def test_unreadable_file_refuses_every_tool_until_reopened(tmp_path, content):
    _open_bench(tmp_path)
    path = tmp_path / "state" / FILE_NAME
    path.write_text(content)
    api2, _, cwd = _boot(tmp_path)
    plain = SimpleNamespace(thread_id="th_plain0001")  # conversation simple, sans session : refusée aussi
    call = ToolCall(id="c", name="todo", arguments={})
    assert api2.session_floor(call, None, plain) is not None
    assert api2.session_floor(call, None, SimpleNamespace(thread_id=BENCH)) is not None
    out = _get(api2)[1]
    assert out["registry"] == "unreadable" and out["sessions"] == []
    assert path.read_text() == content  # rien n'est écrit au démarrage
    assert _post(api2, {"cwd": cwd, "thread_id": BENCH})[0] == 201
    assert api2.session_floor(call, None, SimpleNamespace(thread_id=BENCH)) is None
    assert api2.session_floor(call, None, plain) is not None  # les autres fils restent refusés dans ce processus
    aside = [p for p in path.parent.iterdir() if p.name.startswith(FILE_NAME + ".corrupt-")]
    assert len(aside) == 1 and aside[0].read_text() == content
    assert list(json.loads(path.read_text())["threads"]) == [BENCH]


def test_no_file_is_the_behaviour_of_before(tmp_path):
    api, perms, _ = _boot(tmp_path)
    out = _get(api)[1]
    assert out["registry"] == "absent" and out["sessions"] == []
    assert api.session_floor(ToolCall(id="c", name="todo", arguments={}), None, SimpleNamespace(thread_id=BENCH)) is None
    assert not _denied(perms, "web_search") and not (tmp_path / "state" / FILE_NAME).exists()


def test_a_failed_write_does_not_open_the_session(tmp_path, monkeypatch):
    api, _, cwd = _boot(tmp_path)

    def boom(*a, **k):
        raise OSError("lecture seule")

    monkeypatch.setattr(api.session_registry, "_write", boom)
    st, out = _post(api, {"cwd": cwd, "thread_id": BENCH, "deny_tools": ["web_search"]})
    assert st == 503 and out["error"]["code"] == "session_registry_unavailable" and api.code.sessions() == {}
