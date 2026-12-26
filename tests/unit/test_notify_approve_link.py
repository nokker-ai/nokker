"""Notification `awaiting_approval` d'une machine liée (volet CLOUD, 21.12) : le lien ouvre la CARTE quand elle est connue.
`POST /v1/gateway/notify {kind, thread_id, approval_id?, title?}` ; `approval_id` est gardé seulement pour `awaiting_approval`,
validé, et le lien devient `/approve/<machine>/<id>` si la carte existe pour CE locataire et CETTE machine ; sinon le fil
(`/t/<machine>/<fil>`), comme avant : une machine ancienne qui n'envoie pas l'id est inchangée."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from nokker.cloud.notify import MachineNotifier, clean_notify
from nokker.tenancy.context import current_tenant_or_none

APP = "https://app.nokker.ai"
MACHINE = SimpleNamespace(id="mc_0123456789abcdef", name="atelier", account="us_a", tenant="tn_a")


class _Bot:
    def __init__(self):
        self.sent: list = []

    def send_with_button(self, chat, text, label, url):
        self.sent.append((chat, text, label, url))


def _tenancy():
    return SimpleNamespace(account=lambda _id: SimpleNamespace(lang="fr"), identities_of=lambda _id, _kind: ["4242"])


def _notifier(card_known=None, hub=None):
    return MachineNotifier(hub=hub, tenancy=_tenancy(), bot=_Bot(), app_url=APP, card_known=card_known)


EV = {"kind": "awaiting_approval", "thread_id": "t1", "title": None, "approval_id": "ap_1"}


# ───────────── le corps accepté ─────────────

def test_approval_id_is_kept_only_for_awaiting_approval_and_only_when_valid():
    ok = clean_notify({"kind": "awaiting_approval", "thread_id": "t1", "approval_id": "ap_01-Z"}, titles=False)
    assert ok["approval_id"] == "ap_01-Z"
    for kind in ("turn_done", "agent_done", "agent_failed"):
        assert "approval_id" not in clean_notify({"kind": kind, "thread_id": "t1", "approval_id": "ap_1"}, titles=False)
    for bad in ("../x", "a b", "x" * 65, "", 5, None, ["ap_1"], {"id": "ap_1"}):
        out = clean_notify({"kind": "awaiting_approval", "thread_id": "t1", "approval_id": bad}, titles=False)
        assert "approval_id" not in out  # l'id invalide est ignoré : la notification part quand même (jamais perdue)
    assert "approval_id" not in clean_notify({"kind": "awaiting_approval", "thread_id": "t1"}, titles=False)


# ───────────── le lien ─────────────

def test_known_card_opens_the_card_unknown_card_opens_the_thread():
    asked: list = []

    def known(tenant, machine_id, approval_id):
        asked.append((tenant, machine_id, approval_id, current_tenant_or_none()))
        return approval_id == "ap_1"

    n = _notifier(known)
    n(MACHINE, dict(EV))
    n(MACHINE, {**EV, "approval_id": "ap_unknown"})
    assert [s[3] for s in n.bot.sent] == [f"{APP}/approve/{MACHINE.id}/ap_1", f"{APP}/t/{MACHINE.id}/t1"]
    assert asked[0] == ("tn_a", MACHINE.id, "ap_1", "tn_a")  # demandé pour CE locataire, dans son scope


@pytest.mark.parametrize("known", [None, lambda *a: False, lambda *a: (_ for _ in ()).throw(RuntimeError("panne"))])
def test_without_a_known_card_the_link_is_the_thread_as_before(known):
    n = _notifier(known)
    assert n(MACHINE, dict(EV)) == ["telegram"]  # une vérification en panne ne perd jamais la notification
    assert n.bot.sent[0][3] == f"{APP}/t/{MACHINE.id}/t1"
    n2 = _notifier(known)
    n2(MACHINE, {"kind": "awaiting_approval", "thread_id": "t1", "title": None})  # machine ancienne : pas d'id
    assert n2.bot.sent[0][3] == f"{APP}/t/{MACHINE.id}/t1"


def test_other_kinds_never_open_a_card_even_with_an_id():
    n = _notifier(lambda *a: True)
    n(MACHINE, {"kind": "turn_done", "thread_id": "t1", "title": None, "approval_id": "ap_1"})
    assert n.bot.sent[0][3] == f"{APP}/t/{MACHINE.id}/t1"


def test_the_app_bubble_carries_the_card_link_and_id():
    seen: list = []
    hub = SimpleNamespace(notify_user=lambda account, **kw: seen.append(kw))
    _notifier(lambda *a: True, hub=hub)(MACHINE, dict(EV))
    extra = seen[0]["extra"]
    assert extra["link"] == f"{APP}/approve/{MACHINE.id}/ap_1" and extra["approval_id"] == "ap_1"
    seen.clear()
    _notifier(lambda *a: False, hub=hub)(MACHINE, dict(EV))
    assert "approval_id" not in seen[0]["extra"] and seen[0]["extra"]["link"] == f"{APP}/t/{MACHINE.id}/t1"
