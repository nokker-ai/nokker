"""Libellé vu de la personne de la règle `delegate:denied_for_child` : texte gelé par HPC (24.12.2026), empreinte vérifiée."""
from __future__ import annotations

import hashlib
import json

from nokker.approvals.rule_labels import rule_label

WANT = "ca4068c40b51c6370b3b4109f506b1f26cb07b097ced870d50e4335dcaf31d46"


def test_denied_for_child_label_is_the_frozen_text():
    blob = json.dumps({lg: rule_label("delegate:denied_for_child", lg) for lg in ("fr", "en", "de", "it")},
                      ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    assert hashlib.sha256(blob.encode()).hexdigest() == WANT
