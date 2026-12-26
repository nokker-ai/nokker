"""Carte forte d'une machine liée : le web de nokker.ai doit la lire et la décider par la route DES MACHINES
(`/v1/link/machines/<machine_id>/approvals/<id>`), pas par celle des cartes du compte (`GET /v1/approvals/<id>`, 404 :
la carte vit dans la boîte aux lettres des machines). Prod 21.12 : « Card not found or reserved for another account ».
Contrat noyau (docs/RELAYED-CARDS-FRONT.md) : `machine_id` dans l'état de la bulle `approval` et dans l'événement
`approval.forwarded`, posé quand la carte est DÉPOSÉE chez nokker.ai par une machine dont l'identifiant est connu."""
from __future__ import annotations

from types import SimpleNamespace

from nokker.api.events import EventBus
from nokker.api.server import build_hub
from nokker.approvals.memory import InMemoryApprovals
from nokker.config import NokkerConfig
from nokker.local.api import LOCAL_OWNER
from nokker.tenancy.context import tenant_of_thread, tenant_scope
from tests.unit.bubbles.test_approval_bubbles_e2e import _card
from tests.unit.test_remote_approvals import _deposit, world  # noqa: F401 — fixture `world` (vraies routes nokker.ai)

MID = "mc_0123456789abcdef"
THREAD = "th_relay_card_mid"


def _hub_world(bubbles: bool = True):
    approvals = InMemoryApprovals()
    hub = build_hub(NokkerConfig(web_search_enabled=False, approvals_enabled=False), EventBus())
    hub.approval_bubbles = bubbles
    approvals.card_observer = hub
    hub.card_lookup = approvals.get
    with tenant_scope(tenant_of_thread(THREAD)):
        hub.threads.ensure(THREAD, LOCAL_OWNER, "carte relayée")
    return approvals, hub


def _state(hub, aid: str) -> dict:
    with tenant_scope(tenant_of_thread(THREAD)):
        found = [b for b in hub.bubbles.list_thread(THREAD) if b.kind == "approval" and (b.state or {}).get("approval_id") == aid]
    assert len(found) == 1
    return dict(found[0].state)


# ───────────────────────── la bulle porte l'identifiant de la machine ─────────────────────────

def test_the_card_bubble_gets_the_machine_id_when_the_card_is_deposited():
    approvals, hub = _hub_world()
    card = _card(approvals, THREAD)
    assert "machine_id" not in _state(hub, card.id)  # carte locale tant qu'elle n'est pas déposée
    approvals.note_forwarded(card, machine_id=MID)
    s = _state(hub, card.id)
    assert s["machine_id"] == MID and s["approval_id"] == card.id and s["status"] == "pending"


def test_the_machine_id_survives_every_later_update_of_the_bubble():
    approvals, hub = _hub_world()
    card = _card(approvals, THREAD)
    approvals.note_forwarded(card, machine_id=MID)
    card.status = "approved"
    hub.approval_card_changed(card)  # décision
    assert _state(hub, card.id)["machine_id"] == MID
    hub.approval_changed(card)  # révocation / restauration : l'état est RECONSTRUIT, l'identifiant reste
    assert _state(hub, card.id)["machine_id"] == MID
    card.auto_review = {"decision": "approve", "reason": "ok"}
    hub.auto_review_decided(SimpleNamespace(thread_id=THREAD), card)
    assert _state(hub, card.id)["machine_id"] == MID
    approvals.note_forwarded(card, machine_id=MID)  # un second dépôt ne change rien
    assert _state(hub, card.id)["machine_id"] == MID


def test_an_invalid_machine_id_never_enters_the_bubble_and_a_card_without_bubble_is_left_alone():
    approvals, hub = _hub_world()
    card = _card(approvals, THREAD)
    for bad in ("../etc/passwd", "mc_xyz", "us_pierre", "mc_0123456789ABCDEF", ""):
        hub.approval_forwarded(card, bad)
    assert "machine_id" not in _state(hub, card.id)
    approvals2, hub2 = _hub_world(bubbles=False)  # drapeau `approval_bubbles` éteint : aucune bulle, aucune erreur
    approvals2.note_forwarded(_card(approvals2, THREAD), machine_id=MID)


def test_note_forwarded_without_machine_id_keeps_the_event_and_the_bubble_as_before():
    approvals, hub = _hub_world()
    seen: list = []
    approvals.on_event = lambda kind, data: seen.append((kind, data))
    card = _card(approvals, THREAD)
    approvals.note_forwarded(card)
    forwarded = [d for k, d in seen if k == "approval.forwarded"]
    assert forwarded == [{"approval_id": card.id, "thread_id": card.thread_id}]
    assert "machine_id" not in _state(hub, card.id)


# ───────────────────────── le dépôt par la vraie machine liée ─────────────────────────

class _Recorder:
    def __init__(self):
        self.calls: list = []

    def __getattr__(self, name):
        return lambda *a: self.calls.append((name, *[getattr(x, "id", x) for x in a]))


def test_a_linked_machine_that_deposits_a_card_announces_its_machine_id(world):  # noqa: F811
    w = world
    w.state["machine_id"] = w.mid  # posé au lien (`nokker/local/setup.py`) : l'identifiant donné par nokker.ai
    rec, seen = _Recorder(), []
    w.local.card_observer = rec
    w.local.on_event = lambda kind, data: seen.append((kind, data))
    card = w.strong_card()
    assert w.worker.sync_once() == 1
    assert ("approval_forwarded", card.id, w.mid) in rec.calls
    assert [d for k, d in seen if k == "approval.forwarded"] == [
        {"approval_id": card.id, "thread_id": card.thread_id, "machine_id": w.mid}]
    w.worker.sync_once()  # déjà déposée : pas de second signal
    assert [c for c in rec.calls if c[0] == "approval_forwarded"] == [("approval_forwarded", card.id, w.mid)]


def test_a_machine_without_known_id_deposits_as_before(world):  # noqa: F811
    w = world
    rec = _Recorder()
    w.local.card_observer = rec
    card = w.strong_card()
    assert w.worker.sync_once() == 1
    assert not [c for c in rec.calls if c[0] == "approval_forwarded"] and w.worker.forwarded(card.id)
    w.state["machine_id"] = "not-a-machine-id"  # format invalide : jamais transmis
    card2 = w.strong_card(path="/srv/other")
    assert w.worker.sync_once() == 1 and not [c for c in rec.calls if c[0] == "approval_forwarded"]
    assert w.worker.forwarded(card2.id)


# ───────────────────────── le contrat côté compte (routes de nokker.ai) ─────────────────────────

def test_the_owner_of_the_linked_account_reads_and_approves_by_the_machine_route(world):  # noqa: F811
    w = world
    aid = _deposit(w)
    status, card = w.call(w.card_url(aid), sess="pierre")  # lecture : GET /v1/link/machines/<mc>/approvals/<id>
    assert status == 200 and card["approval_id"] == aid and card["status"] == "pending" and card["strength"] == "strong"
    assert w.decide(aid, "approve", w.sign(aid)) == (202, {"status": "forwarded"})  # décision : POST …/decision
    assert w.worker.poll_once(0) == ["approved"]  # la machine vérifie la preuve et applique


def test_another_account_gets_404_on_read_and_on_decision(world):  # noqa: F811
    w = world
    aid = _deposit(w)
    proof = w.sign(aid)
    assert w.call(w.card_url(aid), sess="marie")[0] == 404
    assert w.decide(aid, "approve", proof, sess="marie")[0] == 404
    assert w.remote(aid)["status"] == "pending"  # rien n'a bougé
    assert w.call(w.card_url(aid))[0] == 401  # sans session : refusé avant tout
    assert w.call(w.card_url(aid, "mc_" + "0" * 16), sess="pierre")[0] == 404  # machine inconnue
