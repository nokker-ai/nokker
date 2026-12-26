"""Générations d'effacement par compte : un effacement est définitif, même pour une écriture différée déjà en file.

Un effacement de mémoire (`LongMemory.delete`, `DELETE /v1/memory/long/notes/{nom}`) et une suppression de compte
(`nokker/account/delete.py`, carte approuvée) posent une génération sur le compte (et, pour la suppression, sur son
locataire). Une tâche de fond qui écrira plus tard pour ce compte (capture des valeurs `nokker/memory/values.py`, titre
automatique `nokker/threads/autotitle.py`, consolidation nocturne) RETIENT la génération courante à sa mise en file
(`current()`) et la relit avant d'écrire (`erased_since`) : un effacement posé depuis = aucune écriture. Un job mis en
file APRÈS l'effacement retient une génération plus récente et écrit normalement.

La génération est un INSTANT (nanosecondes depuis l'époque, strictement croissant dans le processus) : elle se compare
d'un démarrage à l'autre et d'un processus à l'autre (à l'écart d'horloge près). Chaque effacement est PERSISTÉ par
l'appelant dans la pierre tombale (`nokker/memory/tombstones.py`, avec sa génération, branchée par `configure`) ; ce
module n'en garde qu'un CACHE borné (`MAX_KEYS`). Une clé absente du cache (jamais lue, évincée, ou noyau qui
redémarre) est RELUE depuis la pierre tombale, pour SA clé seulement ; une clé lue depuis plus de `RELOAD_S` aussi (un
effacement posé par un autre processus, `nokker erase`, est vu). Aucun plancher commun : les effacements d'un compte
ne refusent jamais rien à un autre. Sans pierre tombale branchée, le module garde l'historique de chaque clé, sans
éviction.

Débit : `allow(compte)` borne les effacements d'un compte (seau à jetons du noyau, `RateLimiter`) ; au-delà,
l'appelant refuse l'effacement avec le statut des limites (429).
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any

log = logging.getLogger("nokker.core.erasures")

MAX_KEYS = 5000
RELOAD_S = 30.0
RATE_PER_MINUTE, RATE_BURST = 30.0, 60  # effacements par compte : 60 d'affilée, puis 30 par minute

_lock = threading.Lock()
_seq = 0  # dernière génération rendue ou posée dans le processus (nanosecondes)
_cache: dict[str, tuple[int, float]] = {}  # clé -> (génération de son dernier effacement, instant de lecture)
_history: dict[str, int] = {}  # sans pierre tombale : historique complet par clé, jamais évincé
_store: Any = None  # pierre tombale : `last_erasure(clé) -> int | None`, `tombstone(...)`
_limiter: Any = None  # seau par compte (créé au premier effacement)


def configure(store: Any) -> None:
    """Branche la pierre tombale persistante (None : historique du processus). Le cache repart vide : chaque clé est
    relue depuis le magasin à sa première consultation (démarrage du noyau)."""
    global _store
    with _lock:
        _store = store
        _cache.clear()


def store() -> Any:
    """La pierre tombale branchée (None : aucune)."""
    return _store


def current() -> int:
    """Génération courante : celle qu'une tâche de fond retient à sa mise en file."""
    global _seq
    with _lock:
        _seq = max(_seq, time.time_ns())
        return _seq


def erase(*keys: str | None) -> int:
    """Effacement : pose une nouvelle génération sur chaque clé non vide (compte, locataire) ; rend la génération,
    que l'appelant persiste dans la pierre tombale."""
    global _seq
    with _lock:
        _seq = max(_seq + 1, time.time_ns())
        now = time.monotonic()
        for k in keys:
            if k:
                _cache.pop(k, None)  # réinséré en fin : l'ordre d'insertion est l'ordre des lectures
                _cache[k] = (_seq, now)
                if _store is None:
                    _history[k] = _seq
        _evict()
        return _seq


def _evict() -> None:
    """Sous `_lock` : les clés les plus anciennes quittent le cache, SANS plancher (elles seront relues)."""
    if len(_cache) > MAX_KEYS:
        for k in list(_cache)[:MAX_KEYS // 2]:
            del _cache[k]


def _last(key: str) -> int:
    now = time.monotonic()
    with _lock:
        hit, st = _cache.get(key), _store
        if st is None:
            return max(hit[0] if hit else 0, _history.get(key, 0))
        if hit is not None and now - hit[1] < RELOAD_S:
            return hit[0]
    try:
        stored = st.last_erasure(key) or 0
    except Exception:  # noqa: BLE001 — magasin illisible : ce qu'on sait déjà (journal sans contenu)
        log.warning("effacements : pierre tombale illisible", exc_info=True)
        return hit[0] if hit else 0
    with _lock:
        cur = _cache.pop(key, None)
        last = max(int(stored), cur[0] if cur else 0, hit[0] if hit else 0)
        _cache[key] = (last, now)
        _evict()
        return last


def last(key: str | None) -> int:
    """Génération du dernier effacement d'un compte ou d'un locataire (0 : jamais effacé)."""
    return _last(key) if key else 0


def erased_since(generation: int, *keys: str | None) -> bool:
    """Un effacement d'une des clés a été posé après `generation`."""
    return any(_last(k) > generation for k in keys if k)


def allow(account_id: str) -> bool:
    """Un effacement de plus est-il permis pour ce compte (débit borné, `RATE_*`) ?"""
    global _limiter
    with _lock:
        if _limiter is None:
            from nokker.channels.common import RateLimiter

            _limiter = RateLimiter(per_minute=RATE_PER_MINUTE, burst=RATE_BURST)
        limiter = _limiter
    return bool(limiter.allow(f"erase:{account_id}")[0])


__all__ = ["allow", "configure", "current", "erase", "erased_since", "last", "store"]
