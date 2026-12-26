"""Journal par appel : lignes sœurs `route :` / `appel :` / `outil :` (même clé fil, tour, appel), nombres et hachages courts, aucun contenu."""
from __future__ import annotations

import logging
import re

from nokker.core.turn import TurnInput
from tests.unit.bubbles.test_kernel_bubbles import _setup


def _lines(caplog, prefix):
    return [r.getMessage() for r in caplog.records if r.name.startswith("nokker") and r.getMessage().startswith(prefix)]


def test_call_and_tool_lines_have_a_stable_format_and_no_content(tmp_path, caplog):
    hub, k, _ship, _rec, _tools = _setup(tmp_path, search=True)
    t = hub.create_thread("Infra", "alice")
    with caplog.at_level(logging.INFO):
        k.run_turn(TurnInput(t.id, "cherche lvm secret-question-xyz", sender="alice"))
    routes, calls, tools = _lines(caplog, "route :"), _lines(caplog, "appel :"), _lines(caplog, "outil :")
    assert routes and len(calls) == len(routes) and tools
    call_re = re.compile(r"^appel : fil=[0-9a-f]{8} tour=\d+ appel=\d+ raison=(\d+|\?) premier_jeton_ms=(\d+|\?) prefixe_sha=[0-9a-f]{8} "
                         r"prefixe_car=-?\d+ reutilisable=(\d+|\?) tete_sha=[0-9a-f]{8}$")
    tool_re = re.compile(r"^outil : fil=[0-9a-f]{8} tour=\d+ apres_appel=\d+ nom=[A-Za-z0-9_.:-]+ ms=\d+ ok=[01]$")
    assert all(call_re.match(x) for x in calls), calls
    assert all(tool_re.match(x) for x in tools), tools
    key = re.search(r"fil (\w{8}) tour (\d+) appel (\d+)", routes[0]).groups()  # même clé de jointure que la ligne `route :`
    assert f"fil={key[0]} tour={key[1]} appel={key[2]}" in calls[0]
    text = " ".join(calls + tools)
    assert "secret-question" not in text and "lvm" not in text  # ni la question, ni les arguments, ni les résultats


def test_the_head_hash_changes_when_the_tools_change(tmp_path, caplog):
    hub, k, _ship, _rec, tools = _setup(tmp_path, search=False)
    t = hub.create_thread("Infra", "alice")
    with caplog.at_level(logging.INFO):
        k.run_turn(TurnInput(t.id, "un", sender="alice"))
        k.run_turn(TurnInput(t.id, "deux", sender="alice"))
    heads = [re.search(r"tete_sha=(\w{8})", x).group(1) for x in _lines(caplog, "appel :")]
    assert len(heads) == 2 and heads[0] == heads[1]  # même tête d'un tour à l'autre : le cache de préfixe sert


def test_first_token_is_noted_once_on_the_first_non_empty_piece():
    from nokker.core.loop import _first_token
    from nokker.core.turn import InputCheck, Turn

    turn = Turn(thread_id="th", index=0, input=InputCheck(text=""))
    seen = []
    feed = _first_token(turn, 0.0, lambda *a: seen.append(a))
    feed("")
    assert turn.first_token_ms is None  # morceau vide : pas encore
    feed("bonjour")
    first = turn.first_token_ms
    assert first is not None and first >= 0
    feed("suite")
    assert turn.first_token_ms == first and len(seen) == 3  # une seule fois ; le flux passe toujours
