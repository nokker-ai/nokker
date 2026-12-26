"""Instance unique de `TakeControl` (posée par `serve` quand le drapeau `browser_control` est allumé ; None = éteint, rien ne change)."""
from __future__ import annotations

from typing import Any

_control: Any = None


def configure(control: Any) -> None:
    global _control
    _control = control


def control() -> Any:
    return _control


__all__ = ["configure", "control"]
