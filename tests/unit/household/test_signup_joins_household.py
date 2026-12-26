"""qa 07.12 : un invité SANS compte qui s'inscrit par le lien de l'invitation au foyer y entre dans le même geste (plus de second
« Accepter » à l'écran Foyer). Adulte seulement ; jamais bloquant ; sans `household_invite_id` (invitation ordinaire de la bêta) rien ne change."""
from __future__ import annotations

import pytest

from nokker.approvals.memory import InMemoryApprovals
from nokker.household import http as household_http
from nokker.household.model import Settings
from nokker.household.service import Household
from nokker.household.store import MemoryHouseholdStore
from nokker.onboarding import terms
from nokker.onboarding.acceptances import MemoryAcceptances
from nokker.onboarding.front import MemoryFront
from nokker.onboarding.service import Onboarding
from nokker.team.service import Team
from nokker.tenancy.context import tenant_scope
from nokker.tenancy.store import MemoryTenancy
from tests.unit.approvals.conftest import gen_keypair


@pytest.fixture
def w():
    tenancy = MemoryTenancy()
    payer = tenancy.create_account("payeur@example.com")
    house = Household(team=Team(store=MemoryHouseholdStore(), tenancy=tenancy), settings=Settings())
    household_http.configure(house)
    front = MemoryFront({1: {"email": "Camille@Example.org", "prenom": "Camille", "lang": "fr"}})
    front.send(1, None, "alice")
    ob = Onboarding(front, tenancy, InMemoryApprovals(), MemoryAcceptances(), household=household_http.service)
    with tenant_scope(payer.tenant_id):
        house.create(payer, {"name": "Maison"})
    yield type("W", (), dict(house=house, payer=payer, tenancy=tenancy, front=front, ob=ob, token=next(iter(front.tokens))))
    household_http.configure(None)


def _signup(w, household_invite_id=None):
    real = w.front.redeem

    def redeem(token):
        out = real(token)
        return {**out, "household_invite_id": household_invite_id} if household_invite_id else out

    w.front.redeem = redeem
    return w.ob.accept(w.token, terms.load("fr").sha256, gen_keypair()[1], "Portable", "203.0.113.9")


def _invite(w, email="camille@example.org", **kw):
    with tenant_scope(w.payer.tenant_id):
        return w.house.invite(w.payer, {"email": email, **kw})["id"]


def _in_household(w, account_id):
    acc = w.tenancy.account(account_id)
    with tenant_scope(acc.tenant_id):
        return w.house.membership(account_id) is not None


def test_the_guest_who_signs_up_from_the_household_invitation_enters_the_household_at_once(w):
    inv = _invite(w)
    out = _signup(w, inv)
    assert _in_household(w, out["account_id"])
    with tenant_scope(w.payer.tenant_id):
        assert [i for i in w.house.view(w.payer)["invitations"] if i["state"] == "pending"] == []  # plus rien à accepter


def test_without_the_invitation_id_a_plain_beta_signup_joins_nothing(w):
    _invite(w)
    out = _signup(w)
    assert not _in_household(w, out["account_id"])


def test_a_child_profile_keeps_its_explicit_acceptance(w):
    import dataclasses

    w.house.settings = dataclasses.replace(w.house.settings, minors=True, minors_mode="all")
    from nokker.household.model import consent_text

    inv = _invite(w, profile="child", attestation={"version": consent_text("fr").sha256, "lang": "fr", "legal_guardian": True})
    out = _signup(w, inv)
    assert not _in_household(w, out["account_id"])


def test_a_wrong_or_foreign_invitation_never_blocks_the_signup(w):
    out = _signup(w, "iv_doesnotexist0000")
    assert out["account_id"] and not _in_household(w, out["account_id"])
    other = _invite(w, email="quelquun.d.autre@example.org")  # invitation adressée à une autre adresse
    w.front.tokens.clear()
    w.front.candidates[2] = {"email": "tiers@example.org", "prenom": "T", "lang": "fr"}
    w.front.send(2, None, "alice")
    w.token = next(iter(w.front.tokens))
    out2 = _signup(w, other)
    assert out2["account_id"] and not _in_household(w, out2["account_id"])


def test_front1_redeem_keeps_household_invite_id_the_real_client_used_to_drop_it():
    """Cause du rouge qa du 07.12 : `Front.redeem` ne recopiait qu'une liste fixe de clés et jetait `household_invite_id` rendu par front1."""
    from nokker.onboarding.front import FrontInvitations

    class Wire:
        def __init__(self, data):
            self.data = data

        def __call__(self, url, body, headers, timeout):
            return 200, self.data

    base = {"ok": True, "invitation_id": 9, "email": "c@example.org", "lang": "fr", "prenom": "C"}
    got = FrontInvitations("http://192.0.2.10:8122/", "tok", transport=Wire({**base, "household_invite_id": "iv_6209e341355c8b27"})).redeem("t")
    assert got["household_invite_id"] == "iv_6209e341355c8b27"
    assert "household_invite_id" not in FrontInvitations("http://192.0.2.10:8122/", "tok", transport=Wire(base)).redeem("t")
    assert "household_invite_id" not in FrontInvitations("http://192.0.2.10:8122/", "tok", transport=Wire({**base, "household_invite_id": 7})).redeem("t")


def test_end_to_end_invite_mail_token_signup_and_the_guest_is_in_the_household():
    """De bout en bout avec un faux front1 qui rend le champ : le payeur invite (mail → front1 crée l'invitation bêta et porte l'id de
    l'invitation au foyer), l'invité s'inscrit avec CE jeton, entre au foyer, plus aucune invitation en attente."""
    tenancy = MemoryTenancy()
    payer = tenancy.create_account("payeur@example.com")
    front = MemoryFront()
    house = Household(team=Team(store=MemoryHouseholdStore(), tenancy=tenancy), settings=Settings(),
                      invite_mailer=lambda m: front.household_invite(m.email, m.lang, m.inviter_first_name, m.household_name, m.invite_id,
                                                                     m.invitee_account))
    household_http.configure(house)
    try:
        ob = Onboarding(front, tenancy, InMemoryApprovals(), MemoryAcceptances(), household=household_http.service)
        with tenant_scope(payer.tenant_id):
            house.create(payer, {"name": "Maison"})
            inv = house.invite(payer, {"email": "Camille@Example.org"})
        (token,) = [t for t, v in front.tokens.items() if v.get("household_invite_id") == inv["id"]]
        out = ob.accept(token, terms.load("fr").sha256, gen_keypair()[1], "Portable", "203.0.113.9")
        acc = tenancy.account(out["account_id"])
        with tenant_scope(acc.tenant_id):
            assert house.membership(acc.account_id) is not None
        with tenant_scope(payer.tenant_id):
            assert [i for i in house.view(payer)["invitations"] if i["state"] == "pending"] == []
            assert len(house.view(payer)["members"]) == 2
    finally:
        household_http.configure(None)
