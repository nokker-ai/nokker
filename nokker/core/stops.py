"""Générations d'arrêt (STOP) par fil : ce qu'un arrêt de la personne vise, et ce qu'il ne vise pas.

`Kernel.cancel(fil)` pose une génération (compteur MONOTONE du processus, commun à tous les noyaux) sur le fil. Un tour
retient la génération courante au moment où il est demandé (`now()`, AVANT d'attendre sa place dans la file du fil) :
il est annulé si une génération plus récente a été posée sur son fil OU sur un fil ancêtre (`<parent>/sa-<id>` : l'arrêt
du parent vise ses sous-agents). Un arrêt vise donc les tours démarrés avant lui et ceux en file à ce moment, jamais un
tour demandé après lui. Le tour qui s'arrête « consomme » l'arrêt (`take`) : après lui, le fil n'est plus annulé.

Une carte retient la génération courante À SA CRÉATION (`note_card`, appelé par `approvals/base.py::request` ; le store
n'a pas de colonne pour elle : table en mémoire indexée par id de carte, bornée) ; l'exécuteur (`ApprovalExecutor`)
refuse une carte dont le fil (ou un ancêtre) a été arrêté depuis, même approuvée ensuite. Jamais l'horloge murale.
Carte inconnue de la table (créée avant un redémarrage, oubliée) : aucun refus par génération (le retrait des cartes en
attente par l'annulation, côté serveur, reste). Tout est en mémoire, borné comme les autres tables du noyau (au-delà de
`MAX_THREADS` fils, les plus anciens sont oubliés : un arrêt oublié ne vise plus rien, jamais l'inverse).

Partagé par les copies du noyau (`dataclasses.replace` : sous-agents, agents, pièces) : un arrêt posé sur le noyau du
parent est vu par celui de l'enfant.
"""
from __future__ import annotations

import itertools
import threading

SUBAGENT_MARK = "/sa-"  # fil d'un sous-agent : `<fil parent>/sa-<id>` (nokker/tools/delegate.py)
MAX_THREADS = 5000
MAX_CARDS = 5000

_lock = threading.Lock()
_counter = itertools.count(1)
_seq = 0  # dernière génération posée dans le processus
_cards: dict[str, int] = {}  # id de carte -> génération courante à sa création


def _next() -> int:
    global _seq
    with _lock:
        _seq = next(_counter)
        return _seq


def current() -> int:
    """Génération courante du processus."""
    with _lock:
        return _seq


def note_card(approval_id: str) -> None:
    """Création d'une carte : retient la génération courante (bornée : les plus anciennes sont oubliées)."""
    with _lock:
        _cards[approval_id] = _seq
        if len(_cards) > MAX_CARDS:
            for k in list(_cards)[:MAX_CARDS // 2]:
                _cards.pop(k, None)


def card_generation(approval_id: str) -> int | None:
    """Génération retenue à la création de la carte ; None si la carte n'est pas (ou plus) connue."""
    with _lock:
        return _cards.get(approval_id)


def _lineage(thread_id: str) -> list[str]:
    """Le fil et ses ancêtres : `a/sa-1/sa-2` → `a/sa-1/sa-2`, `a/sa-1`, `a`."""
    out = [thread_id]
    while SUBAGENT_MARK in thread_id:
        thread_id = thread_id.rsplit(SUBAGENT_MARK, 1)[0]
        out.append(thread_id)
    return out


class StopBook:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stops: dict[str, int] = {}  # fil -> génération du dernier arrêt
        self._held: dict[str, int] = {}  # fil -> génération retenue par son tour en cours (ou le dernier)

    @staticmethod
    def _bound(table: dict) -> None:
        if len(table) > MAX_THREADS:  # borne mémoire : on oublie les plus anciens
            for k in list(table)[:MAX_THREADS // 2]:
                table.pop(k, None)

    def stop(self, thread_id: str) -> int:
        """Arrêt du fil (et de ses sous-agents) : rend la nouvelle génération."""
        with self._lock:
            gen = _next()
            self._stops.pop(thread_id, None)  # réinséré en fin : l'ordre d'insertion est l'ordre des arrêts
            self._stops[thread_id] = gen
            self._bound(self._stops)
            return gen

    @staticmethod
    def now() -> int:
        """Génération courante : celle qu'un tour retient quand il est demandé."""
        return current()

    def _last(self, thread_id: str) -> int:
        return max(self._stops.get(t, 0) for t in _lineage(thread_id))

    def stopped_since(self, thread_id: str, generation: int) -> bool:
        """Un arrêt du fil ou d'un ancêtre a été posé après `generation`."""
        with self._lock:
            return self._last(thread_id) > generation

    def begin(self, thread_id: str, generation: int) -> None:
        """Début d'un tour du fil, qui avait retenu `generation` à sa demande."""
        with self._lock:
            self._held.pop(thread_id, None)  # réinséré en fin : un tour en cours n'est jamais parmi les plus anciens
            self._held[thread_id] = generation
            self._bound(self._held)

    def held(self, thread_id: str) -> int:
        """Génération retenue par le tour en cours (ou le dernier) du fil ; 0 si le fil n'en a pas eu."""
        with self._lock:
            return self._held.get(thread_id, 0)

    def requested(self, thread_id: str) -> bool:
        """Le tour en cours du fil doit s'arrêter (sans consommer la demande)."""
        with self._lock:
            return self._last(thread_id) > self._held.get(thread_id, 0)

    def take(self, thread_id: str) -> bool:
        """Comme `requested`, mais consomme la demande : le tour s'arrête, le fil n'est plus annulé après lui."""
        with self._lock:
            gen = self._last(thread_id)
            if gen <= self._held.get(thread_id, 0):
                return False
            self._held[thread_id] = gen
            return True


__all__ = ["StopBook", "card_generation", "current", "note_card"]
