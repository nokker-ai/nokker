"""Lit le tableau de `docs/PROMISES.md` (source unique) et le rend sous forme machine (`tests/promises/registry.json`).

    python -m nokker.promises.registry --write    # régénère tests/promises/registry.json
    python -m nokker.promises.registry --check    # code 1 si le JSON diverge du tableau

Une ligne : `| id | phrase | source | scope | claimed | test |`. La phrase est entre « » ; un « … » à l'intérieur sépare des FRAGMENTS,
chacun relu tel quel dans la source (test de cohérence). `source` : un chemin du dépôt, ou `?` (source à trouver : dit, jamais deviné).
`test` : un test d'acceptation proposé (état `pending_check` tant qu'il n'est pas écrit), `NON TESTABLE : …` (état `untestable`),
ou un id `tests/promises/…::nom` (état `checked`)."""
from __future__ import annotations

import html
import json
import re
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DOC = ROOT / "docs" / "PROMISES.md"
JSON_PATH = ROOT / "tests" / "promises" / "registry.json"
SCOPES = ("core", "beta", "both")
CLAIMED = ("live", "rolling_out")
_ROW = re.compile(r"^\|\s*(P-[A-Z]+-\d+)\s*\|(.+)\|\s*$")


@dataclass(frozen=True)
class Promise:
    id: str
    phrase: str
    fragments: tuple[str, ...]
    source: str
    scope: str
    claimed: str
    check: str | None
    state: str  # checked | pending_check | untestable
    untestable: str | None


def _cells(rest: str) -> list[str]:
    return [c.strip() for c in rest.split("|")]


def _fragments(phrase: str) -> tuple[str, ...]:
    text = phrase.strip()
    m = re.match(r"^[«“\"](.*)[»”\"]\s*(?:\(.*\))?\s*$", text, re.S)
    if m is None:  # phrase partielle (ex. « Frapper pour appeler » (voix)) : on garde le texte entre guillemets s'il y en a
        m = re.search(r"[«“\"](.+?)[»”\"]", text, re.S)
    inner = (m.group(1) if m else text).strip()
    parts = [p.strip(" ,;") for p in re.split(r"…|\.\.\.", inner)]
    return tuple(p for p in parts if p)


def parse(doc: str | None = None) -> list[Promise]:
    out: list[Promise] = []
    seen: set[str] = set()
    for line in (doc if doc is not None else DOC.read_text(encoding="utf-8")).splitlines():
        m = _ROW.match(line)
        if m is None:
            continue
        cells = [m.group(1), *_cells(m.group(2))]
        if len(cells) != 6:
            raise ValueError(f"ligne de promesse à 6 colonnes attendue : {line[:80]}")
        pid, phrase, source, scope, claimed, test = cells
        if pid in seen:
            raise ValueError(f"id de promesse en double : {pid}")
        seen.add(pid)
        if scope not in SCOPES or claimed not in CLAIMED:
            raise ValueError(f"{pid} : scope/claimed inconnu ({scope}, {claimed})")
        if test.startswith("NON TESTABLE"):
            check, state, why = None, "untestable", test.split(":", 1)[1].strip() if ":" in test else test
            if not why:
                raise ValueError(f"{pid} : une promesse non testable porte sa raison")
        elif test.startswith("tests/"):
            check, state, why = test, "checked", None
        else:
            check, state, why = None, "pending_check", None
        out.append(Promise(pid, phrase, _fragments(phrase), source.strip("` "), scope, claimed, check, state, why))
    return out


def as_json(promises: list[Promise]) -> str:
    rows = [{**asdict(p), "fragments": list(p.fragments)} for p in promises]
    return json.dumps(rows, ensure_ascii=False, indent=1, sort_keys=True) + "\n"


def normalize(text: str) -> str:
    """Texte comparable : balises retirées, entités décodées, guillemets et apostrophes droits, espaces réduits."""
    t = re.sub(r"<(script|style)[\s\S]*?</\1>", " ", text)
    t = re.sub(r"<[^>]+>", " ", t)
    t = html.unescape(t)
    for a, b in (("’", "'"), ("‘", "'"), ("“", '"'), ("”", '"'), ("«", '"'), ("»", '"'), (" ", " "), (" ", " "), ("`", ""),
                 ("**", "")):
        t = t.replace(a, b)
    return re.sub(r"\s+", " ", t).strip().lower()


def read_source(source: str) -> str | None:
    """Texte de la source d'une promesse. `main:<chemin>` : fichier de la branche `main` (`git show origin/main:<chemin>`) ; None si la
    référence est introuvable (clone sans `origin/main` : le test saute, la porte de déploiement la lit)."""
    import subprocess

    if source.startswith("main:"):
        try:
            return subprocess.run(["git", "show", f"origin/main:{source[5:]}"], cwd=ROOT, capture_output=True, text=True, check=True,
                                  timeout=20).stdout
        except (subprocess.SubprocessError, OSError):
            return None
    return (ROOT / source).read_text(encoding="utf-8")


def main(argv: list[str]) -> int:
    rows = parse()
    want = as_json(rows)
    if "--write" in argv:
        JSON_PATH.parent.mkdir(parents=True, exist_ok=True)
        JSON_PATH.write_text(want, encoding="utf-8")
        print(f"{len(rows)} promesses écrites dans {JSON_PATH.relative_to(ROOT)}")
        return 0
    if "--check" in argv:
        have = JSON_PATH.read_text(encoding="utf-8") if JSON_PATH.exists() else ""
        if have != want:
            print("tests/promises/registry.json diverge de docs/PROMISES.md : `python -m nokker.promises.registry --write`")
            return 1
        print(f"{len(rows)} promesses, JSON à jour")
        return 0
    print(want, end="")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main(sys.argv[1:]))
