"""Notifications de la récupération différée d'un appareil fort (docs/APPROVALS.md §3.1ter, chemin B) : e-mail (front1,
gabarit à geler par onboarding), Telegram relié, événement `device.recovery` pour les appareils connectés. Un canal en
panne ne bloque pas les autres. Le jeton d'annulation part dans le SEUL e-mail (lien à usage unique : il annule, il
n'ouvre aucune session) ; Telegram et l'événement renvoient vers l'app."""
from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

logger = logging.getLogger("nokker.approvals.notice")

TEXTS = {
    "recovery_opened": (
        "Un nouvel appareil (« {device} », code {code}) demande à pouvoir approuver les actions sensibles de ton compte. "
        "Sans action de ta part, il le pourra le {when}. Ce n'est pas toi ? Annule dans l'app (Mon compte → Appareils).",
        "A new device (“{device}”, code {code}) asks to be able to approve your account's sensitive actions. Unless you act, "
        "it will be able to on {when}. Not you? Cancel it in the app (My account → Devices)."),
    "cosigned": (
        "Un nouvel appareil (« {device} ») a été ajouté à ton compte depuis « {approver} ». Ce n'est pas toi ? Retire-le dans l'app "
        "(Mon compte → Appareils).",
        "A new device (“{device}”) was added to your account from “{approver}”. Not you? Remove it in the app (My account → Devices)."),
    "recovery_cancelled": ("La récupération d'appareil a été annulée.", "The device recovery was cancelled."),
    "recovery_done": ("L'appareil « {device} » peut maintenant approuver les actions sensibles de ton compte.",
                      "The device “{device}” can now approve your account's sensitive actions."),
}


def _when(ts: float, lang: str) -> str:
    d = datetime.fromtimestamp(float(ts), UTC)
    return d.strftime("%Y-%m-%d %H:%M UTC")


@dataclass
class DeviceNotifier:
    tenancy: Any
    front: Any = None  # onboarding.front.Front : send_device_notice(email, lang, kind, info)
    bot: Any = None  # BotApi : send(chat_id, text)
    app_url: str = ""
    on_event: Callable[[str, dict], None] | None = None  # EventBus de /v1/events (appareils connectés)

    def __call__(self, kind: str, user: str, info: dict[str, Any]) -> None:
        try:
            account = self.tenancy.account(user) if self.tenancy is not None else None
        except Exception:  # noqa: BLE001
            account = None
        lang = "en" if getattr(account, "lang", None) == "en" else "fr"
        fr, en = TEXTS.get(kind, ("", ""))
        text = (en if lang == "en" else fr).format(device=info.get("device_name", ""), code=info.get("code", ""),
                                                   approver=info.get("approver_device_name", ""),
                                                   when=_when(info.get("effective_at", 0), lang)) if fr else ""
        email = getattr(account, "email", "") if account is not None else ""
        if self.front is not None and email and hasattr(self.front, "send_device_notice"):
            payload = {"recovery_id": info.get("recovery_id", ""), "device_name": info.get("device_name", ""),
                       "code": info.get("code", ""), "ip": info.get("ip", ""),
                       "effective_at": _when(info["effective_at"], lang) if "effective_at" in info else ""}
            if kind == "cosigned":
                payload["approver_device_name"] = info.get("approver_device_name", "")
            if info.get("cancel_token"):
                payload["cancel_url"] = (f"{self.app_url.rstrip('/')}/recover/cancel?id={info.get('recovery_id', '')}"
                                         f"&token={info['cancel_token']}")
            try:
                self.front.send_device_notice(email, lang, kind, payload)
            except Exception:  # noqa: BLE001
                logger.warning("notice d'appareil %s : e-mail en échec", kind, exc_info=True)
        if self.bot is not None and text and account is not None:
            try:
                for chat in self.tenancy.identities_of(account.account_id, "telegram"):
                    self.bot.send(chat, text)
            except Exception:  # noqa: BLE001
                logger.warning("notice d'appareil %s : Telegram en échec", kind, exc_info=True)
        if self.on_event is not None:
            try:
                self.on_event("device.recovery", {"kind": kind, "recovery_id": info.get("recovery_id", ""),
                                                  "effective_at": info.get("effective_at")})
            except Exception:  # noqa: BLE001
                logger.warning("notice d'appareil %s : événement en échec", kind, exc_info=True)


__all__ = ["DeviceNotifier", "TEXTS"]
