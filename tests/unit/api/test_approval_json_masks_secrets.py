"""`GET /v1/local/approvals` (approval_to_json) ne rend jamais un mot de passe ni un numéro de carte en clair dans `arguments` ; le stockage garde les vraies valeurs
(l'exécution après accord les tape)."""
from __future__ import annotations

import time

from nokker.api.server import approval_to_json
from nokker.core.ports import Approval

PWD = "Zx9-Qv7-valeur-rare"


def _approval(name, args):
    now = time.time()
    return Approval(id="a1", thread_id="th", turn_index=0, channel="api", tool_name=name, arguments=args, args_sha256="x", strength="strong",
                    rule="permissions:browser_send", reason="r", advice=None, status="pending", created_at=now, expires_at=now + 60)


def test_the_api_hides_a_password_and_a_card_number_but_not_the_stored_value():
    args = {"fields": [{"ref": "e1", "name": "Nom", "value": "Jean"}, {"ref": "e2", "name": "Mot de passe", "value": PWD},
                       {"ref": "e3", "name": "Numéro", "value": "4111 1111 1111 1111"}], "submit": True}
    a = _approval("browser_fill_form", args)
    out = approval_to_json(a)["arguments"]
    blob = str(out)
    assert PWD not in blob and "4111" not in blob and "Jean" in blob and out["submit"] is True
    assert a.arguments["fields"][1]["value"] == PWD and a.arguments["fields"][2]["value"] == "4111 1111 1111 1111"  # le stockage garde la vraie valeur


def test_a_single_field_password_is_hidden_too():
    out = approval_to_json(_approval("browser_fill", {"ref": "e1", "element": "Password", "value": PWD}))["arguments"]
    assert PWD not in str(out) and out["ref"] == "e1"
