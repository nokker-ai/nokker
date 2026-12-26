"""Garde de CLASSE de la voix (`nokker/voice/class_gate.py`, docs/DATA-CLASS.md) : sous une classe non `standard`, confidentielle, ou
INCALCULABLE, quand la politique est ARMÉE, le texte d'une réponse ne part pas chez le fournisseur de voix, la dictée n'entre pas au
noyau, un audio en cache ne ressort pas sous une autre classe. Politique inerte : comportement d'avant. Les phrases d'attente
préenregistrées (`voice/ack.py`) restent permises. Aucun appel réseau : les fournisseurs sont des faux."""
from __future__ import annotations

import json
import re
from types import SimpleNamespace

import pytest

from nokker.core import data_class as dcl
from nokker.core.loop import Kernel as Loop
from nokker.core.turn import Turn
from nokker.telegram.adapter import TelegramAdapter
from nokker.telegram.pairing import MemoryPairing
from nokker.tenancy import MemoryTenancy
from nokker.voice import class_gate as cg
from nokker.voice import web as voice_web
from nokker.voice.ack import AckAudioCache
from nokker.voice.class_gate import UNAVAILABLE, VoiceClassGate
from nokker.voice.tts import VoiceReplies
from nokker.voice.web import SpeechError

from .test_web_speech import MP3, REPLY, FakeStream, _speech, fake, key, world  # noqa: F401  (fixtures)

OGG = b"OggS\x00\x02fake-opus"
MARK = "zorg" + "lub"  # marqueur de test FICTIF (jamais un nom interne)


def armed():
    p = dcl.DataClassPolicy.from_config({"restricted_tiers": ["astral"], "confidential_markers": [MARK]})
    assert p is not None
    return p


def gate(classes=None, policy="armed", default="restricted"):
    """Porte : `classes` fil -> classe ; un fil absent a la classe `default` (échec fermé : `restricted`)."""
    pol = armed() if policy == "armed" else policy
    classes = classes if classes is not None else {}
    return VoiceClassGate(policy=lambda: pol, thread_class=lambda t: classes.get(t, default))


STD = {"t1": "standard"}


class Provider:
    name = "fake"

    def __init__(self):
        self.calls = []

    def synthesize(self, text, lang):
        self.calls.append(text)
        return OGG


def replies(g):
    return VoiceReplies(provider=Provider(), scrub=lambda t: t, enabled=True, reply_mode="always", class_gate=g)


# ───────────────────────── (a) pas de TTS : Telegram / VoiceReplies ─────────────────────────

@pytest.mark.parametrize("cls", ["restricted", "confidential", "swiss", "astral", "", None, "inconnue"])
def test_a_thread_that_is_not_exactly_standard_gets_no_synthesis(cls):
    v = replies(gate({"t1": cls}))
    assert v.render("Bonjour.", "fr", thread_id="t1") is None and v.provider.calls == []


def test_unknown_thread_or_no_thread_is_refused_when_armed():
    v = replies(gate(STD))
    assert v.render("Bonjour.", "fr") is None and v.render("Bonjour.", "fr", thread_id="autre") is None
    assert v.provider.calls == []


def test_a_standard_thread_is_read_and_a_confidential_text_is_not():
    v = replies(gate(STD))
    assert v.render("Bonjour.", "fr", thread_id="t1") == OGG
    assert v.render(f"Le projet {MARK.upper()} avance.", "fr", thread_id="t1") is None
    assert v.provider.calls == ["Bonjour."]  # le texte confidentiel n'est jamais parti


def test_an_incomputable_class_is_a_refusal():
    def boom(_t):
        raise RuntimeError("calcul impossible")

    v = replies(VoiceClassGate(policy=lambda: armed(), thread_class=boom))
    assert v.render("Bonjour.", "fr", thread_id="t1") is None and v.provider.calls == []

    class BadPolicy:
        def text(self, _t, *_a):
            raise RuntimeError("illisible")

    v2 = replies(VoiceClassGate(policy=lambda: BadPolicy(), thread_class=lambda t: "standard"))
    assert v2.render("Bonjour.", "fr", thread_id="t1") is None and v2.provider.calls == []


def test_an_inert_policy_changes_nothing_byte_for_byte():
    inert = replies(gate(policy=None))
    plain = VoiceReplies(provider=Provider(), scrub=lambda t: t, enabled=True, reply_mode="always")
    for thread in ("t1", "inconnu", None):
        assert inert.render(f"{MARK} ok.", "fr", thread_id=thread) == OGG
    assert plain.render(f"{MARK} ok.", "fr") == OGG
    assert inert.provider.calls == [f"{MARK} ok."] * 3 == [plain.provider.calls[0]] * 3


# ───────────────────────── (a) Telegram : la personne lit le texte nouveau ─────────────────────────

class Bot:
    def __init__(self):
        self.sent, self.voices = [], []

    def send(self, chat_id, text):
        self.sent.append((chat_id, text))

    def send_voice(self, chat_id, audio):
        self.voices.append(audio)

    def typing(self, chat_id):
        pass


def adapter(g, voice_gate=True, transcribe=None):
    tenancy, bot, turns = MemoryTenancy(), Bot(), []
    acc = tenancy.create_account("a@x.ch")
    tenancy.bind_identity(acc.account_id, "telegram", "111")
    from nokker.tenancy.context import scoped_thread_id

    tid = scoped_thread_id(acc.tenant_id, "tg-111")

    def run_turn(inp):
        turns.append(inp)
        return Turn(thread_id=inp.thread_id, index=0, input=None, reply="Voici la réponse.")

    voice = replies(g if voice_gate else None)
    ad = TelegramAdapter(tenancy=tenancy, pairing=MemoryPairing(), run_turn=run_turn, bot=bot, voice=voice,
                         transcribe=transcribe, class_gate=g)
    return ad, bot, turns, voice, tid


def msg(**extra):
    return {"chat": {"id": 111, "type": "private"}, "from": {"id": 111, "language_code": "fr"}, **extra}


def test_telegram_refused_reading_shows_the_new_text_and_sends_no_audio_and_no_text_to_the_provider():
    ad, bot, _t, voice, tid = adapter(gate({}))  # fil inconnu : refus
    ad._process(msg(text="salut"))
    assert voice.provider.calls == [] and bot.voices == []
    assert bot.sent[-1][1] == UNAVAILABLE["fr"] and bot.sent[0][1] == "Voici la réponse."  # le texte écrit part toujours


def test_telegram_standard_thread_is_read_as_before():
    ad, bot, _t, voice, tid = adapter(gate({}))
    ad.class_gate = voice.class_gate = gate({tid: "standard"})
    ad._process(msg(text="salut"))
    assert bot.voices == [OGG] and voice.provider.calls == ["Voici la réponse."]
    assert all(UNAVAILABLE["fr"] != t for _c, t in bot.sent)


def test_telegram_inert_policy_is_the_old_behaviour():
    ad, bot, _t, voice, _tid = adapter(gate(policy=None))
    ad._process(msg(text="salut"))
    assert bot.voices == [OGG] and [t for _c, t in bot.sent] == ["Voici la réponse."]


# ───────────────────────── (b) pas de STT côté noyau ─────────────────────────

def test_telegram_dictation_for_a_non_standard_thread_is_refused_before_transcription():
    heard = []

    def transcribe(m):
        heard.append(m)
        return "texte dicté"

    ad, bot, turns, _v, tid = adapter(gate({}), transcribe=transcribe)
    ad._process(msg(voice={"file_id": "f", "duration": 2}))
    assert heard == [] and turns == []  # aucune transcription, aucun tour
    assert bot.sent and "vocales" in bot.sent[-1][1]  # texte existant `voice_off`, rien de nouveau
    ad.class_gate = gate({tid: "standard"})  # fil standard : la dictée passe comme avant
    ad._process(msg(voice={"file_id": "f", "duration": 2}))
    assert len(heard) == 1 and turns[-1].user_text == "texte dicté"


def test_telegram_dictation_inert_policy_is_the_old_behaviour():
    ad, _bot, turns, _v, _tid = adapter(gate(policy=None), transcribe=lambda m: "dicté")
    ad._process(msg(voice={"file_id": "f", "duration": 2}))
    assert turns[-1].user_text == "dicté"


def test_channel_core_dictation_is_refused_for_a_non_standard_thread():
    from tests.unit.channels.helpers import FakeTranscriber, World

    clip = {"files": [{"mimetype": "audio/webm", "url_private_download": "https://files.slack.com/x", "size": 10}],
            "subtype": "file_share"}
    w = World(transcriber=FakeTranscriber("note dictée"))
    w.slack_pair(w.a, "U1")
    w.slack.core.class_gate = gate({})
    w.slack_event("U1", "", **clip)
    assert w.turns == [] and w.slack.core.transcriber.calls == 0 and w.slack_api.downloads == []  # rien téléchargé ni transcrit
    w.slack.core.class_gate = gate(policy=None)
    w.slack_event("U1", "", **clip)
    assert w.turns[-1][0].user_text == "note dictée"


# ───────────────────────── (a) web : 403 avant tout octet, et le texte nouveau ─────────────────────────

def test_web_refused_before_any_request_to_the_provider(fake):  # noqa: F811
    s = fake()
    svc = _speech(s.url)
    svc.class_gate = gate({})
    for thread in ("t1", None):
        with pytest.raises(SpeechError) as e:
            svc.open(account="us_a", tenant="tn_a", reply="Bonjour.", lang="fr", thread_id=thread)
        assert (e.value.status, e.value.code) == (403, cg.REFUSED_CODE)
        with pytest.raises(SpeechError) as e:
            svc.timed(account="us_a", tenant="tn_a", reply="Bonjour.", lang="fr", thread_id=thread)
        assert e.value.code == cg.REFUSED_CODE
    assert s.requests == []  # le texte n'est jamais parti


def test_web_standard_thread_streams_and_a_fixed_text_is_exempt(fake):  # noqa: F811
    s = fake()
    svc = _speech(s.url)
    svc.class_gate = gate({"t1": "standard"})
    assert b"".join(svc.open(account="us_a", tenant="tn_a", reply="Bonjour.", lang="fr", thread_id="t1")) == b"".join(MP3)
    with pytest.raises(SpeechError):
        list(svc.open(account="us_a", tenant="tn_a", reply=f"{MARK} ici.", lang="fr", thread_id="t1"))
    assert len(s.requests) == 1
    svc.class_gate = gate({})
    # texte fixe du noyau (aperçu d'une voix) : rien de la conversation, passe même sous une classe refusée
    with pytest.raises(SpeechError) as e:  # le faux serveur ne rend pas de JSON horodaté : 502, mais la requête EST partie
        svc.timed(account="us_a", tenant="tn_a", reply="Voici ma voix.", lang="fr", fixed=True)
    assert e.value.code != cg.REFUSED_CODE and len(s.requests) == 2


def test_web_inert_policy_is_the_old_behaviour(fake):  # noqa: F811
    s = fake()
    svc = _speech(s.url)
    svc.class_gate = gate(policy=None)
    assert b"".join(svc.open(account="us_a", tenant="tn_a", reply=f"{MARK} ok.", lang="fr")) == b"".join(MP3)
    assert svc.class_tag("t1") == "" and _speech(s.url).class_tag("t1") == ""


def test_route_returns_403_with_the_new_text_in_the_person_language(world):  # noqa: F811
    call, tid, srv, *_ = world
    seen = []
    classes = {}
    svc = voice_web.service()

    def cls(t):
        seen.append(t)
        return classes.get(t, "restricted")

    svc.class_gate = VoiceClassGate(policy=lambda: armed(), thread_class=cls)
    st, _h, body = call("POST", f"/v1/threads/{tid}/messages/0/speech", {"lang": "de"})
    err = json.loads(body)["error"]
    assert st == 403 and err == {"code": cg.REFUSED_CODE, "message": UNAVAILABLE["de"]} and srv.requests == []
    st, _h, body = call("POST", f"/v1/threads/{tid}/messages/0/speech/timed", {})
    assert st == 403 and json.loads(body)["error"]["code"] == cg.REFUSED_CODE
    classes[seen[0]] = "standard"  # le fil est maintenant `standard` : la lecture repart
    st, _h, body = call("POST", f"/v1/threads/{tid}/messages/0/speech", {"lang": "fr"})
    assert st == 200 and body == b"".join(MP3) and len(srv.requests) == 1
    svc.class_gate = gate(policy=None)  # inerte : comme avant
    assert call("POST", f"/v1/threads/{tid}/messages/0/speech", {"lang": "fr"})[0] == 200


# ───────────────────────── (c) le cache audio est indexé par la classe ─────────────────────────

def test_cache_tag_follows_the_class_and_is_empty_when_inert():
    cls = {"t1": "standard"}
    g = VoiceClassGate(policy=lambda: armed(), thread_class=lambda t: cls[t])
    assert g.tag("t1") == "standard"
    cls["t1"] = "confidential"
    assert g.tag("t1") == "confidential" and g.tag(None) == "unknown"
    assert gate(policy=None).tag("t1") == ""
    assert VoiceClassGate(policy=lambda: armed(), thread_class=lambda t: 1 / 0).tag("t1") == "unknown"


def test_a_message_read_under_standard_does_not_come_back_from_the_cache_under_confidential():
    from nokker.ambient.glance import BriefSpeech

    cache, cls = BriefSpeech(), {"v": "standard"}
    g = VoiceClassGate(policy=lambda: armed(), thread_class=lambda t: cls[t])
    cache.remember("mur1", f"run1|{g.tag('v')}", {"audio": "A"})
    assert cache.cached("mur1", f"run1|{g.tag('v')}") == {"audio": "A"}
    cls["v"] = "confidential"
    assert cache.cached("mur1", f"run1|{g.tag('v')}") is None


def test_server_keys_both_audio_caches_by_class_and_checks_the_class_before_reading_them():
    from pathlib import Path

    src = (Path(__file__).parents[3] / "nokker" / "api" / "server.py").read_text(encoding="utf-8")
    for check, tag, read in (("svc.check_class(None, text)", "svc.class_tag(None)", "_NARRATION_CACHE.get(key)"),
                             ("speech.check_class(None, summary)", "speech.class_tag(None)", "_BRIEF_SPEECH.cached(")):
        assert src.count(check) == src.count(tag) == 1
        assert src.index(check) < src.index(tag) < src.index(read)


# ───────────────────────── (d) phrases d'attente préenregistrées : permises ─────────────────────────

def test_prerecorded_acknowledgements_are_still_synthesized_under_an_armed_policy():
    prov = Provider()
    g = gate({})  # tout fil refusé
    assert g.speech_ok("t1", "Bonjour.") is False
    cache = AckAudioCache(prov)
    assert cache.prefetch() > 0 and prov.calls  # la porte n'est pas sur le chemin des phrases fixes


def test_ack_module_does_not_depend_on_the_gate():
    from pathlib import Path

    assert "class_gate" not in (Path(__file__).parents[3] / "nokker" / "voice" / "ack.py").read_text(encoding="utf-8")


# ───────────────────────── classe du fil (Loop.voice_class_of) ─────────────────────────

def _kernel(policy, turn_class=None, rating=None):
    ns = SimpleNamespace(data_class=policy, _turn_class=dict(turn_class or {}), _turn_rating=dict(rating or {}))
    ns.turn_class_of = lambda t: Loop.turn_class_of(ns, t)
    return ns


def test_loop_voice_class_of():
    assert Loop.voice_class_of(_kernel(None), "x") == dcl.STANDARD  # inerte
    k = _kernel(armed(), {"t1": "standard", "t2": "restricted", "t3": "standard"}, {"t3": dcl.CONFIDENTIAL})
    assert Loop.voice_class_of(k, "t1") == dcl.STANDARD
    assert Loop.voice_class_of(k, "t2") == "restricted"
    assert Loop.voice_class_of(k, "t3") == dcl.CONFIDENTIAL
    assert Loop.voice_class_of(k, "inconnu") == "restricted"  # jamais calculé : échec fermé
    assert Loop.voice_class_of(k, "t1/sa-9") == dcl.STANDARD  # sous-agent : classe de son fil
    broken = _kernel(armed())
    broken.turn_class_of = lambda t: 1 / 0
    assert Loop.voice_class_of(broken, "t1") == dcl.CONFIDENTIAL


def test_for_kernel_reads_the_policy_lazily():
    k = _kernel(None)
    g = cg.for_kernel(SimpleNamespace(data_class=None, voice_class_of=lambda t: "restricted"))
    assert g.speech_ok("t", "x") is True and g.dictation_ok(None) is True and g.tag("t") == ""
    k.data_class = armed()
    k.voice_class_of = lambda t: Loop.voice_class_of(k, t)
    g2 = cg.for_kernel(k)
    assert g2.speech_ok("t", "x") is False  # armée après coup : la porte la voit
    k._turn_class["t"] = "standard"
    assert g2.speech_ok("t", "x") is True


# ───────────────────────── le texte nouveau ─────────────────────────

def test_unavailable_text_has_four_languages_without_placeholder():
    assert set(UNAVAILABLE) == {"fr", "en", "de", "it"}
    for t in UNAVAILABLE.values():
        assert t.strip() and "{" not in t and "}" not in t and len(t) < 80 and t.endswith(".")
    assert len({*UNAVAILABLE.values()}) == 4


def test_unavailable_text_fingerprint_is_frozen():
    """Gelé par HPC le 22.12.2026 (json compact trié, sha256)."""
    import hashlib

    got = hashlib.sha256(json.dumps(UNAVAILABLE, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    assert got == "14cc2a3a98de86c35fc4d67c0ff4f560cd2af339bf60f26538dc5a141c7d80bd"


def test_no_internal_name_in_this_package_files():
    from pathlib import Path

    words = [w.strip().lower() for w in (Path(__file__).parents[2] / "guard-words.txt").read_text().splitlines()
             if w.strip() and not w.startswith("#")]
    for p in (Path(cg.__file__), Path(__file__)):
        body = p.read_text(encoding="utf-8").lower()
        for w in words:
            assert not re.search(rf"(?<![a-z0-9]){re.escape(w)}(?![a-z0-9])", body), (p.name, w)


# ───────────────────────── la voix de la pièce (sans fil connu) ─────────────────────────

def test_room_voice_refuses_conversation_text_when_armed_but_keeps_the_fixed_neutral_phrase():
    import datetime as dt

    from nokker.ambient.bridge import FakeBridge
    from nokker.ambient.room_audio import NEUTRAL, RoomAudio
    from tests.unit.ambient.helpers import FakeTTS, presence

    def room(g):
        tts = FakeTTS()
        ra = RoomAudio(bridge=FakeBridge(presence_value=presence({"salon": ({"us_alice"}, False)})), tts=tts,
                       scrub=lambda s: s, rooms=frozenset({"salon"}), enabled=True, class_gate=g,
                       now=lambda: dt.datetime(2026, 11, 2, 12, 0))
        return ra, tts

    ra, tts = room(gate(STD))  # aucun fil connu pour une pièce : refus sous une politique armée
    r = ra.say("salon", "Le colis est arrivé.", recipient="us_alice")
    assert (r.status, r.reason) == ("skipped", "class") and tts.said == []
    ra.set_guests(True)
    assert ra.say("salon", "Perso.", recipient="us_alice").status == "neutral" and tts.said == [NEUTRAL["fr"]]
    ra, tts = room(gate(policy=None))
    assert ra.say("salon", "Le colis est arrivé.", recipient="us_alice").status == "spoken" and tts.said == ["Le colis est arrivé."]
