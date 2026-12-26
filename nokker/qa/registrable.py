"""Nom d'un site tel que le modèle le reçoit : le DOMAINE ENREGISTRABLE d'une adresse (« exemple.co.uk », jamais
« a1b2c3.d4e5.exemple.co.uk »), pour que ce nom ne puisse pas porter de données cachées dans des sous-domaines.

Pas de dépendance (`tldextract` n'est pas installé) : une LISTE COURTE de suffixes publics à deux étiquettes, écrite à la main
d'après la liste des suffixes publics (domaines de pays les plus courants, plus quelques hébergeurs où chaque client a son sous-domaine).
Ce n'est PAS la liste complète : un suffixe absent d'ici donne les deux dernières étiquettes (« co.xx » au lieu de « site.co.xx »),
c'est-à-dire un nom plus COURT, jamais plus long ; sans risque de fuite, au pire moins parlant. Pour la liste complète : remplacer
`SUFFIXES` par la lecture de la liste des suffixes publics (MPL-2.0) livrée avec l'image."""
from __future__ import annotations

import re

# Deuxième niveau courant des domaines de pays à trois étiquettes (co.uk, com.au, gouv.fr…) : pays → étiquettes.
_COUNTRY = {
    "uk": "co org gov ac me ltd plc net sch nhs police", "au": "com net org edu gov asn id", "nz": "co org net govt ac school geek",
    "jp": "co or ne ac go ed gr lg", "br": "com net org gov edu mil", "cn": "com net org gov edu ac", "in": "co net org gov ac res edu",
    "za": "co org net gov ac edu", "kr": "co or go ac ne re", "tw": "com org net gov edu idv", "hk": "com org net gov edu idv",
    "sg": "com org net gov edu per", "mx": "com org net gob edu", "ar": "com org net gob edu gov", "tr": "com org net gov edu gen web",
    "ua": "com org net gov edu co in", "il": "co org net gov ac muni", "my": "com org net gov edu", "th": "co or in ac go mi net",
    "id": "co or go ac web my sch", "ph": "com org net gov edu", "vn": "com net org gov edu ac", "pl": "com org net edu gov info",
    "es": "com org nom gob edu", "pt": "com org gov edu net", "fr": "asso com gouv nom prd tm", "it": "gov edu", "ru": "com org net",
    "eg": "com org net gov edu", "ng": "com org net gov edu", "ke": "co or go ac ne", "pk": "com org net gov edu", "bd": "com org net gov edu",
    "co": "com org net gov edu", "pe": "com org net gob edu", "ve": "com org net gob edu", "cl": "gob", "gr": "com org net gov edu",
    "ro": "com org", "hu": "co org", "cz": "", "at": "co or ac gv", "ch": "", "de": "", "nl": "", "be": "", "se": "", "no": "", "dk": "",
}
# Hébergeurs où chaque client a son sous-domaine : le « site » est le sous-domaine du client, pas l'hébergeur.
_HOSTS = frozenset({
    "github.io", "gitlab.io", "herokuapp.com", "vercel.app", "netlify.app", "pages.dev", "workers.dev", "web.app", "firebaseapp.com",
    "blogspot.com", "wordpress.com", "appspot.com", "azurewebsites.net", "cloudfront.net", "amazonaws.com", "onrender.com",
    "fly.dev", "glitch.me", "repl.co", "replit.app", "ngrok.io", "ngrok-free.app", "trycloudflare.com", "surge.sh", "now.sh",
    "bubbleapps.io", "wixsite.com", "weebly.com", "tumblr.com", "myshopify.com", "carrd.co", "notion.site", "framer.app",
})
SUFFIXES = frozenset({f"{second}.{cc}" for cc, seconds in _COUNTRY.items() for second in seconds.split()}) | _HOSTS
_IPV4 = re.compile(r"\d{1,3}(\.\d{1,3}){3}")


def registrable_domain(host: str) -> str:
    """`host` ramené à son domaine enregistrable (suffixe public + une étiquette). IP, nom sans point, hôte vide : tels quels."""
    h = (host or "").strip().strip(".").lower()
    if not h or "." not in h or _IPV4.fullmatch(h) or ":" in h:
        return h
    labels = h.split(".")
    if len(labels) > 2 and ".".join(labels[-2:]) in SUFFIXES:  # suffixe de deux étiquettes connu : une de plus
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])
