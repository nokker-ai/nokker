"""Pages créées en session et bulle `artifact` (docs/BUBBLES.md §10)."""
from __future__ import annotations

import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from nokker.bubbles.producers import Producers
from nokker.core.ports import ToolContext
from nokker.core.turn import InputCheck, ToolCall, ToolResult, Turn
from nokker.pages.store import MAX_BYTES, PageError, PageStore
from nokker.pages.tools import PageToolSource, PagingToolSource, page_states
from tests.unit.bubbles.conftest import clock, hub, rec  # noqa: F401 — fixtures du hub

HTML = b"<!doctype html><title>t</title><p>v1</p>"


class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t


class FakeCode:
    """write_file/patch d'une source de code : écrit vraiment dans le dossier (chemins relatifs ou sous /workspace)."""

    mount = "/workspace"

    def __init__(self, root: Path):
        self.root = root

    def specs(self):
        return []

    def call(self, name, arguments, ctx):
        p = str(arguments.get("path") or "")
        p = p[len(self.mount) + 1:] if p.startswith(self.mount + "/") else p
        (self.root / p).write_text(str(arguments.get("content") or arguments.get("new_string") or ""))
        return ToolResult(call_id="", name=name, content='{"bytes_written": 1}')


def ctx(thread="th_a"):
    return ToolContext(thread_id=thread, turn_index=0, channel="cli")


def test_store_versions_ids_and_limits(tmp_path):
    s = PageStore(tmp_path / "pages", clock=Clock())
    m = s.create("th_a", "out/index.html", "Rapport", HTML)
    assert m.page_id.startswith("pg_") and len(m.page_id) == 19 and m.version == 1 and not m.public
    assert s.create("th_a", "out/index.html", "", HTML).page_id == m.page_id  # une page par (fil, chemin)
    assert s.snapshot(m.page_id, HTML).version == 1  # même contenu : pas de version
    assert s.snapshot(m.page_id, b"<p>v2</p>").version == 2
    assert s.read(m.page_id)[1] == b"<!doctype html><p>v2</p>" and s.read(m.page_id, 1)[1] == HTML and s.read(m.page_id, 3) is None
    assert s.create("th_b", "out/index.html", "", HTML).page_id != m.page_id
    with pytest.raises(PageError):
        s.create("th_a", "logo.svg", "", b"<svg/>")
    with pytest.raises(PageError):
        s.create("th_a", "gros.html", "", b"x" * (MAX_BYTES + 1))
    again = PageStore(tmp_path / "pages")  # relu du disque
    assert again.get(m.page_id).version == 2 and again.by_path("th_a", "out/index.html").page_id == m.page_id
    assert "content" not in m.state() and set(m.state()) >= {"page_id", "path", "title", "version", "public"}


def test_signed_link_expires_and_is_bound_to_the_page(tmp_path):
    clock = Clock()
    s = PageStore(tmp_path / "pages", clock=clock)
    a, b = s.create("th_a", "a.html", "", HTML), s.create("th_a", "b.html", "", HTML)
    url, _ = s.link(a.page_id)
    exp, sig = url.split("exp=")[1].split("&sig=")
    assert s.verify(a.page_id, exp, sig) and not s.verify(b.page_id, exp, sig)
    clock.t += 3601
    assert not s.verify(a.page_id, exp, sig)


def test_page_create_then_writes_follow_the_file(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "index.html").write_bytes(HTML)
    store = PageStore(tmp_path / "pages")
    tools = PageToolSource(store, lambda _t: root)
    r = tools.call("page_create", {"path": "/workspace/index.html", "title": "Démo"}, ctx())
    assert not r.is_error and page_states(r.content)[0]["version"] == 1
    assert tools.call("page_create", {"path": "../hors.html"}, ctx()).is_error
    assert tools.call("page_create", {"path": "absent.html"}, ctx()).is_error
    paging = PagingToolSource(FakeCode(root), store, lambda _t: root)
    w = paging.call("write_file", {"path": "index.html", "content": "<p>v2</p>"}, ctx())
    assert page_states(w.content)[0]["version"] == 2
    other = paging.call("write_file", {"path": "notes.txt", "content": "x"}, ctx())
    assert page_states(other.content) == []  # pas une page
    assert page_states(paging.call("write_file", {"path": "index.html", "content": "<p>v3</p>"}, ctx("th_b")).content) == []


def test_producer_and_hub_keep_one_bubble_per_page(hub, tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "index.html").write_bytes(HTML)
    store = PageStore(tmp_path / "pages")
    hub.producers = Producers()
    hub.pages = store
    th = hub.create_thread("Démo", "alice")
    turn = Turn(thread_id=th.id, index=0, input=InputCheck(text="fais une page"), sender="alice")
    tools = PageToolSource(store, lambda _t: root)
    paging = PagingToolSource(FakeCode(root), store, lambda _t: root)
    call = ToolCall(id="c1", name="page_create", arguments={"path": "index.html", "title": "Démo"})
    hub.tool_executed(turn, call, None, tools.call("page_create", call.arguments, ctx(th.id)))
    w = ToolCall(id="c2", name="write_file", arguments={"path": "index.html", "content": "<p>v2</p>"})
    hub.tool_executed(turn, w, None, paging.call("write_file", w.arguments, ctx(th.id)))
    bubbles = [b for b in hub.bubbles.list_thread(th.id) if b.kind == "artifact"]
    assert len(bubbles) == 1 and bubbles[0].state["version"] == 2 and bubbles[0].status == "working"
    assert "<p>" not in str(bubbles[0].state)
    hub.turn_done(turn)
    assert hub.bubbles.get(bubbles[0].id).status == "done"
    dest = hub.create_thread("Autre", "alice")
    hub.transfer(bubbles[0].id, "alice", to_thread=dest.id, mode="move")
    assert store.get(bubbles[0].state["page_id"]).thread_id == dest.id


def test_client_cannot_create_an_artifact(hub):
    from nokker.bubbles.types import BubbleError

    th = hub.create_thread("Démo", "alice")
    with pytest.raises(BubbleError):
        hub.create_bubble(th.id, "alice", kind="artifact", title="x", state={"page_id": "pg_0000000000000000"})


def _get(port, path, token=None):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}",
                                 headers={"Authorization": f"Bearer {token}"} if token else {})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def test_routes_serve_private_pages_with_sandbox_headers(tmp_path):
    from nokker.local.api import LOCAL_OWNER
    from nokker.api.server import make_handler
    from tests.unit.api.test_approvals_routes import make_kernel_with_approvals
    from nokker.approvals.memory import InMemoryApprovals
    from tests.unit.test_local_api import _api, _req

    approvals = InMemoryApprovals()
    kernel, _ = make_kernel_with_approvals(approvals)
    api = _api(tmp_path)
    api.state_dir = tmp_path / "state"  # jamais le vrai ~/.config/nokker
    meta = api.pages.create("th_a", "index.html", "Démo", HTML)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(kernel, {api.token: LOCAL_OWNER}, approvals=approvals,
                                                               local_api=api))
    port = httpd.server_address[1]
    api.allowed_hosts = frozenset({f"127.0.0.1:{port}"})
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        assert _get(port, f"/v1/pages/{meta.page_id}")[0] == 404  # privée : n'existe pas pour un inconnu
        status, headers, body = _get(port, f"/v1/pages/{meta.page_id}", api.token)
        assert status == 200 and body == HTML
        from nokker.pages.store import PAGES_CSP

        assert headers["Content-Security-Policy"] == PAGES_CSP and "allow-same-origin" not in \
            headers["Content-Security-Policy"] and headers["X-Content-Type-Options"] == "nosniff"
        assert headers["Content-Security-Policy"] == (
            "default-src 'none'; img-src data: blob:; style-src 'unsafe-inline'; font-src data:; form-action 'none'; "
            "base-uri 'none'; frame-src 'none'; sandbox")  # l'en-tête exact, servi par le vrai handler : SANS script
        assert _req(port, f"/v1/pages/{meta.page_id}/link", body={})[0] == 401
        status, link = _req(port, f"/v1/pages/{meta.page_id}/link", token=api.token, body={})
        assert status == 200 and _get(port, link["url"])[2] == HTML  # l'iframe, sans en-tête
        assert _get(port, link["url"].replace("sig=", "sig=0"))[0] == 404
        status, dl = _req(port, f"/v1/pages/{meta.page_id}/link", token=api.token, body={"download": True})
        status2, headers2, body2 = _get(port, dl["url"])
        assert status2 == 200 and body2 == HTML and headers2["Content-Disposition"].startswith('attachment; filename="')
        assert ".html" in headers2["Content-Disposition"]
        assert _get(port, dl["url"].replace("&dl=1", ""))[0] == 404  # la signature couvre le téléchargement
        assert _get(port, link["url"].replace("&sig=", "&dl=1&sig="))[0] == 404
        assert "Content-Disposition" not in _get(port, link["url"])[1]
        assert "public_url" not in link  # privée : pas de lien à copier
        import hashlib

        published = api.pages.publish(meta.page_id, 1, hashlib.sha256(HTML).hexdigest())  # après la carte (§7.26)
        assert _get(port, f"/v1/pages/{meta.page_id}")[0] == 404  # publique : jamais par son page_id sans preuve
        api.setup.state["relay_host"] = "atelier.nokker.app"
        pub = _req(port, f"/v1/pages/{meta.page_id}/link", token=api.token, body={})[1]
        assert pub["public_url"] == f"https://atelier--pub.nokker.app/{published.public_id}"
        assert _get(port, "/v1/pages/pg_zzzz")[0] == 404

        def delete(token=None):
            req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/pages/{meta.page_id}", method="DELETE",
                                         headers={"Authorization": f"Bearer {token}"} if token else {})
            try:
                with urllib.request.urlopen(req, timeout=5) as r:
                    return r.status
            except urllib.error.HTTPError as e:
                return e.code

        assert delete() == 401  # supprimer : le propriétaire local seulement
        assert delete(api.token) == 200 and api.pages.get(meta.page_id) is None
        assert _get(port, f"/v1/pages/{meta.page_id}", api.token)[0] == 404 and delete(api.token) == 404
    finally:
        httpd.shutdown()


def test_pages_are_off_until_clients_know_the_kind(tmp_path):
    """Recette du 24.10 : la CLI des releases rc.5 plante sur un kind de bulle inconnu → pas de `page_create` par défaut."""
    from tests.unit.test_local_api import _api

    api = _api(tmp_path)
    api.state_dir = tmp_path / "state"
    names = {s.name for src in api.tool_sources() for s in src.specs()}
    assert "page_create" not in names
    api.pages_enabled = True
    assert "page_create" in {s.name for src in api.tool_sources() for s in src.specs()}


def test_relayed_page_needs_the_tunnel_secret(tmp_path):
    """Par la passerelle : le relais dit le compte (cookie vérifié) ; cru seulement avec le secret du tunnel."""
    import urllib.request as ur

    from nokker.api.server import make_handler
    from nokker.approvals.memory import InMemoryApprovals
    from nokker.local.api import LOCAL_OWNER
    from tests.unit.api.test_approvals_routes import make_kernel_with_approvals
    from tests.unit.test_local_api import _api

    approvals = InMemoryApprovals()
    kernel, _ = make_kernel_with_approvals(approvals)
    api = _api(tmp_path)
    api.state_dir = tmp_path / "state"
    api.tunnel = type("T", (), {"secret": "s3cr3t-tunnel"})()
    meta = api.pages.create("th_a", "index.html", "Démo", HTML)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(kernel, {api.token: LOCAL_OWNER}, approvals=approvals,
                                                               local_api=api))
    port = httpd.server_address[1]
    api.allowed_hosts = frozenset({f"127.0.0.1:{port}"})
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    def get(headers):
        req = ur.Request(f"http://127.0.0.1:{port}/v1/pages/{meta.page_id}", headers=headers)
        try:
            with ur.urlopen(req, timeout=5) as r:
                return r.status
        except urllib.error.HTTPError as e:
            return e.code

    try:
        relay = {"X-Nokker-Relay": "1", "X-Nokker-Pages": "1", "X-Nokker-Account": "tn_pierre"}
        assert get(relay) == 404  # imitation locale des en-têtes du relais
        assert get({**relay, "X-Nokker-Tunnel": "faux"}) == 404
        assert get({**relay, "X-Nokker-Tunnel": "s3cr3t-tunnel"}) == 200
        assert get({"X-Nokker-Relay": "1", "X-Nokker-Pages": "1", "X-Nokker-Tunnel": "s3cr3t-tunnel"}) == 404  # sans compte
    finally:
        httpd.shutdown()


def test_the_relay_serves_the_same_pages_csp_as_the_core_and_closes_every_way():
    """Le relais (`deploy/gateway/relay.py`, autre déploiement, `aiohttp` absent d'ici) : ses constantes sont lues dans le
    source ; elles valent celles du noyau, sans script, formulaire, fenêtre ni cadre ; le lien « Signaler » ne s'ouvre plus
    dans une fenêtre."""
    import ast
    import pathlib

    from nokker.pages.store import PAGES_CSP, PUBLIC_PAGES_CSP

    text = (pathlib.Path(__file__).resolve().parents[2] / "deploy" / "gateway" / "relay.py").read_text(encoding="utf-8")
    consts = {t.id: ast.literal_eval(n.value) for n in ast.parse(text).body if isinstance(n, ast.Assign)
              for t in n.targets if getattr(t, "id", "") in ("PAGES_CSP", "PUBLIC_CSP")}
    assert consts["PAGES_CSP"] == PAGES_CSP and consts["PUBLIC_CSP"] == PUBLIC_PAGES_CSP
    for csp in (PAGES_CSP, PUBLIC_PAGES_CSP):
        for part in ("default-src 'none'", "form-action 'none'", "frame-src 'none'", "base-uri 'none'"):
            assert part in csp
        assert "allow-" not in csp and "script-src" not in csp and csp.endswith("sandbox")
    assert 'target="_blank"' not in text


def test_inert_page_removes_the_tags_the_csp_does_not_close_and_keeps_the_rest():
    from nokker.pages.sanitize import inert_page

    ok = ('<!doctype html><html><head><meta charset="utf-8"><title>t</title><style>p{color:red}</style></head>'
          '<body><h1>Bilan &amp; co é</h1><a href="https://exemple.ch/x">lien</a><img src="data:image/png;base64,AA=="></body></html>').encode()
    assert inert_page(ok) == ok  # une page ordinaire ressort identique
    bad = (b'<META HTTP-EQUIV="Refresh" content="0;url=https://x.test"><BASE href="https://x.test/">'
           b'<LINK rel=dns-prefetch href="//x.test"><a PING="https://x.test" href="#">a</a>'
           b'<noscript><link rel=preconnect href=https://x.test></noscript><svg><a ping=x /></svg>'
           b'<meta http-equiv=&#82;efresh content="0;url=y"><link rel=stylesheet href=https://x.test/a.css>')
    out = inert_page(bad).lower()
    for gone in (b"http-equiv", b"<base", b"<link", b"ping", b"x.test/a.css"):
        assert gone not in out, (gone, out)
    assert b'<a href="#">a</a>' in inert_page(bad)
    assert inert_page(b"") == b"<!doctype html>"  # un seul doctype, écrit par nous


def test_the_store_and_the_mirror_copies_are_served_inert(tmp_path):
    import base64

    from nokker.cloud import mirror_pages as mp
    from nokker.pages.store import PageStore

    src = b'<!doctype html><meta http-equiv="refresh" content="0;url=https://x.test"><p>bonjour</p><a ping="https://x.test" href="#">a</a>'
    store = PageStore(tmp_path / "pages")
    meta = store.create("th_a", "i.html", "t", src)
    body = store.read(meta.page_id)[1]
    assert b"http-equiv" not in body and b"ping" not in body and b"<p>bonjour</p>" in body
    banner = mp.with_banner(mp.inert_page(src), 1.0)
    assert b"http-equiv" not in banner and base64.b64encode(banner)


def test_inert_page_removes_frames_with_their_content_and_srcdoc():
    """`frame-src 'none'` bloque le chargement mais le navigateur résout quand même le nom : plus aucun cadre dans la page."""
    from nokker.pages.sanitize import inert_page

    host = "secret" + "-token.example.test"  # nom factice, en deux morceaux
    for html in (f'<p>a</p><iframe src="https://{host}"></iframe><p>b</p>',
                 f'<p>a</p><iframe src="https://{host}" /><p>b</p>',
                 f'<p>a</p><IFRAME SRC=//{host}>x<iframe src="//{host}">y</iframe>z</IFRAME><p>b</p>',
                 f'<p>a</p><frameset><frame src="https://{host}"></frameset><p>b</p>',
                 f'<p>a</p><portal src="https://{host}"></portal><fencedframe src="https://{host}"></fencedframe><p>b</p>',
                 f'<p>a</p><frame src="https://{host}"><p>b</p>',
                 f'<p>a</p><object data="https://{host}"><param name=x value=y>repli</object><p>b</p>',
                 f'<p>a</p><embed src="https://{host}"><p>b</p>'):
        out = inert_page(html.encode()).decode()
        assert host not in out and not any(k in out.lower() for k in ("frame", "portal", "object", "embed")), html
        assert "<p>a</p>" in out  # `<iframe />` : pour le navigateur un cadre ouvert, la suite part avec lui (échec fermé)
    assert inert_page(f'<iframe src="https://{host}"></iframe><p>b</p>'.encode()) == b"<!doctype html><p>b</p>"  # cadre fermé : la suite reste
    assert inert_page(b"<iframe>cache</iframe><p>reste</p>") == b"<!doctype html><p>reste</p>"
    out = inert_page(b'<div srcdoc="<script>1</script>" class="x">t</div>').decode()
    assert "srcdoc" not in out and 'class="x"' in out


_M = '<meta http-equiv="refresh" content="0;url=https://temoin.invalid/?d=x">'
_PIEGES = [_M, f"<!-->{_M}-->", f"<!--->{_M}-->", f"<textarea><!--</textarea>{_M}-->", f"<title><!--</title>{_M}-->",
           f"<xmp><!--</xmp>{_M}-->", f"<!-- a --!>{_M}-->", f"<style><!--</style>{_M}-->", f"<noscript><!--</noscript>{_M}-->",
           f"<![CDATA[>{_M}]]>", f'<!doctype x "{_M}">', f"<?x >{_M}", f'<p title="</p>{_M}">',
           '<meta http-equiv=refresh/content="0;url=https://temoin.invalid/">',
           '<meta http-equiv="refresh" content="0;url=https://temoin.invalid/?d=x"', _M.upper(),
           '<meta http-equiv="&#114;efresh" content="0;url=https://temoin.invalid/">', f"<svg><style><!--</style>{_M}-->",
           f"<template>{_M}</template>", f"<select><!--</select>{_M}-->", f"<plaintext>{_M}", f"<noembed><!--</noembed>{_M}-->",
           f"<iframe><!--</iframe>{_M}-->", f"<!x {_M}>", f"<!--[if IE]>{_M}<![endif]-->{_M}"]


def test_inert_page_is_a_whitelist_rewrite_traps_leave_no_redirect():
    """Rien du HTML reçu n'est recopié : ce que le navigateur lit autrement que `html.parser` ne change rien à la sortie."""
    from nokker.pages.sanitize import inert_page

    for html in _PIEGES:
        out = inert_page(f"<p>avant</p>{html}<p>après</p>".encode()).decode()
        assert "<meta" not in out.lower() and "<!--" not in out and "<![" not in out and "<?" not in out, (html, out)
        assert out.startswith("<!doctype html>") and out.count("<!") == 1 and "<p>avant</p>" in out, (html, out)


def test_inert_page_keeps_ordinary_pages_and_drops_unlisted_markup():
    from nokker.pages.sanitize import inert_page

    png = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAEElEQVR4nGM4EaABRAwQCgAljgUBqTNxyAAAAABJRU5ErkJggg=="
    ok = (f'<!doctype html><html lang="ar" dir="rtl"><head><meta charset="utf-8"><title>t</title><style>@font-face{{font-family:F;'
          f'src:url(data:font/woff2;base64,AAAA)}}h1{{background:linear-gradient(90deg,#fff,#eee)}}</style></head><body dir="rtl">'
          f'<h1 style="color:red">مرحبا</h1><table border="1"><tr><td colspan="2">x</td></tr></table><img src="{png}" alt="a">'
          '<pre>&lt;script&gt; ici</pre><a href="#top">a</a><a href="https://ok.test/p?q=1">b</a></body></html>').encode()
    assert inert_page(ok) == ok
    long = ("<!doctype html><html><body>" + "".join(f"<p>ligne {i} " + "x" * 40 + "</p>" for i in range(9000)) + "</body></html>").encode()
    assert len(long) > 500_000 and inert_page(long) == long  # aucune troncature
    out = inert_page(b'<div onclick="x()" data-x="1"><a href="  jAvA\tScRiPt:1" target="_blank">j</a><img src="data:text/html,<p>">'
                     b'<form action="https://e.test"><input name="n"><button>go</button></form><video src="//v.test"></video>'
                     b'<script>1</script><link rel="preconnect" href="//p.test"></div>').decode()
    for gone in ("onclick", "data-x", "javascript", "target", "data:text", "<form", "<input", "<video", "<script", "<link", "p.test"):
        assert gone not in out.lower().replace("\t", ""), gone


def test_inert_page_no_external_resource_only_the_csp_would_block():
    from nokker.pages.sanitize import inert_page

    out = inert_page(b'<p>a</p><img src="https://x.test/a.png" alt="Logo"><img src="//x.test/b.png"><p>b</p>').decode()
    assert "x.test" not in out and "<img" not in out and "Logo" in out and "<p>b</p>" in out
    png = "data:image/png;base64,AAAA"
    css = ("@import url(https://x.test/a.css); @IMPORT 'https://x.test/b.css'; p{background:url('https://x.test/b.png')} "
           'r{background:image-set("https://x.test/c.png" 1x)} s{background:-webkit-image-set(url(https://x.test/d.png) 1x)} '
           f"u{{background:url({png})}} v{{background:linear-gradient(90deg,#fff,#eee)}}")
    for page in (f"<style>{css}</style>", f'<p style="{css.replace(chr(34), chr(39))}">x</p>'):
        out = inert_page(page.encode()).decode()
        assert "x.test" not in out and "@import" not in out.lower(), out
        assert f"url({png})" in out and "linear-gradient(90deg,#fff,#eee)" in out, out
    for hidden in ("u\\72l(https://x.test/z)", "\\75rl(https://x.test/z)", "@\\69mport 'https://x.test/z'"):
        out = inert_page(f"<style>p{{{hidden}}}</style>".encode()).decode()
        assert "x.test" not in out, (hidden, out)


def test_preview_csp_lets_a_dev_app_call_its_own_origin_but_nothing_else():
    """Aperçu du serveur de dev d'une session de code : scripts, /api et websocket de l'origine qui sert l'aperçu ; aucune image ni appel distant."""
    from nokker.pages.store import PAGE_HEADERS, PREVIEW_CSP, PREVIEW_HEADERS

    d = {p.split()[0]: p.split()[1:] for p in PREVIEW_CSP.split(";") if p.strip()}
    assert d["connect-src"] == ["'self'"] and d["default-src"] == ["'none'"] and "https:" not in PREVIEW_CSP and "http:" not in PREVIEW_CSP
    assert d["img-src"] == ["'self'", "data:", "blob:"] and "'self'" in d["script-src"] and "allow-same-origin" not in d["sandbox"]
    assert PREVIEW_HEADERS["Content-Security-Policy"] == PREVIEW_CSP and PREVIEW_CSP != PAGE_HEADERS["Content-Security-Policy"]
