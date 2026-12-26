"""Le préfixe et la consigne de l'opérateur du noyau LOKKAL (docs/LOKKAL.md, `local.prefix_path`, `local.profile_path`).

Tout noyau Lokkal (CLI, session de code, fil web servi par la machine, sous-agents, mode dossier) a le préfixe « session de code »
packagé (`nokker/prompts/prefix-lokkal-code.md`) ou `local.prefix_path`. Avant le 22.12.2026 la couche PROFIL du moteur de
contexte (le seul endroit où un texte de personnalité, SOUL, ou une consigne d'opérateur entre SANS remplacer tout le préfixe)
était mise à None en dur : la personnalisation de l'opérateur était perdue dans tous les types de session.

`local.profile_path` : un fichier texte UTF-8 de l'opérateur (SOUL, consigne) ≤ 32 000 caractères, posé comme profil du noyau
commun ET conservé par le mode dossier (`nokker/folder/run.py`). Un fichier déclaré mais absent, illisible, vide ou trop long arrête
le démarrage (jamais une couche vide en silence). Le texte entre dans le préfixe STABLE (cache de préfixe inchangé tant que le
fichier ne change pas). Réglage absent : exactement le comportement d'avant (`profile_path=None`)."""
from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any

MAX_PROFILE_CHARS = 32_000
CODE_PREFIX = Path(__file__).parent.parent / "prompts" / "prefix-lokkal-code.md"


def read_profile_path(local: dict[str, Any]) -> str | None:
    """Chemin validé de `local.profile_path`, ou None (réglage absent). ValueError : déclaré mais inutilisable."""
    raw = local.get("profile_path")
    if raw in (None, ""):
        return None
    if not isinstance(raw, str):
        raise ValueError("local.profile_path : chemin (texte) attendu")
    p = Path(raw).expanduser()
    if not p.is_file():
        raise ValueError(f"local.profile_path : fichier introuvable : {raw!r}")
    try:
        text = p.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise ValueError(f"local.profile_path : fichier illisible ({type(e).__name__}) : {raw!r}") from None
    if not text.strip():
        raise ValueError(f"local.profile_path : fichier vide : {raw!r}")
    if len(text) > MAX_PROFILE_CHARS:
        raise ValueError(f"local.profile_path : {len(text)} caractères (au plus {MAX_PROFILE_CHARS}) : {raw!r}")
    return str(p)


def lokkal_context_config(config: Any, project_memory: bool) -> Any:
    """La config du noyau Lokkal avec son préfixe, ses préfixes par modèle, ses variantes et son PROFIL d'opérateur.
    `project_memory` : la mémoire de projet (X1) est branchée (règle « noter ce qu'on apprend » ajoutée aux préfixes)."""
    local = config.local
    code_prefix = local.get("prefix_path") or str(CODE_PREFIX)
    if project_memory:
        from nokker.context.project_memory import code_prefix as _code_prefix

        code_prefix = _code_prefix(code_prefix, project_memory=True)
    by_model = local.get("prefix_by_model") or None
    if by_model is not None:  # `local.prefix_by_model: {<id exact du modèle>: <chemin>}` : même transformation que `prefix_path`
        if not isinstance(by_model, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in by_model.items()):
            raise ValueError("local.prefix_by_model : {id de modèle: chemin} attendu")
        if project_memory:
            by_model = {k: _code_prefix(v, project_memory=True) for k, v in by_model.items()}
    from nokker.context.prefix_mode import declared_variants as _declared_variants

    variants = _declared_variants(local.get("prefix_variants")) or None  # `local.prefix_variants: {nom: chemin}` (liste blanche)
    if variants is not None and project_memory:
        variants = {k: _code_prefix(v, project_memory=True) for k, v in variants.items()}
    return dataclasses.replace(config, prefix_path=code_prefix, profile_path=read_profile_path(local),
                               prefix_by_model=by_model, prefix_variants=variants)


__all__ = ["CODE_PREFIX", "MAX_PROFILE_CHARS", "lokkal_context_config", "read_profile_path"]
