"""Outils `household_create` / `household_invite` (docs/GUIDE.md §10, lot 1b) : mêmes services que l'écran Foyer (aucun second chemin),
carte d'approbation pour l'ENVOI de l'invitation (forte depuis le web), plafond de membres de la formule, adulte seulement, jamais
offerts à un mineur, un sous-agent ou un compte hors `us_…`."""
from __future__ import annotations

import json

import pytest

from nokker.core.ports import Effect, ToolContext, ToolSpec
from nokker.core.turn import RELAY_CHANNEL, Decision, ToolCall, Turn, TurnInput
from nokker.household import http as household_http
from nokker.household.guard import HOUSEHOLD_ADMIN_TOOLS, minor_tool_filter
from nokker.household.model import Settings
from nokker.household.service import Household
from nokker.household.store import MemoryHouseholdStore
from nokker.household.tools import HouseholdTools
from nokker.qa.invariants import DeterministicInvariants
from nokker.team.service import Team
from nokker.tenancy.context import tenant_scope
from nokker.tenancy.store import MemoryTenancy


class Mailer:
    def __init__(self):
        self.sent = []

    def __call__(self, mail):
        self.sent.append(mail)


@pytest.fixture
def w():
    tenancy = MemoryTenancy()
    pay, mem = (tenancy.create_account(f"{n}@example.com") for n in ("payeur", "membre"))
    mailer = Mailer()
    hh = Household(team=Team(store=MemoryHouseholdStore(), tenancy=tenancy), settings=Settings(), invite_mailer=mailer)
    household_http.configure(hh)
    tools = HouseholdTools(service=household_http.service, account_of=tenancy.account)
    yield type("W", (), dict(hh=hh, pay=pay, mem=mem, mailer=mailer, tools=tools, tenancy=tenancy))
    household_http.configure(None)


def call(w, name, args, who=None, thread="th_1"):
    who = who or w.pay
    with tenant_scope(who.tenant_id):
        r = w.tools.call(name, args, ToolContext(thread_id=thread, turn_index=0, channel="web", sender=who.account_id))
    return r.is_error, json.loads(r.content)


def test_the_effects_decide_the_cards_create_is_a_write_and_invite_an_external_send():
    t = HouseholdTools(service=lambda: None, account_of=lambda s: None)
    by = {s.name: s for s in t.specs()}
    assert by["household_create"].effect is Effect.WRITE and by["household_invite"].effect is Effect.SEND_EXTERNAL
    assert not by["household_create"].core and not by["household_invite"].core  # trouvés par tool_find, pas dans chaque préfixe
    assert by["household_invite"].parameters["required"] == ["email"] and "profile" not in by["household_invite"].parameters["properties"]


def test_the_invitation_always_asks_a_card_even_for_an_allowlisted_address_strong_from_the_web():
    from nokker.qa.invariants import Allowlist

    t = HouseholdTools(service=lambda: None, account_of=lambda s: None)
    spec = next(s for s in t.specs() if s.name == "household_invite")
    call_ = ToolCall(id="c1", name="household_invite", arguments={"email": "bob@example.com"})
    for allow in (Allowlist(), Allowlist.load(domains=["example.com"]), Allowlist.load(addresses=["bob@example.com"])):
        inv = DeterministicInvariants(allowlist=allow)
        turn = Turn(thread_id="th_1", index=0, input=TurnInput("th_1", "invite Bob dans le foyer", channel="telegram"))
        v = inv.check_action(call_, spec, turn)
        assert v.decision is Decision.HITL and v.rule == "household:invite" and v.strength == "standard"  # l'allowlist ne lève rien
        assert "bob@example.com" in v.reason and "foyer" in v.reason
        web = Turn(thread_id="th_1", index=0, input=TurnInput("th_1", "invite Bob", channel=RELAY_CHANNEL))
        web.channel = RELAY_CHANNEL  # le canal du TOUR (celui que lisent les portes)
        vw = inv.check_action(call_, spec, web)
        assert vw.decision is Decision.HITL and vw.rule == "household:invite:relayed" and vw.strength == "strong"
    # un homonyme venu d'une autre source n'est pas concerné
    other = ToolSpec(name="household_invite", description="d", parameters={}, effect=Effect.READ, source="connector:x")
    assert DeterministicInvariants().check_action(call_, other, turn).decision is Decision.ALLOW


def test_the_invitation_card_is_never_approvable_by_a_knock_and_reads_clearly_in_four_languages():
    from types import SimpleNamespace

    from nokker.approvals.rule_labels import rule_label
    from nokker.knock.policy import knock_refusal

    for rule, strength in (("household:invite", "standard"), ("household:invite:relayed", "standard")):
        assert knock_refusal(SimpleNamespace(rule=rule, strength=strength)) is not None
    assert rule_label("household:invite", "fr").startswith("Invitation dans ton foyer") and rule_label("household:invite", "en").startswith("Invitation to your household")
    assert rule_label("household:invite:relayed", "de").startswith("Einladung in deinen Haushalt") and "(aus der Ferne)" in rule_label("household:invite:relayed", "de")


def test_create_then_invite_use_the_household_service_and_send_the_mail_once(w):
    err, v = call(w, "household_create", {"name": "Maison Dupraz"})
    assert not err and v["created"] is True and v["name"] == "Maison Dupraz"
    err, v = call(w, "household_create", {})
    assert err and v["error"] == "household_exists"  # un foyer par compte : le refus du service, tel quel
    err, v = call(w, "household_invite", {"email": "Bob@Example.com", "first_name": "Bob"})
    assert not err and v["invited"] is True and v["profile"] == "adult" and v["invitation"].startswith("iv_") and v["mail"] == "sent"
    assert len(w.mailer.sent) == 1 and w.mailer.sent[0].email == "bob@example.com"
    # la même invitation vue par l'écran Foyer : un seul chemin
    with tenant_scope(w.pay.tenant_id):
        assert [i["email"] for i in w.hh.view(w.pay)["invitations"]] == ["bob@example.com"]
    err, v = call(w, "household_invite", {"email": "bob@example.com"})
    assert err and v["error"] == "already_invited"


def test_the_member_cap_of_the_plan_applies_pending_invitations_included(w):
    call(w, "household_create", {})
    cap = Settings().max_members
    results = [call(w, "household_invite", {"email": f"p{i}@example.com"}) for i in range(cap + 1)]
    assert [e for e, _ in results].count(False) == cap - 1 and results[-1][1]["error"] == "household_full"


def test_only_a_payer_invites_and_a_profile_cannot_be_chosen_by_the_model(w):
    call(w, "household_create", {})
    err, v = call(w, "household_invite", {"email": "x@example.com"}, who=w.mem)  # membre sans foyer : refus du service
    assert err and v["error"] in ("no_household", "not_found", "payer_only")
    err, v = call(w, "household_invite", {"email": "enfant@example.com", "profile": "child"})  # paramètre inconnu ignoré : adulte
    assert not err and v["profile"] == "adult"
    err, v = call(w, "household_invite", {"email": "pas une adresse"})
    assert err and v["error"]  # adresse refusée par le service, message lisible


def test_refused_for_a_subagent_a_non_account_sender_and_when_the_household_is_off(w):
    assert call(w, "household_create", {}, thread="th_1/sa-abc")[0] is True
    with tenant_scope(w.pay.tenant_id):
        r = w.tools.call("household_create", {}, ToolContext(thread_id="th_1", turn_index=0, channel="web", sender="owner1"))
    assert r.is_error
    household_http.configure(None)
    assert w.tools.available_for("tn_x") is False and call(w, "household_create", {})[0] is True


def test_a_minor_profile_never_sees_the_household_tools():
    assert HOUSEHOLD_ADMIN_TOOLS == {"household_create", "household_invite"}
    from nokker.core.ports import ToolSpec

    class Minor:
        active, policy = True, type("P", (), {"minor_connectors": (), "minor_agents": False})()

    class House:
        team = type("T", (), {"tenancy": type("Ten", (), {"account_for_tenant": staticmethod(lambda t: type("A", (), {"account_id": "us_m"})())})()})()

        @staticmethod
        def minor_state(account_id):
            return Minor()

    keep = minor_tool_filter(House())("tn_m")
    assert keep is not None
    for name in HOUSEHOLD_ADMIN_TOOLS:
        assert keep(ToolSpec(name=name, description="d", parameters={}, source="builtin:household")) is False
    assert keep(ToolSpec(name="web_search", description="d", parameters={}, source="builtin:web")) is True


def test_end_to_end_on_the_web_path_the_invitation_card_is_standard_and_the_remote_relay_is_strong():
    """Chemin du web de nokker.ai : `/v1/chat/completions` d'un compte `us_…` (`X-Nokker-Surface: web`), canal `api`. Le relais
    `<nom>.nokker.app` (`RELAY_CHANNEL`) est la passerelle des machines Lokkal : il n'existe pas dans le cloud, où le web est la session
    PROUVÉE du compte. La carte standard se signe avec l'appareil de la personne ; exiger une carte FORTE bloquerait tout compte qui
    n'a pas encore d'appareil biométrique (l'étape « Approuver avec ton téléphone » de Premiers pas vient après). Le relais, lui, est fort."""
    import json as _json
    import threading
    import urllib.request
    from http.server import ThreadingHTTPServer

    from nokker.api.server import make_handler
    from nokker.approvals.memory import InMemoryApprovals
    from nokker.core.loop import Kernel
    from nokker.core.ports import Completion, RouteDecision
    from nokker.core.turn import Gate, Message, Tier, Usage
    from nokker.ledger.costs import InMemoryLedger
    from nokker.store.pg import MemoryStore
    from tests.unit.api.test_approvals_routes import RecordingInvariants, ReplayingContext
    from tests.unit.api.test_server import NoEscalator, NullMem

    tenancy = MemoryTenancy()
    alice = tenancy.create_account("alice@example.com")
    tools_src = HouseholdTools(service=lambda: object(), account_of=tenancy.account)

    class Tools:
        def core(self):
            return tools_src.specs()

        def spec(self, n):
            return next((s for s in tools_src.specs() if s.name == n), None)

        def find(self, q, limit=5):
            return []

        def index(self):
            return []

        def call(self, n, a, ctx):
            raise AssertionError("l'outil ne doit pas s'exécuter avant la carte")

    real = DeterministicInvariants()

    class Inv(RecordingInvariants):
        def check_action(self, call, spec, turn):
            return real.check_action(call, spec, turn)

    class Gates:
        def action(self, call, spec, turn):
            return [real.check_action(call, spec, turn)]

        def switch(self, reply, turn, tier):
            from nokker.core.turn import Verdict
            return [Verdict(gate=Gate.SWITCH, decision=Decision.ALLOW, layer=1, rule="ok")]

    class Pol:
        def choose(self, state):
            return RouteDecision(tier=Tier.SHIP, reasoning=False, reason="t")

    class Ship:
        def complete(self, messages, tools, *, reasoning, session_key, max_tokens=2048):
            if any(m.get("role") == "tool" for m in messages):
                return Completion(message=Message(role="assistant", content="ok"), usage=Usage(prompt=1), model="t", latency_s=0.0)
            tc = ToolCall(id="c1", name="household_invite", arguments={"email": "bob@example.com"})
            return Completion(message=Message(role="assistant", tool_calls=[tc]), usage=Usage(prompt=1), model="t", latency_s=0.0)

    approvals = InMemoryApprovals()
    kernel = Kernel(store=MemoryStore(), context=ReplayingContext(), memory=NullMem(), invariants=Inv(), gates=Gates(), escalator=NoEscalator(),
                    policy=Pol(), providers={Tier.SHIP: Ship()}, tools=Tools(), ledger=InMemoryLedger(), approvals=approvals)
    handler = make_handler(kernel, {"key-a": alice.account_id}, None, approvals=approvals, tenancy=tenancy)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        body = _json.dumps({"model": "nokker", "messages": [{"role": "user", "content": "invite Bob dans mon foyer"}]}).encode()
        req = urllib.request.Request(base + "/v1/chat/completions", data=body, method="POST",
                                     headers={"Content-Type": "application/json", "Authorization": "Bearer key-a", "X-Session-Id": "th_web",
                                              "X-Nokker-Surface": "web"})
        urllib.request.urlopen(req, timeout=10).read()
        pend = _json.loads(urllib.request.urlopen(urllib.request.Request(
            base + "/v1/approvals", headers={"Authorization": "Bearer key-a"}), timeout=5).read())
        assert [(p["rule"], p["strength"], p["tool_name"]) for p in pend] == [("household:invite", "standard", "household_invite")]
        assert "bob@example.com" in pend[0]["reason"]  # la carte dit QUI est invité
    finally:
        httpd.shutdown()
