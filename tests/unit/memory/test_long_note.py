"""`memory_note` côté nokker.ai (nokker/memory/long_note.py), « retiens » : depuis le 06.12.2026 la note de portée COMPTE
s'écrit DIRECTEMENT dans la mémoire longue du compte (aucune carte, aucune quarantaine) ; un fait devient une valeur du
profil rappelée à chaque session ; jamais dans la mémoire d'un autre compte ; citation vérifiée contre les mots de la
personne du tour ; secrets caviardés ; sous-agent, mineur et message qui n'est pas de la personne refusés. Le résultat dit
ce qui est gardé et où. Magasins en mémoire."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from nokker.core.ports import ToolContext
from nokker.core.turn import Effect
from nokker.memory import long_note as LN
from nokker.tenancy.context import tenant_scope
from tests.unit.memory.test_tenant_long_memory import A, B, TA, TB, TENANT, World

FAKE_KEY = "AKIA" + "Z7Q3VNXW" + "5LPR2K4M"  # faux identifiant, coupé en trois pour le contrôle des secrets
SAID = "Retiens que je préfère les réponses courtes et sans emoji, merci"
QUOTE = "je préfère les réponses courtes"


class Env:
    def __init__(self, allowed=None):
        self.w = World()
        self.threads = {"th_a": A, "th_b": B}
        self.tool = LN.LongNoteTool(self.w.svc, scrub=lambda t: t.replace(FAKE_KEY, "[secret]"), allowed=allowed)

    def notes(self, acc=A):
        with tenant_scope(TENANT[acc]):
            return self.w.svc.listing(acc, "user")["notes"]

    def call(self, args, *, tid="th_a", said=SAID, origin="", thread=None):
        turn = SimpleNamespace(input=SimpleNamespace(text=said, origin=origin))
        ctx = ToolContext(thread_id=thread or tid, turn_index=3, channel="web", sender=self.threads.get(tid), turn=turn)
        with tenant_scope(TENANT[self.threads[tid]]):
            return self.tool.call("memory_note", args, ctx)


def args(**kw):
    base = {"kind": "feedback", "title": "Réponses courtes", "text": "Préfère des réponses courtes, sans emoji.",
            "quote": QUOTE}
    base.update(kw)
    return base


@pytest.fixture
def env():
    return Env()


def test_spec_is_a_read_tool_without_approval_card_and_frozen_texts(env):
    (spec,) = env.tool.specs()
    assert spec.name == "memory_note" and spec.effect is Effect.READ and spec.core is False  # aucune carte d'approbation
    assert spec.description == LN.DESCRIPTION and set(spec.parameters["required"]) == {"kind", "title", "text", "quote"}
    assert all(isinstance(t, str) and t for t in LN.ALL_MODEL_TEXTS)
    assert LN.WRITTEN in LN.ALL_MODEL_TEXTS


def test_a_note_is_written_at_once_in_the_account_memory_and_the_result_says_where(env):
    r = env.call(args())
    assert not r.is_error and r.content == LN.WRITTEN.format(title="Réponses courtes")
    assert [n["title"] for n in env.notes()] == ["Réponses courtes"]
    assert env.w.recall(A, "réponses courtes sans emoji") and env.w.recall(B, "réponses courtes sans emoji") == []
    assert env.notes(B) == []
    with tenant_scope(TA):
        n = env.w.store.find(env.w.svc.actor(A), env.notes()[0]["name"], None)
    assert n.provenance == "assistant" and n.origin == LN.ORIGIN and n.scope == "user"


def test_a_fact_is_a_profile_value_recalled_even_without_a_common_word(env):
    env.call({"kind": "fact", "title": "Identité", "text": "Marc Dupraz, CTO de Alpina SA.",
              "quote": "Je suis Marc Dupraz"}, said="Je suis Marc Dupraz, CTO de Alpina SA. Retiens-le.")
    assert [r.text for r in env.w.recall(A, "qui suis-je ?") if "Alpina" in r.text]
    env.call({"kind": "fact", "title": "Identité", "text": "Marc Dupraz, CEO de Alpina SA.",
              "quote": "Je suis Marc Dupraz"}, said="Je suis Marc Dupraz, CEO de Alpina SA, retiens ça.")
    texts = [r.text for r in env.w.recall(A, "qui suis-je ?")]
    assert any("CEO" in t for t in texts) and not any("CTO" in t for t in texts)  # « passe de X à Y » : la valeur finale


def test_the_quote_must_be_the_persons_words_of_this_turn(env):
    cite = f"{LN.ERR_QUOTE} — {LN.NOT_WRITTEN}"  # B5 : le refus dit que rien n'a été noté
    for bad in ({"quote": "préfère"}, {"quote": ""}, {"quote": "des mots que personne n'a dits ici"}):
        r = env.call(args(**bad))
        assert r.is_error and r.content == cite
    assert env.call(args(), said="Autre chose sans rapport du tout").content == cite
    assert env.call(args(), origin="approval").content == cite  # suite d'une carte : pas la personne
    assert env.call(args(), thread="th_a/sa-1").content == cite  # sous-agent
    r = env.call(args(), said="  RETIENS que JE   préfère les réponses COURTES  ")  # normalisation
    assert not r.is_error
    assert len(env.notes()) == 1


def test_form_errors_use_the_lokkal_wording(env):
    assert env.call(args(kind="projet")).content == f"{LN.ERR_KIND} — {LN.NOT_WRITTEN}" and env.call(args(kind="projet")).is_error
    assert env.call(args(title="")).content == f"{LN.ERR_SIZE} — {LN.NOT_WRITTEN}"
    assert env.call(args(text="x" * 1501)).content == f"{LN.ERR_SIZE} — {LN.NOT_WRITTEN}"
    assert env.call(args(title="t" * 121)).content == f"{LN.ERR_SIZE} — {LN.NOT_WRITTEN}"
    assert env.notes() == []


def test_secrets_are_scrubbed_and_a_duplicate_is_written_once(env):
    env.call(args(text="Ma clé " + FAKE_KEY + " ne se note pas, réponses courtes."))
    (note,) = env.notes()
    assert "AKIA" not in note["text"] and "[secret]" in note["text"]
    env.call(args(text="Ma clé " + FAKE_KEY + " ne se note pas, réponses courtes."))
    assert len(env.notes()) == 1  # même note : pas de doublon


def test_unknown_tenant_or_minor_never_sees_the_tool():
    env = Env(allowed=lambda tid: tid != TB)
    assert env.tool.available_for(TA) is True and env.tool.available_for(TB) is False
    assert env.tool.available_for("tn_inconnu00000") is False
    r = env.call(args(), tid="th_b")
    assert r.is_error and r.content == "outil inconnu : memory_note"
    assert env.notes(B) == []


def test_a_storage_failure_says_nothing_was_noted(env, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("stockage en panne")

    monkeypatch.setattr(env.w.svc, "write", boom)
    r = env.call(args())
    assert r.is_error and LN.NOT_WRITTEN in r.content  # le modèle sait que rien n'est gardé


def _wire(settings):
    from nokker.api.server import configure_long_memory
    from nokker.config import NokkerConfig
    from nokker.household import http as household_http
    from nokker.learning import http as learning_http
    from nokker.memory import long_http

    household_http.configure(None)
    learning_http.configure(None)
    sources: list = []
    kernel = SimpleNamespace(tools=SimpleNamespace(tester_sources=sources, refresh=lambda: None),
                             memory=SimpleNamespace(), invariants=SimpleNamespace(scrub_output=lambda t: t))
    tenancy = SimpleNamespace(account_for_tenant=lambda tid: SimpleNamespace(account_id=A) if tid == TA else None)
    cfg = NokkerConfig(tenant_long_memory=True, tenant_long_memory_settings=settings)
    try:
        configure_long_memory(cfg, kernel, tenancy)
        return kernel, sources
    finally:
        long_http.configure(None)


def test_wiring_is_off_by_default():
    _k, sources = _wire({})
    assert sources == []  # éteint : ni outil ni texte


def test_wiring_registers_the_tool_without_the_quarantine():
    _k, sources = _wire({"note_tool": True})  # plus de memory_pending requis : la note du compte s'écrit directement
    assert [type(s).__name__ for s in sources] == ["LongNoteTool"]
    assert sources[0].available_for(TA) is True and sources[0].available_for("tn_inconnu00000") is False
    assert [s.name for s in sources[0].specs()] == ["memory_note"]


# Gel : relecture des textes du modèle, infra/lokkal-maj/soul/memory_note.tool.json, sha256 du fichier
# dbffcd16…2232e (commit 8ea9c63). `FROZEN` = empreinte des constantes de nokker/memory/long_note.py ; ne se change
# qu'avec une nouvelle relecture. T6 (preference, « déjà noté ») puis B5 (refus explicites) : regelé par la relecture des textes
# le 15.11.2026. Regelé le 06.12.2026 (écriture directe dans la mémoire du compte : DESCRIPTION et WRITTEN, plus de PENDING_RESULT).
FROZEN = "29b4f420c26cff985bab88522a3b9dfce7ce1115f21e6bd4babdccfb7c2c119f"


def test_model_visible_texts_are_frozen():
    assert LN.texts_sha256() == FROZEN


def test_minimum_quote_counts_characters_not_bytes(env):
    for short in ("préféré", "été été"):  # 7 et 6 caractères (9 et 8 octets) : refusés, même si les octets dépassent 8
        assert env.call(args(quote=short), said=f"{short} ok").content == f"{LN.ERR_QUOTE} — {LN.NOT_WRITTEN}"
    ok = env.call(args(quote="préféré!"), said="Je trouve ça préféré! vraiment")  # 8 caractères, 10 octets
    assert not ok.is_error and ok.content.startswith("noté dans ta mémoire de compte")


def test_a_written_note_keeps_its_source_thread_and_turn_for_both_kinds():
    """QA 06.12 : source_thread et source_turn restaient null sur les notes écrites par `memory_note` (provenance perdue : « d'où vient ce
    fait » et l'effacement ciblé). Une valeur (fact) comme une note libre portent le fil et le tour où la personne l'a dit."""
    env_ = Env()
    assert not env_.call(dict(args(kind="fact", title="Identité", text="Marc Dupraz, CTO de Alpina SA.", quote=QUOTE)),
                         said=SAID).is_error
    assert not env_.call(args(), said=SAID).is_error
    notes = {n["title"]: n for n in env_.notes()}
    for t in ("Identité", "Réponses courtes"):
        assert notes[t]["source_thread"] == "th_a" and notes[t]["source_turn"] == 3, (t, notes[t])
