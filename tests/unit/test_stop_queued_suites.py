"""Suites mises en file par le serveur (réponse à une question, suite d'un refus de carte) et arrêt du fil : la suite
retient sa génération d'arrêt à la MISE EN FILE, comme un tour. Arrêtée pendant qu'elle attend sa place, elle ne part
pas ; mise en file APRÈS l'arrêt, elle part. Vrai serveur, vraies requêtes HTTP."""
from __future__ import annotations

import threading

from nokker.core.turn import Message
from nokker.tools.clarify import QuestionBoard
from tests.unit.api.host_api_support import Served, host_kernel
from tests.unit.test_thread_serialization import _chat, _pending_card, _req, _server, _wait
from tests.unit.tools.test_clarify_options import _clarify


def _ask(tmp_path, thread):
    k, ship = host_kernel([_clarify(question="Quel jour ?", options=["lundi", "mardi"]), Message("assistant", "Réservé.")],
                          clarify_options=True)
    s = Served(tmp_path, k)
    k.questions = QuestionBoard(scrub=k.invariants.scrub_output, on_closed=s.hub.question_closed)
    qid = s.chat(thread, "réserve une salle")[1]["nokker"]["question"]["question_id"]
    return k, ship, s, qid


def _idle(k, thread):
    assert _wait(lambda: not k.turn_locks.get(thread).busy())


def test_answer_queued_then_thread_stopped_the_follow_up_turn_never_starts(tmp_path):
    k, ship, s, qid = _ask(tmp_path, "th_ans")
    lock = k.turn_locks.get("th_ans")
    try:
        lock.acquire()  # un tour tient le fil : la réponse attend sa place
        try:
            status, out = s.req(f"/v1/local/questions/{qid}/answer", body={"choice": "2"})
            assert status == 202 and out["continuation"] == "queued"
            k.cancel("th_ans")  # arrêt pendant l'attente
        finally:
            lock.release()
        _idle(k, "th_ans")
        assert len(ship.seen) == 1 and len(k.store.turns) == 1  # aucun tour de suite, aucun appel modèle
    finally:
        s.close()


def test_answer_queued_after_the_stop_runs(tmp_path):
    k, ship, s, qid = _ask(tmp_path, "th_ans")
    try:
        k.cancel("th_ans")
        status, _ = s.req(f"/v1/local/questions/{qid}/answer", body={"choice": "2"})
        assert status == 202
        assert _wait(lambda: len(k.store.turns) == 2 and k.store.turns[-1].reply == "Réservé.")
    finally:
        s.close()


def _reject(port, token, approvals, thread):
    card = _pending_card(approvals, thread)
    status, body = _req(port, f"/v1/local/approvals/{card.id}/decide", token=token, body={"decision": "reject"})
    assert status in (200, 202), body
    return card


def test_rejected_suite_queued_then_thread_stopped_no_suite_turn(tmp_path):
    httpd, port, api, kernel, approvals, tools, model, _ = _server(tmp_path)
    thread = "th_rej"
    try:
        first: list = []
        t = threading.Thread(target=_chat, args=(port, api.token, thread, "agrandis le volume", first), daemon=True)
        t.start()
        assert model.card_posed.wait(10)  # le tour qui a posé la carte tourne encore
        _reject(port, api.token, approvals, thread)  # la suite du refus attend la fin de ce tour
        status, _ = _req(port, f"/v1/threads/{thread}/cancel", token=api.token, body={})
        assert status == 202
        model.release.set()
        t.join(10)
        _idle(kernel, thread)
        assert "suite:start" not in model.log and tools.called == []
    finally:
        model.release.set()
        httpd.shutdown()


def test_rejected_suite_queued_after_the_stop_runs(tmp_path):
    httpd, port, api, kernel, approvals, tools, model, _ = _server(tmp_path)
    thread = "th_rej"
    model.release.set()
    try:
        assert _req(port, f"/v1/threads/{thread}/cancel", token=api.token, body={})[0] == 202
        first: list = []
        _chat(port, api.token, thread, "agrandis le volume", first)
        assert first[0][0] == 200
        _reject(port, api.token, approvals, thread)
        assert _wait(lambda: "suite:end" in model.log)
        assert tools.called == []
    finally:
        httpd.shutdown()
