"""Tout module de `nokker` s'importe (un module qui ne s'importe pas empêche le démarrage du noyau) : une dépendance
optionnelle absente (ImportError) est tolérée, rien d'autre."""
from __future__ import annotations

import importlib
import pkgutil

import nokker


def test_every_nokker_module_imports():
    broken = []
    for mod in pkgutil.walk_packages(nokker.__path__, prefix="nokker."):
        try:
            importlib.import_module(mod.name)
        except ImportError:
            continue  # dépendance optionnelle absente de cet environnement
        except SystemExit:
            continue  # point d'entrée qui sort à l'import (CLI)
        except Exception as e:  # noqa: BLE001 — AttributeError, NameError, SyntaxError, TypeError…
            broken.append(f"{mod.name}: {type(e).__name__}: {e}")
    assert broken == [], "\n".join(broken)
