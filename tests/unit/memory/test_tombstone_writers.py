"""Écrivains différés et pierre tombale (nokker/memory/tombstones.py) : une note effacée par la personne ne revient
JAMAIS — ni par la consolidation de la nuit (même après un redémarrage), ni par l'approbation après coup d'une
proposition au foyer, ni par un fait proposé ; une écriture EXPLICITE de la personne, elle, passe toujours et lève
l'enterrement de ce nom (règle T6)."""
from __future__ import annotations

import copy
import time
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from nokker.core import erasures
from nokker.memory.provenance import PERSON
from nokker.memory.tenant_long import LongMemoryError, LongMemoryPort
from nokker.memory.tombstones import MemoryTombstoneStore
from nokker.tenancy.context import tenant_scope
from tests.unit.memory.test_consolidation import DAY, HID, TP, Ep, P, World

A, TA = "us_adulte", f"tn_{'a' * 12}"
TITLE = "Casier " + "du club"
TEXT = "Le code du casier est " + "4471, vestiaire nord."
OTHER = "Le vestiaire " + "sud ferme à 22 h."


@pytest.fixture
def w():
    tomb = MemoryTombstoneStore()
    erasures.configure(tomb)
    world = World()
    world.tomb = tomb
    world.long.tombstones = world.c.tombstones = tomb
    yield world
    erasures.configure(None)


def _erase_note(w, acc=P, title=TITLE, text=TEXT, scope="user"):
    with tenant_scope(TP):
        name = w.long.write(acc, scope=scope, title=title, text=text, provenance=PERSON)["note"]["name"]
        assert w.long.delete(acc, name)
    return name


def _erase_account(w, acc=P, tenant=TP):
    """Effacement GÉNÉRAL (suppression du compte) : génération sur le compte et son locataire, pierre sans nom ni contenu."""
    gen = erasures.erase(acc, tenant)
    w.tomb.tombstone(acc, tenant, None, None, gen / 1e9, gen)


def _texts(w, acc=P):
    return {n.text for n in w.notes_of(acc).values()} | {n.title for n in w.notes_of(acc).values()}


def _episodes(w, opened_at, n=4):
    t = f"{TP}:fil-tomb"
    w.signals.episodes_by_thread[t] = [
        Ep(f"ep_t{i}", f"Épisode {i}", f"Casier du club : code 4471, vestiaire nord, étape {i}.", opened_at + 3600 + i, i)
        for i in range(n)]
    for e in w.signals.episodes_by_thread[t]:
        e.opened_at = opened_at + e.seq  # Ep (test_consolidation) n'a pas ce champ : posé ici
    return t


def _late_clock(w):
    w.clock[0] = time.time() + 40 * DAY  # nuit bien après l'effacement : les épisodes « anciens » le sont devenus


# ─────────────────────────────── T1 / T2 : consolidation de la nuit ───────────────────────────────


def test_t1_erased_note_does_not_come_back_with_the_night(w):
    _erase_note(w)
    _late_clock(w)
    # épisodes ouverts APRÈS l'effacement, mais le modèle redit la note effacée (même contenu, même nom)
    _episodes(w, time.time() + DAY)
    w.model.episodes = lambda u: {"title": TITLE, "text": TEXT}
    rep = w.run(P)
    assert not [o for o in rep["ops"] if o["kind"] == "summarize"]
    assert TEXT not in _texts(w) and TITLE not in _texts(w)


NEW = {"title": "Vestiaire", "text": "Le casier du club est au vestiaire nord."}


def test_t1_note_erasure_still_lets_older_episodes_be_summarized_but_not_the_note(w):
    """L'effacement d'UNE note ne bloque que sa pierre (nom, contenu) : un épisode plus ancien se résume encore."""
    _late_clock(w)
    _episodes(w, time.time() - 30 * DAY)  # ouverts AVANT l'effacement de la note
    _erase_note(w)
    w.model.episodes = lambda u: NEW
    rep = w.run(P)
    assert len([o for o in rep["ops"] if o["kind"] == "summarize"]) == 1
    assert TEXT not in _texts(w) and TITLE not in _texts(w)


def test_t1_older_episodes_redoing_the_erased_note_are_refused(w):
    _late_clock(w)
    _episodes(w, time.time() - 30 * DAY)
    _erase_note(w)
    w.model.episodes = lambda u: {"title": TITLE, "text": TEXT}
    rep = w.run(P)
    assert not [o for o in rep["ops"] if o["kind"] == "summarize"]
    assert TEXT not in _texts(w)


def test_a_general_erasure_blocks_every_older_episode(w):
    _late_clock(w)
    _episodes(w, time.time() - 30 * DAY)
    _erase_account(w)
    w.model.episodes = lambda u: NEW
    rep = w.run(P)
    assert not [o for o in rep["ops"] if o["kind"] == "summarize"]
    assert not any("vestiaire nord" in t for t in _texts(w))


def _restart(w):
    """« Redémarrage » : pierre tombale rechargée depuis ce qui était persisté, génération du processus vide."""
    reloaded = MemoryTombstoneStore(rows=copy.deepcopy(w.tomb.rows))
    erasures.configure(reloaded)
    erasures._history.clear()
    w.long.tombstones = w.c.tombstones = w.tomb = reloaded


def test_t2_after_a_restart_the_erased_note_still_does_not_come_back(w):
    _late_clock(w)
    _episodes(w, time.time() - 30 * DAY)
    _erase_note(w)
    _restart(w)
    w.model.episodes = lambda u: {"title": TITLE, "text": TEXT}
    rep = w.run(P)
    assert not [o for o in rep["ops"] if o["kind"] == "summarize"]
    assert TEXT not in _texts(w)


def test_t2_after_a_restart_a_general_erasure_still_blocks_older_episodes(w):
    _late_clock(w)
    _episodes(w, time.time() - 30 * DAY)
    _erase_account(w)
    _restart(w)
    w.model.episodes = lambda u: NEW  # contenu et nom NOUVEAUX : seule la génération relue refuse
    rep = w.run(P)
    assert not [o for o in rep["ops"] if o["kind"] in ("summarize", "lesson")]
    assert not any("vestiaire nord" in t for t in _texts(w))


def test_a_later_episode_with_new_content_is_still_summarized(w):
    _erase_note(w)
    _late_clock(w)
    _episodes(w, time.time() + DAY)
    w.model.episodes = lambda u: {"title": "Vestiaire", "text": "Casier du club : code 4471, vestiaire nord."}
    rep = w.run(P)  # contenu différent, nom différent, épisodes d'après l'effacement : écrit normalement
    assert len([o for o in rep["ops"] if o["kind"] == "summarize"]) == 1


def test_an_erasure_during_the_night_stops_what_remains(w):
    w.c.complete = None
    w.put(P, "Allergie", "Alice est allergique aux noix de cajou.", age_days=40)
    w.put(P, "Allergie (bis)", "Alice est allergique aux  noix de cajou.", origin="propose:t:1", age_days=3)
    orig = w.c._plan

    def plan_then_erase(actor, now):
        out = orig(actor, now)
        erasures.erase(P)  # la personne efface pendant le passage
        return out

    w.c._plan = plan_then_erase
    rep = w.run(P)
    assert rep["run"]["counts"]["merge"] == 0


def test_lessons_only_from_situations_after_a_general_erasure(w):
    seen = []
    w.signals.situations = lambda acc, since: seen.append(since) or []
    _erase_note(w)
    w.run(P)
    assert seen and seen[-1] < erasures.last(P) / 1e9  # une note effacée ne déplace pas la fenêtre
    _erase_account(w)
    w.clock[0] += DAY
    w.run(P)
    assert seen[-1] >= erasures.last(TP) / 1e9


# ─────────────────────────────── T3 : proposition au foyer approuvée après coup ───────────────────────────────


def _proposal(text, at, pid="mp_tomb0001", title=TITLE):
    return SimpleNamespace(id=pid, source="household", scope="household", kind="fact", project=HID, title=title,
                           text=text, decided_by=P, at=datetime.fromtimestamp(at, UTC).isoformat(timespec="seconds"))


def test_t3_household_proposal_approved_after_an_erasure_is_refused(w):
    before = time.time() - 60
    _erase_note(w, scope="household")
    with tenant_scope(TP):
        with pytest.raises(LongMemoryError) as e:  # même contenu
            w.long.commit_pending(_proposal(TEXT, time.time() + 1))
        assert e.value.status == 404
        # contenu différent proposé avant : l'effacement d'une note ne le bloque pas ; un effacement GÉNÉRAL, si
        _erase_account(w)
        with pytest.raises(LongMemoryError):
            w.long.commit_pending(_proposal(OTHER, before, title="Vestiaire sud"))
    assert TEXT not in {n.text for n in w.long_store.notes.values()}
    assert OTHER not in {n.text for n in w.long_store.notes.values()}


def test_household_proposal_made_after_the_erasure_with_new_content_is_written(w):
    _erase_note(w, scope="household")
    with tenant_scope(TP):
        name = w.long.commit_pending(_proposal(OTHER, time.time() + 5, title="Vestiaire sud"))
    assert name and OTHER in {n.text for n in w.long_store.notes.values()}


def test_member_withdrawing_their_contribution_is_seen_by_the_payer_approval(w):
    """Un membre retire SA contribution au foyer : la pierre va aussi chez le détenteur (locataire du foyer), où le
    payeur approuve ; une proposition qui la contient est refusée (404 existant), une autre s'approuve."""
    w.long.review = True
    with tenant_scope(TA):
        pid = w.long.write(A, scope="household", title=TITLE, text=TEXT)["pending"]["id"]
    with tenant_scope(TP):
        name = w.long.commit_pending(_proposal(TEXT, time.time(), pid=pid))
    assert w.long_store.notes[(TP, P, name)].author_account == A
    with tenant_scope(TA):
        assert w.long.delete(A, name)  # l'auteur retire sa contribution
    assert (TP, P, name) not in w.long_store.notes
    with tenant_scope(TP):
        with pytest.raises(LongMemoryError) as e:
            w.long.commit_pending(_proposal(TEXT, time.time(), pid="mp_tomb0002", title="Autre titre"))
        assert e.value.status == 404
        ok = w.long.commit_pending(_proposal(OTHER, time.time(), pid="mp_tomb0003", title="Vestiaire sud"))
    assert ok and TEXT not in {n.text for n in w.long_store.notes.values()}
    # la pierre posée chez le payeur ne porte que des empreintes, dans SON locataire
    assert {(r["tenant_id"], r["account_id"]) for r in w.tomb.rows} >= {(TA, A), (TP, P)}


# ─────────────────────────────── T6 : écriture explicite ───────────────────────────────


def test_t6_explicit_write_after_the_erasure_passes_and_unburies_the_name(w):
    """Règle : un nom enterré bloque les écrivains DIFFÉRÉS ou automatiques seulement. Une écriture EXPLICITE de la
    personne (route, provenance person) n'est jamais refusée et lève l'enterrement de ce nom (et de ce contenu s'il est
    le même) ; le contenu effacé, s'il n'est pas redit, reste enterré."""
    _erase_note(w)
    with tenant_scope(TP):
        actor = w.long.actor(P)
        assert w.long.buried(actor, TITLE, None)
        out = w.long.write(P, scope="user", title=TITLE, text=OTHER, provenance=PERSON)  # autre note, même nom
        assert out["note"]["text"] == OTHER
        assert not w.long.buried(actor, TITLE, None)  # le nom n'est plus enterré
        assert w.long.buried(actor, "autre titre", TEXT)  # l'ancien contenu, lui, l'est toujours


def test_t6_automatic_writer_with_the_buried_name_is_refused(w):
    _erase_note(w)
    port = LongMemoryPort(w.long, P)
    with tenant_scope(TP):
        port.propose(f"{TP}:fil-x", [TEXT, OTHER])  # faits proposés : automatiques
    texts = {n.text for n in w.notes_of(P).values()}
    assert TEXT not in texts and OTHER in texts


# ─────────────────────────────── rappel, valeurs capturées, index de session ───────────────────────────────


def test_delete_forgets_values_captured_just_now(w):
    with tenant_scope(TP):
        name = w.long.write(P, scope="user", title=TITLE, text=TEXT, provenance=PERSON)["note"]["name"]
        w.long.note_captured(P, "fil-v", "code casier", "4471")
        w.long.delete(P, name)
        assert w.long._take_captured(P, "fil-v") == []


def test_recall_racing_an_erasure_returns_and_journals_nothing(w):
    with tenant_scope(TP):
        w.long.write(P, scope="user", title=TITLE, text=TEXT, provenance=PERSON)
        orig = w.long_store.candidates

        def racing(*a, **k):
            erasures.erase(P)
            return orig(*a, **k)

        w.long_store.candidates = racing
        n = len(w.long_store.recall_log)
        assert w.long.recall(P, "code du casier", thread_id="fil-r") == []
        assert len(w.long_store.recall_log) == n


def test_session_index_writes_nothing_for_an_erased_account(tmp_path):
    from nokker.context.corthexis_index import CorthexisSemanticIndex
    from nokker.context.types import Episode

    idx = CorthexisSemanticIndex(tmp_path)
    idx._enqueue = lambda project: None  # pas d'indexeur réel
    erasures.erase("us_sidx00001", "tn_sidx00001")  # suppression du compte
    idx.index_episode(Episode(id="ep_1", thread_id="tn_sidx00001:fil", seq=0, first_turn=0), "résumé")
    assert not list(tmp_path.rglob("*.md"))
    idx.index_episode(Episode(id="ep_2", thread_id="tn_sidx00002:fil", seq=0, first_turn=0), "résumé")
    assert len(list(tmp_path.rglob("*.md"))) == 1  # un autre locataire : écrit normalement
