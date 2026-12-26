"""Palier choisi par fil : Auto / Ship / Deep (`PUT /v1/threads/{id}/tier`, docs/THREAD-TIER.md).

`ThreadTierPolicy` s'insère sous `LimitedPolicy` (même patron que `ForcedTierPolicy`) :

  - Auto (aucun choix posé) : la décision de la politique du dessous, inchangée ;
  - Ship ou Deep choisi : le tour part sur CE palier, quoi qu'en pense le routage (signaux d'escalade compris). La décision
    porte `forced` : le noyau n'en retombe JAMAIS sur un autre palier (ni repli vers Ship, ni relance en Deep) ; un palier
    non servi, en panne ou refusé donne un message à la personne, le choix reste posé ;
  - sur le cloud, un Deep choisi COMPTE dans `deep_per_day` (`LimitedPolicy`) ; sur un Lokkal (`uncapped`), aucun plafond ;
  - un tour BYOK (clé de la personne, modèle choisi pour le fil) garde son comportement : le palier ne le touche pas.

Ce n'est PAS `ByokRoute` : celui-ci contourne le repli ET les plafonds."""
from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from nokker.byok.context import active as byok_active
from nokker.core.ports import RouteDecision, RouteState
from nokker.core.turn import Tier

logger = logging.getLogger("nokker.route.thread_tier")

AUTO = "auto"
FORCEABLE = ("ship", "deep")  # paliers que la personne peut imposer à un fil
CHOICES = (AUTO, *FORCEABLE)


def normalize(value: Any) -> str | None:
    """Valeur d'API ('auto'|'ship'|'deep') -> valeur stockée (None = Auto) ; ValueError si inconnue."""
    if not isinstance(value, str):
        raise ValueError("tier : chaîne requise")
    v = value.strip().lower()
    if v not in CHOICES:
        raise ValueError(f"palier inconnu : {value!r}")
    return None if v == AUTO else v


def choice_label(stored: str | None) -> str:
    return stored if stored in FORCEABLE else AUTO


def eligible_thread(thread_id: str, origin: dict | None) -> bool:
    """Pas de choix de palier pour un fil de sous-agent ni pour un fil de passage d'agent."""
    if "/sa-" in thread_id:
        return False
    return not (origin and origin.get("kind") == "agent")


@dataclass
class ThreadTierPolicy:
    inner: Any
    choice: Callable[[str], str | None]  # fil -> 'ship' | 'deep' | None (Auto)
    served: Callable[[], Iterable[Tier]]  # paliers servis À CET INSTANT
    uncapped: bool = False  # Lokkal : la machine est celle de la personne, aucun plafond Deep

    def choose(self, state: RouteState) -> RouteDecision:
        d = self.inner.choose(state)
        if byok_active() is not None:  # modèle choisi / clé de la personne : il prime sur le palier
            return d
        try:
            picked = self.choice(state.turn.thread_id)
        except Exception:  # noqa: BLE001 — choix illisible : le routage habituel
            logger.warning("palier du fil illisible", exc_info=True)
            return d
        if picked not in FORCEABLE:
            return d
        tier = Tier(picked)
        if tier is Tier.DEEP:
            reasoning = bool(getattr(self.inner, "deep_reasoning", True))
        else:
            reasoning = bool(getattr(self.inner, "ship_reasoning", False))
        blocked = "" if tier in set(self.served()) else "unavailable"
        return RouteDecision(tier=tier, reasoning=reasoning, forced=True, uncapped=self.uncapped, blocked=blocked,
                             reason=f"palier {picked} choisi pour ce fil ; {d.reason}")

    def __getattr__(self, name: str) -> Any:
        if name == "inner":  # copie / pickle avant init
            raise AttributeError(name)
        return getattr(self.inner, name)


def same_model(providers: Any) -> bool:
    """Vrai si Deep et Ship sont servis par le MÊME modèle sur le MÊME point d'accès (config à un seul modèle, modèle choisi pour
    les deux paliers) : proposer Deep serait une promesse vide. Un fournisseur dont on ne lit pas `model` : faux (Deep reste proposé)."""
    try:
        deep, ship = providers.get(Tier.DEEP), providers.get(Tier.SHIP)
    except Exception:  # noqa: BLE001 — mapping illisible : rien n'est retiré
        return False
    if deep is None or ship is None:
        return False
    model = getattr(deep, "model", None)
    return bool(model) and model == getattr(ship, "model", None) \
        and getattr(deep, "base_url", None) == getattr(ship, "base_url", None)


def available(served: Iterable[Tier], *, deep_enabled: bool = True) -> list[str]:
    """Paliers imposables : servis ET autorisés (Deep seulement si le compte y a droit)."""
    have = set(served)
    return [t for t in FORCEABLE if Tier(t) in have and (t != "deep" or deep_enabled)]


__all__ = ["AUTO", "CHOICES", "FORCEABLE", "ThreadTierPolicy", "available", "choice_label", "eligible_thread", "same_model", "normalize"]
