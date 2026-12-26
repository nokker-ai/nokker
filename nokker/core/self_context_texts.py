"""Textes du bloc `[Environnement]` (`nokker/core/self_context.py`), vus du MODÈLE, en fr/en/de/it : une table par texte,
une entrée par langue (même mécanisme que `person_texts.py`). Les phrases françaises sont figées mot pour mot (empreintes
testées dans `tests/unit/core/test_self_context.py`). La langue est celle du tour, sinon celle du contexte, sinon `fr`.

Le bloc dit où tourne le fil (cloud, Lokkal, Lokkal lié depuis le cloud), par quel canal l'utilisateur écrit, et quelles
machines liées existent : jamais d'identifiant opaque, jamais une information inventée (une ligne inconnue est omise).
"""
from __future__ import annotations

from nokker.approvals.rule_labels import _l, current_lang, norm_lang


def pick(table: dict[str, str], lang: str | None = None) -> str:
    """Texte de `table` dans `lang` (sinon la langue du contexte, sinon `fr`)."""
    return table[norm_lang(lang) or current_lang()]


# Balises du bloc : fixes dans les quatre langues (le préfixe et la description de l'outil de session les citent).
OPEN = "[Environnement]"
CLOSE = "[/Environnement]"

# Canal : « Canal : <surface>. » ; la surface vient de `SURFACES`, jamais d'un texte libre.
CHANNEL = _l("Canal : {surface}.", "Channel: {surface}.", "Kanal: {surface}.", "Canale: {surface}.")
SURFACES: dict[str, dict[str, str]] = {
    "telegram": _l("Telegram", "Telegram", "Telegram", "Telegram"),
    "slack": _l("Slack", "Slack", "Slack", "Slack"),
    "whatsapp": _l("WhatsApp", "WhatsApp", "WhatsApp", "WhatsApp"),
    "voice": _l("conversation vocale", "voice conversation", "Sprachgespräch", "conversazione vocale"),
    "cli": _l("terminal (ligne de commande Nokker)", "terminal (Nokker command line)",
              "Terminal (Nokker-Kommandozeile)", "terminale (riga di comando di Nokker)"),
    "acp": _l("éditeur compatible ACP", "ACP-compatible editor", "ACP-kompatibler Editor", "editor compatibile ACP"),
    "vscode": _l("extension VS Code", "VS Code extension", "VS-Code-Erweiterung", "estensione VS Code"),
    "web": _l("application web", "web app", "Web-App", "app web"),
    "pwa": _l("application mobile (PWA)", "mobile app (PWA)", "mobile App (PWA)", "app mobile (PWA)"),
    "relay": _l("application Nokker (web ou mobile), par la passerelle nokker.app",
                "Nokker app (web or mobile), through the nokker.app gateway",
                "Nokker-App (Web oder mobil), über das Gateway nokker.app",
                "app Nokker (web o mobile), tramite il gateway nokker.app"),
}

# Valeurs admises de l'en-tête `X-Nokker-Surface` (liste fermée ; chacune est une clé de `SURFACES`).
HEADER_SURFACES = ("cli", "acp", "vscode", "web", "pwa")

# Endroit d'exécution : « Exécution : … ».
PLACE_CLOUD = _l("Exécution : cloud Nokker (nokker.ai), pas sur la machine de l'utilisateur. Mail et agenda se relient ici (menu du compte → Connecteurs), sans Lokkal.",
                 "Running on: Nokker cloud (nokker.ai), not on the user's machine. Mail and calendar are linked here (account menu → Connectors), no Lokkal needed.",
                 "Ausführung: Nokker-Cloud (nokker.ai), nicht auf dem Rechner der Person. Mail und Kalender werden hier verknüpft (Kontomenü → Konnektoren), ohne Lokkal.",
                 "Esecuzione: cloud Nokker (nokker.ai), non sulla macchina dell'utente. Posta e calendario si collegano qui (menu dell'account → Connettori), senza Lokkal.")
PLACE_CLOUD_FIRST_STEPS = _l(
    "Exécution : cloud Nokker (nokker.ai), pas sur la machine de l'utilisateur. Dans ce fil, mail et agenda se relient d'abord avec les boutons du panneau Premiers pas (« Relier ma boîte », « Relier mon agenda »), sans Lokkal ; le menu du compte → Connecteurs vient en second.",
    "Running on: Nokker cloud (nokker.ai), not on the user's machine. In this thread, mail and calendar are linked first with the First steps panel buttons (\"Connect my mailbox\", \"Connect my calendar\"), no Lokkal needed; the account menu → Connectors comes second.",
    "Ausführung: Nokker-Cloud (nokker.ai), nicht auf dem Rechner der Person. In diesem Thread werden Mail und Kalender zuerst mit den Schaltflächen des Panels Erste Schritte verknüpft (Postfach, Kalender), ohne Lokkal; das Kontomenü → Konnektoren kommt an zweiter Stelle.",
    "Esecuzione: cloud Nokker (nokker.ai), non sulla macchina dell'utente. In questo thread posta e calendario si collegano prima con i pulsanti del pannello Primi passi (casella, calendario), senza Lokkal; il menu dell'account → Connettori viene dopo.")
PLACE_LOCAL = _l("Exécution : Lokkal sur {name}, la machine de l'utilisateur.",
                 "Running on: Lokkal on {name}, the user's machine.",
                 "Ausführung: Lokkal auf {name}, dem Rechner der Person.",
                 "Esecuzione: Lokkal su {name}, la macchina dell'utente.")
PLACE_LOCAL_BARE = _l("Exécution : Lokkal, sur la machine de l'utilisateur.",
                      "Running on: Lokkal, on the user's machine.",
                      "Ausführung: Lokkal, auf dem Rechner der Person.",
                      "Esecuzione: Lokkal, sulla macchina dell'utente.")
PLACE_LINKED = _l("Exécution : Lokkal lié depuis le cloud, sur {name} (atteint par nokker.ai).",
                  "Running on: Lokkal linked from the cloud, on {name} (reached through nokker.ai).",
                  "Ausführung: Lokkal, aus der Cloud verknüpft, auf {name} (über nokker.ai erreicht).",
                  "Esecuzione: Lokkal collegato dal cloud, su {name} (raggiunto tramite nokker.ai).")
PLACE_LINKED_BARE = _l("Exécution : Lokkal lié depuis le cloud, sur une machine liée (atteinte par nokker.ai).",
                       "Running on: Lokkal linked from the cloud, on a linked machine (reached through nokker.ai).",
                       "Ausführung: Lokkal, aus der Cloud verknüpft, auf einem verknüpften Rechner (über nokker.ai erreicht).",
                       "Esecuzione: Lokkal collegato dal cloud, su una macchina dell'account (raggiunta tramite nokker.ai).")

# Modèle (NOUVEAU, à geler) : « Tu tournes sur <nom> » ; le second membre n'existe que si un palier « deep » est configuré. Les noms
# viennent de `model_names` (config) : nom et éditeur seulement, jamais un lieu, une carte ou un hébergeur.
MODEL_ONE = _l("Tu tournes sur {main}.", "You run on {main}.", "Du läufst auf {main}.", "Giri su {main}.")
MODEL_TWO = _l("Tu tournes sur {main} ; pour le code et les tâches lourdes : {deep}.",
               "You run on {main}; for code and heavy tasks: {deep}.",
               "Du läufst auf {main}; für Code und aufwendige Aufgaben: {deep}.",
               "Giri su {main}; per il codice e i compiti impegnativi: {deep}.")

# Machines liées au compte (cloud seulement) : noms lisibles ; une machine sans nom lisible est « une machine liée ».
MACHINES_ONE = _l("Machine liée au compte : {names}.", "Machine linked to the account: {names}.",
                  "Mit dem Konto verknüpfter Rechner: {names}.", "Macchina collegata all'account: {names}.")
MACHINES_MANY = _l("Machines liées au compte : {names}.", "Machines linked to the account: {names}.",
                   "Mit dem Konto verknüpfte Rechner: {names}.", "Macchine collegate all'account: {names}.")
# Session de code du CLOUD (bac à sable du compte) : la voix lit et cherche ; écrire et lancer des commandes passent par ses sous-agents
# (`voice_read_only`). Texte vu par le modèle : il peut nommer `delegate` (jamais à la personne).
PLACE_CODE = _l(
    "Exécution : session de code Nokker, dans un bac à sable cloud (dossier de travail : {dir}), mode {mode}.",
    "Running in: a Nokker code session, in a cloud sandbox (working folder: {dir}), mode {mode}.",
    "Ausführung: Nokker-Code-Sitzung in einer Cloud-Sandbox (Arbeitsordner: {dir}), Modus {mode}.",
    "Esecuzione: sessione di codice Nokker, in una sandbox cloud (cartella di lavoro: {dir}), modalità {mode}.")
CODE_HOW = _l(
    "Ici tu lis et tu cherches ; pour écrire un fichier ou lancer une commande, confie-le à un sous-agent (outil delegate, à charger avec "
    "tool_find si besoin) : il travaille dans ce même dossier. Tu es déjà dans la session de code : ne propose pas d'en ouvrir une autre, "
    "et « aucune machine liée » n'est pas une limite ici.",
    "Here you read and search; to write a file or run a command, hand it to a sub-agent (delegate tool, load it with tool_find if needed): "
    "it works in this same folder. You are already in the code session: do not suggest opening another one, and “no linked machine” is "
    "not a limit here.",
    "Hier liest und suchst du; um eine Datei zu schreiben oder einen Befehl auszuführen, übergib es an einen Sub-Agenten (Werkzeug delegate, "
    "bei Bedarf mit tool_find laden): er arbeitet in demselben Ordner. Du bist schon in der Code-Sitzung: schlage keine neue vor, und „kein "
    "verknüpfter Rechner“ ist hier keine Grenze.",
    "Qui leggi e cerchi; per scrivere un file o eseguire un comando, affidalo a un sotto-agente (strumento delegate, da caricare con "
    "tool_find se serve): lavora nella stessa cartella. Sei già nella sessione di codice: non proporne un'altra, e «nessuna macchina "
    "collegata» non è un limite qui.")
MACHINES_NONE = _l("Aucune machine liée à ce compte.", "No machine is linked to this account.",
                   "Mit diesem Konto ist kein Rechner verknüpft.", "Nessuna macchina collegata a questo account.")
UNNAMED_ONE = _l("une machine liée", "a linked machine", "ein verknüpfter Rechner", "una macchina collegata")
UNNAMED_MANY = _l("{n} machines liées", "{n} linked machines", "{n} verknüpfte Rechner", "{n} macchine collegate")
MORE = _l("{k} autres", "{k} more", "{k} weitere", "{k} altre")
QUOTED = _l("«{name}»", "\"{name}\"", "«{name}»", "«{name}»")
