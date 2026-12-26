"""Clôture des épisodes OUVERTS d'un fil resté silencieux (QA 06.12). La clôture au silence (`ContextManager.before_turn`) ne se joue
qu'au tour SUIVANT du même fil : un fil abandonné (l'utilisateur ouvre un nouveau fil) ne la voit jamais, donc son dernier épisode
n'est jamais résumé ni capturé en mémoire longue. Ce balayage périodique les clôt, avec la capture, une seule fois, dans le
locataire de chaque fil, sans jamais fermer un épisode que son fil vient de relancer (`close_if_silent` relit sous le verrou du fil)."""
from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterable

from nokker.tenancy.context import tenant_of_thread, tenant_scope

logger = logging.getLogger("nokker.context.silence")


def sweep_silent_episodes(manager, tenants: Callable[[], Iterable[str]] | None = None, now: float | None = None,
                          stats: dict[str, int] | None = None) -> list[str]:
    """Clôt les épisodes silencieux depuis plus que `silence_gap_s` ; rend les fils clos. `tenants` : liste des locataires (Postgres,
    RLS : une lecture PAR locataire, dans sa portée) ; absent (mémoire, tests) : tous les fils ouverts, chacun dans le locataire de
    son identifiant. Une panne sur un fil ou un locataire est journalisée et n'arrête pas les autres."""
    closed: list[str] = []
    st = stats if stats is not None else {}
    st.update(examined=0, closed=0)

    def one(thread_id: str) -> None:
        st["examined"] += 1
        try:
            if manager.close_if_silent(thread_id, now):
                closed.append(thread_id)
        except Exception:  # noqa: BLE001
            logger.warning("clôture au silence du fil %s en échec", thread_id, exc_info=True)

    if tenants is None:
        for thread_id in list(manager.episodes.threads_with_open_episode()):
            with tenant_scope(tenant_of_thread(thread_id)):
                one(thread_id)
        st["closed"] = len(closed)
        return closed
    for tid in list(tenants()):
        try:
            with tenant_scope(tid):
                for thread_id in list(manager.episodes.threads_with_open_episode()):
                    one(thread_id)
        except Exception:  # noqa: BLE001
            logger.warning("balayage des épisodes silencieux du locataire %s en échec", tid, exc_info=True)
    st["closed"] = len(closed)
    return closed


FIRST_PASS_DELAY_S = 30.0  # un passage AU DÉMARRAGE (le pod finit de monter) : les vieux fils d'avant le déploiement sont repris tout de suite


def start_silent_episode_sweeper(manager, tenants: Callable[[], Iterable[str]] | None = None, interval_s: float = 600.0,
                                 first_delay_s: float = FIRST_PASS_DELAY_S) -> threading.Thread:
    """Fil de fond (démon) : un premier passage `first_delay_s` après le démarrage, puis un toutes les `interval_s` secondes (10 min :
    le seuil est de 6 h). UNE ligne INFO par passage : fils examinés, épisodes clos, captures (une par épisode clos quand la capture est
    branchée) : sans elle on restait aveugle (QA 06.12)."""

    def one_pass() -> None:
        stats: dict[str, int] = {}
        try:
            sweep_silent_episodes(manager, tenants, stats=stats)
        except Exception:  # noqa: BLE001
            logger.warning("balayage des épisodes silencieux en échec", exc_info=True)
            return
        captures = stats.get("closed", 0) if getattr(manager, "on_capture", None) is not None else 0
        logger.info("balayage : %d fils examinés, %d épisodes clos, %d captures", stats.get("examined", 0), stats.get("closed", 0),
                    captures)

    def loop() -> None:
        import time

        time.sleep(first_delay_s)
        while True:
            one_pass()
            time.sleep(interval_s)

    logger.info("balayeur d'épisodes silencieux démarré (premier passage dans %.0f s, puis toutes les %.0f s)", first_delay_s, interval_s)
    t = threading.Thread(target=loop, name="silent-episode-sweeper", daemon=True)
    t.start()
    return t


__all__ = ["start_silent_episode_sweeper", "sweep_silent_episodes"]
