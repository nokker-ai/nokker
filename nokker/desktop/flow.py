"""Flux « ce que fait Nokker » (docs/DESKTOP-DIRECT.md §2) : UNE bulle `task` par tâche, mise à jour en direct.

La bulle sert au Bureau (`source: "desktop"`) et, plus tard, aux essais de l'Atelier (`source: "atelier"`) : même liste
d'étapes `{id, label, state}`. Elle est RÉ-ÉMISE à chaque changement (même id de bulle, `revision` croissante) : un
client qui rate un événement relit la bulle et retombe sur l'état courant. Aucun texte lu à l'écran n'y entre sans
borne (`inline`), les valeurs tapées sont masquées par le `scrub` du noyau avant d'arriver ici.

Arrête et Guide :
  - `stop(thread)` : plus aucune étape ne s'ouvre pour cette tâche, la bulle passe à `stopped` ; l'appelant annule en
    plus le tour (`cancelTurn`) et la file du nœud (`DesktopService.cancel_thread`) ;
  - `guide(thread, text)` : une consigne de la personne (500 caractères au plus), prise au PROCHAIN pas, jamais au
    milieu d'une action. `take_guide(thread)` la rend UNE fois ; le noyau l'ajoute au tour comme MESSAGE `user`
    (`Kernel.guide_source`), jamais dans un résultat d'outil (qui porte aussi du texte lu à l'écran)."""
from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from nokker.qa.untrusted import inline

SOURCES = ("desktop", "atelier")
STEP_STATES = ("planned", "running", "done", "refused", "self", "failed", "stopped")
STATUSES = ("running", "waiting", "done", "stopped", "failed")
MAX_STEPS = 50          # au-delà, les plus anciennes sont repliées (`folded` compte celles qui ne sont plus montrées)
GUIDE_MAX = 500
GUIDE_QUEUE = 3         # consignes en attente par tâche : au-delà, 429 (la personne attend le prochain pas)
IDLE_END_S = 600.0      # une tâche sans étape depuis 10 min est close (une nouvelle étape en ouvre une autre)

# Libellés de l'opération, pour la PERSONNE (français ; l'anglais vient de la couche de langue de l'interface).
LABELS = {
    "desktop.status": "Vérifier le bureau", "desktop.list_windows": "Lister les fenêtres",
    "desktop.snapshot": "Lire la fenêtre", "desktop.find": "Chercher dans la fenêtre",
    "desktop.get": "Lire une valeur", "desktop.wait": "Attendre un événement", "desktop.launch": "Ouvrir",
    "desktop.focus": "Passer au premier plan", "atelier.try": "Essayer le script", "atelier.write": "Écrire le script", "desktop.click": "Cliquer", "desktop.type": "Taper",
    "desktop.set_value": "Remplir", "desktop.select": "Choisir", "desktop.check": "Cocher", "desktop.press": "Appuyer sur une touche", "desktop.do": "Enchaîner des actions",
}
# Libellés ANGLAIS des étapes (le client choisit selon la langue de l'interface ; repli sur `label`). Même clés que `LABELS`.
LABELS_EN = {
    "desktop.status": "Check the desktop", "desktop.list_windows": "List the windows",
    "desktop.snapshot": "Read the window", "desktop.find": "Search the window",
    "desktop.get": "Read a value", "desktop.wait": "Wait for an event", "desktop.launch": "Open",
    "desktop.focus": "Bring to front", "atelier.try": "Try the script", "atelier.write": "Write the script", "desktop.click": "Click",
    "desktop.type": "Type", "desktop.set_value": "Fill in", "desktop.select": "Choose", "desktop.check": "Tick",
    "desktop.press": "Press a key", "desktop.do": "Chain actions",
}
DEFAULT_TITLES = {"desktop": ("Pilotage du bureau", "Controlling the desktop"), "atelier": ("Atelier", "Workshop")}
OUTCOME_STATE = {"done": "done", "failed": "failed", "expired": "failed", "cancelled": "stopped", "stop": "stopped",
                 "refused": "refused"}


@dataclass
class Flow:
    task_id: str
    thread_id: str
    source: str
    title: str
    status: str = "running"
    app: str = ""          # appli courante de la tâche (titre de la bulle côté client)
    notice_en: str = ""    # même ligne en anglais (facultative)
    title_en: str = ""     # titre anglais : seulement pour un titre par défaut (un titre venu du script reste tel quel)
    notice: str = ""       # ligne du noyau en tête de la bulle (ex. domaine ajouté par Nokker dans un essai de l'Atelier)
    steps: list[dict[str, Any]] = field(default_factory=list)
    folded: int = 0
    revision: int = 0
    bubble_id: str | None = None
    sender: str = ""
    last_at: float = 0.0
    n: int = 0
    turn: int = 0   # tour du modèle qui a posé la dernière étape : un Arrête ne vaut que pour CE tour
    guides: list[str] = field(default_factory=list)
    guides_dropped: list[str] = field(default_factory=list)  # consignes que la tâche n'a pas pu prendre : rendues à la personne

    def state(self) -> dict[str, Any]:
        st = {"task_id": self.task_id, "source": self.source, "title": self.title, "status": self.status,
              "app": self.app, "notice": self.notice, "steps": [dict(s) for s in self.steps], "folded": self.folded, "revision": self.revision}
        if self.title_en:
            st["title_en"] = self.title_en
        if self.notice_en:
            st["notice_en"] = self.notice_en
        if self.guides_dropped:  # absent quand il n'y en a pas : l'état reste identique à l'octet
            st["guides_dropped"] = list(self.guides_dropped)
        return st


@dataclass
class TaskFlow:
    """Un flux actif par fil. `open_bubble(flow) -> id` crée la bulle ; `update_bubble(id, state, close)` la ré-émet."""

    open_bubble: Callable[[Flow], str | None] | None = None
    update_bubble: Callable[[str, dict[str, Any], bool], None] | None = None
    clock: Callable[[], float] = time.time
    _flows: dict[str, Flow] = field(default_factory=dict, init=False)
    _lock: threading.RLock = field(default_factory=threading.RLock, init=False)
    _seq: int = field(default=0, init=False)

    # ── étapes ──
    def begin_step(self, thread_id: str, sender: str, op: str, detail: str = "", *, source: str = "desktop",
                   title: str = "", turn: int = 0, app: str = "", notice: str = "", detail_en: str = "",
                   notice_en: str = "") -> str | None:
        """Ouvre une étape « en cours » et rend son id ; None si la tâche a été arrêtée par la personne (dans CE tour :
        un nouveau message de la personne, donc un autre tour, rouvre la possibilité d'agir)."""
        if source not in SOURCES:
            raise ValueError(f"source inconnue : {source}")
        with self._lock:
            f = self._flows.get(thread_id)
            now = self.clock()
            if f is not None and (f.status in ("done", "failed") or (f.status != "stopped" and
                                                                      now - f.last_at > IDLE_END_S)):
                if f.guides:  # la tâche expire avec des consignes en attente : rendues, pas perdues
                    self._drop_guides(f)
                    self._emit(f, close=True)
                f = None
            if f is not None and f.status == "stopped":
                if f.turn == turn:
                    return None
                f = None
            if f is None:
                self._seq += 1
                default_fr, default_en = DEFAULT_TITLES[source]
                f = Flow(task_id=f"tk_{thread_id[-6:]}_{int(now)}_{self._seq}", thread_id=thread_id, source=source,
                         title=inline(title, 80) or default_fr, title_en="" if title else default_en, sender=sender)
                self._flows[thread_id] = f
            f.n += 1
            f.turn = turn
            if app:
                f.app = inline(app, 60)
            if notice:
                f.notice = inline(notice, 300)
                f.notice_en = inline(notice_en, 300) if notice_en else ""
            sid = f"s{f.n}"
            label = LABELS.get(op, inline(op, 40))
            if detail:
                label = f"{label} : {inline(detail, 120)}"
            # `op` = code stable (le client traduit), `detail` = paramètre brut NON FIABLE (texte, jamais HTML) ;
            # `label` reste le repli français quand le client ne connaît pas l'op.
            step = {"id": sid, "op": op, "detail": inline(detail, 120), "label": label, "state": "running"}
            # `label_en` est ADDITIF : absent quand rien n'a de version anglaise (op inconnue, ou détail de l'Atelier écrit en français
            # sans `detail_en`) ; le client retombe alors sur `label`, sans rien inventer. Le détail du Bureau est une donnée brute
            # (nom d'appli, élément lu à l'écran), identique dans les deux langues.
            if op in LABELS_EN and (detail_en or not detail or op.startswith("desktop.")):
                en = LABELS_EN[op]
                step["label_en"] = f"{en} : {inline(detail_en or detail, 120)}" if (detail_en or detail) else en
            f.steps.append(step)
            if len(f.steps) > MAX_STEPS:
                drop = len(f.steps) - MAX_STEPS
                f.folded += drop
                del f.steps[:drop]
            f.status, f.last_at = "running", now
            self._emit(f)
            return sid

    def end_step(self, thread_id: str, step_id: str | None, outcome: str) -> None:
        """`outcome` : done | failed | expired | cancelled | stop | refused | self."""
        if step_id is None:
            return
        state = "self" if outcome == "self" else OUTCOME_STATE.get(outcome, "failed")
        with self._lock:
            f = self._flows.get(thread_id)
            if f is None:
                return
            for s in f.steps:
                if s["id"] == step_id and s["state"] in ("running", "planned"):
                    s["state"] = state
            f.last_at = self.clock()  # la tâche reste « en cours » : la fin vient de `finish` ou de l'inactivité
            self._emit(f)

    def waiting(self, thread_id: str, on: bool) -> None:
        """« waiting » : la tâche attend la personne (un pas à valider, une carte)."""
        with self._lock:
            f = self._flows.get(thread_id)
            if f is not None and f.status in ("running", "waiting"):
                f.status = "waiting" if on else "running"
                self._emit(f)

    def finish(self, thread_id: str, status: str = "done") -> None:
        if status not in STATUSES:
            raise ValueError(f"état inconnu : {status}")
        with self._lock:
            f = self._flows.get(thread_id)
            if f is None or f.status == "stopped":
                return
            f.status = status
            self._drop_guides(f)
            for s in f.steps:
                if s["state"] in ("running", "planned"):
                    s["state"] = "done" if status == "done" else "stopped"
            self._emit(f, close=True)

    # ── Arrête et Guide ──
    def stop(self, thread_id: str) -> bool:
        """Arrête la tâche du fil : étapes en cours ou prévues → « stopped », plus rien ne s'ouvre. Vrai s'il y avait
        une tâche active."""
        with self._lock:
            f = self._flows.get(thread_id)
            if f is None or f.status in ("done", "failed", "stopped"):
                return False
            f.status = "stopped"
            self._drop_guides(f)
            for s in f.steps:
                if s["state"] in ("running", "planned"):
                    s["state"] = "stopped"
            self._emit(f, close=True)
            return True

    @staticmethod
    def _drop_guides(f: Flow) -> None:
        """Les consignes en attente ne partent JAMAIS en silence : elles sont rendues à la personne (`guides_dropped`) pour qu'elle
        les renvoie comme message si elle le veut. Pas de rejeu automatique : il relancerait une action qu'on n'a pas demandée."""
        if f.guides:
            f.guides_dropped.extend(f.guides)
            del f.guides[:]

    def turn_ended(self, thread_id: str) -> None:
        """Fin du tour du modèle : une consigne arrivée trop tard pour être prise est rendue à la personne (la bulle l'affiche)."""
        with self._lock:
            f = self._flows.get(thread_id)
            if f is None or not f.guides:
                return
            self._drop_guides(f)
            self._emit(f)

    def resume(self, thread_id: str) -> None:
        """Un NOUVEAU message de la personne rouvre la possibilité d'agir (après un Arrête) : la tâche arrêtée est
        oubliée, la suivante aura sa propre bulle."""
        with self._lock:
            f = self._flows.get(thread_id)
            if f is not None and f.status == "stopped":
                del self._flows[thread_id]

    def guide(self, thread_id: str, text: object) -> str:
        """Mémorise une consigne (≤ 500 caractères, une ligne, guillemets français remplacés par des guillemets simples :
        la personne ne peut pas refermer la citation du texte-cadre). Rend `ok`, `empty` (texte vide), `no_task` (rien en
        cours) ou `full` (3 consignes déjà en attente : la personne attend le prochain pas)."""
        t = inline(str(text or "").strip(), GUIDE_MAX).replace("«", "'").replace("»", "'").strip()
        if not t:
            return "empty"
        with self._lock:
            f = self._flows.get(thread_id)
            if f is None or f.status in ("done", "failed", "stopped"):
                return "no_task"
            if len(f.guides) >= GUIDE_QUEUE:
                return "full"
            f.guides.append(t)
            return "ok"

    def take_guide(self, thread_id: str) -> list[str]:
        with self._lock:
            f = self._flows.get(thread_id)
            if f is None or not f.guides:
                return []
            out, f.guides = f.guides, []
            return out

    def stopped(self, thread_id: str, turn: int = 0) -> bool:
        with self._lock:
            f = self._flows.get(thread_id)
            return f is not None and f.status == "stopped" and f.turn == turn

    def current(self, thread_id: str) -> Flow | None:
        return self._flows.get(thread_id)

    # ── émission ──
    def _emit(self, f: Flow, close: bool = False) -> None:
        f.revision += 1
        state = f.state()
        try:
            if f.bubble_id is None:
                if self.open_bubble is not None:
                    f.bubble_id = self.open_bubble(f)
                if close and f.bubble_id and self.update_bubble is not None:
                    self.update_bubble(f.bubble_id, state, True)
            elif self.update_bubble is not None:
                self.update_bubble(f.bubble_id, state, close)
        except Exception:  # noqa: BLE001 — l'affichage ne doit jamais casser l'action
            import logging

            logging.getLogger("nokker.desktop.flow").exception("bureau : bulle du flux %s non émise", f.task_id)


__all__ = ["Flow", "GUIDE_MAX", "LABELS", "LABELS_EN", "MAX_STEPS", "SOURCES", "STATUSES", "STEP_STATES", "TaskFlow"]
