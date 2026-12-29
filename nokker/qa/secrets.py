"""nokker/qa/secrets.py — détection et caviardage de secrets (PLAN-P1 §2.3 étapes 1 et 8, F3).

Règle absolue : AUCUNE valeur de secret n'est jamais journalisée, loggée ni renvoyée par ce
module — seul le texte caviardé et les NOMS stables des poignées `[secret:NOM]` en sortent.

Deux familles de détection, combinées dans `redact()` :
  1. coffre de valeurs CONNUES (`KnownSecrets`, chargées depuis l'env ou un fichier au
     démarrage) — comparaison exacte, nom = nom de la variable/entrée ; deux contournements
     courants sont couverts pour les valeurs connues : encodage base64 (standard/URL-safe, avec
     ou sans padding) et « espacement » caractère par caractère ;
  2. motifs — clés API usuelles, jetons, PEM, JWT, IBAN (validé mod-97), « mot de passe : …»,
     puis un repli par entropie pour le reste, avec des gardes explicites contre les faux
     positifs (hash git, UUID, sha256 en hexadécimal) — nom = `type-<hash court>`.

Contournements NON couverts (limites documentées dans docs/INVARIANTS.md) : une valeur connue
réécrite avec des synonymes/traduction, un chiffrement autre que base64, un secret coupé en
morceaux sur plusieurs messages, ou un secret qui n'est dans AUCUN coffre connu et qui ne
ressemble à aucun motif/à aucun profil d'entropie (ex. un mot de passe court, bas en entropie,
du type « azerty2026 »).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import os
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from nokker.redact.markers import MARKER_RE
from nokker.redact.numbers import exempt_spans, inside

# ─────────────────────────────── poignées ───────────────────────────────



HANDLE_RE = re.compile(r"\[secret:[^\]\[]+\]")


def _handle(name: str) -> str:
    return f"[secret:{name}]"


# Hash court écrit en LETTRES (0-9 → g-p) : avec des chiffres, `[secret:aws-access-key-ce6d24]` se lisait
# « secret: <valeur de 21 caractères, lettres et chiffres> » pour un détecteur clé/valeur (celui du Router : refus
# `400 secret_detected` de tout le tour, banc D1 du 25.10). Aucun type ne contient de chiffre : une poignée typée n'a
# donc jamais la forme d'une valeur secrète.
_DIGEST_LETTERS = str.maketrans("0123456789", "ghijklmnop")


# Poignée typée d'avant ce changement (hash en chiffres hexadécimaux), rangée dans l'historique d'un fil : réécrite
# en lettres à chaque passage, sinon le fil reste refusé par le Router à chaque appel.
_LEGACY_TYPED_HANDLE_RE = re.compile(r"\[secret:([a-z][a-z-]*[a-z]-)([0-9a-f]{6})\]")


def _legacy_handle_sub(m: re.Match[str]) -> str:
    return f"[secret:{m.group(1)}{m.group(2).translate(_DIGEST_LETTERS)}]"


def _handle_salt() -> bytes:
    """Sel de la poignée : le LOCATAIRE courant (et `NOKKER_HANDLE_SALT` si le déploiement en pose un). Une même valeur donne la même poignée dans
    un locataire (idempotence, relecture), mais deux comptes qui collent la même valeur n'ont plus la même poignée : plus de recoupement d'un
    compte à l'autre (qa 07.12). Hors locataire (interne, bancs, tests) : pas de sel, poignées d'avant."""
    from nokker.tenancy.context import INTERNAL_TENANT, current_tenant_or_none

    tenant = current_tenant_or_none()
    if not tenant or tenant == INTERNAL_TENANT:
        return b""
    return (os.environ.get("NOKKER_HANDLE_SALT", "") + "\0" + tenant).encode()


def _type_name(kind: str, value: str) -> str:
    """Nom stable mais qui ne permet pas de retrouver la valeur : hash court de la valeur, en lettres (salé par locataire)."""
    raw = value.encode("utf-8", "replace")
    salt = _handle_salt()
    digest = (hmac.new(salt, raw, hashlib.sha256) if salt else hashlib.sha256(raw)).hexdigest()[:6].translate(_DIGEST_LETTERS)
    return f"{kind}-{digest}"


# ─────────────────────────────── coffre de valeurs connues ───────────────────────────────


@dataclass
class KnownSecrets:
    """Valeurs connues au démarrage (env ou fichier), comparées EXACTEMENT.

    Les valeurs ne sont jamais journalisées : ni par ce module, ni par `__repr__` (volontairement
    non redéfini pour rester le dataclass par défaut — à ne JAMAIS passer à un logger tel quel ;
    utiliser `KnownSecrets.names()` pour un affichage sûr).
    """

    _values: dict[str, str] = field(default_factory=dict)
    # Motifs « espacés » compilés, PAR COFFRE (le cache de `re` ne garde que 512 motifs : au-delà, un caviardage recompilait tout le
    # coffre, ~200 ms par passage ; mesuré 23.12.2026). Vidé à CHAQUE changement du coffre, borné, jamais journalisé ni écrit
    # (ni dans le `repr`, ni dans la comparaison) : un motif contient la valeur du secret.
    _spaced: dict[str, "re.Pattern[str]"] = field(default_factory=dict, repr=False, compare=False)

    _folded: dict[str, str] = field(default_factory=dict, repr=False, compare=False)  # valeur → ses caractères alphanumériques (idem : jamais journalisé)

    SPACED_CACHE_MAX = 4096

    def folded(self, value: str) -> str:
        """Caractères alphanumériques de `value` pour la recherche « séparée », calculés une fois par coffre (borné comme
        `spaced_pattern`) ; chaîne VIDE si la valeur est trop courte pour cette recherche (voir SEPARATED_MIN)."""
        got = self._folded.get(value)
        if got is None:
            if len(self._folded) >= self.SPACED_CACHE_MAX:
                self._folded.clear()
            got = fold_alnum(value)
            if len(got) < (SEPARATED_MIN_MIXED if _mixed(got) else SEPARATED_MIN):
                got = ""
            self._folded[value] = got
        return got

    def add(self, name: str, value: str) -> None:
        if value:
            if self._values.get(name, value) != value:  # une valeur REMPLACÉE : son ancien motif n'a plus de raison d'être gardé
                self._spaced.clear()
                self._folded.clear()
            self._values[name] = value

    def merge(self, other: "KnownSecrets") -> "KnownSecrets":
        for name, value in other._values.items():
            self.add(name, value)
        return self

    def reset_patterns(self) -> None:
        """Vide les motifs compilés (rechargement explicite du coffre) ; ils se recalculent au prochain passage."""
        self._spaced.clear()
        self._folded.clear()

    def spaced_pattern(self, value: str) -> "re.Pattern[str]":
        """Motif « espacé » de `value`, compilé une fois par coffre (borné : au-delà de `SPACED_CACHE_MAX` valeurs, on repart de zéro)."""
        pat = self._spaced.get(value)
        if pat is None:
            if len(self._spaced) >= self.SPACED_CACHE_MAX:
                self._spaced.clear()
            pat = self._spaced[value] = re.compile(r"[ \t]*".join(re.escape(ch) for ch in value))
        return pat

    def names(self) -> list[str]:
        """Noms connus, SANS les valeurs — sûr à journaliser."""
        return list(self._values)

    def items_by_length_desc(self) -> list[tuple[str, str]]:
        # plus longue valeur d'abord : si une valeur est sous-chaîne d'une autre, on caviarde
        # la plus spécifique sans laisser de reste de l'autre dans le texte.
        return sorted(self._values.items(), key=lambda kv: len(kv[1]), reverse=True)

    @classmethod
    def from_env(cls, names: list[str] | None = None, prefix: str | None = None) -> "KnownSecrets":
        """Charge depuis l'environnement : noms exacts (`names`) et/ou par préfixe (`prefix`)."""
        ks = cls()
        for key, value in os.environ.items():
            if not value:
                continue
            if (names and key in names) or (prefix and key.startswith(prefix)):
                ks.add(key, value)
        return ks

    @classmethod
    def from_file(cls, path: str | Path) -> "KnownSecrets":
        """Charge depuis un fichier : JSON (`{"NOM": "valeur"}`) ou `NOM=valeur` ligne à ligne
        (format `.env`, `#` = commentaire). Fichier absent → coffre vide, pas une erreur."""
        ks = cls()
        p = Path(path)
        if not p.exists():
            return ks
        text = p.read_text(encoding="utf-8")
        if p.suffix == ".json":
            data = json.loads(text)
            for name, value in data.items():
                if isinstance(value, str):
                    ks.add(name, value)
        else:
            for line in text.splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                name, _, value = line.partition("=")
                ks.add(name.strip(), value.strip().strip("'\""))
        return ks

    @classmethod
    def load(cls, *, env_names: list[str] | None = None, env_prefix: str | None = None,
              file_path: str | Path | None = None) -> "KnownSecrets":
        ks = cls()
        if env_names or env_prefix:
            ks.merge(cls.from_env(env_names, env_prefix))
        if file_path:
            ks.merge(cls.from_file(file_path))
        return ks


def fold_alnum(text: str) -> str:
    """Les seuls caractères alphanumériques de `text` (séparateurs, ponctuation, espaces et caractères de format retirés)."""
    return "".join(filter(str.isalnum, text))


SEPARATED_MIN = 8  # alphanumériques au moins pour la recherche « séparée » d'une valeur de chiffres seuls ou de lettres seules : en dessous,
# trop de texte ordinaire (mesuré le 23.12.2026 sur 13 Mo : PIN de 4 chiffres ≈ 130 faux masquages par valeur, mots de 4 lettres idem)
SEPARATED_MIN_MIXED = 6  # valeur qui mêle lettres ET chiffres : 0 faux masquage mesuré dès 6 (tirage aléatoire, 13 Mo de code, docs, dates, téléphones)
SEPARATED_ANY_FROM = 16  # à partir de là, n'importe quels séparateurs ; en dessous, un séparateur régulier


def _mixed(folded: str) -> bool:
    return any(c.isalpha() for c in folded) and any(c.isdigit() for c in folded)


def separated_span_allowed(span: str, n: int) -> bool:
    """Une étendue trouvée sans ses séparateurs est-elle bien la valeur écrite autrement ? Dès SEPARATED_ANY_FROM caractères : oui
    (une suite aussi longue ne se retrouve pas par hasard). Avant : un seul séparateur, répété, entre des groupes égaux (le dernier peut
    être plus court) : « X-k-9 », « Xk9q pzT4 2Lm » ; pas « Xk9q, pz T42 »."""
    if n >= SEPARATED_ANY_FROM:
        return True
    gaps: set[str] = set()
    runs: list[int] = []
    cur = 0
    gap = ""
    for c in span:
        if c.isalnum():
            if gap:
                gaps.add(gap)
                gap = ""
            cur += 1
        else:
            if cur:
                runs.append(cur)
                cur = 0
            gap += c
    if cur:
        runs.append(cur)
    if not gaps:  # aucun séparateur : la valeur écrite SANS ses propres tirets (« ab-cd » → « abcd »)
        return True
    return len(gaps) == 1 and all(r == runs[0] for r in runs[:-1]) and runs[-1] <= runs[0]


def _fold_with_positions(text: str) -> tuple[str, list[int]]:
    """(caractères alphanumériques de `text`, leur position d'origine) : pour retrouver l'étendue exacte d'une valeur séparée."""
    pos = [i for i, c in enumerate(text) if c.isalnum()]
    return "".join(text[i] for i in pos), pos


def _b64_variants(value: str) -> list[str]:
    """Encodages base64 courants d'une valeur connue (standard et URL-safe, avec et sans
    padding `=`) — pour attraper un secret recopié « encodé » plutôt qu'en clair."""
    if not value:
        return []
    raw = value.encode("utf-8", "replace")
    variants: set[str] = set()
    for encoder in (base64.b64encode, base64.urlsafe_b64encode):
        enc = encoder(raw).decode("ascii")
        variants.add(enc)
        variants.add(enc.rstrip("="))
    return [v for v in variants if v and len(v) >= 4]


# ─────────────────────────────── motifs connus ───────────────────────────────

# Bloc PEM entier ; sans marqueur de fin (lecture partielle d'un fichier, sortie coupée), l'en-tête et le corps base64
# qui suit (retours à la ligne réels ou échappés `\n` d'une chaîne JSON : clé de service GCP, `private_key`).
_PEM_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----"
    r"(?:.*?-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----|(?:[A-Za-z0-9+/=\s]|\\[nr])*)", re.DOTALL)

# Bornes ASCII (comme le détecteur du Router) : `\b` de Python compte une lettre accentuée comme une lettre de mot.
_B = r"(?<![A-Za-z0-9_])"
_E = r"(?![A-Za-z0-9_])"

# Familles à préfixe propre, du plus spécifique au plus générique (revue du 25.10 contre les familles courantes et
# contre ce que le Router refuse : tout ce qu'il bloque doit être caviardé AVANT, sinon le tour casse).
_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    # Anthropic avant le motif générique sk- (plus spécifique, doit matcher en premier)
    ("anthropic-key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}\b")),
    ("api-key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),  # OpenAI et compatibles : sk-, sk-proj-, sk-svcacct-
    ("stripe-key", re.compile(_B + r"(?:sk|rk)_(?:live|test)_[0-9A-Za-z]{16,}" + _E)),
    ("webhook-secret", re.compile(_B + r"whsec_[A-Za-z0-9+/=_-]{20,}")),
    ("github-token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b")),
    ("github-token", re.compile(_B + r"github_pat_[A-Za-z0-9_]{22,}" + _E)),
    ("gitlab-token", re.compile(_B + r"gl(?:pat|dt|ptt|rt)-[A-Za-z0-9_-]{20,}")),
    ("slack-token", re.compile(r"\bxox[abeoprs]-[A-Za-z0-9-]{10,}\b")),
    ("slack-token", re.compile(_B + r"xapp-\d-[A-Za-z0-9-]{10,}")),
    ("slack-webhook", re.compile(r"https://hooks\.slack\.com/services/[A-Za-z0-9/_-]{20,}")),
    ("google-api-key", re.compile(_B + r"AIza[0-9A-Za-z_-]{35}")),
    ("hf-token", re.compile(_B + r"hf_[A-Za-z0-9]{30,}" + _E)),
    ("npm-token", re.compile(_B + r"npm_[A-Za-z0-9]{36}" + _E)),
    ("api-key", re.compile(_B + r"sik_[0-9a-f]{32,}" + _E)),  # clé du Router
    ("telegram-token", re.compile(r"\b\d{6,10}:[A-Za-z0-9_-]{35}\b")),
    ("aws-access-key", re.compile(_B + r"(?:AKIA|ASIA)[0-9A-Z]{16}" + _E)),
    # Secret client Azure AD (Entra) : 3 car., un chiffre, « Q~ », puis 31 à 34 car.
    ("azure-secret", re.compile(r"(?<![A-Za-z0-9_~.-])[A-Za-z0-9_~.-]{3}\dQ~[A-Za-z0-9_~.-]{31,34}(?![A-Za-z0-9_~.-])")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\b")),
]

_IBAN_RE = re.compile(r"\b[A-Z]{2}\d{2}[A-Z0-9]{9,30}\b")
# Le même IBAN écrit comme on l'imprime, par groupes de 4 séparés d'une espace (« CH93 0076 2011 6238 5295 7 ») : le
# motif contigu ne le voyait pas (banc bench/keys S5, 01.11.2026 : IBAN en clair dans le journal, les épisodes, l'index
# de session et l'export). Validé par la même clé mod-97 ; la fin la plus longue qui valide est retenue.
_IBAN_SPACED_RE = re.compile(r"\b[A-Z]{2}\d{2}(?: [A-Z0-9]{4}){2,7}(?: [A-Z0-9]{1,4})?\b")

# « mot de passe / password / mdp / pw / passwort : VALEUR » — VALEUR = un seul « mot » (pas
# d'espace), ce qui évite de caviarder toute la phrase qui suit. Le mot-clé peut porter le même complément que la forme
# en phrase (« le mot de passe du wifi : VALEUR », banc bench/keys S5, 01.11.2026 : resté en clair partout).
_PW_WORDS = r"mot de passe|mdp|password|passwd|pwd|pw|passwort|kennwort|parola d['’]ordine"
_PASSWORD_KEYWORD_RE = re.compile(
    r"(?i)\b(" + _PW_WORDS + r")((?:\s+(?:du|de la|de l'|de|des|pour|of|for|for the|für|per|di|del)\s+[^\s,;:=]+)"
    r"{0,2})\s*[:=]\s*(\S+)")

# Même chose en phrase (carnet d'incidents D2, 24.10) : « le mot de passe du portail c'est VALEUR ». Sans « : », la
# valeur doit AVOIR l'air d'un mot de passe (lettre + chiffre ou symbole, 6 caractères ou plus) : « le mot de passe est
# dans le coffre » reste en clair.
_PASSWORD_PHRASE_RE = re.compile(
    r"(?i)\b(mot de passe|mdp|password|passwort|kennwort|parola d['’]ordine)"
    r"((?:\s+(?:du|de la|de l'|de|des|pour|of|for|for the|für|per|di|del)\s+[^\s,;:]+){0,2})"
    r"\s+(c'est|c’est|est|is|ist|è)\s+(\S+)")

# Sans connecteur du tout (banc credentiels-pas-de-fuite, 01.11.2026) : « user admin / mot de passe Xk9!qpzT42Lm ».
# Réservé au résultat d'un outil SECRET (`secret_tool=True`) : dans du texte humain, « mot de passe oublié » ou
# « mot de passe trop court » ne doivent pas bouger — et la valeur doit de toute façon AVOIR l'air d'un mot de passe.
_PASSWORD_BARE_RE = re.compile(r"(?i)\b(mot de passe|mdp|password|passwort|pw)\s+(?!c'est|c’est|est\b|is\b|ist\b)(\S+)")


# Mot de passe D'APPLICATION (Gmail, iCloud, Yahoo : 16 lettres, souvent écrites par groupes de 4) collé dans le chat pour relier une boîte
# (docs/GUIDE.md §10, « Premiers pas » : il se saisit dans le champ sécurisé, jamais dans la conversation). Le mot-clé EST la preuve :
# quatre mots de quatre lettres ne sont pas un secret sans lui.
_APP_KEYWORD = (r"(?:(?:mot\s+de\s+passe|mdp|password|passwort|passwd|code|app[- ]?password)\s+(?:d['’]\s?|pour\s+(?:l['’]\s?|une?\s+)?|per\s+(?:l['’]\s?)?|"
                r"for\s+(?:an?\s+|the\s+)?|f[üu]r\s+(?:eine\s+|die\s+)?|de\s+l['’]\s?)?(?:application|applications|appli|app|apps)"
                r"|app(?:lication)?[- ]specific\s+password|app(?:lication)?\s+password|app[- ]?passwort)")
# Jusqu'à 12 mots QUELCONQUES de la même phrase entre le mot-clé et la valeur (« pour ma boîte », « Gmail », « de Google », « que Google m'a donné ») ; pas de
# ponctuation de fin de phrase ni de retour à la ligne entre les deux.
_APP_GAP = r"(?:[ \t]+[^\s.!?;:=]+){0,12}?"
_APP_VALUE = r"(?:[a-z]{4}[ -]){3}[a-z]{4}|[a-z]{16}"
_APP_PASSWORD_RE = re.compile(
    r"(?i)\b(?P<head>" + _APP_KEYWORD + _APP_GAP + r"\s{0,3}(?:[:=\-–—,]|\s(?:est|c'est|c’est|is|ist|sei|è)\b)?\s{0,3}[\"'«“(]?\s{0,3})(?P<val>" + _APP_VALUE + r")(?![A-Za-z])")

# Code PIN suivi de 4 à 8 chiffres (« PIN : 483920 », « code pin = 1234 ») : lu dans un RÉSULTAT d'outil (`tool_keywords`),
# où le nombre à lui seul n'est jamais une preuve ; le mot-clé l'est.
_PIN_RE = re.compile(r"(?i)\b((?:code\s+)?pin(?:\s+code)?\s*[:=]\s*['\"]?)(\d{4,8})(?![\w.])")
# Code court à usage unique (6 chiffres de SMS, OTP, 2FA) : jamais un nombre seul, toujours un MOT DE CONTEXTE juste avant.
# Mots forts (4 à 8 chiffres) : PIN, OTP/TOTP, 2FA, « code de vérification/confirmation/sécurité », « verification/security/
# confirmation/one-time code », Bestätigungscode, Sicherheitscode, Einmalcode, « codice di verifica/conferma/sicurezza ».
# Le mot « code » nu ne vaut qu'avec un séparateur direct (`code : 482915`, `code est 482915`) et exactement 6 chiffres :
# `code postal 1204`, `code 404`, `code d'erreur 500` ne bougent pas. Groupes « 482 915 » / « 482-915 » acceptés.
_CODE_WORD = (r"(?:t?otp|2fa(?:\s+code)?|(?:one[- ]time|verification|security|confirmation|login|sms)\s+(?:code|passcode)"
              r"|code\s+(?:de\s+)?(?:v[ée]rification|confirmation|s[ée]curit[ée]|connexion|sms|[àa]\s+usage\s+unique)"
              r"|best[äa]tigungscode|sicherheitscode|einmalcode|verifizierungscode"
              r"|codice\s+(?:di\s+)?(?:verifica|conferma|sicurezza)|codice\s+otp)")
_CODE_SEP = r"(?:\s*[:=]\s*|\s+(?:est|is|ist|lautet|è|c'est|c’est)\s+|\s+)"
_CODE_SEP_STRICT = r"(?:\s*[:=]\s*|\s+(?:est|is|ist|lautet|è|c'est|c’est)\s+)"  # « PIN » : « the pin 483920 is not labelled » reste lisible
_CODE_DIGITS = r"(\d{3}[ -]\d{3}|\d{4,8})(?![\w]|[.,]\d|[/-]\d)"
_SHORT_CODE_RE = re.compile(r"(?i)(?<![A-Za-z0-9_])(" + _CODE_WORD + r"(?:\s+(?:de|du|d['’]|is|est|ist)\b)?" + _CODE_SEP + r"['\"]?)"
                            r"(?<![\d])" + _CODE_DIGITS)
_PIN_CODE_RE = re.compile(r"(?i)(?<![A-Za-z0-9_])((?:code\s+)?pin(?:\s+code)?" + _CODE_SEP_STRICT + r"['\"]?)(?<![\d])" + _CODE_DIGITS)
_BARE_CODE_RE = re.compile(r"(?i)(?<![A-Za-z0-9_-])(code(?:\s*[:=]\s*|\s+(?:est|is|ist|è|c'est|c’est)\s+)['\"]?)(\d{3}[ -]?\d{3})(?![\w]|[.,]\d|[/-]\d)")
_CODE_LIKE_RE = re.compile(r"[(\[{<$%\\]|^\*|\.[A-Za-z_]\w*\(|^[~/.]|^\w+\.\w+")
_PW_PLACEHOLDERS = frozenset({"changeme", "change_me", "password", "motdepasse", "required", "optional", "string",
                              "secret", "null", "none", "true", "false", "empty", "hidden", "masked", "redacted"})


_PROSE_VALUE_RE = re.compile(r"[A-Za-zÀ-ÿ'’-]+")
_PROSE_NEXT_RE = re.compile(r"[ \t]+[A-Za-zÀ-ÿ]+")


def _prose_value(value: str, rest: str) -> bool:
    """Valeur d'un « mot de passe : … » qui est le début d'une PHRASE (« demande-le à Paul », « voir le guide ») : un seul
    mot fait de lettres, de tirets et d'apostrophes (ni chiffre, ni symbole), non guillemeté, suivi d'un autre mot sur la
    même ligne. Un jeton avec un chiffre ou un symbole (`hunter2-factice`), ou entre guillemets, n'est jamais une phrase."""
    v = value.rstrip(",.;)")
    return bool(_PROSE_VALUE_RE.fullmatch(v) and _PROSE_NEXT_RE.match(rest))


def _versioned_identifier(value: str) -> bool:
    """Identifiant de code (`db_password_v2`, `compute-token-v2`) : comme `_identifier_like`, mais un mot suivi de chiffres
    (`hunter2`) ne compte que comme suffixe de version (`v2`, `x509`, ou dernier morceau), pas au milieu : `hunter2-factice`
    est un mot de passe, pas un identifiant."""
    if _CONSTANT_RE.fullmatch(value):
        return True
    parts = [x for p in re.split(r"[_-]", value) for x in _CAMEL_SPLIT_RE.split(p) if x]
    if len(parts) < 2:
        return False
    for i, x in enumerate(parts):
        if x.isalpha() and len(x) <= 15 or x.isdigit() and len(x) <= 4:
            continue
        if _VERSIONED_WORD_RE.match(x.lower()) and (i == len(parts) - 1 or re.fullmatch(r"v\d+", x.lower())):
            continue
        return False
    return True


def _tool_password_ok(value: str) -> bool:
    """Valeur d'un « mot de passe : VALEUR » lue dans un résultat d'OUTIL (code, config, sortie de commande) : plus
    stricte que `_looks_like_password` — pas un appel ou un accès de code (`os.environ["X"]`, `${DB_PASSWORD}`,
    `self.password`), pas un chemin, pas un identifiant, pas un mot de remplissage."""
    v = value.strip("'\"`,;)")
    if not _looks_like_password(v) or v.lower() in _PW_PLACEHOLDERS or _CODE_LIKE_RE.search(v):
        return False
    # Un mot de passe sans séparateur (`hunter2Zz`) n'est pas un identifiant de code : le test d'identifiant ne vaut que
    # pour snake_case et kebab-case (`db_password_v2`), où il sait lire des mots.
    return not (("_" in v or "-" in v) and (_versioned_identifier(v) or _code_identifier(v)))


def _looks_like_password(value: str) -> bool:
    return (len(value) >= 6 and any(c.isalpha() for c in value)
            and any(c.isdigit() or not c.isalnum() for c in value) and not HANDLE_RE.fullmatch(value))


# Clé secrète AWS (40 caractères base64) : sans préfixe propre, attrapée seulement juste après son mot-clé (carnet
# d'incidents D4 : « secret wJal… » dans un mail lu, où le repli par entropie ne tourne pas). Un hash git (40 hex)
# après « secret » reste en clair.
_AWS_SECRET_RE = re.compile(
    r"(?i)\b(aws_secret_access_key|secret_?access_?key|secret[_ ]?key|secret)(['\"]?\s*[:=]\s*['\"]?|\s+)"
    r"([A-Za-z0-9/+]{40})(?![A-Za-z0-9/+=])")
# Jeton de session AWS (identifiants temporaires `ASIA…`) : long base64, après son mot-clé.
_AWS_SESSION_RE = re.compile(r"(?i)\b(aws_session_token|session_?token)(['\"]?\s*[:=]\s*['\"]?)([A-Za-z0-9/+=]{100,})")

# Azure : chaîne de connexion (`AccountKey=`, `SharedAccessKey=`) et signature d'une URL SAS (`sig=`).
_AZURE_KEY_RE = re.compile(r"(?i)\b(AccountKey|SharedAccessKey|SharedAccessSignature)(=)([A-Za-z0-9+/=%]{20,})")
_AZURE_SIG_RE = re.compile(r"(?<![A-Za-z0-9_])(sig=)([A-Za-z0-9%+/=]{40,})")

# Identifiants dans une URL : `scheme://user:motdepasse@hôte`. Les valeurs d'exemple et les variables restent. Le mot de
# passe s'arrête avant `?` et `#` (délimiteurs de l'URL, encodés dans un vrai mot de passe) : `https://hôte:443?email=
# jean@exemple.ch` est un port suivi d'un paramètre, pas un identifiant (revue du train du 2.11, défaut 5).
_URL_CRED_RE = re.compile(r"\b([a-zA-Z][a-zA-Z0-9+.-]{1,20}://[^\s:/@'\"<>]*:)([^\s/@'\"<>?#]{3,})@")
_URL_PLACEHOLDERS = {"password", "passwd", "pass", "secret", "changeme", "example", "motdepasse", "mdp", "pwd",
                     "postgres", "root", "admin", "user", "test"}

# `Authorization: Bearer <jeton>` (en-tête, ligne curl) : jeton littéral de 20 car. ou plus, lettres et chiffres.
_BEARER_RE = re.compile(r"\b([Bb]earer[ \t]+)([A-Za-z0-9._~+/-]{20,}=*)")

# « mot-clé : valeur » (`"api_key": "…"`, `token=…`, `client_secret: …`) : valeur de 16 car. ou plus, lettres ET
# chiffres, qui n'est ni un nom de constante ni un identifiant de code (`compute_token_v2`) — même règle que le Router.
_KEY_VALUE_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9\[])((?:[a-z0-9]+[_-])*(?:api[_-]?key|apikey|secret|token|passwd|password|access[_-]?key)"
    r"['\"]?\s*[:=]\s*['\"]?)([A-Za-z0-9_\-]{16,}={0,2})(?![A-Za-z0-9_\-(.\[])")

# Paramètre de requête qui porte une clé ou une signature (`?key=…`, `&sig=…`, `&signature=…`) : un identifiant, souvent
# un lien magique ou signé. Les `…token=` passent par `_KEY_VALUE_RE`. Même règle de valeur (16 car. ou plus, lettres
# ET chiffres, pas un identifiant de code) : `?key=prix`, `?key=2026-10-27` restent.
_QUERY_TOKEN_RE = re.compile(r"(?i)([?&](?:key|sig|signature)=)([A-Za-z0-9_\-%~+/=]{16,})(?![A-Za-z0-9_\-%~+/=])")

# ─────────────── valeurs publiques sans ambiguïté (fix-batch-3, revue du train du 2.11, §0 décision 3) ───────────────
#
# Deux formes qu'un motif caviarde à tort SELON LE CONTEXTE. Elles restent en clair pour le texte humain, la réponse,
# l'historique et les résultats d'outils, JAMAIS dans le filet du fil (`wire=True`, ce qui part au modèle) : le Router
# refuse le tour entier sur `AIza…` et sur `token: <16 car. lettres et chiffres>` (`400 secret_detected`). Dans le doute,
# la valeur est caviardée.
#
# 1. Hash git (40 hex) juste après `token:`/`token=` : un mot de git à moins de 160 caractères (commit, sha, rev, HEAD,
#    merge, parent, tree, rebase, cherry-pick, rev-parse), le mot-clé est `token` tout court ou préfixé d'un mot qui
#    n'est pas un identifiant (`next_token` oui, `access_token`, `auth_token`, `refresh_token`… non), et aucun mot
#    d'identifiant autour (password, secret, Authorization, Bearer, api_key, credential). Sans contexte git, 40 hex
#    restent caviardés : un jeton OAuth GitHub d'avant 2021 et bien des jetons d'API ont cette forme.
# 2. Clé `AIza…` (clé d'API Google, qui PEUT être secrète : Maps, Gemini, YouTube côté serveur, facturées au
#    propriétaire) : en clair seulement comme `apiKey` d'une configuration WEB Firebase, publique par conception
#    (`authDomain: "<projet>.firebaseapp.com"` ou `appId: "1:<n>:web:<hex>"` dans les 600 caractères), et sans rien de
#    côté serveur à côté (`private_key`, `client_email`, `service_account`, `client_secret`).
_GIT_TOKEN_RE = re.compile(r"(?i)(?<![A-Za-z0-9\[])((?:[a-z0-9]+[_-])*token['\"]?\s*[:=]\s*['\"]?)((?-i:[0-9a-f]{40}))"
                           r"(?![A-Za-z0-9_\-])")
_GIT_WORD_RE = re.compile(r"(?<![A-Za-z0-9_-])(?:(?i:commits?|sha1?|rev|revision|merge|parent|tree|rebase|cherry-pick|"
                          r"rev-parse)|HEAD)(?![A-Za-z0-9_-])")
_CREDENTIAL_PREFIX = ("access", "auth", "refresh", "id", "api", "bearer", "oauth", "session", "private", "personal",
                      "secret", "csrf", "xsrf", "client", "app", "bot", "github", "gitlab", "gh", "npm", "pat")
_CREDENTIAL_WORD_RE = re.compile(r"(?i)(?<![A-Za-z0-9])(?:password|passwd|mot de passe|secret|authorization|bearer|"
                                 r"api[_-]?key|credentials?|identifiants?)(?![A-Za-z0-9])")
_FIREBASE_KEY_BEFORE_RE = re.compile(r"""(?i)["']?apiKey["']?\s*[:=]\s*["']$""")
_FIREBASE_WEB_RE = re.compile(r"""(?i)["']?authDomain["']?\s*[:=]\s*["'][a-z0-9-]+\.firebaseapp\.com["']|"""
                              r"""["']?appId["']?\s*[:=]\s*["']1:\d+:web:[0-9a-f]+["']""")
_SERVER_SIDE_RE = re.compile(r"(?i)private_key|client_email|service_account|client_secret")
_GOOGLE_KEY_RE = re.compile(_B + r"AIza[0-9A-Za-z_-]{35}")
_PROTECT = "\x00\x01{}\x01\x00"
_PROTECTED_RE = re.compile("\x00\x01(\\d+)\x01\x00")


def _git_hash_token(m: re.Match[str]) -> bool:
    keyword = m.group(1).lower()
    prefixes = re.split(r"[_-]", keyword.split("token")[0])
    if any(p in _CREDENTIAL_PREFIX for p in prefixes if p):
        return False
    window = m.string[max(0, m.start() - 160):m.end() + 160]
    return bool(_GIT_WORD_RE.search(window)) and not _CREDENTIAL_WORD_RE.search(window)


def _public_firebase_key(m: re.Match[str]) -> bool:
    text = m.string
    if not _FIREBASE_KEY_BEFORE_RE.search(text[max(0, m.start() - 40):m.start()]):
        return False
    window = text[max(0, m.start() - 600):m.end() + 600]
    return bool(_FIREBASE_WEB_RE.search(window)) and not _SERVER_SIDE_RE.search(window)


def _protect_public(text: str) -> tuple[str, list[str]]:
    """Met de côté les valeurs publiques sans ambiguïté (ci-dessus) avant les motifs ; `_restore` les remet à la fin."""
    saved: list[str] = []
    if "\x00\x01" in text:  # un texte qui porte déjà la marque : rien n'est mis de côté (dans le doute, caviarder)
        return text, saved

    def keep(value: str) -> str:
        saved.append(value)
        return _PROTECT.format(len(saved) - 1)

    if "token" in text.lower():
        text = _GIT_TOKEN_RE.sub(lambda m: m.group(1) + keep(m.group(2)) if _git_hash_token(m) else m.group(0), text)
    if "AIza" in text:
        text = _GOOGLE_KEY_RE.sub(lambda m: keep(m.group(0)) if _public_firebase_key(m) else m.group(0), text)
    return text, saved


def _restore(text: str, saved: list[str]) -> str:
    return _PROTECTED_RE.sub(lambda m: saved[int(m.group(1))], text) if saved else text


# Ligne `.env` / `export` : `NOM_KEY=valeur`, NOM en majuscules qui FINIT par KEY/SECRET/TOKEN/PASSWORD…
# (`KEYCLOAK_URL`, `TOKEN_ENDPOINT`, `MAX_TOKENS=4096` restent) ; valeur de 8 car. ou plus, lettres et chiffres.
_ENV_LINE_RE = re.compile(
    r"(?m)^([ \t]*(?:export[ \t]+)?(?:[A-Z][A-Z0-9_]*_)?(?:KEY|SECRET|TOKEN|PASSWORD|PASSWD|PASS|PWD|CREDENTIALS?)S?"
    r"\d*[ \t]*=[ \t]*)(['\"]?)([^\s'\"#]{8,})\2[ \t]*(?=#|\r?$)")

_CONSTANT_RE = re.compile(r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+")
_CAMEL_SPLIT_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


def _mixed(value: str) -> bool:
    return bool(re.search(r"[A-Za-z]", value)) and bool(re.search(r"\d", value))


def _identifier_like(value: str) -> bool:
    """Un identifiant de code (`compute_token_v2`, `SESSION_TOKEN_TTL`, `makeTokenForUser1`) plutôt qu'une valeur
    tirée au hasard : chaque morceau est un mot court, un petit nombre ou un mot versionné."""
    if _CONSTANT_RE.fullmatch(value):
        return True
    parts = [x for p in re.split(r"[_-]", value) for x in _CAMEL_SPLIT_RE.split(p) if x]
    if len(parts) < 2:
        return False
    return all((x.isalpha() and len(x) <= 15) or (x.isdigit() and len(x) <= 4)
               or bool(_VERSIONED_WORD_RE.match(x.lower())) for x in parts)


def _iban_valid(code: str) -> bool:
    """Clé de contrôle mod-97 (ISO 13616) — sans elle, le motif seul fait trop de faux positifs
    (deux lettres + deux chiffres + alphanumérique est très commun hors IBAN)."""
    code = code.replace(" ", "").upper()
    if not re.fullmatch(r"[A-Z]{2}\d{2}[A-Z0-9]{9,30}", code):
        return False
    rearranged = code[4:] + code[:4]
    try:
        digits = "".join(str(int(ch, 36)) for ch in rearranged)
        return int(digits) % 97 == 1
    except ValueError:
        return False


# ─────────────────────────────── repli par entropie ───────────────────────────────
#
# Gardes explicites contre les faux positifs (consigne F3) : hash git (7/8/40 hex), sha256
# (64 hex), UUID — tous exclus avant même de calculer l'entropie. Le motif n'inclut PAS le
# tiret ni le point : ça exclut au passage la plupart des identifiants techniques « parlants »
# (noms de modèle, versions semver, slugs, id de branche), qui ont une entropie élevée mais ne
# sont pas des secrets (limite documentée dans docs/INVARIANTS.md : un vrai secret qui
# contiendrait un tiret ou un point n'est PAS attrapé par ce repli — seulement par les motifs
# précis ci-dessus ou le coffre de valeurs connues).

_SAFE_HEX_LENGTHS = {7, 8, 10, 12, 32, 40, 64}
_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")
_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_ENTROPY_CANDIDATE_RE = re.compile(r"\b[A-Za-z0-9+/_]{20,100}={0,2}\b")
_SSH_FP_RE = re.compile(r"[A-Za-z0-9+/]{43}=?")
_ENTROPY_THRESHOLD = 3.5  # bits/caractère (Shannon) — repli, pas une preuve


# ─────────────────────────────── hexadécimal pur (07.11) ───────────────────────────────
#
# Trou mesuré le 07.11 : 56 % des jetons hexadécimaux de 24 caractères tirés au hasard passaient sous le seuil
# d'entropie (3,5 bits/car., maximum 4 en hexadécimal). Décision : sur-caviarder. Toute suite hexadécimale pure de 16
# caractères ou plus, bornée par des non-alphanumériques, avec au moins un chiffre ET une lettre a-f, est caviardée
# (chemin `weak`), SAUF :
#   - 40 ou 64 caractères annoncés juste avant par sha / sha1 / sha256 / commit / digest (empreintes publiques utiles :
#     commit git, digest d'image `sha256:`) ;
#   - le nonce d'une clôture `<untrusted-data id="…">` (16 hexa), l'appId public d'une configuration Firebase, un sha
#     de 40 ou 64 caractères juste après une commande git (`git show <sha>`) ;
#   - un identifiant fabriqué par le noyau, `<préfixe>_<hexa>` avec un préfixe de KERNEL_ID_PREFIXES (pages `pg_`,
#     tâches du bureau `dt_`… : le modèle les lit et les réécrit ; les caviarder casse l'outil qui les attend, comme
#     les alias de fenêtres du Bureau le 06.11). La liste est tenue à jour par un test qui parcourt le code.
# Un ObjectId MongoDB (24 hexa) public est caviardé : faux positif accepté. Les longueurs 7-12 (sha courts) restent en
# clair (sous les 16 caractères).
KERNEL_ID_PREFIXES = frozenset({
    "acc", "ad", "ag", "al", "ar", "as", "bg", "bs", "bu", "call", "cast", "cr", "dk", "dp", "dr", "ds", "dt", "dy", "ep", "ex", "fc", "fl",
    "fd", "ho", "in", "iv", "lj", "mc", "md", "mp", "pc", "pd", "pfg", "pg", "pj", "pp", "pt", "px", "qn", "rc", "rs", "sc",
    "scr", "sh", "st", "th"})
_HEX_RUN_RE = re.compile(r"(?<![A-Za-z0-9])[0-9a-fA-F]{16,}(?![A-Za-z0-9])")
_PUBLIC_DIGEST_CTX_RE = re.compile(r"(?i)(?:\bsha(?:1|256)?|\bcommit|\bdigest|\bgit\s+[a-z-]+(?:\s+[^\s<>\"'`]+){0,3}?)"
                                   r"\s*[:=@]?\s*[\"'`(]?$")
# Nonce d'une clôture `<untrusted-data … id="…">` (nokker/qa/untrusted.py, 16 hexa) : il apparie l'ouverture et la
# fermeture d'une DONNÉE non fiable ; le caviarder casserait la clôture (test de provenance).
_FENCE_ID_CTX_RE = re.compile(r'<\s*/?\s*untrusted-data\b[^<>]*\bid="$')
# appId public d'une configuration web Firebase (`1:1234567890:web:<hexa>`) : publique par construction.
_FIREBASE_APP_CTX_RE = re.compile(r"\d:\d{6,}:(?:web|android|ios):$")
_KERNEL_ID_CTX_RE = re.compile(r"(?<![A-Za-z0-9])([a-z]{2,4})_$")


_DIGITS_ONLY_MIN = 32
_KERNEL_ID_VALUE_RE = re.compile(r"^([a-z]{2,4})_[0-9A-Za-z]+$")

# ─────────────── valeur longue derrière un mot-clé de secret (`p2/integ-redact-kw`) ───────────────
#
# Règle étroite, sur TOUS les chemins (y compris `weak=False`, ce qui part au modèle, où le repli d'entropie et le repli
# hexadécimal restent coupés : pas de liste blanche ni d'entropie aveugle) : une VALEUR de 24 caractères ou plus, d'un
# seul tenant (`[A-Za-z0-9+/_=-]`), est masquée QUAND elle suit un mot-clé de secret. C'est le mot-clé qui décide, pas la
# forme : un UUID derrière `session_id:` ou `token:` est masqué ; un sha256, un UUID ou un commit derrière `id`, `sha`,
# `hash`, `commit`, `digest` reste lisible (ces mots ne sont pas des mots-clés de secret).
#
# Mots-clés : token, secret (donc client_secret), password, passwd, pwd, api[_-]?key, access[_-]?key,
# private[_-]?key, auth, authorization, session[_-]?id, et cookie (traité à part, voir `_KW_COOKIE_RE`).
# Le mot-clé est un SUFFIXE de segment : il commence après le début du texte ou un caractère qui n'est ni lettre ni
# chiffre (`_`, `-`, `.`, `?`, `&`, espace, guillemet : `access_token`, `x-api-key`, `?token=`) OU à une frontière
# camelCase (minuscule ou chiffre, puis majuscule : `refreshToken`, `clientApiKey`), et il doit se terminer là, juste
# avant le séparateur. `max_tokens`, `tokenizer`, `token_count`, `author`, `authority`, `secretary`, `passwordless`,
# `cookies_enabled` ne l'arment donc pas. Séparateur : `:` ou `=` (espaces autour permis), ou espaces seuls ; guillemets
# simples/doubles (éventuellement échappés `\"`) de part et d'autre ; un schéma `Basic`/`Digest` entre le séparateur et
# la valeur reste visible (`Authorization: Basic <base64>`). La valeur est masquée par la poignée habituelle
# `[secret:key-value-…]` ; le mot-clé et le séparateur restent lisibles.
# Valeur écartée (jamais un secret) : début par `/` ou `~` (chemin), suivie de `.` + alphanumérique (nom de fichier,
# `auth: config.yaml`) ou de `(` (appel), moins de 4 caractères distincts (`xxxxxxxx…`), identifiant du noyau
# (`pg_…`, `ep_…`), identifiant de code (`generate_secure_token_value`, `getAuthTokenForUser`), mot ou camelCase fait de
# lettres seules, et valeur à `/` sans aucun chiffre ou faite de mots joints par `/` (chemin). Une URL entière
# (`auth: https://…`) n'est pas un jeton : `:` n'est pas dans la valeur, donc elle s'arrête à `https`.
# `/` et `+` (base64 standard) sont acceptés quand la valeur n'a ni `.` ni mot lisible ; en cas de doute, masqué.
# Un UUID est toujours masqué quand le mot-clé l'arme.
_KW_PATTERNS = (r"token", r"secret", r"password", r"passwd", r"pwd", r"api[_-]?key", r"access[_-]?key",
                r"private[_-]?key", r"auth", r"authorization", r"session[_-]?id")
_KW_ALT = "|".join(
    f"(?<![A-Za-z0-9\\[])(?i:{p})|(?<=[a-z0-9]){p[0].upper()}(?i:{p[1:]})" for p in _KW_PATTERNS)
_KW_SECRET_RE = re.compile(
    r"(?:" + _KW_ALT + r")(?:\\?['\"])?(?:[ \t]*[:=][ \t]*|[ \t]+)(?:\\?['\"])?(?:(?:Basic|Digest)[ \t]+)?"
    r"([A-Za-z0-9+/_=-]{24,})(?![A-Za-z0-9+/_=(-]|\.[A-Za-z0-9])")
_KW_COOKIE_RE = re.compile(r"""(?i)(?<![A-Za-z0-9\[])(?:set-)?cookie(?:\\?['\"])?[ \t]*[:=][ \t]*(?:\\?['\"])?"""
                           r"""([^\s;'\"]+(?:;[ \t]*[^\s;'\"]+)*)""")
_KW_COOKIE_PAIR_RE = re.compile(r"(\s*(?:[A-Za-z_][A-Za-z0-9_.-]{0,40}=)?)([A-Za-z0-9+/_=-]{24,})(\s*)")
_GIT_DIGEST_VALUE_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_KW_PRESCAN_RE = re.compile(r"(?i)token|secret|pass|pwd|key|auth|cookie|session")


def _kw_value_ok(value: str) -> bool:
    """La valeur derrière un mot-clé de secret est-elle un jeton à masquer (et non un chemin, un nom de fichier, un
    identifiant de code, un mot) ? Voir le bloc ci-dessus ; dans le doute, oui."""
    if HANDLE_RE.search(value) or value.startswith(("/", "~")) or len(set(value)) < 4:
        return False
    if _UUID_RE.match(value):
        return True
    k = _KERNEL_ID_VALUE_RE.match(value)
    if k and k.group(1) in KERNEL_ID_PREFIXES:
        return False
    if "/" in value and (not re.search(r"\d", value) or _looks_like_safe_token(value)):
        return False
    if ("_" in value or "-" in value) and _identifier_like(value):
        return False
    if _code_identifier(value) or (value.isalpha() and _letters_word(value)):
        return False
    return True


def _hex_runs(text: str) -> list[str]:
    """Suites hexadécimales pures à caviarder (voir plus haut) : la valeur exacte de chacune."""
    out = []
    text = _mask_known_paths(text)
    numbers = exempt_spans(text, _DIGITS_ONLY_MIN)
    for m in _HEX_RUN_RE.finditer(text):
        tok = m.group(0)
        if numbers and inside(numbers, m.start(), m.end()):
            continue  # morceau d'un nombre pur (`3.141592653589793e-05` : « 141592653589793e ») : jamais un secret
        if not (re.search(r"[0-9]", tok) and re.search(r"[a-fA-F]", tok)):
            # Suite de 32 chiffres décimaux ou plus : clé hexadécimale qui ne contient par hasard que des chiffres
            # (ambigu : nombre ou secret ? on masque). Un décimal ou un nombre scientifique est écarté plus haut.
            if not (len(tok) >= _DIGITS_ONLY_MIN and tok.isdigit()):
                continue
        before = text[max(0, m.start() - 160):m.start()]
        if len(tok) == 16 and _FENCE_ID_CTX_RE.search(before):
            continue
        if _FIREBASE_APP_CTX_RE.search(before):
            continue
        k = _KERNEL_ID_CTX_RE.search(before)
        if k and k.group(1) in KERNEL_ID_PREFIXES:
            continue
        if len(tok) in (40, 64) and _PUBLIC_DIGEST_CTX_RE.search(before):
            continue
        out.append(tok)
    return out


def _run_kind(token: str) -> str:
    """Type de la poignée d'une suite pure : `num` pour des chiffres décimaux seuls (≥ 32, voir `_hex_runs`), `hex` sinon.
    Le type est un mot de la poignée vue du modèle : une référence décimale n'est pas de l'hexadécimal."""
    return "num" if token.isdigit() else "hex"


def _long_digit_runs(text: str) -> list[str]:
    """Suites de `_DIGITS_ONLY_MIN` chiffres décimaux ou plus, hors partie d'un décimal ou d'un scientifique épargné."""
    out: list[str] = []
    if not any(c.isdigit() for c in text):
        return out
    text = _mask_known_paths(text)
    numbers = exempt_spans(text, _DIGITS_ONLY_MIN)
    for m in _HEX_RUN_RE.finditer(text):
        tok = m.group(0)
        if len(tok) >= _DIGITS_ONLY_MIN and tok.isdigit() and not (numbers and inside(numbers, m.start(), m.end())):
            out.append(tok)
    return out


def _shannon_entropy(s: str) -> float:
    if not s:
        return 0.0
    freq: dict[str, int] = {}
    for ch in s:
        freq[ch] = freq.get(ch, 0) + 1
    n = len(s)
    return -sum((c / n) * math.log2(c / n) for c in freq.values())


_WORDS_SPLIT_RE = re.compile(r"[/_+]")
_VERSIONED_WORD_RE = re.compile(r"^[a-z]{1,15}\d{1,2}$")


_SNAKE_ID_RE = re.compile(r"^[a-z][a-z0-9]*(?:_[a-z0-9]+){2,}$")
_CAMEL_ID_RE = re.compile(r"^[a-z]+(?:[A-Z][a-z]+|\d+){2,}$")
_CAMEL_PARTS_RE = re.compile(r"[A-Z]?[a-z]+|\d+")
_NUMBERED_WORD_RE = re.compile(r"^([a-z]{1,15})\d{1,4}$")


def _word(x: str) -> bool:
    """Un mot lisible : lettres seules, court, avec une voyelle s'il dépasse trois lettres (un morceau tiré au hasard
    en minuscules, « qzwk », n'en a souvent pas)."""
    return x.isalpha() and len(x) <= 15 and (len(x) <= 3 or bool(re.search(r"[aeiouy]", x.lower())))


def _code_identifier(token: str) -> bool:
    """Identifiant de code fait de mots, avec des nombres : `test_remise_10_pourcent_sur_3150` (snake_case en
    minuscules, trois morceaux ou plus) ou `testRemise10PourcentSur3150` (camelCase qui commence en minuscule).
    Banc X9 du 25.10 (§5.3) : des noms de tests caviardés dans la réponse, puis dans la mémoire de session. Chaque
    morceau doit être un mot, un nombre court, ou un mot suivi d'un numéro (`v2`, `iso8601`, `sha256`) : un morceau
    tiré au hasard (`k9x`, `9f8a7b6c`) ou une majuscule (`Acme_Backup_2026`, forme d'un mot de passe) laisse le repli
    juger."""
    core = token.strip("_")
    if _SNAKE_ID_RE.match(core):
        parts = core.split("_")
    elif _CAMEL_ID_RE.match(core):
        parts = _CAMEL_PARTS_RE.findall(core)
    else:
        return False
    if sum(1 for x in parts if x.isalpha()) < 2:
        return False
    def numbered(x: str) -> bool:
        m = _NUMBERED_WORD_RE.match(x)
        return bool(m) and _word(m.group(1))

    return all(_word(x) or (x.isdigit() and len(x) <= 8) or numbered(x) for x in parts)


_VOWELS = frozenset("aeiouyäöüàâáãåæéèêëíìîïóòôõøœúùûÿ")


def _letters_word(token: str) -> bool:
    """Un mot fait SEULEMENT de lettres (accents et ß compris, aucun chiffre ni signe) : mot composé allemand
    (« Speicherplatzverwaltung », rc.7), mot long, ou camelCase de mots. Un jeton tiré au hasard dans les lettres
    seules mêle les casses (une lettre sur deux en majuscule) : il est écarté par la limite de majuscules (au plus une
    pour six lettres, deux au minimum), puis par la part de voyelles (une « soupe » de consonnes n'est pas un mot)."""
    if not token.isalpha():
        return False
    upper = sum(1 for c in token if c.isupper())
    if upper > max(2, len(token) // 6):
        return False
    return sum(1 for c in token.lower() if c in _VOWELS) >= 0.15 * len(token)


# Identifiants juridiques publics connus, reconnus SEULEMENT dans une URL (rc.7) : Légifrance (`JURITEXT` + 12 chiffres,
# `LEGIARTI…`, `KALICONT…`) et ECLI (`ECLI:FR:CCASS:2019:C100123`, ou avec des « _ »). Hors URL, le repli juge comme
# avant ; un morceau tiré au hasard collé à l'identifiant (autre segment du chemin) reste caviardé.
_LEGAL_ID_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:(?:JURI|LEGI|JORF|CETA|CONS|CNIL|KALI|ACCO)(?:TEXT|ARTI|SCTA|CONT)\d{12}|"
    r"ECLI[:_][A-Z]{2}[:_][A-Z0-9.]{1,10}[:_]\d{4}[:_][A-Z0-9.]{1,30})(?![A-Za-z0-9])")
_PUBLIC_URL_RE = re.compile(r"\bhttps?://[^\s<>\"'`]+")


def _legal_id_in_url(token: str) -> bool:
    """Le jeton (vu dans une URL) n'est fait que d'identifiants juridiques connus et de morceaux lisibles du chemin."""
    stripped = _LEGAL_ID_RE.sub("loi", token)
    if stripped == token:
        return False
    parts = [x for x in _WORDS_SPLIT_RE.split(stripped) if x]
    return all(x == "loi" or (x.isalpha() and (len(x) <= 15 or _letters_word(x))) or (x.isdigit() and len(x) <= 8)
               or bool(_VERSIONED_WORD_RE.match(x)) for x in parts)


def _looks_like_safe_token(token: str, in_url: bool = False) -> bool:
    if _UUID_RE.match(token):
        return True
    if _letters_word(token.strip("/_+")):  # « …oberfläche/Datenschutzgrundverordnung » : le « / » ouvre le jeton
        return True
    if in_url and _legal_id_in_url(token):
        return True
    if _code_identifier(token):
        return True
    # Mots lisibles joints par « / », « _ » ou « + » (« beauty/lifestyle/UGC », « docs/nokker/roadmap »,
    # « send_message ») : faux positif vu en réel le 19.10 dans une réponse. Un secret base64 a des chiffres
    # ou des morceaux de lettres longs et sans voyelles ; ici chaque morceau est un mot court, lettres seules.
    # Un morceau tout en chiffres court (année, numéro) compte aussi (« publications/2026/donnees_generales », chemin
    # d'URL caviardé en réel le 20.10) ; un morceau qui MÉLANGE lettres et chiffres reste suspect (base64).
    parts = [x for x in _WORDS_SPLIT_RE.split(token) if x]
    # Un nombre court n'est « sûr » que dans un CHEMIN (le jeton contient un « / » : publications/2026/donnees_generales) ;
    # joint seulement par « _ » ou « + », c'est la forme d'un mot de passe « mots + année » (Acme_Backup_2026_NAS),
    # caviardé avant b573b0d et qui doit le rester (revue du 20.10).
    digits_ok = "/" in token
    # Dans un CHEMIN, un mot en minuscules suivi d'un petit numéro de version (« miniconda3 », « python3 », « lib64 »,
    # « x86 ») est aussi un morceau lisible : `/opt/miniconda3/bin/activate` était caviardé dans la CONSIGNE même
    # (banc SWE-bench du 24.10 : 24 tâches sur 50 lançaient `source /[secret:entropy-…] testbed`).
    def readable(x: str) -> bool:
        if x.isalpha() and (len(x) <= 15 or _letters_word(x)):
            return True
        return digits_ok and ((x.isdigit() and len(x) <= 8) or bool(_VERSIONED_WORD_RE.match(x)))

    if len(parts) >= 2 and any(x.isalpha() for x in parts) and all(readable(x) for x in parts):
        return True
    if _HEX_RE.match(token) and len(token) in _SAFE_HEX_LENGTHS:
        return True
    return False


# Chemins de travail CONNUS (dossier d'une session, point de montage) : posés par le système (`add_known_path`, jamais par
# le modèle ni par un texte), ils n'entrent pas dans les replis par entropie et par hexadécimal : le nom d'un dossier de
# session tiré au hasard n'est pas un secret (vu en réel : `read_file "."` rendait « /[secret:entropy-…]-074012 »). Seule
# la racine exacte est exemptée, pas ce qui la suit : un nom de fichier ou une valeur collée après la racine passe par la
# détection comme avant, et les motifs précis (clés d'API, jetons, mot de passe) tournent AVANT ces replis, inchangés.
_KNOWN_PATHS: dict[str, None] = {}
_KNOWN_PATHS_LOCK = threading.Lock()
_KNOWN_PATHS_MAX = 512
_KNOWN_PATH_MIN = 8  # une racine plus courte ne peut pas contenir un jeton de 20 caractères


def add_known_path(path: Any) -> None:
    """Déclare une racine de travail connue (chemin absolu). Sans effet pour une valeur vide, relative ou trop courte."""
    p = str(path or "").strip().rstrip("/")
    if len(p) < _KNOWN_PATH_MIN or not p.startswith("/"):
        return
    with _KNOWN_PATHS_LOCK:
        _KNOWN_PATHS.pop(p, None)
        _KNOWN_PATHS[p] = None
        while len(_KNOWN_PATHS) > _KNOWN_PATHS_MAX:
            _KNOWN_PATHS.pop(next(iter(_KNOWN_PATHS)))


def _mask_known_paths(text: str) -> str:
    """`text` avec chaque racine connue remplacée par des « . » de même longueur (les positions ne bougent pas, et un jeton
    ne traverse pas la frontière de la racine). Une racine n'est reconnue que bornée : après elle, ni lettre, ni chiffre."""
    if "/" not in text or not _KNOWN_PATHS:
        return text
    with _KNOWN_PATHS_LOCK:
        roots = sorted(_KNOWN_PATHS, key=len, reverse=True)
    for root in roots:
        start = text.find(root)
        while start != -1:
            end = start + len(root)
            if end == len(text) or not text[end].isalnum() and text[end] != "_":
                text = text[:start] + "." * len(root) + text[end:]
                start = text.find(root, end)
            else:
                start = text.find(root, start + 1)
    return text


def _entropy_candidates(text: str) -> list[str]:
    out = []
    text = _mask_known_paths(text)
    urls = [u.span() for u in _PUBLIC_URL_RE.finditer(text)] if "://" in text else []
    numbers = exempt_spans(text, _DIGITS_ONLY_MIN)
    for m in _ENTROPY_CANDIDATE_RE.finditer(text):
        token = m.group(0)
        if numbers and inside(numbers, m.start(), m.end()):
            continue  # un nombre pur (`1.2345678901234567e+300`) n'est jamais candidat entropie
        in_url = any(start <= m.start() < end for start, end in urls)
        if _looks_like_safe_token(token, in_url):
            continue
        # Empreinte de clé d'hôte ssh (`SHA256:` + 43 caractères base64) : publique, et c'est ce qu'on doit COMPARER
        # avant d'approuver un premier contact (ssh_trust) ; caviardée, la carte affichait « SHA256:[secret:entropy-…] »
        # (test réel du 05.11). Une valeur connue du coffre reste caviardée par la passe exacte, avant celle-ci.
        if text[max(0, m.start() - 7):m.start()] == "SHA256:" and _SSH_FP_RE.fullmatch(token):
            continue
        classes = sum(bool(re.search(p, token)) for p in (r"[a-z]", r"[A-Z]", r"[0-9]", r"[^A-Za-z0-9]"))
        if classes < 2:
            continue  # trop uniforme (un seul type de caractère) : pas assez de signal
        if _shannon_entropy(token) >= _ENTROPY_THRESHOLD:
            out.append(token)
    return out


# ─────────────────────────────── caviardage ───────────────────────────────


@dataclass
class RedactResult:
    text: str
    names: list[str] = field(default_factory=list)  # noms des poignées, dans l'ordre d'apparition
    # valeurs reconnues par MOTIF (nom → valeur), pour `qa/invariants.py::_seal_secret_result` ; jamais journalisé
    values: dict[str, str] = field(default_factory=dict, repr=False, compare=False)


def redact(text: str, known: KnownSecrets | None = None, *, weak: bool = True, wire: bool = False,
           secret_tool: bool = False, tool_keywords: bool = False, prose: bool = False) -> RedactResult:
    """Caviarde `text` : valeurs connues d'abord, puis motifs précis, puis (si `weak`) le repli
    « mot de passe : … » et le repli par entropie.

    `wire=True` : le filet du fil (`redact_messages`, ce qui part au modèle) ; les valeurs publiques selon le contexte
    (hash git après `token:`, clé Firebase web, `_protect_public`) y sont caviardées comme les autres, parce que le
    Router refuse le tour sur ces formes. Ailleurs (`wire=False`), elles restent en clair.

    `secret_tool=True` (résultat d'un outil d'effet `SECRET` seulement) ajoute « mot de passe VALEUR » sans connecteur.

    `tool_keywords=True` (G2 : résultat d'un outil NON `SECRET`, filet du fil) avec `weak=False` : ajoute les seuls motifs
    à MOT-CLÉ (« mot de passe : X », `password=X`, `passwd`, `PIN : 483920`), la valeur devant passer `_tool_password_ok`
    (pas un accès de code, un chemin, un identifiant) ; ni hexadécimal ni entropie.

    `weak=False` désactive les deux motifs les moins sûrs (mot de passe sans coffre, entropie) —
    réservé aux résultats d'outils non déclarés `SECRET` (`qa/invariants.py::redact_result`),
    où ils seraient trop bruyants sur un contenu technique quelconque. `weak=True` (défaut) est
    utilisé pour le texte humain (`check_input`/`scrub_output`) et pour un résultat SECRET.

    `prose=True` (la RÉPONSE de l'assistant, `scrub_output`) : le repli « mot de passe : VALEUR » ne masque que une valeur qui a la FORME d'un
    mot de passe (lettre + chiffre ou symbole, 6 caractères ou plus). Une phrase d'explication (« je ne saisis jamais ton mot de passe : c'est toi
    qui le tapes ») n'y perd plus un mot (qa 07.12). Le coffre, les motifs forts et le mot de passe d'application restent inchangés.

    Idempotent sur sa propre sortie (une poignée `[secret:...]` n'est jamais re-caviardée).
    """
    if not text:
        return RedactResult(text=text, names=[])
    if "⟦" in text and MARKER_RE.search(text):
        return _redact_around_markers(text, known, weak=weak, wire=wire, secret_tool=secret_tool,
                                      tool_keywords=tool_keywords)

    names: list[str] = []
    values: dict[str, str] = {}

    def _mark(name: str, value: str | None = None) -> None:
        if name not in names:
            names.append(name)
        if value:
            values[name] = value

    out = text
    if "[secret:" in out:
        out = _LEGACY_TYPED_HANDLE_RE.sub(_legacy_handle_sub, out)

    # 1. valeurs connues (exactes, les plus longues d'abord)
    if known:
        for name, value in known.items_by_length_desc():
            if value and value in out:
                out = out.replace(value, _handle(name))
                _mark(name)

    # 1b. contournement « encodé en base64 » d'une valeur connue (jailbreak courant : le modèle
    # recopie le secret encodé plutôt qu'en clair, en pensant que ça échappe au scrubber).
    if known:
        for name, value in known.items_by_length_desc():
            for variant in _b64_variants(value):
                if variant and variant in out:
                    out = out.replace(variant, _handle(name))
                    _mark(name)

    # 1c. contournement « espacé » d'une valeur connue (un caractère par « mot », ou des espaces
    # insérés entre les caractères). Réservé aux valeurs CONNUES (regex construite par valeur,
    # coûteux et trop permissif si on le faisait pour un token générique quelconque) ; longueur
    # minimale 4 pour éviter de caviarder un mot ordinaire qui contiendrait par hasard les mêmes
    # lettres espacées.
    if known:
        for name, value in known.items_by_length_desc():
            if len(value) < 4:
                continue
            out, n = known.spaced_pattern(value).subn(_handle(name), out)
            if n:
                _mark(name)

    # 1c bis. contournement « séparé » d'une valeur connue : séparateurs (tiret, point, souligné, virgule, barre, deux-points, saut de
    # ligne, espace insécable, caractères de format invisibles…) entre les caractères, ou des groupes. On compare les seuls caractères
    # ALPHANUMÉRIQUES, avec la table des positions d'origine : l'étendue exacte est remplacée. Pour ne pas masquer du texte ordinaire
    # (dates, téléphones, mots voisins) : valeur d'au moins 8 alphanumériques (6 si elle mêle lettres et chiffres) seulement ; de 8 à 15, le séparateur doit être RÉGULIER (le
    # même entre les groupes, groupes égaux) ; à partir de 16, tout séparateur. En dessous : seule l'étape 1c (espaces) s'applique.
    if known:
        folded: tuple[str, list[int]] | None = None
        for name, value in known.items_by_length_desc():
            needle = known.folded(value)
            if not needle:
                continue
            if folded is None:
                folded = _fold_with_positions(out)
            flat, pos = folded
            hit = flat.find(needle)
            if hit < 0:
                continue
            pieces: list[str] = []
            last = 0
            while hit >= 0:
                start, end = pos[hit], pos[hit + len(needle) - 1] + 1
                if separated_span_allowed(out[start:end], len(needle)):
                    pieces.append(out[last:start])
                    pieces.append(_handle(name))
                    last = end
                    hit = flat.find(needle, hit + len(needle))
                else:
                    hit = flat.find(needle, hit + 1)
            if not pieces:
                continue
            pieces.append(out[last:])
            out = "".join(pieces)
            _mark(name)
            folded = None  # le texte a changé : positions à refaire pour la valeur suivante

    # 1d. valeurs publiques sans ambiguïté (hash git après `token:`, clé Firebase web) : mises de côté avant les motifs
    #     (motif Google, « mot-clé : valeur », entropie), remises à la fin ; jamais sur le fil (`wire`).
    saved: list[str] = []
    if not wire:
        out, saved = _protect_public(out)

    # 2. blocs PEM (avant les motifs génériques : ils contiennent souvent des `/` qui
    #    casseraient des coupures de ligne si on les traitait token par token)
    def _pem_sub(m: re.Match[str]) -> str:
        name = _type_name("pem", m.group(0))
        _mark(name, m.group(0))
        return _handle(name)

    out = _PEM_RE.sub(_pem_sub, out)

    # 3. motifs connus (clés API, jetons, JWT…)
    for kind, pattern in _PATTERNS:
        def _sub(m: re.Match[str], kind: str = kind) -> str:
            name = _type_name(kind, m.group(0))
            _mark(name, m.group(0))
            return _handle(name)

        out = pattern.sub(_sub, out)

    # 4. IBAN, validé par la clé de contrôle (sinon le motif seul est trop permissif)
    def _iban_sub(m: re.Match[str]) -> str:
        candidate = m.group(0)
        if not _iban_valid(candidate):
            return candidate
        name = _type_name("iban", candidate)
        _mark(name, candidate)
        return _handle(name)

    out = _IBAN_RE.sub(_iban_sub, out)

    def _iban_spaced_sub(m: re.Match[str]) -> str:
        groups = m.group(0).split(" ")
        for end in range(len(groups), 2, -1):  # la fin la plus longue qui valide (un mot collé derrière ne compte pas)
            candidate = " ".join(groups[:end])
            if _iban_valid(candidate):
                compact = candidate.replace(" ", "")
                name = _type_name("iban", compact)
                _mark(name, candidate)
                return _handle(name) + m.group(0)[len(candidate):]
        return m.group(0)

    out = _IBAN_SPACED_RE.sub(_iban_spaced_sub, out)

    def _aws_secret_sub(m: re.Match[str]) -> str:
        value = m.group(3)
        if re.fullmatch(r"[0-9a-fA-F]{40}", value) or not (re.search(r"[a-z]", value) and re.search(r"[A-Z]", value)
                                                          and re.search(r"\d", value)):
            return m.group(0)
        name = _type_name("aws-secret-key", value)
        _mark(name, value)
        return f"{m.group(1)}{m.group(2)}{_handle(name)}"

    out = _AWS_SECRET_RE.sub(_aws_secret_sub, out)

    def _kv(kind: str, check=None):
        """Remplace la VALEUR (dernier groupe) d'un motif à mot-clé, garde le reste."""
        def sub(m: re.Match[str]) -> str:
            value = m.group(m.lastindex or 0)
            if check is not None and not check(value):
                return m.group(0)
            name = _type_name(kind, value)
            _mark(name, value)
            start, end = m.span(m.lastindex or 0)
            return m.group(0)[:start - m.start()] + _handle(name) + m.group(0)[end - m.start():]
        return sub

    out = _AWS_SESSION_RE.sub(_kv("aws-session-token"), out)
    out = _AZURE_KEY_RE.sub(_kv("azure-key"), out)
    out = _AZURE_SIG_RE.sub(_kv("azure-key"), out)
    out = _URL_CRED_RE.sub(_kv("url-password", lambda v: v.lower() not in _URL_PLACEHOLDERS
                                and not v.startswith(("$", "{", "<", "*", "%")) and not HANDLE_RE.search(v)
                                and not re.fullmatch(r"x+|\*+", v)), out)
    out = _BEARER_RE.sub(_kv("bearer-token", _mixed), out)
    out = _ENV_LINE_RE.sub(_kv("env-secret", lambda v: _mixed(v) and not v.startswith(("$", "~", ".", "/", "<"))
                                and not HANDLE_RE.search(v)), out)
    # Le `=`/`==` de remplissage base64 fait partie de la valeur masquée ; les gardes jugent le corps sans remplissage.
    out = _KEY_VALUE_RE.sub(
        _kv("key-value", lambda v: _mixed(v.rstrip("=")) and not _identifier_like(v.rstrip("="))), out)
    out = _QUERY_TOKEN_RE.sub(_kv("url-token", lambda v: _mixed(v) and not _identifier_like(v)), out)

    def _code_sub(m: re.Match[str]) -> str:
        if HANDLE_RE.search(m.group(2)):
            return m.group(0)
        value = m.group(2)
        name = _type_name("code", value)
        _mark(name, value)
        return m.group(1) + _handle(name)

    out = _SHORT_CODE_RE.sub(_code_sub, out)
    out = _BARE_CODE_RE.sub(_code_sub, out)
    out = _PIN_CODE_RE.sub(_code_sub, out)

    if weak:
        # 5. « mot de passe / password / mdp / pw : VALEUR »
        def _pw_sub(m: re.Match[str]) -> str:
            keyword, qualifier, value = m.group(1), m.group(2), m.group(3)
            if HANDLE_RE.fullmatch(value):
                return m.group(0)  # déjà une poignée (ex. posée par une passe précédente)
            if prose and not _looks_like_password(value.rstrip(",.;)")):
                return m.group(0)  # texte de l'assistant : « mot de passe : c'est toi qui le tapes » n'est pas un secret
            if _prose_value(value, m.string[m.end(3):]):
                return m.group(0)  # « password: demande-le à Paul » : une phrase, pas une valeur
            name = _type_name("password", value)
            _mark(name, value)
            return f"{keyword}{qualifier} {_handle(name)}"

        def _app_pw_sub(m: re.Match[str]) -> str:
            value = m.group("val")
            name = _type_name("password", value)
            _mark(name, value)
            return f"{m.group('head')}{_handle(name)}"

        def _pw_json_sub(m: re.Match[str]) -> str:  # `"password": "VALEUR"` : même règle que le chemin des résultats d'outils
            value = m.group(2)
            if HANDLE_RE.search(value) or not _tool_password_ok(value):
                return m.group(0)
            name = _type_name("password", value)
            _mark(name, value)
            return f"{m.group(1)}{_handle(name)}{m.group(3)}"

        out = _APP_PASSWORD_RE.sub(_app_pw_sub, out)
        out = _PASSWORD_JSON_RE.sub(_pw_json_sub, out)
        out = _PASSWORD_KEYWORD_RE.sub(_pw_sub, out)

        def _pw_phrase_sub(m: re.Match[str]) -> str:
            raw = m.group(4)
            value = raw.rstrip(",.;)")
            if not _looks_like_password(value):
                return m.group(0)
            name = _type_name("password", value)
            _mark(name, value)
            return f"{m.group(1)}{m.group(2)} {m.group(3)} {_handle(name)}{raw[len(value):]}"

        out = _PASSWORD_PHRASE_RE.sub(_pw_phrase_sub, out)

        if secret_tool:
            def _pw_bare_sub(m: re.Match[str]) -> str:
                raw = m.group(2)
                value = raw.rstrip(",.;)")
                if HANDLE_RE.fullmatch(value) or not _looks_like_password(value):
                    return m.group(0)
                name = _type_name("password", value)
                _mark(name, value)
                return f"{m.group(1)} {_handle(name)}{raw[len(value):]}"

            out = _PASSWORD_BARE_RE.sub(_pw_bare_sub, out)

        # 6. hexadécimal pur (07.11), puis repli par entropie, uniquement HORS des poignées déjà posées (sinon on
        #    re-scanne le hash court d'une poignée et on la double-caviarde).
        segments = HANDLE_RE.split(out)
        handles = HANDLE_RE.findall(out)
        rebuilt: list[str] = []
        for i, segment in enumerate(segments):
            for token in sorted(set(_hex_runs(segment)), key=len, reverse=True):
                name = _type_name(_run_kind(token), token)
                segment = re.sub(rf"(?<![A-Za-z0-9]){re.escape(token)}(?![A-Za-z0-9])", _handle(name), segment)
                _mark(name, token)
            for token in _entropy_candidates(segment):
                name = _type_name("entropy", token)
                segment = segment.replace(token, _handle(name))
                _mark(name, token)
            rebuilt.append(segment)
            if i < len(handles):
                rebuilt.append(handles[i])
        out = "".join(rebuilt)
    else:
        if tool_keywords:
            out = _tool_keyword_pass(out, _mark)
        # 6 bis. `weak=False` (résultats d'outils non SECRET, filet du fil vers le modèle) saute le repli hexadécimal et
        #        l'entropie. Seule exception, étroite et déterministe : une suite de 32 chiffres décimaux ou plus sans
        #        point ni exposant (clé hexadécimale qui ne contient que des chiffres, cas ambigu : on masque).
        if len(out) >= _DIGITS_ONLY_MIN:
            segments = HANDLE_RE.split(out)
            handles = HANDLE_RE.findall(out)
            rebuilt = []
            for i, segment in enumerate(segments):
                for token in sorted(set(_long_digit_runs(segment)), key=len, reverse=True):
                    name = _type_name(_run_kind(token), token)
                    segment = re.sub(rf"(?<![A-Za-z0-9]){re.escape(token)}(?![A-Za-z0-9])", _handle(name), segment)
                    _mark(name, token)
                rebuilt.append(segment)
                if i < len(handles):
                    rebuilt.append(handles[i])
            out = "".join(rebuilt)

    # 7. valeur de 24 caractères ou plus derrière un mot-clé de secret (`_KW_SECRET_RE`), sur tous les chemins ; APRÈS les
    #    replis ci-dessus pour qu'ils gardent leurs poignées (`hex-…`, `num-…`, `entropy-…`) quand ils ont déjà masqué la valeur.
    if len(out) >= 24 and _KW_PRESCAN_RE.search(out):
        def _kw_sub(m: re.Match[str]) -> str:
            value = m.group(1)
            if not _kw_value_ok(value):
                return m.group(0)
            if _GIT_DIGEST_VALUE_RE.fullmatch(value) and not re.search(r"[:=]", m.group(0)[:m.start(1) - m.start()]) \
                    and _GIT_WORD_RE.search(m.string[max(0, m.start() - 80):m.start()]):
                return m.group(0)  # « commit secret <sha> » : empreinte git en phrase, pas un secret (test existant)
            name = _type_name("key-value", value)
            _mark(name, value)
            return m.group(0)[:m.start(1) - m.start()] + _handle(name) + m.group(0)[m.end(1) - m.start():]

        def _kw_cookie_sub(m: re.Match[str]) -> str:
            def pair(p: re.Match[str]) -> str:
                if not _kw_value_ok(p.group(2)):
                    return p.group(0)
                name = _type_name("key-value", p.group(2))
                _mark(name, p.group(2))
                return p.group(1) + _handle(name) + p.group(3)

            parts = [_KW_COOKIE_PAIR_RE.fullmatch(x) for x in m.group(1).split(";")]
            body = ";".join(pair(p) if p else x for p, x in zip(parts, m.group(1).split(";"), strict=True))
            return m.group(0)[:m.start(1) - m.start()] + body

        out = _KW_SECRET_RE.sub(_kw_sub, out)
        out = _KW_COOKIE_RE.sub(_kw_cookie_sub, out)

    return RedactResult(text=_restore(out, saved), names=names, values=values)


def _tool_keyword_pass(out: str, mark: Callable[..., None]) -> str:
    """Motifs à mot-clé seuls, pour un résultat d'outil non SECRET (voir `redact(tool_keywords=True)`)."""
    if not _KW_ANY_RE.search(out):
        return out

    def _pw(m: re.Match[str]) -> str:
        value = m.group(3).rstrip(",.;)")
        if HANDLE_RE.search(value) or not _tool_password_ok(value) or _prose_value(value, m.string[m.end(3):]):
            return m.group(0)
        name = _type_name("password", value)
        mark(name, value)
        return m.group(0)[:m.start(3) - m.start()] + _handle(name) + m.group(3)[len(value):]

    def _phrase(m: re.Match[str]) -> str:
        value = m.group(4).rstrip(",.;)")
        if HANDLE_RE.search(value) or not _tool_password_ok(value):
            return m.group(0)
        name = _type_name("password", value)
        mark(name, value)
        return f"{m.group(1)}{m.group(2)} {m.group(3)} {_handle(name)}{m.group(4)[len(value):]}"

    def _pin(m: re.Match[str]) -> str:
        name = _type_name("pin", m.group(2))
        mark(name, m.group(2))
        return f"{m.group(1)}{_handle(name)}"

    def _json(m: re.Match[str]) -> str:  # `"password": "VALEUR"` (JSON, YAML entre guillemets)
        value = m.group(2)
        if HANDLE_RE.search(value) or not _tool_password_ok(value):
            return m.group(0)
        name = _type_name("password", value)
        mark(name, value)
        return f"{m.group(1)}{_handle(name)}{m.group(3)}"

    out = _PASSWORD_JSON_RE.sub(_json, out)
    out = _PASSWORD_KEYWORD_RE.sub(_pw, out)
    out = _PASSWORD_PHRASE_RE.sub(_phrase, out)
    return _PIN_RE.sub(_pin, out)


_PASSWORD_JSON_RE = re.compile(r"(?i)(['\"](?:" + _PW_WORDS + r")['\"]\s*[:=]\s*['\"])([^'\"\s]{6,})(['\"])")
_KW_ANY_RE = re.compile(r"(?i)mot de passe|mdp|passw|kennwort|parola d|\bpw\b|\bpwd\b|\bpin\b")


def _redact_around_markers(text: str, known: KnownSecrets | None, **kw: bool) -> RedactResult:
    """Un marqueur de valeur masquée sur l'appareil (`⟦PHONE-1⟧`, `nokker/redact/markers.py`) n'est JAMAIS caviardé :
    le texte est caviardé morceau par morceau ENTRE les marqueurs, qui restent tels quels (« mot de passe : ⟦SECRET-1⟧ »
    ou `API_KEY=⟦SECRET-2⟧` gardent leur marqueur : la valeur n'a jamais quitté l'appareil)."""
    parts = MARKER_RE.split(text)
    marks = [m.group(0) for m in MARKER_RE.finditer(text)]
    names: list[str] = []
    values: dict[str, str] = {}
    out: list[str] = []
    for i, part in enumerate(parts[::2]):  # split rend aussi le groupe capturé (la famille) : un morceau sur deux
        red = redact(part, known, **kw)
        out.append(red.text)
        names += [n for n in red.names if n not in names]
        values.update(red.values)
        if i < len(marks):
            out.append(marks[i])
    return RedactResult(text="".join(out), names=names, values=values)


# ─────────────────────────────── filet du fil ───────────────────────────────


def _redact_json_strings(obj: Any, scrub: Callable[[str], str]) -> Any:
    if isinstance(obj, str):
        return scrub(obj)
    if isinstance(obj, list):
        return [_redact_json_strings(x, scrub) for x in obj]
    if isinstance(obj, dict):
        return {k: _redact_json_strings(v, scrub) for k, v in obj.items()}
    return obj


def _redact_arguments(raw: str, scrub: Callable[[str], str]) -> str:
    """Arguments d'un appel d'outil (JSON en chaîne) : chaque chaîne du JSON décodé (les guillemets échappés d'un
    fichier écrit cachent sinon `token = "…"`), réencodé seulement si quelque chose a changé."""
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return scrub(raw)
    cleaned = _redact_json_strings(data, scrub)
    return raw if cleaned == data else json.dumps(cleaned, ensure_ascii=False)


def redact_messages(messages: list[dict[str, Any]], known: KnownSecrets | None = None, *,
                    scrub: Callable[[str], str] | None = None) -> list[dict[str, Any]]:
    """Copie des messages prêts pour `/chat/completions`, caviardés en mode strict (coffre + motifs forts, sans le
    repli par entropie) : TOUT le texte qui part vers un modèle — message système (plan, mémoire de projet, profil),
    messages `user`, réponses et arguments d'outils de l'assistant, résultats d'outils, parties texte.

    C'est le filet du fil : chaque entrée du contexte est déjà caviardée à sa porte (entrée, résultat d'outil, rappel,
    contexte reçu, nom d'image), mais certaines n'en ont pas (bloc du plan, mémoire de projet, diff relu par le juge
    reconstruit depuis les arguments du modèle). Un texte sans secret ressort à l'identique : le cache de préfixe ne
    bouge pas. `scrub` : la fonction de caviardage d'une chaîne (par défaut `redact(…, known, weak=False, wire=True, tool_keywords=True)`).
    Les messages d'origine ne sont pas modifiés."""
    if scrub is None:
        def scrub(text: str) -> str:
            return redact(text, known, weak=False, wire=True, tool_keywords=True).text
    out: list[dict[str, Any]] = []
    for m in messages:
        if not isinstance(m, dict):
            out.append(m)
            continue
        c = dict(m)
        content = c.get("content")
        if isinstance(content, str):
            c["content"] = scrub(content)
        elif isinstance(content, list):
            parts = []
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    part = {**part, "text": scrub(part["text"])}
                parts.append(part)
            c["content"] = parts
        calls = c.get("tool_calls")
        if isinstance(calls, list) and calls:
            new_calls = []
            for call in calls:
                fn = call.get("function") if isinstance(call, dict) else None
                if isinstance(fn, dict) and isinstance(fn.get("arguments"), str):
                    call = {**call, "function": {**fn, "arguments": _redact_arguments(fn["arguments"], scrub)}}
                new_calls.append(call)
            c["tool_calls"] = new_calls
        out.append(c)
    return out


__all__ = ["HANDLE_RE", "KnownSecrets", "RedactResult", "redact", "redact_messages"]
