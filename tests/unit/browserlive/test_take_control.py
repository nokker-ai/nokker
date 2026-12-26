"""« Prendre la main » (lot C du pool, docs/BROWSER-POOL.md) contre un faux gestionnaire : l'écran demandé au pool, la bulle
`browser_control` et le Telegram du testeur, l'attente ≤ 120 s, et la SÉCURITÉ (l'URL d'écran n'est jamais dans le texte rendu au
modèle, ni dans un journal, ni dans la bulle d'un fil partagé, ni vers un autre compte que le propriétaire)."""
from __future__ import annotations

import json
import logging

import httpx
import pytest

from nokker.api import kinds
from nokker.browserlive import control_state
from nokker.browserlive.control import TakeControl
from nokker.core.ports import ToolContext
from nokker.telegram.notify import BrowserControlNotifier
from nokker.tenancy.context import tenant_scope
from nokker.tools.browser_pool import BrowserPoolSource

SCREEN = "https://app.nokker.ai/browser/Zx9-SECRET-SCREEN-TOKEN-0123456789"


class Pool:
    """Faux gestionnaire : /sessions, /sessions/{id}, /screen, /wait."""

    def __init__(self):
        self.blocked = None  # needs_human courant
        self.wait_state = "resumed"
        self.screen_status = 201
        self.reqs: list[tuple[str, str, dict]] = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        path, body = req.url.path, (json.loads(req.content) if req.content else {})
        self.reqs.append((req.method, path, body))
        assert req.headers["Authorization"] == "Bearer pool-key"
        if req.method == "POST" and path == "/sessions":
            return httpx.Response(201, json={"session_id": "s1", "mcp_url": "http://pool/s/s1/mcp", "token": "tok",
                                             "expires_at": "2099-01-01T00:00:00Z"})
        if req.method == "GET" and path == "/sessions/s1":
            return httpx.Response(200, json={"session_id": "s1", "state": "active", "needs_human": self.blocked})
        if req.method == "POST" and path == "/sessions/s1/screen":
            if self.screen_status != 201:
                return httpx.Response(self.screen_status, json={"error": "nope"})
            return httpx.Response(201, json={"url": SCREEN, "expires_at": "2026-12-07T20:00:00Z", "mode": body["mode"]})
        if req.method == "POST" and path == "/sessions/s1/wait":
            if self.wait_state == "resumed":
                self.blocked = None
            return httpx.Response(200, json={"state": self.wait_state})
        return httpx.Response(404, json={"error": "?"})

    def calls(self, method, suffix):
        return [r for r in self.reqs if r[0] == method and r[1].endswith(suffix)]


class FakeMcp:
    def __init__(self, url, headers):
        pass

    def call(self, name, args):
        return f"ok {name}", False, None


class Hub:
    def __init__(self, audience=("us_a",)):
        self.bubbles, self.updates, self.audience = [], [], set(audience)

    def create_kernel_bubble(self, thread_id, *, kind, title="", state=None, status="idle", actions=None):
        b = type("B", (), {"id": f"bu_{len(self.bubbles) + 1}"})()
        self.bubbles.append({"id": b.id, "thread": thread_id, "kind": kind, "title": title, "state": dict(state), "status": status})
        return b

    def update_from_kernel(self, bubble_id, *, state=None, status=None, title=None, if_version=None):
        self.updates.append({"id": bubble_id, "state": dict(state), "status": status})

    def thread_audience(self, thread_id):
        return self.audience


@pytest.fixture
def w(monkeypatch):
    pool, hub, sent = Pool(), Hub(), []
    ctl = TakeControl(hub=hub, owner_ok=lambda tenant, sender: sender == "us_a" and tenant == "tn_a",
                      notify=lambda tenant, host, url: sent.append((tenant, host, url)))
    control_state.configure(ctl)
    src = BrowserPoolSource(base_url="http://pool", api_token=lambda: "pool-key",
                            client=httpx.Client(transport=httpx.MockTransport(pool)), mcp_factory=FakeMcp)
    yield type("W", (), dict(pool=pool, hub=hub, sent=sent, ctl=ctl, src=src))
    control_state.configure(None)


def ctx(sender="us_a", thread="tn_a:th1"):
    return ToolContext(thread_id=thread, turn_index=0, channel="web", sender=sender)


def call(w, name="browser_click", args=None, **kw):
    with tenant_scope("tn_a"):
        return w.src.call(name, args or {}, ctx(**kw))


def block(w, since="2026-12-07T19:00:00Z", reason="captcha", url="https://shop.example/checkout?x=1"):
    w.pool.blocked = {"since": since, "url": url, "reason": reason, "screen_url": None}


def test_nothing_changes_when_the_session_is_not_blocked(w):
    r = call(w)
    assert not r.is_error and "ok browser_click" in r.content and "Passation" not in r.content
    assert w.pool.calls("POST", "/screen") == [] and w.hub.bubbles == [] and w.sent == []


def test_blocked_then_resumed_sends_the_link_everywhere_but_to_the_model_and_waits_120_s(w):
    block(w)
    r = call(w)
    assert not r.is_error and "Passation à l'humain (captcha)" in r.content and "rendu la main" in r.content
    assert SCREEN not in r.content and "SECRET" not in r.content and "app.nokker.ai" not in r.content  # JAMAIS dans le contexte du modèle
    (_, _, body), = w.pool.calls("POST", "/screen")
    assert body == {"mode": "control", "ttl_s": 900}
    (_, _, wait), = w.pool.calls("POST", "/wait")
    assert wait == {"timeout_s": 120}
    assert w.sent == [("tn_a", "shop.example", SCREEN)]  # Telegram du testeur, hôte seulement dans le texte
    (b,) = w.hub.bubbles
    assert b["kind"] == "browser_control" and b["thread"] == "tn_a:th1" and b["status"] == "working"
    assert b["state"]["screen_url"] == SCREEN and b["state"]["state"] == "waiting" and b["state"]["reason"] == "captcha"
    assert b["state"]["url_host"] == "shop.example" and b["state"]["mode"] == "control" and b["state"]["control_id"].startswith("ctl_")
    (u,) = w.hub.updates  # repris : la bulle se referme SANS l'URL
    assert u["state"]["state"] == "resumed" and "screen_url" not in u["state"] and u["status"] == "done"


def test_still_blocked_says_so_keeps_the_link_and_refuses_browser_tools_until_the_person_is_done(w):
    block(w)
    w.pool.wait_state = "still_blocked"
    r = call(w)
    assert "pas encore rendu la main" in r.content and "c'est fait" in r.content and SCREEN not in r.content
    assert w.hub.updates == []  # la bulle attend toujours
    n_screen = len(w.pool.calls("POST", "/screen"))
    r2 = call(w, "browser_snapshot")  # le modèle insiste : refusé, lecture comprise, rien n'atteint le navigateur
    assert r2.is_error and "la personne a la main" in r2.content and "ok browser_snapshot" not in r2.content
    assert len(w.pool.calls("POST", "/screen")) == n_screen and len(w.sent) == 1  # pas de second lien
    w.pool.blocked = None  # la personne a rendu la main (et l'a dit)
    r3 = call(w, "browser_snapshot")
    assert not r3.is_error and "ok browser_snapshot" in r3.content
    assert w.hub.updates and "screen_url" not in w.hub.updates[-1]["state"]


def test_a_new_block_after_a_resume_sends_a_new_link_but_the_same_block_never_does(w):
    block(w, since="t1")
    call(w)
    w.pool.wait_state = "still_blocked"
    block(w, since="t2")
    call(w)
    assert len(w.pool.calls("POST", "/screen")) == 2 and len(w.sent) == 2


def test_the_session_closed_while_waiting(w):
    block(w)
    w.pool.wait_state = "closed"
    r = call(w)
    assert "s'est fermée" in r.content and w.hub.updates[-1]["state"]["state"] == "closed" and "screen_url" not in w.hub.updates[-1]["state"]


def test_only_the_account_owner_can_take_over_no_link_for_anyone_else(w):
    block(w)
    r = call(w, sender="us_other")
    assert "seule la personne propriétaire" in r.content
    assert w.pool.calls("POST", "/screen") == [] and w.hub.bubbles == [] and w.sent == []
    r = call(w, sender=None)
    assert "seule la personne propriétaire" in r.content and w.pool.calls("POST", "/screen") == []


def test_a_screen_that_cannot_be_opened_is_said_plainly_without_bubble_or_telegram(w):
    block(w)
    w.pool.screen_status = 503
    r = call(w)
    assert "écran de prise en main n'est pas disponible" in r.content and "Ne tente PAS" in r.content
    assert w.hub.bubbles == [] and w.sent == [] and w.pool.calls("POST", "/wait") == []


def test_in_a_shared_thread_the_url_stays_off_the_bubble_and_goes_to_telegram_only(w):
    w.hub.audience = {"us_a", "us_b"}
    block(w)
    call(w)
    assert "screen_url" not in w.hub.bubbles[0]["state"] and w.sent[0][2] == SCREEN


def test_a_subagent_works_in_the_thread_of_the_person(w):
    block(w)
    call(w, thread="tn_a:th1/sa-abc")
    assert w.hub.bubbles[0]["thread"] == "tn_a:th1"


def test_the_url_is_never_logged_at_any_level(w, caplog):
    caplog.set_level(logging.DEBUG)
    block(w)
    w.pool.wait_state = "still_blocked"
    call(w)
    w.sent.clear()
    w.pool.screen_status = 500
    block(w, since="t9")
    call(w)
    assert SCREEN not in caplog.text and "SECRET" not in caplog.text


def test_a_pool_that_does_not_answer_never_breaks_the_tool(w):
    class Down:
        def request(self, *a, **k):
            raise httpx.ConnectError("down")

        def post(self, *a, **k):
            return httpx.Response(201, json={"session_id": "s1", "mcp_url": "http://pool/s/s1/mcp", "token": "tok",
                                             "expires_at": "2099-01-01T00:00:00Z"})

    w.src.client = Down()
    r = call(w)
    assert not r.is_error and "ok browser_click" in r.content


def test_housekeeping_tools_are_not_checked(w):
    block(w)
    assert "Passation" not in call(w, "browser_close").content and w.pool.calls("POST", "/screen") == []


def test_the_flag_off_leaves_the_pool_client_exactly_as_before():
    control_state.configure(None)
    pool = Pool()
    pool.blocked = {"since": "t", "url": "https://x.test", "reason": "captcha"}
    src = BrowserPoolSource(base_url="http://pool", api_token=lambda: "pool-key",
                            client=httpx.Client(transport=httpx.MockTransport(pool)), mcp_factory=FakeMcp)
    with tenant_scope("tn_a"):
        r = src.call("browser_click", {}, ctx())
    assert "Passation" not in r.content and [x for x in pool.reqs if x[1] != "/sessions"] == []  # pas même un GET de plus


# ── Telegram, bulle négociée ──

class Bot:
    def __init__(self):
        self.sent = []

    def send_private_link(self, chat, text, label, url):
        self.sent.append((chat, text, label, url))


def test_telegram_message_is_short_has_one_button_and_never_the_url_in_the_text():
    from nokker.tenancy.store import MemoryTenancy

    ten = MemoryTenancy()
    a = ten.create_account("alice@example.com")
    ten.bind_identity(a.account_id, "telegram", "111")
    bot = Bot()
    BrowserControlNotifier(tenancy=ten, bot=bot)(a.tenant_id, "shop.example", SCREEN)
    assert bot.sent == [("111", "Nina est bloquée sur shop.example : prends la main", "Prendre la main", SCREEN)]
    assert SCREEN not in bot.sent[0][1]
    nobody = ten.create_account("bob@example.com")  # Telegram non relié : rien
    BrowserControlNotifier(tenancy=ten, bot=bot)(nobody.tenant_id, "x.test", SCREEN)
    assert len(bot.sent) == 1


def test_telegram_bot_disables_the_link_preview_with_the_new_option(monkeypatch):
    from nokker.telegram.adapter import BotApi

    seen = {}
    monkeypatch.setattr(BotApi, "_call", lambda self, method, payload: seen.update(method=method, payload=payload))
    BotApi("t").send_private_link(111, "texte", "Prendre la main", SCREEN)
    assert seen["method"] == "sendMessage" and seen["payload"]["link_preview_options"] == {"is_disabled": True}
    assert "disable_web_page_preview" not in seen["payload"] and seen["payload"]["reply_markup"]["inline_keyboard"][0][0]["url"] == SCREEN
    assert SCREEN not in seen["payload"]["text"]


def test_a_client_that_does_not_announce_the_kind_gets_a_notify_without_any_link():
    bubble = {"id": "bu_1", "thread_id": "th", "kind": "browser_control", "title": "t",
              "state": {"state": "waiting", "url_host": "shop.example", "screen_url": SCREEN, "control_id": "ctl_x"}}
    out = kinds.adapt([bubble], frozenset())
    assert out[0]["kind"] == "notify" and SCREEN not in json.dumps(out) and "shop.example" in out[0]["state"]["text"]
    assert kinds.adapt([bubble], frozenset({"browser_control"}))[0]["kind"] == "browser_control"


@pytest.mark.parametrize("lang,title", [("fr", "Prendre la main sur shop.example"), ("en", "Take over on shop.example"),
                                        ("de", "Auf shop.example übernehmen"), ("it", "Prendi il controllo su shop.example"),
                                        ("pt", "Prendre la main sur shop.example"), (None, "Prendre la main sur shop.example")])
def test_the_bubble_title_follows_the_language_of_the_account(w, lang, title):
    w.ctl.lang_of = lambda tenant: lang
    block(w)
    call(w)
    assert w.hub.bubbles[0]["title"] == title


def test_the_bubble_title_without_a_host_and_with_a_broken_language_lookup(w):
    w.ctl.lang_of = lambda tenant: (_ for _ in ()).throw(RuntimeError("base"))
    block(w, url="")
    call(w)
    assert w.hub.bubbles[0]["title"] == "Prendre la main"
