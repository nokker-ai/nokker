"""Présence « dans l'application » d'un compte, vue de nokker.ai (règles : docs/NOTIFY-RULES.md).

Sert UNE décision : ne pas sonner la fin d'une session à quelqu'un qui est déjà dans l'application. Elle ne dit rien de
ce que la personne fait ; aucune donnée n'est écrite, tout est en mémoire (perdu au redémarrage : après un redémarrage,
personne n'est « présent » avant que son application rouvre son flux).

Signal : un flux `/v1/events` OUVERT d'une application web ou mobile (le client en garde un tant que la fenêtre vit).
Tant qu'un flux est ouvert, ou moins de `GRACE_S` après son dernier battement ou sa fermeture (reconnexion), le compte
est présent. Un flux du terminal, d'un éditeur ou d'une extension (`X-Nokker-Surface` cli, acp, vscode) ne compte pas.
Limite : on ne voit pas si la fenêtre est au premier plan ; un onglet oublié ouvert compte comme présent.
"""
from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field

GRACE_S = 60.0
MAX_ACCOUNTS = 5000  # bornes de mémoire : comptes absents oubliés au-delà


@dataclass
class AppPresence:
    clock: Callable[[], float] = time.monotonic
    grace_s: float = GRACE_S
    _open: dict[str, int] = field(default_factory=dict, init=False, repr=False)
    _seen: dict[str, float] = field(default_factory=dict, init=False, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    def opened(self, account_id: str) -> None:
        with self._lock:
            self._open[account_id] = self._open.get(account_id, 0) + 1
            self._seen[account_id] = self.clock()
            self._trim()

    def beat(self, account_id: str) -> None:
        with self._lock:
            self._seen[account_id] = self.clock()

    def closed(self, account_id: str) -> None:
        with self._lock:
            n = self._open.get(account_id, 0) - 1
            if n > 0:
                self._open[account_id] = n
            else:
                self._open.pop(account_id, None)
            self._seen[account_id] = self.clock()

    def is_present(self, account_id: str) -> bool:
        with self._lock:
            if self._open.get(account_id, 0) > 0:
                return True
            seen = self._seen.get(account_id)
            return seen is not None and self.clock() - seen < self.grace_s

    def _trim(self) -> None:
        if len(self._seen) <= MAX_ACCOUNTS:
            return
        now = self.clock()
        for k in [k for k, t in self._seen.items() if k not in self._open and now - t >= self.grace_s]:
            del self._seen[k]


_svc: AppPresence | None = None


def configure(service: AppPresence | None) -> None:
    global _svc
    _svc = service


def service() -> AppPresence | None:
    return _svc


__all__ = ["AppPresence", "GRACE_S", "configure", "service"]
