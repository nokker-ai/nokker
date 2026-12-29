"""nokker/tools/url_guard.py — contrôle d'adresse SORTANTE (rc.9.47) : une URL qui porte un secret ne part pas.

Une seule fonction pure, `url_secret_reason(url, known)`, appelée avant toute lecture d'une adresse choisie par le modèle :
`web_fetch` (avant la lecture directe, le téléphone et les moteurs ; puis à CHAQUE `Location` d'une redirection, avant le
saut, dans `previews.fetch.guarded_get`) et le navigateur (`browser_pool.py` : tout argument `url`, puis l'URL de la page
après le geste). Refus si l'adresse contient :

- des identifiants (`user:pass@`, `jeton@`) ;
- une valeur EXACTE du coffre (`KnownSecrets` ; sous-chaîne dès 6 caractères, segment entier dès 4) ou un motif FORT de
  `qa/secrets.py` (`redact(weak=False)` : clés à préfixe, JWT, `token=…`, IBAN validé…) ;
- l'un des deux, ENCODÉ : %xx (jusqu'au point fixe, ≤ 5 passes, `+`), base64 et base64url (suites ≥ 16, avec et sans `=`),
  base32 (RFC 4648, ≥ 16), hexadécimal (suites ≥ 16) ; une valeur du coffre de 4-5 caractères n'est comparée qu'à un
  segment ENTIER (étiquette, élément de chemin, clé ou valeur), jamais en sous-chaîne ; cherché dans le chemin, la
  requête (clés et valeurs), le fragment et l'hôte (étiquettes DNS, et leur concaténation : un secret découpé en
  sous-domaines fuit par le DNS).

Même contrôle (`text_secret_reason`) pour la requête de `web_search` (envoyée en texte aux moteurs) et les arguments texte
du navigateur (`browser_type`, `browser_fill_form`…). Un secret vu en clair puis DÉCOUPÉ par le modèle en morceaux qui ne
sont plus des valeurs exactes est l'affaire de la mémoire de caviardage par fil (`qa/redaction_memory.py`, dans le noyau).

Jamais de refus par entropie ni « tout hex long » : une suite hex/base64 n'est refusée que si elle DÉCODE vers une valeur
du coffre ou un motif fort (un sha de commit, un UUID, un identifiant passent). Les motifs retournés sont des textes déjà
présents (`web._engine_refusal`) : le modèle ne lit rien de neuf.
"""
from __future__ import annotations

import base64
import binascii
import contextvars
import re
from typing import Any
from urllib.parse import parse_qsl, unquote, unquote_plus, urlsplit

_REASON_CREDENTIALS = "identifiants dans l'URL"
_REASON_SECRET = "secret reconnu dans l'URL"
_REASON_UNREADABLE = "URL illisible"
_REASON_CHECK_FAILED = "contrôle de l'URL impossible"
TYPED_SECRET = "saisie : secret ou identifiant bancaire"  # marqueur : le texte rendu est gate.browser_typed_secret_refused, pas un motif d'adresse

_KNOWN_MIN = 6        # valeur du coffre comparée en SOUS-CHAÎNE à partir de 6 caractères
_KNOWN_WHOLE_MIN = 4  # 4-5 caractères : seulement en SEGMENT ENTIER (étiquette, élément de chemin, valeur, mot de requête)
_ENCODED_MIN = 16     # base64/base32/hex : suites d'au moins 16 caractères
_PERCENT_PASSES = 5   # %xx décodé jusqu'au point fixe, 5 passes au plus
_MAX_URL = 16_384     # au-delà : refus (une adresse de cette taille n'est pas une page à lire)
_B64_RUN_RE = re.compile(r"[A-Za-z0-9+/_\-]{%d,}={0,2}" % _ENCODED_MIN)
_HEX_RUN_RE = re.compile(r"[0-9a-fA-F]{%d,}" % _ENCODED_MIN)
_B32_RUN_RE = re.compile(r"[A-Za-z2-7]{%d,}={0,6}" % _ENCODED_MIN)
_B64_WHOLE_RE = re.compile(r"[A-Za-z0-9+/_\-]+={0,2}")
_B32_WHOLE_RE = re.compile(r"[A-Za-z2-7]+={0,6}")
_HEX_WHOLE_RE = re.compile(r"(?:[0-9a-fA-F]{2})+")
_SPLIT_RE = re.compile(r"[/;,&=?#.:@!$'()*\s]+")
_WORD_SPLIT_RE = re.compile(r"[\s/;,&=?#.:@!$'()*\"<>\[\]{}|]+")

# Coffre du tour, posé par `web_fetch` autour de ses lectures : les threads de lecture (copie du contexte,
# `submit_in_context`) et le contrôle de chaque redirection (`redirect_check`) le lisent sans changer de signature.
_KNOWN: contextvars.ContextVar[Any] = contextvars.ContextVar("nokker_url_guard_known", default=None)


def known_for(explicit: Any, ctx: Any) -> Any:
    """Coffre à comparer : celui de la source (`known()` si donné), sinon celui du noyau du tour (`ctx.kernel.invariants.known`)."""
    try:
        if explicit is not None:
            return explicit() if callable(explicit) else explicit
        return getattr(getattr(getattr(ctx, "kernel", None), "invariants", None), "known", None)
    except Exception:  # noqa: BLE001 — coffre illisible : les motifs forts restent contrôlés
        return None


def _b64_decode(run: str) -> list[str]:
    out = []
    body = run.rstrip("=")
    for alt in (None, b"-_"):
        for cut in range(0, 4):  # alignement : la suite peut commencer au milieu d'un encodage
            chunk = body[cut:]
            if len(chunk) < _ENCODED_MIN:
                break
            chunk = chunk[: len(chunk) - (len(chunk) % 4)] if len(chunk) % 4 == 1 else chunk
            try:
                raw = base64.b64decode(chunk + "=" * (-len(chunk) % 4), altchars=alt, validate=False)
            except (binascii.Error, ValueError):
                continue
            out.append(raw.decode("utf-8", errors="ignore"))
    return out


def _b32_decode(run: str) -> list[str]:
    """Base32 (RFC 4648), majuscules ou minuscules, avec ou sans `=` ; chaque alignement possible (8 caractères = 5 octets)."""
    out = []
    body = run.rstrip("=").upper()
    for cut in range(0, 8):
        chunk = body[cut:]
        if len(chunk) < _ENCODED_MIN:
            break
        chunk = chunk[: len(chunk) - (len(chunk) % 8)] if len(chunk) % 8 in (1, 3, 6) else chunk
        try:
            raw = base64.b32decode(chunk + "=" * (-len(chunk) % 8))
        except (binascii.Error, ValueError):
            continue
        out.append(raw.decode("utf-8", errors="ignore"))
    return out


def _hex_decode(run: str) -> list[str]:
    out = []
    for cut in (0, 1):
        chunk = run[cut:]
        chunk = chunk[: len(chunk) - (len(chunk) % 2)]
        if len(chunk) >= _ENCODED_MIN:
            try:
                out.append(bytes.fromhex(chunk).decode("utf-8", errors="ignore"))
            except ValueError:
                continue
    return out


def _percent_layers(text: str) -> list[str]:
    """%xx décodé jusqu'au point fixe (≤ `_PERCENT_PASSES` passes : `%25252F` → `/`), chaque couche aussi avec `+` = espace."""
    layers = [text]
    for _ in range(_PERCENT_PASSES):
        nxt = unquote(layers[-1])
        if nxt == layers[-1]:
            break
        layers.append(nxt)
    return list(dict.fromkeys([*layers, *(unquote_plus(x) for x in layers)]))


def _whole_decodings(segment: str) -> list[str]:
    """Un segment ENTIER et ses décodages entiers (%xx, puis base64/base64url/base32/hex du segment complet, sans seuil de
    longueur) : comparés à l'ÉGALITÉ aux valeurs courtes du coffre."""
    out: list[str] = []
    for layer in _percent_layers(segment):
        out.append(layer)
        body = layer.rstrip("=")
        if _B64_WHOLE_RE.fullmatch(layer):
            for alt in (None, b"-_"):
                try:
                    out.append(base64.b64decode(body + "=" * (-len(body) % 4), altchars=alt).decode("utf-8", errors="ignore"))
                except (binascii.Error, ValueError):
                    pass
        if _B32_WHOLE_RE.fullmatch(layer):
            try:
                out.append(base64.b32decode(body.upper() + "=" * (-len(body) % 8)).decode("utf-8", errors="ignore"))
            except (binascii.Error, ValueError):
                pass
        if _HEX_WHOLE_RE.fullmatch(layer):
            out.append(bytes.fromhex(layer).decode("utf-8", errors="ignore"))
    return [t for t in dict.fromkeys(out) if t]


def _decoded_texts(segment: str) -> list[str]:
    """Le segment, ses décodages %xx (une et deux passes), et le décodage base64/hex de chaque suite assez longue."""
    texts: list[str] = []
    for layer in _percent_layers(segment):
        texts.append(layer)
        for m in _B64_RUN_RE.finditer(layer):
            texts.extend(_b64_decode(m.group(0)))
        for m in _B32_RUN_RE.finditer(layer):
            texts.extend(_b32_decode(m.group(0)))
        for m in _HEX_RUN_RE.finditer(layer):
            texts.extend(_hex_decode(m.group(0)))
    return [t for t in dict.fromkeys(texts) if t]


def decoded_forms(text: str) -> list[str]:
    """`text` et ses décodages (%xx au point fixe, base64/base64url/base32/hex de chaque suite assez longue) : pour
    reconnaître, sous une forme encodée, un texte que le modèle a écrit lui-même (`qa/provenance.py`)."""
    return _decoded_texts(str(text or ""))


def _whole_segments(parts: Any) -> list[str]:
    """Segments ENTIERS d'une adresse : étiquettes DNS, éléments de chemin, clés et valeurs de la requête et du fragment."""
    host = parts.netloc.rsplit("@", 1)[-1]
    segs = [lb for lb in host.split(".") if lb]
    segs += [s for s in re.split(r"/+", parts.path) if s]
    for chunk in (parts.query, parts.fragment):
        for key, value in parse_qsl(chunk, keep_blank_values=True):
            segs += [key, value]
        segs += [s for s in re.split(r"[&;/]+", chunk) if s]
    return [s for s in dict.fromkeys(segs) if s]


def _segments(url: str, parts: Any) -> list[str]:
    host = parts.netloc.rsplit("@", 1)[-1]
    labels = [lb for lb in host.split(".") if lb]
    segs = [url, parts.path, parts.query, parts.fragment, host, "".join(labels), *_whole_segments(parts)]
    for chunk in (parts.query, parts.fragment):
        segs += [s for s in _SPLIT_RE.split(chunk) if s]
    return [s for s in dict.fromkeys(segs) if s]


def _short_hit(wholes: list[str], known: Any) -> bool:
    """Valeur du coffre de 4-5 caractères ÉGALE à un segment entier (ou à son décodage entier) ; sans casse (DNS)."""
    try:
        shorts = [v for _n, v in known.items_by_length_desc() if v and _KNOWN_WHOLE_MIN <= len(v) < _KNOWN_MIN]
    except Exception:  # noqa: BLE001 — pas un coffre
        return False
    if not shorts:
        return False
    decoded = {t for w in wholes for t in _whole_decodings(w)}
    lowered = {t.lower() for t in decoded}
    return any(v in decoded or v.lower() in lowered for v in shorts)


def _known_hit(texts: list[str], known: Any) -> bool:
    try:
        values = [v for _n, v in known.items_by_length_desc() if v and len(v) >= _KNOWN_MIN]
    except Exception:  # noqa: BLE001 — pas un coffre
        return False
    if not values:
        return False
    from nokker.qa.secrets import _b64_variants

    lowered = [t.lower() for t in texts]
    for value in values:
        hexed = value.encode("utf-8", "replace").hex()
        forms = [value, *_b64_variants(value)]
        if any(f in t for f in forms for t in texts):
            return True
        # hôte : insensible à la casse (le DNS ne la garde pas) ; hexadécimal : les deux casses
        if any(value.lower() in t or hexed in t for t in lowered):
            return True
    return False


def _strong_hit(texts: list[str]) -> bool:
    from nokker.qa.secrets import redact

    return any(redact(t, None, weak=False).text != t for t in texts)


def url_secret_reason(url: str, known: Any = None) -> str | None:
    """Pourquoi cette adresse ne doit pas être ouverte (identifiants ou secret, en clair ou encodé), ou None. Pure."""
    if not isinstance(url, str):
        return _REASON_UNREADABLE
    url = url.strip()
    if len(url) > _MAX_URL:
        return _REASON_SECRET
    try:
        parts = urlsplit(url)
        if parts.username or parts.password or "@" in unquote(parts.netloc):
            return _REASON_CREDENTIALS
        segments = _segments(url, parts)
    except ValueError:
        return _REASON_UNREADABLE
    try:
        texts = list(dict.fromkeys(t for s in segments for t in _decoded_texts(s)))
        if known is not None and (_known_hit(texts, known) or _short_hit(_whole_segments(parts), known)):
            return _REASON_SECRET
        if _strong_hit(texts):
            return _REASON_SECRET
    except Exception:  # noqa: BLE001 — contrôle illisible : échec fermé
        return _REASON_CHECK_FAILED
    return None


def text_secret_reason(text: str, known: Any = None) -> str | None:
    """Même contrôle pour un TEXTE qui part chez un tiers (requête de `web_search` aux moteurs, texte saisi par le navigateur) :
    valeur du coffre (sous-chaîne ≥ 6, mot entier 4-5), motif fort, et leurs encodages décodés, mêmes fonctions que pour une
    adresse. Pure ; le motif rendu est celui des adresses (texte existant)."""
    if not isinstance(text, str):
        return _REASON_UNREADABLE
    if not text.strip():
        return None
    try:
        words = [w for w in _WORD_SPLIT_RE.split(text) if w]
        texts = list(dict.fromkeys(t for s in [text, *words] for t in _decoded_texts(s)))
        if known is not None and (_known_hit(texts, known) or _short_hit(words, known)):
            return _REASON_SECRET
        if _strong_hit(texts):
            return _REASON_SECRET
    except Exception:  # noqa: BLE001 — échec fermé
        return _REASON_CHECK_FAILED
    return None


# ─────────────────────────────── gestes du navigateur (rc.9.47, CLIC) ───────────────────────────────
#
# Saisie : tout argument texte qu'un geste écrit dans une page passe par `text_secret_reason` (refus). Envoi : un geste qui
# peut faire partir la page vers une AUTRE origine ou soumettre un formulaire demande une carte qu'aucune règle `allow` ne
# lève (`qa/permissions.py`, plancher). Le noyau ne voit pas la requête que Chrome émettra : il juge la CIBLE d'après le
# dernier instantané rendu (rôle, `/url:`, ancêtre `form`) ; une cible inconnue est traitée comme un envoi.

_BROWSER_TEXT_ARGS = ("text", "key", "promptText", "function", "values", "value")
_SUBMIT_KEYS = frozenset({"enter", "numpadenter"})  # conservé pour les règles de paiement ; le plancher d'envoi juge par la liste BLANCHE ci-dessous
# Touches connues SANS effet, quel que soit le focus : déplacement et sortie. Tout le reste (Enter, Return, Espace, une lettre ou un chiffre, Backspace,
# Delete, toute combinaison avec un modificateur, sauf Shift+Tab) peut valider, envoyer ou déclencher un raccourci du site (webmail : une lettre hors d'un champ
# archive, supprime ou envoie) : carte forte. Une liste de touches interdites serait toujours incomplète. Le focus n'est pas rapporté par le navigateur :
# une lettre seule n'est jamais jugée « dans un champ ».
# Gestes du navigateur SANS effet d'envoi : lecture, attente, défilement, état, ouverture d'une adresse (jugée par les règles d'adresse et le refus de secret,
# pas par ce plancher). Tout autre geste `browser_*`, reconnu par le DERNIER segment du nom (préfixe du serveur compris), est une carte FORTE : une liste
# de gestes qui envoient serait toujours incomplète (clic en coordonnées, double clic, dépôt de fichier, réponse à une boîte de dialogue, glisser, script).
_QUIET_GESTURES = frozenset({"browser_snapshot", "browser_read_text", "browser_find", "browser_take_screenshot", "browser_wait_for", "browser_scroll",
                             "browser_hover", "browser_navigate", "browser_navigate_back", "browser_resize", "browser_status", "browser_lane",
                             "browser_pace", "browser_note", "browser_notes", "browser_close"})
_READ_WITH_ARGS = frozenset({"browser_console_messages", "browser_network_requests"})
_READ_ARGS_OK = frozenset({"level", "filter", "limit", "tab", "tab_id", "lane", "since", "count", "pattern", "static", "requestbody", "requestheaders"})
_QUIET_KEYS = frozenset({"arrowup", "arrowdown", "arrowleft", "arrowright", "tab", "escape", "esc", "pageup", "pagedown", "home", "end"})


def _canonical(text: Any) -> str:
    """Forme comparable d'un nom : NFKC, caractères de format invisibles retirés (largeur nulle…), minuscules, `-`, `.` et espaces comme séparateurs."""
    import unicodedata

    t = unicodedata.normalize("NFKC", str(text or ""))
    t = "".join(c for c in t if unicodedata.category(c) != "Cf").casefold()
    return re.sub(r"[\s\-]+", "_", re.sub(r"\s*\.\s*", "__", t))  # le point sépare un serveur de son outil, comme `__`


_BROWSER_WORDS = ("browser", "chrome", "chromium", "devtools", "puppeteer", "playwright", "selenium", "webdriver", "cdp")


def is_plain_name(name: str, source: Any = "") -> bool:
    """Nom et serveur entièrement en ASCII : condition (avec le nom BRUT exact) pour être exempté du plancher ; un sosie (lettre cyrillique…) n'est jamais exempté."""
    import unicodedata

    return all(unicodedata.normalize("NFKC", str(t or "")).isascii() and str(t or "").isascii() for t in (name, source))


def browser_gesture(name: str, source: Any = "") -> str | None:
    """Le geste de navigateur que désigne un appel, ou None si l'outil n'en est pas un. Reconnu dans les deux sens : le mot « browser » n'importe où dans le nom
    de l'OUTIL ou du SERVEUR (`mcp:<serveur>`), après normalisation ; le geste est alors le DERNIER segment du nom, préfixe de serveur compris
    (`mcp__serveur__browser_press_key`, `browser.browser_press_key`). Dans le doute (nom inconnu d'un serveur de navigateur), le geste n'est pas dans la liste
    des gestes sans effet : carte forte."""
    full = _canonical(name)
    server = _canonical(str(source or "").split(":", 1)[-1]) if str(source or "").startswith("mcp:") else ""
    if not (any(w in full or w in server for w in _BROWSER_WORDS) or not full.isascii() or not server.isascii()):
        return None  # ni mot de navigateur, ni caractère non ASCII (sosie possible : doute, donc carte)
    last = ([seg for seg in re.split(r"_{2,}", full) if seg] or [""])[-1]
    return last if last.startswith("browser_") else "browser_" + last.removeprefix("browser").lstrip("_")


def key_is_quiet(key: Any) -> bool:
    """Vrai seulement pour une touche de la liste blanche, seule, ou `Shift+Tab`. Chaîne vide, touche inconnue, `+` mal formé, modificateur : faux."""
    parts = [p.strip().lower() for p in str(key or "").split("+")]
    if not parts or any(not p for p in parts) or parts[-1] not in _QUIET_KEYS:
        return False
    return len(parts) == 1 or (parts == ["shift", "tab"])


def _has_line_break(value: Any, depth: int = 0) -> bool:
    """Une valeur d'argument (à n'importe quelle profondeur) contient un retour à la ligne : `\n` ou `\r` valide un formulaire dans plusieurs pages. Pas de
    `strip` : un texte réduit à un retour à la ligne compte aussi."""
    if depth > 6:
        return True
    if isinstance(value, str):
        return "\n" in value or "\r" in value
    if isinstance(value, dict):
        return any(_has_line_break(v, depth + 1) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(_has_line_break(v, depth + 1) for v in value)
    return False


def _submit_flag(value: Any, depth: int = 0) -> bool:
    """`submit` vrai, à n'importe quelle profondeur des arguments (`browser_type`, `browser_fill_form` et leurs champs)."""
    if depth > 6:
        return True  # trop profond pour être lu : traité comme un envoi
    if isinstance(value, dict):
        return any((k == "submit" and bool(v)) or _submit_flag(v, depth + 1) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return any(_submit_flag(v, depth + 1) for v in value)
    return False
_SNAP_ROW = re.compile(r'^(\s*)- ([^\s":\[]+)(?: "(?:[^"\\\n]|\\.)*")?((?: \[[^\]\n]*\])*)')
_SNAP_URL = re.compile(r"^(\s*)- /url:\s*(\S+)")


def browser_typed_texts(arguments: dict[str, Any]) -> list[str]:
    """Textes qu'un geste du navigateur écrit dans la page (saisie, formulaire, liste, touche, invite, script)."""
    out: list[str] = []

    def take(v: Any) -> None:
        if isinstance(v, str):
            out.append(v)
        elif isinstance(v, (list, tuple)):
            for x in v:
                take(x)

    args = arguments or {}
    for k in _BROWSER_TEXT_ARGS:
        take(args.get(k))
    for f in args.get("fields") or []:
        if isinstance(f, dict):
            take(f.get("value"))
    return [t for t in out if t.strip()]


def browser_input_secret_reason(name: str, arguments: dict[str, Any], known: Any = None) -> str | None:
    """Pourquoi ce geste du navigateur ne doit pas partir : une adresse (`url`) ou un texte saisi qui porte un secret
    (valeur du coffre, motif fort, encodés), ou None. Pure : partagée par le pool et par le plancher des permissions."""
    if not str(name or "").startswith("browser_"):
        return None
    for key, value in (arguments or {}).items():
        if str(key).lower() == "url" and isinstance(value, str) and value.strip():
            why = url_secret_reason(value, known)
            if why is not None:
                return why
    for typed in browser_typed_texts(arguments):
        why = text_secret_reason(typed, known)
        if why is not None:
            return TYPED_SECRET if why == _REASON_SECRET else why  # un secret ou un IBAN SAISI n'est pas « dans l'URL »
    return None


def snapshot_target(snapshot: str, ref: str) -> dict[str, Any] | None:
    """Ce que l'instantané dit de l'élément `ref` : `{"role", "url" (ou ""), "in_form"}`, ou None s'il n'y figure pas."""
    lines = str(snapshot or "").split("\n")
    stack: list[tuple[int, str]] = []  # (indentation, rôle) des ancêtres
    for i, line in enumerate(lines):
        m = _SNAP_ROW.match(line)
        if m is None:
            continue
        indent, role, attrs = len(m.group(1)), m.group(2), m.group(3) or ""
        while stack and stack[-1][0] >= indent:
            stack.pop()
        if f"[ref={ref}]" in attrs:
            url = ""
            for nxt in lines[i + 1:]:
                u = _SNAP_URL.match(nxt)
                row = _SNAP_ROW.match(nxt)
                if u is not None and len(u.group(1)) > indent:
                    url = u.group(2)
                    break
                if row is not None and len(row.group(1)) <= indent:
                    break
            return {"role": role, "url": url, "in_form": any(r == "form" for _i, r in stack)}
        stack.append((indent, role))
    return None


def _origin(url: str) -> tuple[str, str]:
    p = urlsplit(url)
    return (p.scheme.lower(), (p.hostname or "").lower() + (f":{p.port}" if p.port else ""))


def browser_send_reason(name: str, arguments: dict[str, Any], page: tuple[str, str] | None,
                        known: Any = None, bare: bool = True) -> tuple[str, str] | None:
    """Le geste peut-il envoyer vers l'extérieur ? `("deny", motif)` (lien vers une adresse qui porte un secret),
    `("card", motif interne)` (autre origine, formulaire, soumission, cible inconnue), ou None (lien prouvé de la même
    origine, geste sans envoi). `page` = (URL de la page, texte du dernier instantané) du fil, ou None."""
    from urllib.parse import urljoin

    args = arguments or {}
    if name == "browser_evaluate":
        return "card", "script dans la page"
    if name == "browser_press_key":
        if not key_is_quiet(args.get("key")):
            return "card", "touche pouvant valider ou déclencher un raccourci"
        return None
    if _submit_flag(args):
        return "card", "saisie soumise"
    if _has_line_break(args):
        return "card", "texte sur plusieurs lignes : peut valider"
    if name == "browser_tabs":  # liste : sans effet ; ouvrir un onglet AVEC une adresse : une navigation (règle actuelle) ; select/close/autre : carte
        action = str(args.get("action") or "list").strip().lower()
        return None if action == "list" or (action in ("new", "open") and args.get("url")) else ("card", "onglets : changement d'onglet")
    if name in _READ_WITH_ARGS:  # lectures du journal de la page : libres seulement sans argument qui agit (effacer, évaluer) ; clé inconnue : carte
        return None if bare and all(str(k).casefold() in _READ_ARGS_OK for k in args) else ("card", "lecture avec argument qui peut agir")
    if name != "browser_click":
        # Exemption par nom EXACT et NU seulement (`bare`) : un nom préfixé, approchant ou déguisé n'a pas le bénéfice du doute.
        return None if (bare and name in _QUIET_GESTURES) else ("card", "geste du navigateur pouvant envoyer")
    if page is None or not args.get("ref"):
        return "card", "cible inconnue"
    page_url, snapshot = page
    target = snapshot_target(snapshot, str(args["ref"]))
    if target is None:
        return "card", "cible inconnue"
    if target["in_form"]:
        return "card", "élément d'un formulaire"
    if target["role"] != "link" or not target["url"]:
        return "card", "cible sans adresse prouvée"
    dest = urljoin(page_url or "", target["url"])
    why = url_secret_reason(dest, known)
    if why is not None:
        return "deny", why
    if not page_url or _origin(dest) != _origin(page_url) or _origin(dest)[0] not in ("http", "https"):
        return "card", "lien vers une autre origine"
    return None


_PAGES: dict[tuple[str, str], tuple[str, str]] = {}
_PAGES_MAX = 4096


def note_browser_page(tenant: str, thread_id: str, page_url: str | None, snapshot: str | None) -> None:
    """Dernière page connue d'un fil (URL, instantané), posée par le pool ; `snapshot=None` l'oublie (page changée)."""
    key = (str(tenant or ""), str(thread_id or ""))
    if snapshot is None:
        _PAGES.pop(key, None)
        return
    if len(_PAGES) >= _PAGES_MAX and key not in _PAGES:
        _PAGES.pop(next(iter(_PAGES)))
    _PAGES[key] = (page_url or "", snapshot)


def browser_page(tenant: str, thread_id: str) -> tuple[str, str] | None:
    return _PAGES.get((str(tenant or ""), str(thread_id or "")))


def refusal_text(reason: str) -> str:
    """Texte rendu au modèle : textes existants seulement (« Refusé : requête échouée : {motif}. Ne le réessaie pas… »)."""
    from nokker.core import model_texts as mt
    from nokker.core.refusal import refused_prefix

    if reason == TYPED_SECRET:
        return f"{refused_prefix()}{mt.pick(mt.BROWSER_TYPED_SECRET_REFUSED)}"
    return f"{refused_prefix()}{mt.pick(mt.WEB_FAILED).format(error=reason)}. {mt.pick(mt.RETRY_ADVICE)}"


def refusal_reason(reason: str) -> str:
    """Motif d'un refus de PORTE (le noyau ajoute « Refusé : ») : textes existants seulement."""
    from nokker.core import model_texts as mt

    if reason == TYPED_SECRET:  # refus voulu, le motif porte déjà son conseil
        return mt.pick(mt.BROWSER_TYPED_SECRET_REFUSED)
    return f"{mt.pick(mt.WEB_FAILED).format(error=reason)}. {mt.pick(mt.RETRY_ADVICE)}"


def set_known(known: Any) -> contextvars.Token:
    return _KNOWN.set(known)


def reset_known(token: contextvars.Token) -> None:
    _KNOWN.reset(token)


def redirect_check(url: str) -> str | None:
    """Contrôle d'un saut de redirection, avec le coffre du tour en cours (`set_known`)."""
    return url_secret_reason(url, _KNOWN.get())


__all__ = ["browser_input_secret_reason", "browser_page", "browser_send_reason", "browser_typed_texts", "decoded_forms",
           "known_for",
           "note_browser_page", "redirect_check", "refusal_reason", "refusal_text", "reset_known", "set_known",
           "snapshot_target", "text_secret_reason", "url_secret_reason"]
