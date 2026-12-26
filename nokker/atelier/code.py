"""Code d'un script de l'Atelier montré EN DIRECT à la personne (événement `task.code`) et relisible après coupure.

Le client recolle par `seq`, borne l'affichage et ne l'interprète jamais (texte brut). Le noyau, lui : chaque morceau passe par
le nettoyage de secrets du noyau AVANT d'être publié, la taille par tâche est bornée, et seule la mémoire vive le garde (le code
installé vit déjà dans `GET …/scripts/{id}/code` et `GET …/drafts/{id}/code`)."""
from __future__ import annotations

import json
import os
import re
import threading
from collections import OrderedDict
from pathlib import Path
from collections.abc import Callable
from typing import Any

CHUNK_BYTES = 2048          # un morceau = quelques lignes entières (≤ 2 Kio) : le client voit le code arriver
MAX_TASK_BYTES = 200 * 1024  # au-delà, le texte est coupé et dit « tronqué » (le code intégral reste dans le brouillon)
MAX_TASKS = 20
MAX_SAVED = 200             # tâches dont la DERNIÈRE tentative reste sur disque (les plus récentes) : relecture après redémarrage
_TASK_ID = re.compile(r"^tk_[A-Za-z0-9_\-]{1,64}$")
TRUNCATED = "\n# … (code tronqué à l'affichage : voir le brouillon complet)\n"


def render(files: dict[str, str]) -> str:
    """Les fichiers du brouillon à la suite, chacun précédé de son nom (texte brut, jamais interprété)."""
    return "\n".join(f"# ── {name} ──\n{body if body.endswith(chr(10)) else body + chr(10)}" for name, body in sorted(files.items()))


def chunks(text: str, size: int = CHUNK_BYTES) -> list[str]:
    """Découpe sur des fins de ligne ; une ligne plus longue que `size` est coupée dure (pas de morceau énorme)."""
    out: list[str] = []
    cur = ""
    for line in text.splitlines(keepends=True):
        while len(line.encode()) > size:
            cut = line[: size // 4]  # 4 octets au plus par caractère : jamais au-delà de `size`
            line = line[len(cut):]
            if cur:
                out.append(cur)
                cur = ""
            out.append(cut)
        if len((cur + line).encode()) > size and cur:
            out.append(cur)
            cur = ""
        cur += line
    if cur:
        out.append(cur)
    return out


class CodeStream:
    """`emit(event_type, data, thread_id)` : publication hôte (membres du fil) posée par le serveur ; None = rien publié."""

    def __init__(self, emit: Callable[[str, dict[str, Any], str], None] | None = None,
                 scrub: Callable[[str], str] | None = None, save_dir: Path | None = None) -> None:
        self.emit = emit
        self.scrub = scrub
        self.save_dir = Path(save_dir) if save_dir is not None else None  # `…/atelier/tasks` : dernière tentative de chaque tâche
        self._tasks: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._lock = threading.RLock()

    def push(self, task_id: str, thread_id: str, draft_id: str, files: dict[str, str]) -> int:
        """Une nouvelle tentative : publie tout son code en morceaux, le dernier marqué `done`. Rend le numéro de tentative."""
        text = render(files)
        if self.scrub is not None:
            text = self.scrub(text)
        truncated = len(text.encode()) > MAX_TASK_BYTES
        if truncated:
            text = text.encode()[:MAX_TASK_BYTES].decode(errors="ignore") + TRUNCATED
        parts = chunks(text) or [""]
        with self._lock:
            t = self._tasks.get(task_id)
            if t is None:
                t = {"task_id": task_id, "thread_id": thread_id, "seq": 0, "attempts": []}
                self._tasks[task_id] = t
                while len(self._tasks) > MAX_TASKS:
                    self._tasks.popitem(last=False)
            self._tasks.move_to_end(task_id)
            attempt = len(t["attempts"]) + 1
            rec = {"attempt": attempt, "draft_id": draft_id, "text": "", "done": False}
            t["attempts"].append(rec)
            events = []
            for i, part in enumerate(parts):
                t["seq"] += 1
                rec["text"] += part
                done = i == len(parts) - 1
                rec["done"] = done
                events.append({"task_id": task_id, "attempt": attempt, "draft_id": draft_id, "seq": t["seq"], "text": part,
                               **({"done": True} if done else {})})
        self._publish(thread_id, events)
        with self._lock:
            rec["status"] = "accepted" if rec["done"] else rec.get("status", "")
        self._save(task_id)
        return attempt

    # ── écriture EN DIRECT (pendant que le modèle génère) ──
    def _event(self, task_id: str, thread_id: str, rec: dict[str, Any], seq: int, text: str, **extra: Any) -> dict[str, Any]:
        return {"task_id": task_id, "attempt": rec["attempt"], "draft_id": rec.get("draft_id", ""), "seq": seq, "text": text, **extra}

    def open_live(self, task_id: str, thread_id: str) -> int:
        """Une tentative qui s'écrit : rien n'est publié avant le premier morceau ; `live` = pas encore vérifiée."""
        with self._lock:
            t = self._tasks.get(task_id)
            if t is None:
                t = {"task_id": task_id, "thread_id": thread_id, "seq": 0, "attempts": []}
                self._tasks[task_id] = t
                while len(self._tasks) > MAX_TASKS:
                    self._tasks.popitem(last=False)
            self._tasks.move_to_end(task_id)
            attempt = len(t["attempts"]) + 1
            t["attempts"].append({"attempt": attempt, "draft_id": "", "text": "", "done": False, "live": True, "status": "writing"})
            return attempt

    def live_text(self, task_id: str, thread_id: str, attempt: int, text: str, note: str, note_en: str = "") -> None:
        """Un morceau (lignes COMPLÈTES seulement : l'appelant tamponne) ; déjà caviardé par le direct du noyau ; borné."""
        if not text:
            return
        with self._lock:
            t = self._tasks.get(task_id)
            rec = t["attempts"][attempt - 1] if t and 0 < attempt <= len(t["attempts"]) else None
            if rec is None or rec.get("done"):
                return
            room = MAX_TASK_BYTES - len(rec["text"].encode())
            if room <= 0:
                return
            if len(text.encode()) > room:
                text = text.encode()[:room].decode(errors="ignore") + TRUNCATED
            events = []
            for part in chunks(text) or [""]:
                t["seq"] += 1
                rec["text"] += part
                events.append(self._event(task_id, thread_id, rec, t["seq"], part, live=True, note=note,
                                          **({"note_en": note_en} if note_en else {})))
        self._publish(thread_id, events)

    def close_live(self, task_id: str, thread_id: str, attempt: int, status: str, note: str, note_en: str = "",
                   draft_id: str = "") -> None:
        """Fin d'une tentative : `accepted` (le valideur a accepté ce brouillon), `refused` ou `interrupted`. Dit pourquoi."""
        with self._lock:
            t = self._tasks.get(task_id)
            rec = t["attempts"][attempt - 1] if t and 0 < attempt <= len(t["attempts"]) else None
            if rec is None or rec.get("done"):
                return
            t["seq"] += 1
            rec.update({"done": True, "live": False, "status": status, "draft_id": draft_id})
            ev = self._event(task_id, thread_id, rec, t["seq"], "", done=True, status=status, note=note,
                             **({"note_en": note_en} if note_en else {}))
        self._publish(thread_id, [ev])
        self._save(task_id)

    def live_text_of(self, task_id: str, attempt: int) -> str:
        with self._lock:
            t = self._tasks.get(task_id)
            return t["attempts"][attempt - 1]["text"] if t and 0 < attempt <= len(t["attempts"]) else ""

    def _publish(self, thread_id: str, events: list[dict[str, Any]]) -> None:
        if self.emit is None:
            return
        for ev in events:
            try:
                self.emit("task.code", ev, thread_id)
            except Exception:  # noqa: BLE001 — l'affichage ne casse jamais l'écriture du script
                import logging

                logging.getLogger("nokker.atelier.code").exception("task.code non publié")

    # ── disque : la DERNIÈRE tentative de chaque tâche (déjà caviardée), pour qu'un redémarrage ne la perde pas ──
    def _path(self, task_id: str) -> Path | None:
        return self.save_dir / f"{task_id}.json" if self.save_dir is not None and _TASK_ID.match(task_id) else None

    def _save(self, task_id: str) -> None:
        p = self._path(task_id)
        if p is None:
            return
        try:
            with self._lock:
                t = self._tasks.get(task_id)
                if t is None or not t["attempts"]:
                    return
                last = dict(t["attempts"][-1])
                data = {"task_id": task_id, "thread_id": t["thread_id"], "seq": t["seq"], "saved": True,
                        "attempts": [last]}
            self.save_dir.mkdir(parents=True, exist_ok=True, mode=0o700)  # type: ignore[union-attr]
            tmp = p.with_suffix(".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            os.replace(tmp, p)
            old = sorted(self.save_dir.glob("tk_*.json"), key=lambda x: x.stat().st_mtime)[:-MAX_SAVED]  # type: ignore[union-attr]
            for x in old:
                x.unlink(missing_ok=True)
        except OSError:
            import logging

            logging.getLogger("nokker.atelier.code").warning("code de la tâche %s non gardé sur disque", task_id)

    def snapshot(self, task_id: str) -> dict[str, Any] | None:
        with self._lock:
            t = self._tasks.get(task_id)
            if t is not None:
                return {"task_id": task_id, "seq": t["seq"], "attempts": [dict(a) for a in t["attempts"]]}
        p = self._path(task_id)
        if p is None or not p.is_file():
            return None
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict) or data.get("task_id") != task_id:
            return None
        return {"task_id": task_id, "seq": int(data.get("seq") or 0), "saved": True,  # `saved` : seule la dernière tentative est gardée
                "attempts": [a for a in data.get("attempts") or [] if isinstance(a, dict)][-1:]}


__all__ = ["CodeStream", "chunks", "render"]
