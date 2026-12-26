"""Outil `file_offer` (« Préparer un fichier à télécharger », docs/FILE-OFFER.md) : le modèle propose un fichier que la personne télécharge. Effet READ :
rien ne sort du compte, aucune carte. `path` (session de code) : copie figée d'un fichier du dossier de travail, sous la racine de la session."""
from __future__ import annotations

import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from nokker.core.ports import ToolContext, ToolSpec
from nokker.core.turn import Effect, ToolResult
from nokker.files.service import _EXT_TYPE, FileError, Files
from nokker.tenancy.context import current_tenant

logger = logging.getLogger("nokker.files.tool")
TOOL = "file_offer"
BLOCK = "<!-- nokker:file {data} -->"

DESCRIPTION = (
    "Prépare un fichier que la personne pourra télécharger (nom, type md, txt, csv ou json, contenu ; 2 Mo au plus). Quand la personne demande un "
    "fichier ou un document à garder, ou quand le contenu dépasse environ 40 lignes, propose-le en fichier à télécharger plutôt que de le coller "
    "dans la conversation. Le fichier apparaît dans la conversation avec un bouton de téléchargement ; ne recopie pas son contenu dans ta réponse. "
    "Il reste disponible 30 jours. En session de code, `path` propose un fichier du dossier de travail (ex. poeme.md) à la place de `content`.")
_PARAMS = {"type": "object", "properties": {
    "name": {"type": "string", "description": "nom du fichier (sans dossier), ex. courses.md"},
    "type": {"type": "string", "enum": ["md", "txt", "csv", "json"], "description": "type du fichier"},
    "content": {"type": "string", "description": "le contenu complet du fichier (texte UTF-8)"},
    "path": {"type": "string", "description": "session de code seulement : chemin d'un fichier du dossier de travail, à la place de `content`"}}}


class FileOfferTool:
    """Source d'outils : `available_for` (compte actif d'un locataire testeur) ; `root_of(thread_id)` rend la racine de la session de code du fil, ou None."""

    def __init__(self, service: Files, *, allowed: Callable[[str], bool] | None = None,
                 root_of: Callable[[str], Path | None] | None = None) -> None:
        self.service, self.allowed, self.root_of = service, allowed, root_of

    def available_for(self, tenant_id: str) -> bool:
        return self.allowed is None or bool(self.allowed(tenant_id))

    def specs(self) -> list[ToolSpec]:
        return [ToolSpec(name=TOOL, description=DESCRIPTION, parameters=_PARAMS, effect=Effect.READ)]

    def _from_path(self, thread_id: str, rel: str) -> tuple[str, str, str]:
        root = self.root_of(thread_id) if self.root_of is not None else None
        if root is None:
            raise FileError(400, "no_code_session", "`path` ne sert que dans une session de code")
        base = Path(root).resolve()
        target = (base / rel).resolve()
        try:
            target.relative_to(base)
        except ValueError:
            raise FileError(400, "path_outside", "ce chemin est hors du dossier de travail") from None
        if not target.is_file():
            raise FileError(404, "no_such_file", "fichier introuvable dans le dossier de travail")
        from nokker.core import model_texts as mt
        from nokker.tools import read_deny

        if read_deny.ENABLED:  # fichier secret (`tools/read_deny.py`) : chemin demandé, chemin réel, lien dur
            why = (read_deny.deny_reason(rel) or read_deny.deny_reason(str(target.relative_to(base)))
                   or read_deny.hardlink_reason(str(base), str(target)) or read_deny.content_reason(str(target)))
            if why is not None:
                read_deny.note_denied(TOOL, why, rel)
                raise FileError(403, "read_denied", mt.pick(mt.READ_DENIED).format(motif=why))
        t = _EXT_TYPE.get(target.suffix.lower())
        if t is None:
            raise FileError(400, "type_not_allowed", "seuls les fichiers .md, .txt, .csv et .json se proposent")
        if target.stat().st_size > 2 * 1024 * 1024:
            raise FileError(413, "too_large", "fichier trop gros (2 Mo au plus)")
        try:
            text = target.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            raise FileError(400, "not_text", "le fichier n'est pas du texte UTF-8") from None
        return target.name, t, text

    def call(self, name: str, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult:
        def out(text: str, error: bool = False) -> ToolResult:
            return ToolResult(call_id="", name=name, content=text, is_error=error)

        account = ctx.sender or ""
        if not account.startswith("us_") or (self.allowed is not None and not self.allowed(current_tenant())):
            return out(f"outil inconnu : {name}", True)
        args = arguments or {}
        try:
            if args.get("path"):
                fname, ftype, content = self._from_path(ctx.thread_id, str(args["path"]))
                row = self.service.offer(account, ctx.thread_id, args.get("name") or fname, args.get("type") or ftype, content)
            else:
                row = self.service.offer(account, ctx.thread_id, str(args.get("name") or ""), str(args.get("type") or ""),
                                         str(args.get("content") or ""))
        except FileError as e:
            return out(f"{e.message} — rien n'a été préparé", True)
        except Exception:  # noqa: BLE001 — stockage en panne : le modèle doit savoir que rien n'est prêt
            logger.warning("file_offer : écriture en échec", exc_info=True)
            return out("le stockage du fichier a échoué — rien n'a été préparé", True)
        pub = row.public()
        data = {"file_id": row.id, "name": row.name, "size": row.size, "type": pub["type"], "expires_at": row.expires_at}
        return out(f"Fichier prêt : « {row.name} » ({row.size} octets), proposé à la personne dans la conversation ; ne recopie pas son contenu.\n"
                   + BLOCK.format(data=json.dumps(data, ensure_ascii=False)))


def file_state(content: str) -> dict[str, Any] | None:
    """État de la bulle `file` lu dans le bloc du résultat de `file_offer` ; None si absent ou illisible."""
    import re

    m = re.search(r"<!-- nokker:file (\{.*?\}) -->", content or "", re.S)
    if m is None:
        return None
    try:
        d = json.loads(m.group(1))
    except ValueError:
        return None
    return d if isinstance(d, dict) and d.get("file_id") else None


__all__ = ["DESCRIPTION", "FileOfferTool", "TOOL", "file_state"]
