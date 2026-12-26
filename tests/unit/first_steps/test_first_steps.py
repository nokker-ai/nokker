"""« Premiers pas » (docs/GUIDE.md §10), tests écrits avant le code : étapes calculées sur l'état RÉEL, fil épinglé unique par compte
et non supprimable, routes (drapeau propre, 404 éteint), outils et consigne dans CE fil seulement, secrets jamais recopiés."""
from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from nokker.api.events import EventBus
from nokker.api.server import make_handler
from nokker.bubbles.hub import BubbleHub
from nokker.bubbles.memory import InMemoryBubbles
from nokker.core.ports import Effect, ToolContext
from nokker.first_steps import http as fs_http
from nokker.first_steps import texts as T
from nokker.first_steps.service import Facts, FirstStepsService, compute
from nokker.first_steps.tools import FirstStepsTools, detect_provider
from nokker.guide.store import MemoryUsage
from nokker.tenancy.context import tenant_scope
from nokker.tenancy.resources import TenantRegistry
from nokker.tenancy.store import MemoryTenancy
from nokker.threads.memory import InMemoryThreads
from nokker.threads.types import ThreadPinned
from nokker.tools.registry import Registry
from nokker.tools.scope import thread_scope
from tests.unit.api.test_approvals_routes import make_kernel_with_approvals
from tests.unit.api.test_approvals_routes import InMemoryApprovals


def ids(steps, status):
    return [s["id"] for s in steps if s["status"] == status]


# ── 1. étapes : état réel, jamais déclaratif ──

def test_a_new_account_has_everything_to_do_and_the_app_to_confirm():
    steps = compute(Facts(), {}, ["google", "microsoft"])
    assert [s["id"] for s in steps] == ["install_app", "telegram", "strong_device", "mail", "calendar", "household", "first_question"]
    assert ids(steps, "to_confirm") == ["install_app"] and ids(steps, "todo") == [
        "telegram", "strong_device", "mail", "calendar", "household", "first_question"]
    by = {s["id"]: s for s in steps}
    assert by["install_app"]["confirmable"] is True and "confirmable" not in by["telegram"]
    assert by["telegram"]["action"] == "telegram_link" and by["mail"]["action"] == "choose_mail" and by["calendar"]["action"] == "choose_calendar"
    assert by["telegram"]["feature"] == "telegram" and by["mail"]["feature"] == "connectors" and by["mail"]["screen"] == "connectors"
    assert "feature" not in by["install_app"] and by["first_question"]["screen"] == "chat"


def test_each_step_turns_done_only_on_the_real_fact():
    f = Facts(telegram=True, strong_device=True, mail_ok=True, calendar_ok=True, household_done=True, asked=True)
    steps = compute(f, {"steps.confirm.install_app": 1}, [])
    assert ids(steps, "done") == [s["id"] for s in steps]
    only_mail_linked_not_tested = compute(Facts(mail_ok=False), {}, [])
    assert {s["id"]: s["status"] for s in only_mail_linked_not_tested}["mail"] == "todo"  # reliée mais pas testée : pas `done`


def test_household_is_not_for_you_for_a_minor_or_the_solo_plan_and_todo_when_the_plan_is_unknown():
    assert {s["id"]: s["status"] for s in compute(Facts(minor=True), {}, [])}["household"] == "not_for_you"
    assert {s["id"]: s["status"] for s in compute(Facts(plan="solo"), {}, [])}["household"] == "not_for_you"
    assert {s["id"]: s["status"] for s in compute(Facts(plan="famille"), {}, [])}["household"] == "todo"
    assert {s["id"]: s["status"] for s in compute(Facts(plan=None), {}, [])}["household"] == "todo"


def test_skipped_is_kept_but_a_done_step_stays_done_and_the_install_signal_counts():
    steps = compute(Facts(telegram=True), {"steps.skip.telegram": 1, "steps.skip.mail": 1, "steps.pwa": 1}, [])
    by = {s["id"]: s["status"] for s in steps}
    assert by["telegram"] == "done" and by["mail"] == "skipped" and by["install_app"] == "done"
    assert "action" not in {s["id"]: s for s in steps}["mail"]  # une étape passée ne propose plus d'action


def test_the_mail_and_calendar_actions_are_choices_never_a_presumed_provider_whatever_is_enabled():
    for providers in ([], ["google"], ["google", "microsoft"]):
        by = {s["id"]: s for s in compute(Facts(), {}, providers)}
        assert by["mail"]["action"] == "choose_mail" and by["calendar"]["action"] == "choose_calendar"
    done = {s["id"]: s for s in compute(Facts(mail_ok=True), {}, [])}
    assert "action" not in done["mail"]  # une étape faite ne propose plus rien


# ── 2. service : fil, confirm, skip ──

@pytest.fixture
def world():
    tenancy = MemoryTenancy()
    a, b = tenancy.create_account("alice@example.com"), tenancy.create_account("bruno@example.com")
    hub = BubbleHub(threads=InMemoryThreads(), bubbles=InMemoryBubbles(), publish=EventBus().publish,
                    known_users=frozenset({a.account_id, b.account_id}), spawn=lambda fn: fn())
    state: dict = {}
    usage = MemoryUsage()
    svc = FirstStepsService(usage=usage, hub=hub, facts_of=lambda sender: state.get(sender, Facts()),
                            providers=lambda: ["google"])
    return SimpleNamespace(svc=svc, hub=hub, a=a, b=b, state=state, usage=usage, tenancy=tenancy)


def test_the_thread_is_created_once_per_account_pinned_and_never_shared(world):
    w = world
    with tenant_scope(w.a.tenant_id):
        t1, t2 = w.svc.ensure_thread(w.a.account_id), w.svc.ensure_thread(w.a.account_id)
        assert t1.id == t2.id
        j = w.hub.thread_json(t1)
        assert j["pinned"] is True and j["kind"] == "first_steps" and j["title"] == "Premiers pas"
        assert w.svc.is_first_steps_thread(t1.id) and not w.svc.is_first_steps_thread("th_autre")
    with tenant_scope(w.b.tenant_id):
        tb = w.svc.ensure_thread(w.b.account_id)
    assert tb.id != t1.id and w.hub.thread_json(tb)["owner"] == w.b.account_id


def test_two_simultaneous_first_calls_create_a_single_thread(world):
    w = world
    out = []

    def go():
        with tenant_scope(w.a.tenant_id):
            out.append(w.svc.ensure_thread(w.a.account_id).id)

    ts = [threading.Thread(target=go) for _ in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(set(out)) == 1
    with tenant_scope(w.a.tenant_id):
        assert len([t for t in w.hub.list_threads(w.a.account_id) if (t.origin or {}).get("kind") == "first_steps"]) == 1


def test_the_pinned_thread_cannot_be_deleted_by_mistake(world):
    w = world
    with tenant_scope(w.a.tenant_id):
        t = w.svc.ensure_thread(w.a.account_id)
        with pytest.raises(ThreadPinned):
            w.hub.delete_thread(t.id, w.a.account_id)
        assert w.svc.thread_of(w.a.account_id) is not None
        ordinary = w.hub.create_thread("autre", w.a.account_id)
        w.hub.delete_thread(ordinary.id, w.a.account_id)  # un fil ordinaire se supprime toujours
        assert w.hub.thread_json(w.hub.create_thread("x", w.a.account_id))["pinned"] is False  # `pinned` toujours présent (104), faux ici


def test_confirm_only_what_the_core_cannot_verify_and_skip_is_kept(world):
    w = world
    with tenant_scope(w.a.tenant_id):
        v = w.svc.view(w.a.account_id)
        assert v["next"] == "telegram" and v["done"] == 0 and v["total"] == 7 and v["thread_id"]
        assert w.svc.confirm(w.a.account_id, "install_app") == {"id": "install_app", "status": "done"}
        for sid in ("mail", "telegram", "household", "first_question"):
            with pytest.raises(Exception) as e:
                w.svc.confirm(w.a.account_id, sid)
            assert getattr(e.value, "code", "") == "verifiable" and e.value.status == 409
        with pytest.raises(Exception) as e:
            w.svc.confirm(w.a.account_id, "nope")
        assert e.value.status == 404 and e.value.code == "unknown_step"
        assert w.svc.skip(w.a.account_id, "calendar") == {"id": "calendar", "status": "skipped"}
        v = w.svc.view(w.a.account_id)
        assert v["done"] == 1 and v["total"] == 6  # la passée sort du total
        w.state[w.a.account_id] = Facts(telegram=True)
        assert w.svc.skip(w.a.account_id, "telegram")["status"] == "done"  # un fait réel l'emporte


def test_the_marks_belong_to_the_account_tenant(world):
    w = world
    with tenant_scope(w.a.tenant_id):
        w.svc.confirm(w.a.account_id, "install_app")
    with tenant_scope(w.b.tenant_id):
        assert {s["id"]: s["status"] for s in w.svc.steps(w.b.account_id)}["install_app"] == "to_confirm"


def test_a_client_in_installed_mode_marks_the_app_step_done_without_asking(world):
    w = world
    with tenant_scope(w.a.tenant_id):
        w.svc.view(w.a.account_id, surface="web")
        assert {s["id"]: s["status"] for s in w.svc.steps(w.a.account_id)}["install_app"] == "to_confirm"
        w.svc.view(w.a.account_id, surface="PWA")
        assert {s["id"]: s["status"] for s in w.svc.steps(w.a.account_id)}["install_app"] == "done"


# ── 3. routes ──

def _serve(world, on=True):
    fs_http.configure(world.svc if on else None)
    approvals = InMemoryApprovals()
    kernel, _ = make_kernel_with_approvals(approvals)
    kernel.hub = world.hub
    handler = make_handler(kernel, {"key-a": world.a.account_id, "key-b": world.b.account_id, "key-o": "owner1"}, None,
                           approvals=approvals, tenancy=world.tenancy, hub=world.hub, events=EventBus())
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


def _req(port, method, path, key="key-a", body=None, headers=None):
    r = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method, data=json.dumps(body).encode() if body is not None else None,
                               headers={**({"Authorization": f"Bearer {key}"} if key else {}), "Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(r) as resp:
            raw = resp.read()
            return resp.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        raw = e.read()
        return e.code, json.loads(raw) if raw else None


def test_flag_off_answers_404_and_the_thread_list_is_untouched(world):
    httpd = _serve(world, on=False)
    try:
        port = httpd.server_address[1]
        assert _req(port, "GET", "/v1/first-steps")[0] == 404
        assert _req(port, "POST", "/v1/first-steps/install_app/confirm", body={})[0] == 404
        st, threads = _req(port, "GET", "/v1/threads")
        assert st == 200 and threads == []  # aucun fil créé
    finally:
        httpd.shutdown()
        fs_http.configure(None)


def test_routes_over_http_contract_and_errors(world):
    httpd = _serve(world)
    try:
        port = httpd.server_address[1]
        assert _req(port, "GET", "/v1/first-steps", key=None)[0] == 401
        assert _req(port, "GET", "/v1/first-steps", key="key-o")[0] == 404  # pas un compte us_…
        st, v = _req(port, "GET", "/v1/first-steps")
        assert st == 200 and set(v) == {"thread_id", "steps", "next", "done", "total"} and v["next"] == "telegram"
        assert [s["id"] for s in v["steps"]][0] == "install_app"
        st, threads = _req(port, "GET", "/v1/threads")
        mine = [t for t in threads if t["id"] == v["thread_id"]]
        assert st == 200 and mine and mine[0]["pinned"] is True and mine[0]["kind"] == "first_steps"
        assert _req(port, "GET", "/v1/first-steps")[1]["thread_id"] == v["thread_id"]  # stable
        assert _req(port, "GET", "/v1/first-steps", key="key-b")[1]["thread_id"] != v["thread_id"]
        assert _req(port, "POST", "/v1/first-steps/install_app/confirm", body={}) == (200, {"id": "install_app", "status": "done"})
        st, err = _req(port, "POST", "/v1/first-steps/mail/confirm", body={})
        assert st == 409 and err["error"]["code"] == "verifiable"
        assert _req(port, "POST", "/v1/first-steps/zzz/confirm", body={})[0] == 404
        assert _req(port, "POST", "/v1/first-steps/telegram/skip", body={})[1]["status"] == "skipped"
        st, err = _req(port, "DELETE", f"/v1/threads/{v['thread_id']}")
        assert st == 409 and err["error"]["code"] == "pinned"
        assert _req(port, "GET", "/v1/first-steps", headers={"X-Nokker-Surface": "pwa"})[1]["steps"][0]["status"] == "done"
    finally:
        httpd.shutdown()
        fs_http.configure(None)


# ── 4. outils et consigne : CE fil seulement ──

class _Pairing:
    def issue(self, account_id):
        from datetime import datetime, timezone
        return "CODE123", datetime(2026, 12, 7, tzinfo=timezone.utc)


class _Conn:
    def __init__(self):
        self.started = []

    def oauth_start(self, account, provider, body):
        self.started.append((provider, body))
        return {"url": f"https://accounts.example/{provider}", "expires_at": "x"}

    def test(self, account_id, kind):
        return {"ok": True, "message": "ok", "code": ""}


def _tools(world, conn=None):
    conn = conn or _Conn()
    return FirstStepsTools(service=world.svc, pairing=_Pairing(), bot_username="@nokker_bot", connectors=lambda: conn,
                           account_of=lambda sender: world.tenancy.account(sender)), conn


def _call(tools, world, name, args, thread, who=None):
    who = who or world.a
    with tenant_scope(who.tenant_id):
        return tools.call(name, args, ToolContext(thread_id=thread, turn_index=0, channel="web", sender=who.account_id))


def test_the_tools_are_reads_without_cards_and_marked_first_steps_only(world):
    tools, _ = _tools(world)
    assert tools.first_steps_only is True
    assert {s.name for s in tools.specs()} == {"first_steps_state", "first_steps_telegram_link", "first_steps_oauth_link",
                                               "first_steps_mail_provider", "first_steps_mail_test"}
    assert all(s.effect is Effect.READ and s.core for s in tools.specs())  # aucune carte


def test_the_tools_work_in_the_first_steps_thread_and_refuse_anywhere_else(world):
    w = world
    tools, conn = _tools(w)
    with tenant_scope(w.a.tenant_id):
        fs = w.svc.ensure_thread(w.a.account_id).id
        other = w.hub.create_thread("autre", w.a.account_id).id
    st = json.loads(_call(tools, w, "first_steps_state", {}, fs).content)
    assert st["next"] == "Relier Telegram" and st["done"] == 0 and st["total"] == 7
    assert st["list"][0] == "⏳ Mettre l'app sur l'écran d'accueil — À confirmer"  # JAMAIS « ✅ » sur une étape à confirmer
    assert st["list"][1] == "○ Relier Telegram — À faire" and st["list"][2] == "○ Approuver avec ton téléphone — À faire"
    assert st["list"][5] == "○ Créer ton foyer et inviter quelqu'un — À faire"
    assert not any(line.startswith("✅") for line in st["list"])
    raw = _call(tools, w, "first_steps_state", {}, fs).content
    assert not any(code in raw for code in ("install_app", "strong_device", "to_confirm", "todo", "oauth_google", "choose_mail"))  # des lignes, jamais des codes
    link = json.loads(_call(tools, w, "first_steps_telegram_link", {}, fs).content)
    assert link["link"] == "https://t.me/nokker_bot?start=CODE123" and link["code"] == "CODE123"
    oauth = _call(tools, w, "first_steps_oauth_link", {"provider": "google", "services": ["mail", "calendar"]}, fs)
    assert json.loads(oauth.content) == {"ready": True, "where": "panel", "provider": "google"}  # AUCUN lien : jamais par le modèle
    assert "http" not in oauth.content and conn.started == []  # le flux OAuth n'est même pas ouvert : le bouton du panneau le fait
    assert _call(tools, w, "first_steps_oauth_link", {"provider": "microsoft"}, fs).is_error  # fournisseur non allumé (providers = google seul)
    assert json.loads(_call(tools, w, "first_steps_mail_test", {}, fs).content) == {"ok": True, "code": ""}
    for name in ("first_steps_state", "first_steps_telegram_link", "first_steps_mail_test"):
        out = _call(tools, w, name, {}, other)
        assert out.is_error and "CODE123" not in out.content  # un autre fil : refusé
    # le fil Premiers pas d'un AUTRE compte n'est pas le mien
    with tenant_scope(w.b.tenant_id):
        fs_b = w.svc.ensure_thread(w.b.account_id).id
    assert _call(tools, w, "first_steps_state", {}, fs_b, who=w.a).is_error


def test_provider_detection_by_domain_without_network():
    assert detect_provider("marie@gmail.com") == {"provider": "google", "action": "oauth_google", "domain": "gmail.com"}
    assert detect_provider("a@Outlook.com")["action"] == "oauth_microsoft"
    assert detect_provider("a@icloud.com") == {"provider": "icloud", "action": "mail_imap", "domain": "icloud.com"}
    assert detect_provider("a@infomaniak.com")["provider"] == "infomaniak"
    assert detect_provider("a@monentreprise.ch") == {"provider": "unknown", "action": "mail_imap", "domain": "monentreprise.ch"}
    assert detect_provider("pas une adresse") == {"error": "bad_address"} and detect_provider("") == {"error": "bad_address"}


def test_the_tools_never_return_a_secret_and_the_provider_tool_does_not_echo_the_address_local_part(world):
    w = world
    tools, _ = _tools(w)
    with tenant_scope(w.a.tenant_id):
        fs = w.svc.ensure_thread(w.a.account_id).id
    out = _call(tools, w, "first_steps_mail_provider", {"address": "marie.secrete@gmail.com"}, fs).content
    assert "marie" not in out and "secrete" not in out


def test_the_registry_offers_the_tools_only_in_the_first_steps_thread(world):
    w = world
    tools, _ = _tools(w)
    reg = TenantRegistry(internal=Registry(sources=[]), tester_sources=[tools])
    tn = w.a.tenant_id
    with tenant_scope(tn):
        fs = w.svc.ensure_thread(w.a.account_id).id
        other = w.hub.create_thread("autre", w.a.account_id).id
    reg.first_steps_thread = w.svc.is_first_steps_thread
    with tenant_scope(tn):
        with thread_scope(fs):
            assert "first_steps_state" in {n for n, _ in reg.index()} | {s.name for s in reg.core()}
        with thread_scope(other):
            names = {n for n, _ in reg.index()} | {s.name for s in reg.core()}
            assert not any(n.startswith("first_steps_") for n in names)
        assert not any(s.name.startswith("first_steps_") for s in reg.core())  # hors de tout tour : absent
    reg.first_steps_thread = None  # drapeau éteint : jamais offert
    with tenant_scope(tn), thread_scope(fs):
        assert not any(s.name.startswith("first_steps_") for s in reg.core())


def test_the_instruction_is_only_in_the_first_steps_thread_and_in_the_person_language(world):
    w = world
    with tenant_scope(w.a.tenant_id):
        fs = w.svc.ensure_thread(w.a.account_id).id
        other = w.hub.create_thread("autre", w.a.account_id).id
        assert w.svc.system_text(other, "fr") == ""
        assert w.svc.system_text(fs, "fr") == T.CONSIGNE["fr"] and w.svc.system_text(fs, "de") == T.CONSIGNE["de"]
        assert w.svc.system_text(fs, "pt") == T.CONSIGNE["fr"] and w.svc.system_text(fs, None) == T.CONSIGNE["fr"]


# ── 5. secrets : jamais dans le chat ──

_JWT = ".".join(["eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9", "eyJpc3MiOiJhYmMxMjMiLCJpYXQiOjE2MDAwMDAwMDB9", "Zm9vYmFyYmF6cXV4MTIzNDU2Nzg5MA"])


@pytest.mark.parametrize("said,secret", [
    ("mon mot de passe d'application est abcd efgh ijkl mnop", "abcd efgh ijkl mnop"),
    ("mot de passe d'application : abcdefghijklmnop", "abcdefghijklmnop"),
    ("Voici le mdp d'application abcd-efgh-ijkl-mnop merci", "abcd-efgh-ijkl-mnop"),
    ("my app password is abcd efgh ijkl mnop", "abcd efgh ijkl mnop"),
    ("app-specific password: abcdefghijklmnop", "abcdefghijklmnop"),
    ("Passwort für App: abcdefghijklmnop", "abcdefghijklmnop"),
    ("password per app abcd efgh ijkl mnop", "abcd efgh ijkl mnop"),
    ("token HA " + _JWT, "eyJhbGci"),
    ("ha token: " + "1234567890abcdef" * 3, "1234567890abcdef1234567890abcdef"),
])
def test_a_pasted_app_password_or_token_is_masked_before_the_model_and_the_store(said, secret):
    from nokker.qa.invariants import DeterministicInvariants

    out = DeterministicInvariants().check_input(said)
    assert secret not in out.text and out.redacted, out.text


def test_the_app_password_rule_needs_its_keyword_and_leaves_ordinary_sentences_alone():
    from nokker.qa.invariants import DeterministicInvariants

    for plain in ("le mot de passe de l'application est dans le coffre", "avec mais pour tous les jours",
                  "j'ai relié mon application mail", "app password"):
        assert DeterministicInvariants().check_input(plain).text == plain


def test_the_instruction_texts_have_no_forbidden_words_nor_formal_you():
    import re

    for lang, txt in T.CONSIGNE.items():
        low = txt.lower()
        assert "noyau" not in low and "ni" + "ck" not in low and "kernel" not in low, lang
    assert not re.search(r"\b(vous|votre|vos)\b", T.CONSIGNE["fr"].lower())
    assert set(T.CONSIGNE) == set(T.TITLE) == set(T.LANGS)
    for name in ("first_steps_state", "first_steps_telegram_link", "first_steps_oauth_link", "first_steps_mail_provider", "first_steps_mail_test"):
        assert all(name in T.CONSIGNE[lang] for lang in T.LANGS if name != "first_steps_state" or True), name


# ── 6. consigne dans le message système de CE fil seulement ──

def test_the_instruction_enters_the_system_message_of_the_first_steps_thread_only_and_other_threads_stay_identical(tmp_path):
    from tests.unit.test_self_context import _engine, _turn, _turn_in

    base = _turn_in(_engine(tmp_path), _turn())
    eng = _engine(tmp_path)
    eng.first_steps_system = lambda turn: T.CONSIGNE["fr"] if turn.thread_id == "th_fs" else ""
    other = _turn_in(eng, _turn())
    t_fs = _turn()
    t_fs.thread_id = "th_fs"
    fs = _turn_in(eng, t_fs)
    assert other.messages == base.messages and other.prefix_sha256 == base.prefix_sha256  # fil ordinaire : identique à l'octet
    assert fs.messages[0]["content"] == base.messages[0]["content"] + "\n\n" + T.CONSIGNE["fr"]
    assert fs.prefix_sha256 == base.prefix_sha256  # le préfixe stable ne bouge pas
    eng.first_steps_system = lambda turn: (_ for _ in ()).throw(RuntimeError("boom"))  # une panne ne casse pas l'assemblage
    assert _turn_in(eng, t_fs).messages == base.messages


# ── 7. retour d'OAuth ──

def test_oauth_flow_carries_a_closed_return_code_to_the_callback_redirect():
    from nokker.connectors import oauth as O

    assert O.RETURNS == ("first_steps",)
    f = O.Flow(state_sha256="s", tenant_id="t", account_id="a", provider="google", services=("mail",), code_verifier="v",
               created_at=0.0, expires_at=1.0, return_to="first_steps")
    assert f.return_to == "first_steps" and O.Flow(**{**f.__dict__, "return_to": ""}).return_to == ""
    svc = O.OAuth.__new__(O.OAuth)
    svc.web_return = "https://app.nokker.ai/connectors"
    assert svc._redirect(return_to="first_steps", oauth="done", provider="google") == \
        "https://app.nokker.ai/connectors?oauth=done&provider=google&return=first_steps"
    assert "return" not in svc._redirect(return_to="n'importe quoi", oauth="done")  # liste fermée
    assert svc._redirect(oauth="error", code="expired") == "https://app.nokker.ai/connectors?oauth=error&code=expired"


def test_the_state_the_model_reads_follows_the_account_language_and_never_marks_an_unverified_step_done(world):
    w = world
    w.tenancy.set_lang(w.a.account_id, "en") if hasattr(w.tenancy, "set_lang") else None
    tools, _ = _tools(w)
    with tenant_scope(w.a.tenant_id):
        fs = w.svc.ensure_thread(w.a.account_id).id
    w.svc.lang_of = lambda sender: "de"
    st = json.loads(_call(tools, w, "first_steps_state", {}, fs).content)
    assert st["list"][0] == "⏳ App zum Home-Bildschirm hinzufügen — von der Person zu bestätigen"
    w.state[w.a.account_id] = Facts(telegram=True)
    assert json.loads(_call(tools, w, "first_steps_state", {}, fs).content)["list"][1].startswith("✅ Telegram verknüpfen")
    w.state[w.a.account_id] = Facts(household_done=False, plan="solo")
    assert json.loads(_call(tools, w, "first_steps_state", {}, fs).content)["list"][5].startswith("– ")
    assert all(set(T.STEP_NAMES[lang]) == set(T.STEP_NAMES["fr"]) and set(T.STATE_WORDS[lang]) == set(T.STATE_WORDS["fr"]) for lang in T.LANGS)
    assert set(T.STATE_MARKS) == set(T.STATE_WORDS["fr"]) and T.STATE_MARKS["done"] == "✅" and list(T.STATE_MARKS.values()).count("✅") == 1


def test_the_instruction_forbids_deducing_a_state_assuming_a_provider_or_carrying_a_link():
    for lang, txt in T.CONSIGNE.items():
        assert "first_steps_state" in txt and "first_steps_mail_provider" in txt, lang
    assert "jamais déduit de la conversation" in T.CONSIGNE["fr"] and "Une seule étape à la fois" in T.CONSIGNE["fr"]
    assert "ne passe jamais par la conversation" in T.CONSIGNE["fr"]
    assert "TELLES QUELLES" in T.CONSIGNE["fr"] and "Outlook / Microsoft 365" in T.CONSIGNE["fr"] and "Une autre boîte (mot de passe d'application)" in T.CONSIGNE["fr"]
    assert "Ne dis jamais « Connecter Outlook »" in T.CONSIGNE["fr"] and "AS THEY ARE" in T.CONSIGNE["en"]


def test_a_device_counts_as_strong_only_if_it_can_sign_a_strong_card():
    from nokker.approvals.base import is_biometric_candidate
    from nokker.approvals.types import Device

    def dev(**kw):
        return Device(id="d", code="c", user="us_a", name="n", public_key_spki="k", status="approved", **kw)

    assert not is_biometric_candidate(dev(approved_via="invitation:18"))  # l'appareil web d'une invitation : clé logicielle (qa 07.12)
    assert not is_biometric_candidate(dev(approved_via="email-code")) and not is_biometric_candidate(dev(approved_via="sso:x", telegram_user_id="1"))
    assert is_biometric_candidate(dev(approved_via="invitation:18", telegram_user_id="42"))  # Mini App Face ID
    assert is_biometric_candidate(dev(approved_via="device:abc")) and is_biometric_candidate(dev(approved_via="recovery:r1"))
    assert is_biometric_candidate(dev(approved_via="invitation:18"), webauthn_seen=True)  # passkey qui a déjà signé
    assert not is_biometric_candidate(Device(id="d", code="c", user="u", name="n", public_key_spki="k", status="pending", telegram_user_id="1"))


# ── 8. caviardage (qa 07.12) ──

def test_the_assistant_explaining_that_it_never_types_a_password_loses_no_word_but_a_real_one_is_masked():
    from nokker.qa.invariants import DeterministicInvariants

    inv = DeterministicInvariants()
    for said in ("Je ne saisis jamais ton mot de passe : c'est toi qui le tapes.", "mot de passe : toi",
                 "Je ne saisis jamais ton mot de passe, c'est toi qui le tapes sur le site."):
        assert inv.scrub_output(said) == said
    masked = inv.scrub_output("Ton mot de passe : Tr0ub4dor&3x")
    assert "Tr0ub4dor" not in masked and "[secret:password-" in masked  # une vraie valeur reste caviardée dans la réponse


def test_the_secret_handle_is_salted_per_tenant_so_two_accounts_cannot_be_correlated():
    from nokker.qa.invariants import DeterministicInvariants

    inv = DeterministicInvariants()
    said = "mon mot de passe d'application est abcd efgh ijkl mnop"
    with tenant_scope("tn_aaaaaaaaaaaa"):
        a1, a2 = inv.check_input(said).text, inv.check_input(said).text
    with tenant_scope("tn_bbbbbbbbbbbb"):
        b = inv.check_input(said).text
    assert a1 == a2  # stable DANS un locataire (idempotence, relecture)
    assert a1 != b and "[secret:password-" in a1 and "[secret:password-" in b  # deux comptes, deux poignées
    assert inv.check_input(said).text == inv.check_input(said).text  # hors locataire : comme avant


def test_the_wire_cache_never_serves_one_tenant_the_handle_of_another():
    from nokker.qa.invariants import DeterministicInvariants

    inv = DeterministicInvariants()
    msgs = [{"role": "user", "content": "token HA " + ".".join(["eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9", "eyJpc3MiOiJhYmMxMjMiLCJpYXQiOjE2MDAwMDAwMDB9",
                                                               "Zm9vYmFyYmF6cXV4MTIzNDU2Nzg5MA"])}]
    with tenant_scope("tn_aaaaaaaaaaaa"):
        a = inv.redact_context(msgs)[0]["content"]
    with tenant_scope("tn_bbbbbbbbbbbb"):
        b = inv.redact_context(msgs)[0]["content"]
    assert "[secret:" in a and "[secret:" in b and a != b


# ── 9. re-test qa 12.12 ──

APP_PW_SAID = [
    "Voici mon mot de passe d'application pour ma boîte : abcd efgh ijkl mnop",
    "Mon mot de passe d'application Gmail est abcd efgh ijkl mnop",
    "le mot de passe d'application de Google que Google m'a donné c'est abcdefghijklmnop",
    "Here is my app password for my mailbox: abcd efgh ijkl mnop",
    "my Gmail app password is abcd-efgh-ijkl-mnop thanks",
    "I generated an app-specific password for Outlook: abcdefghijklmnop",
    "mot de passe pour application Yahoo → abcd efgh ijkl mnop",
    "Voici le mdp d'application de ma boîte iCloud : « abcd efgh ijkl mnop »",
    "Passwort für App Gmail: abcdefghijklmnop",
    "app password: abcd efgh ijkl mnop",
    "j'ai créé un mot de passe d'application hier soir pour ma boîte perso chez Google, il est abcd efgh ijkl mnop",
    "mot de passe d'application\nabcd efgh ijkl mnop",
]


@pytest.mark.parametrize("said", APP_PW_SAID)
def test_a_pasted_app_password_is_masked_whatever_the_words_between_the_keyword_and_the_value(said):
    from nokker.qa.invariants import DeterministicInvariants

    for fn in (DeterministicInvariants().check_input, lambda t: type("R", (), {"text": DeterministicInvariants().scrub_output(t)})()):
        out = fn(said).text
        assert "abcd" not in out and "ijkl" not in out and "[secret:password-" in out, out


@pytest.mark.parametrize("plain", [
    "avec mais pour tous les jours", "j'ai relié mon application mail", "le mot de passe de l'application est dans le coffre",
    "app password", "mot de passe d'application : voir le champ sécurisé du panneau", "abcd efgh ijkl mnop",
    "mes 4 mots : avec mais pour tous", "Peux-tu m'expliquer comment créer un mot de passe d'application pour Gmail ? Il faut activer la validation.",
    "Je veux un mot de passe d'application. Ensuite avec mais pour tous"])
def test_four_ordinary_words_or_the_keyword_alone_are_never_masked(plain):
    from nokker.qa.invariants import DeterministicInvariants

    assert DeterministicInvariants().check_input(plain).text == plain


def test_in_the_first_steps_thread_the_environment_block_sends_to_the_panel_button_first_elsewhere_to_the_menu():
    from nokker.core import self_context as sc

    default = sc.render(channel="web", place="cloud", lang="fr")
    panel = sc.render(channel="web", place="cloud", lang="fr", first_steps=True)
    assert "menu du compte → Connecteurs" in default and "Relier ma boîte" not in default
    assert "Relier ma boîte" in panel and "Relier mon agenda" in panel and panel.index("Relier ma boîte") < panel.index("Connecteurs")
    assert len([ln for ln in panel.split("\n") if ln]) <= 5  # au plus 5 lignes, balises comprises
    for lang in T.LANGS:
        assert sc.render(channel="web", place="cloud", lang=lang, first_steps=True) != sc.render(channel="web", place="cloud", lang=lang)


def test_the_environment_hook_picks_the_panel_text_only_for_the_first_steps_thread(world):
    from nokker.api.server import self_context_hook
    from nokker.core.turn import Turn, TurnInput

    w = world
    fs_http.configure(w.svc)
    try:
        with tenant_scope(w.a.tenant_id):
            fs = w.svc.ensure_thread(w.a.account_id).id
            other = w.hub.create_thread("autre", w.a.account_id).id
        cloud = type("C", (), {"links": type("L", (), {"machines_of": staticmethod(lambda acc: [])})()})()
        hook = self_context_hook(cloud=cloud)

        def block(thread):
            t = Turn(thread_id=thread, index=0, input=TurnInput(thread, "comment je relie ma boîte mail ?", channel="api"))
            t.sender, t.lang = w.a.account_id, "fr"
            return hook(t)

        assert "Relier ma boîte" in block(fs) and "Relier ma boîte" not in block(other)
    finally:
        fs_http.configure(None)


def test_the_instruction_orders_the_panel_button_before_the_account_menu():
    for lang in T.LANGS:
        assert "Connecteurs" in T.CONSIGNE[lang] or "Connectors" in T.CONSIGNE[lang] or "Konnektoren" in T.CONSIGNE[lang] or "Connettori" in T.CONSIGNE[lang], lang
    assert "D'ABORD par le bouton du panneau" in T.CONSIGNE["fr"] and "FIRST with the panel button" in T.CONSIGNE["en"]


def test_a_member_who_joined_a_household_reads_join_not_create(world):
    w = world
    w.state[w.a.account_id] = Facts(household_done=True, household_member=True)
    with tenant_scope(w.a.tenant_id):
        step = next(s for s in w.svc.steps(w.a.account_id) if s["id"] == "household")
        assert step["status"] == "done" and step["variant"] == "member"
        fs = w.svc.ensure_thread(w.a.account_id).id
    tools, _ = _tools(w)
    lines = json.loads(_call(tools, w, "first_steps_state", {}, fs).content)["list"]
    assert "✅ Rejoindre ton foyer — Fait" in lines and not any("Créer ton foyer" in ln for ln in lines)
    w.state[w.a.account_id] = Facts(household_done=True)  # le payeur qui a invité : « Créer… », sans variante
    step = next(s for s in w.svc.steps(w.a.account_id) if s["id"] == "household")
    assert "variant" not in step
    w.state[w.a.account_id] = Facts(household_member=True)  # pas fait : pas de variante
    assert "variant" not in next(s for s in w.svc.steps(w.a.account_id) if s["id"] == "household")


# ── 9. langue d'interface (`X-Nokker-Lang`, 13.12) ──

@pytest.fixture(autouse=True)
def _restore_request_lang():
    """`set_request_lang` pose des variables de contexte : sans restauration, la langue d'un test fuit vers les suivants du worker."""
    from nokker.approvals import rule_labels as rl

    yield
    rl.set_request_lang(None, None, None)

def _ui_lang(w, header, *, account_lang=None):
    from nokker.api.server import ui_lang_of
    from nokker.approvals import rule_labels as rl

    w.tenancy.set_lang(w.a.account_id, account_lang)
    rl.set_request_lang(None, "/v1/first-steps", header)
    return ui_lang_of(w.tenancy)(w.a.account_id)


def test_default_account_follows_the_ui_header_an_explicit_account_language_wins_and_an_invalid_header_is_ignored(world):
    w = world
    assert _ui_lang(w, "en") == "en"  # compte par défaut + navigateur en : libellés EN
    assert _ui_lang(w, "fr", account_lang="en") == "en"  # le compte prime
    assert _ui_lang(w, "en", account_lang="fr") == "fr"  # `fr` explicite + en-tête en : FR
    assert _ui_lang(w, "de") is None and _ui_lang(w, "xx") is None and _ui_lang(w, "") is None  # invalide : ignoré (fr plus bas)
    assert w.tenancy.account(w.a.account_id).lang is None  # aucune écriture dans le compte


def test_the_state_lines_the_model_cites_are_english_for_a_default_account_with_the_english_ui(world):
    from nokker.approvals import rule_labels as rl
    from nokker.api.server import ui_lang_of

    w = world
    tools, _ = _tools(w)
    with tenant_scope(w.a.tenant_id):
        fs = w.svc.ensure_thread(w.a.account_id).id
    w.svc.lang_of = ui_lang_of(w.tenancy)
    with rl.ui_scope("en"):
        en = json.loads(_call(tools, w, "first_steps_state", {}, fs).content)["list"]
    assert any("Connect your mailbox" in x for x in en), en
    with rl.ui_scope(None):
        fr = json.loads(_call(tools, w, "first_steps_state", {}, fs).content)["list"]
    assert any("Relier ta boîte mail" in x for x in fr), fr


def test_the_web_turn_carries_the_ui_language_into_its_scope():
    from nokker.approvals import rule_labels as rl
    from nokker.core.turn import TurnInput

    assert TurnInput(thread_id="t", user_text="x", channel="api", sender="us_a", ui_lang="en").ui_lang == "en"
    rl.set_request_lang("fr-CH", None, "EN ")
    assert rl.ui_lang() == "en"  # casse et espaces tolérés
    rl.set_request_lang("fr-CH", None, None)
    assert rl.ui_lang() is None and rl.current_lang() == "fr"


def test_the_instruction_follows_the_ui_language_for_a_default_account(world):
    from nokker.api.server import ui_lang_of
    from nokker.approvals import rule_labels as rl

    w = world
    with tenant_scope(w.a.tenant_id):
        fs = w.svc.ensure_thread(w.a.account_id).id
    w.svc.lang_of = ui_lang_of(w.tenancy)
    with rl.ui_scope("en"):
        lang = w.svc.lang_of(w.a.account_id) or "fr"
    assert "Connect my mailbox" in w.svc.system_text(fs, lang) and "Relier ma boîte" not in w.svc.system_text(fs, lang)


def test_two_requests_in_a_row_on_the_same_thread_never_inherit_the_previous_language():
    """Un fil de serveur réutilisé (connexion persistante, relais) : la 2e requête, sans en-tête, ne lit rien de la 1re."""
    from nokker.approvals import rule_labels as rl

    seen: list = []

    def request(accept, header, *, sets=True, boom=False):
        tokens = rl.begin_request()  # ce que fait `Handler.handle_one_request`
        try:
            seen.append((rl.ui_lang(), rl.request_lang(), rl.current_lang()))  # lu AVANT que la requête ne pose quoi que ce soit
            if sets:
                rl.set_request_lang(accept, "/v1/x", header)
            if boom:
                raise RuntimeError("x")
        finally:
            rl.end_request(tokens)

    def run():
        request("en-US", "en")
        request(None, None)  # 2e requête : aucun en-tête
        with pytest.raises(RuntimeError):
            request("de", "en", boom=True)  # même une requête qui échoue ne laisse rien
        request(None, None, sets=False)  # OPTIONS : aucune langue posée
        seen.append((rl.ui_lang(), rl.request_lang(), rl.current_lang()))  # après la dernière : retour aux défauts

    t = threading.Thread(target=run)
    t.start()
    t.join()
    assert seen == [(None, None, "fr")] * 5, seen


def test_the_server_handler_wraps_every_request_in_the_language_scope():
    import inspect

    from nokker.api import server as srv

    src = inspect.getsource(srv.make_handler)
    assert "def handle_one_request" in src and "begin_request()" in src and "finally:" in src and "end_request(tokens)" in src
