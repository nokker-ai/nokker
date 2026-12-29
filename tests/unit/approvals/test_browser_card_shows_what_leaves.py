"""La carte forte d'un geste du navigateur montre CE QUI PART : le nom complet du fichier déposé et l'hôte qui le reçoit, le code d'un script, tous les champs
d'un formulaire en UNE carte (valeur d'un mot de passe masquée)."""
from __future__ import annotations

from nokker.approvals.target import card_target

LONG = "/home/personne/documents/" + "sous-dossier/" * 20 + "releve-de-compte-complet-2026.pdf"


def test_file_upload_shows_the_whole_file_name_never_cut():
    t = card_target("browser_file_upload", {"paths": [LONG, "/tmp/autre.txt"]})
    assert LONG in t and "/tmp/autre.txt" in t


def test_scripts_show_their_whole_code():
    code = "() => {\n  document.forms[0].submit();\n  return 1;\n}" + " // x" * 80
    assert card_target("browser_evaluate", {"function": code}) == code
    assert card_target("browser_run_code", {"code": code}) == code


def test_fill_form_is_one_card_with_every_field_and_hides_a_password():
    t = card_target("browser_fill_form", {"fields": [{"name": "Nom", "value": "Jean"}, {"name": "Mot de passe", "value": "Zx9-Qv7-valeur"},
                                                      {"name": "Ville", "value": "Genève"}], "submit": True})
    assert "Nom : Jean" in t and "Ville : Genève" in t and "Zx9-Qv7-valeur" not in t and "Mot de passe" in t and "envoi du formulaire" in t


def test_a_connected_browser_without_a_known_page_says_unknown_site_and_keeps_the_whole_file_name():
    from nokker.approvals.memory import InMemoryApprovals
    from nokker.core.turn import InputCheck, ToolCall, Turn

    backend = InMemoryApprovals()
    turn = Turn(thread_id="th_sans_page", index=0, input=InputCheck(text="x"), channel="api")
    target = backend._card_target_with_host(turn, ToolCall(id="c", name="browser_file_upload", arguments={"paths": [LONG]}))
    assert LONG in target and target.endswith("→ site inconnu")  # jamais un hôte lu dans la page ou rendu par le serveur
