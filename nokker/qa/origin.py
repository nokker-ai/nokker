"""Origine « venu du web » d'un tour : un seul endroit qui la décide.

Les gardes ne comparent plus `turn.channel` au canal du relais : le canal d'un tour engendré (sous-agent, objectif, app, agent,
tâche) n'est pas celui de son origine. L'origine est un champ du tour, posé à l'entrée, hérité, jamais perdue ; inconnue = relayée.
Un fil qui a reçu un tour relayé reste relayé (marque collante) : ses tours suivants, quel que soit leur point d'entrée, le sont aussi.
"""
from __future__ import annotations

import threading
from typing import Any

from nokker.core.turn import RELAY_CHANNEL

_lock = threading.Lock()
_marked: set[str] = set()  # fils relayés
_checked: set[str] = set()  # fils dont l'historique a déjà été relu dans ce processus


def is_relayed(turn: Any) -> bool:
    """Vrai sauf si le tour dit explicitement `relayed is False` ; le canal du relais vaut toujours relayé, quoi que dise le champ."""
    if getattr(turn, "channel", None) == RELAY_CHANNEL:
        return True
    return getattr(turn, "relayed", None) is not False


def inherit(parent: Any) -> bool | None:
    """Valeur à passer à un tour engendré par `parent` : celle du parent (le canal du relais vaut True), jamais plus sûre ; inconnue reste inconnue."""
    if parent is None:
        return None
    if getattr(parent, "channel", None) == RELAY_CHANNEL:
        return True
    return getattr(parent, "relayed", None)


def mark(thread_id: str) -> None:
    with _lock:
        _marked.add(thread_id)
        _checked.add(thread_id)


def thread_relayed(store: Any, thread_id: str) -> bool:
    """Le fil a-t-il reçu un tour relayé ? Relit l'historique UNE fois par fil et par processus, ensuite la marque suffit."""
    with _lock:
        if thread_id in _marked:
            return True
        if thread_id in _checked:
            return False
    found = False
    try:
        found = any(is_relayed(t) for t in store.history(thread_id) if getattr(t, "relayed", False) is not False
                    or getattr(t, "channel", None) == RELAY_CHANNEL)
    except Exception:  # noqa: BLE001 — historique illisible : on ne sait pas, donc fermé
        found = True
    with _lock:
        _checked.add(thread_id)
        if found:
            _marked.add(thread_id)
    return found


def effective(store: Any, thread_id: str, declared: bool | None, channel: str = "") -> bool:
    """Origine d'un tour qui démarre : relayée si l'entrée le dit, si elle ne dit rien (inconnue), ou si le fil l'est déjà ; le fil est alors marqué."""
    if channel == RELAY_CHANNEL or declared is not False or thread_relayed(store, thread_id):
        mark(thread_id)
        return True
    return False


def from_channel(channel: str | None) -> bool:
    """Origine lue sur le canal ENREGISTRÉ d'un objet de longue durée (objectif) : relayée si ce canal est celui du relais, locale sinon."""
    return channel == RELAY_CHANNEL


def from_storage(record: Any) -> bool:
    """Origine relue d'un tour rangé : relayée si la marque y est ; un tour d'avant ce champ est local (son canal relais, lui, joue dans `is_relayed`)."""
    return bool(record.get("relayed")) if isinstance(record, dict) else True
