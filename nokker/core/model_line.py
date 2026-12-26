"""Ligne « modèle » du bloc `[Environnement]` : sur quel modèle le noyau tourne, et lequel il a pour les tâches lourdes.

Source de vérité = le modèle RÉELLEMENT servi (`LLMCall.model_served`, `core/model_served.py`), pas la config : un routeur
peut avoir basculé sur un repli. Le registre `SERVED` garde, par palier, le DERNIER modèle servi vu par le noyau (alimenté
par `Loop._record_call` et `record_side_call`). Repli : `tiers.<palier>.model` de la config.

ISOLATION ENTRE LOCATAIRES : le registre est par processus, il n'est donc alimenté QUE par les appels passés sur le fournisseur d'un
palier de la config. Un tour qui a une route de client active (`byok.context.active()` : BYOK cloud avec la clé du locataire,
ou modèle choisi pour le fil) n'écrit JAMAIS dans le registre et n'en lit JAMAIS : sa ligne dit le modèle de SA route
(`route.provider.model`), seul ; un tour refusé (route sans fournisseur) n'a pas de ligne. Sans cela, un locataire verrait
le modèle d'un autre locataire.

ORDRE : le bloc `[Environnement]` est rendu AVANT l'appel du tour. La ligne dit donc le dernier modèle servi CONNU, c'est-à-dire
celui d'un appel précédent (de ce fil ou d'un autre : le registre est par processus), jamais celui de l'appel qui va partir. Au
tout premier tour d'un processus, rien n'a été servi : la config. Le bloc est ensuite figé avec l'en-tête du tour.

Discrétion : seuls le nom et l'éditeur sortent, tels que `model_names` (config) les donne ; un id absent du dictionnaire est
affiché NETTOYÉ (dernier segment après « / », sans préfixe d'hébergeur, sans URL, sans adresse, borné), ou omis s'il n'en
reste rien de montrable.
"""
from __future__ import annotations

import re
import threading
from collections.abc import Mapping
from typing import Any

from nokker.byok.context import active as byok_active
from nokker.core.model_served import _BEDROCK_PREFIX, clean_served, normalize_model

REGISTRY_MAX = 16          # paliers retenus au plus (le noyau en a 5)
SHOWN_MAX = 60             # caractères d'un id non nommé montré au modèle

_SHOWABLE = re.compile(r"[^\w.+-]", re.UNICODE)
_HOSTISH = re.compile(r"(^|[.\-_])(com|ch|ai|net|org|io|dev|app|cloud|local|internal|lan)([.\-_]|$)", re.IGNORECASE)
_NOT_A_MODEL = re.compile(r"v\d+|models?|chat|completions?|api|openai", re.IGNORECASE)  # fin d'URL d'API, pas un nom de modèle
_ADDRESS = re.compile(r"\d{1,3}(\.\d{1,3}){3}|[0-9a-f:]{6,}:[0-9a-f:]+", re.IGNORECASE)


class ServedRegistry:
    """Dernier modèle servi par palier, en mémoire, thread-safe, borné (`REGISTRY_MAX` paliers, valeurs bornées par
    `clean_served`). Une valeur vide ou invalide n'écrase rien."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._last: dict[str, str] = {}

    def record(self, tier: str, served: Any) -> None:
        if byok_active() is not None:  # route d'un client (BYOK ou modèle de fil) : jamais dans le registre du processus
            return
        value = clean_served(served)
        key = str(tier or "")[:32]
        if not value or not key:
            return
        with self._lock:
            if key not in self._last and len(self._last) >= REGISTRY_MAX:
                return
            self._last[key] = value

    def last(self, tier: str) -> str | None:
        with self._lock:
            return self._last.get(str(tier or ""))

    def clear(self) -> None:
        with self._lock:
            self._last.clear()


SERVED = ServedRegistry()


def showable_id(model_id: str | None) -> str | None:
    """Id montrable au modèle : dernier segment, sans préfixe d'hébergeur ni URL ni adresse ; None s'il n'en reste rien."""
    text = clean_served(model_id)
    if not text:
        return None
    if _ADDRESS.search(text):
        return None
    text = _BEDROCK_PREFIX.sub("", text.rsplit("/", 1)[-1].strip())
    text = " ".join(_SHOWABLE.sub(" ", text).split())[:SHOWN_MAX].strip(" .-_")
    if not text or not any(c.isalpha() for c in text) or " " in text or _HOSTISH.search(text) or _NOT_A_MODEL.fullmatch(text):
        return None
    return text


def display_name(model_id: str | None, names: Mapping[str, str] | None) -> str | None:
    """Nom affiché de `model_id` : `names` d'abord (id exact, puis forme normalisée de `model_served.normalize_model`), sinon
    l'id nettoyé, sinon None."""
    text = clean_served(model_id)
    if not text:
        return None
    table = names or {}
    hit = table.get(text)
    if hit is None:
        norm = normalize_model(text)
        for key, value in table.items():
            if normalize_model(key) == norm:
                hit = value
                break
    if hit:
        shown = " ".join(str(hit).split())
        if shown:
            return shown
    return showable_id(text)


def model_names_for(config: Any, registry: ServedRegistry = SERVED) -> tuple[str | None, str | None]:
    """(nom du modèle du palier ship, nom du modèle du palier deep) pour la ligne : le dernier servi, sinon la config. Un
    palier absent de la config et jamais servi : None. Deep identique à ship (même nom) : None (une seule mention)."""
    names = getattr(config, "model_names", None) or {}
    route = byok_active()
    if route is not None:  # tour d'un client : le modèle de SA route, jamais le registre ni les paliers de la config
        model = getattr(getattr(route, "provider", None), "model", None)
        return (display_name(model, names) if isinstance(model, str) else None), None
    tiers = getattr(config, "tiers", None) or {}
    out: list[str | None] = []
    for tier in ("ship", "deep"):
        cfg = tiers.get(tier)
        model = registry.last(tier) or (getattr(cfg, "model", "") if cfg is not None else "")
        out.append(display_name(model, names))
    ship, deep = out
    if deep is not None and deep == ship:
        deep = None
    return ship, deep


__all__ = ["REGISTRY_MAX", "SERVED", "ServedRegistry", "display_name", "model_names_for", "showable_id"]
