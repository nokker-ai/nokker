"""Clôture des épisodes OUVERTS d'un fil resté silencieux (QA 06.12) : la clôture au silence ne se jouait qu'au tour SUIVANT du
même fil ; or on ouvre un nouveau fil, l'ancien ne reçoit jamais de tour et son dernier épisode n'était jamais capturé (fil
« nacelle », tours jusqu'au 17.11). Un balayage périodique clôt les épisodes silencieux depuis plus que `silence_gap_s`, avec la
capture des valeurs durables, une seule fois, dans le locataire du fil, sans jamais fermer un épisode que son fil vient de relancer."""
from __future__ import annotations

from nokker.context.silence import sweep_silent_episodes
from nokker.context.types import ContextBudgets
from nokker.tenancy.context import current_tenant

from .harness import make_session

H = 3600.0


def tenant_thread(tenant, name):
    return f"{tenant}:{name}"


def test_a_silent_open_episode_is_closed_and_captured_once_in_its_tenant(tmp_path):
    t1 = tenant_thread("tn_aaaaaaaaaaaa", "th_nacelle")
    s = make_session(ContextBudgets(), tmp_path=tmp_path, thread=t1)
    seen: list = []
    s.manager.on_capture = lambda thread, turns, reason: seen.append((thread, len(turns), reason, current_tenant()))
    s.say("Je suis Marc Dupraz, CTO de Alpina SA.")
    assert s.manager.episodes.current(t1) is not None  # épisode ouvert
    s.clock.advance(7 * H)  # silence de 7 h : l'utilisateur est parti dans un AUTRE fil
    closed = sweep_silent_episodes(s.manager)
    assert closed == [t1]
    assert seen == [(t1, 1, "silence", "tn_aaaaaaaaaaaa")]  # capturé, dans SON locataire
    assert s.manager.episodes.current(t1) is None
    s.clock.advance(H)
    assert sweep_silent_episodes(s.manager) == [] and len(seen) == 1  # sans doublon


def test_an_episode_active_within_the_gap_is_never_closed(tmp_path):
    t1 = tenant_thread("tn_aaaaaaaaaaaa", "th_actif")
    s = make_session(ContextBudgets(), tmp_path=tmp_path, thread=t1)
    seen: list = []
    s.manager.on_capture = lambda thread, turns, reason: seen.append(thread)
    s.say("Bonjour")
    s.clock.advance(5 * H)  # moins que le seuil de 6 h
    assert sweep_silent_episodes(s.manager) == [] and seen == []
    s.say("Je suis encore là")  # un tour relance le fil : l'horloge du silence repart
    s.clock.advance(5 * H)
    assert sweep_silent_episodes(s.manager) == []
    s.clock.advance(2 * H)
    assert sweep_silent_episodes(s.manager) == [t1]


def test_a_turn_after_the_sweep_opens_a_fresh_episode_without_a_second_capture(tmp_path):
    t1 = tenant_thread("tn_aaaaaaaaaaaa", "th_reprise")
    s = make_session(ContextBudgets(), tmp_path=tmp_path, thread=t1)
    seen: list = []
    s.manager.on_capture = lambda thread, turns, reason: seen.append((len(turns), reason))
    s.say("Premier épisode")
    s.clock.advance(7 * H)
    sweep_silent_episodes(s.manager)
    s.say("Reprise après le balayage")  # le fil reprend : `before_turn` ne retrouve plus d'épisode ouvert à clore
    assert seen == [(1, "silence")]  # le premier épisode n'est PAS capturé une 2e fois
    assert s.manager.episodes.current(t1) is not None


def test_each_tenant_is_swept_in_its_own_scope_and_a_failure_does_not_stop_the_others(tmp_path):
    ta, tb = tenant_thread("tn_aaaaaaaaaaaa", "th_a"), tenant_thread("tn_bbbbbbbbbbbb", "th_b")
    s = make_session(ContextBudgets(), tmp_path=tmp_path, thread=ta)
    scopes: list = []

    def capture(thread, turns, reason):
        scopes.append((thread, current_tenant()))
        if thread == ta:
            raise RuntimeError("capture en panne")  # `_capture` journalise et continue

    s.manager.on_capture = capture
    s.say("Message du compte A", thread=ta)
    s.say("Message du compte B", thread=tb)
    s.clock.advance(7 * H)
    assert set(sweep_silent_episodes(s.manager)) == {ta, tb}
    assert dict(scopes) == {ta: "tn_aaaaaaaaaaaa", tb: "tn_bbbbbbbbbbbb"}
    assert s.manager.episodes.current(ta) is None and s.manager.episodes.current(tb) is None


def test_with_a_tenant_list_only_those_tenants_are_visited_under_rls(tmp_path):
    ta = tenant_thread("tn_aaaaaaaaaaaa", "th_a")
    s = make_session(ContextBudgets(), tmp_path=tmp_path, thread=ta)
    s.say("Bonjour")
    s.clock.advance(7 * H)
    visited: list = []
    real = s.manager.episodes.threads_with_open_episode

    def spy():
        visited.append(current_tenant())
        return real()

    s.manager.episodes.threads_with_open_episode = spy
    sweep_silent_episodes(s.manager, tenants=lambda: ["tn_aaaaaaaaaaaa", "tn_bbbbbbbbbbbb"])
    assert visited == ["tn_aaaaaaaaaaaa", "tn_bbbbbbbbbbbb"]  # une lecture PAR locataire, dans sa portée


def test_the_cloud_server_starts_the_sweeper_on_the_context_manager_and_nothing_without_one(monkeypatch):
    from types import SimpleNamespace

    from nokker.api import server
    from nokker.context import silence

    started = []
    monkeypatch.setattr(silence, "start_silent_episode_sweeper", lambda mgr, tenants=None, interval_s=600.0: started.append((mgr, tenants)) or "t")
    cfg = SimpleNamespace(pg_dsn=lambda: "")
    mgr = object()
    assert server.configure_silent_episode_sweeper(cfg, SimpleNamespace(context=SimpleNamespace(manager=mgr))) == "t"
    assert started == [(mgr, None)]  # sans base : tous les fils ouverts
    assert server.configure_silent_episode_sweeper(cfg, SimpleNamespace(context=SimpleNamespace())) is None  # sans never clear
    monkeypatch.setattr("nokker.store.conn.known_tenants", lambda dsn: ["tn_aaaaaaaaaaaa", "tn_ninabot", "tn_bbbbbbbbbbbb"])
    server.configure_silent_episode_sweeper(SimpleNamespace(pg_dsn=lambda: "postgres://x"),
                                            SimpleNamespace(context=SimpleNamespace(manager=mgr)))
    assert started[-1][1]() == ["tn_aaaaaaaaaaaa", "tn_bbbbbbbbbbbb"]  # le locataire interne est exclu


def test_the_sweeper_does_a_first_pass_at_startup_and_logs_one_info_line_per_pass(tmp_path, caplog):
    """QA 06.12 (pod démarré 15:26:37Z, aucune ligne du balayeur) : premier passage AU DÉMARRAGE (après un court délai), puis un par
    intervalle ; une ligne INFO par passage « balayage : N fils examinés, M épisodes clos, K captures »."""
    import logging
    import threading

    from nokker.context.silence import start_silent_episode_sweeper

    t1 = tenant_thread("tn_aaaaaaaaaaaa", "th_vieux")
    s = make_session(ContextBudgets(), tmp_path=tmp_path, thread=t1)
    seen: list = []
    s.manager.on_capture = lambda thread, turns, reason: seen.append(thread)
    s.say("Je suis Marc Dupraz, CTO de Alpina SA.")
    s.clock.advance(7 * H)
    caplog.set_level(logging.INFO, logger="nokker.context.silence")
    done = threading.Event()
    real = s.manager.close_if_silent
    s.manager.close_if_silent = lambda th, now=None: (real(th, now), done.set())[0]
    start_silent_episode_sweeper(s.manager, interval_s=3600.0, first_delay_s=0.05)
    assert done.wait(5)  # le premier passage n'attend pas l'intervalle
    import time

    for _ in range(100):
        if any("balayage :" in r.getMessage() for r in caplog.records):
            break
        time.sleep(0.05)
    lines = [r.getMessage() for r in caplog.records]
    assert any("balayeur d'épisodes silencieux démarré" in m for m in lines)
    assert "balayage : 1 fils examinés, 1 épisodes clos, 1 captures" in lines and seen == [t1]
