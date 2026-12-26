"""`task.code` : le code d'un brouillon s'affiche en direct sous la tâche, se relit après coupure, et reste borné et nettoyé."""
from __future__ import annotations

from nokker.atelier import code as C
from nokker.atelier import texts as T
from nokker.atelier.wiring import AtelierToolSource, owner_route
from nokker.core.ports import ToolContext
from .test_spec import GOOD as MANIFEST
from .test_wiring import _req, on  # noqa: F401,F811  (serveur de test, fixture `on`)


def test_chunks_cut_on_line_ends_and_never_exceed_the_size():
    text = "".join(f"ligne {i} " + "x" * 50 + "\n" for i in range(200))
    parts = C.chunks(text, 1024)
    assert "".join(parts) == text and all(len(p.encode()) <= 1024 for p in parts) and all(p.endswith("\n") for p in parts)
    long = "y" * 5000
    assert "".join(C.chunks(long, 1024)) == long and all(len(p.encode()) <= 1024 for p in C.chunks(long, 1024))
    assert C.chunks("") == []


def test_push_publishes_ordered_chunks_with_done_on_the_last_and_snapshots_them():
    seen = []
    cs = C.CodeStream(emit=lambda ev, data, tid: seen.append((ev, data, tid)))
    files = {"main.py": "".join(f"print({i})\n" for i in range(600)), "lib.py": "x = 1\n"}
    a1 = cs.push("tk_a", "th_1", "ad_1", files)
    a2 = cs.push("tk_a", "th_1", "ad_2", {"main.py": "print(2)\n"})
    assert (a1, a2) == (1, 2) and all(ev == "task.code" and tid == "th_1" for ev, _, tid in seen)
    seqs = [d["seq"] for _, d, _ in seen]
    assert seqs == list(range(1, len(seen) + 1))
    first = [d for _, d, _ in seen if d["attempt"] == 1]
    assert [d.get("done") for d in first] == [None] * (len(first) - 1) + [True]
    snap = cs.snapshot("tk_a")
    assert snap["seq"] == len(seen) and [a["attempt"] for a in snap["attempts"]] == [1, 2] and snap["attempts"][0]["done"]
    assert "".join(d["text"] for d in first) == snap["attempts"][0]["text"] and "# ── lib.py ──" in snap["attempts"][0]["text"]
    assert cs.snapshot("tk_zzz") is None


def test_code_is_scrubbed_bounded_and_the_memory_is_limited():
    cs = C.CodeStream(scrub=lambda t: t.replace("SECRET123", "[secret]"))
    cs.push("tk_s", "th", "ad_1", {"a.py": "k = 'SECRET123'\n"})
    assert "SECRET123" not in cs.snapshot("tk_s")["attempts"][0]["text"]
    cs.push("tk_big", "th", "ad_2", {"a.py": "z" * (C.MAX_TASK_BYTES * 2)})
    big = cs.snapshot("tk_big")["attempts"][0]["text"]
    assert len(big.encode()) <= C.MAX_TASK_BYTES + 200 and big.endswith(C.TRUNCATED)
    for i in range(C.MAX_TASKS + 5):
        cs.push(f"tk_{i}", "th", "ad", {"a.py": "1\n"})
    assert cs.snapshot("tk_0") is None and cs.snapshot(f"tk_{C.MAX_TASKS + 4}") is not None


def test_propose_opens_the_task_shows_the_code_and_the_route_reads_it_back(on):  # noqa: F811
    api, port = on
    svc = api.atelier
    seen = []
    svc.code.emit = lambda ev, data, tid: seen.append((ev, data))
    src = AtelierToolSource(svc)
    ctx = ToolContext(thread_id="th_abcdef", turn_index=1, channel="cli", sender="us_1")
    res = src.call(T.PROPOSE_TOOL, {"manifest": MANIFEST, "files": {"main.py": "print('salut')\n"}}, ctx)
    assert not res.is_error
    flow = svc.flow.current("th_abcdef")
    assert flow is not None and flow.source == "atelier" and [s["op"] for s in flow.steps] == ["atelier.write"]
    assert flow.steps[0]["state"] == "done" and seen and seen[-1][1]["done"] is True and seen[0][1]["task_id"] == flow.task_id
    code, body = owner_route(svc, "GET", f"/v1/local/atelier/tasks/{flow.task_id}/code")
    assert code == 200 and body["attempts"][0]["draft_id"].startswith("ad_") and "print('salut')" in body["attempts"][0]["text"]
    assert owner_route(svc, "GET", "/v1/local/atelier/tasks/tk_inconnue/code")[0] == 404
    assert owner_route(None, "GET", f"/v1/local/atelier/tasks/{flow.task_id}/code")[0] == 404  # Atelier éteint
    status, http_body = _req(port, f"/v1/local/atelier/tasks/{flow.task_id}/code", token=api.token)  # vraie requête, jeton du propriétaire
    assert status == 200 and http_body["seq"] == body["seq"]
    assert _req(port, f"/v1/local/atelier/tasks/{flow.task_id}/code")[0] in (401, 403)  # sans jeton : rien


def test_a_stopped_task_does_not_show_more_code(on):  # noqa: F811
    svc = on[0].atelier
    src = AtelierToolSource(svc)
    ctx = ToolContext(thread_id="th_abcdef", turn_index=1, channel="cli", sender="us_1")
    src.call(T.PROPOSE_TOOL, {"manifest": MANIFEST, "files": {"main.py": "print(1)\n"}}, ctx)
    svc.flow.stop("th_abcdef")
    res = src.call(T.PROPOSE_TOOL, {"manifest": MANIFEST, "files": {"main.py": "print(2)\n"}}, ctx)
    assert res.is_error


def test_the_last_attempt_of_a_task_survives_a_restart_and_the_old_ones_are_pruned(tmp_path):
    d = tmp_path / "tasks"
    cs = C.CodeStream(save_dir=d)
    cs.push("tk_abc_1_1", "th", "ad_1", {"a.py": "print(1)\n"})
    cs.push("tk_abc_1_1", "th", "ad_2", {"a.py": "print(2)\n"})
    again = C.CodeStream(save_dir=d)  # « redémarrage » : mémoire vide
    snap = again.snapshot("tk_abc_1_1")
    assert snap["saved"] is True and [a["draft_id"] for a in snap["attempts"]] == ["ad_2"] and "print(2)" in snap["attempts"][0]["text"]
    assert (d / "tk_abc_1_1.json").stat().st_mode & 0o777 == 0o600
    assert again.snapshot("tk_inconnue") is None and again.snapshot("../../etc/passwd") is None
    (d / "tk_bad.json").write_text("pas du json")
    assert again.snapshot("tk_bad") is None
    for i in range(C.MAX_SAVED + 5):
        cs.push(f"tk_p{i}", "th", "ad", {"a.py": "1\n"})
    assert len(list(d.glob("tk_*.json"))) <= C.MAX_SAVED + 1
