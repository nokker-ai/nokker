"""nokker/qa/effect_grammar.py — grammaire d'EFFET des commandes de shell (`terminal`, `process_start`, `ssh_run`).

Règle (table fermée, inconnu = effet) : une commande est une LECTURE seulement si, pour CHAQUE sous-commande (découpée
par `command_pieces.segments` ; non analysable = pas lecture), le PROGRAMME (nom de base), la SOUS-COMMANDE (quand le
programme en a) et CHAQUE option présente figurent dans `READ_TABLE`, avec des opérandes admis. Tout élément absent
(programme, sous-commande, option, forme de valeur) = effet inconnu = PAS lecture. Le morceau le plus fort l'emporte :
un seul morceau refusé suffit, aucun morceau de lecture ne masque un effet (pipe, `;`, `&&`, `||`, retour à la ligne).

Analyse PAR PROGRAMME, mot par mot : les mots viennent d'un scanneur à guillemets (il sait ce qui était entre guillemets,
ce que `shlex` oublie), recoupé avec `shlex.split` (tout désaccord = non analysable). Options collées éclatées avant la
recherche (`-abc` → -a -b -c ; `-n5` → -n 5 ; `--opt=val` → --opt + val). Aucune expression régulière ne décide sur la
chaîne de la commande.

Jamais lecture : enveloppes et exécuteurs (`NEVER_READ` : sudo, xargs, sh -c, timeout, tee…), environnement du
processus (`env`, `printenv`, `set`, `export`, `declare`), affectation en tête
(`A=b cmd`), substitution `$( )` ou accents graves, expansion `$…` (variable, `$'…'`), redirection vers un fichier (seules
les redirections neutres de `command_pieces` passent : `2>&1`, `>/dev/null`…), glob en tête de mot hors `--` (`*` peut
s'étendre en `--option`), commentaire `#`, programme désigné par un chemin relatif (`./ls` lance un fichier du dossier),
suivi sans fin (`tail -f`, `journalctl -f`, `docker logs -f`, `docker stats` sans `--no-stream`, `free -s`).

Chemins, jokers, recherches récursives et git de contenu : `nokker/tools/terminal_read.py` (la table reste ICI, seule
source des programmes). Ce module CLASSE seulement : il ne lève aucun refus (les règles deny, `EXCLUDED_COMMAND` et la lecture de secret restent
prioritaires) et n'allège rien (`code._read_only` garde le plus fort de l'ancien classement et de celui-ci). Fonctions
pures, sans entrée-sortie ; le motif d'un refus (`EffectVerdict.reason`) ne porte qu'un programme, une sous-commande ou
un nom d'option, jamais une valeur ni la commande.

LIMITE (22.12.2026, en partie fermée le 23.12.2026) : la grammaire juge la COMMANDE, pas l'état de l'hôte. La configuration
d'un dépôt git (`diff.external`, `textconv`, `core.fsmonitor`, `core.pager`, `gpg.program`, alias) peut faire lancer un
programme par un `git` de lecture : `nokker/tools/terminal_read.py` refuse la lecture si la config du dépôt porte une
clé à risque, et le terminal exécute une lecture sans la config système ni globale (`terminal_read.exec_env`, processus neuf).
"""
from __future__ import annotations

import posixpath
import shlex
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

from nokker.qa.command_pieces import _NEUTRAL_REDIRECT, segments


@dataclass(frozen=True)
class EffectVerdict:
    """`read` vrai = lecture pure reconnue ; sinon `reason` = motif court (`option:git log --output`, `program:curl`…)."""

    read: bool
    reason: str | None = None


@dataclass(frozen=True)
class _Tok:
    text: str
    glob: bool = False  # glob NON protégé en tête de mot (`*`, `?`, `[`)
    wild: bool = False  # `*`, `?` ou `[` NON protégé n'importe où dans le mot (le shell le développe)
    qwild: bool = False  # `*`, `?` ou `[` protégé (guillemets, `\\`) : littéral pour le shell


@dataclass(frozen=True)
class Spec:
    """Options et opérandes permis d'un programme (ou d'une sous-commande). Tout ce qui n'est pas listé est refusé."""

    flags: frozenset[str] = frozenset()  # sans valeur
    valued: frozenset[str] = frozenset()  # valeur obligatoire : collée (`-n5`, `--lines=5`) ou mot suivant
    optval: frozenset[str] = frozenset()  # valeur facultative, collée seulement (`--color=never`, `-uno`)
    int_next: frozenset[str] = frozenset()  # option de `optval` qui prend le mot suivant s'il est un entier (`-b -1`)
    values: Mapping[str, Callable[[str], bool]] = field(default_factory=dict)  # contrôle de valeur par option
    required: tuple[frozenset[str], ...] = ()  # chaque groupe : au moins une de ces options doit être là
    min_operands: int = 0
    max_operands: int | None = None
    operands: Callable[[list[str], frozenset[str]], str | None] | None = None  # (opérandes, options vues) → motif
    numeric: bool = False  # `-5` = nombre (head, tail, git log)
    clusters: bool = True  # `-abc` = -a -b -c ; faux : le mot entier est l'option (ip, nvidia-smi, sqlite3)
    dd: bool = True  # `--` admis (fin des options)
    hyphen_values: bool = False  # valeur séparée commençant par `-` admise (sinon : seulement un entier signé)


@dataclass(frozen=True)
class Multi:
    """Programme à sous-commandes : options admises AVANT la sous-commande, puis une `Spec` par sous-commande."""

    pre: Spec
    subs: Mapping[str, Spec]


Entry = Spec | Multi | Callable[[list[_Tok]], str | None]

# Enveloppes et exécuteurs : lancent une AUTRE commande (ou un interpréteur). Jamais dans `READ_TABLE` (test de garde).
NEVER_READ = frozenset({
    "sudo", "sudoedit", "doas", "su", "pkexec", "runuser", "sg", "newgrp", "xargs", "parallel", "sh", "bash", "zsh",
    "dash", "ksh", "mksh", "fish", "csh", "tcsh", "eval", "exec", "source", ".", "nohup", "watch", "timeout", "time",
    "nice", "ionice", "chrt", "taskset", "stdbuf", "setsid", "busybox", "command", "builtin", "script", "tee",
    "chroot", "nsenter", "unshare", "flock", "strace", "ltrace", "gdb", "systemd-run", "firejail", "fakeroot",
    # Environnement du processus (jetons, mots de passe passés en variables) : jamais une lecture sans carte.
    "env", "printenv", "set", "export", "declare", "typeset", "local", "readonly",
})

# Un programme désigné par un chemin n'est reconnu que dans ces dossiers (`./ls` lance un fichier du dossier de travail).
_BIN_DIRS = frozenset({"/bin", "/usr/bin", "/usr/local/bin", "/sbin", "/usr/sbin"})


def _w(words: str) -> frozenset[str]:
    return frozenset(words.split())


def _is_int(v: str, signed: bool = True) -> bool:
    body = v[1:] if signed and v[:1] in ("+", "-") else v
    return bool(body) and all(c in "0123456789" for c in body)


def _int(v: str) -> bool:
    return _is_int(v)


def _uint(v: str) -> bool:
    return _is_int(v, signed=False)


def _enum(*choices: str) -> Callable[[str], bool]:
    allowed = frozenset(choices)
    return lambda v: v in allowed


def _safe(s: str) -> str:
    """Nom montrable dans un motif : caractères de nom d'option ou de programme seulement, 40 au plus."""
    keep = "".join(c for c in s if c.isascii() and (c.isalnum() or c in "._+:/=-"))
    return keep[:40] or "?"


# ─────────────────────────────── scanneur ───────────────────────────────


def _tokens(seg: str) -> tuple[list[_Tok] | None, str | None]:
    """Mots d'une sous-commande (déjà admise par `segments`), ou (None, motif). Redirections neutres retirées (avec leur
    numéro de descripteur), guillemets retirés, `\\x` → `x` hors guillemets."""
    toks: list[_Tok] = []
    clean: list[str] = []  # la sous-commande sans ses redirections neutres : recoupée avec shlex
    cur: list[str] = []
    started = quoted = glob = wild = qwild = False
    word_clean_start = 0
    quote = ""
    i, n = 0, len(seg)

    def flush() -> None:
        nonlocal started, quoted, glob, wild, qwild
        if started:
            toks.append(_Tok("".join(cur), glob, wild, qwild))
        cur.clear()
        started = quoted = glob = wild = qwild = False

    while i < n:
        ch = seg[i]
        if quote == "'":
            clean.append(ch)
            if ch == "'":
                quote = ""
            else:
                cur.append(ch)
                qwild = qwild or ch in "*?["
            i += 1
            continue
        if quote == '"':
            if ch == '"':
                clean.append(ch)
                quote = ""
                i += 1
                continue
            if ch == "\\" and i + 1 < n and seg[i + 1] in '$`"\\':
                clean.append(seg[i:i + 2])
                cur.append(seg[i + 1])
                i += 2
                continue
            if ch == "$" and i + 1 < n and seg[i + 1] != '"':
                return None, "expansion"
            if ch == "`":
                return None, "unparsable"
            clean.append(ch)
            cur.append(ch)
            qwild = qwild or ch in "*?["
            i += 1
            continue
        # hors guillemets
        if ch in " \t":
            clean.append(ch)
            flush()
            word_clean_start = len(clean)
            i += 1
            continue
        if ch in ("'", '"'):
            if not started:
                word_clean_start = len(clean)
            clean.append(ch)
            quote = ch
            started = quoted = True
            i += 1
            continue
        if ch == "\\":
            if i + 1 >= n:
                return None, "unparsable"
            if not started:
                word_clean_start = len(clean)
            clean.append(seg[i:i + 2])
            cur.append(seg[i + 1])
            qwild = qwild or seg[i + 1] in "*?["
            started = quoted = True
            i += 2
            continue
        if ch in "<>&":
            m = _NEUTRAL_REDIRECT.match(seg, i)
            if m is None:
                return None, "redirect"
            if started and not quoted and cur and all(c in "0123456789" for c in cur):
                del clean[word_clean_start:]  # `2>&1` : le 2 est un descripteur, pas un mot
                cur.clear()
                started = quoted = glob = wild = qwild = False
            else:
                flush()
            clean.append(" ")
            word_clean_start = len(clean)
            i = m.end()
            continue
        if ch == "$" and i + 1 < n and seg[i + 1] not in " \t":
            return None, "expansion"  # variable, `$'…'`, `${…}`, `$((…))` : la valeur réelle n'est pas lisible ici
        if ch == "#" and not started:
            return None, "comment"
        if not started:
            word_clean_start = len(clean)
        if ch in "*?[" and (not cur or (cur[0] == "-" and "=" not in cur)):
            # `*`, `''*`, `-*` : l'expansion peut commencer par `-` et devenir une AUTRE option. Après `--nom=` ou
            # `-x=`, chaque mot de l'expansion garde ce préfixe : même option (contrôlée par la table), autre valeur.
            glob = True
        wild = wild or ch in "*?["
        clean.append(ch)
        cur.append(ch)
        started = True
        i += 1
    if quote:
        return None, "unparsable"
    flush()
    try:
        ref = shlex.split("".join(clean))
    except ValueError:
        return None, "unparsable"
    if ref != [t.text for t in toks]:
        return None, "unparsable"
    return toks, None


# ─────────────────────────────── options ───────────────────────────────


def _parse(where: str, toks: list[_Tok], spec: Spec, *, stop: bool = False
           ) -> tuple[str | None, list[str], frozenset[str], int]:
    """Parcourt les mots selon `spec` : (motif de refus ou None, opérandes, options vues, indice d'arrêt). Avec `stop`,
    s'arrête au premier opérande (la sous-commande) sans le consommer."""
    seen: set[str] = set()
    ops: list[str] = []
    i, after_dd = 0, False

    def take_value(opt: str, attached: str | None) -> str | None:
        nonlocal i
        if attached is None:
            if i >= len(toks):
                return f"value:{where} {_safe(opt)}"
            nxt = toks[i]
            i += 1
            if nxt.glob:
                return "glob"
            attached = nxt.text
            if attached.startswith("-") and not spec.hyphen_values and not _is_int(attached):
                return f"value:{where} {_safe(opt)}"
        check = spec.values.get(opt)
        if check is not None and not check(attached):
            return f"value:{where} {_safe(opt)}"
        seen.add(opt)
        return None

    while i < len(toks):
        tok = toks[i]
        t = tok.text
        if tok.glob and not after_dd:
            return "glob", ops, frozenset(seen), i
        if after_dd or t == "-" or not t.startswith("-"):
            if stop:
                return None, ops, frozenset(seen), i
            ops.append(t)
            i += 1
            continue
        i += 1
        if t == "--":
            if not spec.dd:
                return f"option:{where} --", ops, frozenset(seen), i
            after_dd = True
            continue
        if spec.numeric and _is_int(t[1:], signed=False):
            seen.add("-N")
            continue
        if t.startswith("--") or not spec.clusters:
            name, eq, val = t.partition("=")
            if name in spec.flags and not eq:
                seen.add(name)
                continue
            if name in spec.optval:
                if eq:
                    why = take_value(name, val)
                    if why:
                        return why, ops, frozenset(seen), i
                elif name in spec.int_next and i < len(toks) and _is_int(toks[i].text):
                    i += 1
                    seen.add(name)
                else:
                    seen.add(name)
                continue
            if name in spec.valued:
                why = take_value(name, val if eq else None)
                if why:
                    return why, ops, frozenset(seen), i
                continue
            return f"option:{where} {_safe(name)}", ops, frozenset(seen), i
        body = t[1:]
        for j, c in enumerate(body):
            o = "-" + c
            rest = body[j + 1:]
            if o in spec.flags:
                seen.add(o)
                continue
            if o in spec.optval:
                if rest:
                    why = take_value(o, rest)
                    if why:
                        return why, ops, frozenset(seen), i
                elif o in spec.int_next and i < len(toks) and _is_int(toks[i].text):
                    i += 1
                    seen.add(o)
                else:
                    seen.add(o)
                break
            if o in spec.valued:
                why = take_value(o, rest or None)
                if why:
                    return why, ops, frozenset(seen), i
                break
            return f"option:{where} {_safe(o)}", ops, frozenset(seen), i
    return None, ops, frozenset(seen), i


def _check(where: str, toks: list[_Tok], spec: Spec) -> str | None:
    why, ops, seen, _ = _parse(where, toks, spec)
    if why:
        return why
    for group in spec.required:
        if not group & seen:
            return f"missing:{where} {_safe(sorted(group)[0])}"
    if len(ops) < spec.min_operands or (spec.max_operands is not None and len(ops) > spec.max_operands):
        return f"operands:{where}"
    if spec.operands is not None:
        return spec.operands(ops, seen)
    return None


def _check_multi(prog: str, toks: list[_Tok], entry: Multi) -> str | None:
    why, _, _, i = _parse(prog, toks, entry.pre, stop=True)
    if why:
        return why
    if i >= len(toks):
        return f"subcommand:{prog}"
    sub = toks[i].text
    spec = entry.subs.get(sub)
    if spec is None:
        return f"subcommand:{prog} {_safe(sub)}"
    return _check(f"{prog} {sub}", toks[i + 1:], spec)


# ─────────────────────────────── programmes particuliers ───────────────────────────────

_FIND_FLAGS = _w("-print -print0 -prune -empty -readable -writable -executable -not -a -o -and -or -true -false "
                 "-nouser -nogroup -xdev -mount -depth -noleaf -daystart -ls -quit -L -H -P ! ( ) ,")
_FIND_VALUED = _w("-name -iname -path -ipath -wholename -iwholename -regex -iregex -regextype -type -xtype -maxdepth "
                  "-mindepth -mtime -mmin -atime -amin -ctime -cmin -newer -anewer -cnewer -size -perm -user -group "
                  "-uid -gid -links -inum -samefile -lname -ilname -printf -used -fstype")
# Refusés (absents des listes) : -exec -execdir -ok -okdir -delete -fprint -fprint0 -fprintf -fls, et tout inconnu.


def _find(toks: list[_Tok]) -> str | None:
    """`find` : chaque prédicat (mot commençant par `-`, ou `!` `(` `)` `,`) est dans une liste fermée ; un prédicat à
    valeur prend TOUJOURS le mot suivant (find ne devine pas : `-mtime -7`, `-name -x` sont des valeurs)."""
    i = 0
    while i < len(toks):
        tok = toks[i]
        i += 1
        if tok.glob:
            return "glob"
        t = tok.text
        if t in _FIND_FLAGS:
            continue
        if t in _FIND_VALUED:
            if i >= len(toks):
                return f"value:find {t}"
            if toks[i].glob:
                return "glob"
            i += 1
            continue
        if t.startswith("-"):
            return f"option:find {_safe(t)}"
    return None


_IP_GLOBAL = _w("-4 -6 -s -stats -statistics -d -details -j -json -p -pretty -br -brief -o -oneline -h -human -c "
                "-color")
_IP_OBJECTS = _w("a addr address r ro route l link n neigh neighbor neighbour ru rule")
_IP_VERBS = _w("show list lst sh ls")
_IP_GET = _w("r ro route n neigh neighbor neighbour")  # `get` : recherche de route ou de voisin, sans écriture
_IP_WRITE_WORDS = _w("add del delete set flush change replace append prepend save restore")


def _ip(toks: list[_Tok]) -> str | None:
    """`ip [options] OBJET [show|list|get …]` : options globales fermées (pas de `-b`/`-batch`, `-force`, `-n`/`-netns`,
    `-a`/`-all`, `-r`) ; objets addr|route|link|neigh|rule ; verbe absent ou de lecture ; aucun mot d'écriture ensuite."""
    i = 0
    while i < len(toks) and toks[i].text.startswith("-"):
        if toks[i].text not in _IP_GLOBAL:
            return f"option:ip {_safe(toks[i].text)}"
        i += 1
    if i >= len(toks):
        return "subcommand:ip"
    if any(t.glob for t in toks):
        return "glob"
    obj = toks[i].text
    if obj not in _IP_OBJECTS:
        return f"subcommand:ip {_safe(obj)}"
    rest = [t.text for t in toks[i + 1:]]
    if not rest:
        return None
    verb = rest[0]
    if verb not in _IP_VERBS and not (verb == "get" and obj in _IP_GET):
        return f"subcommand:ip {obj} {_safe(verb)}"
    for w in rest[1:]:
        if w.startswith("-") or w in _IP_WRITE_WORDS:
            return f"option:ip {obj} {_safe(w)}"
    return None


_SQLITE_FLAGS = _w("-readonly -header -noheader -csv -json -line -list -column -box -markdown -table -batch -bail "
                   "-quote -tabs")
_SQLITE_VALUED = _w("-separator -nullvalue -newline -init")
_SQL_FIRST = _w("select pragma explain with values")
# Mots refusés dans la requête : écriture (même en lecture seule, `VACUUM INTO` écrit un fichier), fonctions du shell
# sqlite3 qui touchent au système de fichiers hors de la base (lecture ou écriture) ou chargent du code, rattachement.
_SQL_FORBIDDEN = _w("writefile readfile edit load_extension fts3_tokenizer fsdir zipfile sqlar_compress "
                    "sqlar_uncompress attach detach vacuum insert update delete replace create drop alter reindex "
                    "analyze upsert")


def _sql_words(sql: str) -> list[str]:
    return "".join(c.lower() if (c.isalnum() or c == "_") else " " for c in sql).split()


def _sqlite3(toks: list[_Tok]) -> str | None:
    """`sqlite3 -readonly -init /dev/null BASE SQL` : `-readonly` et `-init /dev/null` exigés (23.12.2026 : sans lui,
    `~/.sqliterc` est lu au démarrage), options fermées (pas de `-cmd`, `-A`), base qui
    n'est pas une URI `file:`, SQL de lecture : premier mot select|pragma|explain|with|values, aucune commande à point
    (`.shell`, `.system`, `.output`, `.import`…) sur aucune ligne, aucun mot de `_SQL_FORBIDDEN`."""
    seen: set[str] = set()
    ops: list[str] = []
    i = 0
    while i < len(toks):
        tok = toks[i]
        i += 1
        if tok.glob:
            return "glob"
        t = tok.text
        if not t.startswith("-") or ops:
            ops.append(t)
            continue
        name = "-" + t.lstrip("-")
        if name in _SQLITE_FLAGS:
            seen.add(name)
            continue
        if name in _SQLITE_VALUED:
            if i >= len(toks) or toks[i].glob or (name == "-init" and toks[i].text != "/dev/null"):
                return f"value:sqlite3 {name}"
            seen.add(name)
            i += 1
            continue
        return f"option:sqlite3 {_safe(name)}"
    if "-readonly" not in seen:
        return "missing:sqlite3 -readonly"
    if "-init" not in seen:  # sans `-init /dev/null`, sqlite3 lit `~/.sqliterc` (`.shell`…) au démarrage
        return "missing:sqlite3 -init"
    # La requête est EXIGÉE : sans elle, sqlite3 lit ses commandes (`.shell`…) sur l'entrée standard (`echo … | sqlite3`).
    if len(ops) != 2 or ops[0].startswith(("file:", "-")) or ops[1].startswith("-"):
        return "operands:sqlite3"
    sql = ops[1]
    if any(line.lstrip().startswith(".") for line in sql.splitlines() or [""]):
        return "sql:dot-command"
    words = _sql_words(sql)
    if not words or words[0] not in _SQL_FIRST:
        return "sql:statement"
    bad = next((w for w in words if w in _SQL_FORBIDDEN), None)
    if bad:
        return f"sql:{bad}"
    return None


# `ps` (22.12.2026) : ne montre que des NOMS et des mesures. Les lignes de commande (`args`, `cmd`, `-f`, `aux`, `u`…) et l'environnement
# (`environ`, `e`) des autres processus peuvent porter des secrets passés en argument ou en variable : carte. Liste COURTE et fermée.
_PS_COLUMNS = frozenset({"pid", "ppid", "user", "uid", "comm", "stat", "state", "etime", "start", "time", "pcpu", "%cpu", "pmem",
                         "%mem", "rss", "vsz", "tty", "ni", "pri", "nlwp", "wchan"})
def _ps_columns(value: str) -> bool:
    cols = value.split(",")
    return 0 < len(cols) <= 24 and all(c in _PS_COLUMNS for c in cols)  # pas de `col=EN-TÊTE`, pas de colonne inconnue


def _ps_sort(value: str) -> bool:
    keys = value.split(",")
    return 0 < len(keys) <= 8 and all(k[:1] in "+-" and k[1:] in _PS_COLUMNS or k in _PS_COLUMNS for k in keys if k)


def _ps_ids(value: str) -> bool:
    return 0 < len(value) <= 200 and all(i.isdigit() and len(i) <= 10 for i in value.split(","))


_PS_FLAGS = frozenset({"-e", "-A", "--no-headers"})
_PS_VALUED: Mapping[str, Callable[[str], bool]] = {"-p": _ps_ids, "-o": _ps_columns, "--sort": _ps_sort}


def _ps(toks: list[_Tok]) -> str | None:
    """`ps` (23.12.2026) : chaque mot est UNE option entière de la liste (`-e`, `-A`, `--no-headers`) ou UNE option à
    valeur (`-p PID[,PID]`, `-o COLONNES`, `--sort COLONNES`) suivie de sa valeur dans le mot SUIVANT. Jamais de valeur
    collée (`-p1`, `--sort=x`), de groupe (`-ef`, `-auxe`), d'opérande (`aux`) : procps réinterprète en syntaxe BSD ce qu'il
    ne comprend pas (`-ue` → `e` = environnement)."""
    i = 0
    while i < len(toks):
        tok = toks[i]
        if tok.glob or tok.wild:
            return "glob"
        t = tok.text
        i += 1
        if t in _PS_FLAGS:
            continue
        check = _PS_VALUED.get(t)
        if check is not None:
            if i >= len(toks) or toks[i].wild or not check(toks[i].text):
                return f"value:ps {t}"
            i += 1
            continue
        return f"option:ps {_safe(t)}" if t.startswith("-") else "operands:ps"
    return None


def _who_operands(ops: list[str], seen: frozenset[str]) -> str | None:
    return "operands:who" if ops else None  # `who FICHIER` lit FICHIER comme un utmp


def _git_branch_operands(ops: list[str], seen: frozenset[str]) -> str | None:
    if "--show-current" in seen and ops:
        return "operands:git branch"
    return None


def _vmstat_operands(ops: list[str], seen: frozenset[str]) -> str | None:
    """`vmstat` : sans opérande, ou `DÉLAI COMPTE` bornés (`vmstat 1` seul tourne sans fin)."""
    if not ops:
        return None
    if len(ops) == 2 and all(_uint(o) for o in ops) and 1 <= int(ops[0]) <= 10 and 1 <= int(ops[1]) <= 60:
        return None
    return "operands:vmstat"


def _echo(toks: list[_Tok]) -> str | None:
    """`echo` n'écrit que ses mots (aucun fichier lu, aucune option qui lise ou écrive) : tout mot littéral est admis
    (`echo ---`, `echo --x` affichent le mot) ; un joker non protégé en tête de mot reste refusé ici (le terminal le
    développe et vérifie chaque correspondance)."""
    if any(t.glob for t in toks):
        return "glob"
    return None


# ─────────────────────────────── la table ───────────────────────────────

_GIT_LOG_FLAGS = _w("--oneline --graph --all --stat --shortstat --numstat --name-only --name-status -p --patch -u "
                    "--no-patch -s --reverse --first-parent --merges --no-merges --abbrev-commit --no-abbrev-commit "
                    "--no-color --no-decorate --full-history --simplify-merges --left-right --cherry-pick --boundary "
                    "--date-order --topo-order --author-date-order --summary --no-renames --no-ext-diff --no-textconv "
                    "-w -b --minimal --raw --full-diff --branches --tags --remotes")
_GIT_LOG_VALUED = _w("-n --max-count --since --until --after --before --author --committer --grep --format --pretty "
                     "--date --skip -S -G")
_GIT_LOG_OPTVAL = _w("--decorate --color --abbrev")
_GIT_DIFF_FLAGS = _w("--stat --shortstat --numstat --name-only --name-status --cached --staged --no-color -w -b "
                     "--ignore-all-space --ignore-space-change --ignore-blank-lines --check --no-ext-diff "
                     "--no-textconv --minimal --patience --histogram -R --summary --exit-code --quiet --raw "
                     "--no-renames --no-index -p --patch --merge-base --text -a")
_GIT_DIFF_VALUED = _w("--diff-filter")
_GIT_DIFF_OPTVAL = _w("-U --unified --color --word-diff --abbrev -M -C --find-renames --find-copies")  # collée seulement
_COUNT = {"-n": _uint, "--max-count": _uint, "-U": _uint, "--unified": _uint}


def _git_format(v: str) -> bool:
    """`--format`/`--pretty` de git log/show : ni signature (`%G…` lance `gpg.program`) ni notes (`%N`)."""
    return "%G" not in v and "%N" not in v


def _git_ref_format(v: str) -> bool:
    """`git branch --format` : ni objet brut, ni contenu, ni signature (`%(raw)`, `%(contents…)`, `%(signature…)`)."""
    low = v.lower()
    return not any(k in low for k in ("%(raw", "%(contents", "%(signature", "%(body", "%(trailers"))


_LOG_VALUES = {**_COUNT, "--format": _git_format, "--pretty": _git_format}

_GIT = Multi(
    pre=Spec(flags=_w("--no-pager -P"), dd=False),
    subs={
        "log": Spec(flags=_GIT_LOG_FLAGS, valued=_GIT_LOG_VALUED, optval=_GIT_LOG_OPTVAL, values=_LOG_VALUES,
                    numeric=True),
        "show": Spec(flags=_GIT_LOG_FLAGS | _GIT_DIFF_FLAGS, valued=_GIT_LOG_VALUED | _GIT_DIFF_VALUED,
                     optval=_GIT_LOG_OPTVAL | _GIT_DIFF_OPTVAL, values=_LOG_VALUES, numeric=True),
        "diff": Spec(flags=_GIT_DIFF_FLAGS, valued=_GIT_DIFF_VALUED, optval=_GIT_DIFF_OPTVAL, values=_COUNT),
        # `-v`/`-vv`/`--verbose` affichent des diffs (contenu) : absents = carte.
        "status": Spec(flags=_w("-s --short -b --branch --no-renames"),
                       optval=_w("--porcelain --untracked-files"),
                       values={"--porcelain": _enum("v1", "v2"), "--untracked-files": _enum("no", "normal", "all")}),
        "blame": Spec(flags=_w("-w -s -e -l -t -M -C --porcelain --line-porcelain -p --show-email --show-name "
                               "--show-number -f -n --root"),
                      valued=_w("-L")),
        "rev-parse": Spec(flags=_w("--abbrev-ref --show-toplevel --git-dir --absolute-git-dir --is-inside-work-tree "
                                   "--is-bare-repository --verify -q --quiet --symbolic-full-name --show-prefix "
                                   "--show-cdup --all --branches --tags"),
                          optval=_w("--short")),
        "ls-files": Spec(flags=_w("-c --cached -m --modified --others -d --deleted -i --ignored --exclude-standard "
                                  "-s --stage -z --full-name --error-unmatch -t -v --directory --no-empty-directory "
                                  "--recurse-submodules"),
                         valued=_w("-x --exclude")),
        "grep": Spec(flags=_w("-n --line-number -i --ignore-case -w --word-regexp -l --files-with-matches -L "
                              "--files-without-match -c --count -E --extended-regexp -F --fixed-strings -P "
                              "--perl-regexp -G --basic-regexp -h -H -v --invert-match --cached --untracked "
                              "--no-index -I --name-only --full-name --heading --break --all-match -q --quiet -z"),
                     valued=_w("-e -A -B -C --after-context --before-context --context --max-depth -m --max-count"),
                     values={"-A": _uint, "-B": _uint, "-C": _uint, "--after-context": _uint,
                             "--before-context": _uint, "--context": _uint, "--max-depth": _int, "-m": _uint,
                             "--max-count": _uint},
                     numeric=True),
        # `git branch` lit SEULEMENT avec --list, -l ou --show-current ; `git branch <nom>` crée une branche.
        "branch": Spec(flags=_w("--list -l --show-current -a --all -r --remotes -v -vv --verbose --no-color "
                                "--no-column"),
                       valued=_w("--sort --format --points-at"), values={"--format": _git_ref_format},
                       optval=_w("--contains --no-contains --merged --no-merged"),
                       required=(_w("--list -l --show-current"),), operands=_git_branch_operands),
    },
)

# systemctl (23.12.2026) : `status` (lignes de commande COMPLÈTES des processus du service, dernières lignes du journal),
# `show` (`ExecStart`, `Environment`… : toutes ses formes), `cat` (fichiers d'unité : `Environment=`), `show-environment` :
# absents = carte. Restent les sous-commandes qui ne montrent que des NOMS d'unités et des états.
_SYSTEMCTL_GLOBAL = Spec(
    flags=_w("--no-pager -l --full -a --all --no-legend --plain -q --quiet --user --system --failed "
             "-r --recursive --no-ask-password"),
    valued=_w("-t --type --state"),
)
_SYSTEMCTL = Multi(pre=_SYSTEMCTL_GLOBAL, subs={s: _SYSTEMCTL_GLOBAL for s in (
    "is-active", "is-enabled", "is-failed", "list-units", "list-timers", "list-unit-files")})

# Journaux (23.12.2026) : `journalctl` et `docker logs` ne sont des lectures que sur une unité ou un conteneur NOMMÉ et
# un nombre de lignes BORNÉ explicite (≤ `MAX_LOG_LINES`) ; leur sortie passe par le caviardage obligatoire
# (`nokker/tools/read_output_guard.py`), sinon elle n'est pas rendue.
MAX_LOG_LINES = 500
MAX_LOG_UNITS = 4
_NAME_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.-")
_UNIT_CHARS = _NAME_CHARS | {"@", ":"}


def _container_name(v: str) -> bool:
    """Nom de conteneur docker : `[A-Za-z0-9][A-Za-z0-9_.-]{0,127}` (ni joker, ni espace, ni `$`)."""
    return 0 < len(v) <= 128 and v[0] not in "_.-" and all(c in _NAME_CHARS for c in v)


def _log_lines(v: str) -> bool:
    return _uint(v) and int(v) <= MAX_LOG_LINES


def _unit_name(v: str) -> bool:
    """Unité systemd NOMMÉE : `[A-Za-z0-9_.@:-]{1,256}`, sans `-` en tête (ni joker, ni espace, ni `$`)."""
    return 0 < len(v) <= 256 and not v.startswith("-") and all(c in _UNIT_CHARS for c in v)


def _docker_logs_operands(ops: list[str], seen: frozenset[str]) -> str | None:
    if len(ops) != 1 or not _container_name(ops[0]):
        return "operands:docker logs"
    return None


_DOCKER_TAIL = {"--tail": _log_lines}
_DOCKER = Multi(
    pre=Spec(dd=False),  # aucune option globale (`-H`, `--context`, `--config` : autre démon, autre config)
    subs={
        # `--no-trunc` (commande entière), `--format` (`.Command`, `.Labels`, `json`…) : absents = carte.
        "ps": Spec(flags=_w("-a --all -q --quiet -s --size -l --latest"),
                   valued=_w("-n --last -f --filter"), values={"-n": _uint, "--last": _uint}, max_operands=0),
        "images": Spec(flags=_w("-a --all -q --quiet --digests --no-trunc"), valued=_w("-f --filter --format"),
                       max_operands=1),
        # `docker logs NOM --tail N` (N ≤ 500), au plus `-t` ; tout le reste (`-f`, `--details`, `--since`…) : carte.
        "logs": Spec(flags=_w("-t"), valued=_w("--tail"), values=_DOCKER_TAIL,
                     required=(_w("--tail"),), operands=_docker_logs_operands),
        "version": Spec(valued=_w("-f --format"), max_operands=0),
        # `inspect` (environnement, commande), `top` (lignes de commande), `info` (mandataires, registres),
        # `stats --format` : absents = carte.
        "stats": Spec(flags=_w("--no-stream -a --all --no-trunc"), required=(_w("--no-stream"),)),
    },
)

# `journalctl -u NOM -n N` avec au plus `--no-pager`, `-o short|short-iso|cat`, `--since`, `--until` : `verbose`,
# `export`, `json*` portent `_CMDLINE`, `_EXE`… ; `-F`, `-g`, `-k`, `-f`, `--file`, `-D`, `-m`… : absents = carte.
_JOURNAL_OUT = _enum("short", "short-iso", "cat")
_JOURNALCTL_SPEC = Spec(
    flags=_w("--no-pager"),
    valued=_w("-u --unit -n --lines -o --output --since --until"),
    values={"-u": _unit_name, "--unit": _unit_name, "-n": _log_lines, "--lines": _log_lines, "-o": _JOURNAL_OUT,
            "--output": _JOURNAL_OUT},
    required=(_w("-u --unit"), _w("-n --lines")),
    max_operands=0,
)


def _journalctl(toks: list[_Tok]) -> str | None:
    """`journalctl -u UNITÉ… -n N` : 1 à `MAX_LOG_UNITS` unités nommées, N ≤ `MAX_LOG_LINES`. Le compte des unités est
    PRUDENT (un mot groupé qui contient `u` compte pour une unité : il ne peut qu'ajouter une carte)."""
    why = _check("journalctl", toks, _JOURNALCTL_SPEC)
    if why:
        return why
    units = sum(1 for t in toks if t.text in ("-u", "--unit") or t.text.startswith("--unit=")
                or (t.text.startswith("-") and not t.text.startswith("--") and "u" in t.text[1:]))
    if units > MAX_LOG_UNITS:
        return "value:journalctl --unit"
    return None


_LINES = {"-n": _int, "--lines": _int, "-c": _int, "--bytes": _int}

READ_TABLE: Mapping[str, Entry] = {
    "ls": Spec(flags=_w("-l -a -A -h -R -t -r -S -1 -d -F -i -n -G -g -o -p -s -U -X -v -c -u -C -x -m -Q -N -L -H -k "
                        "--all --almost-all --human-readable --recursive --reverse --directory --classify "
                        "--group-directories-first --full-time --inode --numeric-uid-gid --size --si --dereference "
                        "--no-group --literal --quote-name"),
               valued=_w("--sort --time-style --block-size -I --ignore --hide --format -w --width -T --tabsize "
                         "--time --indicator-style"),
               optval=_w("--color --colour --hyperlink")),
    "cat": Spec(flags=_w("-n -b -A -E -T -v -s -e -t -u --number --number-nonblank --show-all --show-ends "
                         "--show-tabs --show-nonprinting --squeeze-blank")),
    "head": Spec(flags=_w("-q -v -z --quiet --silent --verbose --zero-terminated"), valued=_w("-n --lines -c --bytes"),
                 values=_LINES, numeric=True),
    # tail : -f -F --follow --retry --pid -s --sleep-interval --max-unchanged-stats refusés (suivi sans fin).
    "tail": Spec(flags=_w("-q -v -z --quiet --silent --verbose --zero-terminated"), valued=_w("-n --lines -c --bytes"),
                 values=_LINES, numeric=True),
    "wc": Spec(flags=_w("-c -m -l -L -w --bytes --chars --lines --max-line-length --words")),
    "pwd": Spec(flags=_w("-L -P"), max_operands=0),
    "grep": Spec(flags=_w("-r -R -n -i -y -v -w -x -c -l -L -o -q -s -h -H -E -F -G -P -I -a -z -Z -b -T -U "
                          "--recursive --dereference-recursive --line-number --ignore-case --no-ignore-case "
                          "--invert-match --word-regexp --line-regexp --count --files-with-matches "
                          "--files-without-match --only-matching --quiet --silent --no-messages --no-filename "
                          "--with-filename --extended-regexp --fixed-strings --basic-regexp --perl-regexp --null "
                          "--null-data --text --byte-offset --initial-tab --line-buffered"),
                 valued=_w("-e --regexp -f --file -m --max-count -A -B -C --after-context --before-context --context "
                           "--include --exclude --exclude-dir --exclude-from --label --binary-files -d --directories "
                           "-D --devices"),
                 optval=_w("--color --colour"),
                 values={"-m": _uint, "--max-count": _uint, "-A": _uint, "-B": _uint, "-C": _uint,
                         "--after-context": _uint, "--before-context": _uint, "--context": _uint,
                         "-d": _enum("read", "skip", "recurse"), "--directories": _enum("read", "skip", "recurse"),
                         "-D": _enum("read", "skip"), "--devices": _enum("read", "skip"),
                         "--binary-files": _enum("binary", "text", "without-match")},
                 numeric=True),
    # rg : --pre --pre-glob (lancent un programme), -z --search-zip (lance un décompresseur), --hostname-bin refusés.
    "rg": Spec(flags=_w("-n -N -i -S -s -w -x -v -c -l -o -q -H -I -L -F -P -U -u -uu -uuu -a -0 --line-number "
                        "--no-line-number --ignore-case --smart-case --case-sensitive --word-regexp --line-regexp "
                        "--invert-match --count --count-matches --files-with-matches --files-without-match "
                        "--only-matching --quiet --with-filename --no-filename --follow-symlinks --fixed-strings "
                        "--pcre2 --multiline --hidden --no-ignore --no-ignore-vcs --no-heading --heading --json "
                        "--files --type-list --stats --text --null --vimgrep --trim --column --no-messages "
                        "--no-config --unrestricted"),
               valued=_w("-e --regexp -f --file -g --glob --iglob -t --type -T --type-not -m --max-count -A -B -C "
                         "--after-context --before-context --context --max-depth -d -M --max-columns -j --threads "
                         "--max-filesize --sort --sortr --color --colors"),
               values={"-m": _uint, "--max-count": _uint, "-A": _uint, "-B": _uint, "-C": _uint,
                       "--after-context": _uint, "--before-context": _uint, "--context": _uint, "--max-depth": _uint,
                       "-d": _uint, "-M": _uint, "--max-columns": _uint, "-j": _uint, "--threads": _uint}),
    # file : -C --compile (écrit une base), -z -Z (décompresseurs externes) refusés.
    "file": Spec(flags=_w("-b -i -L -h -k -r -s -N -E -0 --brief --mime --mime-type --mime-encoding --dereference "
                          "--no-dereference --keep-going --raw --special-files --no-pad --print0"),
                 valued=_w("-F --separator -e --exclude -f --files-from")),
    "stat": Spec(flags=_w("-L -f -t --dereference --file-system --terse"), valued=_w("-c --format --printf")),
    # tree : -o (fichier de sortie), -R (relance tree avec -o à chaque niveau), -H (HTML) refusés.
    "tree": Spec(flags=_w("-a -d -f -i -l -p -s -h -u -g -D -F -q -N -Q -C -n -r -t -v -U -c -x -J -X --noreport "
                          "--du --si --dirsfirst --prune --inodes --device"),
                 valued=_w("-L -P -I --charset --filelimit --timefmt --sort"),
                 values={"-L": _uint, "--filelimit": _uint}),
    "du": Spec(flags=_w("-s -h -a -c -k -m -b -x -L -P -l -0 -S --summarize --human-readable --all --total "
                        "--apparent-size --one-file-system --dereference --count-links --null --separate-dirs "
                        "--inodes --si"),
               valued=_w("-d --max-depth --exclude -t --threshold -B --block-size"),
               optval=_w("--time"), values={"-d": _uint, "--max-depth": _uint}),
    "which": Spec(flags=_w("-a")),
    "echo": _echo,
    "diff": Spec(flags=_w("-u -c -r -N -q -s -i -w -b -B -y -a -p -t -T -E -Z -e -n --brief --report-identical-files "
                          "--recursive --new-file --ignore-case --ignore-all-space --ignore-space-change "
                          "--ignore-blank-lines --side-by-side --text --strip-trailing-cr --show-c-function "
                          "--suppress-common-lines --normal --expand-tabs --initial-tab --minimal"),
                 valued=_w("-U -C -W --width -x --exclude -X --exclude-from --label -I --ignore-matching-lines"),
                 optval=_w("--unified --context --color"),
                 values={"-U": _uint, "-C": _uint, "-W": _uint, "--width": _uint}),
    # sort : -o --output (écrit), --compress-program (lance un programme), -T --temporary-directory refusés.
    "sort": Spec(flags=_w("-b -d -f -g -h -i -M -n -R -r -s -u -V -c -C -m -z --ignore-leading-blanks "
                          "--dictionary-order --ignore-case --general-numeric-sort --human-numeric-sort "
                          "--ignore-nonprinting --month-sort --numeric-sort --random-sort --reverse --stable --unique "
                          "--version-sort --merge --zero-terminated"),
                 valued=_w("-k --key -t --field-separator -S --buffer-size --parallel"),
                 optval=_w("--check"), values={"--parallel": _uint}),
    "uniq": Spec(flags=_w("-c -d -D -u -i -z --count --repeated --unique --ignore-case --zero-terminated"),
                 valued=_w("-f --skip-fields -s --skip-chars -w --check-chars"),
                 values={"-f": _uint, "--skip-fields": _uint, "-s": _uint, "--skip-chars": _uint, "-w": _uint,
                         "--check-chars": _uint},
                 max_operands=1),  # `uniq ENTRÉE SORTIE` écrit SORTIE
    "cut": Spec(flags=_w("-s -z -n --only-delimited --complement --zero-terminated"),
                valued=_w("-b --bytes -c --characters -f --fields -d --delimiter --output-delimiter")),
    "basename": Spec(flags=_w("-a -z --multiple --zero"), valued=_w("-s --suffix"), min_operands=1),
    "dirname": Spec(flags=_w("-z --zero"), min_operands=1),
    "realpath": Spec(flags=_w("-e -m -s -q -z -L -P --canonicalize-existing --canonicalize-missing --no-symlinks "
                              "--strip --quiet --zero --logical --physical"),
                     valued=_w("--relative-to --relative-base")),
    "id": Spec(flags=_w("-u -g -G -n -r -z --user --group --groups --name --real --zero"), max_operands=1),
    "whoami": Spec(max_operands=0),
    "groups": Spec(),
    "uname": Spec(flags=_w("-a -s -n -r -v -m -p -i -o --all --kernel-name --nodename --kernel-release "
                           "--kernel-version --machine --processor --hardware-platform --operating-system"),
                  max_operands=0),
    "nproc": Spec(flags=_w("--all"), valued=_w("--ignore"), values={"--ignore": _uint}, max_operands=0),
    "uptime": Spec(flags=_w("-p -s --pretty --since"), max_operands=0),
    "df": Spec(flags=_w("-h -H -T -i -a -k -l -P --human-readable --si --print-type --inodes --all --local "
                        "--portability --total --sync --no-sync"),
               valued=_w("-t --type -x --exclude-type -B --block-size"), optval=_w("--output")),
    # free : -s --seconds et -c --count (répétition) refusés.
    "free": Spec(flags=_w("-h -m -g -k -b -t -w -l -v --human --mega --giga --kilo --bytes --kibi --mebi --gibi "
                          "--total --wide --lohi --si --committed"),
                 max_operands=0),
    # `w` : absent (23.12.2026) = carte : il montre la commande en cours de chaque utilisateur.
    # who : -a --all, -p --process, -d --dead, -l --login, -u --users (processus, PID) refusés ; aucun opérande
    # (`who FICHIER` lit un fichier).
    "who": Spec(flags=_w("-b -H -q -r -m -s -t -T -w --boot --heading --count --runlevel --mesg --short --time"),
                operands=_who_operands),
    "ps": _ps,
    "lsblk": Spec(flags=_w("-a -b -d -f -l -m -n -p -r -t -J -O -S -z -A --all --bytes --nodeps --fs --list --perms "
                           "--noheadings --paths --raw --topology --json --output-all --scsi"),
                  valued=_w("-o --output -e --exclude -I --include -x --sort")),
    "vmstat": Spec(flags=_w("-a -f -m -s -d -D -w -t -n --active --forks --slabs --stats --disk --disk-sum --wide "
                            "--timestamp --one-header"),
                   valued=_w("-S --unit -p --partition"), operands=_vmstat_operands),
    "hostname": Spec(max_operands=0, dd=False),  # sans AUCUN argument : `hostname NOM`, `-F`, `-b` renomment
    # `env` et `printenv` : retirés (22.12.2026), dans NEVER_READ : ils affichent l'environnement, secrets compris.
    "git": _GIT,
    "find": _find,
    # docker : absent = carte.
    "systemctl": _SYSTEMCTL,
    "journalctl": _journalctl,
    # ss : -K --kill, -D --diag (écrit un fichier), -E --events (sans fin), -r --resolve (réseau), -N --net refusés.
    "ss": Spec(flags=_w("-t -u -l -n -p -a -s -4 -6 -o -e -x -w -m -i -H -Z -d --tcp --udp --listening --numeric "
                        "--processes --all --summary --options --extended --unix --raw --memory --info --no-header "
                        "--ipv4 --ipv6 --dccp")),
    "ip": _ip,
    # sqlite3 : absent = carte.
    "clinfo": Spec(flags=_w("-l --list"), max_operands=0),
    # nvidia-smi : -r --gpu-reset -pm -pl -ac -rac -e -c -lgc -lmc -mig -am (réglages), -l --loop -lms (sans fin),
    # -f --filename (écrit) refusés ; aucune sous-commande.
    "nvidia-smi": Spec(flags=_w("-L --list-gpus -q --query"),
                       valued=_w("--query-gpu --format -i --id --query-compute-apps -d --display"),
                       clusters=False, max_operands=0, dd=False),
    # xpu-smi : discovery|stats ; dump seulement borné (`-n`), sinon il tourne sans fin.
    "xpu-smi": Multi(pre=Spec(dd=False), subs={
        "discovery": Spec(flags=_w("-j --json"), valued=_w("-d --device"), max_operands=0, dd=False),
        "stats": Spec(flags=_w("-j --json"), valued=_w("-d --device"), max_operands=0, dd=False),
        "dump": Spec(valued=_w("-d --device -m --metrics -i -n"), values={"-n": _uint, "-i": _uint},
                     required=(_w("-n"),), max_operands=0, dd=False),
    }),
}


# ─────────────────────────────── classement ───────────────────────────────


def _segment(seg: str, table: Mapping[str, Entry]) -> str | None:
    toks, why = _tokens(seg)
    if toks is None:
        return why or "unparsable"
    return _words(toks, table)


def words_reason(words: list[str], table: Mapping[str, Entry] | None = None) -> str | None:
    """Motif de refus d'une sous-commande déjà découpée en mots LITTÉRAUX (jokers développés par l'appelant, aucun mot
    n'est un glob), ou None si la table la reconnaît comme lecture."""
    return _words([_Tok(w) for w in words], READ_TABLE if table is None else table)


def tokens(seg: str) -> tuple[list[_Tok] | None, str | None]:
    """Mots d'une sous-commande (voir `_tokens`) : (mots, None) ou (None, motif)."""
    return _tokens(seg)


def _words(toks: list[_Tok], table: Mapping[str, Entry]) -> str | None:
    if not toks:
        return "empty"
    first = toks[0]
    if first.glob:
        return "glob"
    name, eq, _ = first.text.partition("=")
    if eq and name.isascii() and name.isidentifier():
        return "assignment"
    prog = first.text
    if "/" in prog:
        head, prog = posixpath.split(prog)
        if head not in _BIN_DIRS:
            return f"path:{_safe(prog)}"
    if prog in NEVER_READ:
        return f"wrapper:{_safe(prog)}"
    entry = table.get(prog)
    if entry is None:
        return f"program:{_safe(prog)}"
    rest = toks[1:]
    if isinstance(entry, Spec):
        return _check(prog, rest, entry)
    if isinstance(entry, Multi):
        return _check_multi(prog, rest, entry)
    return entry(rest)


def classify(command: object, table: Mapping[str, Entry] | None = None) -> EffectVerdict:
    """Lecture pure reconnue par la table fermée, ou effet (avec le motif du premier morceau refusé)."""
    if not isinstance(command, str) or not command.strip():
        return EffectVerdict(False, "empty")
    segs = segments(command)
    if segs is None:
        return EffectVerdict(False, "unparsable")
    tbl = READ_TABLE if table is None else table
    for seg in segs:
        why = _segment(seg, tbl)
        if why:
            return EffectVerdict(False, why)
    return EffectVerdict(True, None)


__all__ = ["NEVER_READ", "READ_TABLE", "EffectVerdict", "Multi", "Spec", "classify", "tokens", "words_reason"]
