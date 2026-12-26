"""Écriture EN DIRECT du script de l'Atelier : le code que le modèle écrit s'affiche (`task.code`) pendant qu'il le génère.

Source : les morceaux bruts des arguments d'`atelier_propose` / `atelier_repair` (`core/live_input.py`, `PartialFiles`), déjà
caviardés par le noyau avec retenue (un secret coupé entre deux morceaux n'apparaît jamais). Ici : (1) un TAMPON PAR LIGNE : rien n'est
publié avant sa fin de ligne ; (2) ce qui est montré est ÉTIQUETÉ « en cours d'écriture, pas encore vérifié » ; (3) la tentative ne devient
le brouillon qu'après validation : si le valideur refuse, ou si l'écriture s'interrompt (limite de sortie, flux coupé, arrêt), l'événement
final le dit. Aucune exception ne sort : un direct en panne ne casse jamais le tour."""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from typing import Any

from nokker.atelier import code as C
from nokker.atelier import texts as T

logger = logging.getLogger("nokker.atelier.live")
LINE_MAX = 4096   # une ligne sans fin de ligne plus longue (code minifié, longue chaîne) n'est pas montrée en morceaux


def mask_text(text: str) -> str:
    """Toute ligne de plus de `LINE_MAX` caractères remplacée par `T.LONG_LINE_SHOWN`, comme dans le flux (déterministe)."""
    lines = text.split("\n")
    last = lines.pop()
    out = [T.LONG_LINE_SHOWN if len(x) > LINE_MAX else x + "\n" for x in lines]
    if last:
        out.append(T.LONG_LINE_SHOWN if len(last) > LINE_MAX else last)
    return "".join(out)


@dataclass
class LiveWrite:
    call_id: str
    thread_id: str
    task_id: str
    attempt: int
    step_id: str | None
    buf: str = ""
    ended: bool = False       # les arguments sont complets (ou coupés) : plus de morceau
    closed: bool = False
    stopped: bool = False     # la personne a arrêté la tâche : rien ne s'affiche plus
    sent: str = field(default="", repr=False)
    skipping: bool = False    # on saute la fin de la ligne longue jusqu'au prochain saut de ligne


class AtelierLive:
    """Un par service : l'état des écritures en cours, par fil."""

    def __init__(self, svc: Any) -> None:
        self.svc = svc
        self._by_thread: dict[str, LiveWrite] = {}
        self._lock = threading.RLock()

    # ── entrée : événements du direct du noyau ──
    def on_event(self, thread_id: str, sender: str, turn_index: int, data: dict[str, Any]) -> None:
        try:
            self._on_event(thread_id, sender, turn_index, data)
        except Exception:  # noqa: BLE001 — jamais une exception dans le tour du modèle
            logger.exception("écriture en direct de l'Atelier en échec")

    def _on_event(self, thread_id: str, sender: str, turn_index: int, d: dict[str, Any]) -> None:
        flow = self.svc.flow
        call_id = str(d.get("call_id") or "")
        with self._lock:
            lw = self._by_thread.get(thread_id)
            if lw is not None and lw.call_id != call_id and not lw.closed:
                self._close(lw, "interrupted", T.NOTE_INTERRUPTED, T.PERSON_TEXTS_EN["NOTE_INTERRUPTED"])  # un autre appel prend la place : l'ancien ne finira pas
                lw = None
            if lw is None or lw.call_id != call_id:
                if d.get("end") or d.get("discarded"):
                    return
                if flow is None:
                    return
                sid = flow.begin_step(thread_id, sender, "atelier.write", T.WRITING_STEP, source="atelier", title="Nouveau script",
                                      turn=turn_index, detail_en=T.PERSON_TEXTS_EN["WRITING_STEP"])
                f = flow.current(thread_id)
                if sid is None or f is None:  # tâche arrêtée par la personne dans ce tour : rien n'est montré
                    lw = LiveWrite(call_id, thread_id, "", 0, None, stopped=True)
                else:
                    lw = LiveWrite(call_id, thread_id, f.task_id, self.svc.code.open_live(f.task_id, thread_id), sid)
                self._by_thread[thread_id] = lw
            if lw.stopped or lw.closed:
                return
            text = str(d.get("text") or "")
            if text and lw.skipping:  # fin de la ligne longue déjà masquée : on saute jusqu'à son saut de ligne (compris)
                nl = text.find("\n")
                text = text[nl + 1:] if nl != -1 else ""
                if nl != -1:
                    lw.skipping = False
            if text:
                lw.buf += text
                out = []
                while (nl := lw.buf.find("\n")) != -1:  # LIGNES COMPLÈTES seulement ; une ligne trop longue est masquée
                    line, lw.buf = lw.buf[:nl], lw.buf[nl + 1:]
                    out.append(T.LONG_LINE_SHOWN if len(line) > LINE_MAX else line + "\n")
                if len(lw.buf) > LINE_MAX:  # ligne trop longue en cours : masquée, jamais publiée en morceaux sans fin de ligne
                    lw.buf, lw.skipping = "", True
                    out.append(T.LONG_LINE_SHOWN)
                if out:
                    self._send(lw, "".join(out))
            if d.get("end"):
                lw.ended = True
                if lw.buf and len(lw.buf) <= LINE_MAX:
                    self._send(lw, lw.buf)  # fin des arguments : la dernière ligne est complète, elle sort
                    lw.buf = ""
                if d.get("interrupted"):
                    self._close(lw, "interrupted", T.NOTE_INTERRUPTED, T.PERSON_TEXTS_EN["NOTE_INTERRUPTED"])
            elif d.get("truncated") or d.get("discarded"):
                self._close(lw, "interrupted", T.NOTE_INTERRUPTED, T.PERSON_TEXTS_EN["NOTE_INTERRUPTED"])

    def _send(self, lw: LiveWrite, text: str) -> None:
        lw.sent += text
        self.svc.code.live_text(lw.task_id, lw.thread_id, lw.attempt, text, T.LIVE_NOTE, T.PERSON_TEXTS_EN["LIVE_NOTE"])

    def _close(self, lw: LiveWrite, status: str, note: str, note_en: str = "", draft_id: str = "") -> None:
        if lw.closed:
            return
        lw.closed = True
        if lw.stopped:
            return
        self.svc.code.close_live(lw.task_id, lw.thread_id, lw.attempt, status, note, note_en, draft_id)
        flow = self.svc.flow
        if flow is not None and lw.step_id is not None:
            flow.end_step(lw.thread_id, lw.step_id, "done" if status == "accepted" else "failed")

    # ── sortie : l'outil s'exécute (ou refuse) ──
    def take(self, thread_id: str) -> LiveWrite | None:
        """L'écriture en direct de ce fil, si ses arguments sont complets et qu'elle n'est pas close (sinon None : on retombe sur
        la publication au brouillon validé)."""
        with self._lock:
            lw = self._by_thread.get(thread_id)
            return lw if lw is not None and lw.ended and not lw.closed and not lw.stopped else None

    def verified(self, lw: LiveWrite, draft_id: str, files: dict[str, str]) -> bool:
        """Le valideur a accepté : la tentative devient le brouillon SI ce qui a été montré est bien ce brouillon (mêmes fichiers,
        même caviardage) ; sinon elle est close « interrompue » et l'appelant publie le brouillon complet comme une nouvelle tentative."""
        with self._lock:
            shown = self.svc.code.live_text_of(lw.task_id, lw.attempt)
            expect = C.render(files)
            scrub = self.svc.code.scrub
            if scrub is not None:
                expect = scrub(expect)
            expect = mask_text(expect)  # le MÊME masquage que dans le flux : la comparaison reste exacte
            same = sorted(b.strip() for b in shown.split("# ── ") if b.strip()) == sorted(b.strip() for b in expect.split("# ── ") if b.strip())
            if not same:
                self._close(lw, "interrupted", T.NOTE_INTERRUPTED, T.PERSON_TEXTS_EN["NOTE_INTERRUPTED"])
                return False
            self._close(lw, "accepted", T.NOTE_VERIFIED, T.PERSON_TEXTS_EN["NOTE_VERIFIED"], draft_id)
            return True

    def refused(self, thread_id: str, why: str) -> None:
        """Le valideur (ou l'outil) a refusé : la bulle le dit, le code montré n'est PAS un brouillon."""
        with self._lock:
            lw = self._by_thread.get(thread_id)
            if lw is not None and not lw.closed:
                self._close(lw, "refused", T.NOTE_REFUSED.format(why=why[:200]), T.PERSON_TEXTS_EN["NOTE_REFUSED"].format(why=why[:200]))


__all__ = ["AtelierLive", "LiveWrite"]
