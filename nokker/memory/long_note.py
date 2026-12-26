"""`memory_note` côté nokker.ai : « retiens ». Depuis le 06.12.2026 (décision produit : « garder les infos d'une session à
l'autre »), la note de PORTÉE COMPTE (identité, rôle, préférence, règle, décision) s'écrit DIRECTEMENT dans la mémoire longue
du compte, sans carte d'approbation : la personne la voit, la corrige et l'efface dans Apprentissage → Mémoire (`/v1/memory/long`), et le
modèle lui dit en une phrase ce qui est gardé. La quarantaine (`memory_pending`) ne sert plus qu'aux notes partagées avec le
FOYER (`nokker/household`, `LongMemory.commit_pending`). Réglage `tenant_long_memory_settings.note_tool` (défaut false : ni
outil ni texte de plus).

Garde-fous codés : la citation (`quote`) doit se trouver dans les mots de la personne de CE tour (origine « personne »,
≥ 8 caractères, après normalisation) ; secrets caviardés ; sous-agent refusé ; mineur refusé (`allowed`). Un fait (`fact`)
s'écrit comme VALEUR du profil (`LongMemory.write_value` : clé = titre, une seule valeur vivante, « passe de X à Y »
remplace et archive) et est rappelé à CHAQUE session (`always_values_*`) ; les autres genres par `LongMemory.write`
(provenance `assistant` : dérivée des mots de la personne). Les textes vus par le modèle sont ICI, et seulement ici
(`ALL_MODEL_TEXTS`, empreinte gelée par la relecture des textes du modèle)."""
from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from nokker.context.project_memory import (
    KINDS,
    MAX_TEXT,
    MAX_TITLE,
    MIN_QUOTE,
    NOT_WRITTEN,
    SCRUBBED,
    STORAGE_ERROR,
)
from nokker.core import model_texts as mt
from nokker.core.ports import ToolContext, ToolResult, ToolSpec
from nokker.core.turn import Effect
from nokker.memory.provenance import ASSISTANT
from nokker.memory.tenant_long import LongMemory, LongMemoryError, _norm

logger = logging.getLogger("nokker.memory.long_note")

TOOL = "memory_note"
SOURCE = "tenant:long-note"
ORIGIN = "memory_note"

# Vus par le MODÈLE (relus et gelés avant le câblage).
DESCRIPTION = ("Retient pour les prochaines conversations ce que l'utilisateur vient de te demander de retenir : une "
               "règle, une préférence, un fait sur lui. Une idée par note, courte, sans secret. La note est gardée tout "
               "de suite dans sa mémoire ; il la voit, la corrige et l'efface dans Apprentissage → Mémoire.")
WRITTEN = "noté dans ta mémoire de compte : {title} — tu le retrouves, le corriges ou l'effaces dans Apprentissage → Mémoire"
KIND_DESCRIPTION = ("rule : règle durable ; preference : préférence ; feedback : correction ; fact : fait dit par "
                    "l'utilisateur")
TITLE_DESCRIPTION = f"titre court (≤ {MAX_TITLE} car.)"
TEXT_DESCRIPTION = f"la note (≤ {MAX_TEXT} car.)"
QUOTE_DESCRIPTION = f"ses mots de CE message, tels quels (au moins {MIN_QUOTE} caractères)"
ERR_KIND = f"kind ∈ {KINDS}"
ERR_SIZE = f"title (≤ {MAX_TITLE} car.) et text (≤ {MAX_TEXT} car.) requis : une note par idée, courte"
ALREADY = "déjà noté : {name}"  # = résultat de Lokkal (`ProjectMemory.note`), mot pour mot
ERR_QUOTE = ("cite dans `quote` les mots de l'utilisateur de ce message (au moins "
             f"{MIN_QUOTE} caractères, tels quels)")
PARAMETERS = {"type": "object", "properties": {
    "kind": {"type": "string", "enum": list(KINDS), "description": KIND_DESCRIPTION},
    "title": {"type": "string", "description": TITLE_DESCRIPTION},
    "text": {"type": "string", "description": TEXT_DESCRIPTION},
    "quote": {"type": "string", "description": QUOTE_DESCRIPTION}},
    "required": ["kind", "title", "text", "quote"]}

ALL_MODEL_TEXTS = (DESCRIPTION, KIND_DESCRIPTION, TITLE_DESCRIPTION, TEXT_DESCRIPTION, QUOTE_DESCRIPTION, ERR_KIND,
                   ERR_SIZE, ERR_QUOTE, WRITTEN, ALREADY, NOT_WRITTEN, STORAGE_ERROR, SCRUBBED)


class LongNoteTool:
    """`ToolSource` des testeurs : `memory_note` écrit dans la mémoire du compte. Effet READ voulu (comme `agent_draft`) : aucune
    carte d'approbation, la personne a demandé de retenir et voit/corrige/efface dans Apprentissage → Mémoire ; le résultat dit ce qui
    est gardé et où."""

    def __init__(self, service: LongMemory, *, scrub: Callable[[str], str] | None = None,
                 allowed: Callable[[str], bool] | None = None) -> None:
        self.service, self.scrub, self.allowed = service, scrub, allowed
        self._specs = [ToolSpec(name=TOOL, description=DESCRIPTION, parameters=PARAMETERS, effect=Effect.READ,
                                core=False, source=SOURCE)]

    def available_for(self, tenant_id: str) -> bool:
        if self.service.for_tenant(tenant_id) is None:
            return False
        return self.allowed(tenant_id) if self.allowed is not None else True

    def specs(self) -> list[ToolSpec]:
        return list(self._specs)

    def call(self, name: str, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult:
        def res(content: str, error: bool = False) -> ToolResult:
            # B5 : un refus le dit (« rien n'a été noté »), comme `memory_note` de Lokkal, mot pour mot.
            return ToolResult(call_id="", name=TOOL, content=f"{content} — {mt.pick(mt.NOTE_NOT_WRITTEN)}" if error else content,
                              is_error=error)

        if name != TOOL:
            return ToolResult(call_id="", name=name, content=mt.pick(mt.UNKNOWN_TOOL_BARE).format(name=name), is_error=True)
        from nokker.tenancy.context import current_tenant

        if self.service.for_tenant(current_tenant()) is None or (
                self.allowed is not None and not self.allowed(current_tenant())):
            return ToolResult(call_id="", name=name, content=mt.pick(mt.UNKNOWN_TOOL_BARE).format(name=name), is_error=True)
        args = arguments or {}
        kind = str(args.get("kind") or "")
        title = " ".join(str(args.get("title") or "").split())
        text = str(args.get("text") or "").strip()
        if kind not in KINDS:
            return res(ERR_KIND, True)
        if not title or not text or len(title) > MAX_TITLE or len(text) > MAX_TEXT:
            return res(mt.pick(mt.MEMORY_SIZE_REQUIRED).format(max_title=MAX_TITLE, max_text=MAX_TEXT), True)
        turn = ctx.turn
        said = ""
        if turn is not None and "/sa-" not in ctx.thread_id and not getattr(turn.input, "origin", ""):
            said = _norm(turn.input.text)  # les mots de la PERSONNE, pas le bloc d'une carte ni un bloc injecté
        quote = _norm(str(args.get("quote") or ""))
        if len(quote) < MIN_QUOTE or quote not in said:
            return res(mt.pick(mt.MEMORY_QUOTE_REQUIRED).format(min_quote=MIN_QUOTE), True)
        raw = (title, text)
        if self.scrub is not None:
            title, text = self.scrub(title), self.scrub(text)
        scrubbed = f" — {mt.pick(mt.NOTE_SCRUBBED)}" if (title, text) != raw else ""
        acc = self.service.account_for_tenant(current_tenant()) if self.service.account_for_tenant else None
        account = getattr(acc, "account_id", None)
        if not account:
            return ToolResult(call_id="", name=name, content=mt.pick(mt.UNKNOWN_TOOL_BARE).format(name=name), is_error=True)
        try:
            same = self.service.equivalent_note(account, text)
        except Exception:  # noqa: BLE001 — sans la lecture, on écrit : un doublon exact est ignoré par l'écriture
            logger.warning("memory_note : recherche d'une note équivalente en échec", exc_info=True)
            same = None
        if same is not None:  # T6 : déjà active en mémoire, rien à écrire
            return res(mt.pick(mt.NOTE_ALREADY).format(name=same.name))
        # D'où vient la note : le fil et le tour où la personne l'a dit (QA 06.12 : source_thread et source_turn restaient null).
        src = {"source_thread": ctx.thread_id, "source_turn": int(ctx.turn_index)} if turn is not None else {}
        try:
            if kind == "fact":
                self.service.write_value(account, key=title, value=text, kind="fact", title=title, text=text,
                                         origin=ORIGIN, provenance=ASSISTANT, **src)
            else:
                self.service.write(account, scope="user", kind=kind, title=title, text=text, audience="all",
                                   origin=ORIGIN, provenance=ASSISTANT, **src)
        except LongMemoryError as e:
            return res(e.message, True)
        except Exception:  # noqa: BLE001 — mémoire en panne : le modèle doit savoir que rien n'est gardé
            logger.warning("memory_note : écriture en échec", exc_info=True)
            return res(mt.pick(mt.NOTE_STORAGE_ERROR), True)
        logger.info("memory_note : note écrite (fil %s, genre %s)", ctx.thread_id, kind)
        return res(WRITTEN.format(title=title) + scrubbed)


def texts_sha256() -> str:
    """Empreinte des textes vus par le modèle (gel : `tests/unit/memory/test_long_note.py`)."""
    import hashlib
    import json

    return hashlib.sha256(json.dumps([DESCRIPTION, PARAMETERS, ERR_KIND, ERR_SIZE, ERR_QUOTE, WRITTEN, ALREADY, NOT_WRITTEN,
                                      STORAGE_ERROR, SCRUBBED],
                                     ensure_ascii=False, sort_keys=True).encode()).hexdigest()


__all__ = ["ALL_MODEL_TEXTS", "LongNoteTool", "texts_sha256"]
