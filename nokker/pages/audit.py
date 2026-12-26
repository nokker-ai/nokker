"""Comptage, en LECTURE SEULE, des pages du noyau qui portent un script (variante B : les pages sont servies sans script).

    python -m nokker.pages.audit <dossier des pages>

Le dossier est celui de `PageStore` (un sous-dossier `pg_…` par page, avec `meta.json` et `vN.html`). Ne lit que `meta.json` et la
version qui serait SERVIE ; n'écrit rien, ne crée rien, n'ouvre aucun réseau. Sort UNE ligne JSON de NOMBRES : aucun nom, titre,
chemin, identifiant ni contenu. Deux vues : `private_view` (la dernière version de chaque page, vue par son propriétaire) et
`public_view` (la version publiée de chaque page publique). `unreadable` : pages dont le fichier manque ou ne se lit pas (comptées
comme avec script, échec fermé, dans les deux compteurs de la vue)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

from nokker.pages.sanitize import page_traits
from nokker.pages.store import MAX_BYTES, is_page_id

_VIEWS = ("private_view", "public_view")


def _blank() -> dict[str, int]:
    return {"pages": 0, "with_script": 0, "with_form": 0, "with_embed": 0, "unreadable": 0}


def _count(view: dict[str, int], f: Path) -> None:
    view["pages"] += 1
    try:
        if not f.is_file() or f.stat().st_size > MAX_BYTES:
            raise OSError
        t = page_traits(f.read_bytes())
    except OSError:
        view["unreadable"] += 1
        t = {"script": True, "form": False, "embed": False}
    for key, name in (("script", "with_script"), ("form", "with_form"), ("embed", "with_embed")):
        view[name] += 1 if t[key] else 0


def audit(root: Path) -> dict[str, dict[str, int]]:
    out = {v: _blank() for v in _VIEWS}
    if not root.is_dir():
        return out
    for d in sorted(root.iterdir()):
        if not (is_page_id(d.name) and (d / "meta.json").is_file()):
            continue
        try:
            meta = json.loads((d / "meta.json").read_text(encoding="utf-8"))
            version = int(meta["version"])
            public = bool(meta.get("public")) and meta.get("public_version") is not None
            public_version = int(meta["public_version"]) if public else 0
        except (OSError, ValueError, KeyError, TypeError):
            out["private_view"]["pages"] += 1
            out["private_view"]["unreadable"] += 1
            out["private_view"]["with_script"] += 1
            continue
        _count(out["private_view"], d / f"v{version}.html")
        if public:
            _count(out["public_view"], d / f"v{public_version}.html")
    return out


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage : python -m nokker.pages.audit <dossier des pages>", file=sys.stderr)
        return 2
    print(json.dumps(audit(Path(argv[0])), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
