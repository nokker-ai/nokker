"""nokker/tools/ssh_grammar.py — grammaire des commandes de LECTURE admises pendant une session de diagnostic
(docs/SSH-SESSION-CARD.md ; drapeau `local.ops.diag_session`).

Principe : la commande du modèle n'est JAMAIS passée telle quelle. Elle est découpée par un scanneur à nous (une seule
commande, aucun opérateur de shell hors guillemets, ni glob, ni `~`, ni variable, ni échappement), validée par UNE
fonction par commande (liste d'autorisation d'arguments : tout drapeau inconnu est refusé), puis RECONSTRUITE (argv
validé + préfixes sûrs ajoutés par nous, `shlex.join`). Un chemin est contrôlé deux fois : lexicalement ici, puis
RÉSOLU sur l'hôte (`realpath -e`) par le script que `remote_command` construit (un lien symbolique distant n'est pas
résolvable côté noyau).

Aucune entrée-sortie ici : fonctions pures, testables en tableau.
"""
from __future__ import annotations

import fnmatch
import re
import shlex
from dataclasses import dataclass

MAX_COMMAND_CHARS = 4000
MAX_TOKENS = 48
MAX_PATHS = 8
PATH_MARK = "@@P{}@@"
REFUSED_MARK = "nokker: path-refused"  # sur la sortie d'erreur du script distant, code de sortie 3
REFUSED_RC = 3

# Chemins refusés PAR DÉFAUT, non retirables : un motif `*` couvre aussi les `/` (comme `case` en sh et `fnmatch`).
# Chaque entrée refuse le chemin lui-même ET tout ce qui est dessous (`<motif>` et `<motif>/*`).
DEFAULT_PATHS_DENY = (
    "/root/.config", "/root/.ssh", "/root/.gnupg", "*/.env*", "/etc/shadow*", "/etc/gshadow*", "/etc/ssh",
    "/etc/sudoers*", "/etc/ssl/private", "/proc/*/environ", "/proc/*/mem", "/sys/kernel/security",
    "*/secret*", "*/vault*", "*/openbao*", "*.pem", "*.key", "*/id_*", "*.sql", "*.dump", "*.bak",
    "*/.ssh", "*/.gnupg", "*/.aws", "*/.kube", "*/.docker",
)
# Chemins admis par défaut (préfixes de dossier ou fichiers exacts) ; la liste de l'opérateur s'AJOUTE.
DEFAULT_PATHS_ALLOW = (
    "/var/log", "/etc/os-release", "/etc/hostname", "/proc/meminfo", "/proc/cpuinfo", "/proc/loadavg",
    "/proc/uptime", "/proc/mounts",
)
_CFG_PATH_CHARS = re.compile(r"[A-Za-z0-9_./*@+-]{1,200}")
_PATH_CHARS = re.compile(r"/[A-Za-z0-9_./@+-]{0,299}")

# Commandes refusées nommément (message plus clair) ; tout ce qui n'est pas dans `COMMANDS` l'est de toute façon.
DENIED_NAMES = frozenset({
    "find", "less", "vim", "vi", "nano", "more", "man", "awk", "sed", "xargs", "env", "sudo", "su", "bash", "sh",
    "python", "python3", "curl", "wget", "ssh", "scp", "rsync", "nc", "rm", "mv", "cp", "kill", "tee", "chmod", "dd",
    "mount",
})


class Refused(Exception):
    """Commande refusée par la grammaire : `code` stable (table de textes `ssh_session_texts.REFUSALS`), `detail` court
    (un nom de drapeau, une valeur du modèle : jamais un secret du noyau)."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}")
        self.code, self.detail = code, detail[:80]


@dataclass(frozen=True)
class Policy:
    """Chemins du diagnostic : défauts non retirables + listes de l'opérateur (qui s'ajoutent)."""

    allow: tuple[str, ...] = DEFAULT_PATHS_ALLOW
    deny: tuple[str, ...] = DEFAULT_PATHS_DENY
    db_allow: tuple[str, ...] = ()

    def deny_patterns(self) -> tuple[str, ...]:
        out: list[str] = []
        for e in self.deny:
            for p in (e.rstrip("/") or "/", e.rstrip("/") + "/*"):
                if p not in out:
                    out.append(p)
        return tuple(out)

    def allow_patterns(self) -> tuple[str, ...]:
        out: list[str] = []
        for e in self.allow:
            base = e.rstrip("/") or "/"
            for p in (base, base + "/*"):
                if p not in out:
                    out.append(p)
        return tuple(out)

    def db_patterns(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(e.rstrip("/") for e in self.db_allow if e.rstrip("/")))


def check_config_path(entry: object, *, allow: bool) -> str:
    """Une entrée de configuration ; `ValueError` sinon (erreur de configuration = arrêt au démarrage)."""
    if not isinstance(entry, str) or not _CFG_PATH_CHARS.fullmatch(entry):
        raise ValueError(f"chemin de configuration invalide : {entry!r}")
    if ".." in entry.split("/") or "//" in entry:
        raise ValueError(f"chemin de configuration invalide (« .. » ou « // ») : {entry!r}")
    if allow and (not entry.startswith("/") or "*" in entry):
        raise ValueError(f"chemin admis : absolu, sans motif : {entry!r}")
    if not allow and not entry.startswith(("/", "*")):
        raise ValueError(f"chemin refusé : absolu ou motif en `*` : {entry!r}")
    return entry


def lexical_path(raw: str, policy: Policy, *, kind: str = "f") -> str:
    """Normalisation LEXICALE d'un chemin du modèle (refus de `..`, `~`, `$`, globs, chemins relatifs, caractères
    inattendus), puis contrôle contre `paths_deny` et `paths_allow` (ou `db_allow`) sur le texte donné. Rend le chemin
    normalisé. Le contrôle sur le chemin RÉSOLU se fait sur l'hôte."""
    if not isinstance(raw, str) or not raw:
        raise Refused("bad_path", "vide")
    if not raw.startswith("/") or not _PATH_CHARS.fullmatch(raw):  # relatif, `~`, `$`, glob, caractère inattendu
        raise Refused("bad_path", raw[:40])
    parts = raw.split("/")[1:]
    if parts and parts[-1] == "":  # un seul « / » final toléré
        parts = parts[:-1]
    if any(p in ("", ".", "..") for p in parts):
        raise Refused("bad_path", raw[:40])
    norm = "/" + "/".join(parts)
    for pat in policy.deny_patterns():
        if fnmatch.fnmatchcase(norm, pat):
            raise Refused("path_denied", norm)
    pats = policy.db_patterns() if kind == "d" else policy.allow_patterns()
    if not any(fnmatch.fnmatchcase(norm, p) for p in pats):
        raise Refused("path_not_allowed", norm)
    return norm


# Formes admises montrées au modèle après un refus d'une famille connue : commandes LITTÉRALES (jamais traduites), sans `<` ni
# `>` (la grammaire les refuse) ; le placeholder est un mot en majuscules. Chaque forme DOIT passer `validate` (test).
ADMITTED_FORMS = {
    "ps": "ps -eo pid,rss,etime,comm",
    "docker_inspect": "docker inspect --format '{{.State.Status}}' NOM_DU_CONTENEUR",
    "systemctl_failed": "systemctl list-units --state=failed --no-pager",
    "dmesg": "journalctl -k -n 100 --no-pager",
}
_NO_FORM = {"empty", "too_long", "non_ascii", "control_char", "shell_syntax", "quote"}  # chaînes, syntaxe : pas de forme


def admitted_form(command: str, code: str) -> str | None:
    """La forme admise de la famille de la commande refusée, ou None (famille inconnue, ou refus de syntaxe/chaîne)."""
    if code in _NO_FORM:
        return None
    t = str(command).split()
    if not t:
        return None
    if t[0] == "ps":
        return ADMITTED_FORMS["ps"]
    if t[:2] == ["docker", "inspect"]:
        return ADMITTED_FORMS["docker_inspect"]
    if t[0] == "systemctl" and "--failed" in t:
        return ADMITTED_FORMS["systemctl_failed"]
    if t[0] == "dmesg":
        return ADMITTED_FORMS["dmesg"]
    return None


_COMPOUND_OPS = frozenset({"|", "||", "&&", ";"})
_STDIN_FILTERS = ("grep", "head", "tail")


def _read_piece(seg: str, policy: Policy, after_pipe: bool) -> bool:
    """Un morceau d'une commande composée est-il une LECTURE ? Admis par la grammaire telle quelle, ou d'une famille connue
    (`admitted_form`), ou, APRÈS un tube seulement, un filtre `grep`/`head`/`tail` qui ne lui manque que le fichier (l'entrée
    est le tube : il passerait avec un fichier admis). Tout autre morceau (`tee`, `sh`, `bash`, `xargs`, redirection, écriture,
    inconnu) : non."""
    try:
        validate(seg, policy)
        return True
    except Refused as e:
        if admitted_form(seg, e.code):
            return True
        if after_pipe and e.code == "missing_arg" and seg.split()[0] in _STDIN_FILTERS:
            try:
                validate(seg + " /var/log/syslog", Policy())
                return True
            except Refused:
                return False
        return False


def compound_reads(command: str, policy: Policy) -> bool:
    """Commande composée (`;`, `&&`, `||`, `|`) dont CHAQUE morceau est une lecture (`_read_piece`) : seule celle-là reçoit le
    refus « une commande par appel ». Un morceau qui peut écrire, une redirection, un opérateur autre (`&`, `|&`, retour à la
    ligne), une citation ouverte : False (la carte, jamais une invitation à découper une écriture)."""
    from nokker.qa import command_pieces as cp

    segs, ops = cp.segments(command), cp.operators(command)
    if not segs or ops is None or len(segs) < 2 or len(ops) != len(segs) - 1 or not set(ops) <= _COMPOUND_OPS:
        return False
    return all(_read_piece(seg, policy, i > 0 and ops[i - 1] == "|") for i, seg in enumerate(segs))


# ── scanneur ──
_UNQUOTED_FORBIDDEN = frozenset(";&|<>$`(){}\\*?[]#!")  # `~` : voir `tokenize` (refusé en tête de mot)


def tokenize(command: object) -> list[str]:
    """Découpe en mots, sans interprétation. ASCII imprimable seulement (espace et tabulation comme séparateurs hors
    guillemets) ; hors guillemets, aucun opérateur de shell, glob, `~`, variable, échappement ; entre guillemets
    simples tout est littéral ; entre guillemets doubles, ni `$`, ni accent grave, ni `\\`, ni `!`. Les opérateurs
    entre guillemets sont inertes : la commande est reconstruite et re-protégée, jamais rejouée telle quelle."""
    if not isinstance(command, str) or not command.strip():
        raise Refused("empty")
    if len(command) > MAX_COMMAND_CHARS:
        raise Refused("too_long")
    for ch in command:
        o = ord(ch)
        if o > 126:
            raise Refused("non_ascii")
        if (o < 32 and ch != "\t") or o == 127:
            raise Refused("control_char")
    tokens: list[str] = []
    cur: list[str] = []
    have = False
    quote = ""
    for ch in command:
        if quote == "'":
            if ch == "'":
                quote = ""
            else:
                cur.append(ch)
        elif quote == '"':
            if ch == '"':
                quote = ""
            elif ch in "$`\\!":
                raise Refused("shell_syntax", ch)
            else:
                cur.append(ch)
        elif ch in " \t":
            if have:
                tokens.append("".join(cur))
                cur, have = [], False
        elif ch in "'\"":
            quote, have = ch, True
        elif ch in _UNQUOTED_FORBIDDEN or (ch == "~" and not have):  # `~` en tête de mot : développement du dossier perso
            raise Refused("shell_syntax", ch)
        else:
            cur.append(ch)
            have = True
    if quote:
        raise Refused("quote")
    if have:
        tokens.append("".join(cur))
    if not tokens:
        raise Refused("empty")
    if len(tokens) > MAX_TOKENS:
        raise Refused("too_many_args")
    if any("@@" in t for t in tokens):  # nos marqueurs de chemin : jamais fournis par le modèle
        raise Refused("bad_value", "@@")
    return tokens


# ── options ──
@dataclass(frozen=True)
class Flag:
    kind: str                      # "b" booléen ; "v" valeur obligatoire ; "o" valeur facultative (forme `--x=v` seule)
    check: object = None           # callable(str) -> str (valeur normalisée) pour "v"/"o"
    neg_ok: bool = False           # la valeur peut commencer par « - » (ex. `--since -1h`)


def _int(lo: int, hi: int):
    def check(v: str) -> str:
        if not re.fullmatch(r"[0-9]{1,9}", v) or not lo <= int(v) <= hi:
            raise Refused("bad_value", v)
        return str(int(v))
    return check


def _rx(pattern: str, limit: int = 100):
    rx = re.compile(pattern)

    def check(v: str) -> str:
        if len(v) > limit or not rx.fullmatch(v):
            raise Refused("bad_value", v)
        return v
    return check


def _enum(*choices: str):
    def check(v: str) -> str:
        if v not in choices:
            raise Refused("bad_value", v)
        return v
    return check


def _text(limit: int = 200):
    """Motif libre (grep, --grep) : ASCII imprimable, sans NUL ni retour à la ligne (déjà garanti), borné."""
    def check(v: str) -> str:
        if not v or len(v) > limit:
            raise Refused("bad_value", v)
        return v
    return check


B = Flag("b")


def _parse(args: list[str], flags: dict[str, Flag], *, dd: bool = False, numeric: tuple[int, int] | None = None
           ) -> tuple[list[tuple[str, str | None]], list[str], bool]:
    """(options dans l'ordre, opérandes, `--` vu). Options longues `--x=v` ou `--x v` ; courtes seules ou groupées
    (`-lah`, `-eo pid`, `-n50`) ; tout inconnu est refusé. `numeric` : forme `-NN` (tail, head, git log)."""
    opts: list[tuple[str, str | None]] = []
    operands: list[str] = []
    seen_dd = False
    i = 0
    while i < len(args):
        t = args[i]
        i += 1
        if seen_dd:
            operands.append(t)
            continue
        if t == "--":
            if not dd:
                raise Refused("bad_flag", "--")
            seen_dd = True
            continue
        if t.startswith("--"):
            name, eq, val = t.partition("=")
            f = flags.get(name)
            if f is None:
                raise Refused("bad_flag", name)
            if f.kind == "b":
                if eq:
                    raise Refused("bad_flag", name)
                opts.append((name, None))
            elif f.kind == "o":
                opts.append((name, f.check(val) if eq else None))  # type: ignore[operator]
            else:
                if not eq:
                    if i >= len(args) or (args[i].startswith("-") and not f.neg_ok):
                        raise Refused("missing_arg", name)
                    val, i = args[i], i + 1
                elif val == "":
                    raise Refused("missing_arg", name)
                opts.append((name, f.check(val)))  # type: ignore[operator]
            continue
        if t.startswith("-") and len(t) > 1:
            if numeric is not None and t[1:].isdigit():
                lo, hi = numeric
                opts.append(("-n", _int(lo, hi)(t[1:])))
                continue
            j = 1
            while j < len(t):
                c = "-" + t[j]
                f = flags.get(c)
                if f is None or f.kind == "o":
                    raise Refused("bad_flag", t if len(t) < 30 else t[:30])
                if f.kind == "b":
                    opts.append((c, None))
                    j += 1
                    continue
                rest = t[j + 1:]
                if rest:
                    val = rest
                elif i < len(args) and (not args[i].startswith("-") or f.neg_ok):
                    val, i = args[i], i + 1
                else:
                    raise Refused("missing_arg", c)
                opts.append((c, f.check(val)))  # type: ignore[operator]
                break
            continue
        if t == "-":
            raise Refused("bad_operand", "-")
        operands.append(t)
    return opts, operands, seen_dd


def _emit(opts: list[tuple[str, str | None]]) -> list[str]:
    """Options reconstruites : `--x=v` pour une longue, `-x v` pour une courte."""
    out: list[str] = []
    for name, val in opts:
        if val is None:
            out.append(name)
        elif name.startswith("--"):
            out.append(f"{name}={val}")
        else:
            out += [name, val]
    return out


def _only(opts: list[tuple[str, str | None]], allowed: set[str], where: str) -> None:
    for name, _ in opts:
        if name not in allowed:
            raise Refused("bad_flag", f"{name} ({where})")


def _once(opts: list[tuple[str, str | None]], *names: str) -> None:
    seen = [n for n, _ in opts if n in names]
    if len(seen) != len(set(seen)):
        raise Refused("bad_flag", "répété")


# ── résultat ──
@dataclass(frozen=True)
class Admitted:
    """Commande admise : `argv` reconstruit (les chemins y sont des marqueurs `@@P<i>@@`), `paths` = (chemin normalisé,
    nature) dans l'ordre ; nature `f` fichier ou dossier, `d` base sqlite, `r` dépôt (dossier courant, sans marqueur)."""

    name: str
    argv: tuple[str, ...]
    paths: tuple[tuple[str, str], ...] = ()
    chdir: bool = False
    env: tuple[tuple[str, str], ...] = ()

    def display(self) -> str:
        """La commande reconstruite, chemins en clair (pour le fil, le journal et l'événement : jamais rejouée)."""
        real = [p for p, k in self.paths if k != "r"]
        out, n = [], 0
        for a in self.argv:
            if re.fullmatch(r"@@P[0-9]+@@", a):
                out.append(real[n])
                n += 1
            else:
                out.append(a)
        return shlex.join(out)


class _Builder:
    def __init__(self, policy: Policy) -> None:
        self.policy = policy
        self.paths: list[tuple[str, str]] = []
        self.marks = 0

    def path(self, raw: str, kind: str = "f") -> str:
        if len(self.paths) >= MAX_PATHS:
            raise Refused("too_many_args", "chemins")
        norm = lexical_path(raw, self.policy, kind=kind)
        self.paths.append((norm, kind))
        if kind == "r":
            return ""
        self.marks += 1
        return PATH_MARK.format(self.marks)


def _units(operands: list[str], lo: int, hi: int) -> list[str]:
    if not lo <= len(operands) <= hi:
        raise Refused("missing_arg" if len(operands) < lo else "too_many_args", "unité")
    chk = _rx(r"[A-Za-z0-9@:_][A-Za-z0-9@:_.-]{0,99}")
    return [chk(u) for u in operands]


_NAME = _rx(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}")
_TIME = _rx(r"[-+]?[A-Za-z0-9][A-Za-z0-9 :.+_-]{0,40}", 41)


# ── une fonction par commande ──
def _journalctl(args: list[str], b: _Builder) -> Admitted:
    flags = {
        "-u": Flag("v", _rx(r"[A-Za-z0-9@:_][A-Za-z0-9@:_.-]{0,99}")), "--unit": Flag("v", _rx(r"[A-Za-z0-9@:_][A-Za-z0-9@:_.-]{0,99}")),
        "-n": Flag("v", _int(1, 10000)), "--lines": Flag("v", _int(1, 10000)),
        "--since": Flag("v", _TIME, True), "--until": Flag("v", _TIME, True),
        "-p": Flag("v", _rx(r"(?:[0-7]|emerg|alert|crit|err|warning|notice|info|debug)(?:\.\.(?:[0-7]|emerg|alert|crit|err|warning|notice|info|debug))?")),
        "--priority": Flag("v", _rx(r"(?:[0-7]|emerg|alert|crit|err|warning|notice|info|debug)(?:\.\.(?:[0-7]|emerg|alert|crit|err|warning|notice|info|debug))?")),
        "-o": Flag("v", _enum("short", "short-iso", "cat", "json")), "--output": Flag("v", _enum("short", "short-iso", "cat", "json")),
        "-b": B, "--boot": Flag("o", _rx(r"-?[0-9]{1,3}")), "-k": B, "--dmesg": B, "--no-pager": B,
        "-g": Flag("v", _text()), "--grep": Flag("v", _text()),
    }
    opts, operands, _ = _parse(args, flags)
    if operands:
        raise Refused("bad_operand", operands[0])
    opts = [o for o in opts if o[0] != "--no-pager"]
    _once(opts, "-u", "--unit", "-n", "--lines", "--since", "--until", "-p", "--priority", "-o", "--output", "-g",
          "--grep", "-b", "--boot")
    return Admitted("journalctl", ("journalctl", "--no-pager", *_emit(opts)))


_PROPS = frozenset({"ActiveState", "SubState", "MainPID", "ExecMainStatus", "ExecMainPID", "NRestarts",
                    "ActiveEnterTimestamp", "ActiveExitTimestamp", "InactiveEnterTimestamp", "LoadState",
                    "UnitFileState", "Description", "Result", "MemoryCurrent", "CPUUsageNSec", "TasksCurrent", "Id",
                    "Type", "Restart"})


def _props(v: str) -> str:
    items = v.split(",")
    if not 1 <= len(items) <= 12 or any(p not in _PROPS for p in items):
        raise Refused("bad_value", v)
    return ",".join(items)


def _systemctl(args: list[str], b: _Builder) -> Admitted:
    flags = {
        "--no-pager": B, "-n": Flag("v", _int(1, 1000)), "--lines": Flag("v", _int(1, 1000)), "-l": B, "--full": B,
        "--no-legend": B, "-p": Flag("v", _props), "--property": Flag("v", _props), "-a": B, "--all": B,
        "-t": Flag("v", _enum("service", "socket", "timer", "mount", "target", "path")),
        "--type": Flag("v", _enum("service", "socket", "timer", "mount", "target", "path")),
        "--state": Flag("v", _enum("running", "failed", "active", "inactive", "exited", "dead", "enabled", "disabled")),
        "--failed": B,
    }
    opts, operands, _ = _parse(args, flags)
    if not operands:
        raise Refused("missing_arg", "sous-commande")
    sub, rest = operands[0], operands[1:]
    opts = [o for o in opts if o[0] != "--no-pager"]
    _once(opts, *flags)
    names = {n for n, _ in opts}
    if sub == "status":
        _only(opts, {"-n", "--lines", "-l", "--full"}, sub)
        units = _units(rest, 1, 5)
    elif sub == "show":
        _only(opts, {"-p", "--property"}, sub)
        if not names & {"-p", "--property"}:
            raise Refused("missing_arg", "-p")
        units = _units(rest, 1, 5)
    elif sub == "list-units":
        _only(opts, {"-t", "--type", "--state", "--failed", "-a", "--all", "--no-legend"}, sub)
        units = _units(rest, 0, 0)
    elif sub == "list-timers":  # minuteries : unité, dernier et prochain passage ; aucun argument
        _only(opts, {"-a", "--all", "--no-legend"}, sub)
        units = _units(rest, 0, 0)
    elif sub in ("is-active", "is-failed"):
        _only(opts, set(), sub)
        units = _units(rest, 1, 5)
    else:
        raise Refused("bad_operand", sub)
    return Admitted("systemctl", ("systemctl", "--no-pager", sub, *_emit(opts), *units))


_INSPECT_FIELDS = (".Name", ".Id", ".State.Status", ".State.Running", ".State.StartedAt", ".State.FinishedAt",
                   ".State.ExitCode", ".State.OOMKilled", ".State.Restarting", ".State.Pid", ".State.Health.Status",
                   ".Config.Image", ".HostConfig.RestartPolicy.Name", ".Created", ".RestartCount")
_TMPL = re.compile(r"\{\{ ?(\.[A-Za-z.]+) ?\}\}")


def _format(v: str) -> str:
    """`docker inspect --format` : du texte littéral et des champs `{{.Champ}}` de la liste admise, rien d'autre
    (jamais `.Config.Env`, `.Config.Cmd`, `.Args`, `.HostConfig.Binds`, `json`, `range`, `index`, `printf`…)."""
    if not v or len(v) > 300:
        raise Refused("bad_value", v)
    fields = _TMPL.findall(v)
    if not fields or any(f not in _INSPECT_FIELDS for f in fields):
        raise Refused("bad_value", v)
    rest = _TMPL.sub("", v)
    if "{" in rest or "}" in rest:
        raise Refused("bad_value", v)
    return v


_DOCKER_PS_FIELDS = frozenset({".Names", ".Image", ".Status", ".Ports"})  # jamais `.Command` (arguments, parfois des secrets)
_TMPL_PS = re.compile(r"\{\{(\.[A-Za-z]+)\}\}")


def _format_ps(v: str) -> str:
    """`docker ps --format` : `table ` facultatif, champs `{{.Names}}` `{{.Image}}` `{{.Status}}` `{{.Ports}}` séparés par des espaces,
    des `\\t` écrits (deux caractères), `,` `|` `:` `-`. Rien d'autre (jamais `.Command`, `.ID` libre, `json`, `printf`)."""
    body = v[len("table "):] if v.startswith("table ") else v
    fields = _TMPL_PS.findall(body)
    if not fields or len(v) > 200 or any(f not in _DOCKER_PS_FIELDS for f in fields):
        raise Refused("bad_value", v[:60])
    rest = _TMPL_PS.sub("", body).replace("\\t", "")
    if not re.fullmatch(r"[ ,|:-]*", rest):
        raise Refused("bad_value", v[:60])
    return v


def _df(args: list[str], b: _Builder) -> Admitted:
    """`df` sur le système de fichiers qui contient UN point de montage donné (absolu, sans `..` ni motif, hors chemins refusés).
    La sortie ne dit que des tailles : pas de liste blanche de chemins, mais jamais un chemin refusé par défaut."""
    flags = {"-h": B, "-H": B, "-T": B, "-i": B, "-P": B, "-k": B, "--total": B, "-l": B}
    opts, operands, _ = _parse(args, flags, dd=True)
    _once(opts, *flags)
    if len(operands) > 1:
        raise Refused("too_many_args", "point de montage")
    if operands:
        raw = operands[0]
        if not raw.startswith("/") or not _PATH_CHARS.fullmatch(raw) or any(p in (".", "..") for p in raw.split("/")[1:-1]):
            raise Refused("bad_path", raw[:40])
        norm = "/" + "/".join(x for x in raw.split("/") if x)
        if any(fnmatch.fnmatchcase(norm, pat) for pat in b.policy.deny_patterns()):
            raise Refused("path_denied", norm)
        return Admitted("df", ("df", *_emit(opts), "--", norm))
    return Admitted("df", ("df", *_emit(opts)))


_PS_FIELDS = ("pid", "ppid", "user", "etime", "%cpu", "%mem", "rss", "vsz", "stat", "comm", "nlwp")
_DOCKER_FORMAT_PS = "{{.Names}}\t{{.Image}}\t{{.Status}}\t{{.Ports}}"


def _docker(args: list[str], b: _Builder) -> Admitted:
    if not args:
        raise Refused("missing_arg", "sous-commande")
    sub, rest = args[0], args[1:]
    filt = Flag("v", _rx(r"(?:name|status|health|ancestor|id|since|before)=[A-Za-z0-9_.:/-]{1,80}"))
    if sub == "ps":
        flags = {"-a": B, "--all": B, "-q": B, "--quiet": B, "--filter": filt, "-f": filt, "--format": Flag("v", _format_ps)}
        opts, operands, _ = _parse(rest, flags)
        if operands:
            raise Refused("bad_operand", operands[0])
        _once(opts, "--format")
        quiet = any(n in ("-q", "--quiet") for n, _ in opts)
        if quiet and any(n == "--format" for n, _ in opts):
            raise Refused("bad_flag", "--format avec -q")
        extra = ["--format", _DOCKER_FORMAT_PS] if not quiet and not any(n == "--format" for n, _ in opts) else []
        return Admitted("docker", ("docker", "ps", *_emit(opts), *extra))
    if sub == "logs":
        flags = {"--tail": Flag("v", _int(1, 10000)), "-n": Flag("v", _int(1, 10000)),
                 "--since": Flag("v", _TIME), "--until": Flag("v", _TIME), "-t": B, "--timestamps": B}
        opts, operands, _ = _parse(rest, flags)
        if len(operands) != 1:
            raise Refused("missing_arg" if not operands else "too_many_args", "conteneur")
        opts = [("--tail", v) if n == "-n" else (n, v) for n, v in opts]
        _once(opts, "--tail", "--since", "--until")
        if not any(n == "--tail" for n, _ in opts):
            opts.append(("--tail", "1000"))
        return Admitted("docker", ("docker", "logs", *_emit(opts), _NAME(operands[0])))
    if sub == "inspect":
        flags = {"--format": Flag("v", _format), "-f": Flag("v", _format)}
        opts, operands, _ = _parse(rest, flags)
        if not any(n in ("--format", "-f") for n, _ in opts):
            raise Refused("missing_arg", "--format")
        _once(opts, "--format", "-f")
        if not 1 <= len(operands) <= 10:
            raise Refused("missing_arg" if not operands else "too_many_args", "conteneur")
        opts = [("--format", v) if n == "-f" else (n, v) for n, v in opts]
        return Admitted("docker", ("docker", "inspect", *_emit(opts), "--type=container", *[_NAME(o) for o in operands]))
    if sub == "images":  # images locales : dépôt, étiquette, taille ; format imposé par nous, aucune option
        opts, operands, _ = _parse(rest, {})
        if operands:
            raise Refused("bad_operand", operands[0])
        return Admitted("docker", ("docker", "images", "--format", "{{.Repository}}\t{{.Tag}}\t{{.Size}}"))
    if sub == "system":  # `docker system df` seulement (jamais -v : il liste conteneurs et volumes)
        if rest != ["df"]:
            raise Refused("bad_operand", rest[0] if rest else sub)
        return Admitted("docker", ("docker", "system", "df"))
    if sub == "stats":
        flags = {"--no-stream": B, "-a": B, "--all": B}
        opts, operands, _ = _parse(rest, flags)
        if not any(n == "--no-stream" for n, _ in opts):
            raise Refused("missing_arg", "--no-stream")
        if len(operands) > 10:
            raise Refused("too_many_args", "conteneur")
        return Admitted("docker", ("docker", "stats", *_emit(opts), *[_NAME(o) for o in operands]))
    raise Refused("bad_operand", sub)


def _simple(name: str, flags: dict[str, Flag]):
    def fn(args: list[str], b: _Builder) -> Admitted:
        opts, operands, _ = _parse(args, flags)
        if operands:
            raise Refused("bad_operand", operands[0])
        _once(opts, *flags)
        return Admitted(name, (name, *_emit(opts)))
    return fn


def _du(args: list[str], b: _Builder) -> Admitted:
    flags = {"-h": B, "-s": B, "-x": B, "--max-depth": Flag("v", _int(0, 5))}
    opts, operands, _ = _parse(args, flags, dd=True)
    _once(opts, *flags)
    if not 1 <= len(operands) <= MAX_PATHS:
        raise Refused("missing_arg" if not operands else "too_many_args", "chemin")
    return Admitted("du", ("du", *_emit(opts), "--", *[b.path(o) for o in operands]), tuple(b.paths))


def _ls(args: list[str], b: _Builder) -> Admitted:
    flags = {"-l": B, "-a": B, "-h": B, "-1": B, "-t": B}
    opts, operands, _ = _parse(args, flags, dd=True)
    if not 1 <= len(operands) <= MAX_PATHS:
        raise Refused("missing_arg" if not operands else "too_many_args", "chemin")
    return Admitted("ls", ("ls", *_emit(opts), "--", *[b.path(o) for o in operands]),
                    tuple(b.paths))


def _stat(args: list[str], b: _Builder) -> Admitted:
    opts, operands, _ = _parse(args, {}, dd=True)
    if not 1 <= len(operands) <= MAX_PATHS:
        raise Refused("missing_arg" if not operands else "too_many_args", "chemin")
    return Admitted("stat", ("stat", "--", *[b.path(o) for o in operands]), tuple(b.paths))


def _cat(args: list[str], b: _Builder) -> Admitted:
    opts, operands, _ = _parse(args, {"-n": B}, dd=True)
    if not 1 <= len(operands) <= MAX_PATHS:
        raise Refused("missing_arg" if not operands else "too_many_args", "chemin")
    return Admitted("cat", ("cat", *_emit(opts), "--", *[b.path(o) for o in operands]), tuple(b.paths))


def _head_tail(name: str):
    def fn(args: list[str], b: _Builder) -> Admitted:
        flags = {"-n": Flag("v", _int(1, 100000)), "--lines": Flag("v", _int(1, 100000)),
                 "-c": Flag("v", _int(1, 10_000_000)), "--bytes": Flag("v", _int(1, 10_000_000))}
        opts, operands, _ = _parse(args, flags, dd=True, numeric=(1, 100000))
        _once(opts, *flags)
        names = {n for n, _ in opts}
        if names & {"-n", "--lines"} and names & {"-c", "--bytes"}:
            raise Refused("bad_flag", "-n et -c")
        if not 1 <= len(operands) <= MAX_PATHS:
            raise Refused("missing_arg" if not operands else "too_many_args", "chemin")
        return Admitted(name, (name, *_emit(opts), "--", *[b.path(o) for o in operands]), tuple(b.paths))
    return fn


def _grep(args: list[str], b: _Builder) -> Admitted:
    n100 = Flag("v", _int(0, 100))
    flags = {"-n": B, "-i": B, "-E": B, "-F": B, "-c": B, "-m": Flag("v", _int(1, 10000)), "-A": n100, "-B": n100,
             "-C": n100}
    opts, operands, _ = _parse(args, flags, dd=True)
    _once(opts, "-m", "-A", "-B", "-C")
    if len(operands) < 2:
        raise Refused("missing_arg", "motif et fichier (pas de stdin)")
    if len(operands) - 1 > MAX_PATHS:
        raise Refused("too_many_args", "chemin")
    pattern = _text()(operands[0])
    if {"-E", "-F"} <= {n for n, _ in opts}:
        raise Refused("bad_flag", "-E et -F")
    return Admitted("grep", ("grep", "-I", *_emit(opts), "-e", pattern, "--", *[b.path(o) for o in operands[1:]]),
                    tuple(b.paths))


_PRAGMAS = frozenset({"table_info", "table_xinfo", "table_list", "index_list", "index_info", "index_xinfo",
                      "foreign_key_list", "database_list", "schema_version", "user_version", "integrity_check",
                      "quick_check", "page_count", "page_size", "freelist_count", "collation_list", "compile_options"})
_SQL_FORBIDDEN = re.compile(
    r"\b(attach|detach|vacuum|load_extension|readfile|writefile|edit|fts3_tokenizer|insert|update|delete|replace|"
    r"create|drop|alter|reindex|analyze|begin|commit|rollback|savepoint|release)\b|zipfile|fileio", re.I)


def _sql(query: str) -> str:
    """Une seule instruction de LECTURE : SELECT [WITH…], EXPLAIN [QUERY PLAN] SELECT, ou un PRAGMA de lecture. En cas
    de doute, refus (un mot d'écriture dans un littéral est refusé aussi)."""
    q = query.strip()
    if q.endswith(";"):
        q = q[:-1].rstrip()
    if not q or len(q) > 2000:
        raise Refused("sql_refused", "vide ou trop long")
    if q.startswith(".") or ";" in q or "--" in q or "/*" in q or "*/" in q:
        raise Refused("sql_refused", "commande point, plusieurs instructions ou commentaire")
    if _SQL_FORBIDDEN.search(q):
        raise Refused("sql_refused", "mot d'écriture ou fonction de fichier")
    m = re.match(r"(?is)(explain\s+(?:query\s+plan\s+)?)?(select|with|pragma)\b\s*(.*)", q)
    if m is None:
        raise Refused("sql_refused", "pas une lecture")
    if m.group(2).lower() == "pragma":
        if "=" in q:
            raise Refused("sql_refused", "pragma d'écriture")
        name = re.match(r"[A-Za-z_]+", m.group(3))
        if name is None or name.group(0).lower() not in _PRAGMAS:
            raise Refused("sql_refused", "pragma non admis")
    return q


def _sqlite3(args: list[str], b: _Builder) -> Admitted:
    flags = {"-readonly": B, "-header": B, "-noheader": B, "-csv": B, "-column": B, "-line": B, "-json": B, "-list": B}
    # les options de sqlite3 n'ont qu'un tiret : le scanneur de drapeaux courts ne s'applique pas
    opts: list[str] = []
    operands: list[str] = []
    for t in args:
        if t.startswith("-") and not operands:
            if t not in flags:
                raise Refused("bad_flag", t)
            opts.append(t)
        else:
            operands.append(t)
    if "-readonly" not in opts:
        raise Refused("missing_arg", "-readonly")
    if len(set(opts)) != len(opts):
        raise Refused("bad_flag", "répété")
    if len(operands) != 2:
        raise Refused("missing_arg" if len(operands) < 2 else "too_many_args", "base et requête")
    query = _sql(operands[1])
    mark = b.path(operands[0], "d")
    shown = [o for o in opts if o != "-readonly"]
    return Admitted("sqlite3", ("sqlite3", "-readonly", "-batch", "-bail", "-init", "/dev/null", *shown, mark, query),
                    tuple(b.paths))


_GPU_FIELDS = ("name", "driver_version", "memory.total", "memory.used", "memory.free", "utilization.gpu",
               "utilization.memory", "temperature.gpu", "power.draw", "power.limit", "fan.speed", "index", "pstate",
               "clocks.sm", "clocks.mem")


def _gpu_query(v: str) -> str:
    items = v.split(",")
    if not 1 <= len(items) <= 15 or any(i not in _GPU_FIELDS for i in items):
        raise Refused("bad_value", v)
    return v


def _nvidia_smi(args: list[str], b: _Builder) -> Admitted:
    if args == ["-L"]:
        return Admitted("nvidia-smi", ("nvidia-smi", "-L"))
    if not args:
        return Admitted("nvidia-smi", ("nvidia-smi",))
    flags = {"--query-gpu": Flag("v", _gpu_query),
             "--format": Flag("v", _enum("csv", "csv,noheader", "csv,nounits", "csv,noheader,nounits"))}
    opts, operands, _ = _parse(args, flags)
    names = sorted(n for n, _ in opts)
    if operands or names != ["--format", "--query-gpu"]:
        raise Refused("bad_flag", "--query-gpu et --format=csv ensemble")
    return Admitted("nvidia-smi", ("nvidia-smi", *_emit(opts)))


def _xpu_smi(args: list[str], b: _Builder) -> Admitted:
    if not args or args[0] not in ("discovery", "stats"):
        raise Refused("bad_operand", args[0] if args else "")
    flags = {"-j": B, "-d": Flag("v", _int(0, 63))}
    opts, operands, _ = _parse(args[1:], flags)
    if operands:
        raise Refused("bad_operand", operands[0])
    _once(opts, *flags)
    if args[0] == "discovery" and any(n == "-d" for n, _ in opts):
        raise Refused("bad_flag", "-d")
    return Admitted("xpu-smi", ("xpu-smi", args[0], *_emit(opts)))


def _clinfo(args: list[str], b: _Builder) -> Admitted:
    if args != ["-l"]:
        raise Refused("bad_flag", " ".join(args)[:30] or "(aucun)")
    return Admitted("clinfo", ("clinfo", "-l"))


def _ps(args: list[str], b: _Builder) -> Admitted:
    def fields(v: str) -> str:
        items = v.split(",")
        if not 1 <= len(items) <= 11 or any(i not in _PS_FIELDS for i in items) or len(set(items)) != len(items):
            raise Refused("bad_value", v)
        return ",".join(items)

    def sort(v: str) -> str:
        if (v[1:] if v[:1] in "+-" else v) not in _PS_FIELDS:
            raise Refused("bad_value", v)
        return v

    flags = {"-e": B, "-o": Flag("v", fields), "--sort": Flag("v", sort, True)}
    opts, operands, _ = _parse(args, flags)
    if operands:
        raise Refused("bad_operand", operands[0])
    names = [n for n, _ in opts]
    if "-o" not in names:
        raise Refused("missing_arg", "-o <champs>")
    _once(opts, *flags)
    return Admitted("ps", ("ps", *_emit(opts)))


def _ss(args: list[str], b: _Builder) -> Admitted:
    if len(args) != 1 or not re.fullmatch(r"-[tulnp]{2,5}", args[0]):
        raise Refused("bad_flag", " ".join(args)[:30] or "(aucun)")
    letters = args[0][1:]
    if len(set(letters)) != len(letters) or not {"l", "n"} <= set(letters):
        raise Refused("bad_flag", args[0])
    return Admitted("ss", ("ss", args[0]))


_REV = _rx(r"[A-Za-z0-9_][A-Za-z0-9_./@^~-]{0,100}")
_PATHSPEC = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./@+-]{0,200}")
_GIT_EXCLUDES = tuple(f":(exclude,glob){p}" for p in (
    "**/.env*", "**/*.pem", "**/*.key", "**/id_*", "**/*.sql", "**/*.dump", "**/*.bak", "**/secret*/**",
    "**/vault*/**", "**/openbao*/**"))


def _git(args: list[str], b: _Builder) -> Admitted:
    if len(args) < 3 or args[0] != "-C":
        raise Refused("missing_arg", "git -C <dépôt> <sous-commande>")
    if ".git" in args[1].split("/"):  # le dépôt, pas son dossier interne
        raise Refused("bad_path", args[1][:40])
    b.path(args[1], "r")
    sub, rest = args[2], args[3:]
    time = Flag("v", _TIME, True)
    common_diff = {"--stat": B, "--shortstat": B, "--name-only": B, "--name-status": B, "--numstat": B, "-p": B,
                   "--patch": B, "--no-color": B}
    if sub == "log":
        flags = {**common_diff, "-n": Flag("v", _int(1, 1000)), "--max-count": Flag("v", _int(1, 1000)),
                 "--oneline": B, "--since": time, "--until": time, "--after": time, "--before": time,
                 "--author": Flag("v", _rx(r"[A-Za-z0-9 _.@<>+-]{1,60}")), "--grep": Flag("v", _text(100)),
                 "--graph": B, "--decorate": B, "--no-merges": B, "--merges": B, "--abbrev-commit": B,
                 "--first-parent": B, "--reverse": B,
                 "--pretty": Flag("v", _enum("oneline", "short", "medium", "full", "fuller", "reference")),
                 "--date": Flag("v", _enum("iso", "short", "relative", "local", "iso-strict", "default"))}
        numeric: tuple[int, int] | None = (1, 1000)
    elif sub == "show":
        flags = {**common_diff, "--oneline": B, "-s": B, "--no-patch": B, "--abbrev-commit": B,
                 "--pretty": Flag("v", _enum("oneline", "short", "medium", "full", "fuller", "reference"))}
        numeric = None
    elif sub == "diff":
        flags = {**common_diff, "--cached": B, "--staged": B, "--minimal": B, "--summary": B,
                 "-U": Flag("v", _int(0, 20))}
        numeric = None
    elif sub == "status":
        flags = {"-s": B, "--short": B, "-b": B, "--branch": B, "--porcelain": B}
        numeric = None
    else:
        raise Refused("bad_operand", sub)
    specs: list[str] = []
    if "--" in rest:  # pathspecs après `--` ; avant, des révisions
        cut = rest.index("--")
        rest, specs = rest[:cut], rest[cut + 1:]
    opts, revs, _ = _parse(rest, flags, numeric=numeric)
    _once(opts, "-n", "--max-count", "--since", "--until", "--after", "--before", "--author", "--grep", "--pretty",
          "--date", "-U")
    if sub == "status" and (revs or specs):
        raise Refused("bad_operand", (revs + specs)[0])
    if len(revs) > 3:
        raise Refused("too_many_args", "révisions")
    for r in revs:
        _REV(r)
    for sp in specs:
        if not _PATHSPEC.fullmatch(sp) or ".." in sp.split("/") or sp.startswith("/"):
            raise Refused("bad_path", sp)
        for pat in b.policy.deny_patterns():
            if fnmatch.fnmatchcase("/" + sp.rstrip("/"), pat):
                raise Refused("path_denied", sp)
    pre = ("git", "-c", "core.fsmonitor=false", "-c", "core.pager=cat", "--no-pager", sub)
    tail: tuple[str, ...] = ()
    if sub in ("log", "show", "diff"):
        pre += ("--no-ext-diff", "--no-textconv")
        tail = ("--", *(specs or ["."]), *_GIT_EXCLUDES)
    elif specs:
        raise Refused("bad_operand", specs[0])
    return Admitted("git", (*pre, *_emit(opts), *revs, *tail), tuple(b.paths), chdir=True,
                    env=(("GIT_OPTIONAL_LOCKS", "0"), ("GIT_TERMINAL_PROMPT", "0"), ("GIT_CONFIG_NOSYSTEM", "1")))


COMMANDS = {
    "journalctl": _journalctl,
    "systemctl": _systemctl,
    "docker": _docker,
    "df": _df,
    "nproc": _simple("nproc", {}),
    "lsblk": _simple("lsblk", {}),  # sans -f/-o : pas d'UUID ni d'étiquette
    "uname": _simple("uname", {"-a": B}),
    "sensors": _simple("sensors", {}),
    "hostname": _simple("hostname", {}),
    "du": _du,
    "free": _simple("free", {"-h": B, "-m": B, "-g": B, "-b": B, "-k": B, "-w": B, "-t": B, "--si": B}),
    "uptime": _simple("uptime", {"-p": B, "-s": B}),
    "ps": _ps,
    "ss": _ss,
    "ls": _ls,
    "stat": _stat,
    "cat": _cat,
    "head": _head_tail("head"),
    "tail": _head_tail("tail"),
    "grep": _grep,
    "sqlite3": _sqlite3,
    "clinfo": _clinfo,
    "xpu-smi": _xpu_smi,
    "nvidia-smi": _nvidia_smi,
    "git": _git,
}
COMMAND_NAMES = tuple(COMMANDS)


def validate(command: object, policy: Policy) -> Admitted:
    """Valide `command` ; rend la commande admise (argv reconstruit) ou lève `Refused`."""
    tokens = tokenize(command)
    name = tokens[0]
    fn = COMMANDS.get(name)
    if fn is None:
        raise Refused("denied_command" if name in DENIED_NAMES else "unknown_command", name[:40])
    return fn(tokens[1:], _Builder(policy))


# ── commande distante ──
def _case(patterns: tuple[str, ...]) -> str:
    for p in patterns:
        if not _CFG_PATH_CHARS.fullmatch(p):  # défense en profondeur : jamais un motif hors du jeu de caractères
            raise ValueError("motif de chemin invalide")
    return "|".join(patterns)


def remote_command(adm: Admitted, policy: Policy, timeout_s: int) -> str:
    """La commande distante, construite par le noyau : `timeout <n> argv…` si aucun chemin ne doit être résolu ; sinon
    UN seul appel `sh -c '<script>' _ <chemins> -- <argv>` dont le script résout chaque chemin avec `realpath -e --`,
    le compare à `paths_deny` PUIS à `paths_allow` (ou `db_allow` pour une base) sur le chemin RÉSOLU, remplace les
    marqueurs de l'argv par le chemin résolu (jamais celui du modèle), puis `exec`. Un chemin refusé : code 3."""
    timeout_s = max(1, int(timeout_s))
    if not adm.paths and not adm.env:
        return shlex.join(["timeout", "-k", "2", str(timeout_s), *adm.argv])
    deny, allow, db = _case(policy.deny_patterns()), _case(policy.allow_patterns()), policy.db_patterns()
    dbcase = _case(db) if db else ""
    lines = [
        f'refuse() {{ echo "{REFUSED_MARK}" >&2; exit {REFUSED_RC}; }}',
        'chk() { r=$(realpath -e -- "$1" 2>/dev/null) || refuse; case $r in *[[:cntrl:]]*) refuse;; esac',
        f'  case $r in {deny}) refuse;; esac',
        f'  case $2 in d) case $r in {dbcase or "@@none@@"}) ;; *) refuse;; esac;;',
        f'    *) case $r in {allow}) ;; *) refuse;; esac;; esac; }}',
    ]
    k = len(adm.paths)
    for i, (_, kind) in enumerate(adm.paths, 1):
        lines.append(f'chk "${i}" {"d" if kind == "d" else "f"}; r{i}=$r')
    lines.append(f"shift {k + 1}")  # les chemins du modèle et `--`
    marks = [f"@@P{i}@@" for i, (_, kind) in enumerate(adm.paths, 1) if kind != "r"]
    if marks:
        lines.append("n=$#; while [ \"$n\" -gt 0 ]; do a=$1; shift; case $a in")
        idx = 0
        for i, (_, kind) in enumerate(adm.paths, 1):
            if kind != "r":
                idx += 1
                lines.append(f"  @@P{idx}@@) a=$r{i};;")
        lines.append('esac; set -- "$@" "$a"; n=$((n-1)); done')
    if adm.chdir:
        repo = next(i for i, (_, kind) in enumerate(adm.paths, 1) if kind == "r")
        lines.append(f'cd -- "$r{repo}" || refuse')
    for name, value in adm.env:
        lines.append(f"export {name}={shlex.quote(value)}")
    lines.append(f'exec timeout -k 2 {timeout_s} "$@"')
    script = "\n".join(lines)
    return shlex.join(["sh", "-c", script, "_", *[p for p, _ in adm.paths], "--", *adm.argv])


__all__ = ["Admitted", "COMMANDS", "COMMAND_NAMES", "DEFAULT_PATHS_ALLOW", "DEFAULT_PATHS_DENY", "Policy", "REFUSED_MARK",
           "REFUSED_RC", "Refused", "check_config_path", "lexical_path", "remote_command", "tokenize", "validate"]
