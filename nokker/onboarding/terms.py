"""Conditions de la bêta (terms/fr.md, terms/en.md). Ce que le testeur accepte, c'est le SHA-256 des octets affichés :
modifier un fichier change la version, donc l'écran d'acceptation périmé est refusé au lieu d'enregistrer un texte
que la personne n'a pas lu. Ces textes sont un brouillon tant que l'éditeur ne les a pas validés."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from functools import cache
from pathlib import Path

LANGS = ("fr", "en")
_DIR = Path(__file__).parent / "terms"


@dataclass(frozen=True)
class Terms:
    lang: str
    text: str
    sha256: str


@cache
def load(lang: str) -> Terms:
    lang = lang if lang in LANGS else "fr"
    raw = (_DIR / f"{lang}.md").read_bytes()
    return Terms(lang=lang, text=raw.decode(), sha256=hashlib.sha256(raw).hexdigest())


@cache
def _changes() -> tuple[dict, ...]:
    """Registre des changements (terms/changes.json), du plus ancien au plus récent : pour chaque version des conditions (SHA-256 fr et en), les
    sections touchées et un résumé fr/en pour la bannière « Les conditions ont changé »."""
    import json

    return tuple(json.loads((_DIR / "changes.json").read_text(encoding="utf-8")))


def current_declared() -> bool:
    """La version courante (fr ET en) est-elle la dernière du registre ? Un texte modifié sans entrée de registre échoue la CI."""
    last = _changes()[-1]["version"] if _changes() else {}
    return all(last.get(lang) == load(lang).sha256 for lang in LANGS)


def changes_since(accepted_sha256: str, lang: str) -> list[dict]:
    """Changements POSTÉRIEURS à la dernière version acceptée par le compte (`[{date, sections, summary}]`, résumé dans `lang`). Une version
    acceptée inconnue du registre (avant sa création) : tous les changements connus. Vide si la version acceptée est la courante."""
    entries = list(_changes())
    idx = next((i for i, e in enumerate(entries) if accepted_sha256 in e["version"].values()), None)
    pending = [e for e in (entries[idx + 1:] if idx is not None else entries) if e.get("editorial") is not True]
    lg = lang if lang in LANGS else "fr"
    return [{"date": e["date"], "sections": list(e["sections"]), "summary": e["summary"].get(lg) or e["summary"]["fr"]} for e in pending]


def still_accepted(sha256: str) -> bool:
    """Une acceptation de cette version vaut-elle encore ? Oui si c'est le texte courant (fr ou en), ou si TOUS les
    changements du registre qui la suivent sont des corrections éditoriales (`"editorial": true` : adresse, coquille),
    qui ne demandent pas de réaccepter. Une NOUVELLE acceptation, elle, ne porte que sur le texte courant
    (`lang_of_version`)."""
    if lang_of_version(sha256) is not None:
        return True
    if not current_declared():  # texte courant absent du registre : changement non qualifié, donc à réaccepter
        return False
    entries = list(_changes())
    idx = next((i for i, e in enumerate(entries) if sha256 in e["version"].values()), None)
    return idx is not None and all(e.get("editorial") is True for e in entries[idx + 1:])


def lang_of_version(sha256: str) -> str | None:
    """Langue du texte courant dont c'est l'empreinte, ou None si la version est inconnue ou périmée."""
    return next((lang for lang in LANGS if load(lang).sha256 == sha256), None)
