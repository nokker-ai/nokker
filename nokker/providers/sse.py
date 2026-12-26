"""Lecture d'un flux SSE (`text/event-stream`) en LIGNES, pour les clients de modèle.

Pourquoi pas `httpx.Response.iter_lines()` : httpx (0.28) découpe comme `str.splitlines`, donc aussi sur U+2028, U+2029, U+0085
(et sur les caractères de contrôle \\x0b \\x0c \\x1c-\\x1e) ; or un sérialiseur JSON sans `ensure_ascii` n'échappe PAS U+2028,
U+2029 ni U+0085 : un `delta.content` qui en porte un est coupé en deux lignes, les deux moitiés ne sont plus du JSON, et le
client jetait le delta ENTIER sans trace (« avant\\u2028après » → « avantaprès »). SSE ne connaît que `\\n`, `\\r\\n` et `\\r`
comme fins de ligne ; ici on coupe sur `\\n` (le `\\r` final est retiré), en OCTETS : `\\n` est de l'ASCII, il ne peut pas
tomber dans un caractère UTF-8 multi-octets, donc aucun caractère n'est jamais coupé."""
from __future__ import annotations

import logging
from collections.abc import Iterator
from typing import Any

logger = logging.getLogger("nokker.providers.sse")


def sse_lines(resp: Any) -> Iterator[str]:
    """Lignes du corps de `resp` (flux httpx), coupées sur `\\n` seulement, `\\r` final retiré, décodées en UTF-8."""
    pending = b""
    for chunk in resp.iter_bytes():
        if not chunk:
            continue
        pending += chunk
        *lines, pending = pending.split(b"\n")
        for raw in lines:
            yield raw.rstrip(b"\r").decode("utf-8", "replace")
    if pending:
        yield pending.rstrip(b"\r").decode("utf-8", "replace")


def report_dropped(who: str, count: int, size: int) -> None:
    """Journal d'un appel qui a jeté des chunks `data:` illisibles : le NOMBRE et les octets, jamais le contenu."""
    if count:
        logger.warning("%s : %d chunk(s) SSE illisible(s) jeté(s) (%d octets) : texte possiblement incomplet", who, count, size)


__all__ = ["report_dropped", "sse_lines"]
