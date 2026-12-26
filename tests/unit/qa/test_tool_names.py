"""Aucun identifiant d'outil du registre dans le texte rendu à la personne (QA 06.12)."""
from __future__ import annotations

from nokker.qa.tool_names import tool_names_in

REGISTRY = ["ask_house", "mail_search", "web_search", "delegate", "tool_find", "recall_context"]


def test_a_reply_naming_an_internal_tool_is_detected():
    bad = "Je peux poser la question à la salle Maison via l'outil ask_house, puis chercher avec `web_search`."
    assert tool_names_in(bad, REGISTRY) == ["ask_house", "web_search"]


def test_plain_language_and_ordinary_words_are_not_flagged():
    ok = "Je peux demander aux agents de la maison, puis déléguer la recherche sur le web."
    assert tool_names_in(ok, REGISTRY) == []  # « delegate » sans _ : un mot courant, jamais signalé
    assert tool_names_in("task_ask_house_plan", REGISTRY) == []  # mot entier seulement


def test_the_prefix_forbids_naming_tools_and_asks_to_check_the_machines_first():
    from pathlib import Path

    text = (Path(__file__).resolve().parents[3] / "nokker" / "prompts" / "prefix-nokker.md").read_text(encoding="utf-8")
    assert "Ne nomme jamais un outil à la personne" in text
    assert "sans machine liée, dis-le" in text


def test_the_prefix_tells_the_web_session_to_open_a_code_session_to_write_a_file():
    from pathlib import Path

    text = (Path(__file__).resolve().parents[3] / "nokker" / "prompts" / "prefix-nokker.md").read_text(encoding="utf-8")
    assert "Pour écrire un fichier, propose d'ouvrir une session de code." in text


def test_the_prefix_says_what_the_memory_kept_without_asking_and_never_credits_a_retiens_not_said():
    from pathlib import Path

    text = (Path(__file__).resolve().parents[3] / "nokker" / "prompts" / "prefix-nokker.md").read_text(encoding="utf-8")
    assert "j'ai noté X dans ta mémoire" in text and "sans demander de confirmation" in text
    assert "ne lui attribue jamais un « retiens » qu'elle n'a pas dit" in text
    assert len(text) <= 7800  # budget du préfixe : on raccourcit ailleurs plutôt que de relever la borne


def test_the_machine_rule_of_the_prefix_does_not_forbid_delegating_inside_a_code_session():
    """Prod 06.12 : « ne délègue pas à un sous-agent à la place » + « aucune machine liée » faisaient refuser d'écrire dans la session de
    code. La règle ne vise que « sur ma machine » ; l'interdit général de déléguer est retiré."""
    from pathlib import Path

    text = (Path(__file__).resolve().parents[3] / "nokker" / "prompts" / "prefix-nokker.md").read_text(encoding="utf-8")
    assert "ne délègue pas à un sous-agent" not in text
    assert "sur ma machine" in text and "sans machine liée, dis-le" in text
    assert len(text) <= 7800
