"""Service de l'Atelier (docs/ATELIER.md) : scripts installés, planification, journal, états, réparation.

Local (Lokkal) : l'état est un fichier JSON 0600 sous le dossier d'état du noyau ; le code approuvé est rangé par
VERSION (`<id>/code/v<n>/`), le dossier propre du script dans `<id>/data/`. Ce module ne lance rien lui-même : `runner`
(un passage dans le bac) et `notify` (prévenir la personne) sont injectés ; l'horloge aussi."""
from __future__ import annotations

import json
import os
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from nokker.agents.cron import next_run
from nokker.atelier import spec as S
from nokker.atelier.runner import RunError

STATES = ("active", "paused", "broken", "removed")  # + `pending` (carte en attente) : un champ, pas un état
BROKEN_AFTER = 2          # échecs de suite avant « en panne » (et proposition de réparation)
JOURNAL_MAX = 100
VALUE_MAX = 64 * 1024


class AtelierServiceError(Exception):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code


@dataclass
class Draft:
    """Ce que la carte d'installation montrera : le manifeste validé, le code, et l'empreinte qu'elle approuve."""
    draft_id: str
    manifest: S.Manifest
    files: dict[str, str]
    code_sha: str
    digest: str
    script_id: str | None = None   # renseigné pour une RÉPARATION (le script existe déjà)
    created_at: float = 0.0
    tried_digest: str = ""         # empreinte sha256(code|droits) EXACTE du contenu qui a réussi un essai en atelier

    @property
    def tried_ok(self) -> bool:
        """Un essai a réussi sur CE contenu EXACT : l'empreinte recalculée MAINTENANT (code et droits) est celle de l'essai et
        celle de la carte ; toute modification après l'essai, même d'un octet, remet « pas essayé »."""
        now = S.approval_digest(S.code_sha(self.files), self.manifest)
        return bool(self.tried_digest) and self.tried_digest == now == self.digest

    @tried_ok.setter
    def tried_ok(self, value: bool) -> None:  # raccourci des tests : « essayé tel quel »
        self.tried_digest = S.approval_digest(S.code_sha(self.files), self.manifest) if value else ""


@dataclass
class Script:
    id: str
    manifest: S.Manifest
    version: int
    code_sha: str
    approved_digest: str
    state: str = "active"
    created_at: float = 0.0
    next_run_at: float | None = None
    fails: int = 0
    last_value: Any = None
    last_ok_at: float | None = None
    history: list[dict[str, Any]] = field(default_factory=list)   # [{version, code_sha, at, kind}]
    journal: list[dict[str, Any]] = field(default_factory=list)   # passages, les plus récents en dernier
    pending: dict[str, Any] | None = None                          # réparation en attente d'une carte (droits changés)


def _iso(ts: float | None) -> str | None:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat() if ts else None


@dataclass
class AtelierService:
    state_dir: Path
    runner: Callable[[Script, Path, Path], dict[str, Any]] | None = None   # (script, code_dir, data_dir) → {value, summary}
    notify: Callable[[Script, str, str], None] | None = None               # (script, kind, texte)
    summarize: Callable[[Script, Any, Any], str] | None = None             # appel borné au modèle, SEULEMENT sur « nouveau »
    clock: Callable[[], float] = time.time
    flow: Any = None   # nokker.desktop.flow.TaskFlow (bulle `task`, source atelier) : posé à la construction
    code: Any = None   # nokker.atelier.code.CodeStream (événement `task.code`) : posé à la construction
    live: Any = None   # nokker.atelier.live.AtelierLive (écriture en direct) : posé à la construction
    _scripts: dict[str, Script] = field(default_factory=dict, init=False)
    _drafts: dict[str, Draft] = field(default_factory=dict, init=False)
    _lock: threading.RLock = field(default_factory=threading.RLock, init=False)

    def __post_init__(self) -> None:
        if self.flow is None:
            from nokker.desktop.flow import TaskFlow

            self.flow = TaskFlow(clock=self.clock)
        if self.code is None:
            from nokker.atelier.code import CodeStream

            self.code = CodeStream(save_dir=Path(self.state_dir) / "atelier" / "tasks")
        if self.live is None:
            from nokker.atelier.live import AtelierLive

            self.live = AtelierLive(self)
        self.root = Path(self.state_dir) / "atelier"
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._load()

    # ── état disque ──
    @property
    def _file(self) -> Path:
        return self.root / "scripts.json"

    def _load(self) -> None:
        if not self._file.is_file():
            return
        try:
            raw = json.loads(self._file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        for sid, d in (raw.get("scripts") or {}).items():
            m = S.validate_manifest(d["manifest"])
            self._scripts[sid] = Script(id=sid, manifest=m, version=d["version"], code_sha=d["code_sha"],
                                        approved_digest=d["approved_digest"], state=d.get("state", "active"),
                                        created_at=d.get("created_at", 0.0), next_run_at=d.get("next_run_at"),
                                        fails=d.get("fails", 0), last_value=d.get("last_value"),
                                        last_ok_at=d.get("last_ok_at"), history=d.get("history", []),
                                        journal=d.get("journal", []), pending=d.get("pending"))

    def _save(self) -> None:
        data = {"v": 1, "scripts": {sid: {"manifest": s.manifest.to_json(), "version": s.version, "code_sha": s.code_sha,
                                          "approved_digest": s.approved_digest, "state": s.state,
                                          "created_at": s.created_at, "next_run_at": s.next_run_at, "fails": s.fails,
                                          "last_value": s.last_value, "last_ok_at": s.last_ok_at, "history": s.history,
                                          "journal": s.journal[-JOURNAL_MAX:], "pending": s.pending}
                                    for sid, s in self._scripts.items()}}
        tmp = self._file.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, self._file)

    def code_dir(self, s: Script, version: int | None = None) -> Path:
        return self.root / s.id / "code" / f"v{version or s.version}"

    def data_dir(self, s: Script) -> Path:
        return self.root / s.id / "data"

    # ── proposer (l'Atelier : essai en bac, puis la carte) ──
    def propose(self, manifest_raw: Any, files_raw: Any, *, script_id: str | None = None) -> Draft:
        m = S.validate_manifest(manifest_raw)
        files = S.validate_files(files_raw, m.entry)
        sha = S.code_sha(files)
        with self._lock:
            if script_id is not None and script_id not in self._scripts:
                raise AtelierServiceError("unknown_script")
            d = Draft(draft_id="ad_" + secrets.token_hex(8), manifest=m, files=files, code_sha=sha,
                      digest=S.approval_digest(sha, m), script_id=script_id, created_at=self.clock())
            self._drafts[d.draft_id] = d
            for k in [k for k, v in self._drafts.items() if self.clock() - v.created_at > 3600][:50]:
                del self._drafts[k]
        return d

    def card(self, d: Draft) -> dict[str, Any]:
        """Ce que la carte d'installation affiche (le texte lisible vient de la couche d'affichage ; ici, les faits)."""
        m = d.manifest
        return {"draft_id": d.draft_id, "purpose": m.purpose, "name": m.name, "schedule": dict(m.schedule),
                "domains": list(m.domains), "folders": ["son dossier propre", *m.mounts], "notify": dict(m.notify),
                "budget": dict(m.budget), "code_sha": d.code_sha, "digest": d.digest, "files": sorted(d.files)}

    # ── essai en atelier (le bac, SANS donnée de la personne, domaines du brouillon) ──
    trial_runner: Callable[[Draft, Path, Path], dict[str, Any]] | None = None

    def trial(self, draft_id: str) -> dict[str, Any]:
        """Un passage d'ESSAI du brouillon : jamais journalisé comme un passage, jamais de notification ; rend la sortie du
        script (ou lève `RunError`). Le code d'essai vit sous `trials/<brouillon>/`, effacé avec le brouillon."""
        with self._lock:
            d = self._drafts.get(draft_id)
            if d is None:
                raise AtelierServiceError("unknown_draft")
        if self.trial_runner is None:
            raise AtelierServiceError("no_runner")
        digest_before = S.approval_digest(S.code_sha(d.files), d.manifest)
        base = self.root / "trials" / d.draft_id
        code = base / "code"
        for rel, text in d.files.items():
            p = code / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8")
        data = base / "data"
        data.mkdir(parents=True, exist_ok=True, mode=0o700)
        out = self.trial_runner(d, code, data)
        with self._lock:
            # le lanceur n'a pas levé : le script a rendu un JSON valide dans ses limites. L'essai vaut pour le contenu qui A
            # tourné (empreinte prise AVANT le lancement) ; si le brouillon a bougé depuis, rien n'est marqué.
            if digest_before == S.approval_digest(S.code_sha(d.files), d.manifest):
                d.tried_digest = digest_before
        return out

    def draft(self, draft_id: str) -> Draft:
        with self._lock:
            d = self._drafts.get(draft_id)
            if d is None:
                raise AtelierServiceError("unknown_draft")
            return d

    # ── installer ──
    def install(self, draft_id: str, approved_digest: str) -> Script:
        """Après la carte d'installation : l'accord doit porter sur CETTE empreinte (code et droits)."""
        with self._lock:
            d = self._drafts.get(draft_id)
            if d is None:
                raise AtelierServiceError("unknown_draft")
            if d.script_id is not None:  # réparation à droits changés : MÊME carte, même classe, même usage unique
                return self._approve_repair(d, approved_digest)
            if approved_digest != d.digest:
                raise AtelierServiceError("digest_mismatch", "l'accord ne porte pas sur ce code et ces droits")
            if not d.tried_ok:
                raise AtelierServiceError("not_tried", "pas d'installation sans un essai réussi")
            sid = "al_" + secrets.token_hex(8)
            s = Script(id=sid, manifest=d.manifest, version=1, code_sha=d.code_sha, approved_digest=d.digest,
                       created_at=self.clock(), history=[{"version": 1, "code_sha": d.code_sha, "at": self.clock(),
                                                          "kind": "approved"}])
            self._write_code(s, 1, d.files)
            self.data_dir(s).mkdir(parents=True, exist_ok=True, mode=0o700)
            s.next_run_at = self._next(s)
            self._scripts[sid] = s
            del self._drafts[draft_id]
            self._save()
            return s

    def _write_code(self, s: Script, version: int, files: dict[str, str]) -> None:
        root = self.code_dir(s, version)
        for rel, text in files.items():
            p = root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8")
        root.chmod(0o500)

    def _next(self, s: Script) -> float | None:
        nxt = next_run(s.manifest.schedule["cron"], s.manifest.schedule["tz"],
                       datetime.fromtimestamp(self.clock(), tz=timezone.utc))
        return nxt.timestamp() if nxt else None

    # ── passages ──
    def due(self) -> list[Script]:
        now = self.clock()
        with self._lock:
            return [s for s in self._scripts.values() if s.state == "active" and s.next_run_at and s.next_run_at <= now]

    def tick(self) -> int:
        """Lance les passages échus (un à la fois par script) ; rend le nombre lancé."""
        n = 0
        for s in self.due():
            self.run_once(s.id, trigger="schedule")
            n += 1
        return n

    def run_once(self, script_id: str, *, trigger: str = "manual") -> dict[str, Any]:
        with self._lock:
            s = self._scripts.get(script_id)
            if s is None or s.state == "removed":
                raise AtelierServiceError("unknown_script")
            if self._runs_today(s) >= s.manifest.budget["runs_per_day"] and trigger == "schedule":
                s.next_run_at = self._next(s)
                self._record(s, trigger, "skipped", "budget : passages du jour atteints")
                self._save()
                return s.journal[-1]
        if self.runner is None:
            raise AtelierServiceError("no_runner")
        t0 = self.clock()
        try:
            self._verify(s)
            out = self.runner(s, self.code_dir(s), self.data_dir(s))
            value = out.get("value")
            if len(json.dumps(value, ensure_ascii=False, sort_keys=True)) > VALUE_MAX:
                raise RunError("output_too_big", "valeur trop volumineuse")
            ok, code, text = True, "", str(out.get("summary") or "")
            report = out.get("report") if isinstance(out.get("report"), dict) else None
        except RunError as e:
            ok, code, text, value, report = False, e.code, str(e), None, None
        except Exception as e:  # noqa: BLE001 — un passage qui échoue est un fait du journal, pas un arrêt du service
            ok, code, text, value, report = False, "launch", type(e).__name__, None, None
        with self._lock:
            return self._after(s, trigger, ok, code, text, value, self.clock() - t0, report)

    def _verify(self, s: Script) -> None:
        """Le code qui va tourner est EXACTEMENT celui dont l'empreinte est au dossier : une modification du disque après
        l'accord (ou une version effacée) arrête le passage avant tout lancement."""
        root = self.code_dir(s)
        try:
            files = {str(p.relative_to(root)): p.read_text(encoding="utf-8") for p in root.rglob("*") if p.is_file()}
        except (OSError, UnicodeDecodeError):
            raise RunError("code_changed", "le code approuvé est illisible") from None
        if S.code_sha(files) != s.code_sha:
            raise RunError("code_changed", "le code sur le disque n'est plus celui qui a été approuvé")

    def _runs_today(self, s: Script) -> int:
        day = self.clock() - 86400
        return sum(1 for j in s.journal if j.get("at", 0) >= day and j.get("status") != "skipped")

    def _record(self, s: Script, trigger: str, status: str, text: str, **extra: Any) -> None:
        s.journal.append({"at": self.clock(), "trigger": trigger, "status": status, "text": text[:300],
                          "version": s.version, **extra})
        del s.journal[:-JOURNAL_MAX]

    def _after(self, s: Script, trigger: str, ok: bool, code: str, text: str, value: Any, dur: float,
               report: dict[str, Any] | None = None) -> dict[str, Any]:
        s.next_run_at = self._next(s)
        extra = {"network": {"bytes_out": report.get("bytes_out", 0), "denied": list(report.get("denied") or [])[:20]}} \
            if report else {}
        if not ok:
            s.fails += 1
            self._record(s, trigger, "failed", f"{code} : {text}", code=code, seconds=round(dur, 2), **extra)
            if s.fails >= BROKEN_AFTER and s.state == "active":
                s.state = "broken"
                self._notify(s, "broken", "Le script est en panne : il a échoué %d fois de suite." % s.fails)
            self._save()
            return s.journal[-1]
        s.fails = 0
        new = json.dumps(value, ensure_ascii=False, sort_keys=True) != json.dumps(s.last_value, ensure_ascii=False,
                                                                                 sort_keys=True)
        first = s.last_ok_at is None
        old, s.last_value, s.last_ok_at = s.last_value, value, self.clock()
        self._record(s, trigger, "ok", text, changed=bool(new), seconds=round(dur, 2), **extra)
        when = s.manifest.notify["when"]
        if (when == "always") or (when == "change" and new and not first):
            msg = text
            if self.summarize is not None and new:  # le SEUL appel au modèle : sur « du nouveau », une fois, borné
                try:
                    msg = self.summarize(s, old, value) or text
                except Exception:  # noqa: BLE001
                    msg = text
            self._notify(s, "change" if new else "run", msg)
        self._save()
        return s.journal[-1]

    def _notify(self, s: Script, kind: str, text: str) -> None:
        if self.notify is not None:
            from nokker.atelier.summary import scrub_links

            try:  # TOUT texte notifié : le « summary » d'un script vient d'une page ; aucun lien, adresse ni numéro
                self.notify(s, kind, scrub_links(text))
            except Exception:  # noqa: BLE001 — la notification ne casse jamais le passage
                pass

    # ── contrôle ──
    def pause(self, sid: str) -> Script:
        return self._set_state(sid, "paused", frm=("active", "broken"))

    def resume(self, sid: str) -> Script:
        with self._lock:
            s = self._get(sid)
            if s.state == "removed":
                raise AtelierServiceError("bad_state")
            s.state, s.fails = "active", 0
            s.next_run_at = self._next(s)
            self._save()
            return s

    def remove(self, sid: str) -> Script:
        with self._lock:
            s = self._get(sid)
            s.state, s.next_run_at = "removed", None
            self._notify(s, "removed", "Le script a été retiré.")
            self._save()
            return s

    def _get(self, sid: str) -> Script:
        s = self._scripts.get(sid)
        if s is None:
            raise AtelierServiceError("unknown_script")
        return s

    def _set_state(self, sid: str, state: str, frm: tuple[str, ...]) -> Script:
        with self._lock:
            s = self._get(sid)
            if s.state not in frm:
                raise AtelierServiceError("bad_state")
            s.state = state
            self._save()
            return s

    # ── réparation ──
    def repair(self, sid: str, manifest_raw: Any, files_raw: Any, *, trial_ok: bool) -> dict[str, Any]:
        """Un correctif arrive d'un essai en atelier (`trial_ok` : le passage d'essai est VERT). Droits constants : installé
        sans carte (versions et empreintes journalisées, retour arrière possible) ; droits changés : en attente d'une carte."""
        if not trial_ok:
            raise AtelierServiceError("trial_not_green", "pas de réparation sans essai vert en atelier")
        d = self.propose(manifest_raw, files_raw, script_id=sid)
        with self._lock:
            d.tried_ok = True
        return self.apply_repair(d.draft_id)

    def _approve_repair(self, d: Draft, approved_digest: str) -> Script:
        """La carte d'une réparation à droits changés (la carte ordinaire `atelier_install`) : l'accord porte sur la nouvelle
        empreinte ; la version approuvée continuait de tourner en attendant."""
        s = self._get(d.script_id or "")
        if not s.pending or s.pending.get("draft_id") != d.draft_id or s.pending.get("digest") != approved_digest \
                or approved_digest != d.digest:
            raise AtelierServiceError("digest_mismatch", "l'accord ne porte pas sur ce code et ces droits")
        if not d.tried_ok:
            raise AtelierServiceError("not_tried", "pas de réparation sans un essai réussi")
        version = s.version + 1
        self._write_code(s, version, d.files)
        s.manifest, s.version, s.code_sha, s.approved_digest = d.manifest, version, d.code_sha, d.digest
        s.history.append({"version": version, "code_sha": d.code_sha, "at": self.clock(), "kind": "approved"})
        s.pending, s.state, s.fails = None, "active", 0
        s.next_run_at = self._next(s)
        self._drafts.pop(d.draft_id, None)
        self._save()
        return s

    def apply_repair(self, draft_id: str) -> dict[str, Any]:
        """Un brouillon de RÉPARATION (`propose(..., script_id=)`) dont l'essai est vert : droits constants → installé sans
        carte (essai vert, notification, journal des deux empreintes, retour arrière) ; droits changés → en attente de la carte
        ordinaire `atelier_install` (le script continue avec la version approuvée)."""
        with self._lock:
            d = self._drafts.get(draft_id)
            if d is None or d.script_id is None:
                raise AtelierServiceError("unknown_draft")
            if not d.tried_ok:
                raise AtelierServiceError("trial_not_green", "pas de réparation sans essai vert en atelier")
            s = self._get(d.script_id)
            if s.state == "removed" or not (s.state == "broken" or s.fails >= 1):
                # un script SAIN n'est jamais « réparé » : sinon l'outil serait un canal permanent de changement de code
                raise AtelierServiceError("bad_state", "seul un script en panne se répare")
            changed = S.needs_new_card(s.manifest, d.manifest)
            if changed:
                s.pending = {"draft_id": d.draft_id, "rights": changed, "digest": d.digest}
                self._save()
                return {"result": "needs_card", "rights": changed, "draft_id": d.draft_id, "digest": d.digest}
            version = s.version + 1
            self._write_code(s, version, d.files)
            old = s.code_sha
            s.version, s.code_sha = version, d.code_sha
            s.history.append({"version": version, "code_sha": d.code_sha, "at": self.clock(), "kind": "repair",
                              "from_sha": old, "approved_sha": s.history[0]["code_sha"] if s.history else old})
            s.state, s.fails, s.pending = "active", 0, None
            s.next_run_at = self._next(s)
            self._drafts.pop(d.draft_id, None)
            self._notify(s, "repaired", "Le script a été réparé (version %d)." % version)
            self._save()
            return {"result": "repaired", "version": version, "approved_digest": s.approved_digest,
                    "current_code_sha": s.code_sha}

    def rollback(self, sid: str) -> Script:
        """Retour à la version précédente (le bouton de la personne) : le code d'avant, ses droits d'avant restent ceux
        approuvés ; la version courante reste au journal."""
        with self._lock:
            s = self._get(sid)
            if s.version <= 1:
                raise AtelierServiceError("no_previous")
            prev = max(h["version"] for h in s.history if h["version"] < s.version)
            entry = next(h for h in s.history if h["version"] == prev)
            s.history.append({"version": prev, "code_sha": entry["code_sha"], "at": self.clock(), "kind": "rollback",
                              "from_sha": s.code_sha})
            s.version, s.code_sha = prev, entry["code_sha"]
            s.state, s.fails = "active", 0
            s.next_run_at = self._next(s)
            self._save()
            return s

    # ── vues ──
    def view(self, sid: str) -> dict[str, Any]:
        s = self._get(sid)
        return {"id": s.id, "name": s.manifest.name, "purpose": s.manifest.purpose, "state": s.state,
                "version": s.version, "code_sha": s.code_sha, "approved_digest": s.approved_digest,
                "next_run_at": _iso(s.next_run_at), "last_value": s.last_value, "last_ok_at": _iso(s.last_ok_at),
                "fails": s.fails, "schedule": dict(s.manifest.schedule), "domains": list(s.manifest.domains),
                "notify": dict(s.manifest.notify), "journal": [dict(j, at=_iso(j["at"])) for j in s.journal[-20:]],
                "pending": s.pending}

    def code_of(self, sid: str) -> dict[str, Any]:
        """Le code APPROUVÉ en cours (lecture seule), pour « voir le code » ; les fichiers sont ceux dont l'empreinte est au dossier."""
        s = self._get(sid)
        root = self.code_dir(s)
        files = {str(p.relative_to(root)): p.read_text(encoding="utf-8") for p in sorted(root.rglob("*")) if p.is_file()}
        return {"script_id": s.id, "version": s.version, "code_sha": s.code_sha, "files": files}

    def list(self) -> list[dict[str, Any]]:
        return [self.view(sid) for sid, s in self._scripts.items() if s.state != "removed"]


__all__ = ["AtelierService", "AtelierServiceError", "BROKEN_AFTER", "Draft", "Script"]
