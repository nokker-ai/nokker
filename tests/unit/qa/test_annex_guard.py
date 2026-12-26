"""Appels au modèle hors du noyau : un faux secret écrit NORMALEMENT dans ce qui entre n'arrive pas au modèle. Valeurs factices."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from nokker.qa import annex_guard
from nokker.qa.invariants import DeterministicInvariants
from nokker.qa.secrets import KnownSecrets

FAKE = "Hq4Zr8Wm2Tc6Lp9X"  # inventé pour le test
HANDLE = "[secret:FAUX]"


class Capture:
    """Faux fournisseur : garde les messages reçus, répond une chaîne vide."""

    def __init__(self):
        self.seen: list[list[dict]] = []

    def complete(self, messages, tools, **kw):
        self.seen.append(messages)
        return SimpleNamespace(message=SimpleNamespace(content=""), usage=SimpleNamespace(prompt=1, completion=1), model="m", latency_s=0.0)

    @property
    def text(self) -> str:
        return "\n".join(str(m.get("content")) for call in self.seen for m in call)


@pytest.fixture(autouse=True)
def guard():
    known = KnownSecrets()
    known.add("FAUX", FAKE)
    annex_guard.configure(DeterministicInvariants(known=known))
    yield
    annex_guard.configure(None)


def test_guard_masks_a_known_value_and_leaves_clean_messages_identical():
    msgs = [{"role": "user", "content": f"voici {FAKE} et {'-'.join(FAKE[i:i + 4] for i in range(0, 16, 4))}"}]
    out = annex_guard.scrub_messages(msgs)
    assert FAKE not in out[0]["content"] and "Hq4Z" not in out[0]["content"] and HANDLE in out[0]["content"]
    clean = [{"role": "user", "content": "rien de secret"}]
    assert annex_guard.scrub_messages(clean) == clean
    annex_guard.configure(None)
    assert annex_guard.scrub_messages(msgs) is msgs  # sans noyau : inchangé


def test_jobs_edits_never_send_a_vault_value_to_the_model():
    from nokker.jobs.source import ProviderPlanner

    cap = Capture()
    planner = ProviderPlanner(cap)
    planner.rewrite_letter(f"Madame, mon code {FAKE} est en pièce jointe.", "raccourcis")
    with pytest.raises(ValueError):
        planner.plan_cv({"profil": {"note": FAKE}}, f"ajoute {FAKE}")
    assert len(cap.seen) == 2 and FAKE not in cap.text and HANDLE in cap.text


def test_home_agent_never_sends_a_vault_value_to_the_model():
    from nokker.home.agent import HomeAgent, PlanError

    cap = Capture()
    agent = HomeAgent(small=cap, small_tier="small", grammar="off")
    with pytest.raises(PlanError):
        agent.plan(f"allume la lampe, code {FAKE}", f"salon: lampe ({FAKE})", "", "k1")
    assert cap.seen and FAKE not in cap.text and HANDLE in cap.text


def test_two_stage_speaker_never_sends_a_vault_value_to_the_model():
    from nokker.voice.two_stage import TwoStageVoice

    cap = Capture()
    voice = TwoStageVoice(cap, prompt="Tu reformules.")
    voice.reformulate("t1", f"quel est le code {FAKE} ?", f"le code est {FAKE}")
    assert cap.seen and FAKE not in cap.text and HANDLE in cap.text
