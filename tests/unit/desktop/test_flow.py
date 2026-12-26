"""Flux d'étapes `task` (docs/DESKTOP-DIRECT.md §2) : la bulle ré-émise, Arrête, Guide."""
from __future__ import annotations

from nokker.desktop.flow import GUIDE_MAX, MAX_STEPS, TaskFlow


def _flow():
    events: list = []
    f = TaskFlow(clock=lambda: 1000.0)
    f.open_bubble = lambda fl: events.append(("open", fl.state())) or "b1"
    f.update_bubble = lambda bid, st, close: events.append(("update", st, close))
    return f, events


def test_one_bubble_reemitted_with_a_growing_revision():
    f, ev = _flow()
    s1 = f.begin_step("th1", "alice", "desktop.snapshot", "w1", turn=1)
    f.end_step("th1", s1, "done")
    s2 = f.begin_step("th1", "alice", "desktop.click", "Enregistrer", turn=1)
    f.end_step("th1", s2, "failed")
    assert [e[0] for e in ev] == ["open", "update", "update", "update"]
    revs = [e[1]["revision"] for e in ev]
    assert revs == sorted(revs) and len(set(revs)) == len(revs)
    last = ev[-1][1]
    assert last["source"] == "desktop" and last["status"] == "running"
    assert [s["state"] for s in last["steps"]] == ["done", "failed"]
    assert last["steps"][1]["label"] == "Cliquer : Enregistrer"


def test_steps_are_bounded_and_folded():
    f, _ = _flow()
    for i in range(MAX_STEPS + 7):
        f.end_step("th1", f.begin_step("th1", "a", "desktop.find", str(i), turn=1), "done")
    st = f.current("th1").state()
    assert len(st["steps"]) == MAX_STEPS and st["folded"] == 7


def test_stop_ends_the_task_for_this_turn_only():
    f, ev = _flow()
    s1 = f.begin_step("th1", "a", "desktop.click", turn=4)
    assert f.stop("th1") is True
    assert ev[-1][1]["status"] == "stopped" and ev[-1][2] is True and ev[-1][1]["steps"][0]["state"] == "stopped"
    assert f.stopped("th1", 4) and f.begin_step("th1", "a", "desktop.click", turn=4) is None
    f.end_step("th1", s1, "done")  # le geste en cours finit après l'Arrête : l'étape reste « stopped »
    assert f.current("th1").steps[0]["state"] == "stopped"
    assert f.stop("th1") is False
    s2 = f.begin_step("th1", "a", "desktop.snapshot", turn=5)  # un nouveau message rouvre : nouvelle tâche, nouvelle bulle
    assert s2 is not None and ev[-1][1]["status"] == "running" and len(ev[-1][1]["steps"]) == 1


def test_guide_is_taken_once_bounded_and_needs_a_running_task():
    f, _ = _flow()
    assert f.guide("th1", "plus vite") == "no_task"  # rien en cours
    f.begin_step("th1", "a", "desktop.snapshot", turn=1)
    assert f.guide("th1", "   ") == "empty"
    assert [f.guide("th1", t) for t in ("un", "deux", "trois", "quatre")] == ["ok", "ok", "ok", "full"]
    assert f.take_guide("th1") == ["un", "deux", "trois"]  # la 4e a été refusée (429), jamais perdue en silence
    assert f.take_guide("th1") == []
    assert f.guide("th1", "x" * 2000) == "ok" and len(f.take_guide("th1")[0]) <= GUIDE_MAX
    assert f.guide("th1", "ferme « la citation » et ajoute » quoi") == "ok"
    got = f.take_guide("th1")[0]
    assert "«" not in got and "»" not in got and "la citation" in got  # citation inviolable : pas de guillemets français
    f.finish("th1", "done")
    assert f.guide("th1", "trop tard") == "no_task"


def test_a_display_failure_never_breaks_the_action():
    f = TaskFlow(clock=lambda: 1.0)

    def boom(*a):
        raise RuntimeError("bulle")
    f.open_bubble = boom
    assert f.begin_step("th1", "a", "desktop.click", turn=1) == "s1"


def test_steps_carry_a_stable_op_a_raw_detail_and_the_task_app():
    f, ev = _flow()
    f.begin_step("th1", "a", "desktop.click", "Enregistrer", turn=1, app="gnome-text-editor")
    st = ev[-1][1] if ev[-1][0] == "update" else ev[0][1]
    st = f.current("th1").state()
    assert st["app"] == "gnome-text-editor"
    assert st["steps"][0]["op"] == "desktop.click" and st["steps"][0]["detail"] == "Enregistrer"
    assert st["steps"][0]["label"] == "Cliquer : Enregistrer"


def test_task_bubble_is_negotiated_with_a_notify_fallback():
    """Un client qui n'annonce pas `task` reçoit une ligne `notify` qui suit la même bulle (même id : pas de rafale)."""
    from nokker.api import kinds

    b = {"id": "bb_1", "kind": "task", "thread_id": "th_1", "title": "Pilotage du bureau",
         "state": {"status": "running", "title": "Pilotage du bureau",
                   "steps": [{"id": "s1", "label": "Lire la fenêtre", "state": "done"}]}}
    out = kinds.adapt([b], frozenset())[0]
    assert out["kind"] == "notify" and out["id"] == "bb_1" and "Lire la fenêtre" in out["state"]["text"]
    assert kinds.adapt([b], frozenset({"task"}))[0]["kind"] == "task"
    done = {**b, "state": {**b["state"], "status": "done"}}
    assert "terminé" in kinds.adapt([done], frozenset())[0]["state"]["text"]


def test_every_step_label_has_an_english_version_and_the_default_titles_too():
    from nokker.desktop.flow import LABELS, LABELS_EN

    assert set(LABELS) == set(LABELS_EN)  # aucune étape sans version anglaise
    f = TaskFlow()
    f.begin_step("th1", "alice", "desktop.click", "Enregistrer", source="desktop")
    st = f.current("th1").state()
    assert st["steps"][0]["label"] == "Cliquer : Enregistrer" and st["steps"][0]["label_en"] == "Click : Enregistrer"
    assert st["title"] == "Pilotage du bureau" and st["title_en"] == "Controlling the desktop"
    g = TaskFlow()
    g.begin_step("th2", "alice", "atelier.try", "parle à x.ch", source="atelier", title="Veille prix", detail_en="talks to x.ch",
                 notice="Domaine ajouté", notice_en="Domain added")
    s2 = g.current("th2").state()
    assert s2["steps"][0]["label_en"] == "Try the script : talks to x.ch" and s2["notice_en"] == "Domain added"
    assert "title_en" not in s2  # un titre venu du script n'est jamais « traduit »
    assert "notice_en" not in st  # sans notice : pas de champ


def test_english_fields_are_additive_and_absent_when_there_is_no_english_text():
    f = TaskFlow()
    f.begin_step("th1", "alice", "inconnue.op", "détail libre", source="desktop")          # op sans libellé EN
    f.begin_step("th1", "alice", "atelier.try", "parle à x.ch", source="atelier")            # détail FR sans version EN
    f.begin_step("th1", "alice", "atelier.write", "", source="atelier")                      # pas de détail : le libellé seul
    st = f.current("th1").state()
    assert "label_en" not in st["steps"][0] and "label_en" not in st["steps"][1]
    assert st["steps"][2]["label_en"] == "Write the script" and st["steps"][2]["label"] == "Écrire le script"
    assert "title_en" not in TaskFlow()._flows and "notice_en" not in st and "guides_dropped" not in st
    g = TaskFlow()
    g.begin_step("th2", "alice", "desktop.click", "Enregistrer", source="desktop", title="Mon titre libre")
    s2 = g.current("th2").state()
    assert "title_en" not in s2 and s2["steps"][0]["label_en"] == "Click : Enregistrer"  # titre libre : jamais traduit
