"""Côté noyau : envoie la note au décodeur isolé et ne reçoit que des NOMBRES (float32). Aucun repli : service absent ou fautif = `VoiceUnavailable`."""
from __future__ import annotations

import math
import socket
import sys
from array import array
from typing import TYPE_CHECKING, Any

from nokker.channels import voice_wire as w
from nokker.channels.audio import VoiceError, VoiceLimit, VoiceUnavailable

if TYPE_CHECKING:
    import numpy as np

TIMEOUT_SECONDS = 90.0  # au-delà du plafond de calcul du décodeur (60 s) et de sa marge


def _read_exact(sock: socket.socket, n: int) -> bytes:
    out = bytearray()
    while len(out) < n:
        chunk = sock.recv(min(1 << 20, n - len(out)))
        if not chunk:
            raise VoiceUnavailable("décodeur : flux coupé")
        out += chunk
    return bytes(out)


def decode_remote(data: bytes, mime: str = "", path: str | None = None, timeout: float = TIMEOUT_SECONDS) -> np.ndarray | array[float]:
    """Octets d'une note → tableau float32 mono 16 kHz, lu par le décodeur isolé. Chemin FIXE (`path` pour les tests seulement)."""
    try:
        request = w.encode_request(data, mime)
    except w.WireError:
        raise VoiceLimit("note trop volumineuse") from None
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(path or w.SOCKET_PATH)
            sock.sendall(request)
            sock.shutdown(socket.SHUT_WR)
            try:
                state, count = w.parse_response_header(_read_exact(sock, w.RESPONSE_HEADER.size))
            except w.WireError:
                raise VoiceUnavailable("décodeur : réponse hors format") from None
            if state in (w.LIMIT, w.TIMEOUT, w.HEAVY):  # trop grande, trop longue à lire ou trop lourde : « note trop volumineuse », jamais « voix non activée »
                raise VoiceLimit("plafond du décodeur")
            if state == w.REFUSED:
                raise VoiceError("note refusée par le décodeur")
            if state != w.OK:
                raise VoiceUnavailable("décodeur : erreur")
            raw = _read_exact(sock, 4 * count)  # EXACTEMENT 4 × échantillons, nombre déjà borné
            if sock.recv(1):
                raise VoiceUnavailable("décodeur : octets en trop")
    except OSError:  # absent, refusé, délai : échec fermé
        raise VoiceUnavailable("décodeur injoignable") from None
    return _samples(raw)


def _samples(raw: bytes) -> Any:
    """Les octets reçus, en float32 : `numpy` s'il est là (image), sinon `array`. Valeurs non finies = refus."""
    try:
        import numpy as np
    except ImportError:
        np = None
    if np is not None:
        arr = np.frombuffer(raw, dtype="<f4")
        if not np.isfinite(arr).all():
            raise VoiceUnavailable("décodeur : valeurs non finies")
        return arr.astype(np.float32, copy=False)
    out = array("f")
    out.frombytes(raw)
    if sys.byteorder == "big":
        out.byteswap()
    if not all(math.isfinite(x) for x in out):
        raise VoiceUnavailable("décodeur : valeurs non finies")
    return out
