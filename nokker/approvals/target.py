"""Cible lisible d'une carte d'approbation (champ `target` du JSON de carte, docs/CLIENT-API.md).

Le web n'affiche pas `arguments` (peut porter une valeur tapée par la personne) : on lui rend à la place ce que
l'outil va toucher — commande, chemin, URL, destinataire et sujet, entité et service. La cible est :
  * caviardée comme tout ce qui entre dans l'historique (`qa.secrets.redact`, puis AVS, puis cartes bancaires) ;
  * normalisée NFC, sans caractère de contrôle (Cc/Cf : retours à la ligne, tabulations → une espace) ;
  * d'au plus `MAX_LEN` caractères, tronquée APRÈS le caviardage sans couper une poignée `[secret:…]` en deux ;
  * absente (None) pour un outil sans extracteur ou sans valeur.
Calculée UNE fois, à la création de la carte (`BaseApprovals.request`), et stockée : jamais recalculée à la lecture.

Étendre : ajouter une entrée à `EXTRACTORS` (nom d'outil → fonction `arguments -> texte brut | None`)."""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable
from typing import Any

MAX_LEN = 200
# Titre d'une carte déposée sur nokker.ai (`local/remote_approvals.py`, `cloud/approvals.py`) : coupé à TITLE_MAX. Un titre qui ATTEINT la
# limite peut avoir été coupé : la commande n'est pas lisible en entier à distance (au doute compris).
TITLE_MAX = MAX_LEN  # UNE constante : la coupe de la cible, la limite du titre déposé et `{visible}` du texte modèle
# Limite HAUTE de l'écran local : une commande de shell plus longue est REFUSÉE D'OFFICE (règle `command:too_long`), jamais coupée en
# silence ni proposée. 8 000 caractères ≈ 5 pages de terminal ; le journal d'outils garde au moins autant (`ledger/audit.py`).
LOCAL_COMMAND_MAX = 8000
_SEP = " — "
# Cibles JAMAIS coupées ni aplaties : ce qui part est lu en entier (une suite d'actions, une commande ou un chemin sur une machine distante).
# Ce que la face d'une carte affiche d'une commande ou d'un chemin ssh avant le « … » ; au-delà, la carte ne se décide pas depuis le téléphone
# (Mini App) : seulement sur l'ordinateur, où le texte entier se lit.
FACE_MAX = 120
NEVER_CUT = ("desktop_act", "desktop_do", "ssh_session_open", "ssh_run", "ssh_copy", "mail_send", "mail_draft")
_ELLIPSIS = "…"


def _s(arguments: dict[str, Any], key: str) -> str:
    v = arguments.get(key)
    return v if isinstance(v, str) else ""


def _first(arguments: dict[str, Any], *keys: str) -> str:
    for k in keys:
        v = _s(arguments, k).strip()
        if v:
            return v
    return ""


def _join(*parts: str) -> str | None:
    kept = [p for p in parts if p.strip()]
    return _SEP.join(kept) if kept else None


def _command(a: dict[str, Any]) -> str | None:
    return _s(a, "command") or None


def _secret_env(a: dict[str, Any]) -> str | None:
    """`terminal_secret_env` : `programme args — secrets : <liaisons>` (nokker/tools/secret_env.py ; jamais une valeur)."""
    from nokker.tools.secret_env import card_text

    return card_text(a)


def _path(a: dict[str, Any]) -> str | None:
    return _s(a, "path") or None


def _urls(a: dict[str, Any]) -> str | None:
    raw = a.get("urls")
    urls = [u for u in raw if isinstance(u, str) and u.strip()] if isinstance(raw, list) else []
    if not urls:
        return _s(a, "url") or None
    return urls[0] if len(urls) == 1 else f"{urls[0]} (+{len(urls) - 1})"


def _url(a: dict[str, Any]) -> str | None:
    return _s(a, "url") or None


_SECRET_FIELD = ("password", "passwd", "pwd", "mot de passe", "passwort", "mdp", "passphrase", "secret", "token", "pin", "code")


def _browser_upload(a: dict[str, Any]) -> str | None:
    """Dépôt de fichier par le navigateur : le NOM COMPLET de chaque fichier (jamais coupé)."""
    raw = a.get("paths") if isinstance(a.get("paths"), list) else [a.get("path")]
    names = [p for p in raw if isinstance(p, str) and p.strip()]
    return "\n".join(names) or None


def _browser_code(a: dict[str, Any]) -> str | None:
    """Script joué dans la page (`browser_evaluate`, `browser_run_code`) : le CODE complet."""
    return _first(a, "function", "code", "script", "expression") or None


def _browser_form(a: dict[str, Any]) -> str | None:
    """Formulaire rempli d'un coup (`browser_fill_form`) : UNE carte qui montre TOUS les champs ; la valeur d'un champ de mot de passe n'est jamais montrée."""
    fields = a.get("fields")
    lines: list[str] = []
    for f in fields if isinstance(fields, list) else []:
        if not isinstance(f, dict):
            continue
        label = str(f.get("name") or f.get("element") or f.get("ref") or "?")
        value = str(f.get("value", ""))
        hidden = any(w in label.casefold() for w in _SECRET_FIELD) or str(f.get("type", "")).casefold() == "password"
        lines.append(f"{label} : {'••••' if hidden else value}")
    if a.get("submit") is True:
        lines.append("(envoi du formulaire)")
    return "\n".join(lines) or None


# Terminal du Bureau (docs/DESKTOP-DIRECT.md §2.3) : la carte montre la saisie ou la touche COMPLÈTE ; un avertissement
# en tête dit ce que la commande risque (il s'ajoute à la carte, qui reste due pour toute commande).
_TERMINAL_RISK = {
    "rm_recursive": "supprime des fichiers en bloc", "dd": "écrit directement sur un disque ou un fichier",
    "mkfs": "formate ou partitionne un disque", "chmod_r": "change les droits de tout un dossier",
    "pipe_sh": "télécharge puis exécute du code", "sudo": "s'exécute avec les droits d'administrateur",
    "redirect": "peut écraser un fichier", "shred": "détruit ou tronque des fichiers",
    "fork_bomb": "peut bloquer la machine", "kill_all": "arrête des programmes en bloc",
    "shutdown": "éteint ou redémarre la machine", "git_force": "peut perdre du travail dans git",
}


def _desktop_act(a: dict[str, Any]) -> str | None:
    """`desktop_act` : une cible seulement pour un TERMINAL (les autres cartes du Bureau gardent leur forme)."""
    from nokker.desktop.policy import is_terminal, terminal_risks

    if not is_terminal(a.get("app")):
        return _desktop_send(a)
    from nokker.desktop.policy import terminal_input_problem

    app = _s(a, "app")[:40]
    # Le titre d'une fenêtre est fixé par le programme (séquence OSC) : il peut mentir. La ligne et l'avertissement viennent EN
    # PREMIER, le titre en dernier, étiqueté, nettoyé (sans Cc/Cf) et borné : il ne précède ni ne ressemble jamais à l'avertissement.
    title = "".join(c for c in _s(a, "window_title") if unicodedata.category(c) not in ("Cc", "Cf")).strip()[:60]
    suffix = f" — fenêtre « {title} »" if title else ""
    where = f"Terminal ({app})"
    if terminal_input_problem(a) is not None:  # sera refusée avant tout geste : la carte ne montre PAS une commande
        return f"{where} : saisie refusée (une seule ligne, sans caractère de contrôle){suffix}"
    if a.get("action") == "press":
        return f"{where} : touche ctrl+c (interrompt la commande en cours){suffix}"
    typed = a["text"]
    risks = terminal_risks(typed)
    head = f"⚠ Commande à risque ({' ; '.join(_TERMINAL_RISK[r] for r in risks)})" if risks else ""
    return _join(head, f"{where} : {typed} ⏎{suffix}")


def _desktop_send(a: dict[str, Any]) -> str | None:
    """`desktop_act` avec `send: true` (Entrée ou texte sur plusieurs lignes) : la carte d'ENVOI montre le texte COMPLET (sauts de
    ligne en ⏎, jamais tronqué), puis l'appli, puis le titre réel de la fenêtre EN DERNIER (étiqueté, nettoyé). Les autres cartes
    du Bureau gardent leur forme."""
    from nokker.desktop.policy import is_enter_key, line_break_in

    if a.get("send") is not True or not (is_enter_key(_s(a, "keys")) or line_break_in(a.get("text"))):
        return None
    app = _s(a, "app")[:40]
    title = "".join(c for c in _s(a, "window_title") if unicodedata.category(c) not in ("Cc", "Cf")).strip()[:60]
    suffix = f" — fenêtre « {title} »" if title else ""
    text = a.get("text")
    if isinstance(text, str) and text:
        shown = text.replace("\r\n", "\n").replace("\r", "\n").replace("\u2028", "\n").replace("\u2029", "\n").replace("\u0085", "\n")
        shown = " ⏎ ".join(shown.split("\n"))
        return f"Envoi dans {app} : {shown}{' ⏎' if is_enter_key(_s(a, 'keys')) else ''}{suffix}"
    return f"Envoi dans {app} : touche {_s(a, 'keys')}{suffix}"


def _desktop_do(a: dict[str, Any]) -> str | None:
    """`desktop_do` : la suite COMPLÈTE sur la carte (jamais tronquée : un pas dangereux ne doit pas se cacher à la fin)."""
    from nokker.desktop.policy import do_steps

    steps, code = do_steps(a.get("steps"))
    if not steps:
        return None
    parts = []
    for i, s in enumerate(steps, 1):
        what = {"launch": "ouvrir", "wait": "attendre une fenêtre", "focus": "passer au premier plan"}.get(s["op"], s["op"])
        tgt = " ".join(x for x in (s.get("role"), f"« {s['name']} »" if s.get("name") else "") if x)
        val = f" ← {s['text']}" if isinstance(s.get("text"), str) else (f" {s['keys']}" if s.get("keys") else "")
        parts.append(" ".join(f"{i}. {what} {tgt}{val}".split()))
    head = f"{len(steps)} actions dans {steps[0]['app']}" + (" (refusée : un pas exige sa propre carte)" if code else "")
    return _join(head, " ; ".join(parts))


def _atelier_install(a: dict[str, Any]) -> str | None:
    """`atelier_install` : la carte d'installation d'un script planifié (docs/ATELIER.md §3) montre son nom et son objet
    (une phrase) ; les domaines, l'horaire, le budget, l'alerte sont dans `arguments.card`, posés par le noyau."""
    card = a.get("card") if isinstance(a.get("card"), dict) else {}
    return _join(_s(card, "name"), _s(card, "purpose"))


def _ssh_session(a: dict[str, Any]) -> str | None:
    """`ssh_session_open` (docs/SSH-SESSION-CARD.md) : hôtes, durée, nombre maximal de commandes, liste des commandes
    admises et raison caviardée du modèle ; jamais tronquée (la raison vient en dernier, déjà bornée)."""
    from nokker.tools.ssh_session import card_target

    return card_target(a)


def _people(a: dict[str, Any], key: str) -> list[str]:
    """Les personnes d'un champ de destinataires (`to`, `cc`, `bcc`) : séparées par virgule ou point-virgule, ou liste ; telles qu'écrites."""
    raw = a.get(key)
    items = raw if isinstance(raw, list) else [raw] if isinstance(raw, str) else []
    return [p.strip() for item in items if isinstance(item, str) for p in re.split(r"[;,]", item) if p.strip()]


def _mail_head(a: dict[str, Any]) -> str:
    """Toutes les personnes qui recevront le mail, `to` ET `cc` (et `bcc` s'il est passé : l'outil le refuse, la carte ne le cache pas), sans coupure et avec leur nombre dès qu'il y en a plus
    d'une ou qu'une copie existe ; une seule personne sans copie : son adresse seule (forme d'avant)."""
    groups = [(k, _people(a, k)) for k in ("to", "cc", "bcc")]
    everyone = list(dict.fromkeys(p.lower() for _, ps in groups for p in ps))
    if not everyone:
        return ""
    if len(everyone) == 1 and len(groups[0][1]) == 1 and not groups[1][1] and not groups[2][1]:
        return visible(groups[0][1][0])
    return f"{len(everyone)} destinataires : " + " ; ".join(f"{k}: " + ", ".join(visible(p) for p in ps) for k, ps in groups if ps)


def _mail(a: dict[str, Any]) -> str | None:
    """`mail_send` / `mail_draft` (nokker/connectors/mail.py) : tous les destinataires (`to`, `cc`) entiers, puis le sujet."""
    return _join(_mail_head(a), visible(_s(a, "subject")))


def _message(a: dict[str, Any]) -> str | None:
    """`send_message` du runtime amont : `target` = « plateforme:identifiant » (action send|react|unreact ; pas de sujet)."""
    return _s(a, "target").strip() or None


_NAMED_ESCAPES = {"\n": "\\n", "\r": "\\r", "\t": "\\t"}


def visible(text: str) -> str:
    """Le texte d'une commande ou d'un chemin DISTANT, sans rien qui puisse tromper l'œil : saut de ligne, tabulation, caractère de contrôle,
    de format (zéro-largeur, bidirectionnel RLO/LRI…), séparateur de ligne ou de paragraphe, caractère privé ou non attribué sont écrits
    `⟨\\n⟩`, `⟨\\t⟩`, `⟨U+202E⟩`. Les autres caractères (espaces comprises) restent tels quels : la carte est la saisie."""
    out = []
    for ch in text:
        cat = unicodedata.category(ch)
        if ch in _NAMED_ESCAPES:
            out.append(f"⟨{_NAMED_ESCAPES[ch]}⟩")
        elif cat in ("Cc", "Cf", "Zl", "Zp", "Co", "Cs", "Cn"):
            out.append(f"⟨U+{ord(ch):04X}⟩")
        else:
            out.append(ch)
    return "".join(out)


def has_hidden_char(text: str) -> bool:
    """Vrai si le texte porte un caractère qu'un œil ne distingue pas ou qui inverse la lecture : contrôle (hors retour à la ligne et tabulation,
    qui sont écrits et permis), format (zéro-largeur, bidirectionnel), U+2028/2029, zone privée, non attribué, et tout espace autre que
    l'espace ordinaire (insécable, fine, idéographique…) : un mot collé que le shell lit autrement. Les lettres accentuées et les
    idéogrammes ne sont pas concernés."""
    for ch in text:
        if ch in "\n\t" or ch == " ":
            continue
        cat = unicodedata.category(ch)
        if cat in ("Cc", "Cf", "Zl", "Zp", "Co", "Cs", "Cn", "Zs"):
            return True
    return False


def _ssh_run(a: dict[str, Any]) -> str | None:
    """`ssh_run` : l'HÔTE puis la commande ENTIÈRE (jamais coupée : la fin d'une commande ne doit pas se cacher), caractères trompeurs écrits."""
    command = _s(a, "command")
    if not command.strip():
        return None
    return f"{visible(_s(a, 'host').strip())} : {visible(command)}"


def _ssh_copy(a: dict[str, Any]) -> str | None:
    """`ssh_copy` : l'hôte, le chemin distant entier et, s'il y en a un, le chemin local (`→`), jamais coupés."""
    remote = _s(a, "remote_path").strip()
    if not remote:
        return None
    local = _s(a, "local_path").strip()
    return f"{visible(_s(a, 'host').strip())} : {visible(remote)}" + (f" → {visible(local)}" if local else "")


def _memory_note(a: dict[str, Any]) -> str | None:
    """`memory_note` (nokker/context/project_memory.py) : la sorte de note, sa PORTÉE quand elle vaut pour tous les projets
    (`scope: user`), et son titre ; le texte entier va dans `full_text`."""
    scope = "tous projets" if _s(a, "scope").strip().lower() == "user" else ""
    return _join(_s(a, "kind").strip(), scope, " ".join(_s(a, "title").split()))


def _memory(a: dict[str, Any]) -> str | None:
    """`memory` (oublier une note) : l'action et le nom de la note."""
    return _join(_s(a, "action").strip(), _s(a, "name").strip())


def _home(a: dict[str, Any]) -> str | None:
    domain, service, entity = _s(a, "domain").strip(), _s(a, "service").strip(), _s(a, "entity_id").strip()
    if not (service or entity):
        return None
    return _join(f"{domain}.{service}" if domain and service else (service or domain), entity)


EXTRACTORS: dict[str, Callable[[dict[str, Any]], str | None]] = {
    "terminal": _command,
    "process_start": _command,
    "terminal_secret_env": _secret_env,
    "desktop_act": _desktop_act,
    "desktop_do": _desktop_do,
    "atelier_install": _atelier_install,
    "write_file": _path,
    "patch": _path,  # mode « patch » (V4A, plusieurs fichiers) : pas de `path` → pas de cible
    "read_file": _path,
    "web_fetch": _urls,
    "browser_navigate": _url,
    "browser_file_upload": _browser_upload,
    "browser_evaluate": _browser_code,
    "browser_run_code": _browser_code,
    "browser_fill_form": _browser_form,
    "mail_send": _mail,
    "mail_draft": _mail,
    "send_message": _message,
    "memory_note": _memory_note,
    "memory": _memory,
    # send_email_reply, send_email_forward, send_telegram_message : aucun schéma connu (ni chez nous ni chez l'amont) →
    # pas d'extracteur (cible absente) tant qu'un schéma réel n'existe pas.
    "maison_action_forte": _home,
    "ssh_session_open": _ssh_session,
    "ssh_run": _ssh_run,
    "ssh_copy": _ssh_copy,
}


def _redact(text: str, known: Any = None) -> str:
    """Le caviardage de l'historique (`Invariants.check_input`) : coffre de valeurs connues (`known`), secrets, puis AVS,
    puis numéros de carte."""
    from nokker.payments.cardmask import mask_card_text
    from nokker.qa.secrets import redact
    from nokker.redact.avs import mask_avs

    text = redact(text, known).text
    text = mask_avs(text)[0]
    return mask_card_text(text)


def _clean(text: str) -> str:
    """NFC ; \\n \\r \\t (et autres espaces) → une espace ; le reste de Cc/Cf éliminé ; espaces réduites."""
    text = unicodedata.normalize("NFC", text)
    out = []
    for ch in text:
        if ch.isspace():
            out.append(" ")
        elif unicodedata.category(ch) in ("Cc", "Cf"):
            continue
        else:
            out.append(ch)
    return unicodedata.normalize("NFC", " ".join("".join(out).split()))


def _truncate(text: str, limit: int = MAX_LEN) -> str:
    if len(text) <= limit:
        return text
    from nokker.qa.secrets import HANDLE_RE

    cut = limit - len(_ELLIPSIS)
    for m in HANDLE_RE.finditer(text):
        if m.start() < cut < m.end():  # la coupe tombe dans une poignée : on s'arrête avant elle
            cut = m.start()
            break
    return text[:cut].rstrip() + _ELLIPSIS


_REGISTERED_KNOWN: Any = None


def register_known(known: Any) -> None:
    """Le coffre de valeurs connues des cartes (celui de `BaseApprovals.known`, posé au câblage) : la lecture d'une carte (`full_text`)
    caviarde avec LE MÊME coffre que sa création (`card_target`). `None` : motifs seulement."""
    global _REGISTERED_KNOWN
    _REGISTERED_KNOWN = known


def full_text(tool_name: str, arguments: Any, known: Any = None) -> tuple[str, int] | None:
    """Texte COMPLET d'une carte pour l'écran LOCAL : (texte caviardé, longueur d'origine), ou None (outil sans texte montré).
    Caviardé par EXACTEMENT la même fonction que `target` (`_redact` : coffre de valeurs connues, secrets, AVS, cartes bancaires), sans
    aplatir les sauts de ligne ni couper : terminal / process_start : la commande ; write_file : le chemin puis le contenu ; patch : le
    chemin puis le diff (mode patch) ou l'ancien et le nouveau texte (mode replace). Jamais déposé sur nokker.ai (le dépôt porte le titre)."""
    if not isinstance(arguments, dict) or tool_name not in SHOWN_TEXT_FIELDS:
        return None

    def s(key: str) -> str:
        v = arguments.get(key)
        return v if isinstance(v, str) else ""

    if tool_name in ("terminal", "process_start"):
        raw = s("command")
    elif tool_name == "write_file":
        raw = "\n".join(x for x in (s("path"), s("content")) if x)
    elif tool_name == "memory_note":
        raw = "\n".join(x for x in (s("title"), s("text"), s("quote")) if x)
    elif tool_name in ("mail_send", "mail_draft"):
        raw = "\n".join(x for x in (_mail_head(arguments), visible(s("subject")), s("body")) if x)
    elif tool_name == "ssh_run":
        raw = "\n".join(x for x in (visible(s("host").strip()), visible(s("command"))) if x) if s("command").strip() else ""
    elif tool_name == "ssh_copy":
        raw = "\n".join(x for x in (visible(s("host").strip()), visible(s("remote_path").strip()),
                                    "→ " + visible(s("local_path").strip()) if s("local_path").strip() else "") if x) if s("remote_path").strip() else ""
    else:  # patch
        body = s("patch") or "\n".join(x for x in (s("old_string"), s("new_string")) if x)
        raw = "\n".join(x for x in (s("path"), body) if x)
    if not raw:
        return None
    try:
        return _redact(raw, known if known is not None else _REGISTERED_KNOWN), len(raw)
    except Exception:  # noqa: BLE001 — jamais d'échec d'affichage d'une carte
        return None


def title_reaches_limit(title: str) -> bool:
    """UNE seule mesure, appelée au dépôt, au refus (texte du modèle) et par nokker.ai : le titre DÉPOSÉ (déjà caviardé et coupé) atteint-il
    la limite ? Jamais une 2e mesure sur la commande brute : le caviardage change la longueur."""
    return len(title) >= TITLE_MAX


# Ce que l'écran local montre sous la carte, par outil : la commande (terminal) ou le contenu écrit (`write_file`, `patch`). Même plafond.
SHOWN_TEXT_FIELDS: dict[str, tuple[str, ...]] = {"terminal": ("command",), "process_start": ("command",),
                                                 "write_file": ("content",), "patch": ("patch", "new_string"),
                                                 "memory_note": ("text", "quote"),
                                                 "ssh_run": ("command",), "ssh_copy": ("remote_path", "local_path"),
                                                 "mail_send": ("body",), "mail_draft": ("body",)}


def command_too_long(tool_name: str, arguments: Any) -> bool:
    """Commande de shell, ou contenu écrit par `write_file`/`patch`, au-delà de `LOCAL_COMMAND_MAX` (mesuré brut) : refus d'office, pas de
    carte. Ce que l'écran ne peut pas montrer en entier n'est jamais proposé."""
    if not isinstance(arguments, dict):
        return False
    return any(isinstance(arguments.get(f), str) and len(arguments[f]) > LOCAL_COMMAND_MAX for f in SHOWN_TEXT_FIELDS.get(tool_name, ()))


def decide_on_computer(tool_name: str, arguments: Any) -> bool:
    """Carte ssh dont la cible, ou mail dont la liste de destinataires, dépasse ce que la face affiche : pas d'accord depuis la Mini App,
    seulement sur l'ordinateur (refuser reste possible)."""
    if tool_name == "mail_send" and isinstance(arguments, dict):  # la liste des personnes qui reçoivent ne tient pas dans la face
        return len(_mail_head(arguments)) > FACE_MAX
    if tool_name not in ("ssh_run", "ssh_copy"):
        return False
    stats = target_stats(tool_name, arguments)
    return stats is not None and stats[0] > FACE_MAX


def target_stats(tool_name: str, arguments: Any) -> tuple[int, bool] | None:
    """(longueur d'origine, coupée ?) de la cible d'une carte, DÉRIVÉES des arguments à la lecture (rien de stocké : pas de migration).
    La longueur est celle du texte nettoyé et caviardé par motifs (le coffre de valeurs connues ne change pas la longueur à l'unité près
    pour ce chiffre). None : outil sans cible. Les outils à cible jamais tronquée rendent (n, False)."""
    fn = EXTRACTORS.get(tool_name)
    if fn is None or not isinstance(arguments, dict):
        return None
    try:
        raw = fn(arguments)
        if not raw:
            return None
        if tool_name in NEVER_CUT:
            return len(_redact(raw, None)), False
        n = len(_clean(_redact(raw, None)))
        return n, (n > MAX_LEN and tool_name != "terminal_secret_env")
    except Exception:  # noqa: BLE001
        return None


def redact_arguments(arguments: Any, known: Any = None, depth: int = 0) -> Any:
    """Copie des arguments d'un appel pour ce que l'API RENDEL : chaque texte passe par le même caviardage que la cible de la carte (coffre, secrets, AVS,
    cartes bancaires) et la valeur d'un champ de mot de passe est masquée. Le stockage garde les vraies valeurs (l'exécution après accord les tape)."""
    known = known if known is not None else _REGISTERED_KNOWN
    if depth > 8:
        return "…"
    if isinstance(arguments, str):
        return _redact(arguments, known)
    if isinstance(arguments, list):
        return [redact_arguments(x, known, depth + 1) for x in arguments]
    if isinstance(arguments, dict):
        label = " ".join(str(arguments.get(k) or "") for k in ("name", "element", "label", "field", "type")).casefold()
        hidden = any(w in label for w in _SECRET_FIELD)
        out: dict[str, Any] = {}
        for k, v in arguments.items():
            if hidden and k in ("value", "text") and isinstance(v, str):
                out[k] = "••••"
            else:
                out[k] = redact_arguments(v, known, depth + 1)
        return out
    return arguments


def card_target(tool_name: str, arguments: Any, known: Any = None) -> str | None:
    """Cible à figer sur la carte, ou None (outil inconnu, arguments sans cible, extracteur en échec). `known` : le coffre
    de valeurs connues (`KnownSecrets`) : une valeur du coffre est masquée même sans motif reconnaissable."""
    fn = EXTRACTORS.get(tool_name)
    if fn is None or not isinstance(arguments, dict):
        return None
    try:
        raw = fn(arguments)
        if not raw:
            return None
        if tool_name in ("browser_file_upload", "browser_evaluate", "browser_run_code", "browser_fill_form"):  # jamais coupée : ce qui part est lu en entier
            return _redact(raw, known) or None
        if tool_name in NEVER_CUT:  # terminal, suite, ssh : jamais tronquée (la fin d'une commande longue ne doit pas se cacher)
            return _redact(raw, known) or None  # ni _clean (il réduit les espaces) ni troncature : la carte = la saisie
        if tool_name == "terminal_secret_env":  # jamais tronquée : les liaisons et la fin des arguments restent à l'écran
            return _clean(_redact(raw, known)) or None
        out = _truncate(_clean(_redact(raw, known)))
    except Exception:  # noqa: BLE001 — jamais d'échec de création de carte pour un champ d'affichage
        return None
    return out or None


__all__ = ["EXTRACTORS", "has_hidden_char", "FACE_MAX", "decide_on_computer", "NEVER_CUT", "visible", "redact_arguments", "LOCAL_COMMAND_MAX", "MAX_LEN", "TITLE_MAX", "card_target", "command_too_long", "full_text", "register_known", "target_stats",
           "title_reaches_limit"]
