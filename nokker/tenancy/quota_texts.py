"""Textes du lot quota GELÉS par HPC (23.12.2026), copiés tels quels du fichier de référence ; empreintes vérifiées par
tests/unit/tenancy/test_quota_texts.py. Ne pas retoucher à la main : tout changement passe par HPC.

NOTICE_USAGE : notice 80 %, vue de la PERSONNE, une fois par fenêtre (jour, semaine), {day|week}.{mixed|solo}.{fr,en,de,it}.
NON_PERSON_SHARE : refus `limits:non_person_share`, vu d'un PROGRAMME, {fr,en,de,it}."""
from __future__ import annotations

NOTICE_USAGE: dict[str, dict[str, dict[str, str]]] = {
    "day": {
        "mixed": {
            "fr": "— Tu as utilisé {used} de tes {cap} messages du jour : {you} par toi, {programs} par des programmes, {background} par des tâches de fond. Le compteur repart à {at} (heure suisse).",
            "en": "— You have used {used} of your {cap} messages today: {you} by you, {programs} by programs, {background} by background tasks. The counter resets at {at} (Swiss time).",
            "de": "— Du hast {used} deiner {cap} Nachrichten für heute verbraucht: {you} von dir, {programs} von Programmen, {background} von Hintergrundaufgaben. Der Zähler startet um {at} (Schweizer Zeit) neu.",
            "it": "— Hai usato {used} dei tuoi {cap} messaggi di oggi: {you} da te, {programs} da programmi, {background} da attività in background. Il contatore riparte alle {at} (ora svizzera)."
        },
        "solo": {
            "fr": "— Tu as utilisé {used} de tes {cap} messages du jour, tous par toi. Le compteur repart à {at} (heure suisse).",
            "en": "— You have used {used} of your {cap} messages today, all by you. The counter resets at {at} (Swiss time).",
            "de": "— Du hast {used} deiner {cap} Nachrichten für heute verbraucht, alle von dir. Der Zähler startet um {at} (Schweizer Zeit) neu.",
            "it": "— Hai usato {used} dei tuoi {cap} messaggi di oggi, tutti da te. Il contatore riparte alle {at} (ora svizzera)."
        }
    },
    "week": {
        "mixed": {
            "fr": "— Tu as utilisé {used} de tes {cap} messages de la semaine : {you} par toi, {programs} par des programmes, {background} par des tâches de fond. Le compteur repart lundi à {at} (heure suisse).",
            "en": "— You have used {used} of your {cap} messages this week: {you} by you, {programs} by programs, {background} by background tasks. The counter resets on Monday at {at} (Swiss time).",
            "de": "— Du hast {used} deiner {cap} Nachrichten für diese Woche verbraucht: {you} von dir, {programs} von Programmen, {background} von Hintergrundaufgaben. Der Zähler startet am Montag um {at} (Schweizer Zeit) neu.",
            "it": "— Hai usato {used} dei tuoi {cap} messaggi di questa settimana: {you} da te, {programs} da programmi, {background} da attività in background. Il contatore riparte lunedì alle {at} (ora svizzera)."
        },
        "solo": {
            "fr": "— Tu as utilisé {used} de tes {cap} messages de la semaine, tous par toi. Le compteur repart lundi à {at} (heure suisse).",
            "en": "— You have used {used} of your {cap} messages this week, all by you. The counter resets on Monday at {at} (Swiss time).",
            "de": "— Du hast {used} deiner {cap} Nachrichten für diese Woche verbraucht, alle von dir. Der Zähler startet am Montag um {at} (Schweizer Zeit) neu.",
            "it": "— Hai usato {used} dei tuoi {cap} messaggi di questa settimana, tutti da te. Il contatore riparte lunedì alle {at} (ora svizzera)."
        }
    }
}

NON_PERSON_SHARE: dict[str, str] = {
    "fr": "Limite des programmes atteinte : {n} échanges automatisés par jour et par compte, pour laisser le reste à la personne. Cette limite ne s'applique qu'aux programmes, pas à la personne. Elle repart à {at} (heure suisse).",
    "en": "Program limit reached: {n} automated exchanges per day and per account, to keep the rest for the person. This limit applies only to programs, not to the person. It resets at {at} (Swiss time).",
    "de": "Programmlimit erreicht: {n} automatisierte Anfragen pro Tag und Konto, damit der Rest der Person bleibt. Dieses Limit gilt nur für Programme, nicht für die Person. Es startet um {at} (Schweizer Zeit) neu.",
    "it": "Limite dei programmi raggiunto: {n} scambi automatici al giorno per account, per lasciare il resto alla persona. Questo limite vale solo per i programmi, non per la persona. Riparte alle {at} (ora svizzera)."
}
