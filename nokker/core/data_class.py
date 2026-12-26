"""Classe de données d'un tour (docs/DATA-CLASS.md) : un garde-fou INERTE tant qu'aucun palier n'est « restreint ».

Deux classes, `standard` < `confidential`, ÉCHEC FERMÉ : tout ce qui n'est pas explicitement `standard` est
`confidential` (comme `locality.may_leave` : ce qui n'a pas dit ce qu'il est ne part pas). La classe d'un appel au modèle
est le MAX de ce que la requête contient : message, historique de la fenêtre, rappel, résultats d'outils, pièces jointes,
résumés d'épisode. Elle est recalculée AVANT chaque appel du tour (elle peut monter en cours de tour).

Ce module est pur (aucun import du noyau hors des types) : la boucle l'appelle, les tests le parcourent seuls. Les listes
(notes autorisées, marqueurs, sources, chemins, commandes) sont de la CONFIG fournie par l'opérateur
(`NokkerConfig.data_class`) : aucun nom propre n'est écrit ici.

Les étiquettes (`labels`) sont des CODES fermés (`note`, `marker`…), jamais un extrait du contenu, jamais le marqueur lui-même."""
from __future__ import annotations

import fnmatch
import json
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from nokker.core.data_class_hops import hops

STANDARD, CONFIDENTIAL = "standard", "confidential"
CLASSES = (STANDARD, CONFIDENTIAL)

# Codes d'étiquette (tables de textes : `core/data_class_texts.py`).
NOTE, MARKER, SOURCE, COMMAND, PATH, SECRET, ATTACHMENT, MESSAGE, SUMMARY, OTHER, HOST, HOP = (
    "note", "marker", "source", "command", "path", "secret", "attachment", "message", "summary", "other", "host", "hop")
LABEL_CODES = (NOTE, MARKER, SOURCE, COMMAND, PATH, SECRET, ATTACHMENT, MESSAGE, SUMMARY, OTHER, HOST, HOP)

MEMORY_GET, MEMORY_SEARCH = "memory_get", "memory_search"
HANDLE_RE = re.compile(r"\[secret:[^\]\[]+\]")  # poignée posée par `qa/secrets.py` : un secret a été trouvé là
_TOKEN = re.compile(r"[^\W_]+")  # mot entier : lettres et chiffres ; espace, - _ . / et toute ponctuation séparent
_EP_ID = re.compile(r"\b(?:ep|dy)_[0-9a-f]{6,}\b")
_WORDS = re.compile(r"""[^\s"'`;|&<>()=,]+""")


def norm(value: Any) -> str:
    """Classe normalisée : `standard` SEULEMENT si la valeur l'est exactement ; tout le reste (None, vide, inconnue) est confidentiel."""
    return STANDARD if value == STANDARD else CONFIDENTIAL


def worse(a: str, b: str) -> str:
    return CONFIDENTIAL if CONFIDENTIAL in (norm(a), norm(b)) else STANDARD


@dataclass(frozen=True)
class Rating:
    """Classe d'un élément ou d'un appel, avec les codes d'étiquette en cause (vide pour `standard`)."""

    cls: str = STANDARD
    labels: tuple[str, ...] = ()

    @property
    def confidential(self) -> bool:
        return self.cls == CONFIDENTIAL

    def __or__(self, other: Rating) -> Rating:
        if not isinstance(other, Rating):
            return NotImplemented
        cls = worse(self.cls, other.cls)
        labels = tuple(c for c in LABEL_CODES if c in self.labels or c in other.labels)
        return Rating(cls, labels if cls == CONFIDENTIAL else ())

    def encode(self) -> str:
        """Valeur du champ `data_class` d'un message : `standard`, ou `confidential:<codes>` (les codes survivent au stockage)."""
        return CONFIDENTIAL + (":" + ",".join(self.labels) if self.labels else "") if self.confidential else STANDARD

    @classmethod
    def decode(cls, value: Any) -> Rating:
        """Inverse de `encode`. Étiquette absente : None côté appelant ; ici une valeur inconnue est confidentielle (échec fermé)."""
        if value == STANDARD:
            return Rating()
        text = value if isinstance(value, str) else ""
        codes = tuple(c for c in LABEL_CODES if c in text.partition(":")[2].split(",")) if ":" in text else ()
        return Rating(CONFIDENTIAL, codes or (OTHER,))


OK = Rating()


def conf(*labels: str) -> Rating:
    return Rating(CONFIDENTIAL, tuple(c for c in LABEL_CODES if c in labels) or (OTHER,))


def tokens(text: str) -> list[str]:
    return _TOKEN.findall(text or "")


@dataclass(frozen=True)
class _Marker:
    words: tuple[str, ...]
    sensitive: bool  # sigle : sensible à la casse (préfixe `=` dans la config) ; sinon insensible à la casse


def _compile_markers(raw: Iterable[Any], name: str) -> dict[str, list[_Marker]]:
    index: dict[str, list[_Marker]] = {}
    for entry in raw:
        if not isinstance(entry, str) or not entry.strip():
            raise ValueError(f"{name} : liste de chaînes non vides attendue (reçu {entry!r})")
        text = entry.strip()
        sensitive = text.startswith("=")
        words = tuple(tokens(text[1:] if sensitive else text))
        if not words:
            raise ValueError(f"{name} : entrée sans mot ({entry!r})")
        key = words[0] if sensitive else words[0].casefold()
        index.setdefault(key, []).append(_Marker(words if sensitive else tuple(w.casefold() for w in words), sensitive))
    return index


def _find(index: dict[str, list[_Marker]], toks: list[str]) -> bool:
    """Vrai si une séquence de mots ENTIERS de `toks` est un marqueur (« ABC » ne s'apparie jamais dans « abcde »)."""
    if not index:
        return False
    folded = [t.casefold() for t in toks]
    for i, (raw, low) in enumerate(zip(toks, folded)):
        for m in (*index.get(raw, ()), *index.get(low, ())):
            n = len(m.words)
            if i + n <= len(toks) and tuple(toks[i:i + n] if m.sensitive else folded[i:i + n]) == m.words:
                return True
    return False


def _strings(obj: Any) -> list[str]:
    if isinstance(obj, str):
        return [obj]
    if isinstance(obj, dict):
        return [s for v in obj.values() for s in _strings(v)]
    if isinstance(obj, (list, tuple)):
        return [s for v in obj for s in _strings(v)]
    return []


def _str_list(raw: Any, name: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)) or any(not isinstance(x, str) or not x.strip() for x in raw):
        raise ValueError(f"{name} : liste de chaînes non vides attendue")
    return tuple(x.strip() for x in raw)


@dataclass
class DataClassPolicy:
    """Politique de classe de données, construite depuis `data_class:` de la config (`from_config`)."""

    restricted: frozenset[str] = frozenset()  # noms de paliers qui n'admettent que `standard`
    allow_notes: tuple[str, ...] = ()
    sources: dict[str, str] = field(default_factory=dict)  # tool name | source | motif glob -> classe déclarée
    command_sources: tuple[str, ...] = ()  # sources dont les ARGUMENTS passent par les chemins / commandes confidentiels
    confidential_paths: tuple[str, ...] = ()
    confidential_commands: tuple[str, ...] = ()
    confidential_names: tuple[str, ...] = ()  # hôtes, bases, conteneurs de production
    confidential_hosts: tuple[str, ...] = ()  # hôtes confidentiels d'office : noms et adresses (mention ou rebond vers eux)
    filter_recall: bool = True  # palier restreint : les notes confidentielles du rappel sont RETIRÉES (avis), pas le tour refusé
    _host_names: dict[str, list[_Marker]] = field(default_factory=dict, repr=False)
    _host_addrs: tuple[re.Pattern[str], ...] = field(default=(), repr=False)
    markers: dict[str, list[_Marker]] = field(default_factory=dict, repr=False)
    _commands: dict[str, list[_Marker]] = field(default_factory=dict, repr=False)
    _names: dict[str, list[_Marker]] = field(default_factory=dict, repr=False)
    _episodes: dict[tuple[str, int], Rating] = field(default_factory=dict, repr=False)

    # ───────────── construction ─────────────

    @classmethod
    def from_config(cls, raw: Any, tiers: dict[str, Any] | None = None) -> DataClassPolicy | None:
        """Politique d'après `data_class:` + `tiers.<nom>.admitted_class`. Config invalide : ValueError (au démarrage). None quand AUCUN
        palier n'est restreint : le noyau ne calcule rien, ne marque rien (comportement d'avant, à l'octet près)."""
        if raw is not None and not isinstance(raw, dict):
            raise ValueError("data_class : objet attendu")
        raw = raw or {}
        known = {"restricted_tiers", "allow_notes", "confidential_markers", "sources", "command_sources",
                 "confidential_paths", "confidential_commands", "confidential_names", "confidential_hosts",
                 "filter_recall"}
        extra = sorted(set(raw) - known)
        if extra:
            raise ValueError(f"data_class : clé inconnue {extra[0]!r} (attendu : {', '.join(sorted(known))})")
        tiers = tiers or {}
        restricted = set(_str_list(raw.get("restricted_tiers"), "data_class.restricted_tiers"))
        for name, t in tiers.items():
            admitted = getattr(t, "admitted_class", "") or ""
            if admitted not in ("", STANDARD, CONFIDENTIAL):
                raise ValueError(f"tiers.{name}.admitted_class : standard ou confidential attendu (reçu {admitted!r})")
            if admitted == STANDARD:
                restricted.add(name)
        unknown = sorted(r for r in restricted if tiers and r not in tiers)
        if unknown:
            raise ValueError(f"data_class.restricted_tiers : palier {unknown[0]!r} absent de `tiers`")
        sources = raw.get("sources") or {}
        if not isinstance(sources, dict) or any(v not in CLASSES for v in sources.values()):
            raise ValueError("data_class.sources : objet {outil | source | motif: standard|confidential} attendu")
        fr = raw.get("filter_recall", True)
        if not isinstance(fr, bool):
            raise ValueError("data_class.filter_recall : true ou false attendu")
        pol = cls(restricted=frozenset(restricted), filter_recall=fr,
                  allow_notes=tuple(s.casefold() for s in _str_list(raw.get("allow_notes"), "data_class.allow_notes")),
                  sources={str(k): v for k, v in sources.items()},
                  command_sources=_str_list(raw.get("command_sources"), "data_class.command_sources"),
                  confidential_paths=_str_list(raw.get("confidential_paths"), "data_class.confidential_paths"),
                  confidential_commands=_str_list(raw.get("confidential_commands"), "data_class.confidential_commands"),
                  confidential_names=_str_list(raw.get("confidential_names"), "data_class.confidential_names"),
                  confidential_hosts=_str_list(raw.get("confidential_hosts"), "data_class.confidential_hosts"),
                  markers=_compile_markers(_str_list(raw.get("confidential_markers"), "data_class.confidential_markers"),
                                           "data_class.confidential_markers"))
        pol._commands = _compile_markers(pol.confidential_commands, "data_class.confidential_commands")
        pol._names = _compile_markers(pol.confidential_names, "data_class.confidential_names")
        addrs = [h for h in pol.confidential_hosts if re.fullmatch(r"[0-9a-fA-F:.]+", h) and ("." in h or ":" in h)]
        pol._host_addrs = tuple(re.compile(r"(?<![\w.:])" + re.escape(a) + r"(?![\w:]|\.\d)", re.IGNORECASE) for a in addrs)
        pol._host_names = _compile_markers([h for h in pol.confidential_hosts if h not in addrs], "data_class.confidential_hosts")
        return pol if pol.restricted else None

    def is_restricted(self, tier: str) -> bool:
        return tier in self.restricted

    # ───────────── éléments ─────────────

    def text(self, value: str | None, label: str = MARKER) -> Rating:
        """Texte libre : confidentiel s'il contient un marqueur (mot entier). Filet NON exhaustif."""
        if not value:
            return OK
        if self.markers and _find(self.markers, tokens(value)):
            return conf(label)
        if self.mentions_host(value):
            return conf(HOST)
        return OK

    def mentions_host(self, value: str) -> bool:
        """Le texte nomme un hôte confidentiel d'office (nom en mots entiers, ou adresse exacte)."""
        if self._host_names and _find(self._host_names, tokens(value)):
            return True
        return any(p.search(value) for p in self._host_addrs)

    def filter_recall_items(self, recall: Iterable[Any]) -> tuple[list[Any], int]:
        """(notes gardées, nombre retirées) : une note du rappel hors liste d'autorisation OU portant un marqueur est retirée AVANT le
        calcul de classe (palier restreint, `filter_recall`). Le reste du rappel continue. Réglage éteint : tout est gardé."""
        items = list(recall or ())
        if not self.filter_recall:
            return items, 0
        kept = [r for r in items if not self.recall(r).confidential]
        return kept, len(items) - len(kept)

    def note(self, name: str | None, text: str = "") -> Rating:
        """Note de mémoire : `standard` seulement si son NOM est dans la liste d'autorisation (tout le reste est confidentiel,
        même sans marqueur) ET que ni son nom ni son texte ne contient de marqueur (second filet)."""
        key = (name or "").strip().casefold()
        if not key or not any(key.startswith(p) for p in self.allow_notes):
            return conf(NOTE)
        return self.text(key + " " + (text or ""))

    def recall(self, item: Any) -> Rating:
        """Une note rappelée (`Recall`) : son nom décide ; une donnée importée d'un autre agent n'est jamais autorisée."""
        if getattr(item, "source", ""):
            return conf(NOTE)
        return self.note(getattr(item, "note", ""), getattr(item, "text", ""))

    def _source_class(self, name: str, source: str | None) -> str:
        """Classe DÉCLARÉE d'une source d'outil : le nom de l'outil, puis la source exacte, puis les motifs (le plus strict gagne).
        Non déclarée : confidentielle."""
        for key in (name, source or ""):
            if key and key in self.sources:
                return norm(self.sources[key])
        hits = [norm(v) for k, v in self.sources.items() if any(c in k for c in "*?[")
                and (fnmatch.fnmatchcase(name, k) or fnmatch.fnmatchcase(source or "", k))]
        return CONFIDENTIAL if not hits or CONFIDENTIAL in hits else STANDARD

    def _paths(self, args: Any) -> Rating:
        words = [w for s in _strings(args) for w in _WORDS.findall(s)]
        for w in words:
            base = w.rstrip("/").rsplit("/", 1)[-1]
            for pat in self.confidential_paths:
                glob = any(c in pat for c in "*?[")
                if "/" in pat and not glob:
                    if pat.rstrip("/") in w.replace("//", "/"):
                        return conf(PATH)
                elif glob:
                    if fnmatch.fnmatchcase(base, pat) or fnmatch.fnmatchcase(w, pat):
                        return conf(PATH)
                elif base == pat:
                    return conf(PATH)
        return OK

    def call(self, name: str, source: str | None, arguments: Any) -> Rating:
        """Ce qu'une COMMANDE (arguments d'un outil de source `command_sources`) dit toucher : chemin, commande ou nom de production."""
        if not self.command_sources or source not in self.command_sources:
            return OK
        toks = tokens(" ".join(_strings(arguments)))
        out = self._paths(arguments)
        out |= self._hop(name, arguments)
        if self.mentions_host(" ".join(_strings(arguments))):
            out |= conf(HOST)
        if _find(self._commands, toks):
            out |= conf(COMMAND)
        if _find(self._names, toks):
            out |= conf(COMMAND)
        return out

    def _hop(self, name: str, arguments: Any) -> Rating:
        """Rebond : la commande lance elle-même ssh/scp/rsync/sftp/git vers un hôte AUTRE que la cible déclarée de l'appel (`host` de
        `ssh_run`/`ssh_copy` ; aucune pour `terminal`), ou passe par un saut. Hôte illisible : confidentiel (échec fermé)."""
        if not isinstance(arguments, dict):
            return OK
        command = arguments.get("command")
        if not isinstance(command, str):
            return OK
        declared = arguments.get("host") if name.startswith("ssh") else None
        declared = declared.strip().lower() if isinstance(declared, str) and declared.strip() else None
        for dest in hops(command):
            if dest is None or dest != declared:
                return conf(HOP)
        return OK

    def tool_result(self, name: str, source: str | None, arguments: Any, content: str, *, secret: bool = False,
                    effect_secret: bool = False) -> Rating:
        """Résultat d'un outil, relevé au moment du résultat. Un secret trouvé (`secret`, ou poignée dans le contenu, ou outil à
        effet SECRET) rend le résultat confidentiel EN PLUS de son caviardage."""
        out = OK
        if secret or effect_secret or (content and HANDLE_RE.search(content)):
            out |= conf(SECRET)
        if name in (MEMORY_GET, MEMORY_SEARCH):
            out |= self._memory(name, arguments, content)
        elif self._source_class(name, source) != STANDARD:
            out |= conf(SOURCE)
        out |= self.text(content)
        out |= self.call(name, source, arguments)
        return out

    def _memory(self, name: str, arguments: Any, content: str) -> Rating:
        """`memory_get` hérite de la classe de la NOTE rendue ; `memory_search`, de la pire des notes de la réponse."""
        if name == MEMORY_GET:
            note = arguments.get("note_name") if isinstance(arguments, dict) else None
            return self.note(str(note) if note else None, content)
        try:
            rows = json.loads(content).get("result")
            if not isinstance(rows, list):
                return conf(NOTE)
        except Exception:  # noqa: BLE001 — réponse illisible : confidentielle
            return conf(NOTE)
        out = OK
        for row in rows:
            nm = (row.get("note_name") or row.get("name")) if isinstance(row, dict) else None
            out |= self.note(str(nm) if nm else None, " ".join(_strings(row)))
        return out

    # ───────────── messages, tours, appel ─────────────

    def message(self, m: Any, calls: dict[str, Any], spec_of: Callable[[str], Any]) -> Rating:
        """Un `Message` du fil : étiquette posée à sa naissance (`data_class`) ET recalcul (le plus strict gagne)."""
        label = getattr(m, "data_class", None)
        out = Rating.decode(label) if label is not None else OK
        role = getattr(m, "role", "")
        content = getattr(m, "content", "") or ""
        if role == "tool":
            tc = calls.get(getattr(m, "tool_call_id", None) or "")
            name = getattr(m, "name", None) or (tc.name if tc else "")
            spec = spec_of(name)
            args = tc.arguments if tc is not None else None
            out |= self.tool_result(name, getattr(spec, "source", None), args, content,
                                    effect_secret=getattr(getattr(spec, "effect", None), "value", "") == "secret")
        else:
            out |= self.text(content, MESSAGE)
            for c in getattr(m, "tool_calls", None) or ():
                out |= self.text(json.dumps(c.arguments, ensure_ascii=False), MESSAGE)
        return out

    def turn(self, t: Any, spec_of: Callable[[str], Any], *, replay_recall: bool = False) -> Rating:
        """Un tour entier (passé ou courant) : message, pièces, injecté, en-tête, messages produits."""
        out = self.text(getattr(getattr(t, "input", None), "text", ""), MESSAGE)
        if getattr(getattr(t, "input", None), "redacted", None):
            out |= conf(SECRET)
        if getattr(t, "images", None) or getattr(t, "texts", None) or getattr(t, "attached", ""):
            out |= conf(ATTACHMENT)  # pièces jointes : confidentielles par défaut
        for block in getattr(t, "injected", None) or ():
            out |= self.text(block)
        head = getattr(t, "head", "") or ""
        if head:
            if "[Rappel mémoire]" in head and replay_recall:
                out |= conf(NOTE)  # rappel rejoué tel quel : on ne sait plus de quelles notes, donc prudent
            elif "[Rappel mémoire]" in head:
                head = re.sub(r"\[Rappel mémoire\]\n.*?\n\[/Rappel\](?:\n\n|\Z)", "", head, count=1, flags=re.DOTALL)
            if any(k in head for k in ("[Pièces jointes]", "[Fichier : ", "[Dossier : ")):
                out |= conf(ATTACHMENT)
            out |= self.text(head)
        msgs = getattr(t, "messages", None) or []
        calls = {c.id: c for m in msgs for c in (getattr(m, "tool_calls", None) or ())}
        for m in msgs:
            out |= self.message(m, calls, spec_of)
        return out

    def episode(self, ep: Any, turns: Iterable[Any], spec_of: Callable[[str], Any]) -> Rating:
        """Résumé d'épisode : classe MAX des tours qu'il résume, et marqueurs de son propre texte. Mis en cache (épisode clos, version)."""
        key = (getattr(ep, "id", ""), int(getattr(ep, "version", 0) or 0))
        if key in self._episodes:
            return self._episodes[key]
        out = self.text(" ".join([getattr(ep, "title", ""), getattr(ep, "summary", ""),
                                  *getattr(ep, "keywords", [])]), SUMMARY)
        for t in turns:
            out |= self.turn(t, spec_of)
        if out.confidential:
            out = Rating(CONFIDENTIAL, tuple(c for c in LABEL_CODES if c in (*out.labels, SUMMARY)))
        if getattr(ep, "closed_at", None) is not None:
            if len(self._episodes) > 4096:
                self._episodes.pop(next(iter(self._episodes)))
            self._episodes[key] = out
        return out

    def episode_ids(self, texts: Iterable[str]) -> set[str]:
        """Épisodes et jours dont l'identifiant figure dans ce qui est assemblé (le rendu les nomme : c'est la fenêtre)."""
        return {i for t in texts for i in _EP_ID.findall(t)}

    def call_rating(self, turn: Any, history: Iterable[Any], recall: Iterable[Any], spec_of: Callable[[str], Any], *,
                    replay_recall: bool = False, episodes: Iterable[Rating] = ()) -> Rating:
        """Classe d'UN appel au modèle : le max de tout ce que la requête porte."""
        out = self.turn(turn, spec_of)  # le rappel du tour courant est jugé note par note (`recall`), pas par son en-tête
        for r in recall or ():
            out |= self.recall(r)
        for past in history or ():
            out |= self.turn(past, spec_of, replay_recall=replay_recall)
        for r in episodes:
            out |= r
        return out


def message_label(rating: Rating | None) -> str | None:
    """Valeur du champ `data_class` à poser sur un message à sa naissance (None : pas de politique active, rien ne change)."""
    return None if rating is None else rating.encode()


# ───────────── erreurs du Router vers un palier restreint ─────────────

ROUTER_DATA_CLASS, ROUTER_CONTEXT, ROUTER_SECRET = "router_data_class", "context_tier_unpriced", "secret_blocked"
_DATA_CLASS_CODES = ("data_class_missing", "data_class_refused")
_SECRET_CODES = ("secret_detected", "secret_blocked", "secret")


def router_refusal(failure: BaseException | None) -> str | None:
    """Nature du refus du Router (`router_data_class` | `context_tier_unpriced` | `secret_blocked`), ou None. Lit `error_code`
    (posé par `quota_error.tag_error`) puis le message ; suit la chaîne `__cause__`. Aucun contenu n'est lu hors des codes."""
    e, depth = failure, 0
    while e is not None and depth < 6:
        code = str(getattr(e, "error_code", "") or "")
        text = str(e)
        status = getattr(e, "status", None) or getattr(e, "status_code", None)
        if not isinstance(status, int):
            m = re.match(r"HTTP (\d{3})\b", text)
            status = int(m.group(1)) if m else None
        if code in _DATA_CLASS_CODES or (status == 403 and any(c in text for c in _DATA_CLASS_CODES)):
            return ROUTER_DATA_CLASS
        if code == "context_tier_unpriced" or (status == 413 and "context_tier_unpriced" in text):
            return ROUTER_CONTEXT
        if status == 400 and (code in _SECRET_CODES or "secret_detected" in text or "secret_blocked" in text):
            return ROUTER_SECRET
        e, depth = e.__cause__, depth + 1
    return None


__all__ = ["ATTACHMENT", "CLASSES", "COMMAND", "CONFIDENTIAL", "DataClassPolicy", "LABEL_CODES", "MARKER", "MESSAGE",
           "NOTE", "OK", "OTHER", "PATH", "ROUTER_CONTEXT", "ROUTER_DATA_CLASS", "ROUTER_SECRET", "Rating", "SECRET",
           "SOURCE", "STANDARD", "SUMMARY", "conf", "message_label", "norm", "router_refusal", "tokens", "worse"]
