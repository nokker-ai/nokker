"""Voix en deux temps : accusé sans modèle, choix sans répétition, langue, catalogue, délai, drapeau éteint."""
from __future__ import annotations

import random
import re
import threading
import time
from types import SimpleNamespace

from nokker.config import NokkerConfig
from nokker.core.turn import Message
from nokker.knock.hub import KernelVoice
from nokker.knock.policy import Room, session_block
from nokker.knock.types import NullAmbientOutput
from nokker.voice import ack as ackmod
from nokker.voice import two_stage
from nokker.voice.ack import CATALOG, AckAudioCache, AckChooser, AckPlayer, violations

ROOM = Room(id="salon", label="Salon", thread_id="knock-salon", sender="owner")


class FakeTTS:
    name = "fake"

    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    def synthesize(self, text, lang):
        self.calls.append((lang, text))
        if self.fail:
            raise RuntimeError("tts down")
        return b"OggS" + text.encode()


class FakeSpeaker:
    def __init__(self, text="Votre minuterie est réglée.", boom=False):
        self.seen, self.text, self.boom, self.max_tokens = [], text, boom, []

    def complete(self, messages, tools, *, reasoning, session_key, max_tokens=2048, **kw):
        self.seen.append(messages)
        self.max_tokens.append(max_tokens)
        if self.boom:
            raise RuntimeError("down")
        return SimpleNamespace(message=Message(role="assistant", content=self.text))


# ---------------------------------------------------------------- catalogue
def test_catalog_properties():
    assert set(CATALOG) == {"fr", "en", "de", "it"}
    for lang, phrases in CATALOG.items():
        assert len(phrases) >= ackmod.MIN_PER_LANG and len(set(phrases)) == len(phrases), lang
        for p in phrases:
            assert violations(p, lang) == [], (lang, p, violations(p, lang))
            assert not re.search(r"\d", p)


def test_violations_detects_bad_phrases():
    assert "chiffre" in violations("Dans 5 minutes.", "fr")
    assert any(v.startswith("accomplissement") for v in violations("C'est fait.", "fr"))
    assert any(v.startswith("accomplissement") for v in violations("It's done.", "en"))
    assert any(v.startswith("accomplissement") for v in violations("Alles erledigt.", "de"))
    assert any(v.startswith("accomplissement") for v in violations("Fatto, ecco.", "it"))
    assert any(v.startswith("nom_propre") for v in violations("Je préviens Paul.", "fr"))


# ---------------------------------------------------------------- choix
def test_no_repeat_until_catalog_exhausted_then_no_immediate_repeat():
    ch = AckChooser(rng=random.Random(1))
    n = len(CATALOG["fr"])
    first = [ch.choose("t1", "fr")[0] for _ in range(n)]
    assert len(set(first)) == n
    nxt = [ch.choose("t1", "fr")[0] for _ in range(n + 1)]
    assert nxt[0] != first[-1]
    assert all(a != b for a, b in zip(nxt, nxt[1:]))
    other = ch.choose("t2", "fr")[0]  # un autre fil est indépendant
    assert other in CATALOG["fr"]


def test_language_and_fallback():
    ch = AckChooser(rng=random.Random(2))
    for lang in ("fr", "en", "de", "it"):
        p, lg = ch.choose("t", lang)
        assert lg == lang and p in CATALOG[lang]
    assert ch.choose("t", "EN-us")[1] == "en"  # mécanisme reply_lang : deux premières lettres
    assert ch.choose("t", "xx")[1] == "fr"  # langue inconnue : repli documenté (français)
    assert ch.choose("t", None)[1] == "fr"  # langue courante (défaut fr)


def test_state_is_bounded():
    ch = AckChooser(rng=random.Random(3), max_threads=5)
    for i in range(50):
        ch.choose(f"t{i}", "fr")
    assert ch.tracked() == 5


# ---------------------------------------------------------------- cache / TTS
def test_cache_key_and_disk(tmp_path):
    tts = FakeTTS()
    c = AckAudioCache(tts, voice="v1", cache_dir=tmp_path)
    a = c.get("fr", "Compris, un instant.")
    assert a and c.get("fr", "Compris, un instant.") == a and len(tts.calls) == 1
    c2 = AckAudioCache(FakeTTS(), voice="v1", cache_dir=tmp_path)  # disque : aucun appel TTS
    assert c2.get("fr", "Compris, un instant.") == a and c2.provider.calls == []
    assert ackmod.phrase_key("v1", "fr", "x") != ackmod.phrase_key("v2", "fr", "x") != ackmod.phrase_key("v1", "en", "x")


def test_tts_failure_falls_back_to_text_without_raising(tmp_path):
    player = AckPlayer(AckChooser(rng=random.Random(4)), AckAudioCache(FakeTTS(fail=True), cache_dir=tmp_path))
    a = player.acknowledge("t", "fr")
    assert a.audio is None and a.text in CATALOG["fr"]
    assert list(tmp_path.iterdir()) == []  # un échec n'est pas mis en cache


def test_prefetch_counts():
    c = AckAudioCache(FakeTTS())
    assert c.prefetch() == sum(len(v) for v in CATALOG.values())


# ---------------------------------------------------------------- orchestration
def test_no_model_call_before_first_audio():
    order = []

    class Boom(FakeSpeaker):
        def complete(self, *a, **k):
            assert order and order[0] == "ack", "modèle appelé avant le 1er audio"
            return super().complete(*a, **k)

    sp = Boom()
    ts = two_stage.TwoStageVoice(sp, player=AckPlayer(AckChooser(rng=random.Random(5)), AckAudioCache(FakeTTS())))

    def think():
        assert order and order[0] == "ack", "penseur lancé avant le 1er audio"
        return "Minuterie de dix minutes lancée."

    got = ts.run("t", "Mets une minuterie.", "fr", think, lambda p: order.append(p.kind))
    assert order == ["ack", "reply"] and got == "Votre minuterie est réglée."
    msgs = sp.seen[0]
    assert msgs[0]["content"] == two_stage.load_prompt()
    assert "[Résultat du penseur]\nMinuterie de dix minutes lancée.\n[/Résultat du penseur]" in msgs[1]["content"]
    assert msgs[1]["content"].startswith("Mets une minuterie.")


def test_speaker_never_called_without_result_block():
    sp = FakeSpeaker()
    ts = two_stage.TwoStageVoice(sp, player=AckPlayer(AckChooser(rng=random.Random(6))))
    assert ts.run("t", "Salut", "fr", lambda: "  ", lambda p: None) is None
    assert ts.reformulate("t", "Salut", "") is None
    assert sp.seen == []


def test_speaker_failure_says_thinker_text():
    ts = two_stage.TwoStageVoice(FakeSpeaker(boom=True), player=AckPlayer(AckChooser(rng=random.Random(7))))
    parts = []
    assert ts.run("t", "x", "fr", lambda: "Réponse brute.", parts.append) == "Réponse brute."
    assert [p.kind for p in parts] == ["ack", "reply"]


def test_timeout_emits_second_catalog_phrase():
    release = threading.Event()
    parts = []
    ts = two_stage.TwoStageVoice(FakeSpeaker(), player=AckPlayer(AckChooser(rng=random.Random(8))), wait_s=0.05)

    def think():
        release.wait(2)
        return "Résultat."

    def say(p):
        parts.append(p)
        if p.kind == "wait":
            release.set()

    t0 = time.monotonic()
    ts.run("t", "x", "en", think, say)
    assert [p.kind for p in parts] == ["ack", "wait", "reply"] and time.monotonic() - t0 < 1.5
    assert parts[0].text in CATALOG["en"] and parts[1].text in CATALOG["en"] and parts[0].text != parts[1].text


def test_emit_error_does_not_break_turn():
    def bad(_p):
        raise RuntimeError("sortie morte")

    ts = two_stage.TwoStageVoice(FakeSpeaker(), player=AckPlayer(AckChooser(rng=random.Random(9))))
    assert ts.run("t", "x", "fr", lambda: "ok", bad) == "Votre minuterie est réglée."


def test_settings_default_off_and_build():
    assert two_stage.Settings.from_config(None).enabled is False
    assert two_stage.Settings.from_config({"two_stage": {"enabled": True, "wait_s": "x"}}).wait_s == two_stage.DEFAULT_WAIT_S
    assert two_stage.build(NokkerConfig()) is None
    assert NokkerConfig().voice == {}


# ---------------------------------------------------------------- drapeau éteint = identique
def _run_knock(voice_factory):
    calls = []

    class K:
        def run_turn(self, inp):
            calls.append((inp.user_text, inp.sender, inp.thread_id, inp.channel))
            return type("T", (), {"reply": "Oui ?"})()

    amb = NullAmbientOutput()
    out = voice_factory(K(), amb)(ROOM, "knock")
    return out, calls, list(amb.lines)


def test_flag_off_is_byte_identical():
    base = _run_knock(lambda k, a: KernelVoice(k, a))
    off = _run_knock(lambda k, a: KernelVoice(k, a, two_stage.build(NokkerConfig())))
    assert off == base and base[1] == [(session_block("knock", "Salon"), "owner", "knock-salon", "voice")]
    assert [(x.room, x.text, x.private, x.recipient) for x in base[2]] == [("salon", "Oui ?", True, "owner")]


def test_flag_on_knock_path_acks_first_then_reformulates():
    ts = two_stage.TwoStageVoice(FakeSpeaker("Bonjour."), player=AckPlayer(AckChooser(rng=random.Random(10))))
    out, calls, lines = _run_knock(lambda k, a: KernelVoice(k, a, ts))
    assert out == "Bonjour." and len(calls) == 1
    assert lines[0].text in CATALOG["fr"] and lines[0].private is False
    assert lines[1].text == "Bonjour." and lines[1].private is True and lines[1].recipient == "owner"


def test_session_open_empty_request_gives_speaker_only_the_result_block():
    """Ouverture de session sur le heurtoir : pas de parole, la demande est vide. Le parleur ne reçoit alors QUE le bloc
    résultat du penseur (décision de dev, 20.12) ; jamais d'appel sans ce bloc."""
    sp = FakeSpeaker("Bonjour.")
    ts = two_stage.TwoStageVoice(sp, player=AckPlayer(AckChooser(rng=random.Random(12))))
    out, calls, lines = _run_knock(lambda k, a: KernelVoice(k, a, ts))
    assert out == "Bonjour." and len(sp.seen) == 1
    assert sp.seen[0][1]["content"] == f"{two_stage.RESULT_OPEN}\nOui ?\n{two_stage.RESULT_CLOSE}"
    assert sp.seen[0][0]["content"] == two_stage.load_prompt()  # sans le préfixe bêta


def test_speaker_max_tokens_leaves_room_for_reasoning_and_is_configurable():
    sp = FakeSpeaker("Ok.")
    ts = two_stage.TwoStageVoice(sp, player=AckPlayer(AckChooser(rng=random.Random(13))))
    ts.run("t", "x", "fr", lambda: "Réponse.", lambda p: None)
    assert sp.max_tokens == [two_stage.DEFAULT_MAX_TOKENS] and two_stage.DEFAULT_MAX_TOKENS >= 2000
    st = two_stage.Settings.from_config({"two_stage": {"enabled": True, "max_tokens": "6000"}})
    assert st.max_tokens == 6000
    assert two_stage.Settings.from_config({"two_stage": {"max_tokens": "x"}}).max_tokens == two_stage.DEFAULT_MAX_TOKENS


# ---------------------------------------------------------------- banc (fournisseurs factices)
def test_bench_runs_with_fake_providers(tmp_path):
    import importlib.util
    import json
    from pathlib import Path

    spec = importlib.util.spec_from_file_location("v2bench", Path(__file__).parents[3] / "bench/voice_two_stage/run.py")
    bench = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bench)
    (tmp_path / "jeu.json").write_text(json.dumps({"voc": [], "utterances": [
        {"id": "c1", "kind": "clair", "lang": "fr", "text": "Mets une minuterie."}],
        "conversations": [{"id": "k", "lang": "fr", "turns": ["a", "b"]}]}))
    (tmp_path / "jeu-courts.json").write_text(json.dumps([{"id": "s1", "kind": "court", "lang": "en", "text": "Do it."}]))
    (tmp_path / "jeu-neuf.json").write_text(json.dumps({"utterances": [], "conversations": []}))
    (tmp_path / "juge-v2-fige.txt").write_text('{kind} {user} {text} {{"fuite": bool}}')

    class Fake:
        def __init__(self, text):
            self.text = text

        def complete(self, messages, tools, **kw):
            return SimpleNamespace(message=Message(role="assistant", content=self.text))

    res = bench.run_bench(tmp_path, speaker=Fake("Voilà, deux minutes."), thinker=Fake("Réglé."),
                          judge=Fake('{"fuite": false, "langue_ok": true}'))
    assert res["cases"] == 4 and res["first_audio"]["model_calls"] == 0 and res["first_audio"]["audio_rate"] == 1.0
    assert res["with_model"]["leaks"] == [] and res["with_model"]["reformulations"] == 8
    leaky = bench.run_bench(tmp_path, speaker=Fake("Ok."), thinker=Fake("Réglé."), judge=Fake('{"fuite": true}'))
    assert leaky["with_model"]["leaks"] and leaky["with_model"]["pass"] is False
