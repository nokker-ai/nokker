"""`InMemoryThreads` — tests et dev (aucune persistance)."""
from __future__ import annotations

import copy
import threading
from dataclasses import dataclass, field

from nokker.threads.base import BaseThreads
from nokker.threads.types import Thread


@dataclass
class InMemoryThreads(BaseThreads):
    _threads: dict[str, Thread] = field(default_factory=dict)
    _inbox: dict[str, list[str]] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def _load(self, thread_id: str) -> Thread | None:
        with self._lock:
            t = self._threads.get(thread_id)
            return copy.deepcopy(t) if t is not None else None

    def _store(self, thread: Thread) -> None:
        with self._lock:
            old = self._threads.get(thread.id)
            stored = copy.deepcopy(thread)
            if old is not None:  # le palier ne change que par `set_tier` (même règle qu'en base)
                stored.tier_choice = old.tier_choice
            self._threads[thread.id] = stored

    def _set_tier(self, thread_id: str, tier_choice: str | None) -> None:
        with self._lock:
            if thread_id in self._threads:
                self._threads[thread_id].tier_choice = tier_choice

    def _list_all(self) -> list[Thread]:
        with self._lock:
            return [copy.deepcopy(t) for t in self._threads.values()]

    def _delete(self, thread_id: str) -> None:
        with self._lock:
            self._threads.pop(thread_id, None)
            self._inbox.pop(thread_id, None)

    def _cas_title(self, thread_id: str, expected: str, title: str) -> bool:
        with self._lock:
            t = self._threads.get(thread_id)
            if t is None or not t.title_auto or t.title != expected:
                return False
            t.title = title
            return True

    def _push(self, thread_id: str, block: str) -> None:
        with self._lock:
            self._inbox.setdefault(thread_id, []).append(block)

    def _drain(self, thread_id: str) -> list[str]:
        with self._lock:
            return self._inbox.pop(thread_id, [])


__all__ = ["InMemoryThreads"]
