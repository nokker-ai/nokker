"""Textes fixes de la classe de données, vus de la PERSONNE, en fr/en/de/it (patron de `person_texts.py` : tutoiement, phrases
courtes, une table par texte, une entrée par langue). Listés dans docs/DATA-CLASS.md pour le gel de la relecture des textes
(« à geler HPC ») ; empreinte testée dans tests/unit/core/test_data_class.py.

Jamais le contenu, jamais un marqueur, jamais un nom de note : seulement des CODES d'étiquette (`LABELS`)."""
from __future__ import annotations

from nokker.approvals.rule_labels import _l, current_lang, norm_lang
from nokker.core.person_texts import pick

# Message refusé AVANT l'appel : un palier restreint ne reçoit jamais une classe confidentielle. `{labels}` = étiquettes en cause.
# Gelé HPC (22.12) : « message » (jamais « tour »), « Unterhaltung » en DE, textes génériques (« ce modèle »).
REFUSED = _l(
    "Ce message touche à des données confidentielles ({labels}) : ce modèle n'y est pas autorisé. Rien n'a été envoyé. Choisis un autre modèle ou ouvre un nouveau fil.",
    'This message involves confidential data ({labels}): this model is not allowed to handle it. Nothing was sent. Choose another model or open a new thread.',
    'Diese Nachricht betrifft vertrauliche Daten ({labels}): Dieses Modell darf sie nicht verarbeiten. Es wurde nichts gesendet. Wähle ein anderes Modell oder öffne eine neue Unterhaltung.',
    'Questo messaggio riguarda dati riservati ({labels}): questo modello non è autorizzato a trattarli. Non è stato inviato nulla. Scegli un altro modello o apri una nuova conversazione.')

# Le noyau n'a pas pu calculer la classe, ou le palier ne sait pas porter l'en-tête : traité comme confidentiel, aucun appel. Gelé HPC.
UNCOMPUTED = _l(
    "Je n'ai pas pu vérifier si ce message est confidentiel : ce modèle n'est donc pas utilisé. Rien n'a été envoyé. Choisis un autre modèle ou ouvre un nouveau fil.",
    'I could not check whether this message is confidential, so this model is not used. Nothing was sent. Choose another model or open a new thread.',
    'Ich konnte nicht prüfen, ob diese Nachricht vertraulich ist, daher wird dieses Modell nicht verwendet. Es wurde nichts gesendet. Wähle ein anderes Modell oder öffne eine neue Unterhaltung.',
    'Non ho potuto verificare se questo messaggio è riservato, quindi questo modello non viene usato. Non è stato inviato nulla. Scegli un altro modello o apri una nuova conversazione.')

# Refus du Router (403 `data_class_missing` / `data_class_refused`) : aucun repli. Gelé HPC.
ROUTER_REFUSED = _l(
    "Ce modèle n'accepte pas ce type de données. Rien n'a été envoyé. Choisis un autre modèle.",
    'This model does not accept this kind of data. Nothing was sent. Choose another model.',
    'Dieses Modell akzeptiert diese Art von Daten nicht. Es wurde nichts gesendet. Wähle ein anderes Modell.',
    'Questo modello non accetta questo tipo di dati. Non è stato inviato nulla. Scegli un altro modello.')

# 413 `context_tier_unpriced` : au-delà de 272 000 jetons d'entrée. Gelé HPC (espace insécable fine U+202F dans le nombre, fr/de/it).
CONTEXT_TIER = _l(
    "Ce fil est trop long pour ce modèle (plus de 272\u202f000 jetons). Rien n'a été envoyé : ouvre un nouveau fil ou choisis un autre modèle.",
    'This thread is too long for this model (over 272,000 tokens). Nothing was sent: open a new thread or choose another model.',
    'Diese Unterhaltung ist für dieses Modell zu lang (über 272\u202f000 Token). Es wurde nichts gesendet: Öffne eine neue Unterhaltung oder wähle ein anderes Modell.',
    'Questa conversazione è troppo lunga per questo modello (oltre 272\u202f000 token). Non è stato inviato nulla: apri una nuova conversazione o scegli un altro modello.')

# 400 : le scrubber du Router a bloqué un secret dans la requête. Gelé HPC (DE « Zugangsdaten », IT « credenziali »).
SECRET_BLOCKED = _l(
    "Un secret a été détecté dans la requête : rien n'a été envoyé. Retire-le de la conversation ou choisis un autre modèle.",
    'A secret was detected in the request: nothing was sent. Remove it from the conversation or choose another model.',
    'In der Anfrage wurden Zugangsdaten erkannt: Es wurde nichts gesendet. Entferne sie aus der Unterhaltung oder wähle ein anderes Modell.',
    'Nella richiesta sono state rilevate delle credenziali: non è stato inviato nulla. Rimuovile dalla conversazione o scegli un altro modello.')

# Mots des étiquettes (`data_class.LABEL_CODES`), insérés dans `REFUSED`.
LABELS: dict[str, dict[str, str]] = {
    "note": _l("note de mémoire", "memory note", "Gedächtnisnotiz", "nota di memoria"),
    "marker": _l("sujet confidentiel", "confidential topic", "vertrauliches Thema", "argomento riservato"),
    "source": _l("source d'outil non déclarée", "undeclared tool source", "nicht deklarierte Tool-Quelle", "fonte di strumento non dichiarata"),
    "command": _l("commande sur une ressource protégée", "command on a protected resource", "Befehl auf einer geschützten Ressource", "comando su una risorsa protetta"),
    "path": _l("fichier protégé", "protected file", "geschützte Datei", "file protetto"),
    "secret": _l("secret", "secret", "Zugangsdaten", "credenziali"),
    "attachment": _l("pièce jointe", "attachment", "Anhang", "allegato"),
    "message": _l("message", "message", "Nachricht", "messaggio"),
    "summary": _l("résumé d'une conversation passée", "summary of an earlier conversation", "Zusammenfassung einer früheren Unterhaltung", "riassunto di una conversazione passata"),
    "host": _l("hôte protégé", "protected host", "geschützter Host", "host protetto"),
    "hop": _l("rebond vers un autre hôte", "hop to another host", "Sprung zu einem anderen Host", "salto verso un altro host"),
    "other": _l("origine inconnue", "unknown origin", "unbekannte Herkunft", "origine sconosciuta"),
}

# Avis visible quand le rappel a ramené des notes confidentielles, retirées du contexte d'un palier restreint (`turn.notice`, événement
# `turn.recall_filtered`). Jamais d'extrait ni de nom de note. Singulier : fr pour n <= 1, en/de/it pour n = 1.
RECALL_ONE = _l("{n} note confidentielle non utilisée", "{n} confidential note not used", "{n} vertrauliche Notiz nicht verwendet",
                "{n} nota riservata non usata")
RECALL_MANY = _l("{n} notes confidentielles non utilisées", "{n} confidential notes not used",
                 "{n} vertrauliche Notizen nicht verwendet", "{n} note riservate non usate")

TEXTS = {"RECALL_ONE": RECALL_ONE, "RECALL_MANY": RECALL_MANY, "REFUSED": REFUSED, "UNCOMPUTED": UNCOMPUTED, "ROUTER_REFUSED": ROUTER_REFUSED, "CONTEXT_TIER": CONTEXT_TIER,
         "SECRET_BLOCKED": SECRET_BLOCKED, **{f"LABELS.{k}": v for k, v in LABELS.items()}}


def labels_text(labels: tuple[str, ...] | list[str], lang: str | None = None) -> str:
    """Étiquettes en cause, dans la langue, séparées par « , » (codes inconnus : « origine inconnue »)."""
    words = [pick(LABELS.get(c, LABELS["other"]), lang) for c in labels] or [pick(LABELS["other"], lang)]
    return ", ".join(dict.fromkeys(words))


def recall_notice(n: int, lang: str | None = None) -> str:
    """Avis « {n} note(s) confidentielle(s) non utilisée(s) » ; vide pour n <= 0."""
    if n <= 0:
        return ""
    code = norm_lang(lang) or current_lang()
    one = n <= 1 if code == "fr" else n == 1
    return pick(RECALL_ONE if one else RECALL_MANY, lang).format(n=n)


def refused(labels: tuple[str, ...] | list[str], lang: str | None = None) -> str:
    return pick(REFUSED, lang).format(labels=labels_text(labels, lang))


__all__ = ["CONTEXT_TIER", "LABELS", "RECALL_MANY", "RECALL_ONE", "REFUSED", "ROUTER_REFUSED", "SECRET_BLOCKED", "TEXTS", "UNCOMPUTED",
           "labels_text", "recall_notice", "refused"]
