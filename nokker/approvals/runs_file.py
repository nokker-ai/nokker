"""Une commande de shell qui LANCE un fichier (script, binaire, Makefile) : la carte le dit en clair, sans rien calculer d'autre.

Pourquoi : « écrire un script dans un fichier, puis le lancer par une commande courte » cache tout le contenu derrière une carte
de quelques caractères. Tant que le contenu du fichier n'est pas suivi (lot `written_files`), la carte porte
`runs_file: [{path, content: "unknown"}]` : « lance ce fichier, contenu non affiché ici ». Dérivé des arguments à la LECTURE (rien de
stocké). Analyse par `qa/command_pieces` : chaque sous-commande d'une commande composée ; une commande non analysable est découpée
grossièrement. Un faux positif est acceptable, un oubli non."""
from __future__ import annotations

import posixpath
import re
import shlex
from typing import Any

from nokker.qa import command_pieces as cp

SHELL_TOOLS = ("terminal", "process_start")
UNKNOWN = "unknown"
STDIN = "(entrée standard)"
# Interpréteurs : le premier argument qui n'est pas une option est le fichier lancé (`-c`/`-e` : code en ligne, visible dans la commande).
_INTERPRETERS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "fish", "csh", "tcsh", "python", "python2", "python3", "node", "nodejs",
                           "deno", "bun", "perl", "ruby", "php", "lua", "Rscript", "pwsh", "powershell", "tclsh", "awk", "gawk"})
_SOURCE = frozenset({"source", "."})
_MAKE = frozenset({"make", "gmake"})
_WRAPPERS = frozenset({"sudo", "exec", "time", "nohup", "env", "nice", "ionice", "command", "builtin", "stdbuf", "timeout", "setsid",
                       "xargs", "doas", "chroot", "strace", "ltrace"})
_SYSTEM_DIRS = ("/bin/", "/sbin/", "/usr/bin/", "/usr/sbin/", "/usr/local/bin/", "/usr/local/sbin/", "/opt/homebrew/bin/")
_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_INTERP_VERSION = re.compile(r"^(python|node|ruby|perl|php|lua)[0-9.]+$")


def _words(piece: str) -> list[str]:
    try:
        return shlex.split(piece, posix=True)
    except ValueError:
        return piece.split()


def _pieces(command: str) -> list[str]:
    segs = cp.segments(command)
    return segs if segs is not None else cp.loose_pieces(command)


_VALUE_OPTS = frozenset({"-u", "-g", "-C", "-h", "-p", "-U", "-D", "-R", "-T", "-r", "-t", "-c", "-k", "-s", "-n", "-i", "-I", "-P", "-L"})


def _lead(words: list[str]) -> list[str]:
    """Retire les affectations d'environnement et les enveloppes (`sudo -u x`, `nohup`, `env`, `timeout 5`…) en tête."""
    i = 0
    wrapped = False
    while i < len(words):
        w = words[i]
        if _ASSIGN.match(w) or posixpath.basename(w) in _WRAPPERS:
            wrapped = wrapped or not _ASSIGN.match(w)
            i += 1
        elif wrapped and w.startswith("-"):
            i += 2 if w in _VALUE_OPTS else 1  # `sudo -u bob` : l'option ET sa valeur
        elif wrapped and re.match(r"^[0-9.]+[smhd]?$", w):
            i += 1  # `timeout 5 …`
        else:
            break
    return words[i:]


def _file_arg(args: list[str]) -> str | None:
    """Fichier lancé par un interpréteur : le 1er argument qui n'est pas une option ; `-m mod` : le module ; sans fichier ni code en ligne
    (`… | sh`, `sh -s`) : l'entrée standard, dont le contenu n'est pas affiché non plus ; `-c`/`-e` : code en ligne, déjà visible."""
    for i, a in enumerate(args):
        if a in ("-c", "-e", "-E", "--eval", "--command", "-p", "--print") or (a.startswith("-c") and len(a) > 2 and not a.startswith("--")):
            return None
        if a == "-m":
            return f"module:{args[i + 1]}" if i + 1 < len(args) else None
        if a.startswith("-") and a != "-":
            continue
        return a
    return STDIN


# Contenu d'un fichier injecté comme code : `bash -c "$(cat f)"`, `eval "$(cat f)"`, `python3 -c "`cat f`"`, `sh <(cat f)`, `sh < f`.
_CAT_SUBST = re.compile(r"""(?:\$\(|`|<\()\s*(?:cat\s+(?:-[A-Za-z]+\s+)?|<\s*)(["']?)([^\s)`"'|;&<>]+)\1""")
_SH_STDIN = re.compile(r"""(?:^|[\s;&|(])(?:\S*/)?(?:sh|bash|zsh|dash|ksh|python[0-9.]*|node|perl|ruby)\b[^;&|\n]*?<\s*(?!\()(["']?)([^\s)`"'|;&<>]+)\1""")


def _injected(command: str) -> list[str]:
    out = [m.group(2) for m in _CAT_SUBST.finditer(command)]
    out += [m.group(2) for m in _SH_STDIN.finditer(command)]
    return out


def runs_files(command: str) -> list[str]:
    """Chemins des fichiers que `command` lance (dans l'ordre, sans doublon) ; [] si aucun."""
    out: list[str] = []
    injected = _injected(command or "")
    for p in injected:
        if p not in out:
            out.append(p)
    for piece in _pieces(command or ""):
        words = _lead(_words(piece))
        if not words:
            continue
        head, args = words[0], words[1:]
        base = posixpath.basename(head)
        path: str | None = None
        if head in _SOURCE:
            path = args[0] if args else None
        elif base in _MAKE:
            path = next((args[i + 1] for i, a in enumerate(args[:-1]) if a in ("-f", "--file", "--makefile")), "Makefile")
        elif base in _INTERPRETERS or _INTERP_VERSION.match(base):
            path = _file_arg(args)
        elif "/" in head and not head.startswith(_SYSTEM_DIRS):  # `./run`, `/srv/x/deploy`, `~/bin/x`, `../x`
            path = head
        if path == STDIN and injected:
            continue  # l'entrée standard est ce fichier, déjà nommé
        if path and path not in out:
            out.append(path)
    return out


_MID = "…"
PATH_SHOWN = 80  # le chemin montré dans le libellé : au plus (le nom du fichier n'est JAMAIS coupé, même s'il dépasse)


def shown_path(path: str, limit: int = PATH_SHOWN) -> str:
    """Chemin pour un libellé vu de la personne : sans caractère de contrôle ni séquence de terminal (ESC…), tronqué AU MILIEU (le début
    du dossier et le nom du fichier en entier), puis échappé pour HTML. Le chemin d'origine reste dans `path` du champ."""
    import html
    import unicodedata

    clean = re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b.", "", path)
    clean = "".join(" " if ch.isspace() else ch for ch in clean if ch.isspace() or unicodedata.category(ch) not in ("Cc", "Cf"))
    if len(clean) > limit:
        base = posixpath.basename(clean.rstrip("/")) or clean
        head = clean[: max(0, clean.rindex(base))] if base in clean else ""
        room = max(0, limit - len(base) - len(_MID) - 1)
        clean = (head[:room] + _MID + "/" + base) if head else base
    return html.escape(clean, quote=True)


def runs_file_field(tool_name: str, arguments: Any) -> list[dict[str, str]]:
    """Valeur du champ `runs_file` d'une carte : `[{path, content: "unknown", label}]`, vide si la commande ne lance aucun fichier.
    `label` : texte gelé par HPC dans la langue de la requête, `{path}` échappé et tronqué (`shown_path`)."""
    from nokker.core import person_texts as ptx

    if tool_name not in SHELL_TOOLS or not isinstance(arguments, dict) or not isinstance(arguments.get("command"), str):
        return []
    try:
        return [{"path": p, "content": UNKNOWN, "label": ptx.pick(ptx.RUNS_FILE_UNSHOWN).format(path=shown_path(p))}
                for p in runs_files(arguments["command"])]
    except Exception:  # noqa: BLE001 — un champ d'affichage ne casse jamais la lecture d'une carte
        return []


__all__ = ["PATH_SHOWN", "STDIN", "UNKNOWN", "runs_file_field", "runs_files", "shown_path"]
