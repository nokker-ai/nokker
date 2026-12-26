"""Arrêt du pod (SIGTERM) : les flux MCP vers le pool sont fermés proprement et les sessions du pool demandées à la fermeture
(`DELETE /sessions/{id}`) ; sans cela un redéploiement laissait une session orpheline (`inflight=1`, dev 12.12). Le SIGTERM arrête la
boucle d'écoute pour que le `finally` de `serve` s'exécute (Python meurt sinon sans aucun `finally`)."""
from __future__ import annotations

import os
import signal
import threading
import time

import httpx

from nokker.api.server import _close_browser_pools, _install_graceful_stop
from nokker.core.ports import ToolContext
from nokker.tenancy.context import tenant_scope
from nokker.tools.browser_pool import BrowserPoolSource


class Pool:
    def __init__(self, delete_status=200):
        self.n, self.deleted, self.delete_status = 0, [], delete_status

    def __call__(self, req: httpx.Request) -> httpx.Response:
        if req.method == "POST" and req.url.path == "/sessions":
            self.n += 1
            return httpx.Response(201, json={"session_id": f"s{self.n}", "mcp_url": f"http://pool/s/s{self.n}/mcp", "token": "t",
                                             "expires_at": "2099-01-01T00:00:00Z"})
        if req.method == "DELETE":
            self.deleted.append(req.url.path)
            return httpx.Response(self.delete_status, json={"closed": True, "profile_saved": True})
        return httpx.Response(404)


class Io:
    closed = 0

    def __init__(self, url, headers):
        pass

    def call(self, name, args):
        return "ok", False, None

    def close(self):
        Io.closed += 1


def _src(pool):
    Io.closed = 0
    return BrowserPoolSource(base_url="http://pool", api_token=lambda: "k", client=httpx.Client(transport=httpx.MockTransport(pool)),
                             mcp_factory=Io)


def _ctx():
    return ToolContext(thread_id="th", turn_index=0, channel="web", sender="us_a")


def test_close_all_closes_each_stream_and_asks_the_pool_to_close_each_session():
    pool, src = Pool(), None
    src = _src(pool)
    for tenant in ("tn_a", "tn_b"):
        with tenant_scope(tenant):
            src.call("browser_snapshot", {}, _ctx())
    assert src.close_all() == 2
    assert sorted(pool.deleted) == ["/sessions/s1", "/sessions/s2"] and Io.closed == 2
    assert src.close_all() == 0  # idempotent : plus rien à fermer
    with tenant_scope("tn_a"):  # un pod suivant (ou ce processus) rouvre au besoin
        src.call("browser_snapshot", {}, _ctx())
    assert pool.n == 3


def test_a_pool_that_refuses_or_is_down_never_blocks_the_shutdown():
    pool = Pool(delete_status=500)
    src = _src(pool)
    with tenant_scope("tn_a"):
        src.call("browser_snapshot", {}, _ctx())

    class Boom(Io):
        def close(self):
            raise RuntimeError("flux cassé")

    for s in src._sessions.values():
        s.io = Boom("u", {})
    assert src.close_all() == 1 and pool.deleted == ["/sessions/s1"]


def test_the_pool_source_is_found_under_the_payment_wrapper_and_ignored_when_absent():
    pool = Pool()
    src = _src(pool)
    with tenant_scope("tn_a"):
        src.call("browser_snapshot", {}, _ctx())

    class Wrapper:  # CheckoutWatch : `inner`
        def __init__(self, inner):
            self.inner = inner

    class Other:
        pass

    kernel = type("K", (), {"tools": type("T", (), {"tester_sources": [Other(), Wrapper(src), Wrapper(Wrapper(Other()))]})()})()
    assert _close_browser_pools(kernel) == 1 and pool.deleted == ["/sessions/s1"]
    assert _close_browser_pools(type("K", (), {})()) == 0


def test_sigterm_stops_the_listening_loop_so_the_finally_runs_and_the_old_handler_comes_back():
    stopped = threading.Event()
    httpd = type("H", (), {"shutdown": staticmethod(stopped.set)})()
    before = signal.getsignal(signal.SIGTERM)
    restore = _install_graceful_stop(httpd)
    try:
        assert signal.getsignal(signal.SIGTERM) is not before
        os.kill(os.getpid(), signal.SIGTERM)
        assert stopped.wait(2.0)
    finally:
        restore()
    assert signal.getsignal(signal.SIGTERM) is before
    time.sleep(0)


def test_off_the_main_thread_the_graceful_stop_installs_nothing():
    out = {}

    def run():
        out["restore"] = _install_graceful_stop(object())

    t = threading.Thread(target=run)
    t.start()
    t.join()
    out["restore"]()  # ne lève pas
