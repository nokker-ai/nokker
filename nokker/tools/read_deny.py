"""Refus de LECTURE des fichiers secrets du dossier de travail (correctif de sécurité du 22.12.2026).

Avant : `read_file`/`search_files` lisaient tout fichier sous la racine de la session (`.env`, clés ssh, coffres…) ; la
liste `readfile_hint._SECRET` ne faisait que NE PAS CITER ces noms dans les listes de dossier. Ici, des fonctions PURES
qui disent si un chemin RELATIF à la racine de la session est secret, et pourquoi (le MOTIF, jamais le contenu) ;
l'application est dans `tools/code.py` (read_file, search_files, patch, diagnostics de langage),
`tools/checkpoints.py` (checkpoint_diff) et `files/tool.py` (file_offer `path`). Docs : LOKKAL.md, « Ce qui lit des
fichiers ».

Chaque composant du chemin est comparé (dossiers compris), sans casse :
- `.env`, `.env.*`, `.env-*`, `.env_*`, `.envrc` (motif « .env* »), sauf les modèles SANS secret, liste fermée et
  comparaison exacte : `.env.example`, `.env.sample`, `.env.template`, `.env.dist` (`.env.example.bak` est refusé) ;
  `.environment` n'est PAS refusé ;
- tout nom qui FINIT par `.env` (motif « *.env » : `prod.env`, `local.env`), dont `openbao*.env` (entrée explicite,
  motif « openbao*.env ») ;
- clés ssh (motif « id_* ») : `id_rsa*`, `id_dsa*`, `id_ecdsa*`, `id_ed25519*`, `id_xmss*` quelle que soit la suite,
  et tout `id_<x>` SANS point (clé nommée à la main : `id_work`) ; `id_utils.py`, `identity.py`, `idea.md` passent ;
- dossiers `.ssh`, `.gnupg`, `.aws`, `.kube`, `.docker`, `secrets` (composant EXACT : `secrets.py`, `secrets-doc.md`
  passent) ; fichiers `.netrc`, `.pgpass`, `.git-credentials` ;
- extensions `*.pem *.key *.p12 *.pfx *.keystore *.kdbx *.ppk *.gpg *.age` ;
- dossiers de configuration `.config/nokker`, `.config/ninabot` (deux composants consécutifs).
- (23.12.2026) fichiers d'identifiants `.pypirc`, `.vault-token`, `.my.cnf`, `.s3cfg`, `.boto`, `.htpasswd`,
  `kubeconfig`, `rclone.conf`, `.lesshst`, `.viminfo` ; historiques `.*_history` ; terraform `*.tfstate`,
  `*.tfstate.backup`, `terraform.tfstate*`, `*.tfvars`, `*.tfvars.json` ; chemins `.config/gh/…`, `.config/git/credentials`,
  `.cargo/credentials*`, `.gem/credentials`, `.streamlit/secrets.toml`, `.terraform.d/credentials.tfrc.json` ;
  `.terraformrc`, `terraform.rc`, `credentials.json`, `client_secret*.json` ; `.git/config`, `.git/config.worktree`.

Volontairement ABSENTS : `*secret*`, `*token*`, `*credential*`, `*password*`, `vault*`, `openbao*` hors `*.env` (ils
frapperaient du code légitime : `tokenizer.py`, `secrets.py`, un dossier `vault/` de projet). Un secret dans un fichier au nom banal
est laissé au caviardage des sorties d'outils (coffre + motifs, `qa/invariants.redact_result`), qui passe sur CHAQUE
résultat avant le modèle.

`content_reason` : un fichier au nom banal qui CONTIENT une clé privée PEM est refusé aussi (motif « PRIVATE KEY ») ; de
même (23.12.2026) un contenu avec une URL à partie UTILISATEUR (`https://JETON@hôte`, `u:mdp@`, mot de passe encodé ;
l'autorité s'arrête au premier `/`), une clé `extraheader` ou un en-tête `Authorization:` à valeur littérale, un
`.npmrc`/`.yarnrc.yml` avec jeton, un `settings.xml` avec `<password>` non vide, un `auth.json` (Composer) avec
identifiants, un compte de service JSON. Un `.npmrc` sans jeton reste lisible. Le contenu ENTIER est contrôlé jusqu'à
`MAX_NAMED_BYTES` (8 Mo) ; au-delà : refus (« content-unchecked »). `.git/config` et `.git/config.worktree` sont refusés
PAR NOM (en plus du contenu).

LIMITE ÉCRITE, NON FERMÉE : `docker-compose.yml`, `wp-config.php`, `gradle.properties`, `wg0.conf` portent souvent des
secrets sous un nom courant : seul le caviardage des sorties les couvre.

Le terminal (`tools/terminal_read.py`) n'a pas de liste à lui : il appelle `deny_reason` sur chaque chemin qu'une
commande nomme ou parcourt.

`special_reason` : chemins absolus du système qui ne sont jamais un fichier de travail (`/proc/…`, `/dev/…`), refusés
avant toute résolution (aucun octet lu).

Interrupteur : `read_deny_secrets` (réglage racine, défaut vrai) → `configure`. Journal : outil, motif, longueur du
chemin ; jamais le contenu ni le chemin.
"""
from __future__ import annotations

import fnmatch
import logging
import os
import posixpath
import re
import time
from collections import Counter

logger = logging.getLogger("nokker.tools.read_deny")

ENV_EXCEPTIONS = frozenset({".env.example", ".env.sample", ".env.template", ".env.dist"})
_ENV = (".env", ".env.*", ".env-*", ".env_*", ".envrc")
_NAMED_ENV = ("openbao*.env", "*.env")  # nom qui FINIT par `.env` (`prod.env`) ; openbao : entrée explicite
_SSH_KEYS = ("id_rsa*", "id_dsa*", "id_ecdsa*", "id_ed25519*", "id_xmss*")
KEY_DIRS = (".ssh", ".gnupg", ".aws", ".kube", ".docker", "secrets")
KEY_FILES = (".netrc", ".pgpass", ".git-credentials", ".pypirc", ".vault-token", ".my.cnf", ".s3cfg", ".boto",
             ".htpasswd", "kubeconfig", "rclone.conf", ".lesshst", ".viminfo",
             # outils (23.12.2026) : configuration terraform (jetons de registre), client OAuth Google (`credentials.json`)
             ".terraformrc", "terraform.rc", "credentials.json")
EXTENSIONS = ("client_secret*.json", "*.pem", "*.key", "*.p12", "*.pfx", "*.keystore", "*.kdbx", "*.ppk", "*.gpg", "*.age",
              # historiques de shell et d'interpréteurs (`.bash_history`, `.psql_history`, `.node_repl_history`…)
              ".*_history",
              # état et variables terraform (vrais secrets chez nous) : `terraform.tfstate*`, `*.tfvars`, `*.tfvars.json`
              "*.tfstate", "*.tfstate.backup", "terraform.tfstate*", "*.tfvars", "*.tfvars.json")
# Chemins de deux composants CONSÉCUTIFS (le second en motif) : dossier de configuration ou fichier d'identifiants.
CONFIG_DIRS = ((".config", "nokker"), (".config", "ninabot"), (".config", "gh"), (".cargo", "credentials*"),
               (".gem", "credentials"), (".streamlit", "secrets.toml"), (".terraform.d", "credentials.tfrc.json"),
               # config d'un dépôt git (URL à jeton, `http.extraheader`) : par NOM (23.12.2026), en plus du contenu
               (".git", "config"), (".git", "config.worktree"))
KEY_PATHS = ((".config", "git", "credentials"),)  # trois composants consécutifs
SPECIAL_PREFIXES = ("/proc", "/dev")

ENABLED = True
DENIED: Counter[tuple[str, str]] = Counter()  # (outil, motif) → refus (tests, état)
MASKED: Counter[str] = Counter()  # outil → résultats caviardés (tests, état)


def configure(enabled: bool) -> None:
    """Réglage racine `read_deny_secrets` (booléen strict, contrôlé par `config.load_config`)."""
    global ENABLED
    ENABLED = bool(enabled)
    if not ENABLED:
        logger.warning("read_deny_secrets est faux : les outils de fichiers lisent de nouveau les fichiers secrets "
                       "(.env, clés, coffres) du dossier de travail")


def _component_reason(part: str) -> str | None:
    if part in ENV_EXCEPTIONS:
        return None
    if any(fnmatch.fnmatchcase(part, p) for p in _ENV):
        return ".env*"
    for p in _NAMED_ENV:
        if fnmatch.fnmatchcase(part, p):
            return p
    if any(fnmatch.fnmatchcase(part, p) for p in _SSH_KEYS) or (part.startswith("id_") and len(part) > 3
                                                                and "." not in part):
        return "id_*"
    if part in KEY_DIRS or part in KEY_FILES:
        return part
    for p in EXTENSIONS:
        if fnmatch.fnmatchcase(part, p):
            return p
    return None


def deny_reason(rel_path: str) -> str | None:
    """Motif qui rend secret un chemin RELATIF à la racine de la session (chaque composant, sans casse), ou None."""
    parts = [p.lower() for p in str(rel_path or "").replace("\\", "/").split("/") if p not in ("", ".")]
    for i, part in enumerate(parts):
        why = _component_reason(part)
        if why is not None:
            return why
        for a, b in CONFIG_DIRS:
            if part == a and i + 1 < len(parts) and fnmatch.fnmatchcase(parts[i + 1], b):
                return f"{a}/{b}"
        for k in KEY_PATHS:
            if tuple(parts[i:i + len(k)]) == k:
                return "/".join(k)
    return None


def special_reason(path: str) -> str | None:
    """Chemin ABSOLU du système (`/proc/self/environ`, `/dev/fd/0`, `/dev/stdin`…) : motif, sinon None. Lexical."""
    raw = str(path or "").strip()
    if not raw.startswith("/"):
        return None
    norm = "/" + posixpath.normpath(raw).lstrip("/")
    for pre in SPECIAL_PREFIXES:
        if norm == pre or norm.startswith(pre + "/"):
            return pre + "/*"
    return None


def note_denied(tool: str, reason: str, path: str) -> None:
    DENIED[(tool, reason)] += 1
    logger.warning("lecture refusée : outil=%s motif=%s longueur_chemin=%d", tool, reason, len(path or ""))


def note_masked(tool: str, count: int) -> None:
    MASKED[tool] += 1
    logger.warning("résultat masqué : outil=%s valeurs=%d", tool, count)


_PRIVATE_KEY = re.compile(rb"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----")
MAX_SCAN_BYTES = 4 * 1024 * 1024  # (gardé pour les appelants : la clé PEM est cherchée dans tout le fichier contrôlé)
# Refus PAR CONTENU (23.12.2026) de fichiers COURANTS, souvent sans secret (donc pas par nom).
# Fichier NOMMÉ (`content_reason` : read_file, search_files, terminal) : contenu ENTIER contrôlé jusqu'à
# `MAX_NAMED_BYTES` ; au-delà, ou lecture plus longue que `NAMED_SECONDS` : refus (carte au terminal), jamais un contrôle
# partiel. Parcours récursif du terminal : fichiers ≤ `MAX_CONTENT_BYTES` seulement (limite écrite).
MAX_CONTENT_BYTES = 64 * 1024
MAX_NAMED_BYTES = 8 * 1024 * 1024
NAMED_SECONDS = 2.0
_BLOCK = 1024 * 1024
# URL avec une partie UTILISATEUR (`https://JETON@hôte`, `https://u:mdp@hôte`, `postgres://u:p%2Fq@…`) : l'autorité
# s'arrête au premier `/` (`https://example.org/a@b` n'est PAS une URL à identifiants). Longueur bornée (temps linéaire).
# Seule exception : l'utilisateur `git` sans mot de passe (`ssh://git@hôte/…`, `git+ssh://git@…` des fichiers de
# verrouillage), nom public de tous les hébergeurs.
_CRED_URL = re.compile(rb"(?<=[A-Za-z0-9+.-])://([^/\s@]{1,2048})@")
# En-tête posé par git (`http.extraheader`, `http.<url>.extraheader` : actions/checkout) : la CLÉ seule suffit.
_EXTRAHEADER = re.compile(rb"(?im)(?:^[ \t]*|\.)extraheader\b")
# En-tête `Authorization:` avec une valeur littérale d'identifiants (pas `Bearer <jeton>` ni `$TOKEN`).
_AUTH_HEADER = re.compile(rb"(?i)\bauthorization:[ \t]*(?:basic|bearer|token)[ \t]+[A-Za-z0-9+/=._~-]{16,}")
# `.npmrc`, `.yarnrc`, `.yarnrc.yml` : ligne de jeton avec une valeur (`//registre/:_authToken=…`, `npmAuthToken: …`).
_NPM_NAMES = frozenset({".npmrc", ".yarnrc", ".yarnrc.yml"})
_NPM_TOKEN = re.compile(rb"(?im)^[ \t]*(?:\S*:)?(?:_authToken|_auth|_password|npmAuthToken|npmAuthIdent)[ \t]*[=:][ \t]*"
                        rb"[\"']?[^\s\"'#;]")
# Maven `settings.xml` : balise `<password>` non vide.
_M2_PASSWORD = re.compile(rb"<password>\s*[^<\s]")
# Composer `auth.json` : clés d'identifiants AVEC une valeur (objet ou chaîne non vide).
_COMPOSER = re.compile(rb'"(?:github-oauth|http-basic|bearer|gitlab-token|gitlab-oauth|bitbucket-oauth)"\s*:\s*'
                       rb'(?:\{\s*"|"[^"\s])')
# Compte de service JSON (Google…) : `"type": "service_account"` avec `"private_key"` ou `"private_key_id"`.
_SA_TYPE = re.compile(rb'"type"\s*:\s*"service_account"')
_SA_KEY = re.compile(rb'"private_key(?:_id)?"\s*:')


def content_bytes_reason(name: str, data: bytes) -> str | None:
    """Motif d'un contenu SECRET (`data` : le contenu contrôlé), ou None. `name` : nom de base du fichier (certaines
    règles ne valent que pour un nom : `.npmrc`, `settings.xml`, `auth.json`). Jamais la valeur."""
    low = name.lower()
    if _PRIVATE_KEY.search(data):
        return "PRIVATE KEY"
    if any(m.group(1) != b"git" for m in _CRED_URL.finditer(data)):
        return "url-credentials"
    if _EXTRAHEADER.search(data) or _AUTH_HEADER.search(data):
        return "http-extraheader"
    if low in _NPM_NAMES and _NPM_TOKEN.search(data):
        return "npm-token"
    if low == "settings.xml" and _M2_PASSWORD.search(data):
        return "settings.xml-password"
    if low == "auth.json" and _COMPOSER.search(data):
        return "auth.json-credentials"
    if _SA_TYPE.search(data) and _SA_KEY.search(data):
        return "service-account"
    return None


def content_reason(full: str) -> str | None:
    """Fichier au nom BANAL dont le CONTENU est secret (`content_bytes_reason` sur le contenu ENTIER, lu par blocs) ;
    plus de `MAX_NAMED_BYTES`, ou lecture plus longue que `NAMED_SECONDS` : motif « content-unchecked » (jamais un
    contrôle partiel). Motif, sinon None. Refus du fichier entier."""
    try:
        if not os.path.isfile(full):
            return None
        if os.path.getsize(full) > MAX_NAMED_BYTES:
            return "content-unchecked"
        deadline = time.monotonic() + NAMED_SECONDS
        chunks: list[bytes] = []
        total = 0
        with open(full, "rb") as f:
            while True:
                b = f.read(_BLOCK)
                if not b:
                    break
                total += len(b)
                if total > MAX_NAMED_BYTES or time.monotonic() > deadline:
                    return "content-unchecked"  # fichier qui grandit pendant la lecture, disque lent
                chunks.append(b)
        return content_bytes_reason(os.path.basename(full), b"".join(chunks))
    except OSError:
        return None


_SKIP_WALK = frozenset({".git", "node_modules", "__pycache__", ".venv", "venv"})
MAX_WALK = 20_000


def hardlink_reason(root: str, full: str) -> str | None:
    """`full` (fichier réel sous `root`) est-il un LIEN DUR d'un fichier secret du dossier (même st_dev et st_ino) ?
    Seulement si st_nlink > 1 ; parcours borné (`MAX_WALK` entrées, sans .git/node_modules) : au-delà, on ne décide pas
    (le caviardage du contenu reste)."""
    try:
        st = os.stat(full)
    except OSError:
        return None
    if st.st_nlink <= 1 or not os.path.isfile(full):
        return None
    seen = 0
    for cur, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in _SKIP_WALK]
        for n in files:
            seen += 1
            if seen > MAX_WALK:
                return None
            p = os.path.join(cur, n)
            why = deny_reason(os.path.relpath(p, root))
            if why is None:
                continue
            try:
                o = os.stat(p, follow_symlinks=False)
            except OSError:
                continue
            if (o.st_dev, o.st_ino) == (st.st_dev, st.st_ino):
                return why
    return None


__all__ = ["CONFIG_DIRS", "DENIED", "ENABLED", "ENV_EXCEPTIONS", "EXTENSIONS", "KEY_DIRS", "KEY_FILES", "KEY_PATHS",
           "MASKED", "MAX_CONTENT_BYTES", "MAX_NAMED_BYTES", "configure", "content_bytes_reason", "content_reason", "deny_reason", "hardlink_reason", "note_denied", "note_masked", "special_reason"]
