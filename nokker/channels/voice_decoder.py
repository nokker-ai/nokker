"""Décodeur de notes vocales, dans son PROPRE conteneur (autre uid, aucun réseau, aucun secret) : lit des octets, ne rend que des nombres.

Chaque requête est décodée par un processus fils jetable, sous plafonds système (mémoire, calcul, fichiers) ; le parent le tue au plafond de temps.
Protocole : `voice_wire`. Lancement : `python3 -m nokker.channels.voice_decoder serve`.
"""
from __future__ import annotations

import os
import resource
import select
import signal
import socket
import sys
import time
from collections.abc import Callable
from pathlib import Path

from nokker.channels import voice_wire as w
from nokker.channels.audio import MAX_COMPUTE_SECONDS, VoiceError, VoiceLimit

KILL_AFTER_SECONDS = MAX_COMPUTE_SECONDS + 5.0  # le fils est tué au-delà, même si le décodeur ne vérifie plus sa propre échéance
# Plafond de mémoire VIRTUELLE du fils (RLIMIT_AS) : numpy et FFmpeg en réservent bien plus qu'ils n'en touchent. La vraie borne est la mémoire du
# conteneur ; ce plafond n'arrête qu'une réservation démesurée.
MEMORY_LIMIT_BYTES = 4 << 30
SINGLE_THREAD_ENV = {"OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1", "MKL_NUM_THREADS": "1", "NUMEXPR_NUM_THREADS": "1"}
READ_TIMEOUT_SECONDS = 30.0

Decoded = tuple[int, bytes]  # (état de `voice_wire`, échantillons float32 petit-boutiste)


def decode_to_bytes(data: bytes, mime: str) -> Decoded:
    """Le vrai décodage (PyAV), ramené à (état, octets)."""
    from nokker.channels.audio import decode_voice

    try:
        arr = decode_voice(data, mime)
    except VoiceLimit:
        return w.LIMIT, b""
    except VoiceError:
        return w.REFUSED, b""
    except MemoryError:
        return w.HEAVY, b""
    except Exception:  # noqa: BLE001 — jamais de détail vers le noyau
        return w.ERROR, b""
    return w.OK, arr.astype("<f4", copy=False).tobytes()


def _limits() -> None:
    """Plafonds du fils : mémoire, calcul, descripteurs, aucune écriture de fichier, aucun fichier d'image mémoire."""
    for key, value in SINGLE_THREAD_ENV.items():
        os.environ[key] = value  # avant l'import de numpy : un fil de calcul, réservation indépendante du nombre de cœurs
    resource.setrlimit(resource.RLIMIT_AS, (MEMORY_LIMIT_BYTES, MEMORY_LIMIT_BYTES))
    cpu = int(KILL_AFTER_SECONDS)
    resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))
    resource.setrlimit(resource.RLIMIT_NOFILE, (32, 32))
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


def run_isolated(data: bytes, mime: str, decode: Callable[[bytes, str], Decoded] = decode_to_bytes,
                 limit: float = KILL_AFTER_SECONDS, apply_limits: bool = True) -> Decoded:
    """Décode dans un fils jetable. Au plafond de temps : SIGKILL du fils et état `TIMEOUT`. Fils mort sans réponse complète : `ERROR`."""
    read_fd, write_fd = os.pipe()
    pid = os.fork()
    if pid == 0:  # fils
        code = 0
        try:
            os.close(read_fd)
            if apply_limits:
                _limits()
            state, samples = decode(data, mime)
            frame = w.encode_response(state, samples)
            view = memoryview(frame)
            while view:
                view = view[os.write(write_fd, view):]
        except MemoryError:  # réservation refusée dans le fils : note trop lourde, pas une panne
            code = 0
            try:
                os.write(write_fd, w.encode_response(w.HEAVY))
            except OSError:
                code = 1
        except BaseException:  # noqa: BLE001
            code = 1
        finally:
            os._exit(code)
    os.close(write_fd)
    buf = bytearray()
    cap = w.RESPONSE_HEADER.size + 4 * w.MAX_SAMPLES
    deadline = time.monotonic() + limit
    timed_out = False
    try:
        while len(buf) <= cap:
            left = deadline - time.monotonic()
            if left <= 0:
                timed_out = True
                break
            ready, _, _ = select.select([read_fd], [], [], left)
            if not ready:
                timed_out = True
                break
            chunk = os.read(read_fd, 1 << 20)
            if not chunk:
                break
            buf += chunk
    finally:
        os.close(read_fd)
        if timed_out or len(buf) > cap:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        _, status = os.waitpid(pid, 0)
    if timed_out:
        return w.TIMEOUT, b""
    if os.WIFSIGNALED(status):  # tué de l'extérieur : manque de mémoire du conteneur (SIGKILL) ou plafond de calcul (SIGXCPU), jamais « service éteint »
        return (w.TIMEOUT if os.WTERMSIG(status) == signal.SIGXCPU else w.HEAVY if os.WTERMSIG(status) == signal.SIGKILL else w.ERROR), b""
    try:
        state, count = w.parse_response_header(bytes(buf[:w.RESPONSE_HEADER.size]))
    except w.WireError:
        return w.ERROR, b""
    samples = bytes(buf[w.RESPONSE_HEADER.size:])
    if len(samples) != 4 * count:
        return w.ERROR, b""
    return state, samples


def _read_exact(conn: socket.socket, n: int) -> bytes:
    out = bytearray()
    while len(out) < n:
        chunk = conn.recv(min(1 << 20, n - len(out)))
        if not chunk:
            raise w.WireError("flux coupé")
        out += chunk
    return bytes(out)


def handle(conn: socket.socket, decode: Callable[[bytes, str], Decoded] = decode_to_bytes, limit: float = KILL_AFTER_SECONDS) -> None:
    """Une requête : lecture bornée, décodage isolé, réponse. Toute trame hors format = `REFUSED`, jamais un détail."""
    conn.settimeout(READ_TIMEOUT_SECONDS)
    try:
        mime_len, data_len = w.parse_request_header(_read_exact(conn, w.REQUEST_HEADER.size))
        mime = w.clean_mime(_read_exact(conn, mime_len))
        data = _read_exact(conn, data_len)
    except (w.WireError, OSError):
        try:
            conn.sendall(w.encode_response(w.REFUSED))
        except OSError:
            pass
        return
    state, samples = run_isolated(data, mime, decode, limit)
    try:
        conn.settimeout(READ_TIMEOUT_SECONDS)
        conn.sendall(w.encode_response(state, samples))
    except OSError:
        pass


def serve(path: str = w.SOCKET_PATH, decode: Callable[[bytes, str], Decoded] = decode_to_bytes) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        target.unlink()
    except FileNotFoundError:
        pass
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(target))
    os.chmod(target, 0o660)
    server.listen(4)
    while True:
        conn, _ = server.accept()
        with conn:
            handle(conn, decode)  # une requête à la fois : un seul fils vivant, donc une seule note en mémoire


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args[:1] != ["serve"]:
        print("usage : python3 -m nokker.channels.voice_decoder serve", file=sys.stderr)
        return 2
    serve()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
