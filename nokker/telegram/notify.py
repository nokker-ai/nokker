"""Carte d'approbation d'un testeur → son Telegram relié (bot de la bêta). Le message nomme l'outil et le motif, et
renvoie vers l'app web pour décider : la preuve (passkey de l'appareil) se donne là, jamais dans Telegram."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from nokker.core.ports import Approval
from nokker.tenancy.context import tenant_of_thread
from nokker.tenancy.store import Tenancy

logger = logging.getLogger("nokker.telegram.notify")


_ASK = {"fr": "Nokker te demande ton accord", "en": "Nokker needs your approval", "de": "Nokker braucht deine Zustimmung",
        "it": "Nokker ha bisogno del tuo consenso"}
_SIGN = {"fr": "Signer (Face ID)", "en": "Sign (Face ID)", "de": "Signieren (Face ID)", "it": "Firma (Face ID)"}
_WEB = {"fr": "Page web", "en": "Web page", "de": "Webseite", "it": "Pagina web"}
_OPEN = {"fr": "Ouvrir", "en": "Open", "de": "Öffnen", "it": "Apri"}


@dataclass
class TesterApprovalNotifier:
    """Une notification Telegram PAR carte d'un testeur : dans la langue du compte (français tant que rien n'est posé), jamais le nom technique
    de l'outil ni le libellé brut de la règle (QA 06.12 : « Action awaiting your approval : lokkal_session action destructive/irréversible… »).
    Avec la Mini App (`mini_app_url`), le bouton principal est un bouton `web_app` : il ouvre CETTE carte dans la Mini App de Telegram, où la
    preuve se donne avec l'appareil Telegram du compte ; un simple bouton `url` ouvrait Safari, dont l'appareil de connexion (code e-mail) ne
    décide jamais (403)."""

    tenancy: Tenancy
    bot: Any  # BotApi : send(chat_id, text) ; send_with_buttons / send_with_button si présents
    app_url: str  # base de l'app web, ex. https://app.nokker.ai
    mini_app_url: str = ""  # page de la Mini App (…/miniapp/approve.html), déjà déclarée chez BotFather ; vide = lien web seul

    def __call__(self, approval: Approval) -> None:
        from nokker.approvals.rule_labels import rule_label

        account = self.tenancy.account_for_tenant(tenant_of_thread(approval.thread_id))
        if account is None:
            return
        chats = self.tenancy.identities_of(account.account_id, "telegram")
        if not chats:
            return
        lang = account.lang if getattr(account, "lang", None) in _ASK else "fr"
        text = f"{_ASK[lang]} : {rule_label(approval.rule, lang)}"
        url = f"{self.app_url.rstrip('/')}/approvals/{approval.id}"
        mini = f"{self.mini_app_url}?startapp={approval.id}" if self.mini_app_url else ""
        for chat in chats:
            buttons = getattr(self.bot, "send_with_buttons", None)
            if mini and callable(buttons):
                buttons(chat, text, [{"text": _SIGN[lang], "web_app": {"url": mini}}, {"text": _WEB[lang], "url": url}])
                continue
            send = getattr(self.bot, "send_with_button", None)
            if callable(send):
                send(chat, text, _OPEN[lang], url)
            else:
                self.bot.send(chat, f"{text}\n{url}")


_BLOCKED = {"fr": "Nina est bloquée sur {host} : prends la main", "en": "Nina is blocked on {host}: take over",
            "de": "Nina steckt auf {host} fest: übernimm", "it": "Nina è bloccata su {host}: prendi il controllo"}
_BLOCKED_NOHOST = {"fr": "Nina est bloquée sur un site : prends la main", "en": "Nina is blocked on a site: take over",
                   "de": "Nina steckt auf einer Seite fest: übernimm", "it": "Nina è bloccata su un sito: prendi il controllo"}
_TAKE = {"fr": "Prendre la main", "en": "Take over", "de": "Übernehmen", "it": "Prendi il controllo"}


@dataclass
class BrowserControlNotifier:
    """« Prendre la main » (docs/BROWSER-POOL.md) → le Telegram relié du testeur : texte court, UN bouton à URL, aucun aperçu de lien ;
    l'URL d'écran est un identifiant : elle n'est jamais dans le texte ni dans un journal. Rien n'est envoyé sans Telegram relié."""

    tenancy: Tenancy
    bot: Any  # BotApi : send_private_link(chat_id, text, label, url)

    def __call__(self, tenant: str, host: str, url: str) -> None:
        account = self.tenancy.account_for_tenant(tenant)
        send = getattr(self.bot, "send_private_link", None)
        if account is None or not callable(send):
            return
        lang = account.lang if getattr(account, "lang", None) in _BLOCKED else "fr"
        text = _BLOCKED[lang].format(host=host) if host else _BLOCKED_NOHOST[lang]
        for chat in self.tenancy.identities_of(account.account_id, "telegram"):
            try:
                send(chat, text, _TAKE[lang], url)
            except Exception:  # noqa: BLE001 — au mieux ; ni l'URL ni le corps de l'erreur ne sont journalisés
                logger.warning("Telegram : lien « prendre la main » non envoyé")


__all__ = ["BrowserControlNotifier", "TesterApprovalNotifier"]
