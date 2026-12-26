"""Outils `household_create` et `household_invite` du modèle (docs/GUIDE.md §10, lot 1b de « Premiers pas »), disponibles dans tous les
fils d'un compte `us_…` adulte ; non cœur (trouvés par `tool_find`), mis en avant dans le fil Premiers pas.

AUCUN second chemin : ils appellent `Household.create` et `Household.invite` (mêmes refus, mêmes plafonds de membres par formule,
même mail d'invitation de front1 que l'écran Foyer). Les portes décident de la carte d'après l'effet : `household_create` est une
ÉCRITURE du compte (porte des écritures), `household_invite` est un ENVOI EXTERNE (le mail d'invitation part chez quelqu'un d'autre) :
carte d'approbation, FORTE quand le tour vient du web (`effect:send_external:relayed`). Profil ADULTE seulement : un profil enfant
demande l'attestation du représentant, qui se donne à l'écran Foyer, jamais dans un tour de modèle."""
from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from nokker.core.ports import ToolContext, ToolSpec
from nokker.core.turn import Effect, ToolResult
from nokker.team.model import TeamError

SOURCE = "builtin:household"

DESC_CREATE = ("Crée le foyer du compte (un foyer par compte, formule Famille ou Large requise) : la personne en est le payeur. "
               "Ne fait rien d'autre : les invitations se font avec household_invite.")
DESC_INVITE = ("Invite une personne ADULTE dans le foyer : un mail d'invitation part à son adresse (carte d'approbation). "
               "Le foyer a un nombre de membres limité par formule, invitations en attente comprises. Pas de profil enfant ici : il se crée "
               "depuis l'écran Foyer.")

_CREATE = {"type": "object", "additionalProperties": False, "properties": {"name": {"type": "string", "maxLength": 60}}}
_INVITE = {"type": "object", "additionalProperties": False, "required": ["email"],
           "properties": {"email": {"type": "string", "maxLength": 320},
                          "first_name": {"type": "string", "maxLength": 40, "description": "prénom de la personne invitée (facultatif)"}}}


class HouseholdTools:
    """`ToolSource` des comptes de nokker.ai (`TenantRegistry.tester_sources`)."""

    def __init__(self, *, service: Callable[[], Any], account_of: Callable[[str], Any]) -> None:
        self.service, self.account_of = service, account_of
        self._specs = [
            ToolSpec(name="household_create", description=DESC_CREATE, parameters=_CREATE, effect=Effect.WRITE, core=False, source=SOURCE),
            ToolSpec(name="household_invite", description=DESC_INVITE, parameters=_INVITE, effect=Effect.SEND_EXTERNAL, core=False,
                     source=SOURCE),
        ]

    def available_for(self, tenant_id: str) -> bool:
        return self.service() is not None

    def specs(self) -> list[ToolSpec]:
        return list(self._specs)

    def call(self, name: str, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult:
        def out(obj: Any, error: bool = False) -> ToolResult:
            return ToolResult(call_id="", name=name, content=json.dumps(obj, ensure_ascii=False), is_error=error)

        house, sender = self.service(), ctx.sender or ""
        actor = self.account_of(sender) if sender.startswith("us_") else None
        if house is None or actor is None or "/sa-" in ctx.thread_id:  # compte us_… seulement, jamais un sous-agent
            return out({"error": "unavailable"}, True)
        args = arguments or {}
        try:
            if name == "household_create":
                v = house.create(actor, {"name": str(args.get("name") or "")[:60]} if args.get("name") else {})
                return out({"created": True, "name": v.get("name"), "max_members": v.get("max_members"), "size": v.get("size")})
            if name == "household_invite":
                email = str(args.get("email") or "")
                body: dict[str, Any] = {"email": email, "profile": "adult"}
                if args.get("first_name"):
                    body["first_name"] = str(args["first_name"])
                inv = house.invite(actor, body)
                return out({"invited": True, "invitation": inv.get("id"), "profile": inv.get("profile"),
                            "mail": (inv.get("mail") or {}).get("state")})
        except TeamError as e:
            return out({"error": e.code, "message": e.message}, True)
        return out({"error": "unknown_tool"}, True)


__all__ = ["DESC_CREATE", "DESC_INVITE", "HouseholdTools", "SOURCE"]
