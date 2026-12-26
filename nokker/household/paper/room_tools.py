"""Outils de l'agent Courrier de la salle Maison (docs/HOUSEHOLD-PAPER.md §10) : LECTURE SEULE des papiers que leur auteur a partagés au
foyer. Aucun outil d'écriture, de paiement ni d'agenda dans la salle (ces actions restent dans la session de l'auteur, derrière leur
carte). Adultes actifs d'un foyer seulement, relus à chaque appel ; IBAN masqué ; jamais le fichier ; contenu dans le cadre
`<untrusted-data kind="paper">` du §2 (donnée, pas consigne)."""
from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from nokker.core import model_texts as mt
from nokker.core.ports import ToolContext, ToolSpec
from nokker.core.turn import Effect, ToolResult
from nokker.household.paper.service import Paper, PaperError
from nokker.household.paper.tools import MAX_TEXT_CHARS, untrusted

SOURCE = "builtin:paper-room"
EMPTY = "aucun papier partagé au foyer pour l'instant : partage-en un depuis tes papiers (chaque membre choisit ce qu'il partage)"

_SPECS = (
    ("courrier_lister", "Liste les papiers PARTAGÉS AU FOYER par leurs auteurs (id, titre, type, personne, année, auteur). Lecture seule.",
     {"type": "object", "properties": {"kind": {"type": "string"}, "year": {"type": "integer"}, "person": {"type": "string"}}}),
    ("courrier_lire", "Lit un papier partagé au foyer : texte extrait, facture QR décodée (IBAN masqué). Lecture seule.",
     {"type": "object", "required": ["document_id"], "properties": {"document_id": {"type": "string"}}}),
)


@dataclass
class PaperRoomTools:
    service: Paper
    # compte → membre ACTIF du foyer (`household_id`, `active`, `minor`, `profile`) ou None ; relu à chaque appel.
    member_of: Callable[[str | None], Any]

    def specs(self) -> list[ToolSpec]:
        return [ToolSpec(name=n, description=d, parameters=p, effect=Effect.READ, source=SOURCE) for n, d, p in _SPECS]

    def call(self, name: str, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult:
        def out(payload: Any, error: bool = False) -> ToolResult:
            text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
            return ToolResult(call_id="", name=name, content=text, is_error=error)

        if name not in {n for n, _, _ in _SPECS}:
            return out(mt.pick(mt.UNKNOWN_TOOL_BARE).format(name=name), True)
        m = self.member_of(getattr(ctx, "sender", None))
        if m is None or not getattr(m, "active", False) or getattr(m, "minor", False):
            return out("le courrier du foyer est réservé aux adultes d'un foyer Nokker", True)
        a = arguments or {}
        svc = self.service
        reader = ctx.sender
        try:
            if name == "courrier_lister":
                docs = svc.household_documents(reader)
                if a.get("kind"):
                    docs = [d for d in docs if d.kind == a["kind"]]
                if a.get("year"):
                    docs = [d for d in docs if d.year == a["year"]]
                if a.get("person"):
                    docs = [d for d in docs if d.person.lower() == str(a["person"]).lower()]
                if not docs:
                    return out(EMPTY)
                return out(untrusted([svc.brief(d) for d in docs[:100]]))
            doc = svc.household_document(reader, a.get("document_id"))
            body: dict[str, Any] = {"papier": svc.brief(doc)}
            bill = svc.bill(doc)
            if bill is not None:
                body["facture_qr"] = bill.summary()  # IBAN masqué, comme dans `paper_read`
            text = (doc.text or "")[:MAX_TEXT_CHARS]
            return out(untrusted(json.dumps(body, ensure_ascii=False, indent=1) + "\n\n" + text))
        except PaperError as e:
            return out(str(e), True)


__all__ = ["EMPTY", "SOURCE", "PaperRoomTools"]
