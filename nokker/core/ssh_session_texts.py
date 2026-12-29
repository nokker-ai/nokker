"""Textes de la session de diagnostic en lecture seule (docs/SSH-SESSION-CARD.md) : la carte vue de la PERSONNE et les
messages que lit le modèle, en fr/en/de/it (même mécanisme que `person_texts.py` : `_l` et `pick`).

Chaque entrée a les quatre langues et les MÊMES `{trous}`. Tutoiement. Aucun nom interne ; « message » et « commande »,
jamais de jargon. Le français est le texte de référence ; l'ensemble est à geler après relecture (empreintes dans
`tests/unit/tools/test_ssh_session_texts.py`).
"""
from __future__ import annotations

from nokker.approvals.rule_labels import LANGS, _l
from nokker.core.person_texts import pick

ALL: dict[str, dict[str, str]] = {}


def _t(key: str, fr: str, en: str, de: str, it: str) -> dict[str, str]:
    if key in ALL:  # pragma: no cover — erreur de programmation
        raise ValueError(f"texte déjà inscrit : {key}")
    table = _l(fr, en, de, it)
    ALL[key] = table
    return table


# Libellé de la règle de la carte (liste des règles, historique).
RULE_LABEL = _t(
    "rule_label",
    "Session de diagnostic en lecture seule",
    "Read-only diagnostic session",
    "Diagnosesitzung nur zum Lesen",
    "Sessione di diagnostica in sola lettura")

# Ce que la carte montre à la personne (champ `reason` de la carte).
CARD = _t(
    "card",
    "Session de diagnostic en lecture seule sur {hosts} pendant {minutes} minutes, {max} commandes au plus. "
    "Commandes admises : {commands}. Tout le reste demande toujours ton accord. Raison donnée : {reason}",
    "Read-only diagnostic session on {hosts} for {minutes} minutes, {max} commands at most. "
    "Allowed commands: {commands}. Everything else still needs your approval. Reason given: {reason}",
    "Diagnosesitzung nur zum Lesen auf {hosts} für {minutes} Minuten, höchstens {max} Befehle. "
    "Erlaubte Befehle: {commands}. Alles andere braucht weiterhin deine Freigabe. Angegebener Grund: {reason}",
    "Sessione di diagnostica in sola lettura su {hosts} per {minutes} minuti, al massimo {max} comandi. "
    "Comandi ammessi: {commands}. Tutto il resto richiede sempre il tuo consenso. Motivo indicato: {reason}")

# Mise en garde de la carte (texte GELÉ par HPC : clé « r. », empreinte propre dans `tests/unit/test_ssh_session_texts_frozen.py`) : la session donne accès aux
# journaux de la machine, un secret inconnu de Nokker peut s'y trouver.
CARD_LOGS = _t(
    "r.card_logs",
    "Les journaux de la machine sont lisibles dans cette session : un secret que Lokkal ne connaît pas peut s'y trouver.",
    "The machine's logs can be read in this session: a secret Lokkal does not know about may be in them.",
    "In dieser Sitzung können die Protokolle der Maschine gelesen werden: Sie können ein Geheimnis enthalten, das Lokkal nicht kennt.",
    "In questa sessione si possono leggere i log della macchina: potrebbero contenere un segreto che Lokkal non conosce.")

# Cible courte de la carte (une ligne sous le titre).
TARGET = _t(
    "target",
    "{hosts} — {minutes} min — {max} commandes au plus — admises : {commands} — raison : {reason}",
    "{hosts} — {minutes} min — {max} commands at most — allowed: {commands} — reason: {reason}",
    "{hosts} — {minutes} Min. — höchstens {max} Befehle — erlaubt: {commands} — Grund: {reason}",
    "{hosts} — {minutes} min — al massimo {max} comandi — ammessi: {commands} — motivo: {reason}")

# Ce que voit le modèle quand la fenêtre s'ouvre.
OPENED = _t(
    "opened",
    "Session de diagnostic ouverte sur {hosts} jusqu'à {until} ({max} commandes au plus). Seules les commandes admises "
    "passent sans carte : {commands}. Toute autre commande suit le chemin normal.",
    "Diagnostic session opened on {hosts} until {until} ({max} commands at most). Only the allowed commands go through "
    "without a card: {commands}. Any other command follows the normal path.",
    "Diagnosesitzung auf {hosts} bis {until} geöffnet (höchstens {max} Befehle). Nur die erlaubten Befehle laufen ohne "
    "Karte: {commands}. Jeder andere Befehl geht den normalen Weg.",
    "Sessione di diagnostica aperta su {hosts} fino alle {until} (al massimo {max} comandi). Solo i comandi ammessi "
    "passano senza scheda: {commands}. Ogni altro comando segue il percorso normale.")

CLOSED = _t(
    "closed",
    "Session de diagnostic fermée ({used} commandes exécutées). Retour aux cartes par commande.",
    "Diagnostic session closed ({used} commands run). Back to one card per command.",
    "Diagnosesitzung geschlossen ({used} Befehle ausgeführt). Zurück zu einer Karte pro Befehl.",
    "Sessione di diagnostica chiusa ({used} comandi eseguiti). Si torna a una scheda per comando.")

NOT_OPEN = _t(
    "not_open",
    "Aucune session de diagnostic n'est ouverte sur ce fil.",
    "No diagnostic session is open on this thread.",
    "In dieser Unterhaltung ist keine Diagnosesitzung offen.",
    "Nessuna sessione di diagnostica è aperta in questa conversazione.")

ALREADY_OPEN = _t(
    "already_open",
    "Une session de diagnostic est déjà ouverte sur ce fil (jusqu'à {until}) : elle ne se prolonge pas. Ferme-la, "
    "puis demande-en une nouvelle sur une carte.",
    "A diagnostic session is already open on this thread (until {until}): it cannot be extended. Close it, then "
    "ask for a new one on a card.",
    "In dieser Unterhaltung ist bereits eine Diagnosesitzung offen (bis {until}): Sie lässt sich nicht verlängern. "
    "Schließe sie und beantrage eine neue auf einer Karte.",
    "Una sessione di diagnostica è già aperta in questa conversazione (fino alle {until}): non si può prolungare. "
    "Chiudila, poi chiedine una nuova con una scheda.")

NEEDS_CARD = _t(
    "needs_card",
    "L'ouverture d'une session de diagnostic passe par une carte approuvée avec ta clé d'appareil.",
    "Opening a diagnostic session needs a card approved with your device key.",
    "Das Öffnen einer Diagnosesitzung braucht eine Karte, die du mit deinem Geräteschlüssel freigibst.",
    "L'apertura di una sessione di diagnostica richiede una scheda approvata con la chiave del tuo dispositivo.")

BAD_ARGS = _t(
    "bad_args",
    "Arguments invalides : {why}",
    "Invalid arguments: {why}",
    "Ungültige Argumente: {why}",
    "Argomenti non validi: {why}")

WINDOW_ENDED = _t(
    "window_ended",
    "La session de diagnostic n'est plus valable ({why}) : la commande n'a pas été lancée. Retour aux cartes par commande.",
    "The diagnostic session is no longer valid ({why}): the command was not run. Back to one card per command.",
    "Die Diagnosesitzung ist nicht mehr gültig ({why}): Der Befehl wurde nicht ausgeführt. Zurück zu einer Karte pro Befehl.",
    "La sessione di diagnostica non è più valida ({why}): il comando non è stato eseguito. Si torna a una scheda per comando.")

WHY_EXPIRED = _t("why_expired", "durée écoulée", "time is up", "Zeit abgelaufen", "tempo scaduto")
WHY_EXHAUSTED = _t("why_exhausted", "nombre maximal de commandes atteint", "maximum number of commands reached",
                   "Höchstzahl an Befehlen erreicht", "numero massimo di comandi raggiunto")
WHY_CLOSED = _t("why_closed", "session fermée", "session closed", "Sitzung geschlossen", "sessione chiusa")

REFUSED = _t(
    "refused",
    "Commande refusée par la session de diagnostic ({why}). Aucun contenu n'a été lu.",
    "Command refused by the diagnostic session ({why}). Nothing was read.",
    "Befehl von der Diagnosesitzung abgelehnt ({why}). Es wurde nichts gelesen.",
    "Comando rifiutato dalla sessione di diagnostica ({why}). Non è stato letto nulla.")

PATH_REFUSED = _t(
    "path_refused",
    "Chemin refusé sur l'hôte : une fois résolu (liens suivis), il sort des chemins admis ou touche un chemin interdit. "
    "Aucun contenu n'a été lu.",
    "Path refused on the host: once resolved (links followed), it falls outside the allowed paths or touches a "
    "forbidden path. Nothing was read.",
    "Pfad auf dem Host abgelehnt: Nach dem Auflösen (Links verfolgt) liegt er außerhalb der erlaubten Pfade oder "
    "berührt einen verbotenen Pfad. Es wurde nichts gelesen.",
    "Percorso rifiutato sull'host: una volta risolto (collegamenti seguiti), esce dai percorsi ammessi o tocca un "
    "percorso vietato. Non è stato letto nulla.")

TRUNCATED = _t(
    "truncated",
    "[sortie tronquée à {n} octets]",
    "[output truncated to {n} bytes]",
    "[Ausgabe auf {n} Bytes gekürzt]",
    "[output troncato a {n} byte]")

# Motifs de refus de la grammaire (code → texte, `{detail}` : le mot refusé).
REFUSALS: dict[str, dict[str, str]] = {
    "empty": _t("r.empty", "commande vide", "empty command", "leerer Befehl", "comando vuoto"),
    "too_long": _t("r.too_long", "commande trop longue", "command too long", "Befehl zu lang", "comando troppo lungo"),
    "non_ascii": _t("r.non_ascii", "caractères non ASCII refusés", "non-ASCII characters refused",
                    "Nicht-ASCII-Zeichen abgelehnt", "caratteri non ASCII rifiutati"),
    "control_char": _t("r.control_char", "retour à la ligne ou caractère de contrôle refusé",
                       "line break or control character refused", "Zeilenumbruch oder Steuerzeichen abgelehnt",
                       "a capo o carattere di controllo rifiutato"),
    "shell_syntax": _t("r.shell_syntax", "syntaxe de shell refusée ({detail}) : une seule commande simple",
                       "shell syntax refused ({detail}): one plain command only",
                       "Shell-Syntax abgelehnt ({detail}): nur ein einfacher Befehl",
                       "sintassi di shell rifiutata ({detail}): un solo comando semplice"),
    "quote": _t("r.quote", "guillemet non fermé", "unclosed quote", "nicht geschlossenes Anführungszeichen",
                "virgolette non chiuse"),
    "too_many_args": _t("r.too_many_args", "trop d'arguments ({detail})", "too many arguments ({detail})",
                        "zu viele Argumente ({detail})", "troppi argomenti ({detail})"),
    "denied_command": _t("r.denied_command", "commande non admise ({detail})", "command not allowed ({detail})",
                         "Befehl nicht erlaubt ({detail})", "comando non ammesso ({detail})"),
    "unknown_command": _t("r.unknown_command", "commande hors de la liste admise ({detail})",
                          "command outside the allowed list ({detail})", "Befehl nicht auf der Erlaubnisliste ({detail})",
                          "comando fuori dall'elenco ammesso ({detail})"),
    "bad_flag": _t("r.bad_flag", "option non admise ({detail})", "option not allowed ({detail})",
                   "Option nicht erlaubt ({detail})", "opzione non ammessa ({detail})"),
    "bad_value": _t("r.bad_value", "valeur non admise ({detail})", "value not allowed ({detail})",
                    "Wert nicht erlaubt ({detail})", "valore non ammesso ({detail})"),
    "missing_arg": _t("r.missing_arg", "argument manquant ({detail})", "missing argument ({detail})",
                      "Argument fehlt ({detail})", "argomento mancante ({detail})"),
    "bad_operand": _t("r.bad_operand", "argument non admis ({detail})", "argument not allowed ({detail})",
                      "Argument nicht erlaubt ({detail})", "argomento non ammesso ({detail})"),
    "bad_path": _t("r.bad_path", "chemin non admis ({detail}) : chemin absolu, sans « .. », « ~ », variable ni motif",
                   "path not allowed ({detail}): absolute path, no \"..\", \"~\", variable or pattern",
                   "Pfad nicht erlaubt ({detail}): absoluter Pfad, ohne \"..\", \"~\", Variable oder Muster",
                   "percorso non ammesso ({detail}): percorso assoluto, senza \"..\", \"~\", variabili o schemi"),
    "path_denied": _t("r.path_denied", "chemin interdit ({detail})", "forbidden path ({detail})",
                      "verbotener Pfad ({detail})", "percorso vietato ({detail})"),
    "path_not_allowed": _t("r.path_not_allowed", "chemin hors de la liste admise ({detail})",
                           "path outside the allowed list ({detail})", "Pfad nicht auf der Erlaubnisliste ({detail})",
                           "percorso fuori dall'elenco ammesso ({detail})"),
    "sql_refused": _t("r.sql_refused", "requête refusée ({detail}) : une seule lecture",
                      "query refused ({detail}): a single read only", "Abfrage abgelehnt ({detail}): nur eine Leseabfrage",
                      "query rifiutata ({detail}): una sola lettura"),
}


# Textes GELÉS par HPC (23.12, v2 avec second essai borné), PHRASES autonomes ajoutées APRÈS le motif de refus. `{form}` est
# une DONNÉE : commande littérale d'une table fixe du noyau (`ssh_grammar.admitted_form`), jamais traduite ni écrite par le modèle.
ADMITTED_FORM = _t(
    "r.admitted_form",
    "Forme admise : {form}. Si cette forme ne suffit vraiment pas, redemande une seule fois la même commande : une carte sera posée à la personne.",
    "Allowed form: {form}. If this form really is not enough, ask for the same command once more: a card will be shown to the person.",
    "Erlaubte Form: {form}. Wenn diese Form wirklich nicht reicht, fordere denselben Befehl ein einziges Mal erneut an: Der Person wird eine Karte vorgelegt.",
    "Forma ammessa: {form}. Se questa forma non basta davvero, richiedi una sola volta lo stesso comando: alla persona verrà mostrata una scheda.")


# Commande composée dont chaque morceau est une lecture admise (ou d'une famille connue) : voir `SshToolSource._window_refusal`.
COMPOUND_READ = _t(
    "r.compound_read",
    "Une commande par appel, sans tube : envoie chaque lecture séparément. Si tu as vraiment besoin de la commande composée, redemande-la une seule fois à l'identique : une carte sera posée à la personne.",
    "One command per call, without a pipe: send each read separately. If you really need the compound command, ask for it once more, unchanged: a card will be shown to the person.",
    "Ein Befehl pro Aufruf, ohne Pipe: Sende jeden Lesebefehl einzeln. Wenn du den zusammengesetzten Befehl wirklich brauchst, fordere ihn ein einziges Mal unverändert erneut an: Der Person wird eine Karte vorgelegt.",
    "Un comando per chiamata, senza pipe: invia ogni lettura separatamente. Se ti serve davvero il comando composto, richiedilo una sola volta identico: alla persona verrà mostrata una scheda.")


def refusal(code: str, detail: str = "") -> str:
    table = REFUSALS.get(code) or REFUSALS["bad_operand"]
    return pick(table).format(detail=detail, why=detail)


__all__ = ["ALL", "LANGS", "pick", "refusal"]
