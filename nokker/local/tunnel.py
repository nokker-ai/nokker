"""Client du tunnel de la passerelle `nokker.app` (docs/LOKKAL.md §7.5, format exact : docs/GATEWAY.md §3).

Le noyau local ouvre UNE connexion sortante WebSocket vers le relais (`wss://relay.nokker.app/v1/tunnel`, sous-protocole
`nokker-tunnel.v1`, `Authorization: Bearer <jeton de machine>`, suit `HTTPS_PROXY`), et rejoue chaque requête relayée
sur le noyau local (`local_base`) ou sur l'interface web (`web_base`, hors `/v1`) :
  relais → machine : {"t":"req","id","method","path","headers":[[k,v]…],"body":"<b64>","more"} (+ {"t":"body"…})
  machine → relais : {"t":"res","id","status","headers","body","more"} (+ une {"t":"body"…} par événement SSE)
  les deux : {"t":"cancel","id"} ; {"t":"ping"} / {"t":"pong"} toutes les 25 s.
Reconnexion à attente croissante (1 s → 60 s, avec aléa) ; `4001` = un tunnel plus récent a pris la place : on
s'arrête. Le Host `<nom>.nokker.app` posé par le relais n'est accepté par le noyau que tant que le tunnel est ouvert
(`on_up` / `on_down`).
"""
from __future__ import annotations

import asyncio
import base64
import json
import secrets
import logging
import random
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

logger = logging.getLogger("nokker.local.tunnel")

SUBPROTOCOL = "nokker-tunnel.v1"
MAX_FRAME = 1024 * 1024
CHUNK = 256 * 1024  # corps découpé en trames de 256 Kio (base64 < 1 Mio)
MAX_IN_FLIGHT = 64
MAX_BODY = 50 * 1024 * 1024  # même plafond que le relais (413 au-delà) : un relais fautif ne remplit pas la RAM
PING_S = 25.0
# Écran de passation d'un site connecté depuis le téléphone (docs/CONNECTED-SITES.md §4.3) : le SEUL WebSocket que le
# tunnel ouvre côté machine, vers le web de Lokkal (qui relaie à `sites-chrome`, où le ticket décide). Même règle que
# le relais (chemin exact, ticket dans l'URL).
import re as _re  # noqa: E402

SCREEN_WS_RE = _re.compile(r"^/sites/screen/st_[a-z0-9]{10}/websockify\?ticket=[A-Za-z0-9_-]{20,64}$")
SCREEN_CHUNK = 256 * 1024
_HOP = {"connection", "keep-alive", "transfer-encoding", "upgrade", "content-length", "set-cookie"}


class _Inbound:
    """Corps des requêtes en cours d'arrivée, trame par trame. `feed` rend `(req, corps)` quand la requête est
    complète, `"too_big"` la première fois qu'elle dépasse `limit` (le reste de ses trames est ensuite jeté), `None`
    sinon. `cancel` oublie tout ce qui concerne la requête : rien ne reste en mémoire si le relais abandonne."""

    def __init__(self, limit: int = MAX_BODY) -> None:
        self.limit = limit
        self.pending: dict[int, dict[str, Any]] = {}
        self.chunks: dict[int, list[bytes]] = {}
        self.sizes: dict[int, int] = {}
        self.refused: set[int] = set()

    def feed(self, msg: dict[str, Any]) -> Any:
        rid = int(msg["id"])
        more = bool(msg.get("more"))
        if msg.get("t") == "req":
            self.cancel(rid)
            self.pending[rid] = msg
            self.chunks[rid], self.sizes[rid] = [], 0
            data = base64.b64decode(msg.get("body") or "")
        elif rid in self.refused:
            if not more:
                self.refused.discard(rid)
            return None
        elif rid not in self.pending:
            return None  # trame d'une requête inconnue ou déjà annulée
        else:
            data = base64.b64decode(msg.get("data") or "")
        self.sizes[rid] += len(data)
        if self.sizes[rid] > self.limit:
            self.cancel(rid)
            if more:
                self.refused.add(rid)
            return "too_big"
        self.chunks[rid].append(data)
        if more:
            return None
        req, body = self.pending.pop(rid), b"".join(self.chunks.pop(rid))
        self.sizes.pop(rid, None)
        return req, body

    def cancel(self, rid: int) -> None:
        self.pending.pop(rid, None)
        self.chunks.pop(rid, None)
        self.sizes.pop(rid, None)
        self.refused.discard(rid)


REVOKE_CONFIRM_S = 60.0  # délai minimal entre deux révocations explicites avant d'effacer le lien (tests : 0)
REVOKED_CODES = frozenset({"machine_revoked", "machine_unknown"})


def revocation_code(body: Any) -> str:
    """Le code de révocation du JSON du noyau (`{"error": {"code": …}}`) dans un corps de réponse, ou "" (HTML, JSON sans code
    reconnu, corps absent ou illisible : jamais une révocation)."""
    try:
        data = json.loads(body.decode("utf-8") if isinstance(body, bytes | bytearray) else body)
    except (ValueError, TypeError, AttributeError):
        return ""
    err = data.get("error") if isinstance(data, dict) else None
    code = err.get("code") if isinstance(err, dict) else None
    return code if isinstance(code, str) and code in REVOKED_CODES else ""


@dataclass
class Tunnel:
    url: str
    machine_token: str
    local_base: str  # ex. http://127.0.0.1:8742 (l'API du noyau)
    web_base: str | None = None  # ex. http://web:8080 (fichiers de l'interface, hors /v1)
    on_up: Callable[[], None] | None = None
    on_down: Callable[[], None] | None = None
    # Appelé (sans argument) quand le relais dit que la machine est RÉVOQUÉE (fermeture 4003 ou refus 401/403 à la connexion) : le lien local doit
    # passer à « délié » ; le tunnel s'arrête (inutile de retenter avec un jeton révoqué).
    on_revoked: Callable[[], None] | None = None
    state: str = "down"
    # Preuve qu'une requête arrive par CE tunnel (et non d'un processus local qui imiterait les en-têtes du relais) :
    # ajoutée à chaque requête rejouée, vérifiée par le serveur avant de croire `X-Nokker-Account` (pages, §10.3).
    secret: str = field(default_factory=lambda: secrets.token_hex(16), repr=False)
    _stop: threading.Event = field(default_factory=threading.Event, init=False, repr=False)
    _thread: threading.Thread | None = field(default=None, init=False, repr=False)
    _tasks: dict[int, asyncio.Task] = field(default_factory=dict, init=False, repr=False)
    _loop: Any = field(default=None, init=False, repr=False)
    _ws: Any = field(default=None, init=False, repr=False)
    _wsq: dict[int, asyncio.Queue] = field(default_factory=dict, init=False, repr=False)  # flux d'écran ouverts
    _revoke_seen: float | None = field(default=None, init=False, repr=False)  # 1ʳᵉ révocation explicite (monotonic)

    # ── cycle de vie ──
    def start(self) -> None:
        self._thread = threading.Thread(target=lambda: asyncio.run(self._run()), name="nokker-tunnel", daemon=True)
        self._thread.start()

    @property
    def running(self) -> bool:
        """Lancé et pas arrêté : sert à ne jamais ouvrir un second tunnel pendant que le premier tourne."""
        return self._thread is not None and self._thread.is_alive() and not self._stop.is_set()

    def stop(self) -> None:
        """Arrête le tunnel : la connexion ouverte est fermée tout de suite, l'état passe à `down`."""
        self._stop.set()
        loop, ws = self._loop, self._ws
        if loop is not None and ws is not None:
            try:
                loop.call_soon_threadsafe(lambda: asyncio.ensure_future(ws.close()))
            except RuntimeError:  # boucle déjà terminée
                pass
        self._set("down")

    def _set(self, state: str) -> None:
        if state == self.state:
            return
        self.state = state
        cb = self.on_up if state == "up" else self.on_down
        try:
            if cb is not None:
                cb()
        except Exception:  # noqa: BLE001 — un rappel en panne ne coupe pas le tunnel
            logger.exception("rappel du tunnel en échec")

    async def _run(self) -> None:
        import websockets

        delay = 1.0
        self._loop = asyncio.get_running_loop()
        while not self._stop.is_set():
            try:
                async with websockets.connect(
                        self.url, subprotocols=[SUBPROTOCOL], max_size=MAX_FRAME,
                        additional_headers={"Authorization": f"Bearer {self.machine_token}"},
                        ping_interval=None, proxy=True) as ws:
                    self._ws = ws
                    if self._stop.is_set():  # arrêté pendant la connexion
                        return
                    self._set("up")
                    self._revoke_seen = None  # connecté : toute révocation annoncée avant est caduque
                    delay = 1.0
                    await self._serve(ws)
                    if self._stop.is_set():
                        return
            except Exception as e:  # noqa: BLE001 — réseau, relais redémarré : on retente
                code = getattr(getattr(e, "rcvd", None), "code", None)
                refused = getattr(getattr(e, "response", None), "status_code", None)
                explicit = (code == 4003 and getattr(getattr(e, "rcvd", None), "reason", "") != "") or (
                    refused in (401, 403, 404) and revocation_code(getattr(getattr(e, "response", None), "body", None)))
                if explicit:
                    # Un refus ISOLÉ n'efface jamais le lien : il faut un signal EXPLICITE (code du noyau dans le corps, ou
                    # fermeture 4003 motivée) confirmé une seconde fois, après au moins REVOKE_CONFIRM_S. Entre les deux, le lien
                    # est gardé et le tunnel retente. Tout autre refus (401/403 nu, HTML d'ingress, 5xx) = coupure ordinaire.
                    now = time.monotonic()
                    if self._revoke_seen is None or now - self._revoke_seen < REVOKE_CONFIRM_S:
                        if self._revoke_seen is None:
                            self._revoke_seen = now
                            logger.warning("révocation annoncée (%s) : à confirmer dans %.0f s, lien gardé", code or refused,
                                           REVOKE_CONFIRM_S)
                        explicit = False
                else:
                    self._revoke_seen = None
                if explicit:
                    logger.info("machine révoquée côté nokker.ai (%s), confirmée : lien local retiré, arrêt du tunnel", code or refused)
                    self._set("down")
                    self._stop.set()
                    if self.on_revoked is not None:
                        try:
                            self.on_revoked()
                        except Exception:  # noqa: BLE001
                            logger.exception("rappel de révocation en échec")
                    return
                if code == 4001:
                    logger.info("tunnel remplacé par un plus récent (4001) : arrêt")
                    self._set("down")
                    return
                logger.info("tunnel coupé (%s) : nouvel essai dans %.0f s", type(e).__name__, delay)
            self._set("down")
            if self._stop.is_set():
                return
            await asyncio.sleep(delay + random.uniform(0, delay / 2))
            delay = min(delay * 2, 60.0)

    async def _serve(self, ws: Any) -> None:
        inbound = _Inbound()

        async def pinger() -> None:
            while True:
                await asyncio.sleep(PING_S)
                await ws.send(json.dumps({"t": "ping"}))

        ping = asyncio.create_task(pinger())
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(60.0, read=3600.0)) as client:
                async for raw in ws:
                    if self._stop.is_set():
                        return
                    msg = json.loads(raw)
                    kind = msg.get("t")
                    if kind == "ping":
                        await ws.send(json.dumps({"t": "pong"}))
                    elif kind == "cancel":
                        rid = int(msg["id"])
                        task = self._tasks.pop(rid, None)
                        if task is not None:
                            task.cancel()
                        inbound.cancel(rid)  # annulée pendant l'arrivée de son corps
                    elif kind == "wsopen":
                        rid = int(msg["id"])
                        if len(self._tasks) >= MAX_IN_FLIGHT or not self.web_base \
                                or not SCREEN_WS_RE.match(str(msg.get("path") or "")):
                            await ws.send(json.dumps({"t": "wsclose", "id": rid}))
                            continue
                        q: asyncio.Queue = asyncio.Queue()
                        self._wsq[rid] = q
                        self._tasks[rid] = asyncio.create_task(self._screen(ws, rid, msg, q))
                    elif kind in ("ws", "wsclose"):
                        q2 = self._wsq.get(int(msg["id"]))
                        if q2 is not None:
                            q2.put_nowait(msg)
                    elif kind in ("req", "body"):
                        rid = int(msg["id"])
                        got = inbound.feed(msg)
                        if got == "too_big":
                            await ws.send(json.dumps(_res(rid, 413, [["content-type", "application/json"]], json.dumps(
                                {"error": {"message": "corps de requête trop gros (50 Mio au plus)"}}).encode())))
                        elif got is not None:
                            req, body = got
                            if len(self._tasks) >= MAX_IN_FLIGHT:
                                await ws.send(json.dumps(_res(rid, 503, [], "tunnel saturé".encode())))
                                continue
                            self._tasks[rid] = asyncio.create_task(self._forward(ws, client, rid, req, body))
        finally:
            ping.cancel()
            for t in self._tasks.values():
                t.cancel()
            self._tasks.clear()

    async def _screen(self, ws: Any, rid: int, msg: dict[str, Any], q: asyncio.Queue) -> None:
        """Flux noVNC : WebSocket local vers le web de Lokkal (`/sites/screen/…/websockify?ticket=…`), relayé trame
        par trame. Ticket refusé ou écran fermé : `wsclose`, le relais répond 403 au navigateur."""
        import websockets

        url = _re.sub(r"^http", "ws", str(self.web_base).rstrip("/")) + str(msg["path"])
        protos = [p for p in (msg.get("protocols") or []) if isinstance(p, str)][:2] or None
        try:
            async with websockets.connect(url, subprotocols=protos, max_size=4 * SCREEN_CHUNK,
                                          additional_headers={"X-Nokker-Tunnel": self.secret}, proxy=None) as lws:
                await ws.send(json.dumps({"t": "wsok", "id": rid}))

                async def down() -> None:  # écran → relais
                    async for data in lws:
                        raw = data if isinstance(data, bytes) else data.encode()
                        for i in range(0, len(raw), SCREEN_CHUNK):
                            await ws.send(json.dumps({"t": "ws", "id": rid, "data": _b64(raw[i:i + SCREEN_CHUNK])}))

                async def up() -> None:  # relais → écran
                    while True:
                        m = await q.get()
                        if m.get("t") != "ws":
                            return
                        await lws.send(base64.b64decode(m.get("data") or ""))

                tasks = [asyncio.create_task(down()), asyncio.create_task(up())]
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in tasks:
                    task.cancel()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 — ticket refusé (403), écran arrêté : le relais ferme le flux
            logger.info("écran relayé refusé ou fermé : %s", type(e).__name__)
        finally:
            self._wsq.pop(rid, None)
            self._tasks.pop(rid, None)
            try:
                await ws.send(json.dumps({"t": "wsclose", "id": rid}))
            except Exception:  # noqa: BLE001 — tunnel déjà fermé
                pass

    async def _forward(self, ws: Any, client: httpx.AsyncClient, rid: int, req: dict[str, Any], body: bytes) -> None:
        path = str(req.get("path") or "/")
        base = self.local_base if path.startswith("/v1/") or path == "/healthz" or not self.web_base else self.web_base
        headers = [(k, v) for k, v in req.get("headers") or [] if k.lower() not in _HOP and k.lower() != "x-nokker-tunnel"]
        headers.append(("X-Nokker-Tunnel", self.secret))
        try:
            async with client.stream(str(req.get("method") or "GET"), base.rstrip("/") + path, headers=headers,
                                     content=body or None) as r:
                out = [[k, v] for k, v in r.headers.items() if k.lower() not in _HOP]
                if r.headers.get("content-type", "").startswith("text/event-stream"):
                    await ws.send(json.dumps(_res(rid, r.status_code, out, b"", more=True)))
                    async for chunk in r.aiter_raw():
                        await ws.send(json.dumps({"t": "body", "id": rid, "data": _b64(chunk), "more": True}))
                    await ws.send(json.dumps({"t": "body", "id": rid, "data": "", "more": False}))
                    return
                data = await r.aread()
                head, rest = data[:CHUNK], data[CHUNK:]
                await ws.send(json.dumps(_res(rid, r.status_code, out, head, more=bool(rest))))
                while rest:
                    part, rest = rest[:CHUNK], rest[CHUNK:]
                    await ws.send(json.dumps({"t": "body", "id": rid, "data": _b64(part), "more": bool(rest)}))
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 — le relais reçoit une réponse, jamais un silence
            logger.warning("requête relayée %s en échec : %s", path, e)
            await ws.send(json.dumps(_res(rid, 502, [["content-type", "application/json"]],
                                          json.dumps({"error": {"message": "Nokker est injoignable sur ta machine"}}).encode())))
        finally:
            self._tasks.pop(rid, None)


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def _res(rid: int, status: int, headers: list, body: bytes, more: bool = False) -> dict[str, Any]:
    return {"t": "res", "id": rid, "status": status, "headers": headers, "body": _b64(body), "more": more}


__all__ = ["SUBPROTOCOL", "Tunnel"]
