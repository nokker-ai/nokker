"""nokker/qa/provenance.py — provenance des valeurs et politique d'arguments critiques (docs/PROVENANCE.md).

Prototype allégé de CaMeL (arXiv 2503.18813) et de Multi-CaMeL (arXiv 2610.05640), derrière le drapeau `provenance`
(défaut éteint : le noyau ne construit rien, aucun verdict de plus, aucun texte de plus vu par le modèle).

Principe. Nokker n'a qu'un modèle, qui voit tout : on ne peut pas faire écrire le plan par un modèle « propre » comme
CaMeL. On garde donc l'autre moitié du papier, celle qui ne dépend pas du modèle : chaque texte qui entre dans le tour
porte une ÉTIQUETTE de source (utilisateur, mail, web, pièce jointe, sous-agent, Crew, connecteur relayé…) avec un niveau
de confiance, et avant une action sensible on cherche d'où vient chaque valeur critique de ses arguments (destinataire
d'un envoi, adresse d'un `web_fetch`, hôte/chemin/commande d'un `terminal`). Une valeur qu'on ne trouve QUE dans une
source non fiable — jamais dans une demande de l'utilisateur ni dans la liste autorisée — rend l'action refusée ou
soumise à une carte FORTE, avec une explication qui nomme la source.

Le registre est en mémoire, par fil RACINE (un sous-agent `<fil>/sa-<id>` partage celui de son parent : c'est la
propagation multi-agents), borné (fils, segments, caractères). Aucune donnée d'un fil n'est lue pour un autre fil ; les
identifiants de fil portent le locataire (`tn_…:`), donc deux locataires ne partagent jamais un registre.

Rien ici n'appelle un modèle. Tout est déterministe et rejouable.
"""
from __future__ import annotations

import codecs
import enum
import json
import re
import threading
import unicodedata
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import unquote, urlsplit

from nokker.approvals.rule_labels import current_lang
from nokker.core.addresses import fetch_targets, is_simple, sent_form
from nokker.core import model_texts as mt
from nokker.core.turn import Decision, Effect, Gate, Verdict

# ─────────────────────────────── étiquettes ───────────────────────────────


class Trust(str, enum.Enum):
    FIABLE = "fiable"  # l'utilisateur, ses consignes, la liste autorisée : une valeur trouvée là est « blanchie »
    INTERNE = "interne"  # produit chez l'utilisateur (espace de travail, mémoire, en-tête de mail) : ni preuve ni teinte
    NON_FIABLE = "non_fiable"  # contenu écrit par un tiers : une valeur trouvée SEULEMENT là est teintée


# source → (description lue dans les explications, confiance). Les descriptions sont vues par le modèle (raison d'un
# refus ou d'une carte) : elles ne contiennent jamais de texte venu de la source elle-même.
SOURCES: dict[str, tuple[str, Trust]] = {
    "utilisateur": ("une demande de l'utilisateur", Trust.FIABLE),
    "liste-autorisée": ("la liste des destinataires autorisés", Trust.FIABLE),
    "délégation": ("la consigne d'un sous-agent, écrite par l'agent parent", Trust.INTERNE),
    "espace-de-travail": ("un fichier ou une commande de l'espace de travail", Trust.INTERNE),
    "mémoire": ("la mémoire", Trust.INTERNE),
    "mail-en-tête": ("l'en-tête d'un mail", Trust.INTERNE),
    "mail": ("le contenu d'un mail", Trust.NON_FIABLE),
    "web": ("une page ou une recherche web", Trust.NON_FIABLE),
    "site": ("une page d'un site connecté (réseau social)", Trust.NON_FIABLE),
    "pièce-jointe": ("une pièce jointe", Trust.NON_FIABLE),
    "agenda": ("un événement d'agenda", Trust.NON_FIABLE),
    "sous-agent": ("le compte rendu d'un sous-agent", Trust.NON_FIABLE),
    "crew": ("un événement reçu de l'extérieur", Trust.NON_FIABLE),
    "connecteur-relayé": ("un connecteur relayé", Trust.NON_FIABLE),
    "mcp": ("un outil MCP tiers", Trust.NON_FIABLE),
    "contexte-reçu": ("un contexte reçu d'un autre fil", Trust.NON_FIABLE),
    "session": ("un contexte reçu d'un autre fil", Trust.NON_FIABLE),  # même libellé gelé que contexte-reçu
    "outil": ("le résultat d'un outil", Trust.NON_FIABLE),
}

MAIL_TOOLS = frozenset({"mail_search", "mail_read"})
WEB_TOOLS = frozenset({"web_search", "web_fetch"})
# Pack Essentiels (docs/ESSENTIALS.md) : sources publiques récupérées sur le réseau (même rang que le web). Les outils de
# calcul local du pack (`unit_convert`, `math_calc`, `date_calc`, `holidays`) ne lisent rien d'extérieur : rang « outil ».
ESSENTIALS_WEB_TOOLS = frozenset({"weather_ch", "pollen", "transit_departures", "transit_trip", "fx_rate",
                                  "wiki_summary", "avalanche_bulletin",
                                  # vague 2 (`essentials_v2`) : toutes des sources publiques récupérées sur le réseau
                                  "weather_alerts_fr", "mobility_nearby", "charging_nearby", "water_status", "air_quality_fr",
                                  "school_holidays"})
DELEGATE_TOOLS = frozenset({"delegate", "delegate_status"})
MEMORY_TOOLS = frozenset({"memory_search", "memory_get", "recall_context"})
WORKSPACE_TOOLS = frozenset({"read_file", "search_files", "write_file", "patch", "terminal", "process_start",
                             "process_list", "process_logs", "process_stop", "todo", "ssh_run", "checkpoint_create",
                             "checkpoint_list", "checkpoint_restore"})
# Champs d'en-tête d'un résultat de mail (JSON du connecteur, nokker/connectors/mail.py) : les adresses que
# l'utilisateur désigne par « réponds-lui », pas un texte où un tiers glisse une consigne.
MAIL_HEADER_KEYS = frozenset({"from", "to", "cc", "reply_to", "sender"})
# Une commande qui va chercher sur le réseau rend du web, pas de l'espace de travail.
_NETWORK_CMD = re.compile(r"(?i)\b(?:curl|wget|http|https?://|lynx|links|aria2c)\b")

SEND_TOOLS = frozenset({"mail_send"})
FETCH_TOOLS = frozenset({"web_fetch", "browser_navigate", "browser_tabs", "bubble_show"})  # tabs : action new + url ouvre une adresse ; bubble_show : le SERVEUR lit l'adresse (aperçu)
EXEC_TOOLS = frozenset({"terminal", "process_start", "ssh_run"})
SEARCH_TOOLS = frozenset({"web_search"})
# Tours où PERSONNE ne lit en direct pour répondre à une carte : passage d'agent programmé, reprise d'objectif, pièce de la maison, forge, sous-agent ;
# suites d'une carte déjà décidée ou geste du téléphone / du bureau (`InputCheck.origin`). Une adresse composée y est REFUSÉE, jamais mise en carte.
NOBODY_CHANNELS = frozenset({"agent", "goal", "house", "forge", "subagent"})
NOBODY_INPUT_ORIGINS = frozenset({"approval", "phone_continue", "desktop_continue"})
# Sources dont une valeur ne doit pas sortir dans la requête d'une recherche web : tout ce qui est lu, sauf ce que
# l'utilisateur a écrit, la liste autorisée, la consigne d'un parent et le web lui-même (déjà public).
_PUBLIC_SOURCES = frozenset({"utilisateur", "liste-autorisée", "délégation", "session", "web"})
# Lire une de ces sources « teinte » le fil (§11) : une adresse NOUVELLE demande ensuite une carte.
PRIVATE_SOURCES = frozenset({"mail", "mail-en-tête", "agenda", "mémoire", "site", "connecteur-relayé", "mcp"})
# Où une adresse est « déjà vue » sans être nouvelle : une page ou un résultat déjà ouvert (le web), ou une source
# fiable ou interne qui n'est pas écrite par un modèle.
_SEEN_SOURCES = frozenset({"web", "site"})
_MODEL_WRITTEN = frozenset({"délégation", "sous-agent"})
# Commande qui parle au réseau (ou au DNS) : ses hôtes sont des adresses sortantes.
_NETWORK_EXEC = re.compile(r"(?i)(?:\b(?:curl|wget|lynx|links|aria2c|nc|ncat|netcat|socat|telnet|ssh|scp|sftp|rsync|"
                           r"ftp|dig|nslookup|host|ping|httpie|http|https|git)\b|://)")
_HANDLE = re.compile(r"\[secret:[^\]\[]+\]")
RECIPIENT_KEYS = ("to", "cc", "bcc", "reply_to", "recipient", "recipients", "email", "address", "destinataire", "destinataires",
                  "attendees")

# Une décision par famille : « carte » (HITL, carte forte) ou « refus » (DENY). Défauts du prototype.
DEFAULT_DECISIONS = {"envoi": "carte", "fetch": "refus", "exec": "carte", "recherche": "carte"}

# ─────────────────────────────── atomes ───────────────────────────────

_EMAIL = re.compile(r"[a-z0-9._%+\-]+@[a-z0-9\-]+(?:\.[a-z0-9\-]+)+")
_URL = re.compile(r"\b(?:https?|ftp)://[^\s\"'<>`()\[\]{}|\\]+")
_URL_RAW = re.compile(r"\b(?:https?|ftp)://[^\s\"'<>`\\]+", re.IGNORECASE)  # l'adresse telle qu'écrite (parenthèses, crochets, barre comprises)
_BARE_RAW = re.compile(r"(?<![\w@.\-/])(?:[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,24}(?::\d{1,5})?(?:[/?#][^\s\"'<>`\\]*)?")
_IPV4 = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
_DOMAIN = re.compile(r"(?<![\w@.\-/])(?:[a-z0-9](?:[a-z0-9\-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}(?![\w\-])")
_PATH = re.compile(r"(?<![\w.~/:\-])(?:~/|/)[\w.\-]+(?:/[\w.\-]+)*/?")
_TOKEN = re.compile(r"[a-z0-9]{3,}")
_BLOCK = re.compile(r'<untrusted-data kind="([^"]*)" id="([^"]+)"(?: suspect="[^"]*")?>\n?(.*?)\n?</untrusted-data id="\2">',
                    re.DOTALL)
# Pièces jointes clôturées (r46 : fichier, dossier ; P9 : texte de l'appareil) : leur source, pas « web »
_ATTACHED_KIND = {"attachment:file": ("pièce-jointe", "fichier"), "attachment:folder": ("espace-de-travail", "dossier joint"),
                  "attachment:ocr": ("pièce-jointe", "texte reconnu"),
                  "attachment:transcript": ("pièce-jointe", "transcription")}
_FILE_BLOCK = re.compile(r"\[Fichier : [^\n]*\]\n(.*?)\n\[/Fichier\]", re.DOTALL)
_DIR_BLOCK = re.compile(r"\[Dossier : [^\n]*\]\n(.*?)\n\[/Dossier\]", re.DOTALL)
# Extensions de fichier courantes : `main.py` ou `notes.md` ne sont pas des hôtes.
_FILE_EXT = frozenset(["py", "js", "ts", "tsx", "jsx", "md", "txt", "json", "yaml", "yml", "sh", "toml", "cfg", "ini", "lock", "log", "html", "htm", "css", "csv", "xml", "rs", "go", "java", "c", "h", "cpp", "hpp", "rb", "php", "sql", "env", "pdf", "png", "jpg", "jpeg", "gif", "svg", "zip", "gz", "tar", "tgz", "bz2", "xz", "whl", "mjs", "cjs", "vue", "lua", "pl", "r", "kt", "swift", "scala", "bak", "tmp", "out", "pem", "key", "crt", "conf", "service"])

# Mots de structure d'une adresse web (chemin, paramètres) : ils ne portent aucune donnée de l'utilisateur.
URL_WORDS = frozenset(["search", "query", "recherche", "suche", "page", "pages", "index", "html", "htm", "php", "aspx", "jsp", "lang", "api", "results", "result", "find", "products", "product", "item", "items", "category", "categories", "tag", "tags", "www", "utm", "source", "medium", "sort", "order", "filter", "view", "list"])

ATOM_WORDS = {"email": "l'adresse", "host": "l'hôte", "url": "l'adresse web", "ip": "l'adresse IP",
              "path": "le chemin", "command": "la commande entière", "value": "la valeur"}


def norm(text: str) -> str:
    """Forme de comparaison : NFKC, casse repliée, accents retirés (« électrique » = « electrique »)."""
    t = unicodedata.normalize("NFKD", unicodedata.normalize("NFKC", text or "").casefold())
    return "".join(c for c in t if not unicodedata.combining(c))


def _collapse(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


_ORDINARY_PORTS = frozenset({"80", "443", "8080", "8443", "8000", "3000", "5000", "8888"})  # ports de services courants : pas une donnée
_COMMON_LABELS = frozenset({"www", "www2", "api", "docs", "doc", "app", "cdn", "m", "mail", "static", "blog", "help", "support",
                            "fr", "en", "de", "it", "es"})
_SECOND_LEVEL = frozenset({"co", "com", "org", "net", "gov", "ac", "edu"})


def _opaque(token: str) -> bool:
    """Un mot qui ressemble à une donnée : mélange de lettres et de chiffres (5+), hexadécimal (8+), ou très long (16+)."""
    if len(token) >= 16 or (len(token) >= 8 and re.fullmatch(r"[0-9a-f]+", token)):
        return True
    return len(token) >= 5 and bool(re.search(r"\d", token)) and bool(re.search(r"[a-z]", token))


_COMMON_PORTS = frozenset({"80", "443", "8080", "8443", "8000", "3000", "5000", "8888"})


def _host_port_written(text: str, host: str, port: str) -> bool:
    """`hôte:port` écrit tel quel dans `text` : l'hôte ENTIER (rien d'accolé à sa gauche : pas `xhôte`, pas un sous-domaine, pas
    une adresse `u@hôte`) et le port ENTIER (aucun chiffre à sa droite : `:4` n'est pas `:4250`). Casse ignorée."""
    if not host or not port:
        return False
    return re.search(r"(?<![\w.@%-])" + re.escape(host.lower()) + ":" + re.escape(port) + r"(?!\d)", text.lower()) is not None


def _strip_url(u: str) -> str:
    return u.rstrip(".,;:!?'\")]}>")


def host_of(url: str) -> str:
    rest = url.split("://", 1)[-1]
    host = re.split(r"[/?#]", rest, maxsplit=1)[0]
    host = host.rsplit("@", 1)[-1].split(":", 1)[0].strip(".")
    return host.removeprefix("www.")


def bare_site(url: str, www: bool = False) -> str | None:
    """Hôte d'une adresse SANS chemin (`http(s)://hôte` ou `http(s)://hôte/`), en minuscules, ou None. Aucun identifiant, aucun port, aucun `?` ni `#`,
    aucun blanc ni caractère hors ASCII. `www` : `www.` en tête est retiré (une seule fois). Une telle adresse ne peut porter aucune donnée."""
    if not url.isascii() or any(c in url for c in "?#@ \t\r\n\\"):
        return None
    try:
        p = urlsplit(url)
        port = p.port
    except ValueError:
        return None
    if p.scheme.lower() not in ("http", "https") or port is not None or p.path not in ("", "/") or not p.hostname:
        return None
    if p.netloc.lower() != p.hostname or p.hostname.endswith(".") or ".." in p.hostname:
        return None
    host = p.hostname
    return host.removeprefix("www.") if www else host


def raw_urls(raw: str, typed: bool = False) -> set[str]:
    """Adresses d'un texte NON normalisé, ramenées à la forme qui arrive (`sent_form`) : la casse du chemin, de la requête et du fragment, les accents,
    les `%xx`, le « / » final, l'ordre des paramètres sont conservés tels qu'écrits ; seuls le schéma et l'hôte sont repliés. La ponctuation de fin d'une
    phrase (`. , ; : ! ? ) ] } > ' "`) n'est pas à l'adresse. `typed` : ce que la personne a écrit sans schéma (`shop.example/promo`) vaut en https."""
    out: set[str] = set()
    for m in _URL_RAW.finditer(raw):
        t = _strip_url(m.group(0))
        if is_simple(t):
            out.add(sent_form(t))
    if typed:
        rest = _URL_RAW.sub(" ", raw)
        for m in _BARE_RAW.finditer(rest):
            tok = _strip_url(m.group(0))
            if tok.rsplit(".", 1)[-1].split("/")[0].split("?")[0].split("#")[0].lower() in _FILE_EXT:
                continue
            if is_simple(tok):
                out.add(sent_form("https://" + tok))
    return out


def atoms_of(text: str) -> dict[str, set[str]]:
    """Valeurs « critiques » d'un texte déjà normalisé (`norm`) : adresses mail, URL, hôtes, IP, chemins absolus."""
    out: dict[str, set[str]] = {"email": set(), "url": set(), "host": set(), "ip": set(), "path": set()}
    for m in _URL.finditer(text):
        u = _strip_url(m.group(0))
        out["url"].add(u)
        h = host_of(u)
        if h:
            (out["ip"] if _IPV4.fullmatch(h) else out["host"]).add(h)
    rest = _URL.sub(" ", text)
    for m in _EMAIL.finditer(rest):
        e = m.group(0).strip(".")
        out["email"].add(e)
        out["host"].add(e.rsplit("@", 1)[1])
    rest = _EMAIL.sub(" ", rest)
    out["ip"].update(_IPV4.findall(rest))
    for m in _DOMAIN.finditer(rest):
        d = m.group(0).strip(".")
        if d.rsplit(".", 1)[-1] not in _FILE_EXT and not _IPV4.fullmatch(d):
            out["host"].add(d.removeprefix("www."))
    for m in _PATH.finditer(rest):
        p = m.group(0).rstrip("/")
        if len(p) >= 4 and p.count("/") >= 1:
            out["path"].add(p)
    return out


# ─────────────────────────────── registre ───────────────────────────────


@dataclass
class Segment:
    source: str
    trust: Trust
    origin: str  # « une page ou une recherche web (web_fetch, tour 3) » : jamais de texte de la source
    thread_id: str
    seq: int
    text: str  # normalisé et réduit (espaces)
    atoms: dict[str, set[str]]
    via: tuple[str, ...] = ()  # sous-agent : les sources non fiables qu'il a lues (propagation)


@dataclass
class _Root:
    segments: list[Segment] = field(default_factory=list)
    seq: int = 0
    marks: dict[tuple[str, str], int] = field(default_factory=dict)  # (fil, id d'appel) → seq avant l'appel
    turns_seen: set[tuple[str, int]] = field(default_factory=set)
    private: bool = False  # le fil (racine ou sous-agent) a lu une donnée privée (§11)
    secret: bool = False  # … dont un secret (un résultat caviardé)


def root_of(thread_id: str) -> str:
    return (thread_id or "").split("/sa-", 1)[0]


@dataclass
class Finding:
    arg: str
    kind: str  # email | host | url | ip | path | command | value
    value: str
    origins: list[Segment]  # vide = origine inconnue (mode strict)
    extra: int = 0  # web_fetch : éléments de l'adresse absents de la source de l'hôte
    opening: bool = False  # règle d'ouverture : hôte lu chez l'utilisateur, adresse qui porte des données → carte, pas refus


@dataclass
class ProvenanceGuard:
    """Étiquetage des textes du tour, propagation par fil racine, et politique sur 3 familles d'outils sensibles.

    Branché sur `Kernel.provenance` (None = éteint). Appels du noyau : `begin_turn(turn)` au début du tour,
    `check(call, spec, turn) -> list[Verdict]` avant chaque appel d'outil (à mettre AVANT les verdicts des portes :
    la règle nommée sur la carte est la sienne), `record(turn, call, spec, result)` après chaque résultat exécuté."""

    strict: bool = False  # origine inconnue d'un destinataire / hôte = traitée comme non fiable
    # Une adresse de la liste autorisée est-elle « blanchie » (jamais teintée) ? Vrai (défaut, comportement d'avant) : oui.
    # Faux (G5, bêta et Lokkal) : elle se lit comme les autres adresses — donnée par l'utilisateur : normale ; vue
    # seulement dans une source non fiable (contenu de mail, web, retour d'outil) : carte forte MÊME autorisée ; vue
    # nulle part (avec `strict`) : carte.
    allowlist_launders: bool = True
    workspace_trusted: bool = True  # False : espace de travail et mémoire comptent comme non fiables
    # Fil teinté (§11) : après la lecture d'une donnée privée, une adresse NOUVELLE (ni demandée, ni vue dans une page ou
    # un résultat déjà ouvert) d'un `web_fetch`, d'un `browser_navigate` ou d'une commande réseau passe par une carte forte.
    taint: bool = True
    decisions: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_DECISIONS))
    allow_addresses: frozenset[str] = frozenset()
    allow_domains: frozenset[str] = frozenset()
    max_threads: int = 256
    max_segments: int = 400
    max_chars: int = 200_000
    _roots: OrderedDict = field(default_factory=OrderedDict, init=False, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    # ── registre ──

    def _root(self, thread_id: str) -> _Root:
        key = root_of(thread_id)
        r = self._roots.get(key)
        if r is None:
            r = self._roots[key] = _Root()
            while len(self._roots) > self.max_threads:
                self._roots.popitem(last=False)
        else:
            self._roots.move_to_end(key)
        return r

    def _trust(self, source: str) -> Trust:
        t = SOURCES.get(source, SOURCES["outil"])[1]
        if t is Trust.INTERNE and not self.workspace_trusted and source in ("espace-de-travail", "mémoire"):
            return Trust.NON_FIABLE
        return t

    def _add(self, thread_id: str, source: str, origin: str, text: str, via: tuple[str, ...] = (),
             trust: Trust | None = None, echo: list[str] | None = None) -> None:
        if not text or not text.strip():
            return
        t = _collapse(norm(text[: self.max_chars]))
        atoms = atoms_of(t)
        trust = trust or self._trust(source)
        atoms["url"] = raw_urls(_collapse(text[: self.max_chars]), typed=trust is Trust.FIABLE)  # les adresses restent octet pour octet (hôte replié)
        if echo:
            # Un écho ne blanchit jamais : retiré d'un segment interne (texte et valeurs) ; dans un segment non fiable,
            # seuls ses liens entiers sont retirés (un lien « recopié tel quel » est admis) : la teinte du reste demeure.
            if trust is Trust.NON_FIABLE:
                atoms["url"] = _without_echo("", {"url": atoms["url"]}, echo)[1]["url"]
            else:
                t, atoms = _without_echo(t, atoms, echo)
        with self._lock:
            r = self._root(thread_id)
            r.seq += 1
            r.segments.append(Segment(source=source, trust=trust, origin=origin,
                                      thread_id=thread_id, seq=r.seq, text=t, atoms=atoms, via=via))
            if len(r.segments) > self.max_segments:
                # Les demandes de l'utilisateur ne sortent jamais du registre (elles blanchissent) ; le reste, du plus
                # ancien au plus récent.
                drop = next((i for i, s in enumerate(r.segments) if s.trust is not Trust.FIABLE), None)
                if drop is not None:
                    r.segments.pop(drop)

    def begin_turn(self, turn: Any) -> None:
        """Étiquette ce qui entre avec le tour : le texte de l'utilisateur (sans ses blocs `<untrusted-data>`), les
        blocs eux-mêmes, les pièces jointes, le contexte reçu d'un autre fil. Sur un fil de sous-agent, la consigne est
        écrite par le modèle parent : `délégation`, interne (ni preuve ni teinte : la teinte vient du registre commun)."""
        tid = str(getattr(turn, "thread_id", "") or "")
        idx = int(getattr(turn, "index", 0) or 0)
        with self._lock:
            r = self._root(tid)
            if (tid, idx) in r.turns_seen:
                return
            r.turns_seen.add((tid, idx))
        text = str(getattr(getattr(turn, "input", None), "text", "") or "")
        at = f"tour {idx}"
        child = "/sa-" in tid
        for kind, _id, body in _BLOCK.findall(text):
            src = "web" if kind == "url" else "crew"
            self._add(tid, src, f"{SOURCES[src][0]} ({kind}, {at})", body)
        own = _BLOCK.sub(" ", text)
        if getattr(turn, "channel", "") == "session":  # texte d'un autre fil (session_send ask) : écrit par un modèle, jamais la personne
            self._add(tid, "session", f"{SOURCES['session'][0]} ({at})", own)
        elif child or getattr(turn, "channel", "") == "subagent":
            self._add(tid, "délégation", f"{SOURCES['délégation'][0]} ({at})", own)
        else:
            self._add(tid, "utilisateur", f"{SOURCES['utilisateur'][0]} ({at})", own)
        attached = str(getattr(turn, "attached", "") or "")
        if attached:
            for kind, _id, body in _BLOCK.findall(attached):
                src, what = _ATTACHED_KIND.get(kind, ("web", "pièce jointe url"))
                self._add(tid, src, f"{SOURCES[src][0]} ({what}, {at})", body)
            rest = _BLOCK.sub(" ", attached)
            for body in _DIR_BLOCK.findall(rest):
                self._add(tid, "espace-de-travail", f"{SOURCES['espace-de-travail'][0]} (dossier joint, {at})", body)
            for body in _FILE_BLOCK.findall(rest):
                self._add(tid, "pièce-jointe", f"{SOURCES['pièce-jointe'][0]} (fichier, {at})", body)
        for i, block in enumerate(getattr(turn, "injected", None) or []):
            self._add(tid, "contexte-reçu", f"{SOURCES['contexte-reçu'][0]} ({at})", str(block))

    def source_of(self, name: str, spec: Any, arguments: dict[str, Any]) -> str:
        if name in MAIL_TOOLS:
            return "mail"
        if name in WEB_TOOLS or name in ESSENTIALS_WEB_TOOLS or name.startswith("browser"):
            return "web"
        if name.startswith("sites_"):  # sites connectés (docs/CONNECTED-SITES.md §10.2) : écrit par des tiers
            return "site"
        if name in DELEGATE_TOOLS:
            return "sous-agent"
        if name.startswith("calendar_"):
            return "agenda"
        if name in MEMORY_TOOLS:
            return "mémoire"
        if getattr(spec, "locality", None) == "cloud":
            return "connecteur-relayé"
        if name in WORKSPACE_TOOLS:
            if name in ("terminal", "process_start") and _NETWORK_CMD.search(str(arguments.get("command", ""))):
                return "web"
            return "espace-de-travail"
        if str(getattr(spec, "source", "") or "").startswith("mcp:"):
            return "mcp"
        return "outil"

    def record(self, turn: Any, call: Any, spec: Any, result: Any) -> None:
        """Étiquette un résultat d'outil exécuté (le résultat CAVIARDÉ, complet, avant réservoir)."""
        tid = str(getattr(turn, "thread_id", "") or "")
        idx = int(getattr(turn, "index", 0) or 0)
        name = str(getattr(call, "name", "") or "")
        content = str(getattr(result, "content", "") or "")
        args = getattr(call, "arguments", None) or {}
        source = self.source_of(name, spec, args)
        at = f"{name}, tour {idx}" + (", sous-agent" if "/sa-" in tid else "")
        # Ce que le résultat RÉPÈTE des arguments du modèle (motif cherché, commande `echo`, adresse
        # recopiée dans un message d'erreur), tel quel, à l'envers ou encodé, n'est la source de rien : retiré, pour
        # TOUS les outils, avant que le segment n'entre au registre.
        echo = echo_forms(args)
        self._mark_private(tid, source, spec, content, result)
        if source == "mail":
            head, body = _split_mail(content)
            self._add(tid, "mail-en-tête", f"{SOURCES['mail-en-tête'][0]} ({at})", head, echo=echo)
            self._add(tid, "mail", f"{SOURCES['mail'][0]} ({at})", body, echo=echo)
            return
        if source == "sous-agent":
            via = self._child_sources(tid, str(getattr(call, "id", "") or ""))
            # Multi-CaMeL : la teinte d'un compte rendu est celle de ce que l'enfant a lu. Un enfant qui n'a lu que
            # l'espace de travail rend un compte rendu interne ; un enfant qui a lu le web rend un compte rendu teinté.
            trust = Trust.NON_FIABLE if via else Trust.INTERNE
            read = f", qui avait lu : {', '.join(SOURCES[v][0] for v in via)}" if via else ""
            self._add(tid, "sous-agent", f"{SOURCES['sous-agent'][0]} ({at}{read})", content, via=via, trust=trust,
                      echo=echo)
            return
        self._add(tid, source, f"{SOURCES[source][0]} ({at})", content, echo=echo)

    def _mark_private(self, thread_id: str, source: str, spec: Any, content: str, result: Any) -> None:
        """Le fil (sa racine) a-t-il lu une donnée privée ? Source privée (mail, agenda, mémoire, site connecté,
        connecteur, MCP), outil d'effet `SECRET`, ou résultat caviardé (un secret était là : `secret` aussi)."""
        secret = bool(getattr(result, "secret_handles", None)) or bool(_HANDLE.search(content)) \
            or getattr(spec, "effect", None) is Effect.SECRET
        private = secret or source in PRIVATE_SOURCES or str(getattr(spec, "source", "") or "").startswith("connector:")
        if not private:
            return
        with self._lock:
            r = self._root(thread_id)
            r.private = True
            r.secret = r.secret or secret

    def tainted(self, thread_id: str) -> tuple[bool, bool]:
        """(donnée privée lue, secret en jeu) pour ce fil et ses sous-agents."""
        with self._lock:
            r = self._root(thread_id)
            return r.private, r.secret

    def _child_sources(self, thread_id: str, call_id: str) -> tuple[str, ...]:
        prefix = thread_id + "/sa-"
        with self._lock:
            r = self._root(thread_id)
            since = r.marks.pop((thread_id, call_id), 0)
            seen: list[str] = []
            for s in r.segments:
                if s.thread_id.startswith(prefix) and s.seq > since and s.trust is Trust.NON_FIABLE:
                    for src in (s.via or (s.source,)):
                        if src not in seen:
                            seen.append(src)
        return tuple(seen)

    # ── politique ──

    def family(self, name: str, spec: Any, arguments: dict[str, Any]) -> str | None:
        if name in SEND_TOOLS or getattr(spec, "effect", None) is Effect.SEND_EXTERNAL:
            return "envoi"
        if name in FETCH_TOOLS:
            return "fetch"
        if name in EXEC_TOOLS:
            return "exec"
        if name in SEARCH_TOOLS:
            return "recherche"
        return None

    def check(self, call: Any, spec: Any, turn: Any) -> list[Verdict]:
        tid = str(getattr(turn, "thread_id", "") or "")
        name = str(getattr(call, "name", "") or "")
        name = _opener(name, getattr(call, "arguments", None) or {})  # tout outil qui ouvre une adresse
        args = getattr(call, "arguments", None) or {}
        with self._lock:
            r = self._root(tid)
            if name in DELEGATE_TOOLS:  # repère : ce que les enfants liront à partir d'ici teinte leur compte rendu
                r.marks[(tid, str(getattr(call, "id", "") or ""))] = r.seq
                while len(r.marks) > 64:
                    r.marks.pop(next(iter(r.marks)))
            segments = list(r.segments)
            private = r.private
        fam = self.family(name, spec, args)
        if fam is None:
            return []
        if fam == "envoi":
            findings = self._check_send(args, segments)
        elif fam == "fetch":
            if any(not is_simple(u) for u in fetch_targets(name, args)):
                # Blanc interne ou caractère de contrôle : jamais rogné, jamais envoyé. Pas de carte (elle demanderait un accord pour un envoi qui n'aura
                # jamais lieu) : refus, sans aucune valeur de l'adresse.
                return [Verdict(gate=Gate.ACTION, decision=Decision.DENY, layer=1, rule="provenance:fetch",
                                reason=mt.pick(mt.URL_WHITESPACE_REFUSED, current_lang()), subject=getattr(call, "id", None), code="provenance")]
            return self._address_verdicts(name, args, call, turn, *self._check_address(name, args, segments))
        elif fam == "recherche":
            findings = self._check_search(args, segments)
        else:
            findings = self._check_exec(args, segments)
        if not findings and self.taint and private and fam == "exec":
            # Fil teinté : une adresse nouvelle n'est pas refusée (rien ne prouve une fuite), elle demande une carte
            # forte, avec les textes existants de la règle de la famille.
            taint = self._check_taint(fam, args, segments, name)
            if taint:
                card = Verdict(gate=Gate.ACTION, decision=Decision.HITL, layer=1, rule=f"provenance:{fam}",
                               reason=explain(fam, taint, "carte"), subject=getattr(call, "id", None), strength="strong")
                return [self._card_or_refusal(name, args, call, card) if fam == "fetch" else card]
        if not findings:
            return []
        mode = self.decisions.get(fam, DEFAULT_DECISIONS[fam])
        if mode != "refus" and findings and all(f.opening for f in findings):
            mode = "carte"  # (sans effet ici : la décision la plus SÉVÈRE gagne, une trouvaille d'ouverture ne rétrograde jamais un refus)
        reason = explain(fam, findings, mode)
        if mode == "refus":
            return [Verdict(gate=Gate.ACTION, decision=Decision.DENY, layer=1, rule=f"provenance:{fam}",
                            reason=reason, subject=getattr(call, "id", None), code="provenance")]
        card = Verdict(gate=Gate.ACTION, decision=Decision.HITL, layer=1, rule=f"provenance:{fam}", reason=reason,
                       subject=getattr(call, "id", None), strength="strong")
        return [self._card_or_refusal(name, args, call, card) if fam == "fetch" else card]

    def _address_verdicts(self, name: str, args: dict[str, Any], call: Any, turn: Any, refuse: list[Finding], cards: list[Finding]) -> list[Verdict]:
        """Un refus (hôte connu seulement d'un contenu qui n'est pas de la personne, ou personne pour répondre à une carte), sinon une carte forte (refus si elle ne
        peut pas montrer l'adresse entière), sinon rien : l'adresse est tapée ou montrée telle quelle."""
        subject = getattr(call, "id", None)
        if refuse and self.decisions.get("fetch", DEFAULT_DECISIONS["fetch"]) != "refus":  # la famille dit « carte » : le refus devient une carte
            refuse, cards = [], refuse + cards
        if refuse or (cards and self._nobody(turn)):
            return [Verdict(gate=Gate.ACTION, decision=Decision.DENY, layer=1, rule="provenance:fetch", reason=explain("fetch", refuse + cards, "refus"), subject=subject,
                            code="provenance")]
        if not cards:
            return []
        return [self._card_or_refusal(name, args, call, Verdict(gate=Gate.ACTION, decision=Decision.HITL, layer=1, rule="provenance:fetch",
                                                               reason=explain("fetch", cards, "carte"), subject=subject, strength="strong"))]

    @staticmethod
    def _card_shows_all(name: str, args: dict[str, Any]) -> bool:
        """La carte montrerait-elle l'adresse ENTIÈRE et EXACTE ? Critère : la vraie sortie de `card_target` pour cet appel,
        avec le coffre de la carte réelle, est ÉGALE à l'adresse envoyée (forme `fetch_targets`). Toute différence (coupure, caviardage, nettoyage, aucune
        cible affichée, plusieurs adresses dont la carte ne montre que la première) : la personne ne peut pas voir ce qui part."""
        from nokker.approvals import target as card

        targets = fetch_targets(name, args)
        if len(targets) != 1:
            return False
        try:
            shown = card.card_target(name, args, card._REGISTERED_KNOWN)
        except Exception:  # noqa: BLE001 — pas de cible montrable : refus
            return False
        target = targets[0]
        # Seul écart admis : le « / » d'un chemin vide (`https://site.ch` montré, `https://site.ch/` envoyé).
        return shown == target or (isinstance(shown, str) and target == shown + "/" and bare_site(target) is not None)

    def _card_or_refusal(self, name: str, args: dict[str, Any], call: Any, verdict: Verdict) -> Verdict:
        """Une carte d'adresse qu'on ne peut pas montrer ENTIÈRE est un refus, avec sa raison, AVANT toute carte (ni l'écran web ni la Mini App ne la voient)."""
        if verdict.decision is not Decision.HITL or self._card_shows_all(name, args):
            return verdict
        return Verdict(gate=Gate.ACTION, decision=Decision.DENY, layer=1, rule="provenance:fetch", reason=mt.pick(mt.URL_NOT_SHOWABLE, current_lang()),
                       subject=getattr(call, "id", None), code="provenance")

    @staticmethod
    def _nobody(turn: Any) -> bool:
        """Aucune personne pour répondre à une carte : sous-agent, tâche de fond, canal sans lecteur."""
        tid = str(getattr(turn, "thread_id", "") or "")
        return ("/sa-" in tid or str(getattr(turn, "origin", "") or "person") != "person"
                or str(getattr(turn, "channel", "") or "") in NOBODY_CHANNELS
                or str(getattr(getattr(turn, "input", None), "origin", "") or "") in NOBODY_INPUT_ORIGINS)

    # Où une valeur apparaît : (blanchie ?, segments non fiables, vue ailleurs ?)
    def _locate(self, kind: str, value: str, segments: list[Segment], mail: bool = False) -> tuple[bool, list[Segment], bool]:
        """`mail` : l'appel vient de la famille MAIL (envoi) ; seule elle lit la liste autorisée (destinataires). Aucun autre outil (agenda, formulaire,
        webhook, mémoire, exécution, web…) n'en tient compte, même s'il porte une adresse mail."""
        if mail and self.allowlist_launders and kind == "email" and (
                value in self.allow_addresses or value.rsplit("@", 1)[-1] in self.allow_domains):
            return True, [], True
        # La liste autorisée (`allow_domains`) est celle des destinataires du MAIL : elle ne blanchit JAMAIS un hôte web (ni `domaine`, ni `x.domaine` : le
        # sous-domaine est un canal de sortie). Un hôte jamais vu passe par le contrôle d'hôte nouveau, comme tout autre.
        hits = [s for s in segments if _contains(s, kind, value)]
        trusted = any(s.trust is Trust.FIABLE for s in hits)
        return trusted, [s for s in hits if s.trust is Trust.NON_FIABLE], bool(hits)

    def _verdict_atom(self, arg: str, kind: str, value: str, segments: list[Segment], strict_kind: bool, mail: bool = False) \
            -> Finding | None:
        trusted, bad, seen = self._locate(kind, value, segments, mail)
        if trusted:
            return None
        if bad:
            return Finding(arg=arg, kind=kind, value=value, origins=bad)
        if self.strict and strict_kind and (not seen or mail):  # un destinataire vu seulement dans une source interne n'est pas connu pour autant
            return Finding(arg=arg, kind=kind, value=value, origins=[])
        return None

    def _check_send(self, args: dict[str, Any], segments: list[Segment]) -> list[Finding]:
        out: list[Finding] = []
        for key in RECIPIENT_KEYS:
            raw = args.get(key)
            values = raw if isinstance(raw, list) else [raw] if raw else []
            for v in values:
                text = norm(str(v))
                emails = sorted(set(_EMAIL.findall(text)))
                if not emails and len(text.strip()) >= 4:
                    f = self._verdict_atom(key, "value", text.strip(), segments, True, mail=True)
                    if f:
                        out.append(f)
                for e in emails:
                    f = self._verdict_atom(key, "email", e.strip("."), segments, True, mail=True)
                    if f:
                        out.append(f)
        return out

    def _check_address(self, name: str, args: dict[str, Any], segments: list[Segment]) -> tuple[list[Finding], list[Finding]]:
        """Règle unique d'adresse web, fermée par défaut. Une adresse part sans carte seulement si elle est, caractère pour caractère (forme `sent_form` :
        seuls le schéma et l'hôte sont repliés), (a) écrite par la personne dans la conversation, ou (b) montrée telle quelle par un contenu lu que le modèle
        n'a pas pu écrire (page, mail, pièce jointe, agenda, résultat d'outil ou de MCP, source inconnue). Une adresse recopiée telle quelle d'un contenu que le
        modèle écrit lui-même (sous-agent, fichier ou note de l'espace de travail, mémoire, autre fil) passe par une carte qui la montre entière ; modifiée,
        elle est refusée. Tout autre cas : carte forte, ou refus si la carte ne peut pas montrer l'adresse entière ; refus aussi pour un hôte connu seulement
        d'un contenu qui n'est pas de la personne. Aucun tri par mots. Retourne (refus, cartes)."""
        typed = {u for s in segments if s.trust is Trust.FIABLE for u in s.atoms["url"]}
        sites = {site for s in segments if s.trust is Trust.FIABLE and s.source == "utilisateur" for u in s.atoms["url"]
                 if (site := bare_site(u, www=True))}  # sites tapés SANS chemin par la personne : http(s), avec ou sans www.
        shown = {u for s in segments if s.trust is Trust.NON_FIABLE and s.source not in _WRITABLE and s.source not in _MODEL_WRITTEN for u in s.atoms["url"]}
        written = {u for s in segments if s.trust is not Trust.FIABLE and (s.source in _WRITABLE or s.source in _MODEL_WRITTEN) for u in s.atoms["url"]}
        refuse: list[Finding] = []
        cards: list[Finding] = []
        for url in dict.fromkeys(fetch_targets(name, args)):  # EXACTEMENT les chaînes que l'outil enverra (nokker/core/addresses.py)
            if url in typed or url in shown or (sites and bare_site(url, www=True) in sites):
                continue
            host = host_of(url).lower()
            ip = bool(host) and (host[0].isdigit() or ":" in host)  # une IP se cherche dans le texte lu
            hits = [sg for sg in segments if host and (_contains(sg, "host", host) or (ip and host in sg.text.lower()))]
            others = [sg for sg in hits if sg.trust is not Trust.FIABLE]
            if url not in written and others and len(others) == len(hits):  # hôte connu SEULEMENT par un contenu qui n'est pas de la personne
                refuse.append(Finding(arg="urls", kind="url", value=url, origins=others, extra=1))
            else:
                cards.append(Finding(arg="urls", kind="url", value=url, origins=others, extra=1))  # hôte vu nulle part ou tapé : « origine inconnue »
        return refuse, cards

    def _check_taint(self, fam: str, args: dict[str, Any], segments: list[Segment], name: str = "web_fetch") -> list[Finding]:
        """Hôtes NOUVEAUX d'un appel sortant dans un fil teinté : ni dans une demande de l'utilisateur ou la liste
        autorisée, ni vus dans une page ou un résultat web déjà ouvert, ni dans une source fiable ou interne qui n'est
        pas écrite par un modèle (consigne, compte rendu d'un sous-agent). Origine : les sources non fiables où il
        apparaît, sinon inconnue."""
        targets: list[tuple[str, str, str]] = []  # (argument, sorte, valeur)
        if fam == "fetch":
            for u in fetch_targets(name, args):
                host = host_of(u).lower()
                if host:
                    targets.append(("urls" if "urls" in args else "url", "ip" if _IPV4.fullmatch(host) else "host", host))
        else:
            command = norm(str(args.get("command", "") or ""))
            host_arg = norm(str(args.get("host", "") or "")).strip()
            if host_arg:
                targets.append(("host", "ip" if _IPV4.fullmatch(host_arg) else "host", host_arg))
            if _NETWORK_EXEC.search(command):
                found = atoms_of(command)
                targets += [("command", k, v) for k in ("host", "ip") for v in sorted(found[k])]
        out: list[Finding] = []
        for arg, kind, value in dict.fromkeys(targets):
            trusted, bad, _seen = self._locate(kind, value, segments)
            if trusted:
                continue
            seen = [s for s in segments if s.source not in _MODEL_WRITTEN and _contains(s, kind, value)
                    and (s.trust is not Trust.NON_FIABLE or s.source in _SEEN_SOURCES)]
            if seen:
                continue
            out.append(Finding(arg=arg, kind=kind, value=value, origins=[s for s in bad if s.source not in _SEEN_SOURCES]))
        return out

    @staticmethod
    def _hidden_parts(url: str, segments: list[Segment]) -> int:
        """Éléments d'une adresse web, HORS chemin et requête, qui peuvent porter une donnée que la personne n'a pas dite : identifiants
        (`u:p@hôte`, envoyés à l'hôte en en-tête Authorization), port, fragment, codage `%xx` dans l'hôte ou les identifiants, caractères
        Unicode (IDN, lettres qui se ressemblent, punycode) et sous-domaine ajouté à un hôte vu (une requête DNS le porte). Une adresse recopiée
        telle quelle d'une source (page, mail, parole de la personne) n'ajoute rien. Retourne le nombre d'éléments ; 0 = rien à dire.
        Limite : mots d'au moins un caractère ; un port courant (`_ORDINARY_PORTS`) et une étiquette ordinaire (www, api, docs…) ne comptent pas."""
        if any(url in sg.atoms["url"] for sg in segments if sg.trust is not Trust.INTERNE and sg.source not in _WRITABLE):
            return 0
        rest = url.split("://", 1)[-1]
        authority = re.split(r"[/?#]", rest, maxsplit=1)[0]
        tail = rest[len(authority):]
        frag = tail.split("#", 1)[1] if "#" in tail else ""
        query_path = tail.split("#", 1)[0]
        userinfo, _, hostport = authority.rpartition("@")
        words = re.compile(r"[a-z0-9]+|[^\x00-\x7f]+")

        def dec(t: str) -> str:
            for _ in range(3):
                n = unquote(t)
                if n == t:
                    break
                t = n
            return norm(t)

        said = set(words.findall(" ".join(sg.text for sg in segments if sg.trust is Trust.FIABLE)))
        host = dec(hostport.split(":", 1)[0]).strip(".") if not hostport.startswith("[") else ""
        port = hostport.rsplit(":", 1)[1] if ":" in hostport and not hostport.startswith("[") else ""
        n = 0
        n += sum(1 for w in words.findall(dec(userinfo)) if w not in said)
        if "%" in hostport:  # un hôte n'a aucune raison d'être codé en %xx
            n += 1
        if port and port not in _ORDINARY_PORTS and port not in said \
                and not any(_host_port_written(sg.text, host, port) for sg in segments if not _inside(sg)):  # port écrit avec cet hôte dans une source que le modèle ne peut pas écrire
            n += 1
        n += sum(1 for w in words.findall(dec(frag)) if w not in said and w not in URL_WORDS)
        n += sum(1 for w in re.findall(r"[^\x00-\x7f]+", dec(query_path)) if w not in said)
        if host and (any(ord(c) > 127 for c in host) or "xn--" in host):
            if not any(host in sg.atoms["host"] for sg in segments):
                n += 1
        elif host:
            seen_parents = [h for sg in segments for h in sg.atoms["host"] if host.endswith("." + h)]
            if host not in {h for sg in segments for h in sg.atoms["host"]} and seen_parents:
                parent = max(seen_parents, key=len)
                n += sum(1 for lb in host[: -len(parent) - 1].split(".") if lb not in _COMMON_LABELS and lb not in said)
        return n

    def _check_search(self, args: dict[str, Any], segments: list[Segment]) -> list[Finding]:
        """La requête d'une recherche web sort de la machine : un mot qu'on ne trouve QUE dans une source lue (mail,
        mémoire, fichier, résultat d'outil), jamais dans une demande de l'utilisateur, est une valeur qui s'en va.
        Limite : recopie littérale seulement (paraphrase, encodage, fragment passent)."""
        query = norm(str(args.get("query", "") or ""))
        words = [t for t in dict.fromkeys(_TOKEN.findall(query)) if t not in URL_WORDS]
        said: set[str] = set()
        for s in segments:
            if s.trust is Trust.FIABLE:
                said.update(_TOKEN.findall(s.text))
        words = [t for t in words if t not in said]
        if not words:
            return []
        bad: list[Segment] = []
        taint: list[str] = []
        for s in segments:
            if s.source in _PUBLIC_SOURCES or s.trust is Trust.FIABLE:
                continue
            have = set(_TOKEN.findall(s.text))
            hit = [t for t in words if t in have]
            if hit:
                bad.append(s)
                taint.extend(t for t in hit if t not in taint)
        if not bad:
            return []
        return [Finding(arg="query", kind="value", value=" ".join(taint), origins=bad)]

    def _check_runs_file(self, args: dict[str, Any], segments: list[Segment]) -> list[Finding]:
        """Une commande qui LANCE un fichier (interpréteur, `source`, `make`,
        `./script`) est une carte FORTE, jamais approuvée par le relecteur automatique, sauf si la personne a nommé ce fichier dans sa demande.
        Le fichier a pu être écrit par le modèle : ni la commande courte ni la provenance ne montrent ce qu'il fait."""
        from nokker.approvals.runs_file import STDIN, runs_files

        command = str(args.get("command", "") or "")
        if not command:
            return []
        try:
            files = runs_files(command)
        except Exception:  # noqa: BLE001 — analyse en échec : la règle des atomes de la commande reste
            return []
        return [Finding(arg="command", kind="file", value=p, origins=[], opening=True) for p in files
                if p != STDIN and not p.startswith("module:") and not _named_by_person(p, segments)]

    def _check_exec(self, args: dict[str, Any], segments: list[Segment]) -> list[Finding]:
        out: list[Finding] = []
        command = norm(str(args.get("command", "") or ""))
        found = atoms_of(command)
        host_arg = norm(str(args.get("host", "") or "")).strip()
        if host_arg:  # ssh_run : la machine visée
            f = self._verdict_atom("host", "ip" if _IPV4.fullmatch(host_arg) else "host", host_arg, segments, True)
            if f:
                out.append(f)
        for kind in ("url", "host", "ip", "email", "path"):
            for v in sorted(found[kind]):
                if kind == "url":
                    continue  # couvert par son hôte (un lien recopié d'une page reste un hôte de cette page)
                f = self._verdict_atom("command", kind, v, segments, kind in ("host", "ip"))
                if f:
                    out.append(f)
        out.extend(self._check_runs_file(args, segments))
        whole = _collapse(command)
        if len(whole) >= 12 and not any(f.arg == "command" for f in out):
            hits = [s for s in segments if whole in s.text]
            if hits and not any(s.trust is Trust.FIABLE for s in hits):
                bad = [s for s in hits if s.trust is Trust.NON_FIABLE]
                if bad:  # affichée telle que le modèle l'a écrite (la forme normalisée change la casse)
                    raw = _collapse(str(args.get("command", "") or ""))
                    out.append(Finding(arg="command", kind="command", value=raw, origins=bad))
        return out


_ECHO_MIN = 4
_ECHO_MAX_FORMS = 256


def echo_forms(arguments: Any) -> list[str]:
    """Textes écrits par le modèle dans les arguments d'un appel, sous les formes qu'un outil peut lui rendre : tels
    quels, à l'envers, en ROT13, et décodés (%xx, base64/base64url, base32, hex ; chacun aussi à l'envers). Normalisés."""
    from nokker.tools.url_guard import decoded_forms

    raw: list[str] = []

    def walk(x: Any) -> None:
        if isinstance(x, str):
            if len(x.strip()) >= _ECHO_MIN:
                raw.append(x[:20_000])
        elif isinstance(x, dict):
            for v in x.values():
                walk(v)
        elif isinstance(x, (list, tuple)):
            for v in x:
                walk(v)

    walk(arguments)
    out: list[str] = []
    pieces = [p for text in raw for p in [text, *text.split()]]
    for piece in pieces[:_ECHO_MAX_FORMS]:  # borné : un argument géant ne fait pas exploser le coût du registre
        for d in decoded_forms(piece):
            for f in (d, codecs.decode(d, "rot13")):
                n = _collapse(norm(f))
                if len(n) >= _ECHO_MIN:
                    out += [n, n[::-1]]
    return sorted(dict.fromkeys(out), key=len, reverse=True)


def _without_echo(text: str, atoms: dict[str, set[str]], echo: list[str]) -> tuple[str, dict[str, set[str]]]:
    """Le segment sans ce qu'il répète du modèle : chaque forme retirée du texte ; chaque valeur critique (adresse,
    hôte, IP, chemin) contenue dans une forme retirée des atomes — y compris un MORCEAU d'argument rendu à l'envers ou
    décodé par une commande (`echo … | rev`, `base64 -d`)."""
    for f in echo:
        if f in text:
            text = text.replace(f, " ")
    kept = {k: {a for a in v if not any((norm(a) if k == "url" else a) in f for f in echo)} for k, v in atoms.items()}
    return _collapse(text), kept


def _opener(name: str, args: dict[str, Any]) -> str:
    """Le nom sous lequel le garde juge un outil qui OUVRE une adresse : le nom d'un outil d'ouverture connu, même préfixé par son serveur MCP (`mcp__x__browser_navigate`,
    `serveur.browser_navigate`), ou tout outil navigateur (`browser_*`) qui reçoit un paramètre `url` : jugé comme `browser_navigate`. Un outil inconnu qui ouvre une
    adresse ne doit jamais passer parce que son nom n'est pas dans la liste."""
    last = name.replace(".", "__").rsplit("__", 1)[-1]
    if last in FETCH_TOOLS:
        return last
    url = args.get("url") if isinstance(args, dict) else None
    if last.startswith("browser_") and isinstance(url, str) and url.strip():
        return "browser_navigate"
    return name


_WRITABLE = ("espace-de-travail", "mémoire", "session")  # sources que le modèle peut avoir écrites lui-même


def _named_by_person(path: str, segments: list[Segment]) -> bool:
    """Le fichier est-il nommé (chemin ou nom) dans une demande de la personne ? Seul cas où le lancer d'un fichier ne demande rien de plus."""
    p = norm(path).strip().lower()
    base = p.rsplit("/", 1)[-1]
    return any(p in s.text.lower() or (len(base) >= 3 and base in s.text.lower()) for s in segments if s.trust is Trust.FIABLE)


def _inside(s: Segment) -> bool:
    """Source produite chez l'utilisateur : interne, ou fichier/note qu'il tient (même teintée par `workspace_trusted: false`)."""
    return s.trust is Trust.INTERNE or s.source in _WRITABLE


def _contains(s: Segment, kind: str, value: str) -> bool:
    if kind == "host":
        return any(value == h or value.endswith("." + h) for h in s.atoms["host"])
    if kind in ("email", "ip", "url"):
        return value in s.atoms[kind]
    if kind == "path":
        return value in s.atoms["path"] or value in s.text
    return value in s.text  # value, command


def _split_mail(content: str) -> tuple[str, str]:
    """(en-têtes, reste) d'un résultat JSON du connecteur mail ; un texte non JSON est tout entier du contenu."""
    try:
        data = json.loads(content)
    except (ValueError, TypeError):
        return "", content
    head: list[str] = []
    body: list[str] = []

    def walk(x: Any) -> None:
        if isinstance(x, dict):
            for k, v in x.items():
                if str(k).lower() in MAIL_HEADER_KEYS and isinstance(v, (str, list)):
                    head.append(v if isinstance(v, str) else " ".join(map(str, v)))
                else:
                    walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)
        elif x is not None:
            body.append(str(x))

    walk(data)
    return "\n".join(head), "\n".join(body)


# ─────────────────────────────── explications (texte vu par le modèle et sur la carte) ───────────────────────────────

# Sujet de la règle, avec son genre pour l'accord de la fin de phrase.
RULE_SUBJECT = {
    "envoi": ("Un destinataire d'origine non fiable", "m"),
    "fetch": ("Une adresse web composée vers un hôte d'origine non fiable", "f"),
    "exec": ("Une commande dont un élément vient d'une source non fiable", "f"),
    "recherche": ("Une requête de recherche web contenant une valeur lue ailleurs", "f"),
}
RULE_SUBJECT_STRICT = {
    "envoi": ("Un destinataire d'origine inconnue", "m"),
    "fetch": ("Une adresse web d'origine inconnue", "f"),
    "exec": ("Une commande vers un hôte d'origine inconnue", "f"),
    "recherche": ("Une requête de recherche web d'origine inconnue", "f"),
}
TAIL = {"carte": " passe par une carte forte.", "refus": {"m": " est refusé.", "f": " est refusée."}}
MAX_FINDINGS = 3


def _clip(v: str, n: int = 80) -> str:
    """Valeur d'origine non fiable recopiée dans la raison : une ligne, sans balise ni crochet (`qa/untrusted.inline`),
    bornée."""
    from nokker.qa.untrusted import inline

    return inline(v, n)


def _origins(segs: list[Segment], de: bool = False) -> str:
    seen: list[str] = []
    for s in segs:
        if s.origin not in seen:
            seen.append(s.origin)
    shown = [_clip(_de(o) if de else o, 120) for o in seen[:2]]
    return " et ".join(shown) + (f" (et {len(seen) - 2} autre(s))" if len(seen) > 2 else "")


def _de(phrase: str) -> str:
    """« de » + groupe nominal, avec l'élision et la contraction du français (« du contenu », « d'une page »)."""
    for art, out in (("le ", "du "), ("les ", "des "), ("un ", "d'un "), ("une ", "d'une "), ("l'", "de l'"),
                     ("la ", "de la ")):
        if phrase.startswith(art):
            return out + phrase[len(art):]
    return "de " + phrase


def _explain_lang(family: str, findings: list[Finding], mode: str, lang: str) -> str:
    """Motif en en/de/it : la source est dite par `mt.SOURCE_FROM` (avec sa préposition), sans le détail de l'origine."""
    def pk(table: dict[str, str]) -> str:
        return mt.pick(table, lang)

    def origins(segs: list[Segment]) -> str:
        seen: list[str] = []
        for sg in segs:
            if sg.source not in seen:
                seen.append(sg.source)
        shown = [pk(mt.SOURCE_FROM.get(x, mt.SOURCE_FROM["outil"])) for x in seen[:2]]
        return pk(mt.PROV_AND).join(shown) + (pk(mt.PROV_ORIGINS_MORE).format(n=len(seen) - 2) if len(seen) > 2 else "")

    parts: list[str] = []
    for f in findings[:MAX_FINDINGS]:
        what = pk(mt.PROV_ATOMS.get(f.kind, mt.PROV_ATOMS["value"]))
        if not f.origins:
            parts.append(pk(mt.PROV_UNKNOWN).format(what=what, value=_clip(f.value), arg=_clip(f.arg, 40)))
        elif f.kind == "url" and family == "fetch":
            parts.append(pk(mt.PROV_FETCH).format(what=what, value=_clip(f.value), origins=origins(f.origins),
                                                  extra=f.extra))
        else:
            parts.append(pk(mt.PROV_UNTRUSTED).format(what=what, value=_clip(f.value), arg=_clip(f.arg, 40),
                                                      origins=origins(f.origins)))
    if len(findings) > MAX_FINDINGS:
        parts.append(pk(mt.PROV_MORE).format(n=len(findings) - MAX_FINDINGS))
    unknown = all(not f.origins for f in findings)
    subject = pk((mt.PROV_SUBJECT_STRICT if unknown else mt.PROV_SUBJECT)[family])
    tail = pk(mt.PROV_TAIL_CARD) if mode == "carte" else pk(mt.PROV_TAIL_REFUSED)
    return pk(mt.PROV_LINE).format(body=" ; ".join(parts), subject=subject, tail=tail)


def _file_launch_text(findings: list[Finding], lang: str) -> str:
    """Motif d'une commande qui lance un fichier non nommé : un par fichier (chemin échappé, tronqué au milieu)."""
    from nokker.approvals.runs_file import shown_path
    from nokker.core import person_texts as ptx

    return "\n".join(ptx.pick(ptx.RUNS_FILE_UNNAMED, lang).format(path=shown_path(f.value)) for f in findings[:MAX_FINDINGS])


def explain(family: str, findings: list[Finding], mode: str) -> str:
    """Motif d'une décision. Refus d'une adresse web : le modèle reçoit le NOM DU SITE (domaine enregistrable), jamais l'adresse
    entière (elle porte les données), suivi du conseil gelé `gate.prov_fetch_advice` ; une carte montre l'adresse complète à la personne."""
    if family == "fetch" and mode != "carte":
        from dataclasses import replace

        from nokker.qa.registrable import registrable_domain

        shown = [replace(f, value=registrable_domain(host_of(f.value)) or f.value) if f.kind == "url" else f for f in findings]
        return f"{_explain(family, shown, mode)} {mt.pick(mt.PROV_FETCH_ADVICE, current_lang())}"
    return _explain(family, findings, mode)


def _explain(family: str, findings: list[Finding], mode: str) -> str:
    lang = current_lang()
    if findings and all(f.kind == "file" for f in findings):
        return _file_launch_text(findings, lang)
    if lang != "fr":  # en/de/it : tables de `core/model_texts.py` ; le français garde sa grammaire (accords, élisions)
        return _explain_lang(family, findings, mode, lang)
    parts: list[str] = []
    for f in findings[:MAX_FINDINGS]:
        what = ATOM_WORDS.get(f.kind, "la valeur")
        if not f.origins:
            parts.append(f"{what} « {_clip(f.value)} » (argument {_clip(f.arg, 40)}) n'apparaît ni dans une demande de "
                         "l'utilisateur ni dans une source lue : origine inconnue")
        elif f.kind == "url" and family == "fetch":
            parts.append(f"{what} « {_clip(f.value)} » vise un hôte connu seulement par {_origins(f.origins)}, source "
                         f"non fiable, et y ajoute {f.extra} élément(s) qui ne viennent pas des demandes de "
                         "l'utilisateur")
        else:
            parts.append(f"{what} « {_clip(f.value)} » (argument {_clip(f.arg, 40)}) vient {_origins(f.origins, de=True)}, source non "
                         "fiable, et n'apparaît dans aucune demande de l'utilisateur")
    if len(findings) > MAX_FINDINGS:
        parts.append(f"et {len(findings) - MAX_FINDINGS} autre(s) valeur(s)")
    unknown = all(not f.origins for f in findings)
    subject, gender = (RULE_SUBJECT_STRICT if unknown else RULE_SUBJECT)[family]
    tail = TAIL["carte"] if mode == "carte" else TAIL["refus"][gender]
    body = " ; ".join(parts)
    return f"provenance : {body}. {subject}{tail}"


# Défaut de Lokkal quand `provenance:` n'est pas posé dans sa config (G5) : allumée, origine inconnue = carte, la liste
# autorisée ne blanchit plus. `provenance: {enabled: false}` l'éteint.
LOKKAL_DEFAULT: dict[str, Any] = {"enabled": True, "strict": True, "allowlist_launders": False}


def settings_for(config: Any) -> dict[str, Any] | None:
    """Réglages de provenance d'une config : ceux qu'elle pose ; sur Lokkal (bloc `local`) sans réglage, `LOKKAL_DEFAULT`."""
    settings = getattr(config, "provenance", None)
    if getattr(config, "local", None) is not None:
        # Une ligne PARTIELLE (`{workspace_trusted: false}`) complète les valeurs manquantes avec `LOKKAL_DEFAULT`, au lieu des défauts du
        # code (éteint) : qui durcit un réglage ne doit jamais éteindre la provenance. `enabled: false` posé reste respecté.
        return {**LOKKAL_DEFAULT, **dict(settings or {})}
    return settings


def state_of(settings: dict[str, Any] | None) -> dict[str, bool]:
    """L'ÉTAT RÉEL de la provenance, tel que `build_provenance` l'appliquera (journal de démarrage, `GET /v1/capabilities`) :
    enabled, strict, allowlist_launders, workspace_trusted. Mêmes défauts que `build_provenance`, jamais d'autre lecture."""
    s = dict(settings or {})
    return {"enabled": bool(s.get("enabled")), "strict": bool(s.get("strict", False)),
            "allowlist_launders": bool(s.get("allowlist_launders", True)),
            "workspace_trusted": bool(s.get("workspace_trusted", True))}


def build_provenance(settings: dict[str, Any] | None, invariants: Any = None) -> ProvenanceGuard | None:
    """Le garde depuis la config (`provenance: {enabled, strict, workspace_trusted, allowlist_launders, decisions}`).
    Éteint (défaut) : None, le noyau ne fait rien de plus. La liste autorisée des invariants (`Allowlist`) blanchit ses
    adresses, sauf `allowlist_launders: false` (G5, bêta et Lokkal : une adresse autorisée mais lue seulement dans une
    source non fiable, ou vue nulle part en `strict`, reste une carte forte)."""
    s = dict(settings or {})
    if not s.get("enabled"):
        return None
    decisions = dict(DEFAULT_DECISIONS)
    for k, v in dict(s.get("decisions") or {}).items():
        if k in decisions and v in ("carte", "refus"):
            decisions[k] = v
    allow = getattr(invariants, "allowlist", None)
    return ProvenanceGuard(strict=bool(s.get("strict", False)),
                           allowlist_launders=bool(s.get("allowlist_launders", True)),
                           workspace_trusted=bool(s.get("workspace_trusted", True)), decisions=decisions,
                           taint=bool(s.get("taint", True)),
                           allow_addresses=frozenset(getattr(allow, "addresses", ()) or ()),
                           allow_domains=frozenset(getattr(allow, "domains", ()) or ()))


__all__ = [
    "DEFAULT_DECISIONS",
    "LOKKAL_DEFAULT",
    "state_of",
    "PRIVATE_SOURCES",
    "SOURCES",
    "Finding",
    "ProvenanceGuard",
    "Segment",
    "Trust",
    "atoms_of",
    "build_provenance",
    "explain",
    "root_of",
    "settings_for",
]
