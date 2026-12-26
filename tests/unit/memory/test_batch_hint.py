"""Consigne « plusieurs appels dans une même réponse » : texte vu du modèle, gelé (empreintes), posé sur memory_get et read_file
seulement (jamais memory_search ni ssh_run)."""
from __future__ import annotations

import hashlib
import json

from nokker.memory.corthexis import BATCH_HINT_NOTES, MEMORY_GET_DESCRIPTION, _tool_specs
from nokker.tools.code import _SPECS, BATCH_HINT_FILES


def fp(text: str) -> str:
    return hashlib.sha256(json.dumps({"fr": text}, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def test_frozen_fingerprints():
    assert fp(BATCH_HINT_NOTES) == "ffbdef478af1790e7e399c7c78c5316d8fe5675af56c8021fb08a753937e860f"
    assert fp(BATCH_HINT_FILES) == "fe48fdb689cb73e1d931abd2243a92d7601f9e64ad6568b11dd7c2bbd1a09633"
    assert fp(MEMORY_GET_DESCRIPTION) == "79b761b829df3365070794eba04f03dbb52409936cb0524ef3d5534f88215e39"


def test_hint_sits_after_the_current_description_with_one_space():
    assert MEMORY_GET_DESCRIPTION == "Lit le corps complet d'une note par son nom. " + BATCH_HINT_NOTES
    read = next(d for n, d, *_ in _SPECS if n == "read_file")
    assert read == "Lit un fichier du dossier de travail (lignes numérotées, par pages). " + BATCH_HINT_FILES


def test_hint_is_only_on_memory_get_and_read_file():
    specs = {s.name: s.description for s in _tool_specs("x")}
    assert BATCH_HINT_NOTES in specs["memory_get"] and "même réponse" not in specs["memory_search"]
    assert all("même réponse" not in d for n, d, *_ in _SPECS if n != "read_file")
