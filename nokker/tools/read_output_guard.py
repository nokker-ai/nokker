"""nokker/tools/read_output_guard.py — caviardage OBLIGATOIRE de la sortie d'une commande classée « lecture sans carte ».

Règle (23.12.2026) : une commande `terminal`/`ssh_run` que le noyau classe en lecture (aucune carte) ne rend sa sortie au
modèle qu'APRÈS le caviardage (`scrubber` : valeurs du coffre `KnownSecrets` + motifs de secrets forts), appliqué ICI, au
moment de l'exécution, par la source d'outils elle-même. Si le caviardage n'est pas branché (`scrubber` absent), est
coupé (`enabled` faux) ou LÈVE une erreur, la sortie n'est PAS rendue : le résultat est l'erreur `tool.output_unverified`
et la MÊME commande devient une carte à son prochain classement (`needs_card`). Sans caviardage branché, AUCUNE commande
n'est une lecture sans carte. L'état (empreintes sha256 des commandes, jamais leur texte) est borné (`MAX_ENTRIES`) et
retombe à zéro dès qu'un caviardage réussit de nouveau ou qu'un `scrubber` est rebranché.

Le caviardage du noyau (`qa/invariants.py::redact_result`, `core/loop.py`) reste appliqué ensuite sur CHAQUE résultat :
ce garde ne le remplace pas, il rend la garantie vérifiable au point d'exécution (une source utilisée hors du noyau,
un noyau sans invariants, ne rend jamais une lecture non caviardée). Journal : un avertissement SANS valeur, SANS
commande, SANS chemin.
"""
from __future__ import annotations

import hashlib
import logging
import threading
from collections import OrderedDict
from collections.abc import Callable

logger = logging.getLogger("nokker.tools.read_output_guard")

MAX_ENTRIES = 256


def _key(command: str) -> str:
    return hashlib.sha256(command.encode("utf-8", "replace")).hexdigest()


class ReadOutputGuard:
    """Garde d'une source d'outils. `provider()` rend (scrubber, activé) au moment de l'appel (le serveur câble le
    caviardage après la construction des sources) ; sans `provider`, les valeurs passées au constructeur. Un AUTRE
    scrubber branché remet l'état à zéro."""

    def __init__(self, scrubber: Callable[[str], str] | None = None, enabled: bool = True,
                 provider: Callable[[], tuple[Callable[[str], str] | None, bool]] | None = None) -> None:
        self._fixed = (scrubber, bool(enabled))
        self._provider = provider
        self._last: object = scrubber
        self._unverified: OrderedDict[str, None] = OrderedDict()
        self._lock = threading.Lock()

    def _current(self) -> tuple[Callable[[str], str] | None, bool]:
        try:
            fn, on = self._provider() if self._provider is not None else self._fixed
        except Exception:  # noqa: BLE001 — fournisseur en panne = caviardage non branché
            return None, False
        if fn is not self._last:
            self._last = fn
            if fn is not None:
                self.reset()
        return fn, bool(on)

    def reset(self) -> None:
        with self._lock:
            self._unverified.clear()

    def ready(self) -> bool:
        """Caviardage branché et non coupé."""
        fn, on = self._current()
        return on and callable(fn)

    def needs_card(self, command: str) -> bool:
        """Vrai : une lecture de CETTE commande doit passer par une carte (caviardage absent, coupé, ou en échec sur elle)."""
        if not self.ready():
            return True
        with self._lock:
            return _key(command) in self._unverified

    def _mark(self, command: str, why: str) -> None:
        with self._lock:
            k = _key(command)
            self._unverified[k] = None
            self._unverified.move_to_end(k)
            while len(self._unverified) > MAX_ENTRIES:
                self._unverified.popitem(last=False)
        logger.warning("sortie de lecture non rendue : caviardage %s ; la commande passera par une carte", why)

    def scrub(self, command: str, text: str) -> str | None:
        """Sortie caviardée, ou None (sortie à NE PAS rendre) ; dans ce cas la commande est marquée pour la carte."""
        fn, on = self._current()
        if not on:
            self._mark(command, "coupé")
            return None
        if not callable(fn):
            self._mark(command, "non branché")
            return None
        try:
            out = fn(text)
        except Exception:  # noqa: BLE001 — l'erreur peut citer la valeur : jamais journalisée
            self._mark(command, "en erreur")
            return None
        if not isinstance(out, str):
            self._mark(command, "en erreur")
            return None
        self.reset()  # le caviardage est de nouveau sûr
        return out


def tool_scrubber(redact_result: Callable[..., object] | None) -> Callable[[str], str] | None:
    """Caviardage d'une sortie d'outil par le chemin du NOYAU (`Invariants.redact_result`, résultat sans étiquette :
    coffre + motifs forts + motifs à mot-clé), ou None si rien n'est branché (= lectures en carte)."""
    if not callable(redact_result):
        return None

    def scrub(text: str) -> str:
        from nokker.core.turn import ToolResult

        out = redact_result(ToolResult(call_id="", name="terminal", content=text), None)
        content = getattr(out, "content", None)
        if not isinstance(content, str):
            raise TypeError("caviardage : résultat inattendu")
        return content

    return scrub


__all__ = ["MAX_ENTRIES", "ReadOutputGuard", "tool_scrubber"]
