"""Dépendances Python de l'image : toutes figées, et appliquées à CHAQUE installation du Dockerfile (sinon deux constructions à deux jours d'écart
n'installent plus les mêmes versions)."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PINS = [ln.strip() for ln in (ROOT / "pip-constraints.txt").read_text(encoding="utf-8").splitlines() if ln.strip() and not ln.startswith("#")]
NOT_PINNED_BY_NAME = ("nokker", "hermes-agent", "corthexis")  # installés depuis leur source (noyau, amont, archive vérifiée par empreinte)


def _names() -> list[str]:
    return [p.split("==")[0].lower() for p in PINS]


def test_every_line_is_an_exact_version_and_names_are_unique():
    assert PINS and all(re.fullmatch(r"[A-Za-z0-9_.-]+==[A-Za-z0-9_.+!-]+", p) for p in PINS), [p for p in PINS if "==" not in p]
    assert len(_names()) == len(set(_names()))


def test_the_voice_stack_and_the_pieces_that_broke_a_build_are_pinned():
    pins = dict(p.split("==") for p in PINS)
    for name, version in (("av", "19.1.0"), ("ctranslate2", "4.9.5"), ("faster-whisper", "1.2.1"), ("mcp", "2.0.0")):
        assert pins.get(name) == version, name
    assert {"fastapi", "sse-starlette", "regex", "numpy", "psycopg", "psycopg-binary"} <= set(pins)


def test_the_sources_installed_by_path_are_not_in_the_constraints():
    assert not set(NOT_PINNED_BY_NAME) & set(_names())


def test_every_pip_install_of_the_image_applies_the_constraints():
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8").replace("\\\n", " ")
    installs = re.findall(r"pip install [^;&\n]*", text)
    assert len(installs) >= 5, installs
    for cmd in installs:
        if "--upgrade pip" in cmd:  # l'outil lui-même, avant les constraints
            continue
        assert "-c pip-constraints.txt" in cmd, cmd
    assert re.search(r"^COPY pip-constraints\.txt ", text, re.M)
