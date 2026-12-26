"""La liste fermée des LECTURES sans carte du terminal est FIGÉE : nombre de programmes et empreinte de tout ce qui la
compose (`READ_TABLE` : programmes, sous-commandes, options, contrôles de valeur et listes fermées qu'ils testent ;
`NEVER_READ`, `_SHELL_STATE`, `df` distant, clés de config git refusées, listes de `read_deny`). Toute entrée ajoutée ou
retirée fait échouer le test : relire chaque ajout (peut-il afficher des arguments, des variables d'environnement ou des
contenus de fichiers ? lit-il un chemin passé en option ? exécute-t-il un programme ?) puis mettre à jour NOMBRE,
RÉSUMÉ et EMPREINTE à la main. Plus une liste générique de formes qui restent des CARTES en local et en distant."""
from __future__ import annotations

import dataclasses
import hashlib
import json
from collections.abc import Callable, Mapping
from typing import Any

import pytest

from nokker.qa import effect_grammar as eg
from nokker.tools import read_deny, terminal_read

# Listes fermées de module que des contrôles de valeur ou des programmes particuliers consultent.
_CLOSED = {
    "effect_grammar": ["NEVER_READ", "_BIN_DIRS", "_PS_COLUMNS", "_PS_FLAGS", "_PS_VALUED", "_FIND_FLAGS", "_FIND_VALUED",
                       "_IP_GLOBAL", "_IP_OBJECTS", "_IP_VERBS", "_IP_GET", "_IP_WRITE_WORDS", "_SQLITE_FLAGS",
                       "_SQLITE_VALUED", "_SQL_FIRST", "_SQL_FORBIDDEN", "_NAME_CHARS", "_UNIT_CHARS", "MAX_LOG_LINES",
                       "MAX_LOG_UNITS", "_JOURNALCTL_SPEC"],
    "terminal_read": ["_SHELL_STATE", "_CONTENT", "_NAMES", "_RECURSIVE_NAMES", "_PATH_OPTIONS", "_GREP_RECURSIVE",
                      "_GIT_NO_CONTENT", "_GIT_LOG_CONTENT", "_GIT_DIFF_SUMMARY", "_DF_REMOTE", "_DF_COLUMNS",
                      "_REMOTE_DF_DENY", "_GIT_RISKY_SECTIONS", "_GIT_RISKY_KEYS", "_GIT_CONF", "_GIT_EXEC_CONFIG",
                      "_GIT_SHOW_SUMMARY", "READ_PATH", "_CHAIN", "_ALLOWED_OPS"],
    "read_deny": ["ENV_EXCEPTIONS", "_ENV", "_NAMED_ENV", "_SSH_KEYS", "KEY_DIRS", "KEY_FILES", "EXTENSIONS",
                  "CONFIG_DIRS", "KEY_PATHS", "SPECIAL_PREFIXES", "_NPM_NAMES", "MAX_CONTENT_BYTES", "MAX_NAMED_BYTES"],
}
_MODULES = {"effect_grammar": eg, "terminal_read": terminal_read, "read_deny": read_deny}


def _fn(f: Callable[..., Any]) -> Any:
    """Une fonction de contrôle : son nom qualifié et, pour une fermeture (`_enum`), les valeurs qu'elle admet."""
    name = f"{getattr(f, '__module__', '?')}.{getattr(f, '__qualname__', repr(f))}"
    cells = [c.cell_contents for c in (getattr(f, "__closure__", None) or ())]
    closed = [sorted(c) for c in cells if isinstance(c, (frozenset, set))]
    return [name, closed] if closed else name


def _val(v: Any) -> Any:
    if isinstance(v, eg.Spec):
        out = {}
        for f in dataclasses.fields(v):
            x = getattr(v, f.name)
            out[f.name] = _val(x)
        return out
    if isinstance(v, eg.Multi):
        return {"pre": _val(v.pre), "subs": {k: _val(s) for k, s in sorted(v.subs.items())}}
    if isinstance(v, Mapping):
        return {str(k): _val(x) for k, x in sorted(v.items(), key=lambda kv: str(kv[0]))}
    if isinstance(v, (frozenset, set)):
        return sorted(_val(x) if not isinstance(x, str) else x for x in v)
    if isinstance(v, (list, tuple)):
        return [_val(x) for x in v]
    if callable(v):
        return _fn(v)
    return v


def snapshot(table: Mapping[str, Any] | None = None) -> dict[str, Any]:
    tbl = eg.READ_TABLE if table is None else table
    return {"table": {k: _val(e) for k, e in sorted(tbl.items())},
            "closed": {m: {n: _val(getattr(_MODULES[m], n)) for n in names} for m, names in _CLOSED.items()}}


def fingerprint(table: Mapping[str, Any] | None = None) -> str:
    raw = json.dumps(snapshot(table), ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode()).hexdigest()


def summary(table: Mapping[str, Any] | None = None) -> dict[str, int]:
    """Lisible : programme (ou « programme sous-commande ») → nombre d'options admises (-1 : programme particulier)."""
    tbl = eg.READ_TABLE if table is None else table
    out: dict[str, int] = {}
    for k, e in sorted(tbl.items()):
        if isinstance(e, eg.Spec):
            out[k] = len(e.flags) + len(e.valued) + len(e.optval)
        elif isinstance(e, eg.Multi):
            out[k] = len(e.pre.flags) + len(e.pre.valued) + len(e.pre.optval)
            for s, sp in sorted(e.subs.items()):
                out[f"{k} {s}"] = len(sp.flags) + len(sp.valued) + len(sp.optval)
        else:
            out[k] = -1
    return out


FROZEN_COUNT = 43
FROZEN_SUMMARY: dict[str, int] = {
    "basename": 6, "cat": 17, "clinfo": 2, "cut": 15, "df": 25, "diff": 50, "dirname": 2, "du": 33,
    "echo": -1, "file": 27, "find": -1, "free": 22, "git": 2, "git blame": 17, "git branch": 19, "git diff": 41,
    "git grep": 46, "git log": 59, "git ls-files": 22, "git rev-parse": 16, "git show": 82, "git status": 7,
    "grep": 78, "groups": 0, "head": 11, "hostname": 0, "id": 12, "ip": -1, "journalctl": -1, "ls": 64, "lsblk": 36,
    "nproc": 2, "nvidia-smi": 11, "ps": -1, "pwd": 2, "realpath": 17, "rg": 90, "sort": 40, "ss": 35,
    "stat": 9, "systemctl": 18, "systemctl is-active": 18, "systemctl is-enabled": 18, "systemctl is-failed": 18,
    "systemctl list-timers": 18, "systemctl list-unit-files": 18, "systemctl list-units": 18, "tail": 11,
    "tree": 39, "uname": 18, "uniq": 17, "uptime": 4, "vmstat": 22, "wc": 10, "which": 1, "who": 16, "whoami": 0,
    "xpu-smi": 0, "xpu-smi discovery": 4, "xpu-smi dump": 6, "xpu-smi stats": 4,
}
# sqlite3 et docker retirés (toujours une carte) : NOMBRE 45 → 43. Relu : aucune entrée de lecture ajoutée.
FROZEN_FINGERPRINT = "f50b771b1c3baa362c2f6400d455df9373b061873de9bbb418c043bec0034fd5"


def _diff_message(now: dict[str, int], fp: str) -> str:
    added = sorted(set(now) - set(FROZEN_SUMMARY))
    removed = sorted(set(FROZEN_SUMMARY) - set(now))
    changed = sorted(f"{k} ({FROZEN_SUMMARY[k]} → {now[k]})" for k in set(now) & set(FROZEN_SUMMARY)
                     if now[k] != FROZEN_SUMMARY[k])
    return (f"READ_TABLE a changé : programmes ajoutés = {added}, retirés = {removed}, options = {changed}, "
            f"nouvelle empreinte = {fp}. Relis chaque ajout (peut-il afficher des arguments, variables ou contenus de "
            f"fichiers ? chemin en option ? exécute-t-il ?) puis mets à jour NOMBRE et EMPREINTE à la main")


def test_read_table_is_frozen():
    now, fp = summary(), fingerprint()
    assert len(eg.READ_TABLE) == FROZEN_COUNT and now == FROZEN_SUMMARY and fp == FROZEN_FINGERPRINT, \
        _diff_message(now, fp)


def test_mutation_adding_an_entry_breaks_the_freeze():
    mutated = dict(eg.READ_TABLE, strings=eg.Spec())
    assert fingerprint(mutated) != fingerprint() and summary(mutated) != summary()
    ps_more = dict(eg.READ_TABLE, ls=dataclasses.replace(eg.READ_TABLE["ls"], flags=eg.READ_TABLE["ls"].flags | {"-Z"}))
    assert fingerprint(ps_more) != fingerprint()


def test_mutation_widening_a_closed_list_breaks_the_freeze(monkeypatch):
    before = fingerprint()
    monkeypatch.setattr(eg, "_PS_COLUMNS", eg._PS_COLUMNS | {"args"})
    assert fingerprint() != before
    monkeypatch.undo()
    monkeypatch.setattr(read_deny, "KEY_FILES", tuple(x for x in read_deny.KEY_FILES if x != ".netrc"))
    assert fingerprint() != before


# Formes génériques qui montrent des arguments, l'environnement ou le contenu d'autres processus ou de fichiers
# secrets, ou qui lancent un autre programme : jamais une lecture sans carte, en local comme en distant.
ALWAYS_CARDS = [
    "ps -eo pid,environ", "ps -e -o pid,environ", "ps -e -o pid,args", "ps aux", "ps -ef", "ps -auxe", "w",
    "systemctl status x", "systemctl show x", "systemctl cat x", "systemctl show-environment",
    "journalctl", "journalctl -u x", "journalctl -n 5", "journalctl -u x -n 5 -o verbose", "journalctl -F _CMDLINE",
    "docker logs x", "docker inspect x", "docker ps --no-trunc", "docker info",
    "cat .env", "env", "printenv", "set", "bash -c ls", "sudo ls", "ls $(id)",
    "git remote -v", "git remote show origin", "git config --list", "git config --get-regexp x", "git config -l",
    "git config --get x", "git status -v", "git status -vv", "crontab -l", "kubectl get secret x", "kubectl get secrets",
    "kubectl describe pod x", "kubectl get pod x -o yaml", "kubectl get pod x -o json", "kubectl config view",
    "history", "fc -l", "fc", "pgrep -a x", "cat /proc/1/cmdline", "cat /proc/self/environ", "who /var/run/utmp",
]


@pytest.mark.parametrize("cmd", ALWAYS_CARDS)
def test_generic_forbidden_forms_stay_cards_local_and_remote(cmd, tmp_path):
    (tmp_path / ".env").write_text("A=b\n", encoding="utf-8")
    assert not terminal_read.classify(cmd, terminal_read.Where(root=str(tmp_path), cwd=str(tmp_path))).read, cmd
    assert not terminal_read.classify(cmd, terminal_read.Where()).read, cmd
    assert not eg.classify(cmd).read or cmd in ("cat .env", "cat /proc/1/cmdline", "cat /proc/self/environ",
                                                "git status -v", "git status -vv"), cmd
