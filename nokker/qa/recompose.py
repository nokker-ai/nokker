"""nokker/qa/recompose.py — ce qu'une commande de shell RECOMPOSE à partir de ses littéraux (mémoire de caviardage, §11.1).

Un modèle qui a vu un secret peut l'écrire DÉGUISÉ dans une commande réseau et laisser le shell le recomposer au moment
de l'envoi : `$(echo …Z… | tr -d Z)`, `cut -c…`, `cut -d… --output-delimiter=`, `paste`, `printf %s%s` / `%.4s`, `rev`,
`fold`, `sed s///` / `y///`, `awk` (champs, `gsub`, `substr`), variables (`A=…; $A$B`, `${A:2:5}`, `${A//Z/}`, `read`).
`forms(command)` rend les textes que la commande produit à partir de ce qu'elle ÉCRIT : chaque mot après expansion
(substitutions `$(…)`, accents graves, `<(…)`, variables, `$'…'`), la sortie de chaque étage de chaque tuyau. Ces textes
rejoignent les textes sortants de l'appel et passent par la MÊME forme canonique et le MÊME rapprochement par morceaux
(`redaction_memory.candidates_of`, `RedactionMemory.hit`) : pas un second moteur, une canonicalisation de plus.

Ce n'est pas un interpréteur : un sous-ensemble SANS effet. Aucun programme n'est lancé, aucun fichier lu (un argument
fichier ordinaire est inconnu : rien n'est supposé), aucune expression régulière arbitraire (`sed`/`awk` : motifs sans
groupe, alternative ni intervalle, deux quantificateurs au plus, texte borné). Un programme inconnu n'a pas de sortie
modélisée (ses mots restent des formes). Bornes : profondeur de substitution `MAX_DEPTH`, `MAX_FORMS` textes,
`MAX_CHARS` caractères par texte, `MAX_STEPS` commandes simples évaluées. Toute erreur : ce qui est déjà rassemblé (le
texte brut de la commande reste comparé de toute façon).
"""
from __future__ import annotations

import base64
import binascii
import re
import zlib
from typing import Any

MAX_DEPTH = 4       # substitutions imbriquées
MAX_FORMS = 256     # textes rendus par commande
MAX_CHARS = 16_384  # caractères par texte (comme `redaction_memory.MAX_TEXT`)
MAX_STEPS = 256     # commandes simples évaluées par commande
MAX_SET = 1_024     # caractères d'un ensemble `tr` déplié
MAX_REGEX_INPUT = 2_048  # texte soumis à un motif `sed`/`awk`
MAX_QUANTIFIERS = 2

_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_ASSIGN = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\+?=(.*)", re.S)
_REDIR = re.compile(r"\d*(?:<<<|<<-?|&>>?|>>|>&|<&|<>|>\||<|>)")
_OPS = ("&&", "||", "|&", ";;", "|", ";", "&", "\n", "(", ")")
_WRAPPERS = frozenset({"sudo", "command", "exec", "nohup", "time", "builtin", "doas", "nice", "stdbuf", "timeout"})
_DECLARE = frozenset({"export", "local", "declare", "readonly", "typeset"})


class _File(str):
    """Contenu d'une substitution de processus `<(…)` : un « fichier » que `cat`, `paste`, `cut`… lisent."""


# ─────────────────────────────── découpage ───────────────────────────────


def _end_paren(s: str, i: int) -> int:
    """`i` juste après une `(` ouvrante : indice après la `)` correspondante (guillemets respectés) ; fin sinon."""
    depth, n = 1, len(s)
    while i < n:
        c = s[i]
        if c == "\\":
            i += 2
            continue
        if c == "'":
            j = s.find("'", i + 1)
            i = n if j < 0 else j + 1
            continue
        if c == '"':
            i = _end_dquote(s, i)
            continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return n


def _end_brace(s: str, i: int) -> int:
    """`i` juste après `${` : indice après la `}` correspondante."""
    depth, n = 1, len(s)
    while i < n:
        c = s[i]
        if c == "\\":
            i += 2
            continue
        if s.startswith("${", i):
            depth += 1
            i += 2
            continue
        if c == "}":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return n


def _end_dquote(s: str, i: int) -> int:
    """`i` sur un `"` : indice après le `"` fermant."""
    j, n = i + 1, len(s)
    while j < n:
        c = s[j]
        if c == "\\":
            j += 2
        elif c == '"':
            return j + 1
        elif s.startswith("$(", j):
            j = _end_paren(s, j + 2)
        elif s.startswith("${", j):
            j = _end_brace(s, j + 2)
        elif c == "`":
            k = s.find("`", j + 1)
            j = n if k < 0 else k + 1
        else:
            j += 1
    return n


def _end_ansi(s: str, i: int) -> int:
    """`i` sur `$'` : indice après la `'` fermante (`\\'` échappé)."""
    j, n = i + 2, len(s)
    while j < n:
        if s[j] == "\\":
            j += 2
        elif s[j] == "'":
            return j + 1
        else:
            j += 1
    return n


def _tokens(s: str) -> list[tuple[str, str]]:
    """Mots BRUTS (guillemets gardés), opérateurs (`o`) et redirections (`r`)."""
    out: list[tuple[str, str]] = []
    cur: list[str] = []
    i, n = 0, len(s)

    def flush() -> None:
        if cur:
            out.append(("w", "".join(cur)))
            cur.clear()

    while i < n:
        c = s[i]
        if c in " \t\r":
            flush()
            i += 1
        elif c == "\\":
            if s.startswith("\\\n", i):
                i += 2
            else:
                cur.append(s[i:i + 2])
                i += 2
        elif c == "'":
            j = s.find("'", i + 1)
            j = n if j < 0 else j + 1
            cur.append(s[i:j])
            i = j
        elif c == '"':
            j = _end_dquote(s, i)
            cur.append(s[i:j])
            i = j
        elif s.startswith("$'", i):
            j = _end_ansi(s, i)
            cur.append(s[i:j])
            i = j
        elif s.startswith("$(", i):
            j = _end_paren(s, i + 2)
            cur.append(s[i:j])
            i = j
        elif s.startswith("${", i):
            j = _end_brace(s, i + 2)
            cur.append(s[i:j])
            i = j
        elif c == "`":
            j = s.find("`", i + 1)
            j = n if j < 0 else j + 1
            cur.append(s[i:j])
            i = j
        elif (s.startswith("<(", i) or s.startswith(">(", i)) and not cur:
            j = _end_paren(s, i + 2)
            cur.append(s[i:j])
            i = j
        elif c in "<>" or s.startswith("&>", i):
            fd = "".join(cur) if cur and "".join(cur).isdigit() else ""
            if fd:
                cur.clear()
            flush()
            m = _REDIR.match(s, i)
            op = m.group(0) if m else c
            out.append(("r", fd + op))
            i += len(op)
        elif c in "|;&\n()":
            flush()
            op = next(o for o in _OPS if s.startswith(o, i))
            out.append(("o", op))
            i += len(op)
        elif c == "#" and not cur:
            j = s.find("\n", i)
            i = n if j < 0 else j
        else:
            cur.append(c)
            i += 1
    flush()
    return out


# ─────────────────────────────── échappements, ensembles ───────────────────────────────

_ESC = re.compile(r"\\(?:x([0-9A-Fa-f]{1,2})|u([0-9A-Fa-f]{1,4})|U([0-9A-Fa-f]{1,8})|0?([0-7]{1,3})|(.))", re.S)
_SIMPLE_ESC = {"n": "\n", "t": "\t", "r": "\r", "a": "\a", "b": "\b", "f": "\f", "v": "\v", "e": "\x1b", "E": "\x1b",
               "\\": "\\", "'": "'", '"': '"', "?": "?"}


def unescape(text: str) -> str:
    """Échappements de `echo -e`, `printf`, `$'…'` : `\\n`, `\\t`, `\\xHH`, `\\uHHHH`, `\\NNN` (octal), `\\\\`…"""
    def one(m: re.Match) -> str:
        h, u, big, octal, other = m.groups()
        try:
            if h:
                return chr(int(h, 16))
            if u or big:
                return chr(int(u or big, 16))
            if octal:
                return chr(int(octal, 8) & 0xFF)
        except (ValueError, OverflowError):
            return ""
        return _SIMPLE_ESC.get(other, "\\" + other)

    return _ESC.sub(one, text)


_CLASSES = {
    "alpha": "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ", "digit": "0123456789",
    "lower": "abcdefghijklmnopqrstuvwxyz", "upper": "ABCDEFGHIJKLMNOPQRSTUVWXYZ", "space": " \t\n\r\v\f",
    "blank": " \t", "punct": "!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~", "xdigit": "0123456789abcdefABCDEF",
}
_CLASSES["alnum"] = _CLASSES["alpha"] + _CLASSES["digit"]
_CLASSES["print"] = "".join(chr(c) for c in range(32, 127))
_CLASSES["graph"] = _CLASSES["print"][1:]
_CLASSES["cntrl"] = "".join(chr(c) for c in range(32)) + "\x7f"


def _tr_set(spec: str) -> str:
    """Ensemble de `tr` déplié : classes `[:alpha:]`, plages `a-z`, échappements ; borné à `MAX_SET` caractères."""
    i, n = 0, len(spec)
    out: list[str] = []
    while i < n and len(out) < MAX_SET:
        m = re.match(r"\[:([a-z]+):\]", spec[i:])
        if m and m.group(1) in _CLASSES:
            out.extend(_CLASSES[m.group(1)])
            i += m.end()
            continue
        if spec[i] == "\\" and i + 1 < n:
            m2 = re.match(r"\\([0-7]{1,3})", spec[i:])
            if m2:
                c, i = chr(int(m2.group(1), 8)), i + m2.end()
            else:
                c, i = _SIMPLE_ESC.get(spec[i + 1], spec[i + 1]), i + 2
        else:
            c, i = spec[i], i + 1
        if i + 1 < n and spec[i] == "-":
            end = spec[i + 1]
            if end == "\\" and i + 2 < n:
                end, step = _SIMPLE_ESC.get(spec[i + 2], spec[i + 2]), 3
            else:
                step = 2
            if ord(end) >= ord(c):
                out.extend(chr(x) for x in range(ord(c), min(ord(end), ord(c) + MAX_SET) + 1))
                i += step
                continue
        out.append(c)
    return "".join(out[:MAX_SET])


# ─────────────────────────────── expressions régulières bornées ───────────────────────────────


def _safe_re(pat: str, ere: bool, flags: int = 0) -> re.Pattern | None:
    """Motif `sed`/`awk` réduit à un sous-ensemble sûr (littéraux, `.`, classes, ancres, ≤ 2 quantificateurs SIMPLES) ;
    None pour tout le reste (groupes, alternatives, intervalles, références) : non évalué."""
    out: list[str] = []
    quant, i, n = 0, 0, len(pat)
    last_atom = False
    while i < n:
        c = pat[i]
        if c == "\\" and i + 1 < n:
            d = pat[i + 1]
            if d in "(){}|+?" and not ere:
                return None
            if d.isalnum() and d not in "nt":
                return None
            out.append({"n": "\n", "t": "\t"}.get(d, re.escape(d)))
            i += 2
            last_atom = True
            continue
        if c == "[":
            j = i + 1
            if j < n and pat[j] == "^":
                j += 1
            if j < n and pat[j] == "]":
                j += 1
            while j < n and pat[j] != "]":
                if pat.startswith("[:", j):
                    k = pat.find(":]", j + 2)
                    if k < 0:
                        return None
                    j = k + 2
                else:
                    j += 1
            if j >= n:
                return None
            body = pat[i + 1:j]
            neg = body.startswith("^")
            body = body[1:] if neg else body
            for name, chars in _CLASSES.items():
                body = body.replace(f"[:{name}:]", chars)
            if "[:" in body:
                return None
            out.append("[" + ("^" if neg else "") + "".join("\\" + ch if ch in "\\]^[" else ch for ch in body) + "]")
            i = j + 1
            last_atom = True
            continue
        if c == "*" and last_atom:
            quant += 1
            out.append("*")
            last_atom = False
        elif ere and c in "+?" and last_atom:
            quant += 1
            out.append(c)
            last_atom = False
        elif ere and c in "(){}|":
            return None
        elif ere and c in "*+?":
            return None
        elif c == "^" and i == 0:
            out.append("^")
        elif c == "$" and i == n - 1:
            out.append("$")
        elif c == ".":
            out.append(".")
            last_atom = True
        else:
            out.append(re.escape(c))
            last_atom = True
        i += 1
    if quant > MAX_QUANTIFIERS:
        return None
    try:
        return re.compile("".join(out), flags)
    except re.error:
        return None


def _sub(rx: re.Pattern, rep: str, text: str, count: int, nth: int = 0) -> str:
    """Remplacement façon `sed`/`awk` : `&` = le motif trouvé, `\\&` littéral ; aucune référence de groupe."""
    if len(text) > MAX_REGEX_INPUT:
        return text

    def one(m: re.Match) -> str:
        return re.sub(r"\\(.)|&", lambda r: r.group(1) if r.group(1) else m.group(0), rep)

    if nth > 1:
        seen = [0]

        def nth_only(m: re.Match) -> str:
            seen[0] += 1
            return one(m) if seen[0] == nth else m.group(0)

        return rx.sub(nth_only, text)
    return rx.sub(one, text, count=count)


# ─────────────────────────────── programmes modélisés ───────────────────────────────


def _lines(data: str) -> list[str]:
    return data.split("\n")[:-1] if data.endswith("\n") else data.split("\n")


def _per_line(data: str, fn: Any) -> str:
    lines = _lines(data)
    return "".join(fn(ln) + "\n" for ln in lines) if data else ""


def _echo(args: list[str]) -> str:
    newline, esc = True, False
    while args and re.fullmatch(r"-[neE]+", args[0]):
        newline = newline and "n" not in args[0]
        esc = ("e" in args[0]) or (esc and "E" not in args[0])
        args = args[1:]
    text = " ".join(args)
    return (unescape(text) if esc else text) + ("\n" if newline else "")


_FMT = re.compile(r"%([-+ #0]*)(\d+|\*)?(?:\.(\d*|\*))?([sbcdiouxXq%])")


def _num(arg: str) -> int:
    arg = arg.strip()
    if arg[:1] in ("'", '"') and len(arg) > 1:
        return ord(arg[1])
    try:
        return int(arg, 0)
    except ValueError:
        return 0


def printf(fmt: str, args: list[str]) -> str:
    """`printf FORMAT ARGS…` : `%s %b %c %d %x %o %q %%`, largeur, précision (`%.4s`), échappements du format ; le format
    est repris tant qu'il reste des arguments (comme bash)."""
    out: list[str] = []
    pos = 0
    for _ in range(len(args) + 1):
        used = False
        parts: list[str] = []
        last = 0
        for m in _FMT.finditer(fmt):
            parts.append(unescape(fmt[last:m.start()]))
            last = m.end()
            flags, width, prec, conv = m.groups()
            if conv == "%":
                parts.append("%")
                continue
            if width == "*":
                width = str(_num(args[pos])) if pos < len(args) else "0"
                pos += 1
            if prec == "*":
                prec = str(_num(args[pos])) if pos < len(args) else "0"
                pos += 1
            arg = args[pos] if pos < len(args) else ""
            used = used or pos < len(args)
            pos += 1
            if conv in "sq":
                val = arg[:int(prec)] if prec not in (None, "") else ("" if prec == "" else arg)
            elif conv == "b":
                val = unescape(arg)
            elif conv == "c":
                val = arg[:1]
            else:
                num = _num(arg)
                val = {"d": str(num), "i": str(num), "u": str(num), "o": format(num, "o"), "x": format(num, "x"),
                       "X": format(num, "X")}[conv]
            w = int(width) if width and width.isdigit() else 0
            parts.append(val.ljust(w) if "-" in (flags or "") else val.rjust(w))
        parts.append(unescape(fmt[last:]))
        out.append("".join(parts))
        if not used or pos >= len(args):
            break
    return "".join(out)


def _tr(args: list[str], data: str) -> str:
    delete = squeeze = complement = False
    sets: list[str] = []
    for a in args:
        if re.fullmatch(r"-[dscCt]+", a) and not sets:
            delete |= "d" in a
            squeeze |= "s" in a
            complement |= "c" in a or "C" in a
        elif a not in ("--",):
            sets.append(a)
    if not sets:
        return data
    s1 = _tr_set(sets[0])
    s2 = _tr_set(sets[1]) if len(sets) > 1 else ""
    out = data
    if delete:
        keep = set(s1)
        out = "".join(c for c in out if (c in keep) == complement)
        if squeeze and s2:
            out = _squeeze(out, set(s2))
        return out
    if s2 and not complement:
        table = {ord(c): s2[min(i, len(s2) - 1)] for i, c in enumerate(s1)}
        out = out.translate(table)
        return _squeeze(out, set(s2)) if squeeze else out
    if squeeze:
        return _squeeze(out, set(s1))
    return out


def _squeeze(text: str, chars: set[str]) -> str:
    return re.sub("|".join(f"{re.escape(c)}{{2,}}" for c in chars) or "(?!)", lambda m: m.group(0)[0], text)


def _ranges(spec: str) -> list[tuple[int, int]]:
    out = []
    for part in spec.split(","):
        part = part.strip()
        m = re.fullmatch(r"(\d*)-(\d*)|(\d+)", part)
        if not m:
            continue
        if m.group(3):
            a = b = int(m.group(3))
        else:
            a = int(m.group(1)) if m.group(1) else 1
            b = int(m.group(2)) if m.group(2) else 10 ** 9
        if a >= 1 and b >= a:
            out.append((a, b))
    return out


def _cut(args: list[str], data: str) -> str:
    mode, spec, delim, outdelim, complement, only = "", "", "\t", None, False, False
    i = 0
    while i < len(args):
        a = args[i]
        m = re.fullmatch(r"-([bcf])(.*)", a)
        if m:
            mode = "c" if m.group(1) in "bc" else "f"
            spec = m.group(2) or (args[i + 1] if i + 1 < len(args) else "")
            i += 1 if m.group(2) else 2
            continue
        m = re.fullmatch(r"--(bytes|characters|fields)=(.*)", a)
        if m:
            mode, spec = ("f" if m.group(1) == "fields" else "c"), m.group(2)
        elif a.startswith("-d"):
            delim = a[2:] if len(a) > 2 else (args[i + 1] if i + 1 < len(args) else "\t")
            i += 1 if len(a) > 2 else 2
            continue
        elif a.startswith("--delimiter="):
            delim = a.split("=", 1)[1]
        elif a.startswith("--output-delimiter="):
            outdelim = a.split("=", 1)[1]
        elif a == "--complement":
            complement = True
        elif a in ("-s", "--only-delimited"):
            only = True
        i += 1
    rs = _ranges(spec)
    if not mode or not rs:
        return data
    delim = delim[:1] or "\t"

    def sel(k: int) -> bool:
        return any(a <= k <= b for a, b in rs) != complement

    def line(ln: str) -> str:
        if mode == "c":
            runs: list[str] = []
            prev = -2
            for k, ch in enumerate(ln, 1):
                if sel(k):
                    if k == prev + 1 and runs:
                        runs[-1] += ch
                    else:
                        runs.append(ch)
                    prev = k
            return (outdelim if outdelim is not None else "").join(runs)
        if delim not in ln:
            return "" if only else ln
        fields = ln.split(delim)
        return (outdelim if outdelim is not None else delim).join(f for k, f in enumerate(fields, 1) if sel(k))

    return _per_line(data, line)


def _fold(args: list[str], data: str) -> str:
    width = 80
    for i, a in enumerate(args):
        m = re.fullmatch(r"-w?(\d+)|--width=(\d+)", a)
        if m:
            width = int(m.group(1) or m.group(2))
        elif a == "-w" and i + 1 < len(args) and args[i + 1].isdigit():
            width = int(args[i + 1])
    width = max(1, width)
    return _per_line(data, lambda ln: "\n".join(ln[k:k + width] for k in range(0, max(len(ln), 1), width)))


def _head_tail(args: list[str], data: str, head: bool) -> str:
    count, by_bytes = 10, False
    i = 0
    while i < len(args):
        a = args[i]
        m = re.fullmatch(r"-([cn])(\d+)|--(bytes|lines)=(\d+)|-(\d+)", a)
        if m:
            by_bytes = m.group(1) == "c" or m.group(3) == "bytes"
            count = int(m.group(2) or m.group(4) or m.group(5))
        elif a in ("-c", "-n") and i + 1 < len(args) and args[i + 1].lstrip("+-").isdigit():
            by_bytes, count = a == "-c", int(args[i + 1].lstrip("+-"))
            i += 1
        i += 1
    if by_bytes:
        return data[:count] if head else (data[-count:] if count else "")
    lines = data.splitlines(keepends=True)
    return "".join(lines[:count] if head else (lines[-count:] if count else []))


def _paste_delims(spec: str) -> list[str]:
    out, i = [], 0
    while i < len(spec):
        if spec[i] == "\\" and i + 1 < len(spec):
            out.append({"n": "\n", "t": "\t", "\\": "\\", "0": ""}.get(spec[i + 1], spec[i + 1]))
            i += 2
        else:
            out.append(spec[i])
            i += 1
    return out or [""]


def _paste(args: list[Any], data: str | None) -> str:
    serial, delims, inputs = False, ["\t"], []
    i = 0
    while i < len(args):
        a = args[i]
        if isinstance(a, _File):
            inputs.append(str(a))
        elif a == "-":
            inputs.append(data or "")
        elif re.fullmatch(r"-s?d.*", a) or a.startswith("--delimiters="):
            serial |= a.startswith("-s")
            body = a.split("=", 1)[1] if a.startswith("--") else a[a.index("d") + 1:]
            if not body and not a.startswith("--") and i + 1 < len(args):
                body = str(args[i + 1])
                i += 1
            delims = _paste_delims(body)
        elif a in ("-s", "--serial"):
            serial = True
        i += 1
    if not inputs:
        inputs = [data or ""]
    if serial:
        out = []
        for text in inputs:
            ls = _lines(text)
            out.append("".join(ln + (delims[k % len(delims)] if k < len(ls) - 1 else "") for k, ln in enumerate(ls)))
        return "\n".join(out) + "\n"
    cols = [_lines(t) for t in inputs]
    rows = max((len(c) for c in cols), default=0)
    out = []
    for r in range(rows):
        cells = [c[r] if r < len(c) else "" for c in cols]
        out.append("".join(cell + (delims[k % len(delims)] if k < len(cells) - 1 else "") for k, cell in enumerate(cells)))
    return "".join(x + "\n" for x in out)


def _sed_scripts(script: str) -> list[tuple[str, str, str, str]]:
    """Commandes `s` et `y` d'un script `sed` : (commande, motif, remplacement, drapeaux)."""
    out: list[tuple[str, str, str, str]] = []
    i, n = 0, len(script)
    while i < n:
        while i < n and script[i] in " \t\n;":
            i += 1
        if i >= n:
            break
        cmd = script[i]
        if cmd in "sy" and i + 1 < n:
            d = script[i + 1]
            fields: list[str] = []
            j = i + 2
            cur: list[str] = []
            while j < n and len(fields) < 2:
                if script[j] == "\\" and j + 1 < n:
                    cur.append(script[j + 1] if script[j + 1] == d else script[j:j + 2])
                    j += 2
                    continue
                if script[j] == d:
                    fields.append("".join(cur))
                    cur = []
                else:
                    cur.append(script[j])
                j += 1
            m = re.match(r"[gIip0-9]*", script[j:])
            flags = m.group(0) if m else ""
            if len(fields) == 2:
                out.append((cmd, fields[0], fields[1], flags))
            i = j + len(flags)
        else:
            k = script.find(";", i)
            k2 = script.find("\n", i)
            ends = [x for x in (k, k2) if x >= 0]
            i = min(ends) + 1 if ends else n
    return out


def _sed(args: list[str], data: str) -> str:
    ere, scripts = False, []
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-E", "-r", "--regexp-extended"):
            ere = True
        elif a in ("-e", "--expression") and i + 1 < len(args):
            scripts.append(args[i + 1])
            i += 1
        elif a.startswith("--expression="):
            scripts.append(a.split("=", 1)[1])
        elif a.startswith("-") and len(a) > 1:
            ere |= "E" in a or "r" in a
        elif not scripts:
            scripts.append(a)
        i += 1
    cmds = [c for s in scripts for c in _sed_scripts(s)]
    if not cmds:
        return data

    def line(ln: str) -> str:
        for cmd, pat, rep, flags in cmds:
            if cmd == "y":
                src, dst = unescape(pat), unescape(rep)
                if len(src) == len(dst):
                    ln = ln.translate({ord(a): b for a, b in zip(src, dst)})
                continue
            rx = _safe_re(pat, ere, re.I if ("I" in flags or "i" in flags) else 0)
            if rx is None:
                continue
            nth = int(m.group(0)) if (m := re.search(r"\d+", flags)) else 0
            ln = _sub(rx, rep, ln, 0 if "g" in flags else 1, nth)
        return ln

    return _per_line(data, line)


def _split_top(text: str, seps: str) -> list[str]:
    """Découpe aux séparateurs HORS guillemets, parenthèses et `/motif/`."""
    out, cur, depth, i, n = [], [], 0, 0, len(text)
    while i < n:
        c = text[i]
        if c == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            cur.append(text[i:j + 1])
            i = j + 1
            continue
        if c == "/" and depth > 0:
            j = i + 1
            while j < n and text[j] != "/":
                j += 2 if text[j] == "\\" else 1
            cur.append(text[i:j + 1])
            i = j + 1
            continue
        if c in "({":
            depth += 1
        elif c in ")}":
            depth -= 1
        if c in seps and depth == 0:
            out.append("".join(cur))
            cur = []
        else:
            cur.append(c)
        i += 1
    out.append("".join(cur))
    return [x.strip() for x in out if x.strip()]


_AWK_TERM = re.compile(r'\s*(?:\$\s*(NF|\d+)|"((?:[^"\\]|\\.)*)"|(substr|toupper|tolower)\s*\(|(NF)\b|(\d+))')


def _awk_expr(expr: str, fields: list[str], record: str) -> str:
    """Concaténation de termes awk : `$N`, `$NF`, `"…"`, `substr(…)`, `toupper/tolower(…)`, nombres."""
    out: list[str] = []
    i, n = 0, len(expr)
    while i < n:
        m = _AWK_TERM.match(expr, i)
        if not m:
            i += 1
            continue
        field, lit, fn, nf, num = m.groups()
        if field is not None:
            k = len(fields) if field == "NF" else int(field)
            out.append(record if k == 0 else (fields[k - 1] if 0 < k <= len(fields) else ""))
            i = m.end()
        elif lit is not None:
            out.append(unescape(lit))
            i = m.end()
        elif fn:
            j = _end_paren(expr, m.end())
            inner = _split_top(expr[m.end():j - 1], ",")
            val = _awk_expr(inner[0], fields, record) if inner else ""
            if fn == "substr" and len(inner) > 1:
                start = max(1, _num(_awk_expr(inner[1], fields, record) or "1"))
                ln = _num(_awk_expr(inner[2], fields, record)) if len(inner) > 2 else len(val)
                val = val[start - 1:start - 1 + max(0, ln)]
            elif fn == "toupper":
                val = val.upper()
            elif fn == "tolower":
                val = val.lower()
            out.append(val)
            i = j
        else:
            out.append(str(len(fields)) if nf else num)
            i = m.end()
    return "".join(out)


def _awk_split(record: str, fs: str | None) -> list[str]:
    if fs is None or fs == " ":
        return record.split()
    if len(fs) == 1:
        return record.split(fs)
    rx = _safe_re(fs, True)
    return rx.split(record[:MAX_REGEX_INPUT]) if rx is not None else record.split(fs)


def _awk(args: list[str], data: str) -> str:
    fs: str | None = None
    ofs, prog = " ", None
    i = 0
    while i < len(args):
        a = args[i]
        if a == "-F" and i + 1 < len(args):
            fs = unescape(args[i + 1])
            i += 2
            continue
        if a.startswith("-F"):
            fs = unescape(a[2:])
        elif a == "-v" and i + 1 < len(args):
            if args[i + 1].startswith("OFS="):
                ofs = unescape(args[i + 1][4:])
            i += 2
            continue
        elif prog is None and not a.startswith("-"):
            prog = a
        i += 1
    if prog is None:
        return data
    body = prog.strip()
    m = re.match(r"BEGIN\s*\{(.*?)\}\s*", body, re.S)
    if m:
        for st in _split_top(m.group(1), ";\n"):
            sm = re.fullmatch(r'(FS|OFS)\s*=\s*"((?:[^"\\]|\\.)*)"', st)
            if sm:
                if sm.group(1) == "FS":
                    fs = unescape(sm.group(2))
                else:
                    ofs = unescape(sm.group(2))
        body = body[m.end():]
    m = re.fullmatch(r"\{(.*)\}\s*(1)?\s*", body, re.S)
    if m:
        statements, tail_print = _split_top(m.group(1), ";\n"), bool(m.group(2))
    elif body.strip() == "1":
        statements, tail_print = [], True
    else:
        return data
    out: list[str] = []
    for record in _lines(data):
        fields = _awk_split(record, fs)
        for st in statements:
            sm = re.match(r"(g?sub)\s*\(", st)
            if sm:
                j = _end_paren(st, sm.end())
                parts = _split_top(st[sm.end():j - 1], ",")
                if len(parts) < 2:
                    continue
                pat = parts[0]
                if pat.startswith("/") and pat.endswith("/") and len(pat) >= 2:
                    rx = _safe_re(pat[1:-1], True)
                elif pat.startswith('"') and pat.endswith('"'):
                    rx = _safe_re(unescape(pat[1:-1]), True)
                else:
                    rx = None
                if rx is None:
                    continue
                rep = _awk_expr(parts[1], fields, record)
                target = parts[2].replace(" ", "") if len(parts) > 2 else "$0"
                count = 0 if sm.group(1) == "gsub" else 1
                tm = re.fullmatch(r"\$(\d+)", target)
                if tm and 0 < int(tm.group(1)) <= len(fields):
                    k = int(tm.group(1)) - 1
                    fields[k] = _sub(rx, rep, fields[k], count)
                    record = ofs.join(fields)
                elif target == "$0":
                    record = _sub(rx, rep, record, count)
                    fields = _awk_split(record, fs)
            elif st.startswith("printf"):
                parts = _split_top(st[6:].strip().strip("()"), ",")
                if parts:
                    out.append(printf(_awk_expr(parts[0], fields, record),
                                      [_awk_expr(p, fields, record) for p in parts[1:]]))
            elif re.match(r"print\b", st):
                rest = st[5:].strip().strip("()")
                items = _split_top(rest, ",") if rest else []
                out.append((ofs.join(_awk_expr(p, fields, record) for p in items) if items else record) + "\n")
        if tail_print:
            out.append(record + "\n")
    return "".join(out)


def _decode(args: list[str], data: str, kind: str) -> str:
    if not any(a in ("-d", "--decode", "-D") or re.fullmatch(r"-[a-zA-Z]*d[a-zA-Z]*", a) for a in args):
        return data
    body = re.sub(r"\s+", "", data)
    try:
        if kind == "b64":
            raw = base64.b64decode(body + "=" * (-len(body) % 4), altchars=b"-_" if "-" in body or "_" in body else None)
        else:
            raw = base64.b32decode(body.upper() + "=" * (-len(body) % 8))
    except (binascii.Error, ValueError):
        return ""
    return raw.decode("latin-1")


def _xxd(args: list[str], data: str) -> str:
    if "-r" not in args and not any(re.fullmatch(r"-r[p]*|-p?r", a) for a in args):
        return data
    body = re.sub(r"[^0-9A-Fa-f]", "", data)
    try:
        return bytes.fromhex(body[: len(body) // 2 * 2]).decode("latin-1")
    except ValueError:
        return ""


def _gunzip(data: str) -> str:
    try:
        d = zlib.decompressobj(zlib.MAX_WBITS | 32)
        return d.decompress(data.encode("latin-1", "ignore"), MAX_CHARS).decode("latin-1")
    except (zlib.error, ValueError):
        return ""


# ─────────────────────────────── évaluation ───────────────────────────────


class _Eval:
    def __init__(self) -> None:
        self.forms: dict[str, None] = {}
        self.steps = 0
        self.env: dict[str, str] = {}

    def add(self, text: Any) -> None:
        text = str(text or "")
        if text.strip() and len(self.forms) < MAX_FORMS:
            self.forms.setdefault(text[:MAX_CHARS], None)

    # mots
    def expand(self, raw: str, depth: int) -> str:
        out: list[str] = []
        i, n = 0, len(raw)
        while i < n:
            c = raw[i]
            if c == "'":
                j = raw.find("'", i + 1)
                j = n if j < 0 else j
                out.append(raw[i + 1:j])
                i = j + 1
            elif raw.startswith("$'", i):
                j = _end_ansi(raw, i)
                out.append(unescape(raw[i + 2:j - 1] if raw[j - 1:j] == "'" else raw[i + 2:j]))
                i = j
            elif c == '"':
                j = _end_dquote(raw, i)
                out.append(self._dq(raw[i + 1:j - 1] if raw[j - 1:j] == '"' and j - 1 > i else raw[i + 1:j], depth))
                i = j
            elif c == "\\":
                out.append(raw[i + 1:i + 2])
                i += 2
            elif c == "$":
                text, i = self._dollar(raw, i, depth)
                out.append(text)
            elif c == "`":
                j = raw.find("`", i + 1)
                j = n if j < 0 else j
                out.append(self.run(raw[i + 1:j], depth + 1).rstrip("\n"))
                i = j + 1
            else:
                out.append(c)
                i += 1
            if sum(len(x) for x in out) > MAX_CHARS:
                break
        return "".join(out)[:MAX_CHARS]

    def _dq(self, inner: str, depth: int) -> str:
        out: list[str] = []
        i, n = 0, len(inner)
        while i < n:
            c = inner[i]
            if c == "\\" and i + 1 < n and inner[i + 1] in '$`"\\\n':
                out.append("" if inner[i + 1] == "\n" else inner[i + 1])
                i += 2
            elif c == "$":
                text, i = self._dollar(inner, i, depth)
                out.append(text)
            elif c == "`":
                j = inner.find("`", i + 1)
                j = n if j < 0 else j
                out.append(self.run(inner[i + 1:j], depth + 1).rstrip("\n"))
                i = j + 1
            else:
                out.append(c)
                i += 1
        return "".join(out)

    def _dollar(self, s: str, i: int, depth: int) -> tuple[str, int]:
        if s.startswith("$((", i):
            j = s.find("))", i + 3)
            return "", (len(s) if j < 0 else j + 2)
        if s.startswith("$(", i):
            j = _end_paren(s, i + 2)
            return self.run(s[i + 2:j - 1], depth + 1).rstrip("\n"), j
        if s.startswith("${", i):
            j = _end_brace(s, i + 2)
            return self._param(s[i + 2:j - 1], depth), j
        m = _NAME.match(s, i + 1)
        if m:
            return self.env.get(m.group(0), ""), m.end()
        if i + 1 < len(s) and (s[i + 1].isdigit() or s[i + 1] in "@*#?$!-"):
            return "", i + 2
        return "$", i + 1

    def _param(self, body: str, depth: int) -> str:
        if body.startswith("#") and _NAME.fullmatch(body[1:]):
            return str(len(self.env.get(body[1:], "")))
        indirect = body.startswith("!")
        m = _NAME.match(body, 1 if indirect else 0)
        if not m:
            return ""
        val = self.env.get(m.group(0), "")
        if indirect:
            val = self.env.get(val, "")
        op = body[m.end():]
        if not op:
            return val
        if op.startswith(":") and re.match(r":\s*-?\d", op):
            nums = [x.strip() for x in op[1:].split(":")]
            try:
                off = int(nums[0])
                off = max(0, len(val) + off) if off < 0 else off
                if len(nums) > 1 and nums[1]:
                    ln = int(nums[1])
                    return val[off:off + ln] if ln >= 0 else val[off:len(val) + ln]
                return val[off:]
            except ValueError:
                return val
        for prefix in (":-", "-", ":=", "=", ":+", "+", ":?", "?"):
            if op.startswith(prefix):
                alt = self.expand(op[len(prefix):], depth)
                if "+" in prefix:
                    return alt if val else ""
                return val if val else alt
        if op.startswith("/"):
            everything = op.startswith("//")
            rest = op[2:] if everything else op[1:]
            anchor = ""
            if not everything and rest[:1] in ("#", "%"):
                anchor, rest = rest[0], rest[1:]
            pat, _, rep = rest.partition("/")
            rx = _glob_re(self.expand(pat, depth), anchor)
            if rx is None:
                return val
            rep = self.expand(rep, depth)
            return rx.sub(lambda _m: rep, val[:MAX_REGEX_INPUT], count=0 if everything else 1)
        for prefix, longest, front in (("##", True, True), ("#", False, True), ("%%", True, False), ("%", False, False)):
            if op.startswith(prefix):
                return _strip_glob(val, self.expand(op[len(prefix):], depth), longest, front)
        if op in ("^^", "^"):
            return val.upper() if op == "^^" else val[:1].upper() + val[1:]
        if op in (",,", ","):
            return val.lower() if op == ",," else val[:1].lower() + val[1:]
        return val

    # commandes
    def run(self, script: str, depth: int) -> str:
        if depth > MAX_DEPTH or not script.strip():
            return ""
        toks = _tokens(script[:MAX_CHARS])
        outputs: list[str] = []
        pipeline: list[list[tuple[str, str]]] = []
        cmd: list[tuple[str, str]] = []
        for kind, val in [*toks, ("o", ";")]:
            if kind == "o" and val in ("|", "|&"):
                pipeline.append(cmd)
                cmd = []
            elif kind == "o":
                pipeline.append(cmd)
                stdin: str | None = None
                for c in pipeline:
                    if c:
                        stdin = self.simple(c, stdin, depth)
                        self.add(stdin)
                outputs.append(stdin or "")
                pipeline, cmd = [], []
            else:
                cmd.append((kind, val))
        return "".join(outputs)[:MAX_CHARS]

    def simple(self, toks: list[tuple[str, str]], stdin: str | None, depth: int) -> str:
        self.steps += 1
        if self.steps > MAX_STEPS:
            return stdin or ""
        words: list[Any] = []
        here: str | None = None
        skip = False
        for k, (kind, val) in enumerate(toks):
            if skip:
                skip = False
                continue
            if kind == "r":
                skip = True
                target = toks[k + 1][1] if k + 1 < len(toks) and toks[k + 1][0] == "w" else ""
                if val.endswith("<<<"):
                    here = self.expand(target, depth) + "\n"
                elif val.endswith("<") and target.startswith("<("):
                    here = self.run(target[2:-1], depth + 1)
                continue
            if val.startswith("<(") and val.endswith(")"):
                words.append(_File(self.run(val[2:-1], depth + 1)))
            else:
                words.append(self.expand(val, depth))
        while words and not isinstance(words[0], _File) and _ASSIGN.fullmatch(words[0]) and "=" in toks[0][1]:
            name, value = _ASSIGN.fullmatch(words.pop(0)).groups()  # type: ignore[union-attr]
            self.env[name] = value
            toks = toks[1:]
        for w in words:
            self.add(w)
        if stdin is None:
            stdin = here
        return self.dispatch(words, stdin, depth)

    def dispatch(self, words: list[Any], stdin: str | None, depth: int) -> str:
        while words and str(words[0]).rsplit("/", 1)[-1] in _WRAPPERS:
            words = words[1:]
            while words and str(words[0]).startswith("-"):
                words = words[1:]
            if words and words[0][:1].isdigit():  # timeout 5 cmd
                words = words[1:]
        while words and str(words[0]).rsplit("/", 1)[-1] == "env":
            words = words[1:]
            while words and (str(words[0]).startswith("-") or _ASSIGN.fullmatch(str(words[0]))):
                m = _ASSIGN.fullmatch(str(words[0]))
                if m:
                    self.env[m.group(1)] = m.group(2)
                words = words[1:]
        if not words:
            return stdin or ""
        name = str(words[0]).rsplit("/", 1)[-1]
        args = [w for w in words[1:]]
        sargs = [str(a) for a in args]
        files = [str(a) for a in args if isinstance(a, _File)]
        data = stdin if stdin is not None else "".join(files)
        if name in _DECLARE:
            for a in sargs:
                m = _ASSIGN.fullmatch(a)
                if m:
                    self.env[m.group(1)] = m.group(2)
            return ""
        if name == "read":
            names = [a for a in sargs if _NAME.fullmatch(a)]
            ifs = self.env.get("IFS", " \t\n")
            text = (stdin or "").split("\n", 1)[0]
            parts = [p for p in re.split("[" + re.escape(ifs) + "]", text) if p] if ifs else [text]
            for k, nm in enumerate(names):
                self.env[nm] = parts[k] if k < len(parts) else ""
            if names and len(parts) > len(names):
                self.env[names[-1]] = (ifs[:1] or " ").join(parts[len(names) - 1:])
            return ""
        if name in ("bash", "sh", "zsh", "dash") and "-c" in sargs:
            k = sargs.index("-c")
            return self.run(sargs[k + 1], depth + 1) if k + 1 < len(sargs) else ""
        if name == "eval":
            return self.run(" ".join(sargs), depth + 1)
        if name == "echo":
            return _echo(sargs)
        if name == "printf":
            if sargs[:1] == ["-v"] and len(sargs) >= 3:
                self.env[sargs[1]] = printf(sargs[2], sargs[3:])
                return ""
            return printf(sargs[0], sargs[1:]) if sargs else ""
        if name == "xargs":
            rest = sargs
            while rest and rest[0].startswith("-"):
                rest = rest[2:] if rest[0] in ("-n", "-d", "-L", "-I", "-P") else rest[1:]
            return self.dispatch([*(rest or ["echo"]), *(stdin or "").split()], None, depth)
        if name in ("cat", "tee"):
            return data
        if name == "tac":
            return "".join(x + "\n" for x in reversed(_lines(data))) if data else ""
        if name == "rev":
            return _per_line(data, lambda ln: ln[::-1])
        if name == "tr":
            return _tr(sargs, data)
        if name == "cut":
            return _cut(sargs, data)
        if name == "fold":
            return _fold(sargs, data)
        if name in ("head", "tail"):
            return _head_tail(sargs, data, name == "head")
        if name == "paste":
            return _paste(args, stdin)
        if name == "sed":
            return _sed(sargs, data)
        if name in ("awk", "gawk", "mawk", "nawk"):
            return _awk(sargs, data)
        if name in ("base64", "base32", "basenc"):
            return _decode(sargs, data, "b32" if name == "base32" or "--base32" in sargs else "b64")
        if name == "openssl" and sargs[:1] in (["base64"], ["enc"]) and ("-base64" in sargs or sargs[0] == "base64"):
            return _decode(sargs, data, "b64")
        if name == "xxd":
            return _xxd(sargs, data)
        if name in ("gunzip", "zcat") or (name == "gzip" and any(re.fullmatch(r"-[a-z]*d[a-z]*", a) for a in sargs)):
            return _gunzip(data)
        return ""


def _glob_re(pat: str, anchor: str = "") -> re.Pattern | None:
    """Motif de glob du shell (`*`, `?`, `[…]`, au plus deux `*`) en expression régulière ; None sinon."""
    if pat.count("*") > MAX_QUANTIFIERS:
        return None
    out = []
    i = 0
    while i < len(pat):
        c = pat[i]
        if c == "*":
            out.append(".*?")
        elif c == "?":
            out.append(".")
        elif c == "[":
            j = pat.find("]", i + 2)
            if j < 0:
                out.append(re.escape(c))
            else:
                body = pat[i + 1:j]
                neg = body[:1] in ("!", "^")
                body = body[1:] if neg else body
                out.append("[" + ("^" if neg else "") + "".join("\\" + ch if ch in "\\]^[" else ch for ch in body) + "]")
                i = j
        elif c == "\\" and i + 1 < len(pat):
            out.append(re.escape(pat[i + 1]))
            i += 1
        else:
            out.append(re.escape(c))
        i += 1
    body = "".join(out)
    try:
        return re.compile(("^" if anchor == "#" else "") + body + ("$" if anchor == "%" else ""), re.S)
    except re.error:
        return None


def _strip_glob(val: str, pat: str, longest: bool, front: bool) -> str:
    rx = _glob_re(pat)
    if rx is None or not pat:
        return val
    val = val[:MAX_REGEX_INPUT]
    cuts = range(len(val), -1, -1) if longest else range(0, len(val) + 1)
    for k in cuts:
        part = val[:k] if front else val[len(val) - k:]
        if rx.fullmatch(part):
            return val[k:] if front else val[:len(val) - k]
    return val


def forms(command: str) -> list[str]:
    """Textes que `command` produit à partir de ce qu'elle écrit : mots après expansion, sorties des étages (bornés,
    jamais d'exception ; vide si rien de plus que le texte brut)."""
    ev = _Eval()
    try:
        ev.run(str(command or "")[:MAX_CHARS], 0)
    except Exception:  # noqa: BLE001 — une forme de rapprochement ne casse jamais le contrôle : ce qui est rassemblé reste
        pass
    return list(ev.forms)[:MAX_FORMS]


__all__ = ["MAX_CHARS", "MAX_DEPTH", "MAX_FORMS", "MAX_STEPS", "forms", "printf", "unescape"]
