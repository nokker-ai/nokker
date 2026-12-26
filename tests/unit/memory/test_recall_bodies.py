"""Rappel AVEC CORPS : `body` du relais, pour les premières notes au-dessus d'un seuil, dans une borne totale ; sans `body` ou
éteint, le rappel est celui d'avant."""
from __future__ import annotations

from nokker.context.engine import strip_recall_block
from nokker.memory.corthexis import _parse_mcp_recall
from nokker.memory.provenance import recall_line

MSG = "où en est le chantier"


def row(name, score, body=None, desc="Description.", snippet="un extrait"):
    r = {"note_name": name, "score": score, "description": desc, "snippet": snippet}
    if body is not None:
        r["body"] = body
    return r


ROWS = [row("a", 0.9, "CORPS-A " * 200), row("b", 0.8, "CORPS-B " * 200), row("c", 0.7, "CORPS-C " * 200), row("d", 0.2, "CORPS-D")]


def test_off_by_default_and_without_body_it_is_todays_behaviour():
    out = _parse_mcp_recall(ROWS, MSG, 0.5)
    assert [r.text for r in out] == ["Description. — extrait : un extrait"] * 3 and all(r.limit == 0 for r in out)
    plain = [row("a", 0.9), row("b", 0.8)]
    assert _parse_mcp_recall(plain, MSG, 0.5, bodies=2) == _parse_mcp_recall(plain, MSG, 0.5)


def test_only_the_first_n_notes_carry_their_body():
    out = _parse_mcp_recall(ROWS, MSG, 0.5, bodies=2)
    assert "CORPS-A" in out[0].text and "CORPS-B" in out[1].text and out[2].text == "Description. — extrait : un extrait"
    assert out[0].limit == len(out[0].text) > 0 and out[2].limit == 0


def test_score_threshold_for_bodies():
    out = _parse_mcp_recall(ROWS, MSG, 0.5, bodies=3, body_min_score=0.85)
    assert "CORPS-A" in out[0].text and "CORPS-B" not in out[1].text and "CORPS-C" not in out[2].text


def test_total_budget_is_never_exceeded_and_a_cut_is_marked():
    out = _parse_mcp_recall(ROWS, MSG, 0.5, bodies=3, body_token_budget=150)  # 600 caractères pour tout le rappel
    used = sum(len(r.text) for r in out if r.limit)
    assert used <= 600 + 3 * 40 and "[…]" in out[0].text
    assert "CORPS-B" not in out[1].text  # plus de budget : extrait habituel
    zero = _parse_mcp_recall(ROWS, MSG, 0.5, bodies=3, body_token_budget=0)
    assert all(r.limit == 0 for r in zero)


def test_the_line_is_not_cut_at_the_snippet_limit_but_still_bounded():
    out = _parse_mcp_recall([row("a", 0.9, "x " * 1500)], MSG, 0.5, bodies=1, body_token_budget=1500)
    line = recall_line(out[0], 1200)
    assert 1200 + 20 < len(line) <= 6200 + 80
    snippet_only = recall_line(_parse_mcp_recall([row("a", 0.9, "x " * 1500)], MSG, 0.5)[0], 1200)
    assert len(snippet_only) < 1300


def test_a_past_turn_loses_its_recall_block():
    block = "[Rappel mémoire]\n" + recall_line(_parse_mcp_recall(ROWS, MSG, 0.5, bodies=1)[0], 1200) + "\n[/Rappel]"
    head = block + "\n\nmessage de la personne"
    assert "CORPS-A" in head and strip_recall_block(head) == "message de la personne"


def test_config_turns_it_on_and_clamps(monkeypatch):
    from types import SimpleNamespace

    from nokker.memory import corthexis as cx

    monkeypatch.setattr(cx.CorthexisMemory, "warm_up", lambda self: None)
    base = dict(memory_mcp_url="http://x/mcp", memory_token=lambda: "", memory_mode="mcp")
    off = cx.from_config(SimpleNamespace(**base))
    assert off.recall_bodies == 0
    on = cx.from_config(SimpleNamespace(**base, memory_recall_body={"bodies": 2, "min_score": 0.7, "token_budget": 99999}))
    assert (on.recall_bodies, on.body_min_score, on.body_token_budget) == (2, 0.7, 8000)
