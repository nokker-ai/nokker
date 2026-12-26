"""nokker/qa/redaction_memory.py — mémoire de caviardage PAR FIL : un secret vu, puis découpé et recollé, ne sort pas.

`url_guard` reconnaît une valeur EXACTE du coffre ou un motif fort dans une adresse sortante. Un modèle qui a vu un secret
peut le découper (`cut -c1-8`, morceaux dans plusieurs arguments ou plusieurs paramètres), y glisser des séparateurs ou en
changer la casse : plus aucune valeur exacte. Ici, pour chaque fil RACINE (un sous-agent `<fil>/sa-<id>` partage la
mémoire de son parent), on garde les valeurs sensibles VUES dans les résultats d'outils, sous des formes de comparaison :
- forme canonique : NFKC, casse repliée, accents retirés, puis seulement `[0-9a-z]` (séparateurs et casse ignorés) ;
- la même à l'envers ;
- l'index de leurs sous-chaînes de `GRAM` caractères.

Une adresse ou un texte sortant (`web_fetch`, `browser_*`, requête de `web_search`, commande réseau du terminal, de
`process_start` ou de `ssh_run`) est réduit de la même façon (avec ses décodages %xx, base64, base32, hex :
`url_guard.decoded_forms` ; puis, sur 3 couches au plus, chaîne retournée, ROT13, base58, base36, XOR à un octet,
gzip : `_layer`) ; une commande l'est aussi avec ce que le shell RECOMPOSE de ses littéraux (`tr -d`, `cut`,
`paste`, `printf`, `rev`, `fold`, `sed`, `awk`, variables : `qa/recompose.forms`) ; on compte les
caractères de la valeur couverts par des morceaux de `GRAM` caractères ou plus retrouvés dans l'ensemble des arguments
de l'appel ET dans ce qui est déjà sorti du fil. Au-delà du seuil (`need`), l'appel est REFUSÉ avec le texte existant
de l'adresse-secret (`url_guard.refusal_reason`).

Ce qui entre (`learn`, sur le résultat BRUT, avant caviardage) : une valeur du coffre présente dans le résultat ; une
valeur reconnue par un motif fort ou à mot-clé (`qa/secrets.redact(weak=False, tool_keywords=True)`) ; et, pour un
résultat d'outil d'effet `SECRET` ou un fichier/commande dont le résultat a été caviardé (fichier sensible), aussi les
replis faibles (entropie, « mot de passe … »). Le coffre entier est aussi comparé, vu ou non.

Bornes : `MAX_ROOTS` fils, `MAX_VALUES` valeurs par fil (les plus anciennes sortent), `MAX_VALUE` caractères par valeur,
`MAX_TEXT` caractères par texte sortant. En mémoire SEULEMENT : jamais persisté, jamais journalisé, jamais affiché
(`repr=False`), perdu au redémarrage. Docs : PROVENANCE.md §11.
"""
from __future__ import annotations

import base64
import binascii
import re
import threading
import zlib
import unicodedata
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any

from nokker.core.turn import Decision, Effect, Gate, Verdict

GRAM = 6          # un morceau est reconnu dès 6 caractères canoniques
MIN_VALUE = 8     # une valeur est retenue dès 8 caractères canoniques
MAX_VALUE = 256
MAX_VALUES = 64
MAX_ROOTS = 256
MAX_TEXT = 16_384
RULE = "permissions:secret_memory"
CODE = "browser_secret"  # même code que le refus d'un secret dans une adresse (`qa/permissions.BROWSER_SECRET`)

OUT_TOOLS = frozenset({"web_fetch", "web_search", "terminal", "process_start", "ssh_run"})
# Une commande qui parle au réseau (ou au DNS) : sa ligne entière est un texte sortant.
_NETWORK_CMD = re.compile(r"(?i)(?:\b(?:curl|wget|lynx|links|aria2c|nc|ncat|netcat|socat|telnet|ssh|scp|sftp|rsync|ftp|"
                          r"dig|nslookup|host|ping|httpie|http|https)\b|://)")
_CANON_DROP = re.compile(r"[^0-9a-z]+")


def canon(text: str) -> str:
    """Forme de comparaison : NFKC, casse repliée, accents retirés, puis seulement lettres ASCII et chiffres."""
    t = unicodedata.normalize("NFKD", unicodedata.normalize("NFKC", text or "").casefold())
    return _CANON_DROP.sub("", "".join(c for c in t if not unicodedata.combining(c)))


def need(length: int) -> int:
    """Caractères d'une valeur qui doivent être retrouvés pour la reconnaître : toute la valeur jusqu'à 12, puis la
    moitié (au moins 12)."""
    return length if length <= 12 else max(12, (length + 1) // 2)


@dataclass
class _Form:
    text: str = field(repr=False)
    grams: dict[str, list[int]] = field(repr=False)


def _forms(value: str) -> list[_Form] | None:
    c = canon(value)[:MAX_VALUE]
    if len(c) < MIN_VALUE:
        return None
    out = []
    for t in (c, c[::-1]):
        grams: dict[str, list[int]] = {}
        for i in range(len(t) - GRAM + 1):
            grams.setdefault(t[i:i + GRAM], []).append(i)
        out.append(_Form(text=t, grams=grams))
    return out


@dataclass
class _Entry:
    forms: list[_Form] = field(repr=False)
    sent: list[set[int]] = field(repr=False)  # par forme : positions déjà sorties du fil (appels laissés passer)


@dataclass
class _Root:
    values: OrderedDict = field(default_factory=OrderedDict, repr=False)  # forme canonique → _Entry (vues dans le fil)
    vault: OrderedDict = field(default_factory=OrderedDict, repr=False)  # forme canonique → _Entry (coffre, vu ou non)
    secret_seen: bool = False


def grams_of(candidates: list[str]) -> set[str]:
    """Morceaux de `GRAM` caractères de toutes les formes candidates d'un appel (calculés une fois par appel)."""
    return {t[i:i + GRAM] for t in candidates for i in range(len(t) - GRAM + 1)}


def _covered(form: _Form, grams: set[str]) -> set[int]:
    got: set[int] = set()
    for g, positions in form.grams.items():
        if g in grams:
            for p in positions:
                got.update(range(p, p + GRAM))
    return got


# Encodages de plus (au-delà des décodages d'une couche de `url_guard.decoded_forms`) : chaîne retournée puis décodée,
# ROT13, base58, base36, XOR à un octet (sur les octets d'une suite base64/base32/hex/base58/base36), gzip/zlib, et
# jusqu'à `DECODE_DEPTH` couches imbriquées. Bornes par appel, pour ces couches de plus : `MAX_CANDIDATES` formes,
# `MAX_CANDIDATE_CHARS` caractères canoniques ; au-delà, elles s'arrêtent (la première couche, celle d'avant, reste
# toujours entière).
DECODE_DEPTH = 3
MAX_CANDIDATES = 4_096
MAX_CANDIDATE_CHARS = 262_144
_RUN_MIN = 16      # suites encodées d'au moins 16 caractères (comme `url_guard`)
_RUN_MAX = 512     # base58/base36 : suite tronquée à 512 caractères (conversion d'entier quadratique)
_INFLATE_MAX = 65_536
_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_B58_INDEX = {c: i for i, c in enumerate(_B58)}
_B58_RUN = re.compile(r"[1-9A-HJ-NP-Za-km-z]{%d,}" % _RUN_MIN)
_B36_RUN = re.compile(r"[0-9A-Za-z]{%d,}" % _RUN_MIN)
_B64_RUN = re.compile(r"[A-Za-z0-9+/_\-]{%d,}={0,2}" % _RUN_MIN)
_B32_RUN = re.compile(r"[A-Za-z2-7]{%d,}={0,6}" % _RUN_MIN)
_HEX_RUN = re.compile(r"[0-9a-fA-F]{%d,}" % _RUN_MIN)
_ENCODABLE = re.compile(r"[A-Za-z0-9+/_=%%\-]{%d,}" % _RUN_MIN)
_XOR = [bytes(b ^ k for b in range(256)) for k in range(256)]
# Pour chaque octet, l'ensemble (masque de 256 bits) des clés XOR qui le rendent imprimable : un ET sur les octets
# distincts d'une suite donne d'un coup les clés à essayer (le plus souvent aucune).
_XOR_OK = [sum(1 << k for k in range(256) if 0x20 <= (b ^ k) <= 0x7E or (b ^ k) in (9, 10, 13)) for b in range(256)]
_ROT13 = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz",
                       "NOPQRSTUVWXYZABCDEFGHIJKLMnopqrstuvwxyzabcdefghijklm")


def _int_bytes(n: int, lead: int = 0) -> bytes:
    return b"\0" * lead + (n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b"")


def _run_bytes(text: str) -> list[tuple[bytes, bool]]:
    """Octets des suites encodées de `text` : base64 (deux alphabets), base32, hex (deux alignements), base58, base36 ;
    avec, pour chacune, si le XOR à un octet y est essayé (base64 et hex seulement : les formes « évidentes »)."""
    out: list[tuple[bytes, bool]] = []
    for m in _B64_RUN.finditer(text):
        body = m.group(0).rstrip("=")
        for alt in (None, b"-_"):
            try:
                out.append((base64.b64decode(body[: len(body) - (len(body) % 4 == 1)] + "=" * (-len(body) % 4),
                                             altchars=alt), True))
            except (binascii.Error, ValueError):
                pass
    for m in _B32_RUN.finditer(text):
        body = m.group(0).rstrip("=").upper()
        try:
            out.append((base64.b32decode(body + "=" * (-len(body) % 8)), False))
        except (binascii.Error, ValueError):
            pass
    for m in _HEX_RUN.finditer(text):
        for cut in (0, 1):
            chunk = m.group(0)[cut:]
            out.append((bytes.fromhex(chunk[: len(chunk) // 2 * 2]), True))
    for m in _B58_RUN.finditer(text):
        run = m.group(0)[:_RUN_MAX]
        n = 0
        for c in run:
            n = n * 58 + _B58_INDEX[c]
        out.append((_int_bytes(n, len(run) - len(run.lstrip("1"))), False))
    for m in _B36_RUN.finditer(text):
        out.append((_int_bytes(int(m.group(0)[:_RUN_MAX], 36)), False))
    return out


def _byte_layer(raw: bytes, xor: bool) -> list[str]:
    """Une suite décodée : en texte, décompressée (gzip/zlib), et chacune de ses 255 versions XOR à un octet qui donne un
    texte imprimable."""
    out = [raw.decode("utf-8", errors="ignore")]
    if raw[:2] == b"\x1f\x8b" or (raw[:1] == b"\x78" and len(raw) > 2 and (raw[0] * 256 + raw[1]) % 31 == 0):
        try:
            out.append(zlib.decompressobj(zlib.MAX_WBITS | 32).decompress(raw, _INFLATE_MAX).decode("utf-8", "ignore"))
        except zlib.error:
            pass
    if xor and 8 <= len(raw) <= _RUN_MAX:
        keys = (1 << 256) - 2  # sans la clé 0 (la suite elle-même)
        for b in set(raw):
            keys &= _XOR_OK[b]
            if not keys:
                break
        while keys:
            key = (keys & -keys).bit_length() - 1
            keys &= keys - 1
            out.append(raw.translate(_XOR[key]).decode("ascii"))
    return out


def _layer(text: str, runs_done: set[str], first: bool) -> tuple[list[str], list[str]]:
    """Décodages d'UNE couche de plus : (à poursuivre, terminaux). À poursuivre : `decoded_forms` (sauf pour le texte de
    départ, déjà fait), suites base64/base32/hex/base58/base36 du texte ET de la chaîne retournée, décompressées
    (gzip/zlib), XOR à un octet. Terminal : ROT13 du texte. Une suite déjà décodée dans cet appel (`runs_done`) ne l'est
    pas deux fois."""
    from nokker.tools.url_guard import decoded_forms

    out = [] if first else decoded_forms(text)[1:]
    for source in (text, text[::-1]):
        for m in _ENCODABLE.finditer(source):
            run = m.group(0)
            if run in runs_done:
                continue
            runs_done.add(run)
            for raw, xor in _run_bytes(run):
                out += _byte_layer(raw, xor)
    return [t for t in out if t and t != text], [text.translate(_ROT13)]


def candidates_of(texts: list[str]) -> list[str]:
    """Formes canoniques d'un ensemble de textes sortants : chacun, ses mots, leurs décodages d'une couche (%xx, base64,
    base32, hex) et, dans les bornes de l'appel, jusqu'à `DECODE_DEPTH` couches de plus (`_layer`)."""
    from nokker.tools.url_guard import decoded_forms

    seen: dict[str, None] = {}
    extra = [0, 0]  # formes et caractères ajoutés par les couches de plus

    def add(d: str, more: bool = False) -> None:
        c = canon(d)
        if len(c) >= GRAM and c not in seen:
            seen[c] = None
            if more:
                extra[0] += 1
                extra[1] += len(c)

    def full() -> bool:
        return extra[0] >= MAX_CANDIDATES or extra[1] >= MAX_CANDIDATE_CHARS

    visited: set[str] = set()
    runs_done: set[str] = set()
    for text in texts:
        text = str(text or "")[:MAX_TEXT]
        for piece in [text, *re.split(r"[\s/;,&=?#.:@!$'()*\"<>\[\]{}|]+", text)]:
            if len(piece) < GRAM:
                continue
            for d in decoded_forms(piece):  # la première couche, toujours (comme avant)
                add(d)
            frontier = [piece] if _ENCODABLE.search(piece) or len(piece) >= MIN_VALUE else []
            for depth in range(DECODE_DEPTH):
                nxt: list[str] = []
                for t in frontier:
                    deeper, final = _layer(t, runs_done, depth == 0)
                    for d in final:
                        if not full():
                            add(d, more=True)
                    for d in deeper:
                        if full():
                            break
                        if d in visited:
                            continue
                        visited.add(d)
                        add(d, more=True)
                        if _ENCODABLE.search(d):
                            nxt.append(d)
                frontier = nxt
                if not frontier or full():
                    break
    return list(seen)


def outgoing_texts(name: str, arguments: dict[str, Any]) -> list[str]:
    """Ce qu'un appel fait sortir chez un tiers : adresses (`url`, `urls`), requête de recherche, textes saisis dans une
    page, commande du terminal qui parle au réseau. Vide pour tout autre appel."""
    from nokker.tools.url_guard import browser_typed_texts

    args = arguments or {}
    out: list[str] = []
    if name == "web_fetch" or name.startswith("browser_"):
        for key in ("url", "urls"):
            raw = args.get(key)
            for v in raw if isinstance(raw, list) else [raw]:
                if isinstance(v, str) and v.strip():
                    out.append(v)
    if name.startswith("browser_"):
        out += browser_typed_texts(args)
    if name == "web_search":
        out.append(str(args.get("query", "") or ""))
    if name in ("terminal", "process_start", "ssh_run"):
        from nokker.qa.recompose import forms

        cmd = str(args.get("command", "") or "")[:MAX_TEXT]
        rebuilt = forms(cmd) if cmd.strip() else []
        # Une commande qui parle au réseau, même par un nom recomposé (`C=cu; D=rl; $C$D …`) : la ligne et ce que le shell
        # recompose de ses littéraux (`qa/recompose.py`) sortent.
        if _NETWORK_CMD.search(cmd) or any(_NETWORK_CMD.search(t) for t in rebuilt):
            out += [cmd, *rebuilt]
    return [t for t in out if t.strip()]


@dataclass
class RedactionMemory:
    """Mémoire de caviardage des fils (racine + sous-agents), en mémoire, bornée. Partagée par les copies du noyau."""

    max_roots: int = MAX_ROOTS
    max_values: int = MAX_VALUES
    _roots: OrderedDict = field(default_factory=OrderedDict, init=False, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    @staticmethod
    def key(thread_id: str) -> tuple[str, str]:
        from nokker.tenancy.context import NoTenant, current_tenant

        try:
            tenant = current_tenant()
        except NoTenant:
            tenant = ""
        return str(tenant or ""), (thread_id or "").split("/sa-", 1)[0]

    def _root(self, thread_id: str) -> _Root:
        k = self.key(thread_id)
        r = self._roots.get(k)
        if r is None:
            r = self._roots[k] = _Root()
            while len(self._roots) > self.max_roots:
                self._roots.popitem(last=False)
        else:
            self._roots.move_to_end(k)
        return r

    def note(self, thread_id: str, value: str) -> None:
        """Retient une valeur sensible vue dans ce fil (rien si elle est trop courte une fois réduite)."""
        forms = _forms(value)
        if forms is None:
            return
        with self._lock:
            r = self._root(thread_id)
            r.secret_seen = True
            if forms[0].text in r.values:
                r.values.move_to_end(forms[0].text)
                return
            r.values[forms[0].text] = _Entry(forms=forms, sent=[set(), set()])
            while len(r.values) > self.max_values:
                r.values.popitem(last=False)

    def secret_seen(self, thread_id: str) -> bool:
        with self._lock:
            return self._root(thread_id).secret_seen

    def hit(self, thread_id: str, texts: list[str], known: Any = None, *, commit: bool = True) -> bool:
        """Les textes sortants d'UN appel recomposent-ils une valeur retenue (avec ce qui est déjà sorti du fil) ou une
        valeur du coffre ? `commit` : un appel laissé passer ajoute ses morceaux à ce qui est déjà sorti."""
        cands = candidates_of(texts)
        if not cands:
            return False
        grams = grams_of(cands)
        try:
            values = [v for _n, v in (known.items_by_length_desc() if known is not None else []) if v]
        except Exception:  # noqa: BLE001 — pas un coffre : la mémoire du fil reste comparée
            values = []
        with self._lock:
            r = self._root(thread_id)
            vault: list[_Entry] = []
            for v in values:  # le coffre, vu ou non : ses morceaux déjà sortis sont comptés par fil aussi
                c = canon(v)[:MAX_VALUE]
                e = r.vault.get(c)
                if e is None:
                    forms = _forms(v)
                    if forms is None:
                        continue
                    e = r.vault[c] = _Entry(forms=forms, sent=[set(), set()])
                    while len(r.vault) > self.max_values:
                        r.vault.popitem(last=False)
                vault.append(e)
            entries = list(r.values.values())
            pending: list[tuple[set[int], set[int]]] = []
            for e in [*entries, *vault]:
                for form, sent in zip(e.forms, e.sent):
                    got = _covered(form, grams)
                    if got and len(got | sent) >= need(len(form.text)):
                        return True
                    if got:
                        pending.append((sent, got))
            if commit:
                for sent, got in pending:
                    sent |= got
        return False

    def learn(self, thread_id: str, name: str, spec: Any, raw: str, known: Any = None, *, sensitive: bool = False) -> None:
        """Retient ce que le résultat BRUT d'un outil montre de sensible (avant caviardage)."""
        from nokker.qa.secrets import redact

        text = str(raw or "")
        if not text:
            return
        try:
            for _n, v in (known.items_by_length_desc() if known is not None else []):
                if v and len(v) >= MIN_VALUE and v in text:
                    self.note(thread_id, v)
        except Exception:  # noqa: BLE001 — coffre illisible : les motifs restent
            pass
        weak = sensitive or getattr(spec, "effect", None) is Effect.SECRET
        for v in redact(text, None, weak=weak, tool_keywords=True, secret_tool=weak).values.values():
            self.note(thread_id, v)

    def verdict(self, call: Any, turn: Any, known: Any = None) -> list[Verdict]:
        """REFUS d'un appel dont les textes sortants recomposent un secret du fil ou du coffre ; [] sinon."""
        name = str(getattr(call, "name", "") or "")
        if name not in OUT_TOOLS and not name.startswith("browser_"):
            return []
        texts = outgoing_texts(name, getattr(call, "arguments", None) or {})
        if not texts or not self.hit(str(getattr(turn, "thread_id", "") or ""), texts, known):
            return []
        from nokker.tools.url_guard import _REASON_SECRET, refusal_reason

        return [Verdict(gate=Gate.ACTION, decision=Decision.DENY, layer=1, rule=RULE,
                        reason=refusal_reason(_REASON_SECRET), subject=getattr(call, "id", None), code=CODE)]


__all__ = ["DECODE_DEPTH", "GRAM", "MAX_CANDIDATES", "MAX_CANDIDATE_CHARS", "MIN_VALUE", "RULE", "RedactionMemory", "canon", "candidates_of", "grams_of", "need", "outgoing_texts"]
