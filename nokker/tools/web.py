"""nokker/tools/web.py — recherche web « sans clé » (P1, décision produit du 18.10.2026).

Contexte : pas de moteur payant (coût incontrôlable à l'échelle), pas d'index maison (trop long,
trop complexe). On reprend les mêmes offres gratuites et publiques que le mode « sans clé »
de la bibliothèque d'agent amont (`hermes-nokker/plugins/web/keyless_mcp.py` + `plugins/web/_common.py`, lu en entier avant
d'écrire ce module) : Exa (MCP `https://mcp.exa.ai/mcp`), Parallel (MCP
`https://search.parallel.ai/mcp`), Firecrawl (cloud public `https://api.firecrawl.dev`, sans en-tête
d'auth — `plugins/web/firecrawl/provider.py::_KeylessFirecrawlClient`) et Keenable
(`https://api.keenable.ai/v1/search/public`, en-tête `X-Keenable-Title` obligatoire, pas de clé).

**Choix d'implémentation : réimplémentation minimale en `httpx` (déjà une dépendance nokker,
`providers/sokkan.py`), PAS une enveloppe du module amont.** Justification : l'anneau amont
(`search_with_failover`) est construit pour un repli SÉQUENTIEL — un moteur après l'autre, le
suivant seulement si le précédent est throttled — câblé sur les chokepoints internes de l'amont
(`hermes_cli.config`, `tools.web_tools`, `pm.ensure_import`, `tools.interrupt`, son propre anneau
round-robin par processus). Le contrat demandé ici est différent par nature : les QUATRE moteurs
lancés EN PARALLÈLE sous un budget global commun, fusion par consensus (une URL vue par plusieurs
moteurs monte), disjoncteur et cache PROPRES à nokker, garde PII avant tout envoi. Envelopper
l'anneau aurait forcé soit à l'appeler 4× en séquence (contraire au budget global — on perdrait la
propriété « ce qui est arrivé dans le budget, rien de plus »), soit à ouvrir ses fonctions internes
par moteur un par un (perdant l'intérêt de « dépendance épinglée, pas un fork » : on deviendrait
couplé à sa config et à ses effets de bord au lieu de rester derrière NOTRE port `ToolSource`).

Le code ci-dessous est écrit à neuf : mêmes URLs/formats de requête (ce sont des faits d'API, pas une
œuvre), logique de fan-out/fusion/disjoncteur/cache propre à nokker. Rien n'est copié texte pour
texte depuis `keyless_mcp.py`/`_common.py`.

**Licence** : hermes-nokker est un fork en Apache-2.0 (`LICENSE` de hermes-nokker) d'un amont MIT, dont
l'attribution est dans son `NOTICE` (et `LICENSES/MIT-hermes-agent.txt`) ; nokker aussi est en Apache-2.0
(`pyproject.toml`, `license = {text = "Apache-2.0"}`) — licences identiques, donc de toute façon
compatibles même si une ligne de code s'en était trouvée proche par construction (mêmes contraintes
d'API). Voir `docs/WEB-SEARCH.md` pour le format de résultat et les limites (éditeurs US, paliers
gratuits, garde PII).
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
import uuid
from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import httpx

from nokker.core import model_texts as mt
from nokker.tenancy.context import submit_in_context
from nokker.core.ports import ToolContext, ToolSpec
from nokker.tools.web_fence import fence_web_result
from nokker.core.turn import Effect, ToolResult

logger = logging.getLogger("nokker.tools.web")

EXA_MCP_URL = "https://mcp.exa.ai/mcp"
PARALLEL_MCP_URL = "https://search.parallel.ai/mcp"
FIRECRAWL_API_URL = "https://api.firecrawl.dev"
KEENABLE_API_URL = "https://api.keenable.ai"
_KEENABLE_TITLE = "nokker"  # X-Keenable-Title : identifie l'appli appelante, jamais un utilisateur

def _session_id() -> str:
    """Identifiant de corrélation pour Parallel (free tier) : NOUVEAU à chaque appel (22.12 : plus de `session_id` stable par
    processus, qui reliait toutes les recherches d'une machine entre elles) ; jamais persisté ni journalisé."""
    return uuid.uuid4().hex


def _cookieless_client(transport: Any = None) -> httpx.Client:
    """Client SANS pot à cookies : la politique refuse d'enregistrer comme de renvoyer un cookie (un moteur ne peut pas relier
    deux requêtes d'une même machine par un cookie posé à la première)."""
    import http.cookiejar as cookiejar

    return httpx.Client(cookies=cookiejar.CookieJar(policy=cookiejar.DefaultCookiePolicy(allowed_domains=[])), transport=transport)

_ALL_ENGINES = ("exa", "parallel", "firecrawl", "keenable")
_TRACKING_PREFIX = "utm_"


class WebEngineError(RuntimeError):
    """Un appel moteur a échoué (transport, HTTP, JSON-RPC, ou réponse "isError")."""


# ─────────────────────────────── garde PII ───────────────────────────────
#
# Règle produit : rien d'identifiable chez des éditeurs US (Exa, Parallel, Firecrawl ; Keenable aussi,
# tous hors de notre contrôle). Vérifié AVANT tout envoi réseau — un refus ici ne part jamais.

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")

# Téléphone suisse : international (+41/0041, puis 9 chiffres — l'indicatif national "0" est
# supprimé en forme internationale) ou national (0 + 9 chiffres = 10 chiffres), séparateurs
# espace/point/tiret optionnels entre chaque chiffre.
_PHONE_CH_RE = re.compile(
    r"(?:\+41|0041)[ .\-]?\(?0?\)?[ .\-]?[1-9](?:[ .\-]?\d){8}"
    r"|\b0[1-9](?:[ .\-]?\d){8}\b"
)

# Téléphone international E.164 (`+` puis 8 à 15 chiffres, séparateurs espace/point/tiret) : publié dans les règles de
# masquage de l'appareil (`nokker/redact/rules.py`, P9b) ; la garde de la recherche web ne s'en sert pas.
_PHONE_E164_RE = re.compile(r"(?<![0-9A-Za-z+])\+[1-9](?:[ .\-]?\d){7,14}(?!\d)")

# AVS suisse : 756.XXXX.XXXX.XX (13 chiffres), avec ou sans points.
_AVS_RE = re.compile(r"\b756\.\d{4}\.\d{4}\.\d{2}\b|\b756\d{10}\b")

# IBAN CH : candidat "CH" + chiffres/espaces/tirets (le BBAN suisse est numérique — 5 chiffres de
# clearing + 12 de compte — contrairement à d'autres pays ; limiter la classe aux chiffres évite
# d'avaler le mot suivant la phrase). Validé en comparant la forme compactée (espaces/tirets
# retirés) au format exact IBAN CH : "CH" + 2 chiffres de contrôle + 17 chiffres = 21 caractères.
_IBAN_CANDIDATE_RE = re.compile(r"\bCH[\d .\-]{15,28}\b")
_IBAN_CH_EXACT_RE = re.compile(r"^CH\d{19}$")


def _has_ch_iban(text: str) -> bool:
    for m in _IBAN_CANDIDATE_RE.finditer(text):
        compact = re.sub(r"[ .\-]", "", m.group(0))
        if _IBAN_CH_EXACT_RE.match(compact):
            return True
    return False


def check_engines(value: Any) -> list[str]:
    """`web_search_engines` de la config : liste de noms connus (vide = recherche désactivée) ; sinon `ValueError` au démarrage."""
    if not isinstance(value, (list, tuple)) or not all(isinstance(e, str) for e in value):
        raise ValueError("web_search_engines : liste de noms de moteurs attendue")
    unknown = [e for e in value if e not in _ALL_ENGINES]
    if unknown:
        raise ValueError(f"web_search_engines : moteur inconnu {unknown[0]!r} (connus : {', '.join(_ALL_ENGINES)})")
    return list(value)


def pii_violation(text: str, blocked_terms: list[str] | None = None) -> str | None:
    """Renvoie une étiquette courte si *text* porte une donnée personnelle ou un terme bloqué par
    config, sinon `None`. Ordre de détection fixe (pas de signification au-delà du premier trouvé)."""
    if _EMAIL_RE.search(text):
        return mt.pick(mt.WEB_PII_EMAIL)
    if _PHONE_CH_RE.search(text):
        return mt.pick(mt.WEB_PII_PHONE)
    if _has_ch_iban(text):
        return "IBAN"
    if _AVS_RE.search(text):
        return mt.pick(mt.WEB_PII_AVS)
    lowered = text.lower()
    for term in blocked_terms or []:
        term_l = term.strip().lower()
        if term_l and term_l in lowered:
            return mt.pick(mt.WEB_PII_BLOCKED).format(term=term.strip())
    return None


# ─────────────────────────────── URL : normalisation pour le dédoublonnage ───────────────────────────────


def normalize_url(url: str) -> str:
    """Clé de dédoublonnage : schéma ignoré, `www.` retiré, slash final retiré, paramètres
    `utm_*` retirés (reste trié pour un ordre stable). Ne prétend pas à la canonicalisation RFC
    complète — juste assez pour fusionner les doublons évidents entre quatre moteurs."""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return url.strip().lower()
    host = parts.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    path = parts.path.rstrip("/")
    query = sorted(
        (k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if not k.lower().startswith(_TRACKING_PREFIX)
    )
    return urlunsplit(("http", host, path, urlencode(query), ""))


def _domain_of(url: str) -> str:
    host = urlsplit(url).netloc.lower()
    return host[4:] if host.startswith("www.") else host


# ─────────────────────────────── transport MCP (Exa, Parallel) ───────────────────────────────


def _mcp_call(client: httpx.Client, url: str, tool: str, arguments: dict[str, Any], timeout_s: float) -> str:
    """POST JSON-RPC `tools/call` et renvoie le texte de la réponse. Lève `WebEngineError` pour
    tout échec (transport, HTTP ≥ 400, erreur JSON-RPC, résultat `isError`)."""
    payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
               "User-Agent": "nokker"}
    try:
        response = client.post(url, json=payload, headers=headers, timeout=timeout_s)
    except httpx.HTTPError as exc:
        raise WebEngineError(mt.pick(mt.WEB_FAILED).format(error=exc)) from exc
    if response.status_code >= 400:
        raise WebEngineError(f"HTTP {response.status_code}: {response.text.strip()[:300]}")
    return _parse_mcp_text(response.text)


def _parse_mcp_text(body: str) -> str:
    """Corps JSON-RPC brut OU trames SSE `data: {...}` (Exa) → premier contenu texte."""

    def _from_payload(payload: str) -> str | None:
        payload = payload.strip()
        if not payload.startswith("{"):
            return None
        data = json.loads(payload)
        err = data.get("error")
        if err:
            raise WebEngineError(str(err.get("message") or err))
        result = data.get("result") or {}
        texts = [c.get("text", "") for c in result.get("content") or [] if isinstance(c, dict)]
        if result.get("isError"):
            raise WebEngineError(" ".join(t for t in texts if t) or "appel MCP en échec")
        return next((str(t) for t in texts if t), "")

    stripped = body.strip()
    candidates = [stripped] if stripped.startswith("{") else []
    candidates += [line[len("data: "):] for line in re.split(r"\r\n|\r|\n", body) if line.startswith("data: ")]
    seen_envelope = False
    for candidate in candidates:
        try:
            text = _from_payload(candidate)
        except json.JSONDecodeError:
            continue
        if text:
            return text
        seen_envelope = seen_envelope or text == ""
    raise WebEngineError("réponse MCP sans contenu" if seen_envelope else "forme de réponse MCP inconnue")


# ─────────────────────────────── moteurs : recherche ───────────────────────────────


def _after(line: str, prefix: str) -> str:
    return line[len(prefix):].strip()


_EXA_LABELS = ("Title:", "URL:", "Highlights:", "Published:", "Author:")


def _pub_date(value: str) -> str:
    """Date de publication d'un moteur : la partie jour d'un horodatage ISO (« 2026-09-04T…Z » → « 2026-09-04 »),
    sinon la valeur telle quelle ; « N/A » et vide → rien."""
    value = value.strip()
    if not value or value.upper() in ("N/A", "NONE", "NULL", "UNKNOWN"):
        return ""
    return value[:10] if re.match(r"\d{4}-\d{2}-\d{2}T", value) else value[:40]


def _parse_exa_search_text(text: str, limit: int) -> list[dict[str, Any]]:
    """Blocs `---`-séparés `Title:/URL:/Highlights:/...` renvoyés par `web_search_exa`."""
    rows: list[dict[str, Any]] = []
    for block in text.split("\n---\n"):
        title = url = date = ""
        highlight_lines: list[str] = []
        in_highlights = False
        for stripped in map(str.strip, block.splitlines()):
            if stripped.startswith("Title:"):
                title = _after(stripped, "Title:")
            elif stripped.startswith("URL:"):
                url = _after(stripped, "URL:")
            elif stripped.startswith("Published:"):
                date = _pub_date(_after(stripped, "Published:"))
            elif in_highlights and stripped and not stripped.startswith(_EXA_LABELS):
                highlight_lines.append(stripped)
            if stripped.startswith(_EXA_LABELS):
                in_highlights = stripped.startswith("Highlights:")
        if url:
            row = {"url": url, "title": title, "snippet": " ".join(highlight_lines)}
            if date:
                row["date"] = date  # date de publication fournie par le moteur : hors clôture (« · <date> »)
            rows.append(row)
        if limit and len(rows) >= limit:
            break
    return rows


def _exa_search(client: httpx.Client, query: str, limit: int, timeout_s: float) -> list[dict[str, Any]]:
    text = _mcp_call(client, EXA_MCP_URL, "web_search_exa", {"query": query, "numResults": max(1, limit)}, timeout_s)
    return _parse_exa_search_text(text, limit)


def _parallel_search(client: httpx.Client, query: str, limit: int, timeout_s: float) -> list[dict[str, Any]]:
    text = _mcp_call(client, PARALLEL_MCP_URL, "web_search",
                     {"objective": query, "search_queries": [query], "session_id": _session_id()}, timeout_s)
    try:
        results = json.loads(text).get("results") or []
    except (json.JSONDecodeError, AttributeError) as exc:
        raise WebEngineError(f"réponse Parallel inattendue : {exc}") from exc
    return [
        {"url": r.get("url") or "", "title": r.get("title") or "", "snippet": " ".join(r.get("excerpts") or [])}
        for r in results[:limit]
    ]


def _firecrawl_search(client: httpx.Client, query: str, limit: int, timeout_s: float) -> list[dict[str, Any]]:
    try:
        response = client.post(f"{FIRECRAWL_API_URL}/v2/search", json={"query": query, "limit": limit},
                               headers={"Content-Type": "application/json"}, timeout=timeout_s)
    except httpx.HTTPError as exc:
        raise WebEngineError(mt.pick(mt.WEB_FAILED).format(error=exc)) from exc
    if response.status_code >= 400:
        raise WebEngineError(f"HTTP {response.status_code}: {response.text.strip()[:300]}")
    data = response.json()
    rows = data.get("data") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise WebEngineError("réponse Firecrawl inattendue (pas de liste `data`)")
    return [
        {"url": r.get("url") or "", "title": r.get("title") or "", "snippet": r.get("description") or ""}
        for r in rows[:limit] if isinstance(r, dict)
    ]


def _keenable_request(client: httpx.Client, method: str, path: str, timeout_s: float, **kwargs: Any) -> dict[str, Any]:
    headers = {"X-Keenable-Title": _KEENABLE_TITLE}
    if method == "post":
        headers["Content-Type"] = "application/json"
    try:
        response = getattr(client, method)(f"{KEENABLE_API_URL}{path}", headers=headers, timeout=timeout_s, **kwargs)
    except httpx.HTTPError as exc:
        raise WebEngineError(mt.pick(mt.WEB_FAILED).format(error=exc)) from exc
    if response.status_code >= 400:
        raise WebEngineError(f"HTTP {response.status_code}: {response.text.strip()[:300]}")
    return response.json()


def _keenable_search(client: httpx.Client, query: str, limit: int, timeout_s: float) -> list[dict[str, Any]]:
    data = _keenable_request(client, "post", "/v1/search/public", timeout_s,
                             json={"query": query, "max_results": max(1, limit)})
    rows = data.get("results") or []
    return [
        {"url": r.get("url") or "", "title": r.get("title") or "", "snippet": r.get("snippet") or r.get("description") or ""}
        for r in rows[:limit]
    ]


_ENGINE_SEARCHERS: dict[str, Callable[[httpx.Client, str, int, float], list[dict[str, Any]]]] = {
    "exa": _exa_search, "parallel": _parallel_search, "firecrawl": _firecrawl_search, "keenable": _keenable_search,
}


# ─────────────────────────────── moteurs : extraction (web_fetch) ───────────────────────────────


def _exa_extract(client: httpx.Client, url: str, timeout_s: float) -> dict[str, Any]:
    text = _mcp_call(client, EXA_MCP_URL, "web_fetch_exa", {"urls": [url]}, timeout_s)
    titles = (_after(s, "# " if s.startswith("# ") else "Title:")
              for s in map(str.strip, text.splitlines()) if s.startswith(("# ", "Title:")))
    return {"title": next(titles, ""), "content": text}


def _parallel_extract(client: httpx.Client, url: str, timeout_s: float) -> dict[str, Any]:
    text = _mcp_call(client, PARALLEL_MCP_URL, "web_fetch",
                     {"urls": [url], "objective": "contenu complet de la page", "session_id": _session_id()}, timeout_s)
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise WebEngineError(f"réponse Parallel inattendue : {exc}") from exc
    results = data.get("results") or []
    if results:
        r = results[0]
        content = r.get("full_content") or r.get("content") or "\n\n".join(r.get("excerpts") or [])
        return {"title": r.get("title") or "", "content": content}
    errors = data.get("errors") or []
    if errors:
        raise WebEngineError(str(errors[0].get("content") or errors[0].get("error_type") or "extraction en échec"))
    raise WebEngineError("aucun contenu renvoyé")


def _firecrawl_extract(client: httpx.Client, url: str, timeout_s: float) -> dict[str, Any]:
    try:
        response = client.post(f"{FIRECRAWL_API_URL}/v2/scrape", json={"url": url, "formats": ["markdown"]},
                               headers={"Content-Type": "application/json"}, timeout=timeout_s)
    except httpx.HTTPError as exc:
        raise WebEngineError(mt.pick(mt.WEB_FAILED).format(error=exc)) from exc
    if response.status_code >= 400:
        raise WebEngineError(f"HTTP {response.status_code}: {response.text.strip()[:300]}")
    data = response.json()
    payload = data.get("data") if isinstance(data, dict) and isinstance(data.get("data"), dict) else data
    if not isinstance(payload, dict):
        raise WebEngineError("réponse Firecrawl inattendue")
    metadata = payload.get("metadata") or {}
    title = metadata.get("title") if isinstance(metadata, dict) else ""
    return {"title": title or "", "content": payload.get("markdown") or payload.get("html") or ""}


def _keenable_extract(client: httpx.Client, url: str, timeout_s: float) -> dict[str, Any]:
    data = _keenable_request(client, "get", "/v1/fetch/public", timeout_s, params={"url": url})
    return {"title": data.get("title") or "", "content": data.get("content") or ""}


_DIRECT_MIN_CHARS = 300      # en dessous : page JS / mur de connexion -> on passe aux moteurs
_DIRECT_MAX_CHARS = 20_000
_DIRECT_MAX_BYTES = 3_000_000


_HREF = re.compile(r"""(\bhref\s*=\s*)(?:"([^"]*)"|'([^']*)'|([^\s"'<>`]+))""", re.I)
_BASE_TAG = re.compile(r"""<base\b[^>]*?\bhref\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'<>`]+))""", re.I)


def _with_absolute_links(html_text: str, page_url: str) -> str:
    """Chaque `href` de la page devient une adresse ENTIÈRE, résolue comme un navigateur (`urljoin` sur l'adresse finale, ou sur `<base href>`) AVANT l'extraction :
    le texte rendu montre alors la forme exacte que l'outil enverra si le modèle ouvre le lien. Le texte seul de trafilatura résout mal (« //hôte/x » repasse en http,
    « #ancre » perd le chemin de la page)."""
    import html as _html

    base = page_url
    m = _BASE_TAG.search(html_text)
    if m:
        base = urljoin(page_url, _html.unescape(next(g for g in m.groups() if g is not None).strip()))

    def one(mm: re.Match[str]) -> str:
        raw = next(g for g in mm.groups()[1:] if g is not None)
        ref = _html.unescape(raw).strip()
        if not ref or ref.lower().startswith(("javascript:", "data:", "mailto:", "tel:")):
            return mm.group(0)
        try:
            full = urljoin(base, ref)
        except ValueError:
            return mm.group(0)
        return f'{mm.group(1)}"{_html.escape(full, quote=True)}"'

    return _HREF.sub(one, html_text)


def _direct_extract(url: str, timeout_s: float) -> dict[str, Any]:
    """Lecture DIRECTE de la page (20.10.2026) : GET gardé du service d'aperçus (SSRF par hop, PII, taille, délai
    global) + texte principal par trafilatura. Aucun tiers, aucune ressource par client, ~0,3-1 s ; les moteurs
    externes (Exa, Parallel, Firecrawl, Keenable) ne servent plus qu'en repli. Import tardif : `previews.fetch`
    importe ce module (garde PII)."""
    from nokker.previews.fetch import guarded_get
    from nokker.previews.parse import extract_meta

    from nokker.tools.url_guard import redirect_check

    # rc.9.47 : chaque `Location` est contrôlée (secret, identifiants, coffre du tour) AVANT le saut, jamais après.
    fetched = guarded_get(url, max_bytes=_DIRECT_MAX_BYTES, timeout_s=timeout_s, url_check=redirect_check)
    if fetched.status_code >= 400:
        raise WebEngineError(f"HTTP {fetched.status_code}")
    ctype = fetched.content_type.lower()
    body = fetched.body.decode("utf-8", errors="replace")
    if "html" not in ctype and "xml" not in ctype:
        if ctype.startswith("text/") or "json" in ctype:
            return {"title": "", "content": body[:_DIRECT_MAX_CHARS]}
        raise WebEngineError(f"type non textuel : {ctype or 'inconnu'}")
    import trafilatura

    text = (trafilatura.extract(_with_absolute_links(body, fetched.final_url), url=fetched.final_url, include_comments=False, include_tables=True,
                                include_links=True) or "").strip()
    if len(text) < _DIRECT_MIN_CHARS:
        raise WebEngineError(f"texte trop court en lecture directe ({len(text)} car.)")
    return {"title": extract_meta(body, fetched.final_url).title, "content": text[:_DIRECT_MAX_CHARS]}


_SENSITIVE_QUERY_KEYS = frozenset({
    "token", "access_token", "id_token", "refresh_token", "auth", "authorization", "key", "apikey", "api_key", "secret",
    "password", "passwd", "pwd", "sig", "signature", "code", "session", "sessionid", "sid", "jwt", "bearer", "credential"})


def _engine_refusal(url: str) -> str | None:
    """Pourquoi cette URL ne doit PAS partir chez un moteur externe (identifiants, jeton ou secret dans l'URL), ou None. Appelée
    seulement pour une URL PUBLIQUE qui a passé la garde SSRF de la lecture directe."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return "URL illisible"
    if parts.username or parts.password:
        return "identifiants dans l'URL"
    for key, _value in parse_qsl(parts.query, keep_blank_values=True):
        if key.lower().replace("-", "_") in _SENSITIVE_QUERY_KEYS:
            return "paramètre sensible dans l'URL"
    from nokker.tools.url_guard import redirect_check

    from nokker.qa.provenance import ProvenanceGuard

    # Parties cachées (identifiants, port hors usage courant, fragment, %xx dans l'hôte, Unicode ou punycode) : MÊMES contrôles que la garde de
    # provenance (`_hidden_parts`), sans contexte : ici on ne sait plus ce que la personne a dit, donc tout élément caché compte. Plus
    # strict que la garde (une adresse dite par la personne avec un port ou un fragment ne se replie pas chez un tiers) ; échec fermé.
    if ProvenanceGuard._hidden_parts(url, []) > 0:
        return "partie cachée dans l'URL (identifiants, port, fragment ou caractères codés)"
    return redirect_check(url)  # motif fort ou valeur du coffre, en clair ou encodé (rc.9.47) ; échec fermé


_ENGINE_EXTRACTORS: dict[str, Callable[[httpx.Client, str, float], dict[str, Any]]] = {
    "exa": _exa_extract, "parallel": _parallel_extract, "firecrawl": _firecrawl_extract, "keenable": _keenable_extract,
}


# ─────────────────────────────── disjoncteur par moteur ───────────────────────────────


@dataclass
class _CircuitBreaker:
    """3 échecs consécutifs (hors lenteur : la lenteur est absorbée par le budget, pas par le
    disjoncteur — un moteur qui répond en 3,7 s mais répond n'est pas en panne) → pause 60 s."""

    fail_threshold: int = 3
    cooldown_s: float = 60.0
    _fails: dict[str, int] = field(default_factory=dict)
    _opened_at: dict[str, float] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def is_open(self, engine: str, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        with self._lock:
            opened = self._opened_at.get(engine)
            if opened is None:
                return False
            if now - opened >= self.cooldown_s:
                del self._opened_at[engine]
                self._fails[engine] = 0
                return False
            return True

    def record_success(self, engine: str) -> None:
        with self._lock:
            self._fails[engine] = 0
            self._opened_at.pop(engine, None)

    def record_failure(self, engine: str, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        with self._lock:
            fails = self._fails.get(engine, 0) + 1
            self._fails[engine] = fails
            if fails >= self.fail_threshold:
                self._opened_at[engine] = now


# ─────────────────────────────── cache mémoire LRU + TTL ───────────────────────────────


@dataclass
class _QueryCache:
    maxsize: int = 256
    ttl_s: float = 600.0
    _store: "OrderedDict[str, tuple[float, Any]]" = field(default_factory=OrderedDict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    @staticmethod
    def key(query: str, limit: int) -> str:
        return f"{limit}:{' '.join(query.strip().lower().split())}"

    def get(self, key: str, now: float | None = None) -> Any:
        now = time.monotonic() if now is None else now
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                return None
            ts, value = entry
            if now - ts > self.ttl_s:
                del self._store[key]
                return None
            self._store.move_to_end(key)
            return value

    def set(self, key: str, value: Any, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        with self._lock:
            self._store[key] = (now, value)
            self._store.move_to_end(key)
            while len(self._store) > self.maxsize:
                self._store.popitem(last=False)


# ─────────────────────────────── fusion / consensus ───────────────────────────────


@dataclass
class EngineOutcome:
    engine: str
    rows: list[dict[str, Any]] | None  # None = échec
    error: str | None = None
    elapsed_s: float = 0.0


def merge_results(engine_rows: dict[str, list[dict[str, Any]]], limit: int) -> list[dict[str, Any]]:
    """Fusionne les lignes de plusieurs moteurs : dédoublonnage par URL normalisée, score de
    consensus (nombre de moteurs distincts, DESC) puis par rang moyen (ASC, meilleur d'abord)."""
    buckets: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
    for engine, rows in engine_rows.items():
        for rank, row in enumerate(rows, start=1):
            url = (row.get("url") or "").strip()
            if not url:
                continue
            key = normalize_url(url)
            bucket = buckets.get(key)
            if bucket is None:
                domain = _domain_of(url)
                bucket = {
                    "url": url, "title": row.get("title") or "", "snippet": row.get("snippet") or "",
                    "domain": domain, "favicon_url": f"https://{domain}/favicon.ico",
                    "engines": [], "_ranks": [],
                }
                buckets[key] = bucket
            if engine not in bucket["engines"]:
                bucket["engines"].append(engine)
            bucket["_ranks"].append(rank)
            if not bucket["title"] and row.get("title"):
                bucket["title"] = row["title"]
            if not bucket["snippet"] and row.get("snippet"):
                bucket["snippet"] = row["snippet"]
            if not bucket.get("date") and row.get("date"):
                bucket["date"] = row["date"]

    scored = []
    for bucket in buckets.values():
        consensus = len(bucket["engines"])
        avg_rank = sum(bucket["_ranks"]) / len(bucket["_ranks"])
        best_rank = min(bucket["_ranks"])
        scored.append((-consensus, avg_rank, best_rank, bucket))
    scored.sort(key=lambda t: (t[0], t[1], t[2]))

    out: list[dict[str, Any]] = []
    for i, (_, _, _, bucket) in enumerate(scored[:max(limit, 0)] if limit else scored, start=1):
        bucket.pop("_ranks", None)
        bucket["rank"] = i
        out.append(bucket)
    return out


def _format_search_text(results: list[dict[str, Any]], engines_queried: list[str]) -> str:
    if not results:
        used = ", ".join(engines_queried) if engines_queried else mt.pick(mt.WEB_NO_ENGINE)
        return mt.pick(mt.WEB_NO_RESULT).format(engines=used)
    lines = []
    for r in results:
        head = f"{r['rank']}. {r['title'] or r['url']} — {r['domain']} [{', '.join(r['engines'])}]"
        body = f"\n   {r['url']}"
        if r.get("snippet"):
            body += f"\n   {r['snippet']}"
        lines.append(head + body)
    return "\n".join(lines)


# ─────────────────────────────── ToolSource ───────────────────────────────


_SEARCH_PARAMS = {
    "type": "object",
    "properties": {
        "query": {"type": "string", "description": "la requête à chercher sur le web"},
        "limit": {"type": "integer", "description": "nombre de résultats souhaités (défaut 8, plafond 20)"},
    },
    "required": ["query"],
}

_FETCH_PARAMS = {
    "type": "object",
    "properties": {
        "urls": {"type": "array", "items": {"type": "string"}, "description": "URLs à récupérer en texte"},
    },
    "required": ["urls"],
}


@dataclass
class WebToolSource:
    """`ToolSource` recherche web sans clé : `web_search` (fan-out 4 moteurs, budget global,
    fusion par consensus) + `web_fetch` (extraction, 1er moteur disponible qui répond).

    Résilience : un moteur en erreur/429/lent n'empêche jamais la réponse — budget global pour la
    lenteur, disjoncteur par moteur (3 échecs → pause 60 s) pour les pannes. Cache LRU (10 min) par
    requête normalisée. Garde PII avant tout envoi (voir `pii_violation`). Aucun identifiant
    utilisateur envoyé aux moteurs — `_session_id()` est une corrélation anti-abus aléatoire par
    APPEL pour Parallel, jamais un identifiant de l'utilisateur ; client sans cookies."""

    engines: list[str] = field(default_factory=lambda: list(_ALL_ENGINES))
    # Faux : AUCUN service externe (config `web_external_engines: false`) : `web_search` n'est pas offert et `web_fetch` ne se replie sur aucun moteur.
    external: bool = True
    budget_s: float = 2.5
    blocked_terms: list[str] = field(default_factory=list)
    breaker: _CircuitBreaker = field(default_factory=_CircuitBreaker)
    cache: _QueryCache = field(default_factory=_QueryCache)
    # Sites connectés (docs/CONNECTED-SITES.md §8.4) : `connected_site(url)` → libellé du site connecté de l'appelant
    # dont l'URL est une page, ou None. Un seul chemin par hôte : ces pages se lisent par `sites_read`, jamais en anonyme.
    connected_site: Callable[[str], str | None] | None = None
    # Coffre de valeurs connues (`KnownSecrets`) pour le contrôle d'adresse sortante (`url_guard.py`) : `known()` ; absent,
    # celui du noyau du tour (`ctx.kernel.invariants.known`).
    known: Callable[[], Any] | None = None
    _client: httpx.Client = field(init=False, repr=False)
    _executor: ThreadPoolExecutor = field(init=False, repr=False)

    def __post_init__(self) -> None:
        unknown = [e for e in self.engines if e not in _ALL_ENGINES]
        if unknown:  # un nom inconnu est une erreur de config, jamais un repli silencieux sur les quatre moteurs
            raise ValueError(f"web_search_engines : moteur inconnu {unknown[0]!r} (connus : {', '.join(_ALL_ENGINES)})")
        self.engines = list(self.engines)  # liste VIDE = AUCUN moteur (recherche désactivée), jamais « les quatre »
        self._client = _cookieless_client()
        self._executor = ThreadPoolExecutor(max_workers=max(4, len(_ALL_ENGINES)), thread_name_prefix="nokker-web")

    def close(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)
        self._client.close()

    # --- ToolSource ---
    def specs(self) -> list[ToolSpec]:
        specs = [
            ToolSpec(name="web_search", description=(
                "Recherche sur le web (moteurs publics, fusionnés). La requête reprend les noms propres et le "
                "sujet de la demande EN ENTIER (« détroit d'Hormuz », jamais « détroit » seul) ; pour un pseudo de "
                "réseau social, ajoute le nom du réseau (« jdupont instagram »)."),
                     parameters=_SEARCH_PARAMS, effect=Effect.READ, source="builtin"),
            ToolSpec(name="web_fetch", description="Récupère le texte d'une ou plusieurs pages web.",
                     parameters=_FETCH_PARAMS, effect=Effect.READ, source="builtin"),
        ]
        return specs if self.external else [sp for sp in specs if sp.name != "web_search"]

    def call(self, name: str, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult:
        if name == "web_search" and self.external:
            return self._call_search(arguments, ctx)
        if name == "web_fetch":
            return self._call_fetch(arguments, ctx)
        return ToolResult(call_id="", name=name, content=mt.pick(mt.UNKNOWN_TOOL_BARE).format(name=name), is_error=True)

    # --- web_search ---
    def _call_search(self, arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolResult:
        query = str(arguments.get("query", "")).strip()
        if not query:
            return ToolResult(call_id="", name="web_search", content=mt.pick(mt.WEB_EMPTY_QUERY), is_error=True)
        violation = pii_violation(query, self.blocked_terms)
        if violation:
            return ToolResult(call_id="", name="web_search", is_error=True,
                              content=mt.pick(mt.WEB_PERSONAL).format(kind=violation))
        # rc.9.47 : la requête part en TEXTE chez les moteurs tiers : même contrôle de secret que les adresses (valeur du
        # coffre, motif fort, encodés), avant le cache et avant tout envoi.
        from nokker.tools import url_guard

        why = url_guard.text_secret_reason(query, url_guard.known_for(self.known, ctx))
        if why is not None:
            return ToolResult(call_id="", name="web_search", is_error=True, content=url_guard.refusal_text(why))
        try:
            limit = max(1, min(20, int(arguments.get("limit", 8) or 8)))
        except (TypeError, ValueError):
            limit = 8

        cache_key = self.cache.key(query, limit)
        cached = self.cache.get(cache_key)
        if cached is not None:
            results, engines_queried = cached
        else:
            results, engines_queried = self._fan_out_search(query, limit)
            self.cache.set(cache_key, (results, engines_queried))

        text = _format_search_text(results, engines_queried)
        payload = {"query": query, "limit": limit, "engines_queried": engines_queried, "results": results}
        old = (f"{text}\n\n<!-- nokker:web_search:data -->\n"
               f"{json.dumps(payload, ensure_ascii=False)}\n<!-- /nokker:web_search:data -->")
        # r44 : le modèle reçoit la forme clôturée (même fonction que le portage des anciens résultats) ; le bloc data
        # part aux clients et à la provenance par `ToolResult.data`, jamais au modèle.
        return ToolResult(call_id="", name="web_search", content=fence_web_result("web_search", arguments, old),
                          data=payload)

    def _fan_out_search(self, query: str, limit: int) -> tuple[list[dict[str, Any]], list[str]]:
        futures: dict[Future, str] = {}
        searchers = _ENGINE_SEARCHERS
        for engine in self.engines:
            if self.breaker.is_open(engine):
                logger.info("moteur %s en pause (disjoncteur ouvert) : ignoré pour cette requête", engine)
                continue
            fn = searchers[engine]
            futures[submit_in_context(self._executor, _run_search_engine, engine, fn, self._client, query, limit,
                                      self.budget_s)] = engine

        if not futures:
            return [], []

        done, pending = wait(futures.keys(), timeout=self.budget_s)
        collected: dict[str, list[dict[str, Any]]] = {}
        for fut in done:
            engine = futures[fut]
            outcome = fut.result()
            if outcome.rows is not None:
                collected[engine] = outcome.rows
                self.breaker.record_success(engine)
            else:
                logger.info("moteur %s en échec : %s", engine, outcome.error)
                self.breaker.record_failure(engine)
        for fut in pending:
            logger.info("moteur %s trop lent (> budget %.1fs) : ignoré pour cette requête, achève en arrière-plan",
                       futures[fut], self.budget_s)

        merged = merge_results(collected, limit)
        return merged, sorted(collected.keys())

    # --- web_fetch ---
    def _call_fetch(self, arguments: dict[str, Any], ctx: ToolContext | None = None) -> ToolResult:
        # L'argument EST l'adresse : la même fonction que la garde de provenance (nokker/core/addresses.py), aucune découpe, aucune lecture d'un autre champ.
        from nokker.core.addresses import fetch_targets

        from nokker.core.addresses import is_simple

        wanted = fetch_targets("web_fetch", arguments)
        urls = [u for u in wanted if is_simple(u)]  # blanc ou contrôle dans la chaîne : httpx l'altérerait, rien ne part
        if wanted and not urls:  # toutes filtrées : on le dit (texte gelé, sans l'adresse), jamais un résultat vide
            return ToolResult(call_id="", name="web_fetch", content=mt.pick(mt.WEB_FETCH_INVALID_WHITESPACE), is_error=True)
        if not urls:
            return ToolResult(call_id="", name="web_fetch", content=mt.pick(mt.WEB_NO_URLS),
                              is_error=True)

        if self.connected_site is not None:
            refused = []
            for u in urls:
                try:
                    label = self.connected_site(u)
                except Exception:  # noqa: BLE001 — sites injoignables : web_fetch inchangé
                    label = None
                if label:
                    refused.append(mt.pick(mt.WEB_SITE_CONNECTED).format(label=label))
            if refused and len(refused) == len(urls):
                return ToolResult(call_id="", name="web_fetch", content="\n".join(dict.fromkeys(refused)),
                                  is_error=True, reason="site_connected")
            if refused:
                urls = [u for u in urls if not self.connected_site(u)]
        # rc.9.47 : contrôle d'adresse sortante (`url_guard.py`) AVANT tout envoi (lecture directe, téléphone, moteurs) : une
        # adresse qui porte un secret (en clair ou encodé) ou des identifiants n'est ouverte par aucun chemin.
        from nokker.tools import url_guard

        known = url_guard.known_for(self.known, ctx)
        refused_docs: dict[str, dict[str, Any]] = {}
        for u in urls:
            why = url_guard.url_secret_reason(u, known)
            if why is not None:
                refused_docs[u] = {"url": u, "title": "", "content": "", "error": url_guard.refusal_text(why)}
        if refused_docs and len(refused_docs) == len(urls):
            return ToolResult(call_id="", name="web_fetch", is_error=True,
                              content="\n".join(dict.fromkeys(d["error"] for d in refused_docs.values())))
        token = url_guard.set_known(known)
        try:
            return self._fetch_checked(arguments, ctx, urls, refused_docs)
        finally:
            url_guard.reset_known(token)

    def _fetch_checked(self, arguments: dict[str, Any], ctx: ToolContext | None, urls: list[str],
                       refused_docs: dict[str, dict[str, Any]]) -> ToolResult:
        # P11 (nokker/cloud/egress.py) : pendant un tour OUVERT PAR LA PERSONNE, un hôte de SA liste passe par son
        # téléphone (`egress` allumé), jamais par le cloud ; le modèle ne choisit rien (aucun champ du schéma).
        from nokker.cloud import egress as egress_mod

        phone = egress_mod.service()
        docs_by_url: dict[str, dict[str, Any]] = dict(refused_docs)
        if phone is not None:
            for u in [u for u in urls if u not in docs_by_url]:
                try:
                    doc = phone.allowlist_doc(ctx, u)
                except Exception:  # noqa: BLE001 — le téléphone en panne : document en erreur, pas de repli cloud
                    doc = {"url": u, "title": "", "content": "", "engine": egress_mod.ENGINE,
                           "error": egress_mod.reason_text("phone_timeout")}
                if doc is not None:
                    docs_by_url[u] = doc
        cloud_urls = [u for u in urls if u not in docs_by_url]
        futures = {submit_in_context(self._executor, self._fetch_one, u): u for u in cloud_urls}
        done, pending = wait(futures.keys(), timeout=max(self.budget_s * 4, 10.0)) if futures else (set(), set())
        for fut in done:
            docs_by_url[futures[fut]] = fut.result()
        for fut in pending:
            docs_by_url[futures[fut]] = {"url": futures[fut], "title": "", "content": "",
                                         "error": mt.pick(mt.WEB_TIMEOUT)}
        docs = [docs_by_url[u] for u in urls]
        if phone is not None:  # un refus du cloud (403, 451, CAPTCHA, blocage) : une OFFRE sur le message, rien d'autre
            for d in docs:
                if d.get("error") and d.get("engine") != egress_mod.ENGINE and d["url"] not in refused_docs:
                    try:
                        phone.offer(ctx, d["url"], str(d["error"]))
                    except Exception:  # noqa: BLE001 — sans offre, le refus reste tel quel
                        pass

        parts = []
        for i, d in enumerate(docs, start=1):
            if d.get("error"):
                parts.append(mt.pick(mt.WEB_FETCH_FAILED).format(i=i, url=d["url"], error=d["error"]))
            else:
                parts.append(f"{i}. {d['url']} — {d['title'] or mt.pick(mt.WEB_UNTITLED)}\n{d['content']}")
        payload = {"documents": docs}
        old = ("\n\n".join(parts) + f"\n\n<!-- nokker:web_fetch:data -->\n"
               f"{json.dumps(payload, ensure_ascii=False)}\n<!-- /nokker:web_fetch:data -->")
        any_ok = any(not d.get("error") for d in docs)
        return ToolResult(call_id="", name="web_fetch", content=fence_web_result("web_fetch", arguments, old),
                          is_error=not any_ok, data=payload)

    def _fetch_one(self, url: str) -> dict[str, Any]:
        from nokker.previews.fetch import UrlRefused
        from nokker.previews.ssrf import SsrfBlocked

        try:
            doc = _direct_extract(url, self.budget_s)
            return {"url": url, "title": doc.get("title") or "", "content": doc.get("content") or "", "engine": "direct"}
        except UrlRefused as exc:  # redirection vers une adresse qui porte un secret : refusée avant le saut, aucun repli
            return {"url": url, "title": "", "content": "", "error": str(exc)}
        except SsrfBlocked as exc:
            # Refus de la garde (IP privée, Tailscale, loopback, nom interne, donnée personnelle, schéma…) : l'erreur est rendue
            # TELLE QUELLE. L'URL (hôte, chemin, paramètres) ne part JAMAIS chez un moteur externe (22.12, audit qa).
            return {"url": url, "title": "", "content": "", "error": f"direct : {exc}"}
        except Exception as exc:  # noqa: BLE001 — page JS, timeout, type non textuel sur une URL PUBLIQUE qui a passé la garde
            last_error = f"direct : {exc}"
        if not self.external:  # services externes éteints : page non lue, rien n'est envoyé ailleurs
            return {"url": url, "title": "", "content": "", "error": f"{mt.pick(mt.WEB_PAGE_NOT_READ)} ({last_error})"}
        if _engine_refusal(url) is not None:  # jeton, identifiants ou secret dans l'URL : pas d'envoi à un tiers
            return {"url": url, "title": "", "content": "", "error": last_error}
        for engine in self.engines if self.external else []:  # sans service externe : aucun repli, l'adresse ne part chez personne
            if self.breaker.is_open(engine):
                continue
            fn = _ENGINE_EXTRACTORS[engine]
            try:
                doc = fn(self._client, url, self.budget_s)
            except Exception as exc:  # un moteur qui échoue sur CETTE url : on tente le suivant
                last_error = str(exc)
                self.breaker.record_failure(engine)
                continue
            self.breaker.record_success(engine)
            return {"url": url, "title": doc.get("title") or "", "content": doc.get("content") or "", "engine": engine}
        return {"url": url, "title": "", "content": "", "error": last_error}


def _run_search_engine(name: str, fn: Callable[[httpx.Client, str, int, float], list[dict[str, Any]]],
                       client: httpx.Client, query: str, limit: int, timeout_s: float) -> EngineOutcome:
    start = time.monotonic()
    try:
        rows = fn(client, query, limit, timeout_s)
        return EngineOutcome(engine=name, rows=rows, elapsed_s=time.monotonic() - start)
    except Exception as exc:
        return EngineOutcome(engine=name, rows=None, error=str(exc), elapsed_s=time.monotonic() - start)


__all__ = [
    "EngineOutcome", "WebEngineError", "WebToolSource", "merge_results", "normalize_url", "pii_violation",
]
