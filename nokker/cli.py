"""`nokker` CLI — PLAN-P1 §5.1 (F2) : `nokker serve` (API), `nokker chat "<message>"` (un tour local),
`nokker costs` (F6, branché via `nokker.ledger.cli.add_costs_subparser`), `nokker devices approve <code>`
(P1, docs/APPROVALS.md §3.1 : confirmation locale d'un appareil `pending` — chemin de confiance qui ne
dépend d'aucune identité réseau, celui qui a un shell root sur l'hôte EST déjà un opérateur de confiance).
`nokker erase` / `nokker devices remove <code>` : effacement d'un compte testeur, retrait d'un appareil
(nokker/admin/erase.py, à blanc par défaut). `nokker secret set|list|rm`, `nokker vault migrate|status` : coffre local
(nokker/secrets/cli.py, lot X4). `nokker audit export|verify` : journal d'audit chaîné (nokker/ledger/audit.py, lot
X11). `nokker review` : relecture d'un diff ou d'une PR par le juge (nokker/review/, lot X13). `nokker migrate` :
migrations Postgres en propriétaire (job d'init de la bêta, `NOKKER_PG_OWNER_DSN`).
Volontairement minimal pour le reste (pas de `setup`/`doctor` — chantiers périphérie, §5.5).

La CLI est une frontière (docs/TENANCY.md §2) : les commandes qui touchent des données s'exécutent dans le locataire de
`--tenant` (défaut : l'interne, celui de l'opérateur qui a un shell sur l'hôte).
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import uuid
from pathlib import Path
from typing import Any

from nokker.api.server import build_approvals, build_kernel, build_ledger, serve
from nokker.approvals.errors import ApprovalError, DeviceError
from nokker.config import load_config
from nokker.core.turn import TurnInput
from nokker.ledger.cli import add_costs_subparser
from nokker.store.pg import apply_migrations
from nokker.tenancy.context import INTERNAL_TENANT, tenant_scope


def _cmd_serve(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    serve(config)
    return 0


def _cmd_chat(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    kernel = build_kernel(config)
    thread_id = args.thread or f"cli-{uuid.uuid4().hex[:8]}"
    # Pas de repli par défaut (sécurité, cf. api/server.py) : sans --sender explicite, aucune identité
    # de confiance -> aucun GO possible sur une action à effet pendant ce tour local.
    turn = kernel.run_turn(TurnInput(relayed=False, thread_id=thread_id, user_text=args.message, channel="cli",
                                     sender=args.sender))  # locataire : `main` (--tenant)
    if turn.error:
        print(f"[erreur: {turn.error}]", file=sys.stderr)
    print(turn.reply)
    return 1 if turn.error else 0


UNSAFE_LOCAL_WARNING = ("Attention : ce mode lance les commandes sur ta machine, avec les accès de Nokker : le modèle peut "
                        "lire le jeton d'accès de Nokker stocké sur ta machine et approuver ses propres cartes. Utilise le bac à sable "
                        "docker (par défaut).")
UNSAFE_LOCAL_REFUSED = ("Refusé : --backend local lance les commandes sur ta machine, avec les accès de Nokker (le modèle "
                        "pourrait lire le jeton d'accès de Nokker stocké sur ta machine et approuver ses propres cartes). Retire "
                        "--backend local pour utiliser le bac à sable docker, ou ajoute --unsafe-local si tu sais ce que "
                        "tu fais.")


def _cmd_code(args: argparse.Namespace) -> int:
    """Une tâche de code dans un dossier (Nokker Lokkal L0, docs/LOKKAL.md), sans serveur : le noyau avec les outils
    de code (`nokker/tools/code.py`) et le préfixe de code, un tour jusqu'à la réponse. Sortie : la réponse sur
    stdout ; avec --json, un compte rendu (réponse, appels d'outils, appels modèles, jetons, erreur) pour le banc."""
    import dataclasses
    import json
    from pathlib import Path

    from nokker.context.project_memory import ProjectMemoryTools, code_prefix, from_local_config, install
    from nokker.qa.permissions import LocalPermissions, Mode, PermissionGates
    from nokker.tools.code import DEFAULT_SANDBOX_IMAGE, CodeToolSource

    if args.backend == "local":
        if not args.unsafe_local:
            print(UNSAFE_LOCAL_REFUSED, file=sys.stderr)
            return 2
        print(UNSAFE_LOCAL_WARNING, file=sys.stderr)
    if args.backend == "docker":  # bac injoignable : refus net, jamais de repli sur la machine
        from nokker.tools.code import SandboxUnavailable, check_sandbox

        try:
            check_sandbox()
        except SandboxUnavailable as e:
            print(f"{e}", file=sys.stderr)
            return 3
    config = load_config(args.config)
    local = config.local or {}
    # Mémoire de projet (X1) : `local.project_memory` de la config, comme le serveur local.
    project_memory = from_local_config(local, Path(local["state_dir"]).expanduser() if local.get("state_dir") else None)
    prefix = args.prefix or str(Path(__file__).parent / "prompts" / "prefix-lokkal-code.md")
    if not args.prefix:  # le préfixe nomme le point de montage (le vrai, pas /workspace) et la règle de la mémoire
        prefix = code_prefix(prefix, project_memory=project_memory is not None, mount=args.mount)
    config = dataclasses.replace(config, prefix_path=prefix, product_prefix_path=prefix, profile_path=None)
    task = args.task if args.task != "-" else sys.stdin.read()
    source = CodeToolSource(root=args.workspace, backend=args.backend, image=args.image or DEFAULT_SANDBOX_IMAGE,
                            network=not args.no_network, network_name=args.network_name, host_root=args.host_root,
                            mount=args.mount)
    from nokker.tools.checkpoints import checkpoint_sources, code_root_of

    from nokker.tools.delegate import DelegateToolSource

    wrapper, checkpoints = checkpoint_sources(source, code_root_of(source))  # photo avant chaque écriture
    parent: dict = {}
    hooks: dict = {}
    delegate = DelegateToolSource(  # sous-agents : copies du noyau parent sur le registre filtré (hooks : héritage
        lambda registry, thread_id, observer: dataclasses.replace(  # explicite seulement, voir nokker/tools/hooks.py)
            parent["k"], observer=observer, tools=hooks["r"].wrap(registry) if "r" in hooks else registry),
        source, fork=bool(getattr(config, "delegate_fork", False)),
        tier=bool(getattr(config, "delegate_tier", False)))
    memory_tools = [ProjectMemoryTools(project_memory)] if project_memory is not None else []
    skill_tools = []
    if getattr(args, "project_skills", False) or local.get("project_skills", False):
        # Skills (§7.21) : ceux de l'utilisateur et ceux du dépôt, ces derniers seulement avec la confiance de
        # l'utilisateur pour CE dossier et CETTE empreinte (lue dans SES réglages), jamais en mode plan.
        from nokker.tools.skills import ProjectSkills, SkillToolSource

        skill_tools = [SkillToolSource(home=Path(local["state_dir"]).expanduser() if local.get("state_dir") else None,
                                       project=ProjectSkills(user_settings=_user_settings_path(local)))]
    kernel = build_kernel(config, extra_sources=[wrapper, checkpoints, delegate, *skill_tools, *memory_tools])
    parent["k"] = kernel
    from nokker.tools.read_output_guard import tool_scrubber

    source.scrubber = tool_scrubber(kernel.invariants.redact_result)  # caviardage obligatoire des lectures du terminal
    delegate.bind(getattr(kernel.tools, "internal", kernel.tools))
    kernel.max_calls = args.max_calls
    kernel.max_tokens = 16384
    kernel.budget_notice_at = None if args.no_budget_notice else 0.8
    kernel.stall_limit = args.stall_limit or None
    from nokker.qa.escalate import LocalEscalator

    kernel.escalator = LocalEscalator()
    if not args.no_reasoning:  # banc L0 (L01, 23.10) : sans raisonnement, le 397B pense dans sa réponse et s'arrête
        getattr(kernel.policy, "inner", kernel.policy).ship_reasoning = True
    # Permissions locales (L1, nokker/qa/permissions.py) devant les portes : réglages de l'utilisateur, puis du dépôt
    # (restreindre seulement), puis la ligne de commande.
    # Sans interface, personne ne répond à une carte : repli accept_edits (modifier le dossier, demander le reste).
    perms = LocalPermissions.load(mode=args.mode, allow=args.allow, fallback=Mode.ACCEPT_EDITS,
                                  user_settings=Path.home() / ".config" / "nokker" / "settings.json",
                                  project_settings=Path(args.workspace) / ".nokker" / "settings.json")
    kernel.gates = PermissionGates(inner=kernel.gates, permissions=perms)
    thread_id = args.thread or f"code-{uuid.uuid4().hex[:8]}"
    from datetime import datetime, timezone

    started = datetime.now(timezone.utc)
    if getattr(args, "hooks", False) or (config.local or {}).get("hooks", False):  # lot X3 : local.hooks ou --hooks
        from nokker.tools.hooks import HookRunner

        hooks["r"] = HookRunner(sandbox=source.run_hook, user_settings=Path.home() / ".config" / "nokker" /
                                "settings.json", scrub=kernel.invariants.scrub_output,
                                redact=kernel.invariants.redact_result, mode_of=perms.mode_for, background=False)
        kernel.tools = hooks["r"].wrap(kernel.tools)
        state = hooks["r"].open_session(thread_id, args.workspace)
        if state.get("notice"):
            print(f"[hooks] {state['notice']}", file=sys.stderr)
    if skill_tools:
        project = skill_tools[0].project
        project.mode_of = perms.mode_for  # mode du fil, dépôt compris : plan → aucun skill du dépôt
        state = project.open_session(thread_id, args.workspace, args.workspace)  # jamais au-dessus du dossier monté
        if state.get("notice"):
            print(f"[skills] {state['notice']}", file=sys.stderr)
    if project_memory is not None:
        install(kernel, project_memory)
        project_memory.open_session(thread_id, args.workspace, args.workspace)
    try:
        turn = kernel.run_turn(TurnInput(relayed=False, thread_id=thread_id, user_text=task, channel="cli", sender=args.sender))
    finally:
        source.close()
        if project_memory is not None:
            project_memory.flush(30.0)  # l'index de fond finit avant la sortie du processus
    if args.json:
        def brief(c) -> dict:  # arguments coupés : assez pour rejouer un appel aux portes, pas un fichier entier
            return {"name": c.name, "arguments": {k: (v[:400] if isinstance(v, str) else v)
                                                  for k, v in (c.arguments or {}).items()}}

        tool_calls = [c.name for m in turn.messages for c in m.tool_calls]
        print(json.dumps({
            "thread_id": thread_id, "reply": turn.reply, "error": turn.error, "escalated": turn.escalated,
            "pending_approvals": [c.name for c in turn.pending_approvals], "tool_calls": tool_calls,
            "pending_calls": [brief(c) for c in turn.pending_approvals],
            "tool_calls_full": [brief(c) for m in turn.messages for c in m.tool_calls],
            "loop_rules": [v.rule for v in turn.verdicts if v.rule.startswith("loop:")],
            "judge": [{"rule": v.rule, "decision": v.decision.value, "reason": v.reason, "model": v.judge_model,
                       "latency_s": v.latency_s} for v in turn.verdicts if v.rule.startswith("judge:")],
            "llm_calls": [{"tier": c.tier.value, "model": c.model, "prompt": c.usage.prompt,
                           "completion": c.usage.completion, "reasoning": c.usage.reasoning,
                           "cached": c.usage.cached, "latency_s": c.latency_s, "reason": c.route_reason,
                           "model_served": c.model_served}
                          for c in turn.calls],
            "cost": _code_turn_cost(kernel, thread_id, turn, started),
        }, ensure_ascii=False, default=str))
    else:
        if turn.error:
            print(f"[erreur: {turn.error}]", file=sys.stderr)
        print(turn.reply)
    return 1 if turn.error else 0


def _folder_state_dir(local: dict):
    import os
    from pathlib import Path

    if local.get("state_dir"):
        return Path(local["state_dir"]).expanduser()
    return Path(os.environ.get("NOKKER_HOME") or "~/.config/nokker").expanduser()


def _cmd_folder(args: argparse.Namespace) -> int:
    """`nokker folder <chemin> "<tâche>"` (mode dossier, docs/FOLDER-MODE.md) : plan, validation, exécution, rapport ;
    `--undo <passage>` défait un passage. Drapeau `local.folder_mode`, éteint par défaut. Codes de sortie : 0 fait,
    1 échec, 2 usage ou drapeau éteint, 3 plan en attente de validation (sans terminal ni --oui), 4 plan refusé."""
    import dataclasses
    import json

    from nokker.folder.run import PREFIX_PATH, FolderRuns, folder_kernel, render_steps
    from nokker.folder.tools import FolderError

    config = load_config(args.config)
    local = config.local or {}
    if not local.get("folder_mode", False):
        print("mode dossier éteint : pose `local.folder_mode: true` dans la configuration", file=sys.stderr)
        return 2
    holder: dict = {}

    def make_kernel(source):
        if "k" not in holder:
            cfg = dataclasses.replace(config, prefix_path=PREFIX_PATH, product_prefix_path=PREFIX_PATH,
                                      profile_path=None)
            holder["k"] = build_kernel(cfg)
            holder["k"].max_calls = args.max_calls
            holder["k"].max_tokens = 8192
        return folder_kernel(holder["k"], source)

    def emit(name: str, payload: dict) -> None:
        if name == "folder.step" and not args.json:
            print(f"[{payload['done']}/{payload['total']}] {payload['step_status']} : {payload['path']}",
                  file=sys.stderr)

    runs = FolderRuns(state_dir=_folder_state_dir(local), make_kernel=make_kernel, emit=emit, channel="cli")

    def done(run, code: int) -> int:
        if args.json:
            print(json.dumps(run.view(), ensure_ascii=False, default=str))
        return code

    try:
        if args.undo:
            run = runs.get(args.undo)
            if run is None:
                print(f"passage inconnu : {args.undo}", file=sys.stderr)
                return 2
            run = runs.rollback(run, force=args.force)
            u = run.undo or {}
            if not args.json:
                gaps = u.get("differences", []) + [f"{c['path']} ({c['why']})" for c in u.get("conflicts", [])]
                verdict = "état identique à l'instantané" if u.get("exact") else "écarts : " + " ; ".join(gaps)
                print(f"retour arrière de {run.run_id} : {len(u.get('restored', []))} gestes défaits, {verdict}")
            return done(run, 0 if u.get("exact") else 1)
        if args.approve:
            run = runs.get(args.approve)
            if run is None:
                print(f"passage inconnu : {args.approve}", file=sys.stderr)
                return 2
        else:
            if not args.path or not args.task:
                print("usage : nokker folder <chemin> \"<tâche>\"", file=sys.stderr)
                return 2
            task = args.task if args.task != "-" else sys.stdin.read()
            run = runs.create(args.path, task, in_place=args.en_place, out=args.out)
            if not args.json:
                print(f"passage {run.run_id} : {run.root}" + (" (en place)" if run.in_place else
                                                              f" → sortie {run.out}"), file=sys.stderr)
            run = runs.plan(run)
            if run.status != "awaiting_approval":
                if not args.json:
                    print(run.error or run.plan_reply, file=sys.stderr if run.error else sys.stdout)
                return done(run, 1 if run.status == "failed" else 0)
        if not args.json:
            print(f"\nPlan : {(run.plan or {}).get('resume', '')}\n{render_steps(run.plan or {})}\n", file=sys.stderr)
            print(run.view()["card"]["text"], file=sys.stderr)
        if not args.oui:
            if not sys.stdin.isatty():
                print(f"plan en attente : `nokker folder --approve {run.run_id} --oui` pour l'exécuter",
                      file=sys.stderr)
                return done(run, 3)
            want = "en place" if run.in_place else "oui"
            answer = input(f"Tape « {want} » pour valider ce plan (autre chose : refus) : ").strip().lower()
            if answer != want:
                runs.decide(run, approve=False)
                return done(run, 4)
        runs.decide(run, approve=True, confirm_in_place=run.in_place)
        run = runs.execute(run)
    except FolderError as e:
        print(f"[mode dossier] {e}", file=sys.stderr)
        return 2
    rep = run.report or {}
    if not args.json:
        print("\nFichiers touchés :")
        for t in rep.get("fichiers_touches", []):
            print(f"- {t['action']} {t['chemin']}" + (f" → {t['vers']}" if t.get("vers") else "")
                  + (f" ({t['etat']})" if t.get("etat") else ""))
        for s in rep.get("etapes_non_faites", []):
            print(f"- NON FAIT : {s['action']} {s['chemin']}")
        print(f"\n{rep.get('resume_modele', '')}")
        if rep.get("point_de_retour"):
            print(f"\nTout défaire : nokker folder --undo {run.run_id}", file=sys.stderr)
    return done(run, 1 if run.status == "failed" else 0)


def _cmd_import(args) -> int:
    """`nokker import` (lot 30) : reprise d'une installation d'un autre agent. La config locale (si elle existe) donne
    le dossier de la mémoire de projet et le drapeau `local.import_codex_memory` (mémoire Codex importée comme données)."""
    from pathlib import Path

    from nokker.importers.cli import run
    from nokker.tools.packs import user_home

    mcp_stdio = False
    try:
        cfg = load_config(args.config)
        local = cfg.local or {}
        if isinstance(cfg.mcp_stdio, dict) and cfg.mcp_stdio.get("enabled") is True:
            from nokker.tools.mcp_stdio import stdio_refusal

            mcp_stdio = stdio_refusal(cfg) is None  # Lokkal seulement (docs/NOKKAN-MCP-STDIO.md)
    except (OSError, ValueError):
        local = {}
    memory = None
    if local.get("project_memory_dir") or local.get("import_codex_memory"):
        from nokker.context.project_memory import ProjectMemory

        state = Path(args.state_dir).expanduser() if getattr(args, "state_dir", None) else user_home(None)
        memory = ProjectMemory(root=Path(local.get("project_memory_dir") or state / "project-memory").expanduser(),
                               import_data=bool(local.get("import_codex_memory", False)))
    return run(args, nokker_home=user_home(None), user_settings=_user_settings_path(local), memory=memory,
               **({"mcp_stdio": True} if mcp_stdio else {}))


def _user_settings_path(local: dict | None = None):
    """Réglages de l'UTILISATEUR, là où `nokker skills trust` écrit la confiance : `local.settings_path`, sinon
    `$NOKKER_HOME/settings.json`, sinon `~/.config/nokker/settings.json`. Jamais un fichier du dépôt."""
    import os
    from pathlib import Path

    if local and local.get("settings_path"):
        return Path(local["settings_path"]).expanduser()
    home = os.environ.get("NOKKER_HOME")
    return Path(home) / "settings.json" if home else Path.home() / ".config" / "nokker" / "settings.json"


def _code_turn_cost(kernel, thread_id: str, turn, started) -> dict:
    """Même corps que l'événement `turn.cost` (docs/LOKKAL.md §7.8) : les appels du tour, plus ceux de ses sous-agents
    (fils `<fil>/sa-…`, relus au ledger depuis le début de CE tour)."""
    from nokker.ledger.turn_cost import row_from_record, turn_cost

    try:
        children = [row_from_record(r) for r in kernel.ledger.fetch_calls(thread_id=thread_id, include_subagents=True)
                    if r.thread_id != thread_id and r.created_at >= started]
    except Exception:  # noqa: BLE001 — le compte rendu part sans les sous-agents plutôt que pas du tout
        children = []
    return {"thread_id": thread_id, "turn_id": f"{thread_id}:{turn.index}",
            **turn_cost(turn.calls, getattr(kernel.ledger, "prices", None), subagents=children)}
def _cmd_hooks(args: argparse.Namespace) -> int:
    """`nokker hooks show|trust` : les hooks du `.nokker/settings.json` d'un dépôt ne tournent qu'une fois déclarés de
    confiance par l'utilisateur pour CE dossier et CETTE empreinte (nokker/tools/hooks.py). `trust` exige l'empreinte
    recopiée : on accepte ce qu'on a relu, pas ce que le fichier est devenu depuis."""
    import json
    import os
    from pathlib import Path

    from nokker.tools.hooks import (
        hooks_sha256, is_trusted, parse_hooks, project_hooks_block, read_settings, trust_project_hooks,
    )

    home = os.environ.get("NOKKER_HOME")
    settings = Path(args.settings or (Path(home) / "settings.json" if home else
                                      Path.home() / ".config" / "nokker" / "settings.json")).expanduser()
    root = os.path.realpath(args.workspace)
    try:
        block = project_hooks_block(root)
        hooks = parse_hooks(block, "project")
    except ValueError as e:
        print(f"hooks du dépôt illisibles : {e}", file=sys.stderr)
        return 2
    if not hooks:
        print(f"aucun hook dans {root}/.nokker/settings.json")
        return 0 if args.hooks_command == "show" else 1
    sha = hooks_sha256(block)
    if args.hooks_command == "show":
        trusted = is_trusted(read_settings(settings), root, sha)
        print(json.dumps({"root": root, "sha256": sha, "trusted": trusted, "hooks": block},
                         ensure_ascii=False, indent=1))
        return 0
    if args.sha256 != sha:
        print(f"empreinte différente : le bloc actuel est {sha} (relis-le avec `nokker hooks show`)", file=sys.stderr)
        return 1
    trust_project_hooks(settings, root, sha)
    print(f"confiance enregistrée dans {settings} : {root} ({sha[:12]}…)")
    return 0


def _cmd_skills(args: argparse.Namespace) -> int:
    """`nokker skills show|trust` : les skills du `.nokker/skills` d'un dépôt ne sont chargés qu'une fois déclarés de
    confiance par l'utilisateur pour CE dossier et CETTE empreinte de l'arbre (nokker/tools/skills.py). `trust` exige
    l'empreinte recopiée, comme `nokker hooks trust`."""
    import json
    import os
    from pathlib import Path

    from nokker.tools.hooks import is_trusted, read_settings, trust_project_hooks
    from nokker.tools.skills import (
        PROJECT_SKILLS_DIR, PROJECT_TRUST_KEY, ProjectSkills, SkillToolSource, parse_frontmatter, project_skills_sha256,
    )

    settings = Path(args.settings).expanduser() if args.settings else _user_settings_path()
    root = ProjectSkills.repo_root(args.workspace, os.path.abspath(os.sep))
    folder = Path(root, *PROJECT_SKILLS_DIR)
    if folder.is_symlink() or folder.parent.is_symlink():
        print(f"{folder} est un lien symbolique : ignoré", file=sys.stderr)
        return 2
    sha, count, why = project_skills_sha256(folder) if folder.is_dir() else (None, 0, None)
    if why:
        print(f"skills du dépôt ignorés : {why}", file=sys.stderr)
        return 2
    if not count:
        print(f"aucun skill dans {folder}")
        return 0 if args.skills_command == "show" else 1
    if args.skills_command == "show":
        names = []
        for d in SkillToolSource._skill_dirs(folder):
            fm, _ = parse_frontmatter((d / "SKILL.md").read_text(encoding="utf-8-sig", errors="replace"))
            names.append(str(fm.get("name") or d.name).strip())
        trusted = is_trusted(read_settings(settings), root, sha, PROJECT_TRUST_KEY)  # type: ignore[arg-type]
        print(json.dumps({"root": root, "sha256": sha, "trusted": trusted, "skills": sorted(names)},
                         ensure_ascii=False, indent=1))
        return 0
    if args.sha256 != sha:
        print(f"empreinte différente : l'arbre actuel est {sha} (relis-le avec `nokker skills show`)", file=sys.stderr)
        return 1
    trust_project_hooks(settings, root, sha, key=PROJECT_TRUST_KEY)  # type: ignore[arg-type]
    print(f"confiance enregistrée dans {settings} : {root} ({sha[:12]}…)")
    return 0


def _cmd_review(args: argparse.Namespace) -> int:
    """`nokker review` (lot X13) : relecture d'un diff ou d'une PR par le juge (nokker/review/cli.py)."""
    from nokker.review.cli import run

    if not args.review_config and args.config:
        args.review_config = args.config
    return run(args)


def _cmd_costs(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    ledger = build_ledger(config)
    return args._nokker_ledger_cmd(ledger, args)


def _cmd_migrate(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    dsn = config.pg_dsn()
    if not dsn:
        print("[erreur: aucun DSN Postgres configuré]", file=sys.stderr)
        return 1
    apply_migrations(dsn, strict=True)  # sans les droits : exception, le job d'init échoue franchement
    print("migrations appliquées.")
    return _migrate_corthexis(config, dsn)


def _migrate_corthexis(config: Any, dsn: str) -> int:
    """Base CortHeXis en `corthexis_schema: external` (docs/MEMORY-TENANCY.md §5.1) : schéma du paquet, locataire et
    RLS forcée, fonctions de génération, droits du rôle du noyau (DML) et de la sauvegarde — avec le DSN PROPRIÉTAIRE
    (`CORTHEXIS_OWNER_DATABASE_URL`). Variable absente : rien (Lokkal, développement : le pod migre lui-même)."""
    from nokker.context import corthexis_tenancy as ct

    try:
        mode = ct.set_mode(config.corthexis_schema)  # faute de frappe : le job échoue, comme le pod
    except ValueError as e:
        print(f"[erreur: {e}]", file=sys.stderr)
        return 1
    cx = config.context_corthexis or {}
    owner = os.environ.get(str(cx.get("owner_database_url_env") or ct.OWNER_DSN_ENV), "")
    if not owner:
        if mode == ct.EXTERNAL and cx.get("enabled"):
            print(f"[attention: corthexis_schema external sans {ct.OWNER_DSN_ENV} : base CortHeXis non migrée, le pod "
                  "coupera l'index de session]", file=sys.stderr)
        return 0
    rep = ct.migrate_schema(owner, app_role=str(cx.get("app_role") or ct.APP_ROLE),
                            project_tenants=ct.project_tenants_from(dsn))
    print(f"base CortHeXis migrée ({len(rep['applied'])} migration(s) du paquet, droits de {rep['app_role']}"
          f"{', sauvegarde' if rep['backup'] else ''}).")
    return 0


def _cmd_devices_approve(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    approvals = build_approvals(config)
    try:
        device = approvals.confirm_device_cli(args.code, getattr(args, "kind", None))
    except (ApprovalError, DeviceError, ValueError) as e:
        print(f"[erreur: {e}]", file=sys.stderr)
        return 1
    print(f"appareil {device.id} ({device.name!r}, utilisateur {device.user}) : {device.status}, nature {device.kind}.")
    return 0


def _admin_dsn(args: argparse.Namespace) -> str | None:
    dsn = load_config(args.config).pg_dsn()
    if not dsn:
        print("[erreur: aucun DSN Postgres configuré]", file=sys.stderr)
    return dsn


def _cmd_redact_thread(args: argparse.Namespace) -> int:
    from nokker.admin.reredact import ReredactError, reredact_thread

    dsn = _admin_dsn(args)
    if not dsn:
        return 1
    try:
        report = reredact_thread(dsn, args.thread, apply=args.apply)
    except ReredactError as e:
        print(f"[erreur: {e}]", file=sys.stderr)
        return 1
    print(report.render())
    return 0


def _cmd_erase(args: argparse.Namespace) -> int:
    from nokker.admin.erase import EraseError, erase_account, erase_scope

    if args.journal and not args.pending:
        print("[erreur: --journal ne vaut que pour --pending]", file=sys.stderr)
        return 2
    if args.pending:
        # Suppressions accordées par les personnes elles-mêmes (carte forte) : l'accord vaut confirmation. Même portée
        # que l'effacement sur demande (images, sessions de code, index de session), sous verrou consultatif.
        from contextlib import nullcontext

        from nokker.admin import erase as erase_mod

        # Journal de rejeu (--journal) vérifié et ouvert AVANT tout : dossier absent ou non inscriptible → code 2.
        try:
            if args.journal and args.apply:
                journal_cm = erase_mod.ErasureJournal.open(args.journal)
            else:
                if args.journal:
                    erase_mod.ErasureJournal.check(args.journal)
                journal_cm = nullcontext(None)
        except erase_mod.JournalUnusable as e:
            print(f"[erreur: {e} — rien n'est fait]", file=sys.stderr)
            return 2
        with journal_cm as journal:
            dsn = _admin_dsn(args)
            if not dsn:
                return 1
            if args.apply and journal is None:
                print("[avertissement : sans journal (--journal PATH), cet effacement n'est pas rejouable après "
                      "restauration d'une sauvegarde]", file=sys.stderr)
            # Sortie : avec --apply, UNE ligne par passage sur stdout (date et nombres, rien d'autre) — c'est elle qui
            # part dans les journaux du pod. Jamais l'adresse, le compte, le locataire ni le compte rendu par table ;
            # le locataire va seulement au fichier --journal (rejeu après restauration).
            run = erase_mod.erase_pending(dsn, apply=args.apply, scope=erase_scope(load_config(args.config)),
                                          journal=journal)
        if run.locked:
            print("[erase --pending : un autre passage est déjà en cours, rien n'est fait]", file=sys.stderr)
            return 0
        if run.applied:
            print(run.journal_line())
        print(f"[erase --pending : {run.erased} compte(s) {'effacé(s)' if run.applied else 'à blanc'}, "
              f"{run.refused} refus, {run.gone} déjà sorti(s) de la file]", file=sys.stderr)
        return 1 if run.refused else 0
    dsn = _admin_dsn(args)
    if not dsn:
        return 1
    try:
        cfg = load_config(args.config)  # images, sessions de code, index de session : ce qui vit hors de la base
        report = erase_account(dsn, email=args.email, account_id=args.account, apply=args.apply, confirm=args.confirm,
                               **erase_scope(cfg))
    except EraseError as e:
        print(f"[erreur: {e}]", file=sys.stderr)
        return 1
    print(report.render())
    return 0


def _cmd_devices_remove(args: argparse.Namespace) -> int:
    from nokker.admin.erase import EraseError, remove_device

    dsn = _admin_dsn(args)
    if not dsn:
        return 1
    try:
        print(remove_device(dsn, args.code, apply=args.apply))
    except EraseError as e:
        print(f"[erreur: {e}]", file=sys.stderr)
        return 1
    return 0


def _cmd_pages(args: argparse.Namespace) -> int:
    """Modération des pages publiques (docs/LOKKAL.md §7.26, point 6). Sorties : jamais le contenu d'une page, jamais
    l'adresse ni l'identifiant d'un compte (le locataire et le nom public suffisent à l'opérateur)."""
    import json

    from nokker.cloud import moderation as md

    try:
        service = md.open_operator(load_config(args.config))
        if args.pages_command == "list":
            moderated = bool(args.moderated)
            rows = service.list_pages(moderated=moderated)
            print("page\tnom public\tlocataire\t" + ("retirée le" if moderated else "vue depuis") + "\ttaille (octets)")
            for r in rows:
                print(f"{r['page']}\t{r['public_name']}\t{r['tenant']}\t{r['date']}\t{r['size']}")
            print(f"[{len(rows)} page(s) {'retirée(s)' if moderated else 'publique(s)'}]", file=sys.stderr)
            return 0
        action = "unpublish" if args.pages_command == "unpublish" else "restore"
        out = service.change(args.target, args.reason, action=action, apply=args.apply)
    except md.ModerationError as e:
        print(f"[erreur: {e}]", file=sys.stderr)
        return 1
    t = out["target"]
    where = f"page {t.label} sur {service.public_name(t.machine_id)} (locataire {t.tenant_id})"
    if out["already"]:
        print(f"RIEN À FAIRE — {where} : {'déjà retirée' if action == 'unpublish' else 'pas retirée'}")
        return 0
    if not out["applied"]:
        verb = "serait retirée de l'accès public" if action == "unpublish" else "serait rendue à son auteur"
        print(f"À BLANC (rien n'est fait ; --apply pour agir) — {where} {verb} ; motif : {out['reason']}")
        return 0
    if action == "unpublish":
        print(f"RETIRÉE — {where} : le relais répond 410, la machine la dépublie à sa prochaine synchronisation, "
              f"son auteur reçoit le motif et la façon de contester "
              f"(copie publique du miroir effacée : {out['mirror_cleared']})")
    else:
        print(f"RENDUE — {where} : son auteur pourra la republier (nouvelle carte, nouvelle adresse)")
    print(json.dumps(service.audit_line(out), ensure_ascii=False))
    return 0


def _cmd_memory_consolidate(args: argparse.Namespace) -> int:
    """`nokker memory consolidate` (docs/CONSOLIDATION.md §5) : la consolidation nocturne d'un compte (ou de tous), tout
    de suite, dans son locataire. `--dry-run` : rien n'est écrit, le plan est rendu. Sortie : un rapport par compte,
    caviardé (jamais le locataire ni l'adresse)."""
    import json as _json
    import os

    from nokker.memory.consolidation.wiring import build
    from nokker.memory.tenant_long import CorthexisEmbedder, LongMemory, PgLongMemoryStore
    from nokker.memory.tenant_long import Settings as LongSettings
    from nokker.tenancy.context import INTERNAL_TENANT
    from nokker.tenancy.store import PgTenancy

    cfg = load_config(args.config)
    dsn = cfg.pg_dsn()
    if not dsn:
        print("[erreur: aucun DSN Postgres configuré]", file=sys.stderr)
        return 1
    tenancy = PgTenancy(dsn)
    if args.all:
        from nokker.store.conn import known_tenants

        accounts = [a for t in known_tenants(dsn) if t != INTERNAL_TENANT
                    and (a := tenancy.account_for_tenant(t)) is not None]
    else:
        a = tenancy.account(args.account) if args.account else tenancy.account_by_email(args.email or "")
        if a is None:
            print("[erreur: compte inconnu]", file=sys.stderr)
            return 1
        accounts = [a]
    embedder = CorthexisEmbedder() if os.environ.get("CORTHEXIS_EMBED_URLS") else None
    if embedder is not None and not embedder.available():
        embedder = None
    from nokker.core import erasures
    from nokker.memory.tombstones import PgTombstoneStore

    tombstones = PgTombstoneStore(dsn, migrate_now=False)  # ce que la personne a effacé ne revient pas
    erasures.configure(tombstones)
    long_svc = LongMemory(store=PgLongMemoryStore(dsn, migrate_now=False), embedder=embedder,
                          settings=LongSettings.from_config(cfg.tenant_long_memory_settings), tombstones=tombstones)
    from nokker.context.pg import PgEpisodeStore
    from nokker.store.pg import PgStore

    from nokker.api.server import build_ledger

    svc = build(cfg, long_svc, dsn=dsn, episodes=PgEpisodeStore(dsn), history_from=PgStore(dsn).history_from,
                ledger=None if args.dry_run else build_ledger(cfg), migrate_now=False)
    code = 0
    for a in accounts:
        with tenant_scope(a.tenant_id):
            out = svc.run(a.account_id, dry_run=args.dry_run, trigger="cli",
                          tz=svc.get_settings(a.account_id)["tz"])
        if args.json:
            print(_json.dumps(out, ensure_ascii=False))
        elif "run" in out:
            r = out["run"]
            late = f" ({r['skipped']} reportée(s))" if r.get("skipped") else ""
            print(f"{r['id']} {'à blanc' if args.dry_run else r['status']} : {r['summary']}{late}")
            for o in out["ops"]:
                print(f"  - {o['kind']} [{o['scope']}] {o['reason']}")
        else:
            print(f"[{out.get('status')}]")
            code = 1 if out.get("status") == "busy" else code
    return code


def _cmd_household(args: argparse.Namespace) -> int:
    """Foyers autorisés à déclarer des profils mineurs (docs/LOKKAL.md §7.29.4). Sorties : le code court `mg-…` du
    foyer, jamais l'adresse ni l'identifiant d'un compte."""
    import json

    from nokker.household import grants as gr

    who = {"email": args.email, "account": args.account}
    try:
        service = gr.open_operator(load_config(args.config))
        if args.minors_command == "list":
            rows = service.listing(**who)
            print("foyer\tétat\tautorisé le\tretiré le\tprofils mineurs")
            for r in rows:
                print(f"{r['code']}\t{r['state']}\t{r['granted']}\t{r['revoked'] or '-'}\t{r['minors']}")
            print(f"[{len(rows)} foyer(s)]", file=sys.stderr)
            return 0
        revoke = args.minors_command == "revoke"
        out = (service.revoke if revoke else service.allow)(**who, apply=args.apply)
    except gr.GrantError as e:
        print(f"[erreur: {e}]", file=sys.stderr)
        return 1
    where = f"foyer {out['code']}" if out["code"] else "ce foyer"
    if revoke:
        if out["state"] in ("none", "already"):
            print(f"RIEN À FAIRE — {where} : " + ("aucune autorisation" if out["state"] == "none" else "déjà retirée"))
            return 0
        if not out["applied"]:
            print(f"À BLANC (rien n'est fait ; --apply pour agir) — {where} serait retiré ; "
                  f"{out['suspended']} profil(s) mineur(s) serai(en)t suspendu(s), rien n'est supprimé")
            return 0
        print(f"RETIRÉ — {where} : {out['suspended']} profil(s) mineur(s) suspendu(s), rien n'est supprimé")
    else:
        if out["state"] == "already":
            print(f"RIEN À FAIRE — {where} : déjà autorisé")
            return 0
        if not out["applied"]:
            print(f"À BLANC (rien n'est fait ; --apply pour agir) — {where if out['code'] else 'un foyer'} serait "
                  f"{'autorisé de nouveau' if out['state'] == 'restored' else 'autorisé'}")
            return 0
        print(f"AUTORISÉ — {where}" + (" (de nouveau ; profils suspendus à renouveler par le représentant)"
                                          if out["state"] == "restored" else ""))
    print(json.dumps(service.audit_line(out, "revoke" if revoke else "allow"), ensure_ascii=False))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="nokker", description="Noyau Nokker — API et chat local.")
    p.add_argument("--config", default=None, help="chemin du config.yaml (défaut: $NOKKER_CONFIG ou /etc/nokker/config.yaml)")
    p.add_argument("--tenant", default=INTERNAL_TENANT,
                   help=f"locataire des commandes qui touchent des données (défaut: {INTERNAL_TENANT})")
    sub = p.add_subparsers(dest="command", required=True)

    serve_p = sub.add_parser("serve", help="démarre l'API /v1/chat/completions + /healthz + /metrics")
    serve_p.set_defaults(func=_cmd_serve, unscoped=True)

    migrate_p = sub.add_parser("migrate", help="applique les migrations Postgres (rôle propriétaire)")
    migrate_p.set_defaults(func=_cmd_migrate, unscoped=True)

    chat_p = sub.add_parser("chat", help="exécute un tour local (pas de serveur)")
    chat_p.add_argument("message")
    chat_p.add_argument("--thread", default=None, help="thread_id à réutiliser (défaut: nouveau)")
    chat_p.add_argument("--sender", default=None, help="identité de l'expéditeur (défaut: aucune -> pas de GO possible)")
    chat_p.set_defaults(func=_cmd_chat)

    code_p = sub.add_parser("code", help="tâche de code dans un dossier (Nokker Lokkal), sans serveur")
    code_p.add_argument("task", help="la consigne, ou - pour la lire sur stdin")
    code_p.add_argument("--workspace", default=".", help="dossier de travail (défaut : dossier courant)")
    code_p.add_argument("--backend", choices=["docker", "local"], default="docker",
                        help="docker (défaut) : bac à sable jetable ; local : sur l'hôte, exige --unsafe-local")
    code_p.add_argument("--unsafe-local", action="store_true",
                        help="avec --backend local : accepte que les commandes tournent sur ta machine, avec les accès "
                             "du noyau (jeton local lisible par le modèle)")
    code_p.add_argument("--image", default=None, help="image du bac à sable")
    code_p.add_argument("--host-root", default=None, help="chemin du dossier vu par le démon docker, s'il diffère")
    code_p.add_argument("--mount", default="/workspace",
                        help="chemin du dossier dans le bac à sable (banc SWE-bench : /testbed)")
    code_p.add_argument("--network-name", default=None, help="réseau docker du bac à sable (compose : nokker-sandbox)")
    code_p.add_argument("--no-network", action="store_true", help="bac à sable sans réseau")
    code_p.add_argument("--max-calls", type=int, default=60, help="appels modèle par tour (défaut 60)")
    code_p.add_argument("--no-reasoning", action="store_true", help="raisonnement du modèle coupé (défaut : actif)")
    code_p.add_argument("--no-budget-notice", action="store_true",
                        help="pas de rappel « termine maintenant » à 80 %% des appels")
    code_p.add_argument("--stall-limit", type=int, default=6,
                        help="appels répétés à l'identique avant de conclure (0 : pas de détection ; défaut 6)")
    code_p.add_argument("--mode", choices=["default", "accept_edits", "auto", "plan"], default=None,
                        help="permissions (défaut : réglages de l'utilisateur, sinon accept_edits)")
    code_p.add_argument("--allow", action="append", default=[], help="règle allow en plus, ex. 'terminal(npm test*)'")
    code_p.add_argument("--prefix", default=None, help="préfixe système (défaut : nokker/prompts/prefix-lokkal-code.md)")
    code_p.add_argument("--thread", default=None)
    code_p.add_argument("--sender", default=None, help="identité de l'expéditeur (défaut : aucune -> pas de GO)")
    code_p.add_argument("--json", action="store_true", help="compte rendu JSON (banc)")
    code_p.add_argument("--hooks", action="store_true",
                        help="hooks des réglages (session_start, pre_tool, post_tool, turn_end), comme local.hooks")
    code_p.add_argument("--project-skills", action="store_true",
                        help="skills (les tiens, et ceux du dépôt auxquels tu as fait confiance), comme "
                             "local.project_skills")
    code_p.set_defaults(func=_cmd_code)

    folder_p = sub.add_parser("folder", help="mode dossier : travail de bureau sur un dossier (local.folder_mode)")
    folder_p.add_argument("path", nargs="?", help="le dossier")
    folder_p.add_argument("task", nargs="?", help="la tâche, ou - pour la lire sur stdin")
    folder_p.add_argument("--out", default=None, help="dossier de sortie (défaut : <dossier>-sortie-nokker à côté)")
    folder_p.add_argument("--en-place", action="store_true",
                          help="permet de modifier le dossier lui-même (point de retour pris avant)")
    folder_p.add_argument("--oui", action="store_true", help="valide le plan sans le demander")
    folder_p.add_argument("--approve", default=None, metavar="PASSAGE", help="exécute un plan en attente")
    folder_p.add_argument("--undo", default=None, metavar="PASSAGE", help="défait un passage")
    folder_p.add_argument("--force", action="store_true", help="avec --undo : défait aussi les fichiers modifiés depuis")
    folder_p.add_argument("--max-calls", type=int, default=40, help="appels modèle par tour (défaut 40)")
    folder_p.add_argument("--json", action="store_true", help="état du passage en JSON")
    folder_p.set_defaults(func=_cmd_folder)

    hooks_p = sub.add_parser("hooks", help="hooks du dépôt : voir leur empreinte, leur faire confiance (lot X3)")
    hooks_sub = hooks_p.add_subparsers(dest="hooks_command", required=True)
    for name, help_text in (("show", "hooks du dépôt, empreinte et confiance"),
                            ("trust", "fait confiance aux hooks du dépôt (cette empreinte, ce dossier)")):
        hp = hooks_sub.add_parser(name, help=help_text)
        hp.add_argument("--workspace", default=".", help="dossier du dépôt (défaut : dossier courant)")
        hp.add_argument("--settings", default=None,
                        help="réglages de l'utilisateur (défaut : $NOKKER_HOME/settings.json, sinon "
                             "~/.config/nokker/settings.json)")
        if name == "trust":
            hp.add_argument("--sha256", required=True, help="l'empreinte relue (nokker hooks show), recopiée")
        hp.set_defaults(func=_cmd_hooks, unscoped=True)

    skills_p = sub.add_parser("skills", help="skills du dépôt (.nokker/skills) : empreinte, confiance")
    skills_sub = skills_p.add_subparsers(dest="skills_command", required=True)
    for name, help_text in (("show", "skills du dépôt, empreinte et confiance"),
                            ("trust", "fait confiance aux skills du dépôt (cette empreinte, ce dossier)")):
        sp = skills_sub.add_parser(name, help=help_text)
        sp.add_argument("--workspace", default=".", help="dossier du dépôt (défaut : dossier courant)")
        sp.add_argument("--settings", default=None,
                        help="réglages de l'utilisateur (défaut : $NOKKER_HOME/settings.json, sinon "
                             "~/.config/nokker/settings.json)")
        if name == "trust":
            sp.add_argument("--sha256", required=True, help="l'empreinte relue (nokker skills show), recopiée")
        sp.set_defaults(func=_cmd_skills, unscoped=True)

    from nokker.review.cli import add_review_arguments

    review_p = sub.add_parser("review", help="relecture d'un diff ou d'une PR par le juge, par ligne (lot X13)")
    add_review_arguments(review_p).set_defaults(func=_cmd_review, unscoped=True)

    ar_p = sub.add_parser("auto-review", help="relecteur automatique des cartes : export d'opérateur (lecture seule)")
    ar_sub = ar_p.add_subparsers(dest="auto_review_command", required=True)
    ar_exp = ar_sub.add_parser("export", help="JSON lignes de TOUTES les décisions APPROUVER du relecteur "
                                              "(revue humaine) : date, locataire, carte, outil, règle, effet, "
                                              "arguments résumés, raison, modèle réel, trajectoire (noms d'outils)")
    ar_exp.add_argument("--since", required=True, metavar="ISO", help="début inclus (ISO 8601 ; sans fuseau : UTC)")
    ar_exp.add_argument("--until", metavar="ISO", help="fin exclue (défaut : maintenant)")
    ar_exp.set_defaults(func=_cmd_auto_review, unscoped=True)

    mcp_p = sub.add_parser("mcp", help="Nokker comme serveur MCP : `mcp serve` sur stdio (docs/MCP-SERVER.md)")
    mcp_p.add_argument("mcp_args", nargs=argparse.REMAINDER)
    mcp_p.set_defaults(func=_cmd_mcp, unscoped=True)

    from nokker.importers.cli import add_import_subparser

    add_import_subparser(sub).set_defaults(func=_cmd_import, unscoped=True)

    from nokker.secrets.cli import add_secret_subparsers

    add_secret_subparsers(sub)  # coffre local (X4) : secret set|list|rm, vault migrate|status

    costs_p = add_costs_subparser(sub)
    costs_p.set_defaults(func=_cmd_costs)

    from nokker.ledger.audit import add_audit_subparser

    add_audit_subparser(sub)  # journal d'audit chaîné (X11) : audit export|verify

    from nokker.traces.cli import add_traces_subparser

    add_traces_subparser(sub)  # traces d'entraînement (docs/TRACES.md) : traces export|purge|verify

    from nokker.improve.cli import add_improve_subparser

    add_improve_subparser(sub)  # auto-amélioration hors ligne sous carte (docs/SELF-IMPROVE.md), drapeau self_improve

    devices_p = sub.add_parser("devices", help="appareils enrôlés (approbations fortes, docs/APPROVALS.md)")
    devices_sub = devices_p.add_subparsers(dest="devices_command", required=True)
    approve_p = devices_sub.add_parser("approve", help="confirme un appareil `pending` par son code court")
    approve_p.add_argument("code", help="code d'appairage à 6 caractères affiché par le client à l'enrôlement")
    approve_p.add_argument("--kind", choices=("person", "headless", "background"), default=None,
                           help="nature de l'appareil (défaut person) : headless = banc, sonde, session MCP ; background = tâche de fond")
    approve_p.set_defaults(func=_cmd_devices_approve)
    remove_p = devices_sub.add_parser("remove", help="retire un appareil (sessions, nonces, identité) par son code court")
    remove_p.add_argument("code")
    remove_p.add_argument("--apply", action="store_true", help="valide (sinon : à blanc, compte rendu seulement)")
    remove_p.set_defaults(func=_cmd_devices_remove, unscoped=True)

    redact_p = sub.add_parser("redact-thread", help="re-caviarde les textes d'un fil déjà stocké (secret collé), à blanc par défaut")
    redact_p.add_argument("--thread", required=True, help="identifiant du fil, locataire compris (tn_…:th_…)")
    redact_p.add_argument("--apply", action="store_true", help="valide la réécriture (sinon transaction annulée)")
    erase_p = sub.add_parser("erase", help="efface un compte testeur et son locataire, à blanc par défaut")
    who = erase_p.add_mutually_exclusive_group(required=True)
    who.add_argument("--email")
    who.add_argument("--account", help="identifiant us_…")
    who.add_argument("--pending", action="store_true",
                     help="les comptes dont la personne a accordé la suppression (file account_deletions)")
    erase_p.add_argument("--apply", action="store_true", help="valide l'effacement (exige --confirm)")
    erase_p.add_argument("--confirm", help="l'identifiant us_… du compte, recopié")
    erase_p.add_argument("--journal", metavar="PATH",
                         help="avec --pending --apply : journal de rejeu (une ligne {tenant_id, erased_at} par compte, "
                              "0600, en ajout, fsync avant validation)")
    redact_p.set_defaults(func=_cmd_redact_thread, unscoped=True)
    erase_p.set_defaults(func=_cmd_erase, unscoped=True)

    pages_p = sub.add_parser("pages", help="pages publiques : liste et retrait par l'opérateur (modération, §7.26)")
    pages_sub = pages_p.add_subparsers(dest="pages_command", required=True)
    list_p = pages_sub.add_parser("list", help="pages publiques vues par le relais : page, nom public, locataire, "
                                               "date, taille (jamais le contenu ni le compte)")
    which = list_p.add_mutually_exclusive_group()
    which.add_argument("--public", action="store_true", help="les pages publiques (défaut)")
    which.add_argument("--moderated", action="store_true", help="les pages retirées par la modération")
    list_p.set_defaults(func=_cmd_pages, unscoped=True)
    for name, help_text in (("unpublish", "retire une page de l'accès public (410), à blanc par défaut"),
                            ("restore", "rend une page retirée à son auteur (il pourra la republier), à blanc par défaut")):
        cp = pages_sub.add_parser(name, help=help_text)
        cp.add_argument("target", help="https://<nom>--pub.nokker.app/<id public>, https://<nom>--pages.nokker.app/"
                                       "<page_id>, ou le page_id")
        cp.add_argument("--reason", required=True, help="motif (obligatoire, gardé à l'audit et, pour un retrait, "
                                                        "transmis à l'auteur ; une adresse e-mail y est remplacée)")
        cp.add_argument("--apply", action="store_true", help="agit (sinon : à blanc)")
        cp.set_defaults(func=_cmd_pages, unscoped=True)

    memory_p = sub.add_parser("memory", help="mémoire longue des comptes (docs/CONSOLIDATION.md)")
    memory_sub = memory_p.add_subparsers(dest="memory_command", required=True)
    cons_p = memory_sub.add_parser("consolidate", help="consolidation nocturne, tout de suite (drapeau "
                                                       "memory_consolidation) ; --dry-run : rien n'est écrit")
    who = cons_p.add_mutually_exclusive_group(required=True)
    who.add_argument("--account", help="identifiant us_… du compte")
    who.add_argument("--email", help="adresse du compte (jamais affichée)")
    who.add_argument("--all", action="store_true", help="tous les comptes testeurs")
    cons_p.add_argument("--dry-run", action="store_true", help="à blanc : le plan, sans rien écrire")
    cons_p.add_argument("--json", action="store_true", help="rapport complet en JSON (caviardé)")
    cons_p.set_defaults(func=_cmd_memory_consolidate, unscoped=True)

    household_p = sub.add_parser("household", help="foyers : commandes d'opérateur (profils mineurs, §7.29.4)")
    household_sub = household_p.add_subparsers(dest="household_command", required=True)
    minors_p = household_sub.add_parser("minors", help="foyers autorisés à déclarer des profils mineurs "
                                                         "(household_minors_mode: allowlist)")
    minors_sub = minors_p.add_subparsers(dest="minors_command", required=True)
    for name, help_text in (("allow", "autorise le foyer d'un payeur, à blanc par défaut"),
                            ("revoke", "retire l'autorisation et suspend ses profils mineurs (rien n'est supprimé), "
                                       "à blanc par défaut"),
                            ("list", "les foyers autorisés : code, état, dates, nombre de profils mineurs "
                                     "(jamais l'adresse ni le compte)")):
        mp = minors_sub.add_parser(name, help=help_text)
        sel = mp.add_mutually_exclusive_group(required=name != "list")
        sel.add_argument("--email", help="adresse du payeur (jamais affichée)")
        sel.add_argument("--account", help="identifiant us_… du payeur (jamais affiché)")
        if name != "list":
            mp.add_argument("--apply", action="store_true", help="agit (sinon : à blanc)")
        mp.set_defaults(func=_cmd_household, unscoped=True)

    mandate_p = sub.add_parser("mandate", help="mandats de dépense signés par passkey (docs/PAYMENTS.md)")
    mandate_sub = mandate_p.add_subparsers(dest="mandate_command", required=True)
    verify_p = mandate_sub.add_parser("verify", help="vérifie HORS LIGNE une enveloppe de mandat (fichier JSON, ou - "
                                                     "pour l'entrée standard) : code 0 si valide, 1 sinon")
    verify_p.add_argument("path", help="fichier de l'enveloppe (GET /v1/payments/mandates/{id} → `envelope`), ou -")
    verify_p.add_argument("--origin", help="origine WebAuthn attendue (sinon celle de l'enveloppe)")
    verify_p.add_argument("--device-key", help="clé publique SPKI (base64url) de l'appareil, si on la connaît")
    verify_p.set_defaults(func=_cmd_mandate_verify, unscoped=True)

    return p


def _cmd_mandate_verify(args: argparse.Namespace) -> int:
    from nokker.payments.mandate import verify_envelope

    try:
        raw = sys.stdin.read() if args.path == "-" else Path(args.path).read_text(encoding="utf-8")
        env = json.loads(raw)
    except (OSError, ValueError) as e:
        print(json.dumps({"valid": False, "errors": [f"enveloppe illisible : {e}"]}, ensure_ascii=False))
        return 1
    if isinstance(env, dict) and "envelope" in env and "format" not in env:  # réponse entière de la route
        env = env["envelope"]
    out = verify_envelope(env, trusted_spki=args.device_key, expected_origin=args.origin).to_json()
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if out["valid"] else 1


def _cmd_auto_review(args: argparse.Namespace) -> int:
    from nokker.approvals.auto_review_export import main as export_main

    dsn = _admin_dsn(args)
    if not dsn:
        return 1
    try:
        n = export_main(dsn, args.since, args.until, sys.stdout)
    except ValueError as e:
        print(f"[erreur: date ISO illisible ({e})]", file=sys.stderr)
        return 2
    print(f"[{n} décision(s) approuvée(s)]", file=sys.stderr)
    return 0


def _cmd_mcp(args: argparse.Namespace) -> int:
    from nokker.mcp_server import main as mcp_main

    return mcp_main(list(args.mcp_args))


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "unscoped", False):  # serve fixe le locataire par requête ; migrate n'en a pas
        return args.func(args)
    with tenant_scope(args.tenant):
        return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["build_parser", "main"]
