"""« Premiers pas » (docs/GUIDE.md §10) : la liste d'étapes est CALCULÉE à chaque appel sur l'état réel du compte (jamais
déclarative, sauf `install_app` que seule la personne peut dire), et le fil permanent où Nina les fait avancer.

Le service n'écrit aucune phrase : des codes (`id`, `status`, `feature`, `screen`, `action`), le client traduit. Les marques
(« confirmé », « passé », « app vue en mode installé ») sont des compteurs par code dans `nokker_guide_usage` (RLS, effacés
avec le compte) : aucune table nouvelle."""
from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from nokker.first_steps import texts as T
from nokker.threads.types import FIRST_STEPS_KIND

logger = logging.getLogger("nokker.first_steps")

DONE, TODO, TO_CONFIRM, SKIPPED, NOT_FOR_YOU = "done", "todo", "to_confirm", "skipped", "not_for_you"
STEPS = ("install_app", "telegram", "strong_device", "mail", "calendar", "household", "first_question")
# Fonction du catalogue du Guide que chaque étape présente (catalogue unique, pas de seconde liste) ; None : aucune.
FEATURE = {"install_app": None, "telegram": "telegram", "strong_device": "approvals", "mail": "connectors",
           "calendar": "connectors", "household": "household", "first_question": None}
SCREEN = {"install_app": None, "telegram": "account", "strong_device": "account", "mail": "connectors",
          "calendar": "connectors", "household": "household", "first_question": "chat"}
CONFIRMABLE = frozenset({"install_app"})
MARK_CONFIRM, MARK_SKIP, MARK_PWA = "steps.confirm.", "steps.skip.", "steps.pwa"
PWA_SURFACES = ("pwa", "standalone")


class StepError(Exception):
    def __init__(self, status: int, code: str) -> None:
        super().__init__(code)
        self.status, self.code = status, code


@dataclass
class Facts:
    """Ce que le compte a RÉELLEMENT fait (lu par le serveur : identités, appareils, connecteurs, foyer, fils)."""
    telegram: bool = False
    strong_device: bool = False
    mail_ok: bool = False  # boîte reliée ET testée (`last_ok_at`)
    calendar_ok: bool = False
    household_done: bool = False  # foyer créé + au moins une invitation envoyée (ou foyer déjà à plusieurs)
    household_member: bool = False  # fait par ADHÉSION (membre non payeur d'un foyer) : l'étape se lit « Rejoindre ton foyer »
    minor: bool = False
    plan: str | None = None  # `solo` | `famille` | `large` | None (inconnue)
    asked: bool = False  # au moins un tour réel hors du fil Premiers pas


def compute(facts: Facts, marks: dict[str, int], providers: list[str]) -> list[dict[str, Any]]:
    """Les étapes dans l'ordre FIXE du contrat. `done` l'emporte sur `skipped`."""
    def has(code: str) -> bool:
        return bool(marks.get(code))

    out: list[dict[str, Any]] = []
    for sid in STEPS:
        if sid == "install_app":
            done = has(MARK_CONFIRM + sid) or has(MARK_PWA)
        elif sid == "telegram":
            done = facts.telegram
        elif sid == "strong_device":
            done = facts.strong_device
        elif sid == "mail":
            done = facts.mail_ok
        elif sid == "calendar":
            done = facts.calendar_ok
        elif sid == "household":
            done = facts.household_done
        else:
            done = facts.asked
        if done:
            status = DONE
        elif sid == "household" and (facts.minor or facts.plan == "solo"):
            status = NOT_FOR_YOU
        elif has(MARK_SKIP + sid):
            status = SKIPPED
        elif sid == "install_app":
            status = TO_CONFIRM
        else:
            status = TODO
        step: dict[str, Any] = {"id": sid, "status": status}
        if FEATURE[sid]:
            step["feature"] = FEATURE[sid]
        if sid == "household" and status == DONE and facts.household_member:
            step["variant"] = "member"  # le client dit « Rejoindre ton foyer » et non « Créer ton foyer… »
        if SCREEN[sid]:
            step["screen"] = SCREEN[sid]
        if status in (TODO, TO_CONFIRM):
            # `choose_mail` / `choose_calendar` : le panneau déplie le CHOIX (Google, Outlook / Microsoft 365, autre boîte) ; le noyau ne présume
            # pas le fournisseur (qa 07.12). `telegram_link` : le bouton de lien Telegram.
            action = {"telegram": "telegram_link", "mail": "choose_mail", "calendar": "choose_calendar"}.get(sid)
            if action:
                step["action"] = action
        if sid in CONFIRMABLE and status != NOT_FOR_YOU:
            step["confirmable"] = True
        out.append(step)
    return out


@dataclass
class FirstStepsService:
    usage: Any  # `bump(code)`, `counts()` : MemoryUsage / PgUsage du Guide (même table, codes `steps.*`)
    facts_of: Callable[[str], Facts] = lambda sender: Facts()
    hub: Any = None  # BubbleHub : fils
    lang_of: Callable[[str], str | None] = lambda sender: None
    providers: Callable[[], list[str]] = lambda: []
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    # ── fil ──

    def thread_of(self, sender: str) -> Any:
        """Le fil « Premiers pas » du compte (None s'il n'existe pas encore)."""
        for t in self.hub.list_threads(sender):
            if (t.origin or {}).get("kind") == FIRST_STEPS_KIND and t.owner == sender:
                return t
        return None

    def ensure_thread(self, sender: str) -> Any:
        """Créé une seule fois par compte (idempotent, y compris sous deux appels simultanés), au premier appel."""
        t = self.thread_of(sender)
        if t is not None:
            return t
        with self._lock:
            t = self.thread_of(sender)
            if t is None:
                lang = self.lang_of(sender)
                t = self.hub.create_thread(T.TITLE.get(lang or "fr", T.TITLE["fr"]), sender, origin={"kind": FIRST_STEPS_KIND})
        return t

    def is_first_steps_thread(self, thread_id: str) -> bool:
        """Vrai pour le fil épinglé d'un compte (lu dans le magasin de fils, aucun cache)."""
        try:
            t = self.hub.threads.get(thread_id)
        except Exception:  # noqa: BLE001 — fil inconnu : un fil ordinaire
            return False
        return t is not None and (t.origin or {}).get("kind") == FIRST_STEPS_KIND

    # ── vue ──

    def steps(self, sender: str) -> list[dict[str, Any]]:
        return compute(self.facts_of(sender), self.usage.counts(), self.providers())

    def view(self, sender: str, *, surface: str = "") -> dict[str, Any]:
        if (surface or "").lower() in PWA_SURFACES and not self.usage.counts().get(MARK_PWA):
            self.usage.bump(MARK_PWA)  # le client tourne installé : l'étape est faite, sans que la personne ait à le dire
        t = self.ensure_thread(sender)
        steps = self.steps(sender)
        live = [s for s in steps if s["status"] not in (NOT_FOR_YOU, SKIPPED)]
        nxt = next((s["id"] for s in steps if s["status"] == TODO), None) or next(
            (s["id"] for s in steps if s["status"] == TO_CONFIRM), None)
        return {"thread_id": t.id, "steps": steps, "next": nxt,
                "done": sum(1 for s in live if s["status"] == DONE), "total": len(live)}

    def _step(self, sender: str, step_id: str) -> dict[str, Any]:
        if step_id not in STEPS:
            raise StepError(404, "unknown_step")
        return next(s for s in self.steps(sender) if s["id"] == step_id)

    def confirm(self, sender: str, step_id: str) -> dict[str, Any]:
        if step_id not in STEPS:
            raise StepError(404, "unknown_step")
        if step_id not in CONFIRMABLE:
            raise StepError(409, "verifiable")  # le noyau sait le vérifier : on ne le déclare pas
        if not self.usage.counts().get(MARK_CONFIRM + step_id):
            self.usage.bump(MARK_CONFIRM + step_id)
        return {"id": step_id, "status": DONE}

    def skip(self, sender: str, step_id: str) -> dict[str, Any]:
        step = self._step(sender, step_id)
        if step["status"] in (DONE, NOT_FOR_YOU):
            return {"id": step_id, "status": step["status"]}
        if not self.usage.counts().get(MARK_SKIP + step_id):
            self.usage.bump(MARK_SKIP + step_id)
        return {"id": step_id, "status": SKIPPED}

    # ── consigne ──

    def system_text(self, thread_id: str, lang: str | None) -> str:
        if not self.is_first_steps_thread(thread_id):
            return ""
        return T.CONSIGNE.get((lang or "fr")[:2], T.CONSIGNE["fr"])


__all__ = ["CONFIRMABLE", "DONE", "FEATURE", "Facts", "FirstStepsService", "NOT_FOR_YOU", "SCREEN", "SKIPPED", "STEPS", "StepError",
           "TODO", "TO_CONFIRM", "compute"]
