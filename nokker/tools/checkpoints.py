"""nokker/tools/checkpoints.py — points de retour de Nokker Lokkal (docs/LOKKAL.md §7.4 points 6 et 7,
docs/LOKKAL-CLI.md §3.3).

Avant qu'un outil modifie le dossier de travail, le noyau en prend une photo ; le modèle (ou l'utilisateur, via la
CLI) peut ensuite lister les points, voir ce qui a changé et revenir en arrière.

Reprise de la bibliothèque d'agent amont au niveau de ses BRIQUES : `tools.checkpoint_manager.CheckpointManager` (un dépôt git « fantôme »
partagé sous `$HERMES_HOME/checkpoints`, `GIT_DIR` dans ce magasin, `GIT_WORK_TREE` = le dossier : rien n'est écrit
dans le dépôt de l'utilisateur, ledger des fichiers écrits par l'agent, `restore(safe=True)` qui laisse en place ce
que l'utilisateur a modifié à la main) et `tools.checkpoint_maintenance` (purge).

Contrat de sécurité (LOKKAL §7.4.6) : le noyau ne lance JAMAIS git avec les hooks du dépôt de l'utilisateur. Ici
le `GIT_DIR` est toujours le nôtre (les hooks lus sont ceux du magasin, jamais ceux de `<dossier>/.git/hooks`), et
on force en plus `core.hooksPath=/dev/null` dans l'environnement de chaque sous-processus git du gestionnaire
(`GIT_CONFIG_COUNT`/`GIT_CONFIG_KEY_n`/`GIT_CONFIG_VALUE_n`, ce que le gestionnaire ne sait pas faire seul).

L'amont n'est importé qu'à la première utilisation : sans lui (CI unitaire), le module se charge, les schémas
existent, l'enveloppe est transparente et les outils répondent « points de retour indisponibles ».
"""
from __future__ import annotations

import re
import json
import logging
import os
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from nokker.core import model_texts as mt
from nokker.core.ports import ToolContext, ToolSource, ToolSpec, call_effect
from nokker.core.turn import Effect, ToolResult
from nokker.tools import git_safe

# Texte vu du modèle ET de la personne quand un fil n'a pas de dossier de travail : aucun nom d'outil ni de route.
NO_WORKSPACE = mt.NO_WORKSPACE["fr"]  # figé ; langue du tour : `model_texts`

logger = logging.getLogger("nokker.tools.checkpoints")

WORKSPACE_MOUNT = "/workspace"
MAX_DIFF_BYTES = 200 * 1024  # un diff plus long est tronqué, avec mention
UNAVAILABLE = "points de retour indisponibles"
SOURCE = "builtin:checkpoints"
WRITE_TOOLS = ("write_file", "patch")  # après un succès : écriture notée au ledger (restore safe)

_SPECS: tuple[tuple[str, str, Effect, dict[str, Any]], ...] = (
    ("checkpoint_create", "Prend un point de retour du dossier de travail maintenant (photo avant un changement risqué).",
     Effect.WRITE, {"type": "object", "properties": {
         "reason": {"type": "string", "description": "pourquoi (affiché dans la liste)"}}}),
    ("checkpoint_list", "Liste les points de retour du dossier de travail, du plus récent au plus ancien.",
     Effect.READ, {"type": "object", "properties": {}}),
    ("checkpoint_diff", "Montre ce qui a changé depuis un point de retour (sans hash : depuis le premier point de la "
     "session, donc tout ce que l'agent a modifié).", Effect.READ, {
         "type": "object", "properties": {"hash": {"type": "string", "description": "hash d'un point (checkpoint_list)"}}}),
    ("checkpoint_restore", "Revient à un point de retour : tout le dossier, ou un seul fichier. En mode sûr (défaut), "
     "les fichiers que l'utilisateur a modifiés lui-même depuis ne sont pas écrasés.", Effect.DESTRUCTIVE, {
         "type": "object", "required": ["hash"], "properties": {
             "hash": {"type": "string"},
             "file": {"type": "string", "description": "un seul fichier, relatif au dossier de travail"},
             "safe": {"type": "boolean", "default": True}}}),
)
CHECKPOINT_TOOLS = tuple(name for name, *_ in _SPECS)


# ─────────────────────────────── chargement paresseux ───────────────────────────────

_lock = threading.Lock()
_cm_module: Any = None  # tools.checkpoint_manager, ou False si absent


def nokker_home() -> Path:
    return Path(os.environ.get("NOKKER_HOME") or "~/.nokker").expanduser()


def _prepare_home(home: Path | None) -> None:
    """`HERMES_HOME` doit être posé AVANT l'import (CHECKPOINT_BASE en dérive) : `home` explicite, sinon ce qui est
    déjà posé, sinon `$NOKKER_HOME` (défaut ~/.nokker)."""
    if home is not None:
        os.environ["HERMES_HOME"] = str(home)
    elif not os.environ.get("HERMES_HOME"):
        os.environ["HERMES_HOME"] = str(nokker_home())


def _no_user_hooks(original: Callable[..., dict]) -> Callable[..., dict]:
    def _git_env(*args: Any, **kwargs: Any) -> dict:
        env = original(*args, **kwargs)
        try:
            n = int(env.get("GIT_CONFIG_COUNT") or 0)
        except ValueError:
            n = 0
        env[f"GIT_CONFIG_KEY_{n}"] = "core.hooksPath"
        env[f"GIT_CONFIG_VALUE_{n}"] = os.devnull
        env["GIT_CONFIG_COUNT"] = str(n + 1)
        return _protect(env)  # aussi sous Windows (selected_git_env de l'amont gardé)

    _git_env._nokker_hooks_off = True  # type: ignore[attr-defined]
    return _git_env


def _system_git_env(base: Any = None) -> dict[str, str]:
    # Protections de `git_safe` sur tout git de l'amont (magasin des points de reprise) : aucun transport, aucune
    # récupération implicite. Le magasin est celui du noyau, l'arbre de travail celui de la personne.
    return _protect(base if base is not None else os.environ)


# Variables de STRUCTURE que l'amont pose pour viser le dépôt fantôme : gardées (sans elles, « not a git directory »).
_CHECKPOINT_KEEP = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_NAMESPACE", "GIT_OBJECT_DIRECTORY",
                    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME",
                    "GIT_COMMITTER_EMAIL", "GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE")


def _protect(env: Any) -> dict[str, str]:
    return git_safe.protect(env, keep=_CHECKPOINT_KEEP, isolate_config=False)


def _upstream_checkpoints(home: Path | None = None) -> Any | None:
    """Module `tools.checkpoint_manager` (hooks coupés), ou None si l'amont est absent."""
    global _cm_module
    with _lock:
        _prepare_home(home)
        if _cm_module is None:
            try:
                from tools import checkpoint_manager as cm  # amont (dépendance épinglée, docs/REPO.md)
            except Exception:  # noqa: BLE001 — absent (CI unitaire)
                _cm_module = False
            else:
                if not getattr(cm._git_env, "_nokker_hooks_off", False):
                    cm._git_env = _no_user_hooks(cm._git_env)
                    if sys.platform != "win32":
                        # L'amont lance un worker de gestionnaire de paquets (~1,7 s) à CHAQUE appel git pour
                        # constater que, sous POSIX, c'est le git du système qui sert : on saute ce détour.
                        cm.selected_git_env = _system_git_env
                _cm_module = cm
        return _cm_module or None


_manager_cls: Any = None


def _manager_class(cm: Any) -> Any:
    """Le gestionnaire amont, plus deux gestes à nous : `tip` (hash du dernier point d'un dossier) et
    `restore_created` (revenir, pour UN fichier, à un point où il n'existait pas : le supprimer)."""
    global _manager_cls
    if _manager_cls is not None and _manager_cls.__mro__[1] is cm.CheckpointManager:
        return _manager_cls

    class Manager(cm.CheckpointManager):  # type: ignore[misc, name-defined]
        def tip(self, working_dir: str) -> str | None:
            abs_dir = str(cm._normalize_path(working_dir))
            store = cm._store_path()
            if not (store / "HEAD").exists():
                return None
            return cm._ref_tip(store, abs_dir, cm._ref_name(cm._project_hash(abs_dir)))

        def restore_created(self, working_dir: str, commit_hash: str, file_path: str) -> dict | None:
            from tools.checkpoint_pruning import PruneError, store_lock

            try:
                with store_lock(cm._resolve_checkpoint_base()):
                    return self._restore_created(working_dir, commit_hash, file_path)
            except (PruneError, OSError) as exc:
                return {"success": False, "error": str(exc)}

        def _restore_created(self, working_dir: str, commit_hash: str, file_path: str) -> dict | None:
            """None : le fichier existe dans le point (restauration habituelle). Sinon le supprime, mais seulement
            après une photo « avant retour » qui en contient EXACTEMENT le contenu actuel : jamais la seule copie."""
            err = cm._validate_commit_hash(commit_hash) or cm._validate_file_path(file_path, working_dir)
            if err:
                return {"success": False, "error": err}
            abs_dir = str(cm._normalize_path(working_dir))
            store = cm._store_path()
            if not (store / "HEAD").exists():
                return {"success": False, "error": "No checkpoints exist for this directory"}
            ok, _, _ = cm._run_git(["cat-file", "-t", commit_hash], store, abs_dir, allowed_returncodes={1, 128})
            if not ok:
                return {"success": False, "error": f"Checkpoint '{commit_hash}' not found"}
            rel = os.path.normpath(file_path).replace(os.sep, "/")
            ok, _, _ = cm._run_git(["cat-file", "-e", f"{commit_hash}:{rel}"], store, abs_dir,
                                   allowed_returncodes={1, 128})
            if ok:
                return None
            target = Path(abs_dir) / rel
            _, subject, _ = cm._run_git(["log", "--format=%s", "-1", commit_hash], store, abs_dir)
            done = {"success": True, "restored_to": commit_hash[:8], "reason": subject or "unknown",
                    "directory": abs_dir, "file": rel}
            if not target.exists() and not target.is_symlink():
                return {**done, "deleted": False, "message": mt.pick(mt.CKPT_ABSENT)}
            if target.is_symlink() or not target.is_file():
                return {"success": False, "error": mt.pick(mt.CKPT_NOT_FILE).format(rel=rel)}
            if self._exceeds_size_cap(target):
                return {"success": False, "error": mt.pick(mt.CKPT_TOO_BIG).format(rel=rel)}
            self._take(abs_dir, f"pre-rollback snapshot (restoring to {commit_hash[:8]})", prune=False)
            snap = self.tip(abs_dir)
            ok_blob, in_snap, _ = cm._run_git(["rev-parse", "--verify", "-q", f"{snap}:{rel}"], store, abs_dir,
                                              allowed_returncodes={1, 128}) if snap else (False, "", "")
            ok_now, now, _ = cm._run_git(["hash-object", f"--path={rel}", str(target)], store, abs_dir)
            if not (ok_blob and ok_now and in_snap.strip() and in_snap.strip() == now.strip()):
                return {"success": False, "error": mt.pick(mt.CKPT_EXCLUDED).format(rel=rel)}
            try:
                target.unlink()
            except OSError as exc:
                return {"success": False, "error": mt.pick(mt.CKPT_DELETE_FAILED).format(rel=rel, exc=exc)}
            self._prune(store, abs_dir, cm._ref_name(cm._project_hash(abs_dir)))
            return {**done, "deleted": True, "snapshot": snap}

    _manager_cls = Manager
    return Manager


def make_manager(home: Path | None = None, *, max_snapshots: int = 20, max_total_size_mb: int = 500,
                 max_file_size_mb: int = 10) -> Any | None:
    cm = _upstream_checkpoints(home)
    if cm is None:
        return None
    return _manager_class(cm)(enabled=True, max_snapshots=max_snapshots, max_total_size_mb=max_total_size_mb,
                              max_file_size_mb=max_file_size_mb)


# ─────────────────────────────── points ↔ tours ───────────────────────────────

LINKS_FILE = "turn-links.json"
MAX_LINKS = 2000


def links_path(home: Path | None = None) -> Path:
    """`<état>/checkpoints/turn-links.json` : à côté du magasin des points, dans l'état local de la machine."""
    base = Path(home) if home is not None else Path(os.environ.get("HERMES_HOME") or nokker_home())
    return base / "checkpoints" / LINKS_FILE


class TurnLinks:
    """Hash d'un point → `{thread_id, turn_index, tool}` du tour qui l'a pris (outil avant lequel la photo a été prise).
    Fichier JSON réécrit atomiquement, borné aux `cap` derniers points ; illisible = aucun lien, jamais d'erreur."""

    def __init__(self, path: Path, cap: int = MAX_LINKS) -> None:
        self.path, self.cap = Path(path), max(1, cap)
        self._mu = threading.Lock()

    def _load(self) -> dict[str, dict[str, Any]]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return raw if isinstance(raw, dict) else {}

    def add(self, commit: str, thread_id: str, turn_index: int, tool: str) -> None:
        if not commit:
            return
        with self._mu:
            data = self._load()
            data.pop(commit, None)
            data[commit] = {"thread_id": thread_id, "turn_index": turn_index, "tool": tool}
            for old in list(data)[:max(0, len(data) - self.cap)]:
                data.pop(old, None)
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.path.with_suffix(".tmp")
                tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
                os.replace(tmp, self.path)
            except OSError:
                logger.warning("liens des points de retour non écrits (%s)", self.path, exc_info=True)

    def get(self, commit: str) -> dict[str, Any] | None:
        if not commit:
            return None
        with self._mu:
            found = self._load().get(commit)
        return dict(found) if isinstance(found, dict) else None

    def annotate(self, entries: list[dict]) -> list[dict]:
        with self._mu:
            data = self._load()
        return [{**e, **data[e["hash"]]} if isinstance(data.get(e.get("hash")), dict) else e for e in entries]


def _tip(manager: Any, root: Path) -> str | None:
    fn = getattr(manager, "tip", None)
    try:
        return fn(str(root)) if callable(fn) else None
    except Exception:  # noqa: BLE001 — le lien est un plus, jamais une panne
        logger.warning("dernier point de %s illisible", root, exc_info=True)
        return None


def _announce(links: TurnLinks | None, emit: Callable[[str, dict[str, Any]], Any] | None, commit: str | None,
              ctx: ToolContext, tool: str) -> None:
    """Point nouveau : lien au tour (état local) et `checkpoint.created {thread_id, turn_index, hash, tool,
    reason_code}`."""
    if not commit:
        return
    if links is not None:
        links.add(commit, ctx.thread_id, ctx.turn_index, tool)
    if emit is not None:
        try:
            emit("checkpoint.created", {"thread_id": ctx.thread_id, "turn_index": ctx.turn_index, "hash": commit,
                                        "tool": tool, "reason_code": reason_code("", tool)})
        except Exception:  # noqa: BLE001 — un abonné en panne ne casse jamais un outil
            logger.debug("emit checkpoint.created a levé", exc_info=True)


def auto_prune(home: Path | None = None) -> dict[str, Any]:
    """Purge au démarrage du noyau : points de plus de 7 jours, dossiers disparus, plafond 500 Mo, au plus une fois
    par jour. Ne lève jamais ; `{"skipped": True, "error": …}` sans l'amont."""
    if _upstream_checkpoints(home) is None:
        return {"skipped": True, "error": UNAVAILABLE}
    try:
        from tools.checkpoint_maintenance import maybe_auto_prune_checkpoints

        return maybe_auto_prune_checkpoints(retention_days=7, max_total_size_mb=500)
    except Exception as e:  # noqa: BLE001
        logger.warning("purge des points de retour en échec", exc_info=True)
        return {"skipped": True, "error": f"{type(e).__name__}: {e}"}


def code_root_of(code_source: Any) -> Callable[[str], Path | None]:
    """`root_of` pour un `CodeToolSource` : un seul dossier hôte, le même pour tous les fils."""
    return lambda _thread_id: Path(code_source.root)


def host_path(root: Path, path: str, mount: str = WORKSPACE_MOUNT) -> str:
    """Chemin vu par l'outil → chemin hôte : `/workspace/x` (ou le montage du bac) → `root/x` ; relatif → sous
    `root`."""
    if path == mount or path.startswith(mount + "/"):
        return str(root / path[len(mount):].lstrip("/"))
    p = Path(path)
    return str(p if p.is_absolute() else root / p)


def _written_paths(name: str, args: dict[str, Any]) -> list[str]:
    if name == "write_file":
        return [str(args["path"])] if args.get("path") else []
    if name == "patch":
        if args.get("mode") == "patch":
            import re

            return [m.group(2).strip() for m in re.finditer(
                r"^\*\*\* (Update|Add) File: (.+)$", str(args.get("patch") or ""), flags=re.MULTILINE)]
        return [str(args["path"])] if args.get("path") else []
    return []


# ─────────────────────────────── enveloppe ───────────────────────────────


class CheckpointingToolSource:
    """Enveloppe d'un `ToolSource` (typiquement `CodeToolSource`) : capture AVANT tout appel non-READ.

    Délègue `specs`, `call`, `turn_done` et `close` à `inner`. Autour de `call` : `new_turn()` quand `turn_index`
    change pour ce fil ; `ensure_checkpoint(root, "avant <outil>")` si `call_effect` n'est pas READ ;
    `record_agent_write(chemin hôte)` après un `write_file`/`patch` réussi. Un échec de capture est journalisé et
    n'empêche JAMAIS l'appel. Sans l'amont (`manager` None) : transparente.

    `cards` (`nokker/tools/card_snapshots.py`) : un `write_file`/`patch` approuvé par le relecteur automatique
    (`ctx.auto_approval_id`) reçoit en plus un point de retour PAR CARTE (copie des fichiers visés juste avant l'outil),
    avec ou sans l'amont : la révocation de cette approbation propose de le restaurer."""

    def __init__(self, inner: ToolSource, root_of: Callable[[str], Path | None], home: Path | None = None,
                 manager: Any | None = None, links: TurnLinks | None = None,
                 emit: Callable[[str, dict[str, Any]], Any] | None = None, cards: Any = None) -> None:
        self.inner = inner
        self.root_of = root_of
        self.manager = manager if manager is not None else make_manager(home)
        self.links = links
        self.cards = cards  # CardSnapshots | None
        if cards is not None:  # chemins vus par l'outil → chemins hôte, comme le ledger ci-dessous
            cards.mount = lambda: getattr(self.inner, "mount", WORKSPACE_MOUNT)
        self.emit = emit  # `checkpoint.created` (posé par le serveur local)
        self._turns: dict[str, int] = {}
        self._mu = threading.Lock()

    def specs(self) -> list[ToolSpec]:
        return self.inner.specs()

    def _spec(self, name: str) -> ToolSpec | None:
        return next((s for s in self.inner.specs() if s.name == name), None)

    def _root(self, thread_id: str) -> Path | None:
        try:
            r = self.root_of(thread_id)
            return Path(r) if r is not None else None
        except Exception:  # noqa: BLE001
            logger.warning("racine du fil %s introuvable", thread_id, exc_info=True)
            return None

    def _before(self, name: str, args: dict[str, Any], ctx: ToolContext) -> Path | None:
        if self.manager is None:
            return None
        root = self._root(ctx.thread_id)
        if root is None:
            return None
        try:
            with self._mu:
                if self._turns.get(ctx.thread_id) != ctx.turn_index:
                    self._turns[ctx.thread_id] = ctx.turn_index
                    self.manager.new_turn()
            if call_effect(self._spec(name), args) is not Effect.READ \
                    and self.manager.ensure_checkpoint(str(root), f"avant {name}"):
                _announce(self.links, self.emit, _tip(self.manager, root), ctx, name)
        except Exception:  # noqa: BLE001 — la capture ne fait jamais échouer l'outil
            logger.warning("capture avant %s en échec", name, exc_info=True)
        return root

    def _card_before(self, name: str, args: dict[str, Any], ctx: ToolContext) -> Path | None:
        """Point de retour de la carte approuvée automatiquement (avant l'outil) ; la racine, ou None."""
        approval_id = getattr(ctx, "auto_approval_id", None)
        if self.cards is None or not approval_id or name not in WRITE_TOOLS:
            return None
        from nokker.tools.card_snapshots import touched_paths

        root = self._root(ctx.thread_id)
        if root is None:
            return None
        mount = getattr(self.inner, "mount", WORKSPACE_MOUNT)
        try:
            self.cards.before(approval_id, ctx.thread_id, root, name,
                              [host_path(root, p, mount) for p in touched_paths(name, args)])
        except Exception:  # noqa: BLE001 — la capture ne fait jamais échouer l'outil
            logger.warning("point de retour de la carte %s en échec", approval_id, exc_info=True)
        return root

    def call(self, name: str, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult:
        root = self._before(name, arguments, ctx)
        card_root = self._card_before(name, arguments, ctx)
        try:
            result = self.inner.call(name, arguments, ctx)
        finally:
            if card_root is not None:
                try:
                    self.cards.after(ctx.auto_approval_id, card_root)
                except Exception:  # noqa: BLE001
                    logger.warning("empreintes après %s en échec", name, exc_info=True)
        if root is not None and name in WRITE_TOOLS and not result.is_error:
            try:
                for p in _written_paths(name, arguments):
                    self.manager.record_agent_write(host_path(root, p, getattr(self.inner, "mount", WORKSPACE_MOUNT)))
            except Exception:  # noqa: BLE001
                logger.warning("ledger après %s en échec", name, exc_info=True)
        return result

    def turn_done(self, thread_id: str) -> None:
        hook = getattr(self.inner, "turn_done", None)
        if callable(hook):
            hook(thread_id)

    def close(self, *args: Any, **kwargs: Any) -> None:
        close = getattr(self.inner, "close", None)
        if callable(close):
            close(*args, **kwargs)


# ─────────────────────────────── outils ───────────────────────────────


def _clip_diff(text: str) -> str:
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= MAX_DIFF_BYTES:
        return text
    return (raw[:MAX_DIFF_BYTES].decode("utf-8", errors="ignore")
            + mt.pick(mt.CKPT_DIFF_CUT).format(n=len(raw) - MAX_DIFF_BYTES))


_DIFF_HEAD = re.compile(r'^diff --git "?a/(.*?)"? "?b/(.*?)"?$')


def _drop_secret_files(diff: str, stat: str) -> tuple[str, str]:
    """`checkpoint_diff` : retire les sections de fichiers secrets (`tools/read_deny.py`, chemin relatif au dossier) du
    diff et leurs lignes du résumé. Le dépôt fantôme de l'amont n'exclut que `.env*` : une clé ou un `.pem` y est copié
    et son diff rendrait le contenu. Une section dont l'en-tête est illisible est retirée aussi."""
    from nokker.tools import read_deny

    if not read_deny.ENABLED:
        return diff, stat
    out: list[str] = []
    keep, dropped = True, 0
    for line in diff.splitlines(keepends=True):
        if line.startswith("diff --git "):
            m = _DIFF_HEAD.match(line.rstrip("\n"))
            keep = bool(m) and not (read_deny.deny_reason(m.group(1)) or read_deny.deny_reason(m.group(2)))
            dropped += 0 if keep else 1
        if keep:
            out.append(line)
    lines = [ln for ln in stat.splitlines(keepends=True)
             if "|" not in ln or not read_deny.deny_reason(ln.split("|", 1)[0].strip())]
    if dropped:
        read_deny.note_denied("checkpoint_diff", "fichiers", "")
    return "".join(out), "".join(lines)


class CheckpointToolSource:
    """`ToolSource` des quatre outils de points de retour, sur le dossier hôte que donne `root_of(thread_id)`."""

    def __init__(self, root_of: Callable[[str], Path | None], home: Path | None = None, manager: Any | None = None,
                 core: bool = False, links: TurnLinks | None = None,
                 emit: Callable[[str, dict[str, Any]], Any] | None = None) -> None:
        self.root_of = root_of
        self.manager = manager if manager is not None else make_manager(home)
        self.core = core
        self.links = links
        self.emit = emit

    def specs(self) -> list[ToolSpec]:
        return [ToolSpec(name=n, description=d, parameters=p, effect=e, core=self.core, source=SOURCE)
                for n, d, e, p in _SPECS]

    def call(self, name: str, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult:
        def out(payload: Any, error: bool = False) -> ToolResult:
            text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
            return ToolResult(call_id="", name=name, content=text, is_error=error)

        if name not in CHECKPOINT_TOOLS:
            return out(mt.pick(mt.UNKNOWN_TOOL_BARE).format(name=name), True)
        if self.manager is None:
            return out(UNAVAILABLE, True)
        try:
            root = self.root_of(ctx.thread_id)
            if root is None:
                return out(mt.pick(mt.NO_WORKSPACE), True)
            root_s, a, m = str(root), arguments, self.manager
            if name == "checkpoint_create":
                reason = str(a.get("reason") or "").strip() or "manuel"
                before = {c["hash"] for c in m.list_checkpoints(root_s)}
                m._checkpointed_dirs.discard(str(Path(root_s).resolve()))  # demande explicite : pas de dédoublonnage de tour
                m.ensure_checkpoint(root_s, reason)
                new = _fr_entries([c for c in m.list_checkpoints(root_s) if c["hash"] not in before])
                if new:
                    _announce(self.links, self.emit, new[0]["hash"], ctx, name)
                    return out({"created": True, **self._linked([new[0]])[0]})
                return out({"created": False, "message": mt.pick(mt.CKPT_NO_CHANGE_SINCE_LAST)})
            if name == "checkpoint_list":
                return out(self._linked(_fr_entries(m.list_checkpoints(root_s))))
            if name == "checkpoint_diff":
                h = str(a.get("hash") or "").strip()
                r = m.diff(root_s, h) if h else m.session_diff(root_s)
                if not r.get("success"):
                    return out(str(r.get("error") or mt.pick(mt.CKPT_DIFF_FAILED)), True)
                if r.get("empty"):
                    return out({"stat": "", "diff": "", "message": mt.pick(mt.CKPT_NO_CHANGE)})
                diff, stat = _drop_secret_files(str(r.get("diff", "")), str(r.get("stat", "")))
                return out({"stat": stat, "diff": _clip_diff(diff),
                            **({"baseline": r["baseline"]} if r.get("baseline") else {})})
            # checkpoint_restore
            if not a.get("hash"):
                return out(mt.pick(mt.MISSING_ARG).format(name="hash"), True)
            before_tip = _tip(m, root)
            r = None
            created = getattr(m, "restore_created", None)
            if a.get("file") and callable(created):
                # Fichier absent au point (créé depuis) : le revenir à ce point = le supprimer (photo avant).
                r = created(root_s, str(a["hash"]), str(a["file"]))
            if r is None:
                r = m.restore(root_s, str(a["hash"]), a.get("file") or None, safe=bool(a.get("safe", True)))
            after_tip = _tip(m, root)
            if after_tip and after_tip != before_tip:  # le point « avant retour » pris par la restauration
                _announce(self.links, self.emit, after_tip, ctx, name)
            if isinstance(r, dict) and r.get("reason"):
                r = {**r, "reason": fr_reason(str(r["reason"]))}
            return out(r, not r.get("success"))
        except Exception as e:  # noqa: BLE001 — l'erreur revient au modèle
            return out(f"{type(e).__name__}: {e}", True)


    def _linked(self, entries: list[dict]) -> list[dict]:
        return self.links.annotate(entries) if self.links is not None else entries


_REASON_PRE_ROLLBACK = re.compile(r"^pre-rollback snapshot \(restoring to ([0-9a-f]{7,40})\)$")


def fr_reason(reason: str) -> str:
    """Raisons automatiques du gestionnaire (en anglais) → français, pour la liste affichée au client."""
    r = (reason or "").strip()
    m = _REASON_PRE_ROLLBACK.match(r)
    if m:
        return f"avant retour à {m.group(1)[:7]}"
    return {"auto": "automatique", "manual": "manuel", "session start": "début de session"}.get(r, r)


_REASON_BEFORE = re.compile(r"^avant ([a-z][a-z0-9_]*)$")
_REASON_CODES = {"automatique": "auto", "auto": "auto", "manuel": "manual", "manual": "manual",
                 "début de session": "session_start", "session start": "session_start"}


def reason_code(reason: str, tool: str | None = None) -> str:
    """Code STABLE d'une raison de point de retour, à côté du texte (qui ne change pas) : `before_<outil>` (photo prise
    avant un outil à effet : `before_terminal`, `before_write_file`, `before_patch`…), `before_rollback` (photo « avant
    retour » d'une restauration), `manual` (`checkpoint_create`), `auto`, `session_start` ; `other` sinon. `tool` : celui
    du lien point ↔ tour quand il est connu (il prime : une raison libre de `checkpoint_create` n'est pas un outil)."""
    if tool == "checkpoint_restore":
        return "before_rollback"
    if tool == "checkpoint_create":
        return "manual"
    if tool:
        return f"before_{tool}"
    r = (reason or "").strip()
    if _REASON_PRE_ROLLBACK.match(r) or r.startswith("avant retour à "):
        return "before_rollback"
    if r in _REASON_CODES:
        return _REASON_CODES[r]
    m = _REASON_BEFORE.match(r)
    return f"before_{m.group(1)}" if m else "other"


def reason_codes(name: str, content: str) -> dict[str, str] | None:
    """`{hash: reason_code}` des points nommés dans le résultat d'un outil de points de retour (réponse d'un appel
    direct, D8) ; None si le résultat n'en nomme aucun. Le contenu (texte vu par le modèle) n'est pas modifié."""
    if name not in CHECKPOINT_TOOLS:
        return None
    try:
        data = json.loads(content or "")
    except ValueError:
        return None
    entries = data if isinstance(data, list) else [data] if isinstance(data, dict) else []
    out: dict[str, str] = {}
    for e in entries:
        if not isinstance(e, dict):
            continue
        h = e.get("hash") or e.get("restored_to")
        if isinstance(h, str) and h and isinstance(e.get("reason"), str):
            out[h] = reason_code(e["reason"], e.get("tool") if isinstance(e.get("tool"), str) else None)
        snap = e.get("snapshot")
        if isinstance(snap, str) and snap:
            out[snap] = "before_rollback"
    return out or None


def direct_result_body(name: str, result: ToolResult) -> dict[str, Any]:
    """Corps `200` d'un appel d'outil direct (`/v1/local/tools/call`, `/v1/code/sessions/{cs}/tools/call`) :
    `{content, is_error}` d'avant, plus deux champs côté client seulement — `reason` (refus d'office : `plan_mode`…)
    et `reason_codes` (`{hash: code}` des points de retour nommés, D8). `content` reste le texte de l'outil."""
    body: dict[str, Any] = {"content": result.content, "is_error": result.is_error}
    if getattr(result, "reason", None):
        body["reason"] = result.reason
    if getattr(result, "refused", False):
        body["status"] = "refused"
    codes = reason_codes(name, result.content) if not result.is_error else None
    if codes:
        body["reason_codes"] = codes
    return body


def _fr_entries(entries: list[dict]) -> list[dict]:
    return [{**c, "reason": fr_reason(str(c.get("reason", "")))} for c in entries]


def checkpoint_sources(inner: ToolSource, root_of: Callable[[str], Path | None], home: Path | None = None,
                       emit: Callable[[str, dict[str, Any]], Any] | None = None
                       ) -> tuple[CheckpointingToolSource, CheckpointToolSource]:
    """Enveloppe + outils, sur le MÊME gestionnaire et les MÊMES liens point ↔ tour : `Registry(sources=[wrapper,
    tools, …])`. `emit(nom, données)` publie `checkpoint.created`. Les points par carte du relecteur automatique vont
    sous `<état>/checkpoints/cards` (`wrapper.cards`)."""
    from nokker.tools.card_snapshots import CardSnapshots

    manager = make_manager(home)
    links = TurnLinks(links_path(home))
    cards_dir = links_path(home).parent / "cards"  # état local de la machine, hors du dossier de travail
    cards = CardSnapshots(root_of, lambda _root: cards_dir)
    return (CheckpointingToolSource(inner, root_of, home, manager, links=links, emit=emit, cards=cards),
            CheckpointToolSource(root_of, home, manager, links=links, emit=emit))


__all__ = ["CHECKPOINT_TOOLS", "CheckpointToolSource", "CheckpointingToolSource", "TurnLinks", "auto_prune",
           "checkpoint_sources", "code_root_of", "direct_result_body", "host_path", "links_path", "make_manager",
           "nokker_home", "reason_code", "reason_codes"]
