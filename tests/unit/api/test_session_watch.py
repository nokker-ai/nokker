"""Veille de révocation des flux `/v1/events` : un flux légitime n'est JAMAIS fermé pour une base lente ou en panne (seule une réponse certaine
« session ou appareil absent / révoqué » le ferme), UNE requête groupée par période pour tous les flux, jamais d'accès base dans la boucle d'un flux."""
from __future__ import annotations

import logging
import time
import urllib.request

from nokker.api import server as server_mod
from tests.unit.api.test_session_revocation_routes import _login, _setup


def _open(srv, token):
    return urllib.request.urlopen(urllib.request.Request(srv.url("/v1/events"), headers={"Authorization": f"Bearer {token}"}), timeout=10)


def _alive(resp) -> bool:
    """Un flux gardé rend ses battements (`: keep-alive`) ; un flux fermé rend `b""` (fin de flux)."""
    for _ in range(40):
        line = resp.readline()
        if line == b"":
            return False
        if line.startswith(b": keep-alive"):
            return True
    return True


def _ended(resp, within: float = 3.0) -> bool:
    """Le flux se termine-t-il (`b""`) dans le délai ? Un flux vivant rend des battements sans fin."""
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        if resp.readline() == b"":
            return True
    return False


def test_a_database_error_never_closes_a_stream_then_a_deleted_device_does(monkeypatch, caplog):
    monkeypatch.setattr(server_mod, "STREAM_REVALIDATE_S", 0.1)
    caplog.set_level(logging.WARNING, logger="nokker.api.server")
    ap, srv, bench, phone = _setup()
    calls = {"n": 0}
    real = ap.revoked_among

    def flaky(tokens):
        calls["n"] += 1
        if calls["n"] <= 6:  # la base lève pendant 6 battements
            raise ConnectionError("base indisponible")
        return real(tokens)

    ap.revoked_among = flaky  # type: ignore[method-assign]
    try:
        resp = _open(srv, "tok-bench")
        deadline = time.monotonic() + 8
        while calls["n"] < 6 and time.monotonic() < deadline:
            time.sleep(0.05)
        assert calls["n"] >= 6 and _alive(resp)  # 6 battements en échec : le flux est GARDÉ
        warnings = [r for r in caplog.records if "veille des flux" in r.getMessage()]
        assert len(warnings) == 1 and "ConnectionError" in warnings[0].getMessage()  # UN avertissement pour la cause, pas une trace par battement
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR and r.exc_info]  # aucune trace d'exception
        ap.delete_device(bench.id)  # réponse certaine : appareil absent
        body = resp.read()  # rend la main à la FIN du flux
        assert body.replace(b": keep-alive\n\n", b"").strip() == b""
    finally:
        srv.stop()


def test_fifty_streams_cost_one_grouped_query_per_period_and_the_loop_never_reads_the_base(monkeypatch):
    monkeypatch.setattr(server_mod, "STREAM_REVALIDATE_S", 0.2)
    ap, srv, bench, phone = _setup()
    batches: list[int] = []
    real = ap.revoked_among

    def counting(tokens):
        tokens = list(tokens)
        batches.append(len(tokens))
        return real(tokens)

    ap.revoked_among = counting  # type: ignore[method-assign]
    verifies = {"n": 0}
    real_verify = ap.verify_session

    def counting_verify(token):
        verifies["n"] += 1
        return real_verify(token)

    streams = []
    try:
        for i in range(50):
            _login(ap, bench if i % 2 else phone, f"tok-{i}")
        ap.verify_session = counting_verify  # type: ignore[method-assign]
        for i in range(50):
            streams.append(_open(srv, f"tok-{i}"))
        time.sleep(0.5)  # les en-têtes partent avant la vérification d'ouverture côté serveur : on laisse finir les 50 ouvertures
        verifies_after_open = verifies["n"]
        b0, t0 = len(batches), time.monotonic()
        time.sleep(1.5)
        elapsed = time.monotonic() - t0
        assert len(batches) - b0 <= elapsed / 0.2 + 2  # une requête par période (≈ 8 en 1,5 s), pas 50 par période
        assert max(batches) == 50  # et elle porte TOUS les flux
        assert verifies["n"] == verifies_after_open  # aucune vérification unitaire pendant que les 50 flux vivent : la boucle des flux ne touche pas la base
        ap.delete_device(bench.id)  # la moitié des flux (appareil banc) se ferme, l'autre moitié reste
        time.sleep(0.8)
        assert all(_ended(s, 3.0) for s in streams[1::2])  # les 25 flux de l'appareil supprimé (jetons impairs) se ferment
        assert not any(_ended(s, 0.6) for s in streams[0::2][:3])  # ceux de l'autre appareil restent (échantillon)
    finally:
        for s in streams:
            s.close()
        srv.stop()


def test_the_watch_stops_its_thread_when_no_stream_is_watched(monkeypatch):
    monkeypatch.setattr(server_mod, "STREAM_REVALIDATE_S", 0.1)
    ap, srv, bench, phone = _setup()
    try:
        resp = _open(srv, "tok-phone")
        assert _alive(resp)
        resp.close()
        time.sleep(0.8)
        names = [t.name for t in __import__("threading").enumerate()]
        assert "nokker-session-watch" not in names
    finally:
        srv.stop()


def test_an_exception_after_the_registration_leaves_no_token_and_no_thread(monkeypatch):
    """Un incident entre l'inscription à la veille et la boucle (ici : la présence `opened` lève) ne laisse ni jeton surveillé ni fil : la
    désinscription est dans le `finally`, qui couvre toute l'ouverture (la souscription au bus aussi)."""
    import threading

    monkeypatch.setattr(server_mod, "STREAM_REVALIDATE_S", 0.1)

    class BoomPresence:
        def opened(self, who):
            raise RuntimeError("présence en panne")

        def beat(self, who):
            pass

        def closed(self, who):
            pass

    monkeypatch.setattr(server_mod.app_presence_mod, "service", lambda: BoomPresence())
    monkeypatch.setattr(server_mod, "is_account", lambda who: True)
    ap, srv, bench, phone = _setup()
    watch = srv.httpd.RequestHandlerClass.session_watch
    try:
        try:
            resp = _open(srv, "tok-phone")
            resp.read()  # le serveur a levé après les en-têtes : fin de flux anormale côté client
        except Exception:  # noqa: BLE001
            pass
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and (watch._tokens or "nokker-session-watch" in [t.name for t in threading.enumerate()]):
            time.sleep(0.05)
        assert watch._tokens == {} and not watch._revoked  # plus aucun jeton surveillé
        assert "nokker-session-watch" not in [t.name for t in threading.enumerate()]  # le fil s'est arrêté
    finally:
        srv.stop()
