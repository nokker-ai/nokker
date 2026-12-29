"""Lecture d'une note vocale (Slack, WhatsApp) en tableau numpy float32 mono 16 kHz, par PyAV, dans le noyau.

faster-whisper reçoit ce tableau et n'appelle plus PyAV lui-même. Le sondage et le décodage sont bornés :

- les démultiplexeurs et les codecs sont une liste blanche, passée à FFmpeg AVANT le sondage : un format ou un
  codec hors liste n'est ni ouvert ni décodé ;
- seule la première piste audio est lue ; les autres pistes (vidéo, sous-titres, données) sont écartées du
  démultiplexage et jamais décodées ;
- plafonds de taille d'entrée, de durée décodée et de temps de calcul.
"""
from __future__ import annotations

import io
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import numpy as np

SAMPLE_RATE = 16_000
MAX_INPUT_BYTES = 20 * 1024 * 1024
MAX_SECONDS = 15 * 60  # durée audio décodée
MAX_COMPUTE_SECONDS = 60.0  # temps de calcul, vérifié à chaque trame

# Noms de démultiplexeurs FFmpeg : ogg ; mov (couvre mp4, m4a) ; matroska (couvre webm) ; mp3 ; wav.
ALLOWED_FORMATS = ("ogg", "mov", "mp4", "m4a", "matroska", "webm", "mp3", "wav")
# Noms de décodeurs FFmpeg.
ALLOWED_CODECS = ("opus", "vorbis", "aac", "mp3", "mp3float", "pcm_s16le", "pcm_f32le")


class VoiceError(Exception):
    """Note vocale illisible ou refusée (format, codec, aucune piste audio, fichier abîmé)."""


class VoiceLimit(VoiceError):
    """Plafond dépassé (taille, durée ou temps de calcul)."""


class VoiceUnavailable(VoiceError):
    """Le décodeur isolé est absent, trop lent à répondre ou fautif : la note n'est PAS lue (jamais de repli dans le noyau)."""


def decode_voice(data: bytes, mime: str = "") -> np.ndarray:
    """Octets d'une note vocale → tableau float32 mono 16 kHz. Lève `VoiceError` (ou `VoiceLimit`) sinon.
    `mime` est indicatif seulement : le format est reconnu sur le contenu, dans la liste blanche."""
    import av  # imports tardifs : l'extra stt-whisper amène PyAV et numpy
    import numpy as np

    if not data:
        raise VoiceError("note vide")
    if len(data) > MAX_INPUT_BYTES:
        raise VoiceLimit("note trop volumineuse")
    deadline = time.monotonic() + MAX_COMPUTE_SECONDS
    max_samples = MAX_SECONDS * SAMPLE_RATE
    chunks: list[np.ndarray] = []
    total = 0
    container = None
    try:
        container = av.open(
            io.BytesIO(data), mode="r",
            container_options={"format_whitelist": ",".join(ALLOWED_FORMATS),
                               "codec_whitelist": ",".join(ALLOWED_CODECS)})
        audio = container.streams.audio
        if not audio:
            raise VoiceError("aucune piste audio")
        stream = audio[0]
        try:
            stream.codec_context.thread_count = 1  # un seul fil de calcul : réservation mémoire indépendante du nombre de cœurs
        except Exception:  # noqa: BLE001 — réglage d'optimisation seulement
            pass
        if stream.codec_context.name not in ALLOWED_CODECS:  # contrôle propre à la piste lue (PyAV ouvre son décodeur)
            raise VoiceError("codec audio refusé")
        for other in container.streams:
            if other.index != stream.index:
                other.discard = av.stream.Discard["all"]  # jamais démultiplexée ni décodée
        if container.duration and container.duration / av.time_base > MAX_SECONDS:
            raise VoiceLimit("note trop longue")
        resampler = av.AudioResampler(format="flt", layout="mono", rate=SAMPLE_RATE)

        def take(frames) -> None:
            nonlocal total
            for f in frames:
                arr = f.to_ndarray().reshape(-1).astype(np.float32, copy=False)
                total += arr.size
                if total > max_samples:
                    raise VoiceLimit("note trop longue")
                chunks.append(arr)

        for frame in container.decode(stream):
            if time.monotonic() > deadline:
                raise VoiceLimit("temps de décodage dépassé")
            take(resampler.resample(frame))
        take(resampler.resample(None))
    except VoiceError:
        raise
    except MemoryError:
        raise VoiceLimit("note trop lourde") from None
    except Exception as exc:  # noqa: BLE001 — toute erreur de PyAV/FFmpeg devient une erreur de voix, sans le contenu
        if type(exc).__name__ == "MemoryError":  # l'erreur ENOMEM de FFmpeg, autre classe que celle de Python
            raise VoiceLimit("note trop lourde") from None
        raise VoiceError(f"note illisible ({type(exc).__name__})") from None
    finally:
        if container is not None:
            try:
                container.close()
            except Exception:  # noqa: BLE001
                pass
    if total == 0:
        raise VoiceError("aucun échantillon audio")
    return np.concatenate(chunks)
