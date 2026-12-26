"""`turn.chunk` / `turn.thinking` (bus) et `nokker.thinking` (SSE) : jamais un secret, jamais un texte de réflexion, `turn.delta` inchangé."""
from __future__ import annotations

import json
import random
import re
import socket
import time
from dataclasses import dataclass, field
from types import SimpleNamespace

import pytest

from nokker.bubbles.hub import _BusStream
from nokker.core.loop import Kernel, _CallStream
from nokker.core.ports import Completion
from nokker.core.stream import DEFAULT_HOLDBACK, ScrubbedDeltas
from nokker.core.turn import Message, Tier, ToolCall, TurnInput, Usage
from nokker.ledger.costs import InMemoryLedger
from nokker.qa.invariants import DeterministicInvariants
from nokker.qa.secrets import KnownSecrets
from nokker.store.pg import MemoryStore
from tests.unit.api.test_server import (
    AllowGates, EmptyTools, FixedContext, NoEscalator, NullMem, ShipOnlyPolicy, start_server,
)
from tests.unit.qa.test_secrets_families import FAMILIES
from tests.unit.test_stream_scrub import FAKE_SECRET, INTRO, OUTRO, _known


class Hub:
    """Faux hub : ce que `_BusStream` demande à `BubbleHub` (`_emit`, `thread_audience`, `_scrub`)."""

    def __init__(self, scrub=lambda t: t) -> None:
        self.events: list[tuple[str, dict]] = []
        self._scrub = scrub

    def _emit(self, kind: str, data: dict, audience: set) -> None:
        self.events.append((kind, data))

    def thread_audience(self, thread_id: str) -> set:
        return {"alice"}


def _bus(hub: Hub) -> _BusStream:
    return _BusStream(hub, SimpleNamespace(thread_id="th", index=0))  # type: ignore[arg-type]


def _assert_no_secret_bits(out: str, *secrets: str) -> None:
    """Aucune fenêtre de 8 caractères de la valeur (hors ses 6 premiers : le préfixe public `ghp_`, `AKIA`… n'est pas le secret) ne se
    retrouve dans le texte émis, une fois retirées les étiquettes `[secret:…]` que pose le caviardage (blancs ignorés)."""
    flat = re.sub(r"\[secret:[^\]]*\]", "", out).replace(" ", "").replace("\t", "")
    for sec in secrets:
        body = sec.replace(" ", "").replace("\t", "")[6:]
        for i in range(len(body) - 7):
            assert body[i:i + 8] not in flat, body[i:i + 8]


def _chunks(hub: Hub) -> str:
    """Le texte que recolle un client : les morceaux dans l'ordre de `seq`, un `reset` vide ce qui précède."""
    out = ""
    for kind, d in hub.events:
        if kind == "turn.chunk":
            out = "" if d.get("reset") else out + d["text"]
    return out


def _run(text: str, known, pieces: list[str]) -> tuple[Hub, str]:
    inv = DeterministicInvariants(known=known)
    hub = Hub()
    sd = ScrubbedDeltas(inv.scrub_output, _CallStream(None, _bus(hub), 0), DEFAULT_HOLDBACK, known=known)
    sd.min_step = 1
    for p in pieces:
        sd.feed(p)
    return hub, inv.scrub_output(text)


def _check(hub: Hub, final: str, *secrets: str) -> None:
    got = _chunks(hub)
    assert final.startswith(got), "le bus a émis autre chose qu'un début du texte caviardé"
    _assert_no_secret_bits(got, *secrets)
    for kind, d in hub.events:  # ni un morceau seul, ni leur concaténation
        if kind == "turn.chunk" and not d.get("reset"):
            _assert_no_secret_bits(d["text"], *secrets)


# ── coupures : chaque famille de secrets, chaque découpage en 2, un échantillon en 3 ──

@pytest.mark.parametrize("kind,sample,value", FAMILIES, ids=[f"{k}-{i}" for i, (k, _, _) in enumerate(FAMILIES)])
def test_every_secret_family_cut_at_every_position_in_two_pieces(kind, sample, value):
    text = INTRO + sample + OUTRO
    for i in range(1, len(text)):
        hub, final = _run(text, KnownSecrets(), [text[:i], text[i:]])
        _check(hub, final, value)


@pytest.mark.parametrize("kind,sample,value", FAMILIES, ids=[f"{k}-{i}" for i, (k, _, _) in enumerate(FAMILIES)])
def test_every_secret_family_cut_in_three_or_more_pieces(kind, sample, value):
    text = INTRO + sample + OUTRO
    rnd = random.Random(f"{kind}-{len(sample)}")
    a = text.index(sample) - 3
    b = a + len(sample) + 6
    for i in range(a, b, 2):  # pairs de coupures autour du secret
        for j in range(i + 1, b + 1, 3):
            hub, final = _run(text, KnownSecrets(), [text[:i], text[i:j], text[j:]])
            _check(hub, final, value)
    for _ in range(40):  # morceaux de 1 à 9 caractères, tirés au sort (reproductible)
        pieces, pos = [], 0
        while pos < len(text):
            n = rnd.randint(1, 9)
            pieces.append(text[pos:pos + n])
            pos += n
        hub, final = _run(text, KnownSecrets(), pieces)
        _check(hub, final, value)


def test_vault_value_cut_everywhere_in_two_pieces_and_a_sample_in_three():
    k = _known(("TEST_FAUX_SECRET", FAKE_SECRET))
    text = INTRO + "La clé est " + FAKE_SECRET + OUTRO
    for i in range(1, len(text)):
        hub, final = _run(text, k, [text[:i], text[i:]])
        _check(hub, final, FAKE_SECRET)
    a = text.index(FAKE_SECRET) - 4
    for i in range(a, a + len(FAKE_SECRET) + 8, 2):
        for j in range(i + 1, a + len(FAKE_SECRET) + 9, 3):
            hub, final = _run(text, k, [text[:i], text[i:j], text[j:]])
            _check(hub, final, FAKE_SECRET)


# ── liens, adresses, balises : jamais un jeton coupé ; un secret DANS un lien ne sort pas ──

TOKENS = ["https://exemple.org/a/b?x=1&y=deux", "http://exemple.org/", "jean.dupont@exemple.org", "<b>gras</b>", "<script>x</script>",
          "[le lien](https://exemple.org/p)", "![image](https://exemple.org/i.png)", "mailto:jean@exemple.org", "[[double]]", "<"]


@pytest.mark.parametrize("token", TOKENS)
def test_links_addresses_and_tags_are_never_cut_in_the_middle(token):
    text = INTRO + "voir " + token + " puis la suite du texte qui continue encore un peu, " + OUTRO
    for i in range(1, len(text)):
        hub, final = _run(text, KnownSecrets(), [text[:i], text[i:]])
        got = _chunks(hub)
        assert final.startswith(got)
        assert got == "" or got[-1].isspace(), f"coupé au milieu d'un jeton : {got[-12:]!r}"
        if token in text and got and not final.startswith(got + " ") and not got.endswith(("\n", " ")):
            raise AssertionError("fin non blanche")
        # le jeton n'est jamais émis à moitié : ou il est entier dans `got`, ou aucun de ses caractères ne dépasse la coupe
        cut = len(got)
        start = final.index(token)
        assert not (start < cut < start + len(token)), (i, token)


def test_a_secret_inside_a_link_never_leaves():
    k = _known(("TEST_FAUX_SECRET", FAKE_SECRET))
    for link in (f"https://exemple.org/cb?token={FAKE_SECRET}&x=1", f"[ici](https://exemple.org/p/{FAKE_SECRET})",
                 f"![i](https://exemple.org/{FAKE_SECRET}.png)", f"jean+{FAKE_SECRET}@exemple.org"):
        text = INTRO + "voir " + link + OUTRO
        for i in range(1, len(text)):
            hub, final = _run(text, k, [text[:i], text[i:]])
            _check(hub, final, FAKE_SECRET)


# ── seq, reset, thinking : jamais de texte ──

def test_seq_grows_by_one_per_chunk_and_reset_is_one_more_event():
    hub = Hub()
    bus = _bus(hub)
    bus.delta("un ")
    bus.delta("deux ")
    bus.reset()
    bus.delta("trois ")
    evs = [d for k, d in hub.events if k == "turn.chunk"]
    assert [d["seq"] for d in evs] == [1, 2, 3, 4] and evs[2] == {"thread_id": "th", "turn_id": "th:0", "seq": 3, "call_index": 0, "reset": True}
    assert _chunks(hub) == "trois "


def test_thinking_events_carry_a_state_and_nothing_else():
    hub = Hub()
    cs = _CallStream(None, _bus(hub), 2)
    cs.thinking_start()
    cs.thinking_start()  # une seule fois par appel
    cs.delta("Bonjour ")
    cs.call_end()
    think = [d for k, d in hub.events if k == "turn.thinking"]
    assert think == [{"thread_id": "th", "turn_id": "th:0", "call_index": 2, "state": "start"},
                     {"thread_id": "th", "turn_id": "th:0", "call_index": 2, "state": "end"}]
    kinds = [k for k, _ in hub.events]
    assert kinds == ["turn.thinking", "turn.thinking", "turn.chunk"]  # start, puis end AVANT le premier morceau visible
    for _, d in hub.events:
        if "state" in d:
            assert set(d) == {"thread_id", "turn_id", "call_index", "state"}


def test_no_thinking_without_reasoning_and_end_only_after_a_start():
    hub = Hub()
    cs = _CallStream(None, _bus(hub), 0)
    cs.delta("Bonjour ")
    cs.call_end()
    assert [k for k, _ in hub.events] == ["turn.chunk"]


# ── noyau complet : bus + SSE avec un provider qui réfléchit ──

THOUGHT = "PENSEE-INTERNE-" + "ne-doit-jamais-sortir"


@dataclass
class ThinkingShip:
    """Réfléchit (morceaux de réflexion), puis répond ; un 1er appel peut finir en outil."""

    script: list[tuple[list[str], list[ToolCall]]]
    calls: int = 0
    pause_s: float = 0.0
    seen: list[bool] = field(default_factory=list)

    def complete(self, messages, tools, *, reasoning, session_key, max_tokens=2048, on_delta=None, on_reasoning_delta=None):
        pieces, tcs = self.script[self.calls]
        self.calls += 1
        for t in (THOUGHT[:8], THOUGHT[8:], " encore"):
            if on_reasoning_delta is not None:
                on_reasoning_delta(t)
            time.sleep(self.pause_s)
        for p in pieces:
            if on_delta is not None:
                on_delta(p)
            time.sleep(self.pause_s)
        return Completion(message=Message(role="assistant", content="".join(pieces), tool_calls=tcs), usage=Usage(prompt=5, completion=5),
                          model="m", latency_s=0.01)


class BusObserver:
    def __init__(self, hub: Hub) -> None:
        self.hub = hub
        self._bus_of_turn = None

    def turn_stream(self, turn):
        if self._bus_of_turn is None:  # UN puits par tour, comme `BubbleHub.turn_stream`
            self._bus_of_turn = _bus(self.hub)
        return self._bus_of_turn

    def __getattr__(self, name):  # les autres notifications du noyau : sans objet ici
        return lambda *a, **k: None


def _kernel(provider, hub: Hub | None, flag: bool = True) -> Kernel:
    return Kernel(store=MemoryStore(), context=FixedContext(), memory=NullMem(), invariants=DeterministicInvariants(),
                  gates=AllowGates(), escalator=NoEscalator(), policy=ShipOnlyPolicy(), providers={Tier.SHIP: provider},
                  tools=EmptyTools(), ledger=InMemoryLedger(), observer=BusObserver(hub) if hub is not None else None, bus_chunks=flag)


REPLY = [("mot%02d " % i) * 2 for i in range(20)]


def test_a_full_turn_publishes_chunks_and_thinking_and_never_the_thought():
    hub = Hub()
    turn = _kernel(ThinkingShip(script=[(REPLY, [])]), hub).run_turn(TurnInput(thread_id="th", user_text="salut"))
    blob = json.dumps(hub.events, ensure_ascii=False)
    assert "PENSEE" not in blob and "encore" not in blob and THOUGHT not in blob
    kinds = [k for k, _ in hub.events]
    assert kinds[0] == "turn.thinking" and hub.events[0][1]["state"] == "start"
    first_chunk = kinds.index("turn.chunk")
    assert hub.events[first_chunk - 1][1]["state"] == "end"  # « réfléchit… » se ferme juste avant le premier morceau visible
    assert [d["seq"] for k, d in hub.events if k == "turn.chunk"] == list(range(1, kinds.count("turn.chunk") + 1))
    assert turn.reply.startswith(_chunks(hub)) and turn.reply.strip() == "".join(REPLY).strip()  # la réponse qui fait foi est inchangée


def test_a_call_that_ends_in_a_tool_resets_the_chunks_of_that_call():
    hub = Hub()
    tc = ToolCall(id="c1", name="tool_find", arguments={"query": "agenda"})
    long_first = ["brouillon %02d " % i for i in range(20)]
    turn = _kernel(ThinkingShip(script=[(long_first, [tc]), (REPLY, [])]), hub).run_turn(TurnInput(thread_id="th", user_text="salut"))
    resets = [d for k, d in hub.events if k == "turn.chunk" and d.get("reset")]
    assert resets and _chunks(hub) != "" and "brouillon" not in _chunks(hub)
    assert [d["seq"] for k, d in hub.events if k == "turn.chunk"] == sorted(d["seq"] for k, d in hub.events if k == "turn.chunk")
    thinks = [(d["call_index"], d["state"]) for k, d in hub.events if k == "turn.thinking"]
    assert thinks.count((0, "start")) == 1 and (1, "start") in thinks and turn.reply


def test_flag_off_or_no_observer_publishes_nothing_and_changes_nothing():
    hub = Hub()
    t1 = _kernel(ThinkingShip(script=[(REPLY, [])]), hub, flag=False).run_turn(TurnInput(thread_id="th", user_text="salut"))
    assert hub.events == []
    t2 = _kernel(ThinkingShip(script=[(REPLY, [])]), None).run_turn(TurnInput(thread_id="th", user_text="salut"))
    assert t1.reply == t2.reply


def _sse(port: int, tokens: bool) -> bytes:
    body = json.dumps({"model": "m", "messages": [{"role": "user", "content": "salut"}], "stream": True}).encode()
    extra = "X-Nokker-Stream-Tokens: 1\r\n" if tokens else ""
    req = (f"POST /v1/chat/completions HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\nX-Hermes-Session-Id: t-th\r\n"
           f"{extra}Content-Length: {len(body)}\r\nConnection: close\r\n\r\n").encode() + body
    s = socket.create_connection(("127.0.0.1", port), timeout=20)
    s.sendall(req)
    data = b""
    while True:
        p = s.recv(65536)
        if not p:
            break
        data += p
        if data.endswith(b"0\r\n\r\n"):
            break
    s.close()
    return data


def test_the_sse_path_signals_thinking_without_any_text_and_old_clients_see_nothing_new():
    srv = start_server(_kernel(ThinkingShip(script=[(REPLY, [])]), None))
    raw = _sse(srv.port, tokens=True).decode("utf-8", "replace")
    signals = [json.loads(line[6:])["nokker"]["thinking"] for line in raw.splitlines()
               if line.startswith("data: ") and '"thinking"' in line]
    assert [s["state"] for s in signals] == ["start", "end"] and all(set(s) == {"state", "call_index"} for s in signals)
    assert "PENSEE" not in raw and "encore" not in raw
    srv2 = start_server(_kernel(ThinkingShip(script=[(REPLY, [])]), None))
    plain = _sse(srv2.port, tokens=False).decode("utf-8", "replace")  # sans opt-in : aucun signal, rien de plus qu'avant
    assert "thinking" not in plain


# ── le VRAI BubbleHub : un puits par tour, même audience que turn.delta, rien après turn.done ──

def test_the_real_hub_gives_one_sink_per_turn_with_the_audience_of_turn_delta(tmp_path):
    from tests.unit.bubbles.test_kernel_bubbles import _setup

    hub, k, ship, rec, _ = _setup(tmp_path, search=False)
    k.bus_chunks = True
    k.providers[Tier.SHIP] = ThinkingShip(script=[(REPLY, [])])
    t = hub.create_thread("Infra", "alice")
    rec.events.clear()
    k.run_turn(TurnInput(t.id, "salut", sender="alice"))
    chunks, thinking, delta = rec.of("turn.chunk"), rec.of("turn.thinking"), rec.of("turn.delta")
    assert chunks and thinking and len(delta) == 1  # turn.delta reste UNIQUE
    assert [d["seq"] for d in chunks] == list(range(1, len(chunks) + 1))
    assert all(d["_audience"] == delta[0]["_audience"] == ["alice"] for d in chunks + thinking)
    assert all(d["turn_id"] == f"{t.id}:0" for d in chunks + thinking)
    assert hub._turn_bus == {}  # rien ne reste après turn.done
    types = rec.types()
    assert types.index("turn.thinking") < types.index("turn.chunk") < types.index("turn.delta") < types.index("turn.done")
    assert "PENSEE" not in json.dumps(rec.events, ensure_ascii=False, default=str)


def test_the_real_hub_keeps_seq_growing_across_the_model_calls_of_one_turn(tmp_path):
    from tests.unit.bubbles.test_kernel_bubbles import _setup

    hub, k, ship, rec, _ = _setup(tmp_path, search=False)
    k.bus_chunks = True
    tc = ToolCall(id="c1", name="tool_find", arguments={"query": "agenda"})
    k.providers[Tier.SHIP] = ThinkingShip(script=[(["brouillon %02d " % i for i in range(20)], [tc]), (REPLY, [])])
    t = hub.create_thread("Infra", "alice")
    rec.events.clear()
    k.run_turn(TurnInput(t.id, "salut", sender="alice"))
    seqs = [d["seq"] for d in rec.of("turn.chunk")]
    assert seqs == list(range(1, len(seqs) + 1)) and {d["call_index"] for d in rec.of("turn.chunk")} == {0, 1}
    assert any(d.get("reset") for d in rec.of("turn.chunk"))


# ── le modèle livre un secret UN CARACTÈRE à la fois, sans blanc : un préfixe ne sort jamais avant que le motif soit reconnu ──

SPACED = "correct horse battery staple 4821"  # valeur du coffre qui contient des blancs : la règle « mot entier » ne la protège pas


@pytest.mark.parametrize("kind,sample,value", FAMILIES, ids=[f"{k}-{i}" for i, (k, _, _) in enumerate(FAMILIES)])
def test_one_character_at_a_time_families(kind, sample, value):
    for tail in ("", " et la suite."):  # secret en fin de texte (jamais suivi d'un blanc), puis suivi d'un blanc
        text = INTRO + sample + tail
        hub, final = _run(text, KnownSecrets(), list(text))
        _check(hub, final, value)


def test_one_character_at_a_time_vault_values_with_and_without_blanks():
    for name, value in (("TEST_FAUX_SECRET", FAKE_SECRET), ("PHRASE", SPACED)):
        k = _known((name, value))
        for tail in ("", " et la suite."):
            text = INTRO + "la valeur est " + value + tail
            hub, final = _run(text, k, list(text))
            _check(hub, final, value)
            assert value.replace(" ", "")[8:] not in _chunks(hub).replace(" ", "")


def test_thinking_start_is_sent_with_the_call_before_any_upstream_chunk():
    """`start` part à l'ENVOI de l'appel (la personne le voit sans attendre le 1er jeton de réflexion de l'amont)."""
    hub = Hub()
    at_call: list[list[str]] = []

    class Slow(ThinkingShip):
        def complete(self, messages, tools, *, reasoning, session_key, max_tokens=2048, on_delta=None, on_reasoning_delta=None):
            at_call.append([d["state"] for k, d in hub.events if k == "turn.thinking"])  # ce que le bus a déjà quand l'amont reçoit l'appel
            return super().complete(messages, tools, reasoning=reasoning, session_key=session_key, max_tokens=max_tokens,
                                    on_delta=on_delta, on_reasoning_delta=on_reasoning_delta)

    _kernel(Slow(script=[(REPLY, [])]), hub).run_turn(TurnInput(thread_id="th", user_text="salut"))
    assert at_call == [["start"]]
    states = [d["state"] for k, d in hub.events if k == "turn.thinking"]
    assert states == ["start", "end"]


def test_no_thinking_signal_without_a_stream_even_with_the_bus_flag():
    hub = Hub()
    k = _kernel(ThinkingShip(script=[(REPLY, [])]), hub, flag=False)
    k.run_turn(TurnInput(thread_id="th", user_text="salut"))
    assert hub.events == []


def test_the_bus_never_asks_the_upstream_for_live_reasoning():
    """Contrat de sûreté de `host_reasoning_stream` : éteint, l'amont n'est pas écouté ; « réfléchit… » n'en a pas besoin."""
    hub = Hub()
    asked: list[bool] = []

    class Probe(ThinkingShip):
        def complete(self, messages, tools, *, reasoning, session_key, max_tokens=2048, on_delta=None, on_reasoning_delta=None):
            asked.append(on_reasoning_delta is not None)
            return super().complete(messages, tools, reasoning=reasoning, session_key=session_key, max_tokens=max_tokens,
                                    on_delta=on_delta, on_reasoning_delta=on_reasoning_delta)

    _kernel(Probe(script=[(REPLY, [])]), hub).run_turn(TurnInput(thread_id="th", user_text="salut"))
    assert asked == [False] and [d["state"] for k, d in hub.events if k == "turn.thinking"] == ["start", "end"]


# ── réglage propre `thinking_signal` : éteint = aucun « réfléchit… » (SSE ET bus), les morceaux du bus restent à `bus_chunks` ──

def test_thinking_signal_is_on_by_default_and_has_its_own_setting():
    assert Kernel.__dataclass_fields__["thinking_signal"].default is True
    import pathlib

    src = (pathlib.Path(__file__).resolve().parents[2] / "nokker/api/server.py").read_text(encoding="utf-8")
    assert 'kernel.thinking_signal = bool(config.local.get("thinking_signal", True))' in src  # réglage distinct de `turn_chunks`


def test_thinking_signal_off_silences_the_bus_signal_but_keeps_the_chunks():
    hub = Hub()
    k = _kernel(ThinkingShip(script=[(REPLY, [])]), hub)
    k.thinking_signal = False
    turn = k.run_turn(TurnInput(thread_id="th", user_text="salut"))
    kinds = [kd for kd, _ in hub.events]
    assert "turn.thinking" not in kinds and "turn.chunk" in kinds  # `turn_chunks` seul pilote les morceaux
    assert turn.reply.strip() == "".join(REPLY).strip()  # la réponse est inchangée


def test_thinking_signal_off_silences_the_sse_signal_and_the_reply_is_unchanged():
    k = _kernel(ThinkingShip(script=[(REPLY, [])]), None)
    k.thinking_signal = False
    srv = start_server(k)
    raw = _sse(srv.port, tokens=True).decode("utf-8", "replace")
    assert "thinking" not in raw and "mot19" in raw  # plus aucun signal, le texte passe toujours
