"""ORIGINE d'un tour : `person` (une personne devant son écran), `headless` (banc, sonde, API sans personne, session MCP),
`background` (tâche de fond : forge, reprise d'objectif). Dérivée du JUSTIFICATIF vérifié côté serveur, jamais d'un en-tête
déclaré par le client :

- session d'un appareil enrôlé → la nature posée à l'APPROBATION (`devices.kind`, défaut `person`) ;
- session d'accès du web local, propriétaire par la passerelle, initData Telegram → `person` ;
- jeton local d'un Lokkal : `person` depuis une surface interactive (cli, acp, vscode : sa propre machine, sa propre étiquette),
  sinon `headless` (`nokker -p`, API locale) ; clé Bearer statique : `headless` sauf libellé de config `api_key_origin` ;
- canal `forge` et reprise d'objectif (`goal_continue`) → `background`.

Une origine transmise au cloud (`X-Nokker-Origin`) ne peut que DURCIR : le cloud n'accorde jamais `person` à un appel que
son propre justificatif classe autrement, et un Lokkal ancien sans en-tête reste `person` (compté, jamais limité)."""
from __future__ import annotations

PERSON, HEADLESS, BACKGROUND = "person", "headless", "background"
ORIGINS = (PERSON, HEADLESS, BACKGROUND)
HEADER = "X-Nokker-Origin"
INTERACTIVE_SURFACES = frozenset({"cli", "acp", "vscode", "web", "pwa"})


def norm(value: object) -> str:
    """Valeur de la liste fermée, sinon `person` (le bon sens de l'erreur : jamais une personne limitée par méprise)."""
    return value if isinstance(value, str) and value in ORIGINS else PERSON


def from_channel(channel: str, control: str = "") -> str | None:
    """Origine imposée par le canal ou l'étiquette du tour ; None : le justificatif tranche."""
    if channel == "forge" or control == "goal_continue":
        return BACKGROUND
    return None


def for_local_token(surface: str | None) -> str:
    return PERSON if surface in INTERACTIVE_SURFACES else HEADLESS


def harden(own: str, claimed: object) -> str:
    """Origine retenue par le cloud : la plus stricte des deux. `person` < `headless` < `background`."""
    a, b = norm(own), norm(claimed)
    return a if ORIGINS.index(a) >= ORIGINS.index(b) else b
