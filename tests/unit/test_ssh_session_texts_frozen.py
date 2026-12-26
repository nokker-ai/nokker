"""Textes de la carte de session ssh gelés par HPC (22.12) : empreintes (json compact trié, ensure_ascii=False)."""
import hashlib
import json

from nokker.approvals.rule_labels import LABELS
from nokker.core import ssh_session_texts as texts


def _fp(o):
    return hashlib.sha256(json.dumps(o, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def test_all_session_texts_are_frozen():
    assert _fp({k: dict(v) for k, v in texts.ALL.items() if k not in ("r.admitted_form", "r.compound_read")}) == "575533789a769ce47f66da5bc9292f7efa6d0f9ca561b40f547c29ca40f336d7"


def test_session_rule_labels_are_frozen():
    assert _fp(dict(LABELS["ops:prod:session"])) == "3fce88971c9c36882fd2f6ef511c42a8c42fb58d6fb8daecc3b0abeecf970756"
    assert _fp(dict(LABELS["ops:session"])) == "b98f9109cfbafea6c080d3e31c3e1ae4811cef1bd948a5870fa0103825935d42"


def test_admitted_form_and_compound_read_texts_are_frozen():
    assert _fp(dict(texts.ADMITTED_FORM)) == "2050f603980814ab4f1aeaad2d2ad77f933d72a30b5a6bc393435e5d5ad17649"
    assert _fp(dict(texts.COMPOUND_READ)) == "362e4f0e9e6ef411cbf74ec99e35942f7c65c63ec5af093f233a2da6fe211e9b"
