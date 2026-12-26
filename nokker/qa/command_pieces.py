"""Une commande de shell, vue par les règles de permission : ses SOUS-COMMANDES.

Pourquoi : une règle `allow` comme `terminal(docker ps*)` ou `ssh_run(web1:docker ps*)` est un motif `fnmatch` ; `*` couvre
aussi `; rm -rf /x`, un retour à la ligne, `&&`, `|` ou `$(…)`. Une règle écrite pour UNE commande ne doit jamais autoriser une
commande COMPOSÉE dont une partie n'est pas couverte (et une règle `deny`/`ask` doit se déclencher dès qu'UNE sous-commande la
couvre). Ce module découpe la commande ; `Rule.matches` (nokker/qa/permissions.py) en tire les deux sens :

  - `allow` (scope « all ») : la commande doit être ANALYSABLE et CHAQUE sous-commande doit correspondre au motif ;
  - `deny`, `ask`, hooks (scope « any ») : la commande entière OU l'un de ses morceaux (même dans `$(…)`, accents graves,
    parenthèses) correspond.

Analysable = découpable sans deviner : guillemets équilibrés, pas de substitution (`$(`, accent grave), pas de redirection
(sauf `2>&1`, `>&2`, `>/dev/null`, `2>/dev/null`, `&>/dev/null`, `</dev/null`), pas de groupe (`(`, `)`, `{`, `}`), pas de
continuation de ligne (`\\` + fin de ligne), pas de caractère de contrôle. Tout le reste : NON analysable, donc jamais couvert
par une règle `allow` à joker (la personne reçoit une carte).
"""
from __future__ import annotations

import re

# Redirections sans effet de fichier, admises hors guillemets (le reste de `<` et `>` rend la commande non analysable).
_NEUTRAL_REDIRECT = re.compile(r"(?:\d*>&\d+|\d*>>?\s*/dev/null|&>>?\s*/dev/null|\d*<\s*/dev/null)(?![\w/.-])")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")  # sauf \t (09) \n (0a) \r (0d), traités à part
_LOOSE_SPLIT = re.compile(r"[;&|\n\r()`<>]|\$\(|\$\{")


def segments(command: str) -> list[str] | None:
    """Sous-commandes de `command` (espaces de bord retirés, vides ignorées), ou None si elle n'est pas analysable."""
    split = _split(command)
    return None if split is None else split[0]


def operators(command: str) -> list[str] | None:
    """Opérateurs qui séparent les sous-commandes, dans l'ordre (`|`, `||`, `|&`, `&&`, `&`, `;`, retour à la ligne
    noté `\n`), ou None si la commande n'est pas analysable (même règle que `segments`)."""
    split = _split(command)
    return None if split is None else split[1]


def _split(command: str) -> tuple[list[str], list[str]] | None:
    if not command or _CONTROL.search(command):
        return None
    ops: list[str] = []
    out: list[str] = []
    cur: list[str] = []
    i, n = 0, len(command)
    quote = ""  # "" | "'" | '"'

    def cut() -> None:
        seg = "".join(cur).strip()
        if seg:
            out.append(seg)
        cur.clear()

    while i < n:
        ch = command[i]
        if quote == "'":
            cur.append(ch)
            if ch == "'":
                quote = ""
            i += 1
            continue
        if quote == '"':
            if ch == "\\" and i + 1 < n:
                if command[i + 1] in "\n\r":
                    return None  # continuation de ligne
                cur.append(command[i:i + 2])
                i += 2
                continue
            if ch == "`" or command.startswith("$(", i):
                return None  # substitution dans des guillemets doubles : elle s'exécute
            cur.append(ch)
            if ch == '"':
                quote = ""
            i += 1
            continue
        # hors guillemets
        if ch == "\\":
            if i + 1 >= n or command[i + 1] in "\n\r":
                return None  # continuation de ligne ou barre finale
            cur.append(command[i:i + 2])
            i += 2
            continue
        if ch in ("'", '"'):
            quote = ch
            cur.append(ch)
            i += 1
            continue
        if ch in "\n\r;|":
            cut()
            if ch == "|" and (command.startswith("||", i)
                              or (command.startswith("|&", i) and not _NEUTRAL_REDIRECT.match(command, i + 1))):
                ops.append(command[i:i + 2])
                i += 2
                continue
            ops.append("\n" if ch in "\n\r" else ch)
            i += 1
            continue
        if ch == "&":
            m = _NEUTRAL_REDIRECT.match(command, i)
            if m:  # `&>/dev/null`
                cur.append(m.group(0))
                i = m.end()
                continue
            cut()
            if command.startswith("&&", i) and not _NEUTRAL_REDIRECT.match(command, i + 1):
                ops.append("&&")
                i += 2
                continue
            ops.append("&")
            i += 1
            continue
        if ch in "<>":
            m = _NEUTRAL_REDIRECT.match(command, i)
            if m:
                cur.append(m.group(0))
                i = m.end()
                continue
            return None  # redirection vers un fichier, entrée, here-document, substitution de processus
        if ch in "`(){}" or command.startswith("$(", i):
            return None
        cur.append(ch)
        i += 1
    if quote:
        return None  # guillemet non fermé
    cut()
    return (out, ops) if out else None


def loose_pieces(command: str) -> list[str]:
    """Morceaux grossiers (sans analyse de guillemets) : de quoi ne rien laisser passer pour un deny/ask."""
    return [p.strip() for p in _LOOSE_SPLIT.split(command) if p and p.strip()]


def collapse_blanks(text: str) -> str:
    """Espaces et tabulations répétés → un espace ; les retours à la ligne sont GARDÉS (ils séparent des commandes)."""
    return re.sub(r"[ \t]+", " ", text).strip()


__all__ = ["collapse_blanks", "loose_pieces", "operators", "segments"]
