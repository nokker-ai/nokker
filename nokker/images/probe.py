"""Dimensions d'une image lues dans son EN-TÊTE (png, gif, jpeg, webp), sans bibliothèque ni décodage des pixels.

`image_size(data)` rend `(largeur, hauteur)` ou None si l'en-tête est illisible ou incohérent (octets coupés, dimensions nulles).
Sert à `render.materialize` : une image trop petite pour être lue, ou dont l'en-tête est cassé, n'est pas envoyée au modèle
(qui inventerait ce qu'il ne voit pas). Tolérant : jamais d'exception, et ne lit qu'un préfixe borné du fichier."""
from __future__ import annotations

import struct

MIN_SIDE = 32  # pixels, sur le plus petit côté, en dessous desquels une image n'est pas envoyée au modèle
_SCAN = 1 << 20  # un JPEG : au plus 1 Mio d'en-têtes parcourus avant d'abandonner
_SOF = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}


def _png(d: bytes) -> tuple[int, int] | None:
    if len(d) < 24 or d[12:16] != b"IHDR":
        return None
    return struct.unpack(">II", d[16:24])


def _gif(d: bytes) -> tuple[int, int] | None:
    return struct.unpack("<HH", d[6:10]) if len(d) >= 10 else None


def _jpeg(d: bytes) -> tuple[int, int] | None:
    i, n = 2, min(len(d), _SCAN)
    while i + 4 <= n:
        if d[i] != 0xFF:
            i += 1
            continue
        m = d[i + 1]
        if m == 0xFF:  # octet de remplissage
            i += 1
            continue
        if m in (0xD8, 0x01) or 0xD0 <= m <= 0xD7:  # marqueurs sans longueur
            i += 2
            continue
        if m == 0xD9 or m == 0xDA:  # fin d'image, ou début des données : plus de SOF à trouver
            return None
        ln = struct.unpack(">H", d[i + 2:i + 4])[0]
        if m in _SOF:
            if i + 9 > len(d) or ln < 8:
                return None
            h, w = struct.unpack(">HH", d[i + 5:i + 9])
            return w, h
        if ln < 2:
            return None
        i += 2 + ln
    return None


def _webp(d: bytes) -> tuple[int, int] | None:
    kind = d[12:16]
    if kind == b"VP8 " and len(d) >= 30 and d[23:26] == b"\x9d\x01\x2a":
        w, h = struct.unpack("<HH", d[26:30])
        return w & 0x3FFF, h & 0x3FFF
    if kind == b"VP8L" and len(d) >= 25 and d[20] == 0x2F:
        b = int.from_bytes(d[21:25], "little")
        return (b & 0x3FFF) + 1, ((b >> 14) & 0x3FFF) + 1
    if kind == b"VP8X" and len(d) >= 30:
        return int.from_bytes(d[24:27], "little") + 1, int.from_bytes(d[27:30], "little") + 1
    return None


def image_size(data: bytes) -> tuple[int, int] | None:
    try:
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            wh = _png(data)
        elif data[:6] in (b"GIF87a", b"GIF89a"):
            wh = _gif(data)
        elif data[:3] == b"\xff\xd8\xff":
            wh = _jpeg(data)
        elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            wh = _webp(data)
        else:
            wh = None
    except (struct.error, IndexError):
        return None
    return wh if wh and wh[0] > 0 and wh[1] > 0 else None


__all__ = ["MIN_SIDE", "image_size"]
