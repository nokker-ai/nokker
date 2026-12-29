"""Lecture des notes vocales par le noyau (nokker/channels/audio.py) : formats et codecs en liste blanche, première
piste audio seule, plafonds, erreurs propres. Les fichiers sont fabriqués ici par PyAV (sinusoïde de 440 Hz)."""
from __future__ import annotations

import io
import os

import numpy as np
import pytest

av = pytest.importorskip("av")

from nokker.channels import audio  # noqa: E402
from nokker.channels.audio import VoiceError, VoiceLimit, decode_voice  # noqa: E402


_SAMPLE_DTYPES = {"s16": np.int16, "s16p": np.int16, "s32": np.int32, "s32p": np.int32,
                  "flt": np.float32, "fltp": np.float32}


def _add_audio(c, codec: str, rate: int = 48000, seconds: float = 1.0):
    s = c.add_stream(codec, rate=rate, layout="mono")
    fmt = s.codec_context.format.name
    t = np.arange(int(rate * seconds)) / rate
    x = 0.3 * np.sin(2 * np.pi * 440 * t)
    dt = _SAMPLE_DTYPES[fmt]
    scale = {np.int16: 32767, np.int32: 2**31 - 1}.get(dt, 1)
    frame = av.AudioFrame.from_ndarray((x * scale).astype(dt)[None, :], format=fmt, layout="mono")
    frame.sample_rate = rate
    frame.pts = 0
    return s, frame


def _make(fmt: str, codec: str, rate: int = 48000, seconds: float = 1.0, video: str | None = None) -> bytes:
    b = io.BytesIO()
    c = av.open(b, "w", format=fmt)
    vs = None
    if video:
        vs = c.add_stream(video, rate=10)
        vs.cctx.width, vs.cctx.height, vs.cctx.pix_fmt = 64, 64, "yuv420p"
    s, frame = _add_audio(c, codec, rate, seconds)
    if vs is not None:
        for i in range(10):
            vf = av.VideoFrame.from_ndarray(np.full((64, 64, 3), i * 20, np.uint8), format="rgb24")
            for p in vs.encode(vf):
                c.mux(p)
        for p in vs.encode(None):
            c.mux(p)
    for p in s.encode(frame):
        c.mux(p)
    for p in s.encode(None):
        c.mux(p)
    c.close()
    return b.getvalue()


def _check(arr: np.ndarray, seconds: float = 1.0, tol: float = 0.15) -> None:
    assert arr.dtype == np.float32 and arr.ndim == 1
    assert abs(arr.size / audio.SAMPLE_RATE - seconds) <= tol
    assert 0.05 < float(np.abs(arr).max()) < 0.6  # la sinusoïde est bien là


CASES = [("ogg", "libopus"), ("ipod", "aac"), ("webm", "libopus"), ("mp3", "libmp3lame"), ("wav", "pcm_s16le")]


@pytest.mark.parametrize("fmt,codec", CASES)
def test_formats_are_decoded_to_mono_16k_float32(fmt, codec):
    _check(decode_voice(_make(fmt, codec), ""))


def test_other_rate_and_duration():
    _check(decode_voice(_make("wav", "pcm_s16le", rate=22050, seconds=2.0)), seconds=2.0)


def test_mp4_with_video_reads_audio_and_never_decodes_video(monkeypatch):
    data = _make("mp4", "aac", video="mpeg4")
    # le fichier contient bien une piste vidéo mpeg4, hors liste de codecs
    probe = av.open(io.BytesIO(data))
    assert [s.type for s in probe.streams] == ["video", "audio"]
    probe.close()
    assert "mpeg4" not in audio.ALLOWED_CODECS
    # preuve 1 : le décodeur vidéo ne s'ouvre pas (codec_whitelist) ; aucune trame vidéo n'est produite
    seen = []
    real_decode = av.container.InputContainer.decode

    def spy(self, *a, **k):
        for f in real_decode(self, *a, **k):
            seen.append(type(f).__name__)
            yield f

    monkeypatch.setattr(av.container.InputContainer, "decode", spy, raising=False)
    _check(decode_voice(data))
    assert seen and set(seen) == {"AudioFrame"}
    # preuve 2 : pendant le sondage, FFmpeg refuse d'ouvrir le décodeur mpeg4 (hors liste) ; avec mpeg4 autorisé, non
    av.logging.set_level(av.logging.TRACE)
    try:
        with av.logging.Capture() as logs:
            decode_voice(data)
        assert any("not on whitelist" in m and "mpeg4" in m for _lvl, _name, m in logs)
        monkeypatch.setattr(audio, "ALLOWED_CODECS", audio.ALLOWED_CODECS + ("mpeg4",))
        with av.logging.Capture() as logs:
            decode_voice(data)
        assert not any("not on whitelist" in m and "mpeg4" in m for _lvl, _name, m in logs)
    finally:
        av.logging.set_level(av.logging.WARNING)


def test_video_only_is_refused():
    b = io.BytesIO()
    c = av.open(b, "w", format="mp4")
    vs = c.add_stream("mpeg4", rate=10)
    vs.cctx.width, vs.cctx.height, vs.cctx.pix_fmt = 64, 64, "yuv420p"
    for i in range(5):
        for p in vs.encode(av.VideoFrame.from_ndarray(np.full((64, 64, 3), i, np.uint8), format="rgb24")):
            c.mux(p)
    for p in vs.encode(None):
        c.mux(p)
    c.close()
    with pytest.raises(VoiceError):
        decode_voice(b.getvalue())


def test_format_outside_list_is_refused_at_probe(monkeypatch):
    data = _make("avi", "libmp3lame")
    decoded = []
    real_decode = av.container.InputContainer.decode
    monkeypatch.setattr(av.container.InputContainer, "decode",
                        lambda self, *a, **k: decoded.append(1) or real_decode(self, *a, **k), raising=False)
    with pytest.raises(VoiceError):
        decode_voice(data)
    assert not decoded  # refusé avant tout décodage
    # le même fichier s'ouvre sans liste blanche : c'est bien la liste qui le refuse
    av.open(io.BytesIO(data)).close()


def test_codec_outside_list_is_refused():
    data = _make("ipod", "aac")
    saved = audio.ALLOWED_CODECS
    try:
        audio.ALLOWED_CODECS = ("opus",)
        with pytest.raises(VoiceError):
            decode_voice(data)
    finally:
        audio.ALLOWED_CODECS = saved


def test_truncated_fake_ogg_and_empty_are_clean_errors():
    good = _make("ogg", "libopus")
    with pytest.raises(VoiceError):
        decode_voice(good[:40])
    with pytest.raises(VoiceError):
        decode_voice(b"OggS" + os.urandom(4000))
    with pytest.raises(VoiceError):
        decode_voice(b"")
    with pytest.raises(VoiceError):
        decode_voice(os.urandom(5000))


def test_too_big_is_refused(monkeypatch):
    monkeypatch.setattr(audio, "MAX_INPUT_BYTES", 1000)
    with pytest.raises(VoiceLimit):
        decode_voice(_make("wav", "pcm_s16le"))


def test_too_long_is_refused(monkeypatch):
    monkeypatch.setattr(audio, "MAX_SECONDS", 1)
    with pytest.raises(VoiceLimit):
        decode_voice(_make("wav", "pcm_s16le", seconds=3.0))


def test_compute_time_is_capped(monkeypatch):
    monkeypatch.setattr(audio, "MAX_COMPUTE_SECONDS", -1.0)
    with pytest.raises(VoiceLimit):
        decode_voice(_make("wav", "pcm_s16le"))


def test_metadata_errors_is_never_passed(monkeypatch):
    seen = {}
    real = av.open

    def spy(*a, **k):
        seen.update(k)
        return real(*a, **k)

    monkeypatch.setattr(av, "open", spy)
    decode_voice(_make("wav", "pcm_s16le"))
    assert "metadata_errors" not in seen and "metadata_errors" not in seen.get("options", {})
    assert set(seen["container_options"]) == {"format_whitelist", "codec_whitelist"}


def test_allowed_formats_and_codecs_are_frozen():
    # cette liste ne change pas sans décision : toute modification passe par ce test
    assert audio.ALLOWED_FORMATS == ("ogg", "mov", "mp4", "m4a", "matroska", "webm", "mp3", "wav")
    assert audio.ALLOWED_CODECS == ("opus", "vorbis", "aac", "mp3", "mp3float", "pcm_s16le", "pcm_f32le")
    assert (audio.MAX_INPUT_BYTES, audio.MAX_SECONDS, audio.MAX_COMPUTE_SECONDS) == (20 * 1024 * 1024, 900, 60.0)


def test_allowed_names_exist_in_ffmpeg():
    for n in audio.ALLOWED_CODECS:
        assert av.codec.Codec(n, "r").name == n


def test_mutation_without_whitelists_the_refused_format_gets_through(monkeypatch):
    data = _make("avi", "libmp3lame")
    monkeypatch.setattr(audio, "ALLOWED_FORMATS", ("ogg", "mov", "mp4", "m4a", "matroska", "webm", "mp3", "wav", "avi"))
    # avec la liste élargie (ou supprimée), le format hors liste passe : le test de refus dépend bien de la liste
    assert decode_voice(data).size > 0


@pytest.mark.skipif(not os.environ.get("NOKKER_REAL_WHISPER"), reason="modèle tiny réel : NOKKER_REAL_WHISPER=1")
def test_real_tiny_model_reads_a_synthetic_sentence():
    from nokker.channels.common import FasterWhisperTranscriber
    import subprocess
    import tempfile
    espeak = subprocess.run(["which", "espeak-ng"], capture_output=True, text=True).stdout.strip()
    if not espeak:
        pytest.skip("espeak-ng absent")
    with tempfile.TemporaryDirectory() as d:
        wav = os.path.join(d, "s.wav")
        subprocess.run([espeak, "-v", "en", "-w", wav, "hello world, this is a test"], check=True)
        data = open(wav, "rb").read()
    txt = FasterWhisperTranscriber(model="tiny").transcribe(data, "audio/wav").lower()
    assert "hello" in txt or "test" in txt
