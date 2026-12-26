"""Gel HPC du 25.12.2026 des textes de la sauvegarde avant mise à jour (install.sh --update, backup.sh).

Les 33 textes, en anglais et en français, sont posés TELS QUELS ; l'empreinte de chacun est le sha256 de
`json.dumps({"en": …, "fr": …}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))`. Source durable :
/data/pool/nokker-preuves/gels/lokkal-backup-gel-2026-12-25.json. Un texte change : nouveau gel de HPC, pas ce fichier."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2] / "deploy" / "lokkal"
INSTALL = (ROOT / "install.sh").read_text(encoding="utf-8")
BACKUP = (ROOT / "backup.sh").read_text(encoding="utf-8")

TEXTS = {
    "T_web_read_closed_kept": {"en": "web reading: closed, because the previous config.yaml had web_search_enabled turned off (to reopen: set NOKKER_WEB_READ=1 in %s, then run: docker compose -f %s up -d)", "fr": "lecture du web : fermée, car l'ancien config.yaml avait web_search_enabled éteint (pour rouvrir : mettre NOKKER_WEB_READ=1 dans %s, puis lancer : docker compose -f %s up -d)"},
    "T3_web_read_closed_engines_empty": {"en": "web reading: closed, because the previous config.yaml had an empty list of search engines (web_search_engines: []) (to reopen: set NOKKER_WEB_READ=1 in %s, then run: docker compose -f %s up -d)", "fr": "lecture du web : fermée, car l'ancien config.yaml avait une liste de moteurs de recherche vide (web_search_engines: []) (pour rouvrir : mettre NOKKER_WEB_READ=1 dans %s, puis lancer : docker compose -f %s up -d)"},
    "T2_web_read_closed_doubt": {"en": "web reading: closed, because the previous config.yaml could not be read with certainty (to reopen: set NOKKER_WEB_READ=1 in %s, then run: docker compose -f %s up -d)", "fr": "lecture du web : fermée, car l'ancien config.yaml n'a pas pu être lu avec certitude (pour rouvrir : mettre NOKKER_WEB_READ=1 dans %s, puis lancer : docker compose -f %s up -d)"},
    "S_config_closed_for_rollback": {"en": "config/config.yaml: %s set to false, so that an older version you go back to starts with it off (backup: %s)", "fr": "config/config.yaml : %s mis à false, pour qu'une version plus ancienne à laquelle vous reviendriez démarre avec ce réglage éteint (copie : %s)"},
    "1_update_backup_start": {
        "en": "backing up before the update (if the backup fails, nothing is updated)",
        "fr": "sauvegarde avant la mise à jour (si elle échoue, rien n'est mis à jour)"
    },
    "2_backup_kept": {
        "en": "backup kept: %s",
        "fr": "sauvegarde gardée : %s"
    },
    "3_go_back": {
        "en": "to go back: first sh \"%s\" --update --version %s --dir \"%s\", then sh \"%s\" restore \"%s\" --dir \"%s\"",
        "fr": "pour revenir en arrière : d'abord sh \"%s\" --update --version %s --dir \"%s\", puis sh \"%s\" restore \"%s\" --dir \"%s\""
    },
    "3b_go_back_unknown": {
        "en": "previous version unknown: keep this backup, and ask for help before going back",
        "fr": "version précédente inconnue : gardez cette sauvegarde, et demandez de l'aide avant de revenir en arrière"
    },
    "3c_go_back_not_downloadable": {
        "en": "the package of version %s could not be downloaded and checked: without it, you cannot go back on your own. Keep this backup.",
        "fr": "le paquet de la version %s n'a pas pu être téléchargé ni vérifié : sans lui, vous ne pourrez pas revenir en arrière seul. Gardez cette sauvegarde."
    },
    "3d_go_back_unsafe_path": {
        "en": "the way back cannot be shown safely for this folder or file name: keep this backup, and ask for help before going back",
        "fr": "le retour ne peut pas être affiché sans risque pour ce nom de dossier ou de fichier : gardez cette sauvegarde, et demandez de l'aide avant de revenir en arrière"
    },
    "4_backup_failed": {
        "en": "backup failed: nothing was updated (fix the cause shown above, or use --no-backup to update without a backup)",
        "fr": "la sauvegarde a échoué : rien n'a été mis à jour (corrigez la cause indiquée plus haut, ou utilisez --sans-sauvegarde pour mettre à jour sans sauvegarde)"
    },
    "5_no_backup_warn": {
        "en": "--no-backup: updating WITHOUT a backup",
        "fr": "--sans-sauvegarde : mise à jour SANS sauvegarde"
    },
    "6a_help_update": {
        "en": "--update            backs up first (if the backup fails, nothing is updated), keeps .env and the state, changes the version, restarts",
        "fr": "--update            sauvegarde d'abord (si elle échoue, rien n'est mis à jour), garde .env et l'état, change de version, relance"
    },
    "6b_help_no_backup_v2": {
        "en": "--no-backup         with --update: updates without a backup, without checking the way back and without asking (at your own risk; never the default); same as --sans-sauvegarde",
        "fr": "--sans-sauvegarde   avec --update : met à jour sans sauvegarde, sans vérifier le retour et sans confirmation (à vos risques ; jamais par défaut) ; même chose que --no-backup"
    },
    "7_disk_space": {
        "en": "not enough disk space in %s: %s MB free, about %s MB needed (nothing was backed up)",
        "fr": "pas assez de place disque dans %s : %s Mo libres, environ %s Mo nécessaires (rien n'a été sauvegardé)"
    },
    "8_backup_refused": {
        "en": "backup refused: %s is empty or cannot be read back",
        "fr": "sauvegarde refusée : %s est vide ou ne se relit pas"
    },
    "A_confirm_question": {
        "en": "Without a way back, you cannot undo this update yourself. Update anyway?",
        "fr": "Sans retour possible, vous ne pourrez pas annuler cette mise à jour seul. Mettre à jour quand même ?"
    },
    "B_no_tty_refused": {
        "en": "nothing was updated: no way back was found, and this run cannot ask for confirmation (use --no-return to update anyway)",
        "fr": "rien n'a été mis à jour : aucun retour n'a été trouvé, et cette exécution ne peut pas demander de confirmation (utilisez --sans-retour pour mettre à jour quand même)"
    },
    "C_answer_no": {
        "en": "nothing was updated (the backup is kept)",
        "fr": "rien n'a été mis à jour (la sauvegarde est gardée)"
    },
    "D_no_return_warn": {
        "en": "--no-return: updating without a way back",
        "fr": "--sans-retour : mise à jour sans retour possible"
    },
    "E_checking": {
        "en": "checking that version %s can be downloaded again (for the way back)",
        "fr": "vérification que la version %s peut être retéléchargée (pour le retour)"
    },
    "F_help_no_return": {
        "en": "--no-return         with --update: updates even if no way back to the previous version was found (never the default); same as --sans-retour",
        "fr": "--sans-retour       avec --update : met à jour même si aucun retour vers la version précédente n'a été trouvé (jamais par défaut) ; même chose que --no-return"
    },
    "U_kernel_web_external_unavailable": {
        "en": "web search through outside services: not available in this version (the setting is ignored)",
        "fr": "recherche web par des services extérieurs : pas disponible dans cette version (le réglage est ignoré)"
    },
    "V_installer_web_external_unavailable": {
        "en": "--external-web: web search through outside services is not available in this version; the update continues without it",
        "fr": "--web-externe : la recherche web par des services extérieurs n'est pas disponible dans cette version ; la mise à jour continue sans elle"
    },
    "N_model_page_not_read": {
        "en": "page not read: Lokkal could not read it itself, and the address was not sent to any other service",
        "fr": "page non lue : Lokkal n'a pas pu la lire lui-même, et l'adresse n'a été envoyée à aucun autre service"
    },
    "Q1_db_only_for_backup": {
        "en": "Lokkal is stopped: starting only its database for the backup (Lokkal itself is started after the update, with the new version)",
        "fr": "Lokkal est arrêté : seule sa base de données est démarrée pour la sauvegarde (Lokkal lui-même démarre après la mise à jour, avec la nouvelle version)"
    },
    "Q2_db_failed": {
        "en": "the database did not start. Nothing was changed and Lokkal stays stopped. Try once more; if it fails again, write to us before going further: beta@nokker.ai",
        "fr": "la base de données n'a pas démarré. Rien n'a été changé et Lokkal reste arrêté. Réessayez une fois ; si cela échoue encore, écrivez-nous avant d'aller plus loin : beta@nokker.ai"
    },
    "Q3_db_stopped_again": {
        "en": "the database is stopped again, as before",
        "fr": "la base de données est arrêtée de nouveau, comme avant"
    },
    "R_old_version_defect": {
        "en": "version %s has a known security defect: if you go back to it, stop Lokkal whenever you do not need it, and update again as soon as you can.",
        "fr": "la version %s a un défaut de sécurité connu : si vous y revenez, arrêtez Lokkal quand vous n'en avez pas besoin, et remettez-le à jour dès que possible."
    },
    "web.page_not_read_4l": {
        "de": "Seite nicht gelesen: Lokkal konnte sie nicht selbst lesen, und die Adresse wurde an keinen anderen Dienst gesendet",
        "en": "page not read: Lokkal could not read it itself, and the address was not sent to any other service",
        "fr": "page non lue : Lokkal n'a pas pu la lire lui-même, et l'adresse n'a été envoyée à aucun autre service",
        "it": "pagina non letta: Lokkal non ha potuto leggerla da solo, e l'indirizzo non è stato inviato a nessun altro servizio"
    },
    "web.read_by_external_4l": {
        "de": "Seite gelesen von {engine} (externer Dienst): die Adresse wurde ihm gesendet",
        "en": "page read by {engine} (outside service): the address was sent to it",
        "fr": "page lue par {engine} (service externe) : l'adresse lui a été envoyée",
        "it": "pagina letta da {engine} (servizio esterno): l'indirizzo gli è stato inviato"
    }
}
FINGERPRINTS = {
    "T_web_read_closed_kept": "72e286430fad1cb6e7c83567663d258bfeb9b3c551528540ab67fd95f3cb5a1a",
    "T3_web_read_closed_engines_empty": "b4c0a2695a94ab98d7b75d69a331db58501494a98e16e0b4f632bade32e255c5",
    "T2_web_read_closed_doubt": "5e0acca59601a6172d7406da9fb7455a254bff125eaad2675a1de090862b9a4f",
    "S_config_closed_for_rollback": "4f86a54ffbc44fa5e1483c005940aff32f932f37b4b005674472262e73d7ff59",
    "1_update_backup_start": "59d2678ac0fd5547227d138376a9d48297b7e5b6e6fb8f2ee0d441f368a40d31",
    "2_backup_kept": "6846eaee622ce8de4489c9fc92bd21500b537007d76cf74310d2d0093994abd4",
    "3_go_back": "d6e3035883fae5194daa0cb0cb3353fd1d034ec988bde330ee59eae498adefae",
    "3b_go_back_unknown": "277d645864e3517a90b92616b842d79eef594c0ce1a4fc9a1d227f8bdeb35499",
    "3c_go_back_not_downloadable": "5354d95819f3fa856ce57b140a1f6d6b1cc9f679ae5eb33c76ebdfc9e41bebfb",
    "3d_go_back_unsafe_path": "4f464f18fc2723924d01dfeb7a74607e6ae4327b6171a6e60b398b8d16ea4cd2",
    "4_backup_failed": "92dced5227fa8e7761a15941e6df8a298f77ee9818a6ef0118378a749c886d90",
    "5_no_backup_warn": "349044fcf3ad134d35fe7c28b60cd9beedef713dbc7f7d7c1b52f0802cc28d61",
    "6a_help_update": "313cdcffc8a4a1628f8a415b75ae7c638e6ed6e532e8c4659febd2e5b994e0ed",
    "6b_help_no_backup_v2": "b8c3799b0f67433998d172183831a4e099827f0ba1f3f192193f97c21fbc7134",
    "7_disk_space": "024c48082e74bd48b1e020a29cd1c2dcbed9424f2a9e597ceb3c08bf86546aa1",
    "8_backup_refused": "84da3c7241fa6f9876d26cb25a043303240badeb7cc49c68e574d88356f4417e",
    "A_confirm_question": "d0e1532507151d72b47fabba8f7f275f589ef5e74b8273211467202277f0d409",
    "B_no_tty_refused": "db7f79a39d6a860eb2630677e2865472ed0c618c7502475e7161e5209d163572",
    "C_answer_no": "67e513cdf601c8b29e86f9891d685ef6be85ccdbc3343199049a098327cadd05",
    "D_no_return_warn": "032acf4b3259e9c06549b8a1f0219e7345323f0e4b09706c9f5df62a2f1d6685",
    "E_checking": "40574007eaa7cb64f44f2724c7f4900612258db0d186ae447e4b507721551768",
    "F_help_no_return": "42c0545dd3eaa035e557d59c6d5d26c80680acb12faa739f4abb396116c840db",
    "N_model_page_not_read": "bcbf683f396588ed8d004b8b3618cad8eeeb5ce2ea5c52cfc37135ceceb10dc4",
    "U_kernel_web_external_unavailable": "5449d752796e55f2b96f90284b6602d0fa575a2f508bb817775bb16fa4cb89c4",
    "V_installer_web_external_unavailable": "85631067ce2acdaa84882200ab3c355a77f4230e51e92a1af06b3ab1d2102e5e",
    "Q1_db_only_for_backup": "43cd32b1f0430ae0cffc080f1a52e4bab3e4068289ff3afa2d0e3d55ca1763f8",
    "Q2_db_failed": "f4e370d907e0e0f76dea8b0aec69258b6de518ca781b0cfcf75bf4e3604f35dd",
    "Q3_db_stopped_again": "31262b9e00a1cfb5828f8ab405f385647f7f55fe8d81f034e56d3182827a3057",
    "R_old_version_defect": "c72e88929a01ff392220b6d32d19b733d4d784b4baefac83dc8bee4d32f18fca",
    "web.page_not_read_4l": "6631c6a2794f17b58cbf7c6534b7376e308dc07bb4f7cdd294f098bec42b6232",
    "web.read_by_external_4l": "ab60ba31c8469fac02b7e28b7357b46d4ca548c2fff9925423105b9d5249ad86"
}


def _fp(key: str) -> str:
    return hashlib.sha256(json.dumps(TEXTS[key], ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _catalog(src: str) -> dict[str, str]:
    block = src[src.index("# >>> fr_text"):src.index("# <<< fr_text")]
    return {m.group(1): m.group(2).replace('\\"', '"') for m in re.finditer(r"^    '(.*)'\) f=\"(.*)\";;$", block, re.M)}


CATALOG = {**_catalog(INSTALL), **_catalog(BACKUP)}


def _code(src: str) -> str:  # le script sans son catalogue : là où say, warn et die sont appelés
    return src[:src.index("# >>> fr_text")] + src[src.index("# <<< fr_text"):]


CODE = _code(INSTALL) + _code(BACKUP)
HELP = [k for k in TEXTS if k.startswith("6") or k.startswith("F_")]
MODEL = [k for k in TEXTS if k.startswith(("N_", "web."))]  # textes vus du MODÈLE (nokker/core/model_texts_tools.py), 2 ou 4 langues
PENDING: list[str] = ["U_kernel_web_external_unavailable", "V_installer_web_external_unavailable"]  # testés à part (U : noyau ; V : option en paramètre)
MESSAGES = [k for k in TEXTS if k not in HELP and k not in MODEL and k not in PENDING]


@pytest.mark.parametrize("key", sorted(TEXTS))
def test_the_frozen_text_has_the_frozen_fingerprint(key):
    assert _fp(key) == FINGERPRINTS[key]


@pytest.mark.parametrize("key", MESSAGES)
def test_the_english_message_is_used_in_the_code_and_its_french_translation_is_the_frozen_one(key):
    en, fr = TEXTS[key]["en"], TEXTS[key]["fr"]
    assert CATALOG.get(en) == fr, key
    assert re.search(r"\b(say|warn|die|msg) '" + re.escape(en) + "'", CODE), key  # appelé tel quel


@pytest.mark.parametrize("key", MESSAGES)
def test_the_catalog_holds_no_other_wording_for_the_same_english_message(key):
    en = TEXTS[key]["en"]
    assert sum(1 for k in CATALOG if k == en) == 1


def test_the_help_lines_are_in_both_helps_and_the_french_one_is_in_the_header_too():
    en_help = INSTALL[INSTALL.index("usage() {"):]
    for key in HELP:
        en, fr = TEXTS[key]["en"], TEXTS[key]["fr"]
        assert "\n  " + en + "\n" in en_help, key
        assert "\n  " + fr + "\n" in en_help, key  # aide française
        assert "\n#  " + fr + "\n" in INSTALL, key  # en-tête du fichier


def test_no_draft_wording_is_left():
    for old in ("a failed backup stops the update", "--sans-sauvegarde: updating", "use --sans-sauvegarde to update",
                "refuses to update if the backup fails", "install.sh --update NE"):
        assert old not in INSTALL + BACKUP, old


def test_every_call_site_of_a_frozen_message_uses_the_frozen_wording():
    # backup.sh appelle « sauvegarde refusée » à plusieurs endroits : aucun ne peut dire autre chose.
    ens = {v["en"] for v in TEXTS.values()}
    for m in re.finditer(r"\b(?:say|warn|die) '(backup refused[^']*|not enough disk space[^']*|backup kept[^']*|backing up[^']*)'", CODE):
        assert m.group(1) in ens, m.group(1)
    assert len(re.findall(r"die 'backup refused: %s is empty or cannot be read back'", CODE)) == 3


KEY_OF = {"web.page_not_read_4l": "web.page_not_read", "web.read_by_external_4l": "web.read_by_external"}


@pytest.mark.parametrize("key", sorted(KEY_OF))
def test_the_model_texts_in_the_code_are_the_frozen_four_language_tables(key):
    """Table du code = texte gelé dans les 4 langues, et l'empreinte RECALCULÉE depuis le code est celle de HPC."""
    from nokker.core import model_texts as mt

    table = mt.ALL_TABLES[KEY_OF[key]]
    assert {lang: table[lang] for lang in ("fr", "en", "de", "it")} == TEXTS[key]
    code_fp = hashlib.sha256(json.dumps({lang: table[lang] for lang in ("fr", "en", "de", "it")}, ensure_ascii=False, sort_keys=True,
                                        separators=(",", ":")).encode()).hexdigest()
    assert code_fp == FINGERPRINTS[key]


def test_the_external_notice_names_the_public_label_never_an_address():
    from nokker.core import model_texts as mt
    from nokker.tools.web_fence import EXTERNAL_ENGINE_LABELS

    assert set(EXTERNAL_ENGINE_LABELS.values()) == {"Exa", "Parallel", "Firecrawl", "Keenable"}
    for label in EXTERNAL_ENGINE_LABELS.values():
        assert "://" not in label and "." not in label
        for lang in ("fr", "en", "de", "it"):
            line = mt.WEB_READ_BY_EXTERNAL[lang].format(engine=label)
            assert "://" not in line and label in line


def test_the_kernel_line_for_a_requested_outside_search_is_the_frozen_one_and_is_logged(caplog, monkeypatch):
    from nokker.config import WEB_EXTERNAL_UNAVAILABLE, NokkerConfig

    assert WEB_EXTERNAL_UNAVAILABLE == TEXTS["U_kernel_web_external_unavailable"]
    monkeypatch.setenv("LANG", "fr_CH.UTF-8")
    monkeypatch.setenv("NOKKER_WEB_EXTERNAL", "1")
    with caplog.at_level("WARNING"):
        cfg = NokkerConfig(local={"state_dir": "/tmp/x"})
    assert cfg.web_external_engines is False
    assert TEXTS["U_kernel_web_external_unavailable"]["fr"] in caplog.text


def test_the_installer_line_takes_the_typed_option_as_a_parameter_in_both_languages():
    v = TEXTS["V_installer_web_external_unavailable"]
    en, fr = v["en"].replace("--external-web", "%s", 1), v["fr"].replace("--web-externe", "%s", 1)
    assert CATALOG.get(en) == fr
    assert "say '" + en + "' \"$WEBEXT\"" in CODE


def test_no_shipped_file_of_deploy_lokkal_speaks_of_a_web_services_choice_that_no_longer_exists():
    """9.48.2 : le choix « services web externes » n'existe plus. Aucun fichier LIVRÉ (installeur, config, compose, textes) n'en parle : ni commentaire
    « NOKKER_WEB_EXTERNAL » (sauf la ligne d'environnement du compose, ignorée par le noyau), ni « choice of outside web services », ni le commentaire
    écrit dans config.yaml. Les textes U (démarrage) et V (option) sont les deux seuls à nommer ces services."""
    root = Path(__file__).resolve().parents[2] / "deploy" / "lokkal"
    for f in ("install.sh", "core-config.yaml", "docker-compose.yml", "install.ps1"):
        p = root / f
        if not p.exists():
            continue
        for i, ln in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
            assert "choice of outside web services" not in ln and "services web externes" not in ln, f"{f}:{i}"
            assert "voir NOKKER_WEB_EXTERNAL" not in ln and "gardé dans .env" not in ln and "kept in .env" not in ln, f"{f}:{i}"
            if "NOKKER_WEB_EXTERNAL" in ln:
                assert f == "docker-compose.yml" and ln.lstrip().startswith("NOKKER_WEB_EXTERNAL:") and "ignoré en 9.48.2" in ln, f"{f}:{i}"
