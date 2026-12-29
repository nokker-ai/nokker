"""Joué DANS le conteneur du noyau (tests/image/voice-isolation.sh) : de vraies notes et de vrais pièges passent par le décodeur isolé, par la socket
fixe, et donnent les mêmes résultats que l'appel direct d'avant. Aucun pytest : des assertions et un compte rendu."""
from __future__ import annotations

import io
import os
import sys
from pathlib import Path

import av
import numpy as np

from nokker.channels.audio import VoiceError, VoiceLimit
from nokker.channels.voice_client import decode_remote

SAMPLE_RATE = 16_000
_DT = {"s16": np.int16, "s16p": np.int16, "s32": np.int32, "s32p": np.int32, "flt": np.float32, "fltp": np.float32}


def make(fmt: str, codec: str, rate: int = 48000, seconds: float = 1.0, video: str | None = None, audio: bool = True) -> bytes:
    b = io.BytesIO()
    c = av.open(b, "w", format=fmt)
    vs = None
    if video:
        vs = c.add_stream(video, rate=10)
        vs.cctx.width, vs.cctx.height, vs.cctx.pix_fmt = 64, 64, "yuv420p"
    s = frame = None
    if audio:
        s = c.add_stream(codec, rate=rate, layout="mono")
        name = s.codec_context.format.name
        t = np.arange(int(rate * seconds)) / rate
        x = 0.3 * np.sin(2 * np.pi * 440 * t)
        dt = _DT[name]
        scale = {np.int16: 32767, np.int32: 2**31 - 1}.get(dt, 1)
        frame = av.AudioFrame.from_ndarray((x * scale).astype(dt)[None, :], format=name, layout="mono")
        frame.sample_rate = rate
        frame.pts = 0
    if vs is not None:
        for i in range(10):
            for p in vs.encode(av.VideoFrame.from_ndarray(np.full((64, 64, 3), i * 20, np.uint8), format="rgb24")):
                c.mux(p)
        for p in vs.encode(None):
            c.mux(p)
    if s is not None:
        for p in s.encode(frame):
            c.mux(p)
        for p in s.encode(None):
            c.mux(p)
    c.close()
    return b.getvalue()


VORBIS_FIXTURE = "vorbis-sine-1s.ogg"
VORBIS_SHA256 = "961f3edb8031e25e39837312e9efed267347a811773f1281fc802c7802666ea9"


def vorbis_fixture() -> bytes:
    """Le wheel de PyAV n'a que le DÉCODEUR vorbis (aucun encodeur) : la note est un petit fichier FIXE (sinusoïde 440 Hz, 1 s), dont l'empreinte est vérifiée."""
    import hashlib

    data = (Path(os.environ.get("VOICE_FIXTURES", "/f")) / VORBIS_FIXTURE).read_bytes()
    assert hashlib.sha256(data).hexdigest() == VORBIS_SHA256, "empreinte de la note vorbis différente de celle attendue"
    return data


def check(arr, seconds: float = 1.0) -> None:
    assert arr.dtype == np.float32 and arr.ndim == 1, arr.dtype
    assert abs(arr.size / SAMPLE_RATE - seconds) <= max(0.15, seconds * 0.001), arr.size
    assert 0.02 < float(np.abs(arr).max()) < 1.0  # la sinusoïde est bien là


def refused(data: bytes, exc: type[Exception], mime: str) -> None:
    try:
        decode_remote(bytes(data), mime)
    except exc:
        return
    raise AssertionError(f"accepté à tort ({exc.__name__} attendu)")


NOTES = {
    "ogg/opus": lambda: (make("ogg", "libopus"), 1.0), "mp4/aac": lambda: (make("ipod", "aac"), 1.0),
    "webm/opus": lambda: (make("webm", "libopus"), 1.0), "mp3": lambda: (make("mp3", "libmp3lame"), 1.0),
    "wav": lambda: (make("wav", "pcm_s16le"), 1.0), "wav 22 kHz 2 s": lambda: (make("wav", "pcm_s16le", rate=22050, seconds=2.0), 2.0),
    "mp4 avec piste vidéo": lambda: (make("ipod", "aac", video="mpeg4"), 1.0), "ogg/vorbis (fichier fixe)": lambda: (vorbis_fixture(), 1.0),
    "wav 8 kHz, 5 min": lambda: (make("wav", "pcm_s16le", rate=8000, seconds=300.0), 300.0),
    "wav 8 kHz, 14 min (permise : le plafond est de 15)": lambda: (make("wav", "pcm_s16le", rate=8000, seconds=840.0), 840.0),
}


def traps():
    """(nom, constructeur d'octets, exception attendue, type MIME annoncé)."""
    yield "note vide", lambda: b"", VoiceError, ""
    yield "octets aléatoires", lambda: os.urandom(5000), VoiceError, ""
    yield "faux ogg", lambda: b"OggS" + os.urandom(4000), VoiceError, ""
    yield "ogg tronqué", lambda: make("ogg", "libopus")[:40], VoiceError, ""
    yield "trop volumineuse (> 20 Mo)", lambda: b"\0" * (20 * 1024 * 1024 + 1), VoiceLimit, ""
    yield "trop longue (> 15 min)", lambda: make("wav", "pcm_s16le", rate=8000, seconds=16 * 60 + 5), VoiceLimit, ""
    yield "format hors liste (avi)", lambda: make("avi", "libmp3lame"), VoiceError, ""
    yield "format hors liste (flac)", lambda: make("flac", "flac"), VoiceError, ""
    yield "format hors liste (aiff)", lambda: make("aiff", "pcm_s16be"), VoiceError, ""
    yield "vidéo seule", lambda: make("ipod", "aac", video="mpeg4", audio=False), VoiceError, ""
    yield "mp3 tronqué à 100 octets", lambda: make("mp3", "libmp3lame")[:100], VoiceError, ""
    yield "en-tête RIFF sans données", lambda: b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\0" * 20, VoiceError, ""
    yield "mp4 sans boîte moov", lambda: b"\x00\x00\x00\x18ftypmp42" + b"\0" * 40, VoiceError, ""
    yield "matroska corrompu", lambda: b"\x1a\x45\xdf\xa3" + os.urandom(2000), VoiceError, ""
    yield "RIFF suivi d'octets aléatoires", lambda: b"RIFF" + os.urandom(3000), VoiceError, ""
    yield "1 octet", lambda: b"O", VoiceError, ""
    yield "zéros (4 Ko)", lambda: b"\0" * 4096, VoiceError, ""
    yield "texte", lambda: b"ceci n'est pas une note vocale " * 40, VoiceError, ""
    yield "type MIME mensonger sur un faux fichier", lambda: os.urandom(3000), VoiceError, "audio/ogg; codecs=opus"
    yield "type MIME non ASCII", lambda: os.urandom(3000), VoiceError, "audio/\u00e9\u00e8"


def main() -> int:
    bad = 0
    for name, build in NOTES.items():
        try:
            data, seconds = build()
            check(decode_remote(data, "audio/ogg"), seconds)
            print(f"  note  ok   {name}")
        except Exception as exc:  # noqa: BLE001
            bad += 1
            print(f"  note  FAIL {name}: {type(exc).__name__}: {exc}")
    skipped = 0
    for name, build, exc, mime in traps():
        try:
            data = build()
        except Exception as err:  # noqa: BLE001 — construit par PyAV : un format que cette image ne sait pas écrire n'est pas un piège joué
            skipped += 1
            print(f"  piège SKIP {name}: non constructible ({type(err).__name__})")
            continue
        try:
            refused(data, exc, mime)
            print(f"  piège ok   {name}")
        except Exception as err:  # noqa: BLE001
            bad += 1
            print(f"  piège FAIL {name}: {type(err).__name__}: {err}")
    print(f"notes : {len(NOTES)}, pièges : {sum(1 for _ in traps())} (non joués : {skipped}), échecs : {bad}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
