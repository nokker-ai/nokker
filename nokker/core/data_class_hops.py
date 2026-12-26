"""Rebonds dans une commande (docs/DATA-CLASS.md) : la commande LANCE elle-même `ssh`, `scp`, `rsync`, `sftp`, `git clone|fetch|pull|push`
vers un hôte distant, ou passe par un saut (`-J`, `ProxyJump`, `ProxyCommand`, `ssh -W`). Pur : lecture du TEXTE de la commande seulement.

`hops(command)` rend la liste des destinations vues, chacune un nom d'hôte en minuscules, ou `None` quand un rebond est détecté mais
que l'hôte n'est pas lisible (variable, substitution, joker) : l'appelant traite `None` comme confidentiel (échec fermé).

Ce que le noyau NE voit PAS : un rebond dans un alias, un script ou un binaire de l'hôte, `~/.ssh/config`, une variable d'environnement,
un `cd` précédent, un remote git NOMMÉ (`git push origin`) dont l'URL est dans la config du dépôt."""
from __future__ import annotations

import os
import re
import shlex

_SPLIT = re.compile(r"\|\||&&|[;|&\n]|\$\(|`|\(|\)")
_SHELL_C = re.compile(r"""\b(?:ba|z|da|k|)sh\s+(?:-\w+\s+)*-c\s+(['"])(.*?)\1""", re.DOTALL)
_WRAP = {"sudo", "doas", "env", "nohup", "time", "exec", "command", "xargs", "timeout", "nice", "stdbuf", "watch", "setsid",
         "ionice"}
_WRAP_ARG = {"-u", "-g", "-h", "-p", "-C", "-D", "-R", "-T", "-n", "-s", "-k"}  # options de wrapper qui prennent une valeur
_SSH_ARG = set("BbcDEeFIiJLlmOopQRSWw")
_SCP_ARG = set("PiFJlSco")
_SFTP_ARG = set("PiFJlSsobBcR")
_ASSIGN = re.compile(r"^[A-Za-z_]\w*=")
_SCP_OPERAND = re.compile(r"^(?:[^@/\s:]+@)?(\[[^\]]+\]|[^/\s:@]+):(?!:)")
_RSYNC_DOUBLE = re.compile(r"^(?:[^@/\s:]+@)?([^/\s:@]+)::")
_URL = re.compile(r"^(?:ssh|git|https?|ftp|rsync|sftp)s?://(?:[^/@]*@)?(\[[^\]]+\]|[^/:]+)", re.IGNORECASE)
_GIT_SCP = re.compile(r"^(?:[\w.-]+@)?([\w-]+(?:\.[\w-]+)+):")
_GIT_REMOTE = {"clone", "fetch", "pull", "push", "ls-remote"}
_UNREADABLE = re.compile(r"[$`{}*%\\]")


def host_of(token: str) -> str | None:
    """Hôte d'un opérande (`user@hote`, `ssh://user@hote:22/chemin`, `[::1]`) ; None si illisible (variable, joker, vide)."""
    t = token.strip().strip("'\"")
    m = _URL.match(t)
    if m:
        t = m.group(1)
    t = t.rsplit("@", 1)[-1]
    if t.startswith("["):
        t = t[1:].split("]", 1)[0]
    elif t.count(":") == 1:
        t = t.split(":", 1)[0]
    t = t.lower()
    return None if not t or _UNREADABLE.search(t) else t


def _words(segment: str) -> list[str]:
    try:
        return shlex.split(segment)
    except ValueError:
        return segment.split()


def _command(words: list[str]) -> tuple[str | None, list[str]]:
    """Premier mot de COMMANDE d'un segment (sans affectations ni wrappers `sudo`, `env`, `timeout 5`…) et ses arguments."""
    i = 0
    while i < len(words):
        w = words[i]
        if _ASSIGN.match(w):
            i += 1
            continue
        b = os.path.basename(w)
        if b in _WRAP:
            i += 1
            while i < len(words) and (words[i].startswith("-") or _ASSIGN.match(words[i]) or re.fullmatch(r"[\d.]+[smhd]?", words[i])):
                i += 2 if words[i] in _WRAP_ARG else 1
            continue
        return b, words[i + 1:]
    return None, []


def _jump(value: str) -> list[str | None]:
    return [host_of(j) for j in value.split(",") if j.strip()]


def _opt_value(args: list[str], i: int) -> tuple[str, int]:
    a = args[i]
    return (a[2:], i + 1) if len(a) > 2 else ((args[i + 1] if i + 1 < len(args) else ""), i + 2)


def _o_dest(value: str) -> list[str | None]:
    key, _, val = value.replace("=", " ", 1).partition(" ")
    key = key.strip().lower()
    if key == "proxyjump":
        return _jump(val.strip())
    if key == "proxycommand":
        return [None]
    return []


def _ssh(args: list[str]) -> list[str | None]:
    out: list[str | None] = []
    i = 0
    while i < len(args):
        a = args[i]
        if a.startswith("-") and len(a) > 1:
            if a[1] in _SSH_ARG:
                val, nxt = _opt_value(args, i)
                if a[1] == "J":
                    out += _jump(val)
                elif a[1] == "W":
                    out.append(host_of(val.rsplit(":", 1)[0]))
                elif a[1] == "o":
                    out += _o_dest(val)
                i = nxt
            else:
                i += 1
            continue
        out.append(host_of(a))  # premier opérande = destination ; la suite est la commande distante, qui peut rebondir à son tour
        out += hops(" ".join(args[i + 1:]))
        return out
    return out or [None]  # `ssh` sans destination lisible : rebond, hôte inconnu


def _operand_hosts(args: list[str], takes_arg: set[str]) -> list[str | None]:
    out: list[str | None] = []
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--":
            i += 1
            continue
        if a.startswith("-") and len(a) > 1 and not a.startswith("--"):
            if a[1] in takes_arg:
                val, nxt = _opt_value(args, i)
                if a[1] == "J":
                    out += _jump(val)
                elif a[1] == "o":
                    out += _o_dest(val)
                i = nxt
            else:
                i += 1
            continue
        if a.startswith("--"):
            i += 1
            continue
        m = _URL.match(a)
        if m:
            out.append(host_of(a))
        else:
            m = _RSYNC_DOUBLE.match(a) or _SCP_OPERAND.match(a)
            if m and not a.startswith((".", "/")):
                out.append(host_of(m.group(1)))
        i += 1
    return out


def _scp(args: list[str]) -> list[str | None]:
    return _operand_hosts(args, _SCP_ARG) or []


def _sftp(args: list[str]) -> list[str | None]:
    out = [h for h in _operand_hosts(args, _SFTP_ARG)]
    if out:
        return out
    ops = [a for a in args if not a.startswith("-")]
    return [host_of(ops[-1])] if ops else [None]


def _rsync(args: list[str]) -> list[str | None]:
    rsh = False
    rest: list[str] = []
    i = 0
    while i < len(args):
        a = args[i]
        if a == "-e" and i + 1 < len(args):
            rsh = rsh or args[i + 1].split()[:1] == ["ssh"] or "ssh" in args[i + 1].split()[:1]
            i += 2
            continue
        if a.startswith("--rsh="):
            rsh = rsh or "ssh" in a
        elif a.startswith("-e") and len(a) > 2 and not a.startswith("--"):
            rsh = rsh or a[2:].split()[0:1] == ["ssh"]
        else:
            rest.append(a)
        i += 1
    hosts = [h for h in _operand_hosts(rest, set())]
    if rsh and not hosts:
        hosts = [None]  # transport ssh annoncé, hôte non lisible
    return hosts


def _git(args: list[str]) -> list[str | None]:
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in ("-C", "-c") else 1
    if i >= len(args) or args[i] not in _GIT_REMOTE:
        return []
    out: list[str | None] = []
    for a in args[i + 1:]:
        if a.startswith("-"):
            continue
        if _URL.match(a):
            out.append(host_of(a))
        else:
            m = _GIT_SCP.match(a)
            if m:
                out.append(host_of(m.group(1)))
    return out


_TOOLS = {"ssh": _ssh, "scp": _scp, "sftp": _sftp, "rsync": _rsync, "git": _git}


def hops(command: str) -> list[str | None]:
    """Destinations de tous les rebonds vus dans `command` (voir le docstring du module)."""
    if not command or not isinstance(command, str):
        return []
    out: list[str | None] = []
    for m in _SHELL_C.finditer(command):
        out += hops(m.group(2))  # `bash -c "ssh h …"` : lu de l'intérieur
    for seg in _SPLIT.split(command):
        name, args = _command(_words(seg))
        fn = _TOOLS.get(name or "")
        if fn is not None:
            out += fn(args)
    return out


__all__ = ["hops", "host_of"]
