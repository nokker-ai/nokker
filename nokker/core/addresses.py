"""LES adresses qu'un outil ouvre : UNE seule définition, importée par l'outil qui les envoie ET par la garde de provenance qui les juge
(`nokker/qa/provenance.py`). Règle de fond : la garde juge EXACTEMENT la chaîne qui partira. Ni extraction dans un texte, ni découpe d'une chaîne en
plusieurs adresses, ni lecture d'un champ que la garde ne regarde pas : l'argument EST l'adresse (rognée des espaces de bord, rien d'autre). Ce qui ne se
lit pas comme une adresse simple (parenthèses, crochets, accolades, barre, guillemets, espaces…) n'est pas « corrigé » : la chaîne entière est jugée telle
quelle, donc une carte ou un refus, jamais un départ d'une autre chaîne que celle qui a été jugée."""
from __future__ import annotations

import re
from typing import Any

import httpx

# bubble_show : l'argument doit être UNE adresse http(s) sans blanc ; sinon, aucune adresse (l'outil refuse, rien ne part).
_BUBBLE = re.compile(r"https?://\S+", re.IGNORECASE)


def is_simple(s: str) -> bool:
    """Une adresse simple n'a AUCUN blanc ni caractère de contrôle en son sein (`\\t \\n \\r`, U+0000-001F, U+007F, blancs et contrôles Unicode) : `httpx` les RETIRE en
    silence, ce qui enverrait autre chose que la chaîne jugée. Une telle chaîne est jugée telle quelle par la garde (carte, ou refus sans personne) et l'outil
    ne l'envoie jamais."""
    import unicodedata

    return not any(c.isspace() or unicodedata.category(c) in ("Cc", "Cf", "Zs", "Zl", "Zp") for c in s)


def bubble_address(raw: Any) -> str | None:
    text = str(raw or "").strip()
    return sent_form(text) if _BUBBLE.fullmatch(text) and is_simple(text) else None


def sent_form(s: str) -> str:
    """La forme qui ARRIVE au serveur : celle que `httpx` enverra (schéma et hôte repliés en minuscules, points de chemin `/./` `/../` résolus, accolades,
    chevrons, guillemet double, accent grave, espace et caractères non ASCII codés en %xx, port par défaut retiré, chemin vide = `/`). Le chemin, la requête et le fragment gardent leur casse, leurs
    `%xx` (aucun décodage), leur ordre et leurs `?` / `#` vides, octet pour octet. La garde juge CETTE chaîne, l'outil envoie CETTE chaîne, et les adresses
    montrées ou tapées sont ramenées à la même forme avant comparaison : « ce qui arrive » contre « ce qui arrive ». Autre schéma ou adresse invalide : inchangée.

    ATTENTION : cette forme est celle de `httpx`, PAS celle d'un navigateur. Chrome normalise autrement (hôte, dot-segments, codage, fragment) : `sent_form` ne
    vaut donc PAS pour `browser_navigate` / `browser_tabs`. Là, la garde juge la chaîne telle que le modèle l'écrit ; rouvrir ces outils à une adresse qui
    n'est ni tapée ni montrée exige d'abord la forme de Chrome (un banc au puits avec un vrai navigateur), pas celle-ci."""
    try:
        u = httpx.URL(s)
    except Exception:  # noqa: BLE001 — adresse invalide : pas d'adresse simple, la chaîne reste telle quelle
        return s
    if u.scheme not in ("http", "https") or not u.host:
        return s
    m = re.match(r"^([a-z]+://[^/?#]*)(.*)$", str(u), re.DOTALL)
    if not m:
        return s
    rest = m.group(2)
    return m.group(1) + (rest if rest.startswith("/") else "/" + rest)


def _strings(raw: Any) -> list[str]:
    items = raw if isinstance(raw, list) else [raw] if raw else []
    cleaned = [s for s in (str(i).strip() for i in items if i is not None) if s]  # blancs de BORD seulement ; ceux du dedans ne sont jamais rognés
    return [sent_form(s) if is_simple(s) else s for s in cleaned]


def fetch_targets(name: str, arguments: dict[str, Any]) -> list[str]:
    """Les chaînes que `name` enverra (lecture directe, téléphone, moteurs, navigateur, aperçu), dans l'ordre. `web_fetch` : `urls` (liste ou chaîne),
    à défaut `url` — chaque élément est UNE adresse, jamais découpé ni extrait d'un autre champ ; les autres outils : `url`."""
    args = arguments or {}
    if name == "bubble_show":
        a = bubble_address(args.get("url"))
        return [a] if a else []
    if name == "web_fetch":
        return _strings(args.get("urls") or args.get("url"))
    return _strings(args.get("url"))
