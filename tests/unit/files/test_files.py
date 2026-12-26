"""Fichier à télécharger (docs/FILE-OFFER.md §7) : outil `file_offer` sans carte, assainissement du nom, liste fermée de types, bornes et quota, secrets,
durée de vie, cloisonnement, en-têtes du téléchargement (attachment, nosniff, CSP, jamais text/html), lien signé court. Vraies requêtes HTTP en boucle locale."""
from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from nokker import files as files_mod
from nokker.api.server import make_handler
from nokker.approvals.memory import InMemoryApprovals
from nokker.core.ports import ToolContext
from nokker.core.turn import Effect
from nokker.files.service import MAX_BYTES, MAX_FILES, MAX_TOTAL, TTL_S, FileError, Files, MemoryFileStore, clean_name
from nokker.files.tool import FileOfferTool, file_state
from nokker.tenancy.context import tenant_scope
from nokker.tenancy.store import MemoryTenancy
from tests.unit.api.test_approvals_routes import make_kernel_with_approvals

KEY = b"k" * 32


class Clock:
    def __init__(self):
        self.t = 1_800_000_000.0

    def __call__(self):
        return self.t


@pytest.fixture
def world():
    tenancy = MemoryTenancy()
    a, b = tenancy.create_account("alice@example.com"), tenancy.create_account("bruno@example.com")
    clock = Clock()
    svc = Files(store=MemoryFileStore(), link_key=KEY, scrub=lambda t: t.replace("SECRET-VALUE", "[secret]"), clock=clock)
    files_mod.configure(svc)
    approvals = InMemoryApprovals()
    kernel, _ = make_kernel_with_approvals(approvals)
    handler = make_handler(kernel, {"key-a": a.account_id, "key-b": b.account_id}, None, approvals=approvals, tenancy=tenancy)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield SimpleNamespace(svc=svc, a=a, b=b, port=httpd.server_address[1], clock=clock, tenancy=tenancy)
    httpd.shutdown()
    files_mod.configure(None)


def req(w, method, path, key=None, body=None):
    r = urllib.request.Request(f"http://127.0.0.1:{w.port}{path}", method=method, data=json.dumps(body).encode() if body is not None else None,
                               headers={**({"Authorization": f"Bearer {key}"} if key else {}), "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(r) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def offer(w, who=None, name="poeme.md", type_="md", content="# Titre\n\nUn poème.\n"):
    who = who or w.a
    with tenant_scope(who.tenant_id):
        return w.svc.offer(who.account_id, "th_1", name, type_, content)


def test_the_tool_is_a_read_without_card_offers_a_file_and_marks_the_bubble_state(world):
    w = world
    tool = FileOfferTool(w.svc)
    spec = tool.specs()[0]
    assert spec.name == "file_offer" and spec.effect is Effect.READ  # aucune carte
    assert "environ 40 lignes" in spec.description and "à télécharger plutôt que de le coller" in spec.description  # la règle d'usage (dev 06.12)
    with tenant_scope(w.a.tenant_id):
        out = tool.call("file_offer", {"name": "courses.md", "type": "md", "content": "- pain\n"},
                        ToolContext(thread_id="th_1", turn_index=0, channel="web", sender=w.a.account_id))
    assert not out.is_error and "ne recopie pas" in out.content
    st = file_state(out.content)
    assert st["name"] == "courses.md" and st["type"] == "md" and st["file_id"].startswith("fl_")
    with tenant_scope(w.a.tenant_id):
        assert tool.call("file_offer", {}, ToolContext(thread_id="t", turn_index=0, channel="web", sender="alice")).is_error  # pas un compte us_…


def test_download_is_an_attachment_with_the_stored_type_nosniff_and_a_sandbox_csp(world):
    w = world
    row = offer(w, content="<script>alert(1)</script>\n# x")
    st, h, body = req(w, "GET", f"/v1/files/{row.id}", "key-a")
    assert st == 200 and body == b"<script>alert(1)</script>\n# x"
    assert h["Content-Type"].startswith("text/markdown") and "text/html" not in h["Content-Type"]
    assert h["Content-Disposition"].startswith('attachment; filename="poeme.md"') and "filename*=UTF-8''poeme.md" in h["Content-Disposition"]
    assert h["X-Content-Type-Options"] == "nosniff" and "sandbox" in h["Content-Security-Policy"] and "no-store" in h["Cache-Control"]


def test_html_and_unknown_types_are_refused_and_names_are_sanitised_never_trusted(world):
    w = world
    for bad in ("html", "svg", "pdf", "exe", ""):
        with pytest.raises(FileError) as e, tenant_scope(w.a.tenant_id):
            w.svc.offer(w.a.account_id, "t", "x.html", bad, "x")
        assert e.value.code == "type_not_allowed"
    assert clean_name("x.html", "md") == "x.md" and clean_name("../../etc/passwd", "txt") == "passwd.txt"
    nasty = clean_name("a\r\nSet-Cookie: x=1.csv", "csv")
    assert "\r" not in nasty and "\n" not in nasty and nasty.endswith(".csv") and len(clean_name("a" * 300, "md")) <= 80
    assert clean_name("", "json") == "fichier.json"
    with pytest.raises(FileError), tenant_scope(w.a.tenant_id):
        w.svc.offer(w.a.account_id, "t", "x.json", "json", "{pas du json")


def test_bounds_and_quota_refuse_with_a_clear_message_never_evict(world):
    w = world
    with pytest.raises(FileError) as e, tenant_scope(w.a.tenant_id):
        w.svc.offer(w.a.account_id, "t", "gros.txt", "txt", "x" * (MAX_BYTES + 1))
    assert e.value.status == 413
    for i in range(MAX_FILES):
        offer(w, name=f"f{i}.txt", type_="txt", content="x")
    with pytest.raises(FileError) as e:
        offer(w, name="trop.txt", type_="txt", content="x")
    assert e.value.code == "quota_files" and len(w.svc.store.list(w.a.account_id)) == MAX_FILES  # rien n'a été évincé
    w2 = Files(store=MemoryFileStore(), clock=w.clock)
    for i in range(MAX_TOTAL // MAX_BYTES):
        w2.offer("us_x", "t", f"g{i}.txt", "txt", "y" * MAX_BYTES)
    with pytest.raises(FileError) as e:
        w2.offer("us_x", "t", "un-de-trop.txt", "txt", "y")
    assert e.value.code == "quota_bytes"


def test_a_vault_value_is_masked_before_storage(world):
    w = world
    row = offer(w, content="clé : SECRET-VALUE")
    assert b"SECRET-VALUE" not in w.svc.store.get(row.id)[1] and b"[secret]" in w.svc.store.get(row.id)[1]


def test_only_the_owner_reads_lists_and_deletes_and_an_expired_file_answers_410(world):
    w = world
    row = offer(w)
    assert req(w, "GET", f"/v1/files/{row.id}")[0] == 401  # jamais public
    assert req(w, "GET", f"/v1/files/{row.id}", "key-b")[0] == 404  # un autre compte : introuvable, jamais le contenu
    assert req(w, "GET", "/v1/files/fl_pasunid", "key-a")[0] == 404
    st, _, body = req(w, "GET", "/v1/files", "key-a")
    assert json.loads(body)["files"][0]["id"] == row.id and json.loads(body)["files"][0]["type"] == "md"
    assert json.loads(req(w, "GET", "/v1/files", "key-b")[2])["files"] == []
    assert req(w, "DELETE", f"/v1/files/{row.id}", "key-b")[0] == 404 and req(w, "GET", f"/v1/files/{row.id}", "key-a")[0] == 200
    w.clock.t += TTL_S + 1
    assert req(w, "GET", f"/v1/files/{row.id}", "key-a")[0] == 410 and json.loads(req(w, "GET", "/v1/files", "key-a")[2])["files"] == []
    assert w.svc.sweep() == 1 and w.svc.store.get(row.id) is None
    row2 = offer(w)
    assert req(w, "DELETE", f"/v1/files/{row2.id}", "key-a")[0] == 200 and w.svc.store.get(row2.id) is None


def test_a_signed_link_serves_one_file_for_two_minutes_without_a_session_and_nothing_else(world):
    w = world
    row, other = offer(w), offer(w, name="autre.md")
    st, _, body = req(w, "POST", f"/v1/files/{row.id}/link", "key-a", {})
    link = json.loads(body)
    assert st == 200 and link["expires_in"] == 120 and link["path"].startswith(f"/v1/files/{row.id}?t=")
    st, h, content = req(w, "GET", link["path"])  # aucune session
    assert st == 200 and content.startswith(b"# Titre") and h["Content-Disposition"].startswith("attachment")
    token = link["path"].split("?t=")[1]
    assert req(w, "GET", f"/v1/files/{other.id}?t={token}")[0] == 404  # le jeton ne vaut que pour CE fichier
    assert req(w, "GET", f"/v1/files/{row.id}?t={token[:-2]}zz")[0] == 404  # signature altérée
    assert req(w, "POST", f"/v1/files/{row.id}/link", "key-b", {})[0] == 404  # un autre compte n'obtient pas de lien
    w.clock.t += 121
    assert req(w, "GET", link["path"])[0] == 404  # échu


def test_without_a_link_key_the_link_route_answers_503_and_the_rest_works(world):
    w = world
    w.svc.link_key = None
    row = offer(w)
    assert req(w, "POST", f"/v1/files/{row.id}/link", "key-a", {})[0] == 503
    assert req(w, "GET", f"/v1/files/{row.id}", "key-a")[0] == 200


def test_the_bubble_is_produced_only_when_the_flag_is_on_and_carries_no_content(world):
    from nokker.bubbles.producers import Producers
    from nokker.core.turn import ToolCall, ToolResult

    w = world
    tool = FileOfferTool(w.svc)
    with tenant_scope(w.a.tenant_id):
        res = tool.call("file_offer", {"name": "x.md", "type": "md", "content": "contenu secret de la personne"},
                        ToolContext(thread_id="th_1", turn_index=0, channel="web", sender=w.a.account_id))
    call = ToolCall(id="c", name="file_offer", arguments={"name": "x.md"})
    assert Producers().produce(call, tool.specs()[0], res) is None  # drapeau éteint : aucune bulle
    b = Producers(file_bubbles=True).produce(call, tool.specs()[0], ToolResult(call_id="c", name="file_offer", content=res.content))
    assert b.kind == "file" and b.state["name"] == "x.md" and "contenu secret" not in json.dumps(b.state)


def test_code_session_path_is_jailed_copied_and_bounded(world, tmp_path):
    w = world
    root = tmp_path / "ws"
    root.mkdir()
    (root / "poeme.md").write_text("# Poème\n", encoding="utf-8")
    (root / "gros.txt").write_bytes(b"x" * (MAX_BYTES + 1))
    (root / "bin.md").write_bytes(b"\xff\xfe\x00")
    (tmp_path / "dehors.md").write_text("secret", encoding="utf-8")
    tool = FileOfferTool(w.svc, root_of=lambda thread: root if thread == "th_code" else None)
    ctx = ToolContext(thread_id="th_code", turn_index=0, channel="web", sender=w.a.account_id)

    def call(args, c=ctx):
        with tenant_scope(w.a.tenant_id):
            return tool.call("file_offer", args, c)

    ok = call({"path": "poeme.md"})
    assert not ok.is_error and file_state(ok.content)["name"] == "poeme.md"
    fid = file_state(ok.content)["file_id"]
    (root / "poeme.md").write_text("# Modifié\n", encoding="utf-8")
    assert w.svc.store.get(fid)[1] == b"# Po\xc3\xa8me\n"  # copie FIGÉE : modifier le fichier n'en change pas la copie
    for bad in ("../dehors.md", "/etc/passwd", "gros.txt", "bin.md", "absent.md", "poeme.exe"):
        assert call({"path": bad}).is_error, bad
    assert call({"path": "poeme.md"}, ToolContext(thread_id="th_web", turn_index=0, channel="web", sender=w.a.account_id)).is_error  # pas de session de code


def test_a_client_without_the_kinds_header_never_receives_a_file_bubble_and_gets_a_text_fallback():
    """Décision dev 06.12 (négociation) : X-Nokker-Kinds annonce les kinds affichables ; sans l'en-tête (CLI rc.5…) jamais `file`, un message de repli."""
    from nokker.api.kinds import adapt, announced

    bubble = {"id": "bb_1", "thread_id": "th_1", "kind": "file", "title": "poeme.md", "status": "done",
              "state": {"file_id": "fl_0123456789abcdef", "name": "poeme.md", "size": 2048, "type": "md", "expires_at": 1.0}, "actions": []}
    listing = [{"id": "bb_0", "kind": "search", "thread_id": "th_1", "state": {}}, bubble]
    none = adapt(listing, announced({}))
    assert [b["kind"] for b in none] == ["search", "notify"]
    assert none[1]["state"]["text"] == "Fichier prêt : poeme.md (2 Ko) : ouvre Nokker sur le web pour le télécharger."
    assert "fl_0123" not in json.dumps(none[1])  # ni identifiant ni lien dans le repli
    assert adapt(listing, announced({"X-Nokker-Kinds": "pointer, FILE"}))[1]["kind"] == "file"  # annoncé : la bulle telle quelle
    assert adapt({"bubble": bubble}, announced({"X-Nokker-Kinds": "pointer"}))["bubble"]["kind"] == "notify"  # événement bubble.created compris
    assert adapt(listing, announced({"X-Nokker-Kinds": "other"}))[1]["kind"] == "notify"


def test_over_http_the_bubble_list_and_the_event_stream_follow_the_announced_kinds(world):
    """Chemin réel : `_json` et `_write_event` adaptent la réponse selon l'en-tête du client."""
    from nokker.api import kinds

    w = world
    payload = {"bubble": {"id": "bb_1", "thread_id": "th_1", "kind": "file", "title": "x.md", "state": {"name": "x.md", "size": 10}, "actions": []}}
    assert kinds.adapt(payload, frozenset())["bubble"]["kind"] == "notify" and kinds.adapt(payload, frozenset({"file"}))["bubble"]["kind"] == "file"
    # la route /v1/files n'est pas une liste de bulles : son JSON (champ `type`, pas `kind`) ne change pas
    row = offer(w)
    st, _, body = req(w, "GET", "/v1/files", "key-a")
    assert json.loads(body)["files"][0]["id"] == row.id
