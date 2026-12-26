"""Câblage local de l'Atelier (`local.atelier`, éteint par défaut) : service, outils du modèle, routes du propriétaire.

Éteint : aucun outil, aucune route (404), la surface d'outils reste identique à l'octet. Allumé : `AtelierService` avec
l'exécuteur par le proxy du bac (`runner.py`) et la sortie réseau `egress-atelier` (`egress.py`)."""
from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path
from typing import Any

from nokker.atelier import spec as S
from nokker.atelier import texts as T
from nokker.atelier.egress import CTL_SECRET, CTL_SOCKET, TRIAL_BYTES_OUT, EgressCtl, ensure_secret, guarded_run
from nokker.atelier.runner import IMAGE_DEFAULT, NETWORK_DEFAULT, RunError, RunSpec, run_docker, sandbox_env
from nokker.atelier.service import AtelierService, AtelierServiceError
from nokker.core.ports import ToolContext, ToolSpec
from nokker.core.turn import Effect, ToolResult
from nokker.qa.untrusted import fence_checked, inline

TICK_S = 30.0
_HOST_OK = re.compile(r"^(?=.{1,253}$)(?:[a-z0-9-]{1,63}\.)*[a-z0-9-]{1,63}$")


def clean_host(h: object) -> str:
    """Un nom d'hôte rendu au modèle ou à la personne : seulement [a-z0-9.-], ≤ 253, labels ≤ 63 ; sinon « (nom illisible) »
    (les hôtes qu'un script a tenté de joindre sont pilotables par une page : redirection vers un nom choisi)."""
    s = str(h or "").strip().lower()
    return s if _HOST_OK.match(s) else T.UNREADABLE_HOST


def added_domains(domains: tuple[str, ...], said: str) -> list[str]:
    """Domaines du brouillon qui n'apparaissent PAS dans ce que la personne a écrit (signalés, jamais refusés)."""
    low = said.lower()
    out = []
    for d in domains:
        base = d[2:] if d.startswith("*.") else d
        apex = ".".join(base.split(".")[-2:])
        if base not in low and apex not in low:
            out.append(d)
    return out


def build_atelier(conf: dict[str, Any], state_dir: Path, *, ctl: EgressCtl | None = None) -> AtelierService:
    """`local.atelier` : `{enabled, instance, host_root, image, network, egress_socket, egress_secret, scheduler}`.
    `host_root` : le chemin, tel que le VOIT le démon docker, du dossier d'état de l'Atelier (le noyau tourne dans un conteneur)."""
    svc = AtelierService(Path(state_dir))
    instance = str(conf.get("instance") or "")
    host_root = Path(str(conf.get("host_root") or svc.root))
    image = str(conf.get("image") or IMAGE_DEFAULT)
    network = str(conf.get("network") or NETWORK_DEFAULT)
    if ctl is None:
        secret_path = str(conf.get("egress_secret") or CTL_SECRET)
        try:
            ensure_secret(secret_path)
        except OSError:
            pass  # sans secret écrit, la politique sera refusée par egress-atelier : échec fermé
        ctl = EgressCtl(str(conf.get("egress_socket") or CTL_SOCKET), secret_path)

    def host(p: Path) -> Path:
        return host_root / p.relative_to(svc.root)

    def run(script_id: str, run_id: str, manifest: S.Manifest, code: Path, data: Path,
            bytes_out_max: int | None = None) -> dict[str, Any]:
        sandbox_env()  # pas de proxy du bac : échec fermé AVANT de poser la moindre politique réseau
        spec = RunSpec(script_id=script_id, run_id=run_id, manifest=manifest, code_dir=host(code), data_dir=host(data),
                       proxy_url="", instance=instance, network=network, image=image)
        out, report = guarded_run(ctl, spec, run_docker, now=time.time(), bytes_out_max=bytes_out_max)
        return {**out, "report": report}

    svc.runner = lambda s, code, data: run(s.id, f"{s.id}-{int(time.time())}", s.manifest, code, data)
    svc.trial_runner = lambda d, code, data: run("trial", d.draft_id, d.manifest, code, data, TRIAL_BYTES_OUT)
    return svc


def start_scheduler(svc: AtelierService, stop: threading.Event | None = None) -> threading.Thread:
    stop = stop or threading.Event()

    def loop() -> None:
        while not stop.wait(TICK_S):
            try:
                svc.tick()
            except Exception:  # noqa: BLE001 — un tour raté ne tue pas l'horloge
                pass
    t = threading.Thread(target=loop, daemon=True, name="atelier-scheduler")
    t.start()
    return t


# ── outils du modèle ──
def _params(schema: dict[str, str], props: dict[str, Any], required: list[str]) -> dict[str, Any]:
    out = {k: {**v, "description": schema[k]} for k, v in props.items()}
    return {"type": "object", "properties": out, "required": required}


class AtelierToolSource:
    def __init__(self, svc: AtelierService, scrub: Any = None) -> None:
        self.svc, self.scrub, self.source_name = svc, scrub, "builtin:atelier"
        self._said: dict[str, str] = {}   # fil → ce que la personne a écrit (vu par les appels de ce fil)

    def specs(self) -> list[ToolSpec]:
        return [
            ToolSpec(name=T.PROPOSE_TOOL, description=T.PROPOSE_DESCRIPTION, effect=Effect.READ, source=self.source_name,
                     locality="local", parameters=_params(T.PROPOSE_PARAMS, {"manifest": {"type": "object"},
                                                                              "files": {"type": "object"}},
                                                          ["manifest", "files"])),
            ToolSpec(name=T.TRY_TOOL, description=T.TRY_DESCRIPTION, effect=Effect.READ, source=self.source_name,
                     locality="local", fresh=True,
                     parameters=_params(T.TRY_PARAMS, {"draft_id": {"type": "string"}}, ["draft_id"])),
            ToolSpec(name=T.REPAIR_TOOL, description=T.REPAIR_DESCRIPTION, effect=Effect.WRITE, source=self.source_name,
                     locality="local", fresh=True,
                     parameters=_params(T.REPAIR_PARAMS, {"script_id": {"type": "string"}, "manifest": {"type": "object"},
                                                          "files": {"type": "object"}}, ["script_id", "manifest", "files"])),
            ToolSpec(name=T.INSTALL_TOOL, description=T.INSTALL_DESCRIPTION, effect=Effect.SEND_EXTERNAL,
                     effect_of=self.install_effect, source=self.source_name, locality="local",
                     normalize_args=self.normalize_install,
                     parameters=_params(T.INSTALL_PARAMS, {"draft_id": {"type": "string"}, "digest": {"type": "string"}},
                                        ["draft_id"])),
        ]

    def install_effect(self, args: dict[str, Any]) -> Effect:
        """La carte n'existe QUE pour un brouillon connu ET essayé avec succès (empreinte exacte). Sinon aucune carte n'est posée :
        l'appel se lit comme un refus (`call` ne fait rien sans une carte approuvée), jamais une carte vide à approuver."""
        try:
            d = self.svc.draft(str(args.get("draft_id") or ""))
        except AtelierServiceError:
            return Effect.READ
        return Effect.SEND_EXTERNAL if d.tried_ok else Effect.READ

    def normalize_install(self, thread_id: str, args: dict[str, Any]) -> dict[str, Any]:
        """Avant la carte : l'empreinte et TOUT ce que la carte montre (`card`) viennent du NOYAU, construits depuis le
        manifeste VALIDÉ du brouillon, jamais du modèle ; ils entrent dans `args_sha256`. Tout champ fourni par le modèle autre
        que `draft_id` est jeté (un `card` mensonger, un `digest` inventé, une clé en trop)."""
        draft_id = str(args.get("draft_id") or "")
        args.clear()
        args["draft_id"] = draft_id
        try:
            d = self.svc.draft(draft_id)
        except AtelierServiceError:
            return args  # brouillon inconnu : l'appel sera refusé ; aucune fiche n'est inventée
        card = self.svc.card(d)
        args["digest"] = d.digest
        args["card"] = {k: card[k] for k in ("name", "purpose", "schedule", "domains", "folders", "notify", "budget")}
        args["card"]["draft_id"] = d.draft_id  # le client ne lit que `card` : « voir le code » charge …/drafts/{draft_id}/code
        args["card"]["notice"] = T.AUTO_REPAIR_NOTE  # l'accord de la personne couvre la réparation à droits constants : dit
        args["card"]["notice_en"] = T.PERSON_TEXTS_EN["AUTO_REPAIR_NOTE"]  # additif : le client en anglais le lit ici
        if d.script_id:  # réparation à droits changés : la même carte, avec le script réparé nommé
            args["card"]["repair_of"] = d.script_id
        return args

    def _remember(self, ctx: ToolContext) -> str:
        said = getattr(getattr(getattr(ctx, "turn", None), "input", None), "text", "") or ""
        if said:
            self._said[ctx.thread_id] = (self._said.get(ctx.thread_id, "") + " " + said)[-20000:]
        return self._said.get(ctx.thread_id, "")

    def call(self, name: str, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult:
        args = dict(arguments or {})
        self._remember(ctx)
        try:
            if name == T.PROPOSE_TOOL:
                d = self.svc.propose(args.get("manifest"), args.get("files"))
                if not self._show_code(ctx, d):
                    return self._err(name, T.REFUSED.format(why=T.SERVICE_REFUSALS["stopped"]))
                m = d.manifest
                return self._ok(name, T.PROPOSED.format(draft_id=d.draft_id, digest=d.digest[:12], purpose=m.purpose,
                                                        schedule=f"{m.schedule['cron']} ({m.schedule['tz']})",
                                                        domains=", ".join(m.domains) or "aucun"))
            if name == T.TRY_TOOL:
                return self._try(name, str(args.get("draft_id") or ""), ctx)
            if name == T.REPAIR_TOOL:
                d = self.svc.propose(args.get("manifest"), args.get("files"), script_id=str(args.get("script_id") or ""))
                if not self._show_code(ctx, d):
                    return self._err(name, T.REFUSED.format(why=T.SERVICE_REFUSALS["stopped"]))
                tried = self._try(T.TRY_TOOL, d.draft_id, ctx)
                if tried.is_error or not self.svc.draft(d.draft_id).tried_ok:  # l'essai a échoué : le modèle lit pourquoi
                    return self._err(name, tried.content)
                out = self.svc.apply_repair(d.draft_id)
                s = self.svc._scripts[str(args.get("script_id"))]
                if out["result"] == "repaired":
                    return self._ok(name, T.REPAIRED.format(name=inline(s.manifest.name, 60), version=out["version"]))
                return self._ok(name, T.REPAIR_NEEDS_CARD.format(rights=", ".join(out["rights"]), draft_id=d.draft_id))
            if name == T.INSTALL_TOOL:
                if not ctx.approval_id:  # JAMAIS sans une carte approuvée (ni quand la carte n'a pas été posée, ni en parallèle d'un essai)
                    return self._err(name, T.REFUSED.format(why=T.SERVICE_REFUSALS["not_approved"]))
                d = self.svc.draft(str(args.get("draft_id") or ""))
                s = self.svc.install(d.draft_id, str(args.get("digest") or ""))
                return self._ok(name, T.INSTALL_SENT.format(name=inline(s.manifest.name, 60), script_id=s.id))
        except S.AtelierError as e:
            self._live_refused(name, ctx, inline(str(e), 300))
            return self._err(name, T.REFUSED.format(why=inline(str(e), 300)))
        except AtelierServiceError as e:
            self._live_refused(name, ctx, T.SERVICE_REFUSALS.get(e.code, T.SERVICE_REFUSAL_FALLBACK))
            return self._err(name, T.REFUSED.format(why=T.SERVICE_REFUSALS.get(e.code, T.SERVICE_REFUSAL_FALLBACK)))
        except RunError as e:
            return self._err(name, T.NOT_AVAILABLE.format(why=inline(f"{e.code} : {e}", 200)))
        return self._err(name, T.REFUSED.format(why="outil inconnu"))

    def _live_refused(self, name: str, ctx: ToolContext, why: str) -> None:
        """Le valideur refuse un brouillon écrit en direct : la bulle le dit (le code montré n'est pas un brouillon)."""
        if name in (T.PROPOSE_TOOL, T.REPAIR_TOOL):
            self.svc.live.refused(ctx.thread_id, why)

    def _show_code(self, ctx: ToolContext, d: Any) -> bool:
        """Le code du brouillon s'affiche EN DIRECT (`task.code`) sous la tâche : l'écriture du script est une étape de la bulle
        `task` (elle ouvre la tâche si l'essai n'a pas encore commencé). False si la personne a arrêté la tâche dans ce tour."""
        flow = self.svc.flow
        if flow is None:
            return True
        lw = self.svc.live.take(ctx.thread_id)  # écrit en direct pendant la génération ? alors le valideur vient de l'accepter
        if lw is not None and not flow.stopped(ctx.thread_id, ctx.turn_index) and self.svc.live.verified(lw, d.draft_id, dict(d.files)):
            return True
        sid = flow.begin_step(ctx.thread_id, ctx.sender or "", "atelier.write", T.WRITE_STEP.format(name=inline(d.manifest.name, 60)),
                              source="atelier", title=d.manifest.name, turn=ctx.turn_index,
                              detail_en=T.PERSON_TEXTS_EN["WRITE_STEP"].format(name=inline(d.manifest.name, 60)))
        if sid is None:
            return False
        f = flow.current(ctx.thread_id)
        if f is not None:
            self.svc.code.push(f.task_id, ctx.thread_id, d.draft_id, dict(d.files))
        flow.end_step(ctx.thread_id, sid, "done")
        return True

    def _try(self, name: str, draft_id: str, ctx: ToolContext) -> ToolResult:
        d = self.svc.draft(draft_id)
        domains = d.manifest.domains
        added = added_domains(domains, self._said.get(ctx.thread_id, ""))
        flow = self.svc.flow
        sid = None
        if flow is not None:  # AVANT le lancement : la personne voit à qui l'essai parle et peut l'arrêter
            where = T.TRY_PARLE.format(domains=", ".join(domains)) if domains else T.TRY_NO_NETWORK
            notice = T.NOTICE_ADDED.format(domains=", ".join(added)) if added else ""
            where_en = (T.PERSON_TEXTS_EN["TRY_PARLE"].format(domains=", ".join(domains)) if domains
                        else T.PERSON_TEXTS_EN["TRY_NO_NETWORK"])
            notice_en = T.PERSON_TEXTS_EN["NOTICE_ADDED"].format(domains=", ".join(added)) if added else ""
            sid = flow.begin_step(ctx.thread_id, ctx.sender or "", "atelier.try", where, source="atelier",
                                  title=d.manifest.name, turn=ctx.turn_index, notice=notice, detail_en=where_en, notice_en=notice_en)
            if sid is None:  # arrêté par la personne
                return self._err(name, T.REFUSED.format(why=T.SERVICE_REFUSALS["stopped"]))
        t0 = time.time()
        ok = True
        try:
            out = self.svc.trial(draft_id)
            status, body = "réussi", json.dumps({"value": out.get("value"), "summary": out.get("summary")}, ensure_ascii=False)
        except RunError as e:
            if e.code in ("sandbox_unavailable", "egress_unavailable"):
                if flow is not None:
                    flow.end_step(ctx.thread_id, sid, "failed")
                    flow.finish(ctx.thread_id, "failed")
                raise
            out, status, body, ok = {}, f"en échec ({e.code})", str(e), False
        rep = out.get("report") if isinstance(out, dict) else None
        denied = ", ".join(clean_host(h) for h in ((rep or {}).get("denied") or [])[:20]) or "aucun"
        if flow is not None:
            flow.end_step(ctx.thread_id, sid, "done" if ok else "failed")
            flow.finish(ctx.thread_id, "done" if ok else "failed")
        data, _ = fence_checked("atelier", body)
        return self._ok(name, T.TRIED.format(status=status, seconds=round(time.time() - t0, 1),
                                            meta=f"Domaines refusés : {denied}.", data=data))

    def _ok(self, name: str, text: str) -> ToolResult:
        if self.scrub is not None:
            text = self.scrub(text)
        return ToolResult(call_id="", name=name, content=text)

    @staticmethod
    def _err(name: str, text: str) -> ToolResult:
        return ToolResult(call_id="", name=name, content=text, is_error=True)


# ── routes du propriétaire (`/v1/local/atelier*`) ──
_RE_SCRIPT = re.compile(r"^/v1/local/atelier/scripts/(al_[0-9a-f]{16})(?:/(pause|resume|remove|rollback|run))?$")


_RE_DRAFT_CODE = re.compile(r"^/v1/local/atelier/drafts/(ad_[0-9a-f]{16})/code$")
_RE_TASK_CODE = re.compile(r"^/v1/local/atelier/tasks/(tk_[A-Za-z0-9_\-]{1,64})/code$")
_RE_SCRIPT_CODE = re.compile(r"^/v1/local/atelier/scripts/(al_[0-9a-f]{16})/code$")


def owner_route(svc: AtelierService | None, method: str, path: str) -> tuple[int, dict[str, Any]]:
    if svc is None:
        return 404, {"error": {"code": "disabled", "message": "Atelier désactivé (local.atelier.enabled)"}}
    bare = path.split("?", 1)[0].rstrip("/")
    mc = _RE_DRAFT_CODE.match(bare) or _RE_SCRIPT_CODE.match(bare)
    if mc and method == "GET":  # « Voir le code » : texte brut, lecture seule (le client ne l'interprète jamais)
        try:
            if mc.re is _RE_DRAFT_CODE:
                d = svc.draft(mc.group(1))
                return 200, {"draft_id": d.draft_id, "code_sha": d.code_sha, "digest": d.digest, "files": dict(d.files)}
            return 200, svc.code_of(mc.group(1))
        except AtelierServiceError as e:
            return 404, {"error": {"code": e.code, "message": str(e)}}
    mt = _RE_TASK_CODE.match(bare)
    if mt and method == "GET":  # reprise après coupure ou ouverture tardive de la fenêtre de code
        snap = svc.code.snapshot(mt.group(1))
        if snap is None:
            return 404, {"error": {"code": "unknown_task", "message": "tâche inconnue ou sans code"}}
        return 200, snap
    if bare == "/v1/local/atelier/scripts" and method == "GET":
        return 200, {"scripts": svc.list()}
    m = _RE_SCRIPT.match(bare)
    if not m:
        return 404, {"error": {"code": "not_found"}}
    sid, action = m.group(1), m.group(2)
    try:
        if action is None and method == "GET":
            return 200, svc.view(sid)
        if method == "POST" and action in ("pause", "resume", "remove", "rollback"):
            getattr(svc, action)(sid)
            return 200, svc.view(sid)
        if method == "POST" and action == "run":
            return 200, {"run": svc.run_once(sid, trigger="manual")}
    except AtelierServiceError as e:
        return (404 if e.code == "unknown_script" else 409), {"error": {"code": e.code, "message": str(e)}}
    return 404, {"error": {"code": "not_found"}}


__all__ = ["AtelierToolSource", "build_atelier", "owner_route", "start_scheduler"]
