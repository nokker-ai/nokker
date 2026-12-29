"""Décodeur isolé : protocole borné, plafond de temps (fils tué), échecs fermés côté noyau, rien de décodé dans le noyau. Sans PyAV : le décodage est simulé."""
import socket
import struct
import threading
import time

import pytest

from nokker.channels import voice_client as client
from nokker.channels import voice_decoder as dec
from nokker.channels import voice_wire as w
from nokker.channels.audio import VoiceError, VoiceLimit, VoiceUnavailable


def pack(*values: float) -> bytes:
    return struct.pack(f"<{len(values)}f", *values)



def ok_decode(data, mime):
    return w.OK, pack(1, 2, 3, 4, 5)


@pytest.fixture
def service(tmp_path):
    """Un vrai décodeur sur une vraie socket Unix ; `decode` remplaçable par test."""
    holder = {"decode": ok_decode, "limit": 5.0}
    path = str(tmp_path / "d.sock")
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(path)
    srv.listen(4)
    stop = threading.Event()

    def loop():
        srv.settimeout(0.2)
        while not stop.is_set():
            try:
                conn, _ = srv.accept()
            except OSError:
                continue
            with conn:
                dec.handle(conn, holder["decode"], holder["limit"])

    th = threading.Thread(target=loop, daemon=True)
    th.start()
    yield path, holder
    stop.set()
    th.join(2)
    srv.close()


def test_a_note_comes_back_as_numbers_only(service):
    path, _ = service
    arr = client.decode_remote(b"x" * 10, "audio/ogg", path=path)
    assert list(arr) == [1, 2, 3, 4, 5]


@pytest.mark.parametrize("state,exc", [(w.LIMIT, VoiceLimit), (w.TIMEOUT, VoiceLimit), (w.REFUSED, VoiceError), (w.ERROR, VoiceUnavailable),
                                         (w.HEAVY, VoiceLimit)])
def test_every_state_maps_to_a_closed_error(service, state, exc):
    path, holder = service
    holder["decode"] = lambda d, m: (state, b"")
    with pytest.raises(exc):
        client.decode_remote(b"x", "", path=path)


def test_a_blocked_frame_is_killed_at_the_time_ceiling_and_the_service_lives(service):
    path, holder = service
    holder["decode"] = lambda d, m: (time.sleep(30), (w.OK, b""))[1]
    holder["limit"] = 0.5
    t0 = time.monotonic()
    with pytest.raises(VoiceLimit):
        client.decode_remote(b"x", "", path=path)
    assert time.monotonic() - t0 < 5
    holder["decode"], holder["limit"] = ok_decode, 5.0
    assert len(client.decode_remote(b"x", "", path=path)) == 5  # le service a survécu


def test_a_child_that_dies_without_an_answer_is_an_error_not_a_hang(service):
    import os

    path, holder = service
    holder["decode"] = lambda d, m: os._exit(9)
    with pytest.raises(VoiceUnavailable):
        client.decode_remote(b"x", "", path=path)


def test_without_the_service_the_note_is_not_read(tmp_path):
    with pytest.raises(VoiceUnavailable):
        client.decode_remote(b"x", "", path=str(tmp_path / "absent.sock"))


def _fake_server(tmp_path, reply: bytes):
    path = str(tmp_path / "f.sock")
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(path)
    srv.listen(1)

    def run():
        conn, _ = srv.accept()
        with conn:
            conn.recv(1 << 20)
            try:
                conn.sendall(reply)
            except OSError:
                pass

    threading.Thread(target=run, daemon=True).start()
    return path, srv


def test_a_lying_count_is_refused_before_anything_is_read_or_allocated(tmp_path):
    huge = w.RESPONSE_HEADER.pack(w.OK, w.MAX_SAMPLES + 1)
    path, srv = _fake_server(tmp_path, huge + b"\0" * 64)
    with pytest.raises(VoiceUnavailable):
        client.decode_remote(b"x", "", path=path)
    srv.close()


@pytest.mark.parametrize("reply", [
    w.RESPONSE_HEADER.pack(w.OK, 5) + pack(0, 1, 2, 3),                 # moins que annoncé
    w.RESPONSE_HEADER.pack(w.OK, 2) + pack(0, 1, 2),                 # plus que annoncé
    w.RESPONSE_HEADER.pack(w.OK, 2) + pack(1.0, float("nan")),      # non fini
    w.RESPONSE_HEADER.pack(w.OK, 2) + pack(1.0, float("inf")),
    w.RESPONSE_HEADER.pack(9, 0),                                                          # état inconnu
    w.RESPONSE_HEADER.pack(w.OK, 0),                                                       # ok sans échantillon
    w.RESPONSE_HEADER.pack(w.LIMIT, 3) + b"\0" * 12,                                       # échantillons avec un état d'erreur
    b"\x00\x00",                                                                            # tronqué
    b"",
])
def test_a_hostile_answer_is_refused(tmp_path, reply):
    path, srv = _fake_server(tmp_path, reply)
    with pytest.raises(VoiceUnavailable):
        client.decode_remote(b"x", "", path=path)
    srv.close()


@pytest.mark.parametrize("raw", [b"", b"XXX\x00\x00\x00\x00\x01", w.REQUEST_HEADER.pack(w.MAGIC, 200, 1),
                                 w.REQUEST_HEADER.pack(w.MAGIC, 0, w.MAX_INPUT_BYTES + 1), w.REQUEST_HEADER.pack(w.MAGIC, 2, 3) + b"a\x01xyz",
                                 w.REQUEST_HEADER.pack(w.MAGIC, 0, 10) + b"abc"])
def test_a_malformed_request_gets_a_refusal_and_never_reaches_the_decoder(service, raw):
    path, holder = service
    seen = []
    holder["decode"] = lambda d, m: seen.append(1) or (w.OK, b"")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.connect(path)
        s.sendall(raw)
        s.shutdown(socket.SHUT_WR)
        head = b""
        while len(head) < w.RESPONSE_HEADER.size:
            c = s.recv(16)
            if not c:
                break
            head += c
    assert head == w.encode_response(w.REFUSED) and not seen


def test_the_answer_never_carries_text_or_an_error_message():
    for state in (w.LIMIT, w.REFUSED, w.ERROR, w.TIMEOUT, w.HEAVY):
        assert len(w.encode_response(state)) == w.RESPONSE_HEADER.size
    with pytest.raises(w.WireError):
        w.encode_response(w.ERROR, b"detail")


def test_the_isolated_child_has_its_limits():
    import resource

    def probe(data, mime):
        flags = (resource.getrlimit(resource.RLIMIT_AS)[0] == dec.MEMORY_LIMIT_BYTES, resource.getrlimit(resource.RLIMIT_NOFILE)[0] == 32,
                 resource.getrlimit(resource.RLIMIT_FSIZE)[0] == 0, resource.getrlimit(resource.RLIMIT_CORE)[0] == 0)
        return w.OK, pack(*[float(f) for f in flags])

    state, raw = dec.run_isolated(b"x", "", probe)
    assert state == w.OK and struct.unpack("<4f", raw) == (1.0, 1.0, 1.0, 1.0)


@pytest.mark.parametrize("head", [w.RESPONSE_HEADER.pack(w.OK, w.MAX_SAMPLES + 1), w.RESPONSE_HEADER.pack(w.OK, 0xFFFFFFFF)])
def test_the_count_ceiling_is_checked_on_the_header_alone(head):
    with pytest.raises(w.WireError):
        w.parse_response_header(head)
    assert w.parse_response_header(w.RESPONSE_HEADER.pack(w.OK, w.MAX_SAMPLES)) == (w.OK, w.MAX_SAMPLES)


def test_a_huge_count_is_refused_without_waiting_for_the_body(tmp_path):
    path = str(tmp_path / "h.sock")
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(path)
    srv.listen(1)
    release = threading.Event()

    def run():
        conn, _ = srv.accept()
        with conn:
            conn.recv(1 << 20)
            conn.sendall(w.RESPONSE_HEADER.pack(w.OK, 0xFFFFFFFF))
            release.wait(10)  # puis plus rien : le client ne doit pas attendre un corps qu'on lui annonce démesuré

    threading.Thread(target=run, daemon=True).start()
    t0 = time.monotonic()
    with pytest.raises(VoiceUnavailable):
        client.decode_remote(b"x", "", path=path, timeout=20)
    release.set()
    srv.close()
    assert time.monotonic() - t0 < 3


def test_a_heavy_note_is_a_state_of_its_own_and_leads_to_the_size_message_never_to_voice_off():
    from nokker.channels import audio

    assert w.HEAVY in w.STATES and w.HEAVY not in (w.ERROR, w.REFUSED, w.LIMIT, w.TIMEOUT)
    assert issubclass(VoiceLimit, VoiceError) and not issubclass(VoiceLimit, VoiceUnavailable)  # voice_big, pas voice_off
    assert not issubclass(audio.VoiceUnavailable, VoiceLimit)


def test_a_memory_error_in_the_decoder_is_heavy(monkeypatch):
    from nokker.channels import audio

    def boom(data, mime):
        raise MemoryError

    monkeypatch.setattr(audio, "decode_voice", boom)
    assert dec.decode_to_bytes(b"x", "") == (w.HEAVY, b"")


def test_a_memory_error_in_the_child_is_heavy_not_an_outage():
    def hog(data, mime):
        raise MemoryError

    assert dec.run_isolated(b"x", "", hog) == (w.HEAVY, b"")
    big = lambda d, m: (bytearray(8 << 30), (w.OK, b""))[1]  # noqa: E731 — plus que le plafond de mémoire virtuelle du fils
    assert dec.run_isolated(b"x", "", big)[0] == w.HEAVY


def test_a_child_killed_from_outside_is_heavy_and_a_cpu_stop_is_a_timeout():
    import os
    import signal

    assert dec.run_isolated(b"x", "", lambda d, m: os.kill(os.getpid(), signal.SIGKILL))[0] == w.HEAVY  # ce que fait le tueur de mémoire du conteneur
    assert dec.run_isolated(b"x", "", lambda d, m: os.kill(os.getpid(), signal.SIGXCPU))[0] == w.TIMEOUT
    assert dec.run_isolated(b"x", "", lambda d, m: os._exit(9))[0] == w.ERROR  # une vraie panne reste une panne


def test_the_virtual_memory_ceiling_leaves_room_and_the_compute_threads_are_one():
    assert dec.MEMORY_LIMIT_BYTES >= 4 << 30
    assert dec.SINGLE_THREAD_ENV["OMP_NUM_THREADS"] == "1" and dec.SINGLE_THREAD_ENV["OPENBLAS_NUM_THREADS"] == "1"

    def env(data, mime):
        import os

        return w.OK, pack(*[float(os.environ.get(k, "0")) for k in sorted(dec.SINGLE_THREAD_ENV)])

    state, raw = dec.run_isolated(b"x", "", env)
    assert state == w.OK and set(struct.unpack("<4f", raw)) == {1.0}


def test_requests_are_served_one_at_a_time(tmp_path):
    """Un seul fils vivant à la fois : plusieurs notes envoyées ensemble ne tiennent jamais en mémoire en même temps."""
    path = str(tmp_path / "s.sock")
    live, peak, lock = [0], [0], threading.Lock()

    def slow(data, mime):
        with lock:
            live[0] += 1
            peak[0] = max(peak[0], live[0])
        time.sleep(0.3)
        with lock:
            live[0] -= 1
        return w.OK, pack(1.0)

    # le compteur est dans le processus parent : la décodage se fait dans un fils, on mesure donc la durée totale
    threading.Thread(target=dec.serve, args=(path, slow), daemon=True).start()
    for _ in range(100):
        if __import__("os").path.exists(path):
            break
        time.sleep(0.05)
    results, t0 = [], time.monotonic()

    def call():
        results.append(len(client.decode_remote(b"x", "", path=path, timeout=30)))

    threads = [threading.Thread(target=call) for _ in range(4)]
    [t.start() for t in threads]
    [t.join(30) for t in threads]
    assert results == [1, 1, 1, 1]
    assert time.monotonic() - t0 >= 4 * 0.3 * 0.9  # sérialisé : quatre fois la durée d'un décodage


def test_the_parents_own_kill_at_the_time_ceiling_is_a_timeout_never_heavy():
    """Le parent tue par SIGKILL au plafond de temps : c'est `TIMEOUT` (drapeau du parent), alors qu'un SIGKILL venu d'ailleurs est `HEAVY`."""
    state, samples = dec.run_isolated(b"x", "", lambda d, m: (time.sleep(60), (w.OK, b""))[1], limit=0.4)
    assert (state, samples) == (w.TIMEOUT, b"")
    assert w.TIMEOUT != w.HEAVY
