"""Écriture EN DIRECT du script (L5b) : JSON imbriqué lu au fil de l'eau, secret coupé entre deux morceaux, tampon par ligne,
étiquette « pas encore vérifié », refus du valideur dit, écriture interrompue (limite de sortie) dite, plancher de jetons."""
from __future__ import annotations

import json

import pytest

from nokker.atelier import texts as T
from nokker.atelier.wiring import AtelierToolSource
from nokker.core.live_input import LiveToolInputs, PartialFiles
from nokker.core.ports import Completion, ToolSpec
from nokker.core.turn import Message, ToolCall, Usage
from nokker.core.turn import TurnInput
from tests.unit.api.test_stream import kernel_with
from tests.unit.test_live_input import FAKE_SECRET, _invariants, _pieces

from .test_spec import GOOD
from .test_wiring import on  # noqa: F401,F811  (serveur de test, fixture `on`)

CODE_A = "import json\nprint(json.dumps({'value': 1}))\n"
CODE_B = "def aide():\n    return 'é \"x\" \\ fin'\n"


def _args(files: dict[str, str], manifest: dict | None = None) -> str:
    return json.dumps({"manifest": manifest or GOOD, "files": files})


@pytest.mark.parametrize("step", [1, 2, 3, 7, 64])
def test_partial_files_reads_each_file_split_anywhere_and_skips_the_manifest(step):
    got: list[str] = []
    p = PartialFiles(lambda k, piece: got.append(piece), lambda k, v: None)
    raw = _args({"main.py": CODE_A, "lib.py": CODE_B}, {**GOOD, "purpose": "braces } { et \"guillemets\""})
    for piece in _pieces(raw, step):
        p.feed(piece)
    assert not p.broken
    assert "".join(got) == f"# ── main.py ──\n{CODE_A}\n# ── lib.py ──\n{CODE_B}"


def test_partial_files_ignores_a_shape_it_does_not_know():
    got: list[str] = []
    p = PartialFiles(lambda k, piece: got.append(piece), lambda k, v: None)
    p.feed('{"files": ["pas", "un objet"]}')
    assert got == []
    q = PartialFiles(lambda k, piece: got.append(piece), lambda k, v: None)
    q.feed('{"files": {"a.py": 3}}')
    assert q.broken and got == []


@pytest.mark.parametrize("step", [1, 3, 5, 17])
def test_a_secret_split_between_two_pieces_never_reaches_the_event(step):
    events: list[dict] = []
    inv = _invariants()
    live = LiveToolInputs(inv.scrub_output, events.append, 64)
    raw = _args({"main.py": f"TOKEN = '{FAKE_SECRET}'\nprint(TOKEN)\n"})
    for piece in _pieces(raw, step):
        live.feed(0, "c1", "atelier_propose", piece)
    live.finish()
    text = "".join(e["text"] for e in events)
    assert FAKE_SECRET not in text and "main.py" in text
    assert events[-1].get("end") is True and not events[-1].get("interrupted")


# ───────────────────────── de bout en bout : noyau, direct, service ─────────────────────────
class _Registry:
    def __init__(self, src: AtelierToolSource) -> None:
        self.src = src

    def core(self):
        return [ToolSpec(name="atelier_propose", description="d", parameters={"type": "object"}, core=True)]

    def spec(self, name):
        return self.core()[0] if name == "atelier_propose" else None

    def find(self, query, limit=5):
        return []

    def index(self):
        return []

    def call(self, name, arguments, ctx):
        return self.src.call(name, arguments, ctx)


class _Ctx:
    def assemble(self, turn, history, recall, loaded, tier):
        from nokker.core.ports import Assembled

        return Assembled(messages=[{"role": "user", "content": "x"}],
                         tools=[{"type": "function", "function": {"name": "atelier_propose"}}], prefix_sha256="0")

    def admit_result(self, result):
        return result


class _Sink:
    def delta(self, text):
        pass

    def reset(self):
        pass


class ScriptWriter:
    """Provider qui streame les arguments d'`atelier_propose` (et note le plafond de sortie demandé)."""

    def __init__(self, args: str, finish: str | None = None, step: int = 11) -> None:
        self.args, self.finish, self.step = args, finish, step
        self.max_tokens: list[int | None] = []
        self.n = 0

    def complete(self, messages, tools, *, reasoning, session_key, max_tokens=2048, on_delta=None, on_tool_delta=None):
        self.max_tokens.append(max_tokens)
        self.n += 1
        if self.n == 1:
            for p in _pieces(self.args, self.step):
                if on_tool_delta is not None:
                    on_tool_delta(0, "call_s", "atelier_propose", p)
            if self.finish == "length":  # coupé par la limite : arguments incomplets, pas d'appel exécutable
                return Completion(message=Message(role="assistant", content=""), usage=Usage(prompt=1, completion=1),
                                  model="m", latency_s=0.0, finish_reason="length")
            tc = ToolCall(id="call_s", name="atelier_propose", arguments=json.loads(self.args))
            return Completion(message=Message(role="assistant", content="", tool_calls=[tc]),
                              usage=Usage(prompt=1, completion=1), model="m", latency_s=0.0, finish_reason="tool_calls")
        return Completion(message=Message(role="assistant", content="Fait."), usage=Usage(prompt=1, completion=1), model="m",
                          latency_s=0.0, finish_reason="stop")


def _run(api, ship):
    svc = api.atelier
    seen: list[dict] = []
    svc.code.emit = lambda ev, data, tid: seen.append(data)
    k = kernel_with(ship)
    k.context = _Ctx()
    k.tools = _Registry(AtelierToolSource(svc))
    k.atelier_live = svc.live.on_event
    turn = k.run_turn(TurnInput(thread_id="th_live01", user_text="écris un script", sender="alice"), _Sink())
    return svc, seen, turn


def test_the_script_is_shown_while_written_by_whole_lines_labelled_then_verified(on):  # noqa: F811
    api, _ = on
    ship = ScriptWriter(_args({"main.py": CODE_A * 6, "lib.py": CODE_B}))
    svc, seen, turn = _run(api, ship)
    live = [e for e in seen if e.get("live")]
    assert live and all(e["text"].endswith("\n") for e in live)  # JAMAIS une ligne à moitié
    assert all(e["note"] == T.LIVE_NOTE for e in live)  # « en cours d'écriture, pas encore vérifié »
    final = seen[-1]
    assert final["done"] is True and final["status"] == "accepted" and final["note"] == T.NOTE_VERIFIED and final["draft_id"].startswith("ad_")
    assert "".join(e["text"] for e in seen) == f"# ── main.py ──\n{CODE_A * 6}\n# ── lib.py ──\n{CODE_B}"
    assert [e["attempt"] for e in seen] == [1] * len(seen) and [e["seq"] for e in seen] == sorted(e["seq"] for e in seen)
    flow = svc.flow.current("th_live01")
    assert [(s["op"], s["state"]) for s in flow.steps] == [("atelier.write", "done")]  # UNE étape, pas deux
    assert turn.reply == "Fait." and ship.max_tokens[0] >= 8192  # plafond suffisant pour un script complet


def test_the_validator_refusal_is_said_and_the_shown_code_is_not_a_draft(on):  # noqa: F811
    api, _ = on
    bad = {**GOOD, "schedule": {"cron": "* * * * *", "tz": "Europe/Zurich"}}  # toutes les minutes : refusé (≥ 15 min)
    svc, seen, _turn = _run(api, ScriptWriter(_args({"main.py": CODE_A}, bad)))
    final = seen[-1]
    assert final["done"] is True and final["status"] == "refused" and final["note"].startswith("refusé par le contrôle")
    assert not final.get("draft_id") and not svc._drafts
    flow = svc.flow.current("th_live01")
    assert [(s["op"], s["state"]) for s in flow.steps] == [("atelier.write", "failed")]


def test_a_write_cut_by_the_output_limit_says_interrupted_instead_of_staying_open(on):  # noqa: F811
    api, _ = on
    full = _args({"main.py": CODE_A * 6})
    svc, seen, _turn = _run(api, ScriptWriter(full[: len(full) - 40], finish="length"))
    final = seen[-1]
    assert final["done"] is True and final["status"] == "interrupted" and final["note"] == T.NOTE_INTERRUPTED
    flow = svc.flow.current("th_live01")
    assert flow.steps[0]["state"] == "failed" and not svc._drafts


def test_a_stopped_task_shows_nothing_more(on):  # noqa: F811
    api, _ = on
    svc = api.atelier
    svc.flow.begin_step("th_live01", "alice", "atelier.write", "x", source="atelier", turn=1)
    svc.flow.stop("th_live01")
    seen: list[dict] = []
    svc.code.emit = lambda ev, data, tid: seen.append(data)
    svc.live.on_event("th_live01", "alice", 1, {"call_id": "c", "name": "atelier_propose", "seq": 0, "text": "# ── a.py ──\nx = 1\n"})
    assert seen == []


def test_a_very_long_line_is_masked_not_published_in_pieces(on):  # noqa: F811
    api, _ = on
    svc = api.atelier
    seen: list[dict] = []
    svc.code.emit = lambda ev, data, tid: seen.append(data)
    evs = [{"call_id": "c", "name": "atelier_propose", "seq": 0, "text": "# ── main.py ──\nok = 1\n"}]
    secretish = "x" * 5000
    evs += [{"call_id": "c", "name": "atelier_propose", "seq": 1 + i, "text": secretish[i * 500:(i + 1) * 500]} for i in range(10)]
    evs += [{"call_id": "c", "name": "atelier_propose", "seq": 20, "text": "fin de la ligne longue\nsuite = 2\n"},
            {"call_id": "c", "name": "atelier_propose", "seq": 21, "text": "", "end": True}]
    for e in evs:
        svc.live.on_event("th_live01", "alice", 1, e)
    shown = "".join(e["text"] for e in seen)
    assert "x" * 100 not in shown and T.LONG_LINE_SHOWN in shown and "suite = 2" in shown and "ok = 1" in shown
    assert all(len(e["text"]) <= 4200 for e in seen) and all(e["text"].endswith("\n") for e in seen if e.get("text"))


def _feed(svc, pieces):
    for i, p in enumerate(pieces):
        svc.live.on_event("th_live01", "alice", 1, {"call_id": "c", "name": "atelier_propose", "seq": i, **p})


def test_a_masked_long_line_does_not_hide_a_shown_text_that_differs_from_the_draft(on):  # noqa: F811
    api, _ = on
    svc = api.atelier
    seen: list[dict] = []
    svc.code.emit = lambda ev, data, tid: seen.append(data)
    big = "z" * 6000
    _feed(svc, [{"text": f"# ── main.py ──\nok = 1\nbig = '{big}'\nmontré = 2\n"}, {"text": "", "end": True}])
    lw = svc.live.take("th_live01")
    assert lw is not None
    # le brouillon accepté par le valideur a une AUTRE ligne que celle montrée : jamais « accepté »
    assert not svc.live.verified(lw, "ad_x", {"main.py": f"ok = 1\nbig = '{big}'\nautre = 3\n"})
    assert seen[-1]["status"] == "interrupted"


def test_a_masked_long_line_with_the_same_draft_is_accepted_and_the_long_line_is_never_shown(on):  # noqa: F811
    api, _ = on
    svc = api.atelier
    seen: list[dict] = []
    svc.code.emit = lambda ev, data, tid: seen.append(data)
    big = "z" * 6000
    _feed(svc, [{"text": f"# ── main.py ──\nok = 1\nbig = '{big}'\n"}, {"text": "", "end": True}])  # la ligne longue ET son saut de ligne en un morceau
    lw = svc.live.take("th_live01")
    assert svc.live.verified(lw, "ad_y", {"main.py": f"ok = 1\nbig = '{big}'\n"})
    assert seen[-1]["status"] == "accepted" and "zzzzzzzzzz" not in "".join(e["text"] for e in seen)


def test_person_facing_texts_have_english_versions_with_the_same_placeholders(on):  # noqa: F811
    import re

    pairs = {"TRY_PARLE": T.TRY_PARLE, "TRY_NO_NETWORK": T.TRY_NO_NETWORK, "NOTICE_ADDED": T.NOTICE_ADDED, "WRITE_STEP": T.WRITE_STEP,
             "WRITING_STEP": T.WRITING_STEP, "LIVE_NOTE": T.LIVE_NOTE, "NOTE_VERIFIED": T.NOTE_VERIFIED,
             "NOTE_REFUSED": T.NOTE_REFUSED, "NOTE_INTERRUPTED": T.NOTE_INTERRUPTED, "LONG_LINE": T.LONG_LINE,
             "AUTO_REPAIR_NOTE": T.AUTO_REPAIR_NOTE}
    # TOUT texte français montré à la personne a sa version anglaise (c'est ce qui aurait attrapé AUTO_REPAIR_NOTE et LONG_LINE)
    assert set(T.ALL_PERSON_TEXTS) <= set(T.PERSON_TEXTS_EN) and set(pairs) == set(T.PERSON_TEXTS_EN)
    for k, fr in pairs.items():
        assert re.findall(r"\{\w+\}", fr) == re.findall(r"\{\w+\}", T.PERSON_TEXTS_EN[k]), k
        assert T.PERSON_TEXTS_EN[k] != fr, k  # pas une copie du français
    assert T.PERSON_TEXTS_EN["LONG_LINE"].endswith("\n") and T.LONG_LINE.endswith("\n") and T.LONG_LINE_SHOWN.endswith("\n")
    assert T.PERSON_TEXTS_EN["LONG_LINE"].strip() in T.LONG_LINE_SHOWN and T.LONG_LINE.strip() in T.LONG_LINE_SHOWN
    api, _ = on
    svc = api.atelier
    seen: list[dict] = []
    svc.code.emit = lambda ev, data, tid: seen.append(data)
    _feed(svc, [{"text": "# ── main.py ──\nok = 1\n"}, {"text": "", "end": True, "interrupted": True}])
    assert seen[0]["note_en"] == T.PERSON_TEXTS_EN["LIVE_NOTE"] and seen[-1]["note_en"] == T.PERSON_TEXTS_EN["NOTE_INTERRUPTED"]
    flow = svc.flow.current("th_live01")
    assert flow.steps[0]["label_en"].startswith("Write the script : Writing the script, not checked")
