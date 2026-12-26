"""nokker/tools/terminal_read.py — une commande de shell n'est une LECTURE sans carte que si le noyau l'analyse EN ENTIER.

Correctif du 22.12.2026 : `cat .env`, `cat prod.env`, `cat .e*v`, `grep -r mdp .` étaient classés en lecture (donc sans
carte) alors que le bac à sable voit tout le dossier de la session. Règle : lecture = PROUVÉE ; tout le reste = carte.

1. Programme, sous-commande et options dans la table fermée de `nokker/qa/effect_grammar.py` (seule source des
   programmes) ; sinon carte. Substitution, expansion `$`, redirection hors les neutres de `command_pieces`, `~`,
   affectation = carte. ENCHAÎNEMENT (23.12.2026) : `|`, `&&`, `;` et retour à la ligne (hors guillemets, sans
   continuation) relient des morceaux qui sont CHACUN, seul, une lecture acceptée par toutes les règles du module, jugés
   avec le MÊME contexte (racine, dossier de départ, budget de parcours et de git PARTAGÉ : un seul parcours borné par
   commande complète) ; aucun morceau ne change l'état du shell (`_SHELL_STATE` : `cd`, `export`, affectation, `source`,
   `set`, `exec`, `eval`, `trap`, `read`, mots réservés…, vérifiés AVANT la table) ; ≤ `MAX_PIECES` morceaux dès qu'un
   `&&`/`;` est présent ; morceau vide (`ls;;ls`, `ls &&`, `ls ;`), retour à la ligne DANS des guillemets ou `\r` dans un
   enchaînement = carte. `||`, `&` (arrière-plan), `|&` = carte. Découpage par le scanneur à guillemets de
   `command_pieces` (un `&&` entre guillemets est un argument) ; toute analyse incomplète (here-doc, groupe, `$`, accent
   grave, guillemet non fermé…) = carte.
2. Chaque CHEMIN est littéral, résolu (liens compris) DANS la racine de la session, et hors `read_deny.deny_reason`
   (chemin demandé ET chemin réel, seule source de la liste des secrets) ; un fichier régulier n'est pas un lien dur d'un
   secret de la racine ni un fichier qui contient une clé privée PEM ; un fichier spécial (tube, périphérique) = carte.
   `/proc/…`, `/dev/…` : refusés avant toute résolution (`read_deny.special_reason`).
3. Joker (`*`, `?`) : DÉVELOPPÉ PAR LE NOYAU dans la racine (≤ `MAX_GLOB` correspondances, fichiers cachés COMPRIS : plus
   large que le shell), chaque correspondance vérifiée comme un chemin nommé ; `[`, joker protégé mêlé, composant
   caché à joker (`.*` peut valoir `..`), correspondance qui commence par `-` ou tombe à la place d'un motif = carte.
4. Recherche RÉCURSIVE ou dossier passé à un programme qui lit le contenu (`grep -r`, `rg` sans chemin, `diff -r`…) :
   lecture seulement si le sous-arbre ne contient AUCUN nom de la liste. Parcours borné (`MAX_WALK` entrées,
   `WALK_SECONDS`), sans dossier sauté (`node_modules`, `.venv` compris), sans suivre les liens (un lien vers un
   dossier, vers un secret ou hors de la racine = carte), refait à chaque commande ; dépassement ou erreur = carte.
   `.git` (23.12.2026) : `grep` et `rg` sont EXÉCUTÉS avec son exclusion (`prepare` : `--exclude-dir=.git`, `--glob=!.git`
   en dernier) et leur parcours de contrôle l'ignore ; `.git` NOMMÉ à `grep`/`rg` (`grep -r x .git`) = carte ; les autres
   programmes (`diff -r`) le parcourent (`.git/config` est refusé par nom).
   Archive non compressée (`.tar`, `.cpio`, `.shar`) nommée ou dans le sous-arbre = carte (son contenu sort en clair).
   Programmes qui ne montrent que des NOMS (`ls`, `find` sans `-exec…`, `tree`, `du`, `stat`, `realpath`) : chemins dans
   la racine, sans test de secret.
5. git : toute commande git = carte ; le classement ne lance aucun git. Après accord, `git_refusal` (config lue en
   Python, liste de clés permises de `git_safe`, sous-modules, objets empruntés, greffes, crochets) refuse l'exécution
   dans un dépôt qui porte autre chose. À l'exécution : `exec_env` (`git_safe.protect` : aucun transport, aucune
   récupération implicite, ssh neutralisé) et `--no-ext-diff --no-textconv` (`prepare`).
6. Sans racine connue (`ssh_run` : hôte DISTANT, fichiers invisibles du noyau ; dossier courant d'un fil hors de la
   racine) : toute opérande qui ressemble à un chemin (`/`, `.` en tête, `~`, joker), tout dossier implicite d'une
   recherche (`grep -r`, `rg`, `find`, `tree`, `du`, `ls -R`) et tout git de contenu = carte ; restent lecture les
   commandes sans chemin (`uptime`, `df -h`, `systemctl is-active nginx`, `journalctl -u x -n 50`). Exception
   (23.12.2026) : `df` DISTANT avec un chemin (`df -h /`, `df /var/lib`) reste une lecture (tailles d'un système de
   fichiers, aucune donnée de fichier) : options fermées `_DF_REMOTE` (`--output=` : colonnes connues ; `-t`/`-x` : nom de
   type), opérande ABSOLUE, composants simples (pas de `..`, `.`, joker, `~`, `$`), hors `read_deny.special_reason`,
   `read_deny.deny_reason` et `_REMOTE_DF_DENY` (`/proc`, `/sys`, `/dev`, `/etc/shadow`…). Local : `df` inchangé.
7. Jamais lecture : `env`, `printenv`, `set`, `export`, `declare` (table : NEVER_READ), interpréteurs, scripts du
   dépôt, enveloppes ; ce qui montre les ARGUMENTS ou les VARIABLES d'un autre processus (23.12.2026 : `ps` hors
   colonnes fermées, `w`, `systemctl status|show|cat`) ; tout `docker` et tout `sqlite3` ; `journalctl` seulement
   NOMMÉ (sans joker, même développé) et BORNÉ (table). Toute sortie d'une lecture sans carte
   passe par le caviardage obligatoire (`nokker/tools/read_output_guard.py`), sinon elle n'est pas rendue.
8. CONTENU (23.12.2026) : un fichier NOMMÉ dont le contenu ENTIER (≤ 8 Mo, `read_deny.content_reason` ; au-delà :
   carte) ou un petit fichier (≤ 64 Ko) d'un sous-arbre parcouru dont le contenu est secret
   (`read_deny.content_bytes_reason` : clé PEM, URL à partie utilisateur, `extraheader`, jeton `.npmrc`…) = carte ;
   budget d'octets `WALK_BYTES` partagé par la commande ; objets du vrai dossier git (`<racine>/.git/objects`) non lus.
9. EXÉCUTION (23.12.2026) : une lecture sans carte tourne dans un PROCESSUS NEUF (`code.read_argv` : `env -i` +
   `exec_env`, `bash --noprofile --norc`), jamais dans le shell persistant de l'exécuteur, sur la commande `prepare`.

LIMITES CONNUES (écrites aussi dans docs/LOKKAL.md §7.4.1) :
- un secret sous un NOM BANAL n'est vu que par les règles de CONTENU (règle 8 ; un fichier de plus de 64 Ko n'est pas lu
  par un parcours récursif) ; un secret connu du seul caviardage peut sortir découpé en plusieurs lectures ou deviné par
  oracle (`grep -c`) : caviardage sans mémoire par fil ; `docker-compose.yml`, `wp-config.php`, `gradle.properties`, `wg0.conf` : caviardage seul ; une archive compressée ou un `.zip` (`cat x.zip`)
  sort en binaire que le caviardage ne lit pas (seules les archives non compressées sont refusées) ;
- un fichier créé ou un lien posé APRÈS le classement (entre la carte et l'exécution) n'est pas vu ;
- un lien dur vers un secret HORS de la racine n'est pas reconnu ;
- la configuration d'un DÉPÔT (`diff.<pilote>.textconv`, `diff.external`, `core.fsmonitor`, `core.pager`,
  `gpg.program`…) : vérifiée au classement (règle 5 : une clé à risque = carte) ; la config système et globale est
  coupée à l'exécution d'une lecture (`exec_env`) ; reste ouverte une config changée ENTRE le classement et
  l'exécution ; en bac docker, un chemin absolu hors du montage est jugé sur l'hôte ;
- le bac à sable monte TOUT le dossier de session : une commande approuvée lit tout (le masquage au montage est une
  étape suivante).
Journal : motif court seulement, jamais la commande ni un chemin.
"""
from __future__ import annotations

import glob as globmod
import os
import posixpath
import re
import shlex
import stat
import time
from contextvars import ContextVar
from dataclasses import dataclass, field

from nokker.tools import git_safe
from nokker.qa import effect_grammar as eg
from nokker.qa.command_pieces import _NEUTRAL_REDIRECT, operators, segments
from nokker.tools import read_deny

MAX_GLOB = 2_000  # correspondances d'un joker
MAX_WALK = 50_000  # entrées d'un parcours de sous-arbre
WALK_SECONDS = 3.0
GIT_SECONDS = 5.0  # historique
GIT_BYTES = 5 * 1024 * 1024
GIT_REACH_SECONDS = 2.0  # un appel git court du noyau (dossier git, objet désigné)
MAX_PIECES = 8  # morceaux d'une commande enchaînée par `&&` / `;`
WALK_BYTES = 32 * 1024 * 1024  # octets lus par un parcours (contenus des petits fichiers), budget de la commande


@dataclass(frozen=True)
class Where:
    """Où la commande tourne, vu du NOYAU. `root` : racine réelle de la session (None = rien n'est prouvable : hôte
    distant, dossier courant inconnu). `cwd` : dossier de départ de la commande (hôte). `mount` : chemin de la racine
    DANS le bac à sable (docker), pour lire un chemin absolu `/workspace/…`."""

    root: str | None = None
    cwd: str | None = None
    mount: str | None = None


class _Card(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass
class _Ctx:
    """Contexte d'UNE commande complète : le même pour tous ses morceaux (`|`, `&&`, `;`). Budgets PARTAGÉS : entrées et
    échéance des parcours de sous-arbre (`_walk`)."""

    where: Where
    secret_inodes: set[tuple[int, int]] | None = None
    walk_seen: int = 0
    walk_deadline: float | None = None
    walked: set[str] = field(default_factory=set)
    git_deadline: float | None = None
    walk_bytes: int = 0


_CURRENT: ContextVar[_Ctx | None] = ContextVar("terminal_read_ctx", default=None)  # budget git de la commande en cours


# ─────────────────────────────── classes de programmes ───────────────────────────────

_CONTENT = frozenset({"cat", "head", "tail", "wc", "file", "diff", "sort", "uniq", "cut"})
_NAMES = frozenset({"ls", "tree", "du", "stat", "realpath"})
_RECURSIVE_NAMES = frozenset({"tree", "du"})  # parcourent un dossier implicite
# Options dont la VALEUR est un chemin lu (ou une liste de chemins) : carte, quelle que soit la valeur.
_PATH_OPTIONS = {
    "grep": frozenset({"-f", "--file", "--exclude-from"}),
    "rg": frozenset({"-f", "--file"}),
    "file": frozenset({"-f", "--files-from"}),
    "diff": frozenset({"-X", "--exclude-from"}),
    "journalctl": frozenset({"--file", "-D", "--directory"}),
}
_GREP_RECURSIVE = frozenset({"-r", "-R", "--recursive", "--dereference-recursive", "-d", "--directories"})
_GREP_PATTERN_OPTS = frozenset({"-e", "--regexp", "-f", "--file"})
_FIND_EXPR_START = frozenset({"!", "(", ")", ","})
_FIND_PATH_VALUED = frozenset({"-newer", "-anewer", "-cnewer", "-samefile"})
# Archives NON compressées : les fichiers qu'elles portent (un `.env` archivé) sortent en clair par `cat`, `grep -a`.
_PLAIN_ARCHIVES = (".tar", ".cpio", ".shar")

# git
_GIT_NO_CONTENT = frozenset({"status", "branch", "rev-parse", "ls-files"})
_GIT_LOG_CONTENT = frozenset({"-p", "--patch", "-u", "--raw", "-S", "-G", "--full-diff", "-U", "--unified",
                              "--word-diff", "--check"})
_GIT_DIFF_SUMMARY = frozenset({"--stat", "--shortstat", "--numstat", "--name-only", "--name-status", "--quiet"})
# `git show` sans patch : résumé (noms, nombres) ou `-s`/`--no-patch` (métadonnées seules).
_GIT_SHOW_SUMMARY = _GIT_DIFF_SUMMARY | {"-s", "--no-patch"}
_HEX7 = re.compile(r"(?i)(?<![0-9a-z])[0-9a-f]{7,64}(?![0-9a-z])")
_REV_SUFFIX = re.compile(r"(?:[~^][0-9]*|\^\{[^}]*\})+$")


def _spec(prog: str) -> eg.Spec | None:
    entry = eg.READ_TABLE.get(prog)
    return entry if isinstance(entry, eg.Spec) else None


def _parse(prog: str, words: list[str], spec: eg.Spec) -> tuple[list[str], frozenset[str]]:
    why, ops, seen, _ = eg._parse(prog, [eg._Tok(w) for w in words], spec)
    if why:
        raise _Card(why)
    return ops, seen


# ─────────────────────────────── chemins ───────────────────────────────


def _in(root: str, path: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


def _looks_like_path(word: str) -> bool:
    return "/" in word or word.startswith((".", "~")) or any(c in word for c in "*?[")


def _host(word: str, where: Where) -> str:
    """Chemin de l'hôte d'un mot de la commande (relatif au dossier de départ ; `/workspace/…` traduit)."""
    if where.root is None or where.cwd is None:
        raise _Card("path:no-root")
    if word.startswith("~"):
        raise _Card("path:tilde")
    if read_deny.special_reason(word):
        raise _Card("path:special")
    if word.startswith("/"):
        m = where.mount
        if m and _in(m, posixpath.normpath(word)):
            rest = posixpath.normpath(word)[len(m.rstrip("/")):].lstrip("/")
            return os.path.join(where.root, rest) if rest else where.root
        return word
    return os.path.join(where.cwd, word)


def _rel(root: str, path: str) -> str:
    return os.path.relpath(path, root)


def _check_name_path(word: str, ctx: _Ctx) -> str:
    """Chemin dont on ne montre que le NOM : lexical et réel dans la racine. Rend le chemin réel."""
    where = ctx.where
    host = _host(word, where)
    root = where.root or ""
    if not _in(root, os.path.normpath(host)):
        raise _Card("path:outside")
    real = os.path.realpath(host)
    if not _in(root, real):
        raise _Card("path:outside")
    return real


def _check_content_path(word: str, ctx: _Ctx, *, skip_git: bool = False) -> None:
    """Chemin dont le CONTENU peut sortir : règle 2 (fichier) ou règle 4 (dossier). `skip_git` : le programme est
    exécuté avec l'exclusion de `.git` posée par le noyau (`prepare` : `grep`, `rg`), le parcours l'ignore aussi."""
    if word == "-":
        return  # entrée standard : le morceau précédent du tube, lui-même analysé
    where = ctx.where
    host = _host(word, where)
    root = where.root or ""
    lex = os.path.normpath(host)
    if not _in(root, lex):
        raise _Card("path:outside")
    why = read_deny.deny_reason(_rel(root, lex))
    if why:
        raise _Card(f"secret:{why}")
    real = os.path.realpath(host)
    if not _in(root, real):
        raise _Card("path:outside")
    why = read_deny.deny_reason(_rel(root, real))
    if why:
        raise _Card(f"secret:{why}")
    try:
        st = os.stat(real)
    except FileNotFoundError:
        return  # rien à lire (lien cassé, fichier absent) : la commande échouera
    except OSError:
        raise _Card("path:error") from None
    if stat.S_ISDIR(st.st_mode):
        _walk(real, ctx, skip_git=skip_git)
    elif stat.S_ISREG(st.st_mode):
        if real.lower().endswith(_PLAIN_ARCHIVES):
            raise _Card("archive")
        if st.st_nlink > 1 and (st.st_dev, st.st_ino) in _secret_inodes(ctx):
            raise _Card("secret:hardlink")
        why = read_deny.content_reason(real)
        if why:
            raise _Card(f"secret:{why}")
    else:
        raise _Card("path:special-file")


def _walk(top: str, ctx: _Ctx, *, collect: set[tuple[int, int]] | None = None, skip_git: bool = False) -> None:
    """Règle 4 : aucun nom de la liste sous `top` (borné, sans suivre les liens). Avec `collect` : ne refuse rien, range
    les inodes des fichiers secrets (pour les liens durs). `skip_git` : les dossiers `.git` (à toute profondeur) ne sont
    pas parcourus, comme par `grep --exclude-dir=.git` / `rg --glob=!.git` que le noyau pose à l'exécution."""
    root = ctx.where.root or ""
    key = f"{int(skip_git)}:{top}"
    if collect is None:
        if key in ctx.walked:
            return  # même sous-arbre déjà parcouru (et accepté) par un autre morceau de la commande
        if ctx.walk_deadline is None:
            ctx.walk_deadline = time.monotonic() + WALK_SECONDS
        deadline, seen = ctx.walk_deadline, ctx.walk_seen  # budget PARTAGÉ par toute la commande
    else:
        deadline, seen = time.monotonic() + WALK_SECONDS, 0
    stack = [top]
    try:
        while stack:
            d = stack.pop()
            with os.scandir(d) as it:
                for e in it:
                    seen += 1
                    if seen > MAX_WALK or time.monotonic() > deadline:
                        raise _Card("walk:limit")
                    rel = _rel(root, e.path)
                    secret = read_deny.deny_reason(rel)
                    if e.is_symlink():
                        if collect is not None:
                            continue
                        target = os.path.realpath(e.path)
                        if not _in(root, target):
                            raise _Card("walk:link-outside")
                        if secret or read_deny.deny_reason(_rel(root, target)):
                            raise _Card("walk:secret")
                        if os.path.isdir(target):
                            raise _Card("walk:link-dir")  # `grep -R`, `rg -L` le suivraient
                        continue
                    if skip_git and e.name == ".git" and e.is_dir(follow_symlinks=False):
                        continue  # exclu à l'exécution (`prepare`)
                    if secret and collect is None:
                        raise _Card("walk:secret")
                    if e.is_dir(follow_symlinks=False):
                        stack.append(e.path)
                    elif e.is_file(follow_symlinks=False):
                        st = e.stat(follow_symlinks=False)
                        if collect is not None:
                            if secret:
                                collect.add((st.st_dev, st.st_ino))
                        elif e.name.lower().endswith(_PLAIN_ARCHIVES):
                            raise _Card("walk:archive")
                        elif st.st_nlink > 1 and (st.st_dev, st.st_ino) in _secret_inodes(ctx):
                            raise _Card("walk:hardlink")
                        else:
                            _walk_content(e.path, st.st_size, ctx)
                    elif collect is None:
                        raise _Card("walk:special-file")
    except OSError:
        raise _Card("walk:error") from None
    finally:
        if collect is None:
            ctx.walk_seen = seen
    if collect is None:
        ctx.walked.add(key)


def _walk_content(path: str, size: int, ctx: _Ctx) -> None:
    """Règle 4, CONTENU (23.12.2026) : un petit fichier (≤ `read_deny.MAX_CONTENT_BYTES`) du sous-arbre dont le contenu
    est secret (URL à identifiants, jeton `.npmrc`, clé PEM…, `read_deny.content_bytes_reason`) = carte. Budget d'octets
    PARTAGÉ par la commande (`WALK_BYTES`) ; dépassement ou erreur = carte. Les objets du VRAI dossier git de la racine
    (`<racine>/.git/objects`, compressés : rien n'y est lisible en clair par grep) ne sont pas lus ; un dossier
    `x/.git/objects/` quelconque est jugé comme le reste. Un fichier plus grand n'est pas lu ici (limite écrite)."""
    if size > read_deny.MAX_CONTENT_BYTES or size == 0:
        return
    if _in(os.path.join(ctx.where.root or "", ".git", "objects"), path):
        return
    ctx.walk_bytes += size
    if ctx.walk_bytes > WALK_BYTES:
        raise _Card("walk:limit")
    try:
        with open(path, "rb") as f:
            data = f.read(read_deny.MAX_CONTENT_BYTES)
    except OSError:
        raise _Card("walk:error") from None
    if read_deny.content_bytes_reason(os.path.basename(path), data):
        raise _Card("walk:secret-content")


def _secret_inodes(ctx: _Ctx) -> set[tuple[int, int]]:
    """Inodes des fichiers secrets de la racine (une fois par classement ; borné comme un parcours, échec = carte)."""
    if ctx.secret_inodes is None:
        found: set[tuple[int, int]] = set()
        _walk(ctx.where.root or "", ctx, collect=found)
        ctx.secret_inodes = found
    return ctx.secret_inodes


# ─────────────────────────────── jokers ───────────────────────────────


def _expand(tok: eg._Tok, ctx: _Ctx) -> list[str]:
    """Correspondances d'un mot à joker NON protégé (règle 3), triées ; aucune correspondance : le mot tel quel."""
    where = ctx.where
    text = tok.text
    if where.root is None or where.cwd is None:
        raise _Card("glob:no-root")
    if tok.qwild or "[" in text or text.startswith("~"):
        raise _Card("glob:form")
    for comp in text.split("/"):
        if comp.startswith(".") and any(c in comp for c in "*?"):
            raise _Card("glob:dot")  # `.*` vaut aussi `.` et `..` pour le shell
    if text.startswith("/"):
        host = _host(text, where)  # `/workspace/*` → chemin de l'hôte, motifs compris
        pattern, root_dir, prefix_host, prefix_word = host, None, "", ""
        if host != text:
            prefix_host, prefix_word = where.root or "", (where.mount or "").rstrip("/")
    else:
        pattern, root_dir, prefix_host, prefix_word = text, where.cwd, "", ""
    out: list[str] = []
    try:
        for m in globmod.iglob(pattern, root_dir=root_dir, include_hidden=True):
            if len(out) >= MAX_GLOB:
                raise _Card("glob:limit")
            if prefix_host and _in(prefix_host, m):
                m = prefix_word + m[len(prefix_host.rstrip("/")):]
            out.append(m)
    except _Card:
        raise
    except (OSError, ValueError, RecursionError):
        raise _Card("glob:error") from None
    if any(m.startswith("-") for m in out):
        raise _Card("glob:option")
    return sorted(out) if out else [text]


# ─────────────────────────────── programmes ───────────────────────────────


def _program(words: list[str], globbed: set[int], ctx: _Ctx) -> None:
    """Règles 2 à 7 sur une sous-commande déjà reconnue par la table (mots littéraux)."""
    prog = posixpath.basename(words[0])
    args = words[1:]
    remote = ctx.where.root is None
    gl = {i - 1 for i in globbed}  # indices dans `args`

    if remote:
        if prog == "df":
            _remote_df(args)  # seule exception distante : tailles d'un système de fichiers, aucune donnée de fichier
            return
        for w in args:
            if not w.startswith("-") and _looks_like_path(w):
                raise _Card("remote:path")

    if prog in _PATH_OPTIONS:
        spec = _spec(prog)
        if spec is not None:
            _, seen = _parse(prog, args, spec)
            if seen & _PATH_OPTIONS[prog]:
                raise _Card(f"option-path:{prog}")

    if prog == "git":
        if gl:
            raise _Card("glob:git")
        _git(args, ctx)
        return
    if prog in ("docker", "journalctl"):
        if gl:
            raise _Card("glob:name")  # conteneur ou unité NOMMÉ : jamais un joker, même développé
        if prog == "docker" and any(w in ("inspect", "top") for w in args):
            raise _Card("env:docker")  # défense en profondeur (absents de la table)
        return
    if prog == "systemctl":
        if any(w in ("show", "cat", "status", "show-environment") for w in args):
            raise _Card("env:systemctl")  # défense en profondeur (absents de la table)
        return
    if prog == "find":
        _find(args, gl, ctx)
        return
    if prog == "sqlite3":
        base = _sqlite_base(args)
        if base is not None:
            if remote:
                raise _Card("remote:path")
            _check_content_path(base, ctx)
        return
    if prog in ("grep", "rg"):
        _grep(prog, args, {args[i] for i in gl}, ctx)
        return
    spec = _spec(prog)
    if prog in _CONTENT:
        ops, _ = _parse(prog, args, spec) if spec else ([], frozenset())
        for w in ops:
            if remote and w != "-":
                raise _Card("remote:path")
            _check_content_path(w, ctx)
        return
    if prog in _NAMES:
        ops, seen = _parse(prog, args, spec) if spec else ([], frozenset())
        if remote:
            if ops or prog in _RECURSIVE_NAMES or (prog == "ls" and seen & {"-R", "--recursive"}):
                raise _Card("remote:recursive")
            return
        for w in ops:
            _check_name_path(w, ctx)
        return
    # Programmes sans chemin (pwd, uptime, df, ps, journalctl…) : un joker développé ne montre que des noms.
    for i in gl:
        _check_name_path(args[i], ctx)


_DF_COLUMNS = frozenset({"source", "fstype", "itotal", "iused", "iavail", "ipcent", "size", "used", "avail", "pcent",
                         "file", "target"})
_FS_TYPE = re.compile(r"[a-z0-9][a-z0-9._+-]{0,31}")
_PATH_COMPONENT = re.compile(r"[A-Za-z0-9_@+-][A-Za-z0-9._@+-]{0,254}")


def _df_columns(v: str) -> bool:
    cols = v.split(",")
    return bool(v) and all(c in _DF_COLUMNS for c in cols)


def _fs_type(v: str) -> bool:
    return bool(_FS_TYPE.fullmatch(v))


# `df` sur un hôte DISTANT : options sans chemin de sortie ni fichier lu ; toute autre option = carte.
_DF_REMOTE = eg.Spec(
    flags=frozenset({"-h", "-H", "-k", "-m", "-T", "-i", "-l", "-P", "-a", "--human-readable", "--si", "--print-type",
                     "--inodes", "--local", "--portability", "--all", "--total"}),
    valued=frozenset({"-t", "--type", "-x", "--exclude-type"}),
    optval=frozenset({"--output"}),
    values={"-t": _fs_type, "--type": _fs_type, "-x": _fs_type, "--exclude-type": _fs_type, "--output": _df_columns},
)
# Chemins distants jamais nommés, même à `df` (préfixe de chaîne : `/devices` est refusé aussi, c'est voulu).
_REMOTE_DF_DENY = ("/proc", "/sys", "/dev", "/etc/shadow", "/etc/gshadow", "/etc/sudoers", "/etc/ssh",
                   "/etc/ssl/private", "/run/secrets", "/root/.ssh")


def _remote_df(args: list[str]) -> None:
    """Règle 6, exception `df` : options de `_DF_REMOTE`, chaque opérande est un chemin ABSOLU à composants simples
    (lettres, chiffres, `._@+-`, ni `.` ni `..`), hors `special_reason`, `deny_reason` et `_REMOTE_DF_DENY`."""
    ops, _ = _parse("df", args, _DF_REMOTE)
    for w in ops:
        if not w.startswith("/") or len(w) > 1024:
            raise _Card("remote:df-path")
        body = w.rstrip("/") if w != "/" else ""
        if w.endswith("//"):
            raise _Card("remote:df-path")
        for comp in body.split("/")[1:]:
            if comp in (".", "..") or not _PATH_COMPONENT.fullmatch(comp):
                raise _Card("remote:df-path")
        norm = body or "/"
        if read_deny.special_reason(norm) or read_deny.deny_reason(norm):
            raise _Card("remote:df-secret")
        if any(norm.lower().startswith(p) for p in _REMOTE_DF_DENY):
            raise _Card("remote:df-secret")


def _sqlite_base(args: list[str]) -> str | None:
    i = 0
    while i < len(args):
        w = args[i]
        if not w.startswith("-"):
            return w
        i += 2 if "-" + w.lstrip("-") in eg._SQLITE_VALUED else 1
    return None


def _grep(prog: str, args: list[str], glob_values: set[str], ctx: _Ctx) -> None:
    spec = _spec(prog)
    if spec is None:
        raise _Card(f"program:{prog}")
    ops, seen = _parse(prog, args, spec)
    if prog == "rg" and "--type-list" in seen:
        return
    names_only = prog == "rg" and "--files" in seen
    has_pattern = not names_only and not (seen & _GREP_PATTERN_OPTS)
    if has_pattern and ops and ops[0] in glob_values:
        raise _Card("glob:pattern")  # le shell aurait pu mettre n'importe quelle correspondance à la place du motif
    files = ops[1:] if has_pattern else ops
    recursive = prog == "rg" or bool(seen & _GREP_RECURSIVE)
    if not files and recursive:
        if ctx.where.root is None:
            raise _Card("remote:recursive")
        files = ["."]
    for w in files:
        if ".git" in posixpath.normpath(w).split("/"):
            if prog == "grep" and w in glob_values and posixpath.basename(posixpath.normpath(w)) == ".git":
                continue  # `grep -r x *` : GNU grep saute aussi un dossier `.git` de la ligne de commande (--exclude-dir)
            raise _Card("git:dir")  # `.git` NOMMÉ (`grep -r x .git`) : carte
        if names_only:
            _check_name_path(w, ctx)
        else:
            _check_content_path(w, ctx, skip_git=True)


def _find(args: list[str], gl: set[int], ctx: _Ctx) -> None:
    i = 0
    while i < len(args) and args[i] in ("-L", "-H", "-P"):
        i += 1
    paths: list[str] = []
    while i < len(args) and not args[i].startswith("-") and args[i] not in _FIND_EXPR_START:
        paths.append(args[i])
        i += 1
    for j in range(i, len(args)):
        if j in gl and args[j] in _FIND_EXPR_START:
            raise _Card("glob:find")
    if ctx.where.root is None:
        raise _Card("remote:recursive")
    for p in paths or ["."]:
        _check_name_path(p, ctx)
    for j in range(i, len(args) - 1):
        if args[j] in _FIND_PATH_VALUED:
            _check_name_path(args[j + 1], ctx)


# ─────────────────────────────── git ───────────────────────────────

_GIT_CONF = git_safe.CONF  # point de passage unique (git_safe)
# Environnement FIXE d'une lecture (23.12.2026) : celui d'un git lancé par le noyau (`_git_out`) et celui de toute lecture
# sans carte exécutée par le terminal (`exec_env`, processus neuf `env -i`). Rien n'est hérité : ni PATH ni `LD_*` ni
# `GIT_*` ni `BASH_ENV`/`ENV` ni `RIPGREP_*`/`PYTHON*` posés par une commande approuvée. Config git système et globale
# coupées, aucun verrou optionnel (`git status` ne réécrit pas l'index), crochets, fsmonitor, pager et éditeur neutralisés
# en portée « commande » (`GIT_CONFIG_*`, équivalent de `-c`).
# PATH : les dossiers système D'ABORD, `/usr/local` EN DERNIER (même ordre que `code.SCRIPT_PATH`) : un programme déposé
# dans /usr/local/bin ne masque jamais celui du système (`ls`, `cat`, `git`…), et un programme qui n'existe que là
# (`rg` installé à part) reste trouvé.
READ_PATH = "/usr/bin:/bin:/usr/sbin:/sbin:/usr/local/bin:/usr/local/sbin"
_GIT_EXEC_CONFIG = (("safe.directory", "*"), ("core.hooksPath", "/dev/null"), ("core.fsmonitor", "false"),
                    ("core.pager", "cat"), ("core.editor", "false"), ("protocol.allow", "never"),
                    ("log.showSignature", "false"))


def exec_env(home: str) -> dict[str, str]:
    """Environnement COMPLET (rien d'autre) d'une lecture sans carte : PATH fixe sans `.`, HOME, langue, terminal, git."""
    env = {"PATH": READ_PATH, "HOME": home or "/tmp", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "TERM": "dumb",
           "PAGER": "cat", "GIT_CONFIG_COUNT": str(len(_GIT_EXEC_CONFIG))}
    for i, (k, v) in enumerate(_GIT_EXEC_CONFIG):
        env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"] = k, v
    # Aucun transport (GIT_ALLOW_PROTOCOL vide), aucune récupération implicite, ssh neutralisé (`git_safe.protect`).
    return git_safe.protect(env)


def _git_env() -> dict[str, str]:
    env = exec_env("/tmp")
    env["LC_ALL"] = "C"
    return env


# Le classement ne lance aucun git : `_git` est une carte, `git_refusal` lit la config en Python.


# Clés de configuration d'un DÉPÔT (dépôt inconnu = config HOSTILE) qui font lancer un programme ou changent ce qu'une
# lecture montre : présentes dans la config LOCALE (`config`, `config.worktree`, lues EN PYTHON par le noyau, jamais par
# git) = carte. Sections entières (`alias.*`, `include.*`… : toute clé de la section, sous-section comprise) et clés
# `section.clé` (toute sous-section : `[diff "x"] textconv`). Une inclusion (`include.*`, `includeIf.*`) est une carte :
# aucun fichier inclus n'est suivi.
_GIT_RISKY_SECTIONS = frozenset({
    "pager", "filter", "include", "includeif", "alias", "credential", "gpg", "uploadpack", "protocol", "interactive",
    "diff", "merge",  # sections entières (comme avant le 23.12.2026), plus large que `diff.*.textconv`, `merge.*.driver`
    "sequence", "ssh", "log", "format", "status", "color", "grep", "blame", "mergetool", "difftool", "tar", "gc",
    "maintenance", "submodule", "fetch"})
_GIT_RISKY_KEYS = frozenset({
    "core.fsmonitor", "core.hookspath", "core.pager", "core.editor", "core.sshcommand", "core.gitproxy", "core.worktree",
    "core.askpass", "core.attributesfile", "core.alternaterefscommand", "diff.textconv", "diff.command", "diff.external",
    "merge.driver"})
GIT_CONFIG_MAX = 1024 * 1024  # octets d'un fichier de config lu par le noyau ; au-delà : carte


def config_keys(data: bytes) -> list[tuple[str, str | None, str]] | None:
    """Clés (section en minuscules, sous-section ou None, nom en minuscules) d'un fichier de config git, selon la
    grammaire de git (`config.c` : en-tête et clé sur la même ligne, `[a "b"]`, ancienne forme `[a.b]`, commentaires
    `#`/`;`, valeurs entre guillemets, échappements, continuation par barre oblique inverse en fin de ligne). Forme non reconnue : None (carte)."""
    text = data.decode("utf-8", "replace")
    if text.startswith("﻿"):
        text = text[1:]
    text = text.replace("\r\n", "\n")
    keys: list[tuple[str, str | None, str]] = []
    section: str | None = None
    sub: str | None = None
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c == "\n" or c in " \t":
            i += 1
            continue
        if c in "#;":
            j = text.find("\n", i)
            i = n if j < 0 else j + 1
            continue
        if c == "[":
            j = i + 1
            while j < n and (text[j].isalnum() or text[j] in "-."):
                j += 1
            name = text[i + 1:j].lower()
            if not name:
                return None
            if j < n and text[j] == "]":
                section, sub = name, None
                if "." in name:  # ancienne forme `[section.sous]`
                    section, sub = name.split(".", 1)
                i = j + 1
                continue
            if j >= n or text[j] not in " \t" or "." in name:
                return None
            while j < n and text[j] in " \t":
                j += 1
            if j >= n or text[j] != '"':
                return None
            j += 1
            buf: list[str] = []
            while j < n and text[j] != '"':
                if text[j] == "\n":
                    return None
                if text[j] == "\\":
                    j += 1
                    if j >= n or text[j] == "\n":
                        return None
                buf.append(text[j])
                j += 1
            if j + 1 >= n or text[j + 1] != "]":
                return None
            section, sub = name, "".join(buf)
            i = j + 2
            continue
        if not c.isalpha() or section is None:
            return None
        j = i
        while j < n and (text[j].isalnum() or text[j] == "-"):
            j += 1
        keys.append((section, sub, text[i:j].lower()))
        while j < n and text[j] in " \t":
            j += 1
        if j >= n or text[j] == "\n":
            i = j
            continue
        if text[j] in "#;":
            i = j
            continue
        if text[j] != "=":
            return None
        j += 1
        quoted = False
        while j < n:  # valeur : jusqu'à la fin de ligne hors guillemets et hors continuation
            ch = text[j]
            if ch == "\n":
                if quoted:
                    return None
                break
            if ch == "\\":
                j += 2  # `\` + caractère (dont `\` + fin de ligne : continuation)
                continue
            if ch == '"':
                quoted = not quoted
            elif ch in "#;" and not quoted:
                k = text.find("\n", j)
                j = n if k < 0 else k
                break
            j += 1
        i = j
    return keys


def _read_config(path: str) -> bytes | None:
    """Contenu d'un fichier de config (absent : b"") ; trop gros, lien, illisible : None (carte)."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return b""
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_size > GIT_CONFIG_MAX:
        return None
    try:
        with open(path, "rb") as f:
            data = f.read(GIT_CONFIG_MAX + 1)
    except OSError:
        return None
    return data if len(data) <= GIT_CONFIG_MAX else None


def _find_repo(root: str, start: str) -> tuple[str, str, str] | None:
    """(git-dir, dossier commun, dossier qui porte `.git`) du dépôt de `start`, trouvés EN PYTHON comme git le fait :
    on remonte de `start` jusqu'à `root` (jamais au-dessus), `.git` dossier ou fichier `gitdir: …`, puis `commondir`.
    Aucun dépôt : None. Forme inattendue (lien symbolique, fichier illisible) : ValueError (refus)."""
    root, d = os.path.realpath(root), os.path.realpath(start)
    if not _in(root, d):
        return None
    while True:
        p = os.path.join(d, ".git")
        try:
            st = os.lstat(p)
        except FileNotFoundError:
            st = None
        if st is not None:
            if stat.S_ISDIR(st.st_mode):
                git_dir = p
            elif stat.S_ISREG(st.st_mode) and st.st_size <= 4096:
                with open(p, encoding="utf-8", errors="strict") as f:
                    txt = f.read().strip()
                if not txt.startswith("gitdir: ") or "\n" in txt:
                    raise ValueError("gitfile")
                git_dir = os.path.realpath(os.path.join(d, txt[8:].strip()))
            else:
                raise ValueError(".git")
            common = git_dir
            try:
                with open(os.path.join(git_dir, "commondir"), encoding="utf-8", errors="strict") as f:
                    common = os.path.realpath(os.path.join(git_dir, f.read().strip()))
            except FileNotFoundError:
                pass
            return git_dir, common, d
        if d == root:
            return None
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent


GIT_SCAN_MAX = 200_000  # entrées parcourues au plus pour trouver les dépôts d'un dossier de travail


def git_refusal_workspace(root: str, limit: int = GIT_SCAN_MAX) -> str | None:
    """Tous les dépôts git du dossier de travail (`.git` dossier ou fichier, dépôt NU : `HEAD` + `objects/` + `refs/`), un
    seul refusé par `git_refusal` = refus. Liens symboliques jamais suivis. Au-delà de `limit` entrées : « git:scan »."""
    root = os.path.realpath(root)
    stack, seen = [root], 0
    found: list[str] = []
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                entries = list(it)
        except OSError:
            return "git:scan"  # dossier illisible : rien n'est prouvable, refus
        names = {e.name for e in entries}
        if ".git" in names:
            found.append(d)
        elif "HEAD" in names and "objects" in names and "refs" in names:
            found.append(d)  # dépôt NU : examiné comme un git-dir
        for e in entries:
            seen += 1
            if seen > limit:
                return "git:scan"
            try:
                if e.is_dir(follow_symlinks=False) and e.name != ".git":
                    stack.append(e.path)
            except OSError:
                return "git:scan"
    for d in found:
        why = git_refusal(root, [d]) if os.path.lexists(os.path.join(d, ".git")) else _bare_refusal(d)
        if why:
            return why
    return None


def _bare_refusal(git_dir: str) -> str | None:
    """Dépôt NU trouvé dans le dossier de travail : sa config et ses extras, comme un `.git`."""
    try:
        why = git_safe.repo_extras_refused(git_dir, git_dir, None)
        if why:
            return why
        data = _read_config(os.path.join(git_dir, "config"))
        keys = None if data is None else config_keys(data)
        if keys is None or not git_safe.keys_allowed(keys):
            return "git:config"
    except (OSError, UnicodeError, ValueError):
        return "git:config"
    return None


def git_refusal(root: str, starts: list[str]) -> str | None:
    """Une commande git APPROUVÉE s'exécute-t-elle dans un dépôt dont la config (lue EN PYTHON, jamais par git) ne
    contient QUE des clés permises (`git_safe.keys_allowed`), sans sous-module, objets empruntés ni greffes ? Motif
    court du refus, ou None. `starts` : dossier courant et chemins nommés par la commande (dossiers seulement). Toute
    erreur de lecture : refus (« git:config »)."""
    for start in starts:
        try:
            found = _find_repo(root, start)
            if found is None:
                continue
            git_dir, common, top = found
            why = git_safe.repo_extras_refused(git_dir, common, top)
            if why:
                return why
            files = {os.path.realpath(os.path.join(d, f)) for d in (git_dir, common) for f in ("config", "config.worktree")}
            for path in sorted(files):
                data = _read_config(path)
                keys = None if data is None else config_keys(data)
                if keys is None or not git_safe.keys_allowed(keys):
                    return "git:config"
        except (OSError, UnicodeError, ValueError):
            return "git:config"
    return None


def _git(args: list[str], ctx: _Ctx) -> None:
    """Toute commande git du terminal demande une carte ; le classement ne lance aucun git."""
    raise _Card("git:card")


# ─────────────────────────────── classement ───────────────────────────────


# Mots qui CHANGENT l'état du shell (dossier, variables, options, fonctions, descripteurs, tâches) ou ouvrent une
# construction que le noyau n'analyse pas : jamais un morceau de lecture, vérifiés AVANT la table (défense en
# profondeur : un ajout futur à la table ne les rendrait pas lisibles). Affectation (`A=b`, seule ou en préfixe) : idem.
_SHELL_STATE = frozenset({
    "cd", "pushd", "popd", "dirs", "export", "unset", "alias", "unalias", "function", "source", ".", "set", "shopt",
    "umask", "exec", "eval", "trap", "read", "readarray", "mapfile", "declare", "local", "typeset", "readonly",
    "ulimit", "hash", "enable", "builtin", "command", "wait", "fg", "bg", "jobs", "disown", "suspend", "exit",
    "return", "logout", "break", "continue", "shift", "let", "getopts", "complete", "compgen", "compopt", "history",
    "fc", "kill", "caller", "coproc", "time", "times", "type", "printf", "test", "[", "[[", "]]", "!", "{", "}",
    "case", "esac", "for", "select", "while", "until", "if", "then", "elif", "else", "fi", "do", "done", "in",
})
_CHAIN = frozenset({"&&", ";", "\n"})
_ALLOWED_OPS = _CHAIN | {"|"}


def _state_reason(first: str) -> str | None:
    if first in _SHELL_STATE or posixpath.basename(first) in _SHELL_STATE:
        return f"state:{eg._safe(posixpath.basename(first) or first)}"
    name, eq, _ = first.partition("=")
    if eq and name.isascii() and name.isidentifier():
        return "state:assignment"
    if first.endswith("()") or "(" in first:
        return "state:function"
    return None


def classify(command: object, where: Where | None = None) -> eg.EffectVerdict:
    """Lecture PROUVÉE (règles du module), ou effet avec un motif court (jamais la commande ni un chemin)."""
    where = where or Where()
    if not isinstance(command, str) or not command.strip():
        return eg.EffectVerdict(False, "empty")
    segs = segments(command)
    ops = operators(command)
    if segs is None or ops is None:
        return eg.EffectVerdict(False, "unparsable")
    if any(o not in _ALLOWED_OPS for o in ops):
        return eg.EffectVerdict(False, "operator")  # `||`, `&`, `|&`
    if len(ops) != len(segs) - 1:
        return eg.EffectVerdict(False, "chain:empty")  # `ls;;ls`, `ls &&`, `ls ;`, `; ls`, `ls |`
    if any(o in _CHAIN for o in ops):
        if len(segs) > MAX_PIECES:
            return eg.EffectVerdict(False, "chain:length")
        if "\r" in command or any("\n" in s for s in segs):
            return eg.EffectVerdict(False, "chain:newline")  # `\r` (pas un séparateur pour bash), retour DANS des guillemets
    ctx = _Ctx(where)
    token = _CURRENT.set(ctx)
    try:
        for seg in segs:
            toks, why = eg.tokens(seg)
            if toks is None:
                return eg.EffectVerdict(False, why or "unparsable")
            if not toks:
                return eg.EffectVerdict(False, "empty")
            why = _state_reason(toks[0].text)
            if why:
                return eg.EffectVerdict(False, why)
            if toks[0].wild:
                return eg.EffectVerdict(False, "glob")
            words: list[str] = []
            globbed: set[int] = set()
            for t in toks:
                if t.text.startswith("~"):
                    raise _Card("path:tilde")
                if t.wild:
                    for m in _expand(t, ctx):
                        globbed.add(len(words))
                        words.append(m)
                else:
                    words.append(t.text)
            why = eg.words_reason(words)
            if why:
                return eg.EffectVerdict(False, why)
            _program(words, globbed, ctx)
    except _Card as c:
        return eg.EffectVerdict(False, c.reason)
    finally:
        _CURRENT.reset(token)
    if prepare(command) is None:
        return eg.EffectVerdict(False, "rewrite")
    return eg.EffectVerdict(True, None)


# ─────────────────────────────── exécution ───────────────────────────────

_SAFE_GLOB_WORD = re.compile(r"[A-Za-z0-9_./*?@%+,:=-]+")
_GIT_NO_EXTERNAL = ("--no-ext-diff", "--no-textconv")


def _requote(tok: eg._Tok) -> str | None:
    if tok.wild:  # joker NON protégé : il doit rester un joker pour le shell (mot sans autre caractère spécial)
        return tok.text if not tok.qwild and _SAFE_GLOB_WORD.fullmatch(tok.text) else None
    return shlex.quote(tok.text)


def _rewrite(seg: str) -> str | None:
    """Une sous-commande de lecture, telle qu'EXÉCUTÉE : `grep` reçoit `--exclude-dir=.git`, `rg` reçoit `--glob=!.git`
    en DERNIÈRE option (la dernière glob l'emporte, même après `--hidden`, `-uu`, `--no-ignore`), `git log|show|diff`
    reçoivent `--no-ext-diff --no-textconv`. Les autres : inchangées. Mots reconstruits depuis l'analyse (littéraux),
    redirections neutres remises en fin. Reconstruction impossible : None (carte)."""
    toks, _ = eg.tokens(seg)
    if not toks:
        return None
    prog = posixpath.basename(toks[0].text)
    texts = [t.text for t in toks]
    if prog == "grep":
        at, extra = 1, ["--exclude-dir=.git"]
    elif prog == "rg":
        at, extra = (texts.index("--") if "--" in texts else len(texts)), ["--glob=!.git"]
    elif prog == "git":
        at = 1
        while at < len(texts) and texts[at] in ("--no-pager", "-P"):
            at += 1
        if at >= len(texts) or texts[at] not in ("log", "show", "diff"):
            return seg
        at, extra = at + 1, list(_GIT_NO_EXTERNAL)
    else:
        return seg
    words: list[str] = []
    for t in toks:
        q = _requote(t)
        if q is None:
            return None
        words.append(q)
    words[at:at] = [shlex.quote(x) for x in extra]
    words += [m.group(0) for m in _NEUTRAL_REDIRECT.finditer(seg)]
    return " ".join(words)


def prepare(command: str) -> str | None:
    """La commande RÉELLEMENT exécutée pour une lecture sans carte (`_rewrite` sur chaque morceau, opérateurs gardés),
    ou None (carte). `classify` exige qu'elle existe."""
    segs, ops = segments(command), operators(command)
    if segs is None or ops is None or len(ops) != len(segs) - 1:
        return None
    out: list[str] = []
    for i, seg in enumerate(segs):
        new = _rewrite(seg)
        if new is None:
            return None
        if i:
            out.append("\n" if ops[i - 1] == "\n" else f" {ops[i - 1]} ")
        out.append(new)
    return "".join(out)


__all__ = ["GIT_BYTES", "GIT_SECONDS", "MAX_GLOB", "MAX_PIECES", "MAX_WALK", "READ_PATH", "WALK_SECONDS", "Where",
           "classify", "config_keys", "exec_env", "git_refusal", "git_refusal_workspace", "prepare"]
