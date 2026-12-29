"""Protocole entre le noyau et le décodeur de notes vocales (processus isolé) : deux trames à format FIXE, aucune autre donnée.

Requête : `NV1` | longueur du type MIME (1 octet) | longueur des octets (4 octets, grand-boutiste) | type MIME (ASCII imprimable) | octets de la note.
Réponse : état (1 octet, liste fermée) | nombre d'échantillons (4 octets) | échantillons float32 petit-boutiste (4 × nombre), puis fin du flux.
Jamais de texte, de chemin ni de message d'erreur dans la réponse.
"""
from __future__ import annotations

import struct

MAGIC = b"NV1"
REQUEST_HEADER = struct.Struct(">3sBI")
RESPONSE_HEADER = struct.Struct(">BI")
MAX_MIME = 64
MAX_INPUT_BYTES = 20 * 1024 * 1024  # même plafond que le décodeur
SAMPLE_RATE = 16_000
MAX_SECONDS = 15 * 60
MAX_SAMPLES = MAX_SECONDS * SAMPLE_RATE
SOCKET_PATH = "/run/voice/decoder.sock"  # chemin FIXE : le noyau ne lit ni n'énumère rien d'autre dans ce dossier

OK, LIMIT, REFUSED, ERROR, TIMEOUT, HEAVY = 0, 1, 2, 3, 4, 5  # HEAVY : note permise mais trop lourde pour la mémoire du décodeur
STATES = frozenset({OK, LIMIT, REFUSED, ERROR, TIMEOUT, HEAVY})


class WireError(ValueError):
    """Trame hors format."""


def encode_request(data: bytes, mime: str) -> bytes:
    raw = (mime or "").encode("ascii", "ignore")[:MAX_MIME]
    raw = bytes(b for b in raw if 32 <= b < 127)
    if len(data) > MAX_INPUT_BYTES:
        raise WireError("note trop volumineuse")
    return REQUEST_HEADER.pack(MAGIC, len(raw), len(data)) + raw + data


def parse_request_header(head: bytes) -> tuple[int, int]:
    """(longueur du MIME, longueur des octets) d'un en-tête de requête, ou `WireError`."""
    if len(head) != REQUEST_HEADER.size:
        raise WireError("en-tête tronqué")
    magic, mime_len, data_len = REQUEST_HEADER.unpack(head)
    if magic != MAGIC or mime_len > MAX_MIME or data_len > MAX_INPUT_BYTES:
        raise WireError("en-tête refusé")
    return mime_len, data_len


def clean_mime(raw: bytes) -> str:
    if any(not 32 <= b < 127 for b in raw):
        raise WireError("type refusé")
    return raw.decode("ascii")


def encode_response(state: int, samples: bytes = b"") -> bytes:
    if state not in STATES or len(samples) % 4 or len(samples) // 4 > MAX_SAMPLES or (state != OK and samples):
        raise WireError("réponse hors format")
    return RESPONSE_HEADER.pack(state, len(samples) // 4) + samples


def parse_response_header(head: bytes) -> tuple[int, int]:
    """(état, nombre d'échantillons) ; le nombre est refusé AVANT toute lecture ou allocation s'il dépasse le plafond."""
    if len(head) != RESPONSE_HEADER.size:
        raise WireError("en-tête tronqué")
    state, count = RESPONSE_HEADER.unpack(head)
    if state not in STATES or count > MAX_SAMPLES or (state != OK and count) or (state == OK and count == 0):
        raise WireError("en-tête refusé")
    return state, count
