"""Point de passage unique des protections de tout git lancé par le noyau.

Deux protections, toujours ensemble :
1. l'ENVIRONNEMENT (`env`) passe avant toute config du dépôt :
   - `GIT_ALLOW_PROTOCOL` = la liste des protocoles permis ; vide pour une lecture, donc aucun transport ;
   - `GIT_NO_LAZY_FETCH=1` : aucune récupération implicite d'objets ;
   - `GIT_SSH_COMMAND=false` / `GIT_SSH=false` : passent avant `core.sshCommand` ;
   - config système et globale coupées, aucun prompt, ni askpass ni objets de remplacement ;
2. une LISTE DE CLÉS PERMISES pour la config d'un dépôt du dossier de travail : seules des clés connues et inoffensives ;
   toute autre clé, inclusion, sous-module, objet emprunté (`alternates`) ou crochet : refus.

`tests/unit/tools/test_git_safe.py` échoue si un fichier du noyau lance git sans passer par ce module (liste fermée
d'exceptions nommées, chacune avec sa raison).
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping

GIT = "git"

# Options `-c` d'un git lancé par le noyau, en portée « commande » (elles s'ajoutent à `env`, qui reste la vraie barrière
# des transports). `log.showSignature=false` : aucun programme gpg lancé par une lecture d'historique.
CONF: tuple[str, ...] = (
    "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-c", "core.pager=cat", "-c", "core.editor=false",
    "-c", "core.askPass=", "-c", "credential.helper=", "-c", "protocol.allow=never", "-c", "log.showSignature=false",
    "-c", "safe.directory=*")

# Variables d'environnement git de protection. `GIT_ALLOW_PROTOCOL` est réglé par `env(allow=…)` : chaîne vide = aucun.
_FIXED = {
    "GIT_NO_LAZY_FETCH": "1",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_OPTIONAL_LOCKS": "0",
    "GIT_NO_REPLACE_OBJECTS": "1",
    "GIT_SSH_COMMAND": "false",
    "GIT_SSH": "false",
    "GIT_ASKPASS": "",
    "SSH_ASKPASS": "",
    "GIT_PAGER": "cat",
}


def protect(env: Mapping[str, str] | None = None, *, allow: Iterable[str] = (), keep: Iterable[str] = (),
            isolate_config: bool = True) -> dict[str, str]:
    """`env` (copie), plus les protections ci-dessus. Les `GIT_*` hérités sont RETIRÉS d'abord, sauf
    `GIT_CONFIG_COUNT`/`KEY`/`VALUE` déjà posés par l'appelant (ses `-c` en portée commande). `allow` : protocoles
    permis (`("https",)` pour un clonage ou une poussée réseau, `("file",)` pour lire un dépôt local par chemin) ; vide
    pour toute LECTURE : aucun transport, donc aucune commande de transport."""
    base = dict(env if env is not None else os.environ)
    kept = {k: base[k] for k in keep if k in base}  # variables de STRUCTURE posées par l'appelant (GIT_DIR…)
    out = {k: v for k, v in base.items() if not k.startswith("GIT_") or k.startswith("GIT_CONFIG_")}
    for k in [k for k in out if k.startswith("GIT_CONFIG_") and not (k == "GIT_CONFIG_COUNT"
                                                                     or k.startswith(("GIT_CONFIG_KEY_",
                                                                                      "GIT_CONFIG_VALUE_")))]:
        del out[k]  # GIT_CONFIG_PARAMETERS, GIT_CONFIG (ancien) : jamais hérités
    out.update(_FIXED)
    if not isolate_config:
        # Points de reprise : dépôt fantôme du noyau ; identité d'auteur et réglages globaux de la personne gardés ;
        # les barrières de transport, de récupération implicite et de ssh restent.
        for k in ("GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_GLOBAL"):
            if k in base:
                out[k] = base[k]
            else:
                out.pop(k, None)
    out.update(kept)
    allowed = sorted({p.strip().lower() for p in allow if p and p.strip()})
    for p in allowed:
        if p not in ("https", "file"):
            raise ValueError(f"protocole git non permis : {p}")
    out["GIT_ALLOW_PROTOCOL"] = ":".join(allowed)
    return out


def argv(*args: str, cwd: str | None = None) -> list[str]:
    """`git [-c …] [-C cwd] args…` : la seule forme d'une ligne de commande git du noyau."""
    exe = "/usr/bin/git" if os.path.exists("/usr/bin/git") else GIT
    return [exe, "--no-pager", *CONF, *(("-C", cwd) if cwd else ()), *args]


# ── Liste des clés PERMISES dans la config locale d'un dépôt inconnu ──
# (section, sous-section présente ?, nom) ; `*` = toute sous-section. Ce que `git init` / `git clone` écrivent pour un
# dépôt ordinaire, et rien d'autre.
_ALLOWED: frozenset[tuple[str, bool, str]] = frozenset({
    ("core", False, "repositoryformatversion"), ("core", False, "filemode"), ("core", False, "bare"),
    ("core", False, "logallrefupdates"), ("core", False, "ignorecase"), ("core", False, "precomposeunicode"),
    ("core", False, "symlinks"), ("core", False, "autocrlf"), ("core", False, "eol"), ("core", False, "safecrlf"),
    ("user", False, "name"), ("user", False, "email"),
    ("init", False, "defaultbranch"),
    ("branch", True, "remote"), ("branch", True, "merge"), ("branch", True, "rebase"),
    ("remote", True, "url"), ("remote", True, "fetch"),
})


def keys_allowed(keys: Iterable[tuple[str, str | None, str]]) -> bool:
    """Vrai seulement si CHAQUE clé (section en minuscules, sous-section ou None, nom en minuscules) est permise.
    `core.repositoryformatversion` vaut 0 ou 1 sans `extensions` (refusées) : rien d'autre à vérifier ici."""
    return all((sec, sub is not None, name) in _ALLOWED for sec, sub, name in keys)


def repo_extras_refused(git_dir: str, common: str, worktree: str | None) -> str | None:
    """Ce qu'un dépôt peut porter HORS de sa config et qui fait lire ou lancer autre chose : un motif court (carte), ou
    None. Sous-modules (`.gitmodules`, `<commun>/modules`), objets empruntés (`objects/info/alternates`), objets
    greffés (`info/grafts`), remplacements (`refs/replace`) : carte. `GIT_NO_REPLACE_OBJECTS` couvre déjà les
    remplacements à l'exécution ; on refuse aussi au classement (défense en profondeur)."""
    checks = [
        (os.path.join(common, "modules"), "git:submodule"),
        (os.path.join(common, "objects", "info", "alternates"), "git:alternates"),
        (os.path.join(common, "objects", "info", "http-alternates"), "git:alternates"),
        (os.path.join(common, "info", "grafts"), "git:grafts"),
        (os.path.join(common, "shallow"), None),  # un clone superficiel est inoffensif : pas une carte
    ]
    if worktree:
        checks.append((os.path.join(worktree, ".gitmodules"), "git:submodule"))
    for path, why in checks:
        if why and os.path.lexists(path):
            return why
    # Crochets du dépôt (`<commun>/hooks/*`, hors `.sample` de `git init`) : refus, comme pour les clés de config.
    try:
        with os.scandir(os.path.join(common, "hooks")) as it:
            if any(not e.name.endswith(".sample") for e in it):
                return "git:hooks"
    except FileNotFoundError:
        pass
    except OSError:
        return "git:hooks"
    gl = index_has_gitlink(os.path.join(git_dir, "index"))
    if gl is None:
        return "git:index"  # index illisible ou de forme inconnue : on ne peut pas prouver qu'il n'a pas de sous-module
    if gl:
        return "git:submodule"  # sous-module : refusé
    try:
        if any(os.scandir(os.path.join(common, "refs", "replace"))):
            return "git:replace"
    except OSError:
        pass
    return None


def index_has_gitlink(path: str, limit: int = 2_000_000) -> bool | None:
    """L'index git (`<git-dir>/index`) contient-il un SOUS-MODULE (entrée de mode 160000) ? Lu EN PYTHON, versions 2, 3 et
    4 (chemins compressés). Absent : False. Illisible, trop d'entrées, forme inconnue : None (refus)."""
    import struct

    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        return None
    if not os.path.isfile(path) or os.path.islink(path) or st.st_size > 512 * 1024 * 1024:
        return None
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError:
        return None
    if len(data) < 12 or data[:4] != b"DIRC":
        return None
    version, count = struct.unpack(">II", data[4:12])
    if version not in (2, 3, 4) or count > limit:
        return None
    hash_len = 32 if len(data) >= 12 and _looks_sha256(path) else 20
    pos, prev = 12, b""
    try:
        for _ in range(count):
            mode = struct.unpack(">I", data[pos + 24:pos + 28])[0]
            if (mode >> 12) == 0o16:  # 160000 : gitlink
                return True
            flags_at = pos + 40 + hash_len
            flags = struct.unpack(">H", data[flags_at:flags_at + 2])[0]
            cur = flags_at + 2
            if version >= 3 and flags & 0x4000:
                cur += 2
            if version == 4:
                strip, n = 0, 0  # entier à longueur variable de git (offset)
                while True:
                    b = data[cur]
                    cur += 1
                    strip = (strip << 7) | (b & 0x7F)
                    if not b & 0x80:
                        break
                    strip += 1
                    n += 1
                    if n > 8:
                        return None
                end = data.index(b"\0", cur)
                name = prev[:len(prev) - strip] + data[cur:end]
                if strip > len(prev):
                    return None
                prev, pos = name, end + 1
            else:
                end = data.index(b"\0", cur)
                entry_len = end - pos + 1
                pos = pos + ((entry_len + 7) // 8) * 8
    except (struct.error, IndexError, ValueError):
        return None
    return False


def _looks_sha256(index_path: str) -> bool:
    """Dépôt en SHA-256 (`extensions.objectFormat`) : de toute façon refusé par la liste permise (aucune `extensions`) ;
    ici seulement pour lire l'index sans se tromper de longueur si on y arrive."""
    try:
        with open(os.path.join(os.path.dirname(index_path), "config"), encoding="utf-8", errors="replace") as f:
            return "objectformat = sha256" in f.read().lower().replace("\t", " ")
    except OSError:
        return False


__all__ = ["CONF", "GIT", "argv", "index_has_gitlink", "keys_allowed", "protect", "repo_extras_refused"]
