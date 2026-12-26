"""`image_size` : dimensions lues dans l'en-tête ; jamais d'exception, None si l'en-tête est cassé."""
from __future__ import annotations

import struct
import zlib

import pytest

from nokker.images.probe import MIN_SIDE, image_size


def png(w: int, h: int) -> bytes:
    def ch(t: bytes, d: bytes) -> bytes:
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    raw = b"".join(b"\x00" + b"\xc8\x1e\x1e" * w for _ in range(h))
    return b"\x89PNG\r\n\x1a\n" + ch(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + ch(b"IDAT", zlib.compress(raw)) + ch(b"IEND", b"")


def gif(w: int, h: int) -> bytes:
    return b"GIF89a" + struct.pack("<HH", w, h) + b"\x00\x00\x00;"


def jpeg(w: int, h: int) -> bytes:
    app0 = b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    com = b"\xff\xfe" + struct.pack(">H", 6) + b"abcd"
    sof = b"\xff\xc0" + struct.pack(">HBHHB", 11, 8, h, w, 1) + b"\x01\x11\x00"
    return b"\xff\xd8" + app0 + com + sof + b"\xff\xda\x00\x02\xff\xd9"


def webp_vp8x(w: int, h: int) -> bytes:
    body = b"WEBPVP8X" + struct.pack("<I", 10) + b"\x00\x00\x00\x00" + (w - 1).to_bytes(3, "little") + (h - 1).to_bytes(3, "little")
    return b"RIFF" + struct.pack("<I", len(body)) + body


def webp_vp8l(w: int, h: int) -> bytes:
    bits = (w - 1) | ((h - 1) << 14)
    chunk = b"\x2f" + bits.to_bytes(4, "little") + b"\x00" * 4
    body = b"WEBPVP8L" + struct.pack("<I", len(chunk)) + chunk
    return b"RIFF" + struct.pack("<I", len(body)) + body


def webp_vp8(w: int, h: int) -> bytes:
    frame = b"\x00\x00\x00\x9d\x01\x2a" + struct.pack("<HH", w, h) + b"\x00" * 4
    body = b"WEBPVP8 " + struct.pack("<I", len(frame)) + frame
    return b"RIFF" + struct.pack("<I", len(body)) + body


@pytest.mark.parametrize("make", [png, gif, jpeg, webp_vp8x, webp_vp8l, webp_vp8])
@pytest.mark.parametrize("wh", [(8, 8), (31, 600), (32, 32), (640, 480)])
def test_sizes_read_from_headers(make, wh):
    assert image_size(make(*wh)) == wh


def test_broken_headers_give_none_and_never_raise():
    good = png(64, 64)
    for bad in (b"", b"\x89PNG", good[:20], good[:12] + b"XXXX" + good[16:], png(0, 5), gif(0, 0)[:8], jpeg(64, 64)[:30],
                b"\xff\xd8\xff", b"\xff\xd8" + b"\xff\xe0\xff\xff" + b"x" * 10, b"RIFF\x00\x00\x00\x00WEBPVP8X", b"nope" * 50,
                b"\xff\xd8\xff\xda\x00\x02", webp_vp8x(64, 64)[:20]):
        assert image_size(bad) is None, bad[:16]


def test_jpeg_scan_is_bounded():
    assert image_size(b"\xff\xd8" + b"\xff\xfe\x00\x02" * 400_000) is None


def test_threshold_is_32():
    assert MIN_SIDE == 32
