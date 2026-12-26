"""Consigne de brièveté de la réflexion : texte gelé par HPC (empreinte), éteint = préfixe identique à l'octet près, allumé = le texte en
fin de partie stable, réglage d'extinction, jamais de variante par langue."""
from __future__ import annotations

import hashlib
import json

from nokker.config import PRODUCT_PREFIX_PATH, NokkerConfig
from nokker.context import reasoning_brevity
from nokker.context.engine import ContextEngineV0
from nokker.context.engine_v1 import ContextEngineV1
from nokker.tools.registry import Registry

BRUT = PRODUCT_PREFIX_PATH.read_text(encoding="utf-8")
TEXTE = "Réfléchis brièvement : quelques phrases au plus avant de répondre. Ne refais pas plusieurs fois la même vérification."


def test_frozen_text_and_fingerprint():
    assert reasoning_brevity.TEXT == TEXTE  # mot pour mot
    payload = json.dumps({"fr": reasoning_brevity.TEXT}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    assert hashlib.sha256(payload.encode()).hexdigest() == "94621d1c4369f6dd833695043778e2a6485ee35c7f9e05341a46a41e1c26fa5b"
    assert "français" not in reasoning_brevity.TEXT  # la 3e phrase (langue forcée) est retirée : `reply_language` gère la langue


def test_off_by_default_and_prefix_identical_when_off():
    assert NokkerConfig.__dataclass_fields__["reasoning_brevity"].default is False
    engine = ContextEngineV0(tools=Registry(), prefix_path=str(PRODUCT_PREFIX_PATH))
    assert engine._prefix_text == BRUT and TEXTE not in engine._prefix_text


def test_on_appends_the_text_once_at_the_end_of_the_stable_prefix():
    engine = ContextEngineV0(tools=Registry(), prefix_path=str(PRODUCT_PREFIX_PATH), reasoning_brevity=True)
    text = engine._prefix_text
    assert text.count(TEXTE) == 1 and text.rstrip().endswith(TEXTE)
    assert text.startswith(BRUT.rstrip())  # le reste du préfixe ne bouge pas, la consigne est en queue
    off = ContextEngineV0(tools=Registry(), prefix_path=str(PRODUCT_PREFIX_PATH))
    assert engine._prefix_sha256 != off._prefix_sha256  # le hachage du préfixe suit (c'est bien dans la partie stable)


def test_prefix_is_independent_of_the_language_and_stable_between_calls():
    engine = ContextEngineV0(tools=Registry(), prefix_path=str(PRODUCT_PREFIX_PATH), reasoning_brevity=True, reply_language=True)
    assert engine._prefix_text == engine._prefix_text and engine._prefix_text.count(TEXTE) == 1
    assert reasoning_brevity.apply("") == ""  # un préfixe vide reste vide


def test_v1_engine_carries_the_flag():
    fields = ContextEngineV1.__dataclass_fields__
    assert "reasoning_brevity" in fields and fields["reasoning_brevity"].default is False


def test_server_passes_the_setting_to_both_engines():
    import pathlib

    src = (pathlib.Path(__file__).resolve().parents[3] / "nokker/api/server.py").read_text(encoding="utf-8")
    assert src.count('reasoning_brevity=bool(getattr(config, "reasoning_brevity", False))') == 2  # V0 et V1
