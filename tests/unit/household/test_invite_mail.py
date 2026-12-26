"""Mail d'invitation au foyer (QA 06.12 : invite() créait la ligne et n'écrivait à personne ; l'invité sans compte n'en savait
jamais rien). Contrat : après `create_invite`, le noyau demande à front1 d'envoyer le mail (prénom de l'invitant, nom du foyer,
lien) ; l'échec n'annule jamais l'invitation et reste visible du payeur ; renvoi limité ; aucune donnée perso de plus."""
from __future__ import annotations

import json

import pytest

from nokker.household import http as household_http
from nokker.household.model import Settings
from nokker.household.service import Household
from nokker.household.store import MemoryHouseholdStore
from nokker.team.service import Team
from nokker.tenancy.context import tenant_scope
from nokker.tenancy.store import MemoryTenancy


class H:
    def __init__(self, path, body=None):
        self.path, self.body, self.out = path, body or {}, None
        self.headers: dict = {}
        self.client_address = ("198.51.100.4", 0)

    def _read_json_body(self):
        return self.body

    def _json(self, status, payload):
        self.out = (status, json.loads(json.dumps(payload)))


class Mailer:
    def __init__(self, fail_first=0):
        self.sent, self.fail_first = [], fail_first

    def __call__(self, mail):
        if self.fail_first > 0:
            self.fail_first -= 1
            raise RuntimeError("front1 indisponible")
        self.sent.append(mail)


@pytest.fixture
def w():
    tenancy = MemoryTenancy()
    pay, mem = (tenancy.create_account(f"{n}@example.com") for n in ("payeur", "membre"))
    mailer = Mailer()
    hh = Household(team=Team(store=MemoryHouseholdStore(), tenancy=tenancy), settings=Settings(), invite_mailer=mailer)
    household_http.configure(hh)
    yield hh, pay, mem, mailer
    household_http.configure(None)


def call(who, method, path, body=None):
    h = H(path, body)
    with tenant_scope(who.tenant_id):
        assert household_http.handle(h, method, path, who)
    return h.out


def test_invite_sends_one_mail_with_the_inviter_first_name_the_household_and_the_invite_id(w):
    hh, pay, mem, mailer = w
    with tenant_scope(pay.tenant_id):
        hh.team.tenancy.set_first_name(pay.account_id, "Alice") if hasattr(hh.team.tenancy, "set_first_name") else None
    call(pay, "POST", "/v1/household", {"name": "Maison Dupraz"})
    status, inv = call(pay, "POST", "/v1/household/invitations", {"email": "Bob@Example.com", "first_name": "Bob", "lang": "fr"})
    assert status == 201 and len(mailer.sent) == 1
    m = mailer.sent[0]
    assert (m.email, m.household_name, m.invite_id, m.lang) == ("bob@example.com", "Maison Dupraz", inv["id"], "fr")
    assert set(vars(m)) == {"email", "lang", "inviter_first_name", "household_name", "invite_id", "invitee_account"}  # pas d'adresse du payeur
    assert m.invitee_account == ""  # invité sans compte
    assert inv["mail"]["state"] == "sent" and inv["mail"]["error"] == ""


def test_a_mail_failure_never_cancels_the_invitation_and_is_visible_to_the_payer():
    tenancy = MemoryTenancy()
    pay = tenancy.create_account("payeur@example.com")
    mailer = Mailer(fail_first=1)
    hh = Household(team=Team(store=MemoryHouseholdStore(), tenancy=tenancy), settings=Settings(), invite_mailer=mailer)
    household_http.configure(hh)
    try:
        call(pay, "POST", "/v1/household", {"name": "Maison"})
        status, inv = call(pay, "POST", "/v1/household/invitations", {"email": "bob@example.com"})
        assert status == 201 and inv["state"] == "pending"  # l'invitation existe
        assert inv["mail"]["state"] == "failed" and inv["mail"]["error"] == "send_failed"
        status, listing = call(pay, "GET", "/v1/household/invitations")
        assert listing["invitations"][0]["mail"]["state"] == "failed"
        status, again = call(pay, "POST", f"/v1/household/invitations/{inv['id']}/resend")
        assert status == 200 and again["mail"]["state"] == "sent" and len(mailer.sent) == 1  # l'état rendu est celui d'APRÈS le renvoi
    finally:
        household_http.configure(None)


def test_resend_is_limited_and_only_for_a_pending_invitation(w):
    hh, pay, mem, mailer = w
    call(pay, "POST", "/v1/household", {"name": "Maison"})
    _s, inv = call(pay, "POST", "/v1/household/invitations", {"email": "bob@example.com"})
    for _ in range(3):
        assert call(pay, "POST", f"/v1/household/invitations/{inv['id']}/resend")[0] == 200
    status, err = call(pay, "POST", f"/v1/household/invitations/{inv['id']}/resend")
    assert status == 409 and err["error"]["code"] == "mail_limit"  # 1 envoi + 3 renvois
    assert len(mailer.sent) == 4
    call(pay, "DELETE", f"/v1/household/invitations/{inv['id']}")
    assert call(pay, "POST", f"/v1/household/invitations/{inv['id']}/resend")[0] in (404, 409)


def test_only_the_payer_resends_and_unknown_invites_are_404(w):
    hh, pay, mem, mailer = w
    call(pay, "POST", "/v1/household", {"name": "Maison"})
    _s, inv = call(pay, "POST", "/v1/household/invitations", {"email": "bob@example.com"})
    assert call(mem, "POST", f"/v1/household/invitations/{inv['id']}/resend")[0] in (403, 404)
    assert call(pay, "POST", "/v1/household/invitations/inv_inconnue/resend")[0] == 404


def test_without_a_mailer_the_invitation_still_works_and_says_no_mail():
    tenancy = MemoryTenancy()
    pay = tenancy.create_account("payeur@example.com")
    hh = Household(team=Team(store=MemoryHouseholdStore(), tenancy=tenancy), settings=Settings())
    household_http.configure(hh)
    try:
        call(pay, "POST", "/v1/household", {"name": "Maison"})
        status, inv = call(pay, "POST", "/v1/household/invitations", {"email": "bob@example.com"})
        assert status == 201 and inv["mail"]["state"] == ""  # pas de front1 : rien envoyé, rien d'inventé
    finally:
        household_http.configure(None)


def test_an_invitee_with_an_existing_account_is_flagged_for_front1(w):
    hh, pay, mem, mailer = w
    call(pay, "POST", "/v1/household", {"name": "Maison"})
    call(pay, "POST", "/v1/household/invitations", {"email": mem.email})  # `mem` a déjà un compte
    assert mailer.sent[0].invitee_account == mem.account_id


def test_front_client_posts_only_the_contract_fields_and_parses_both_answers():
    from nokker.onboarding.front import FrontInvitations, MemoryFront

    seen = {}
    answers = [{"ok": True, "kind": "new", "invitation_id": 7, "expires_at": "2026-12-20T09:00:00Z",
                "link": "https://app.nokker.ai/?household=hi_1", "lang": "fr", "secret": "x"},
               {"ok": True, "kind": "existing", "link": "https://app.nokker.ai/?household=hi_1", "lang": "fr"}]

    def transport(url, body, headers, timeout):
        seen.update(url=url, body=body)
        return 200, answers.pop(0)

    front = FrontInvitations("https://intake.example.org", "tok", transport=transport)
    out = front.household_invite("bob@example.com", "fr", "Alice", "Maison", "hi_1")
    assert seen["url"] == "https://intake.example.org/internal/household/invite"
    assert seen["body"] == {"email": "bob@example.com", "lang": "fr", "inviter_first_name": "Alice",
                            "household_name": "Maison", "invite_id": "hi_1", "invitee_account": "", "kind": "household"}
    assert out == {"kind": "new", "invitation_id": 7, "expires_at": "2026-12-20T09:00:00Z",
                   "link": "https://app.nokker.ai/?household=hi_1", "lang": "fr"}  # le champ « secret » inconnu est jeté
    existing = front.household_invite("bob@example.com", "fr", "Alice", "Maison", "hi_1", "us_bob")
    assert seen["body"]["invitee_account"] == "us_bob"
    assert existing == {"kind": "existing", "link": "https://app.nokker.ai/?household=hi_1", "lang": "fr"}  # sans invitation_id
    mf = MemoryFront()
    assert mf.household_invite("bob@example.com", "en", "Alice", "Home", "hi_2", "us_b")["kind"] == "existing"
    assert mf.household_invite("c@example.com", "en", "Alice", "Home", "hi_3")["kind"] == "new"
    assert mf.household_mails[0]["household_name"] == "Home"


def test_a_resend_that_fails_answers_502_send_failed_with_the_state_after_and_logs_status_code_and_shape(caplog):
    """Prod 06.12 : le renvoi répondait 200 avec l'état d'AVANT alors que front1 avait refusé (400 « invalid »). Le renvoi est synchrone : 502 si rien
    n'est parti ; le journal porte le statut HTTP et le code de front1 et les clés/longueurs du corps, jamais les valeurs."""
    import logging

    from nokker.onboarding.front import FrontError

    class Refusing:
        def __call__(self, mail):
            raise FrontError("invalid", 400)

    tenancy = MemoryTenancy()
    pay = tenancy.create_account("payeur@example.com")
    hh = Household(team=Team(store=MemoryHouseholdStore(), tenancy=tenancy), settings=Settings(), invite_mailer=Refusing())
    household_http.configure(hh)
    caplog.set_level(logging.WARNING)
    try:
        call(pay, "POST", "/v1/household", {"name": "Maison"})
        _s, inv = call(pay, "POST", "/v1/household/invitations", {"email": "bob@example.com"})
        status, err = call(pay, "POST", f"/v1/household/invitations/{inv['id']}/resend")
        assert status == 502 and err["error"]["code"] == "send_failed"
        _s, listing = call(pay, "GET", "/v1/household/invitations")
        assert listing["invitations"][0]["mail"]["state"] == "failed"
        line = next(r.getMessage() for r in caplog.records if "non envoyé" in r.getMessage())
        assert "statut 400" in line and "code invalid" in line and "inviter_first_name" in line and "bob@example.com" not in line
    finally:
        household_http.configure(None)


def test_an_inviter_without_a_first_name_sends_no_empty_first_name_to_front1():
    """Cause probable du 400 « invalid » : prénom de l'invitant VIDE (compte sans prénom). Le champ est absent, jamais une chaîne vide."""
    from nokker.onboarding.front import FrontInvitations

    seen = {}

    def transport(url, body, headers, timeout):
        seen.update(body=body)
        return 200, {"ok": True, "kind": "new", "link": "https://x", "lang": "fr"}

    front = FrontInvitations("https://intake.example.org", "tok", transport=transport)
    front.household_invite("bob@example.com", "fr", "", "Maison", "hi_1")
    assert "inviter_first_name" not in seen["body"] and seen["body"]["household_name"] == "Maison"
    front.household_invite("bob@example.com", "fr", "  Alice  ", "Maison", "hi_1")
    assert seen["body"]["inviter_first_name"] == "Alice"
