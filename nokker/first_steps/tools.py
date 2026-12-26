"""Outils du fil « Premiers pas » (docs/GUIDE.md §10) : `first_steps_state`, `first_steps_telegram_link`, `first_steps_oauth_link`,
`first_steps_mail_provider`, `first_steps_mail_test`. Offerts dans CE fil seulement (`first_steps_only`, périmètre `first_steps`
de `tenancy/resources.py`). Effet READ : rien ne sort du compte (un code d'appairage qui expire, un lien que la personne ouvre,
un test de la boîte qu'elle a elle-même reliée) ; AUCUN secret ne passe par ici (un mot de passe d'application se saisit dans le
champ sécurisé du web, jamais dans le chat)."""
from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any

from nokker.core.ports import Effect, ToolContext, ToolResult, ToolSpec
from nokker.first_steps import texts as T

SOURCE = "first_steps"
_NO = {"type": "object", "properties": {}, "additionalProperties": False}

# Domaines d'adresses → (fournisseur, voie). `google`/`microsoft` : connexion OAuth ; sinon préréglage IMAP (clé de PRESETS).
PROVIDERS: dict[str, tuple[str, str]] = {
    "gmail.com": ("google", "oauth_google"), "googlemail.com": ("google", "oauth_google"),
    "outlook.com": ("microsoft", "oauth_microsoft"), "hotmail.com": ("microsoft", "oauth_microsoft"),
    "live.com": ("microsoft", "oauth_microsoft"), "msn.com": ("microsoft", "oauth_microsoft"),
    "outlook.fr": ("microsoft", "oauth_microsoft"), "hotmail.fr": ("microsoft", "oauth_microsoft"),
    "icloud.com": ("icloud", "mail_imap"), "me.com": ("icloud", "mail_imap"), "mac.com": ("icloud", "mail_imap"),
    "infomaniak.com": ("infomaniak", "mail_imap"), "ik.me": ("infomaniak", "mail_imap"),
    "bluewin.ch": ("bluewin", "mail_imap"), "fastmail.com": ("fastmail", "mail_imap"),
    "yahoo.com": ("yahoo", "mail_imap"), "yahoo.fr": ("yahoo", "mail_imap"), "aol.com": ("aol", "mail_imap"),
    "posteo.de": ("posteo", "mail_imap"), "posteo.net": ("posteo", "mail_imap"), "mailbox.org": ("mailbox_org", "mail_imap"),
    "gmx.net": ("gmx", "mail_imap"), "gmx.de": ("gmx", "mail_imap"), "gmx.ch": ("gmx", "mail_imap"),
    "web.de": ("web_de", "mail_imap"), "zoho.com": ("zoho", "mail_imap"), "zoho.eu": ("zoho", "mail_imap"),
}
_ADDR = re.compile(r"^[^@\s]{1,64}@([A-Za-z0-9.-]{1,253})$")


def detect_provider(address: str) -> dict[str, Any]:
    """Fournisseur d'une adresse d'après son DOMAINE (table fermée, aucun appel réseau). Domaine inconnu : `unknown` et la voie IMAP
    (la personne dit son fournisseur ; l'entreprise sur Google ou Microsoft passe par la connexion du fournisseur)."""
    m = _ADDR.match((address or "").strip())
    if m is None:
        return {"error": "bad_address"}
    domain = m.group(1).lower()
    hit = PROVIDERS.get(domain)
    if hit is None:
        return {"provider": "unknown", "action": "mail_imap", "domain": domain}
    return {"provider": hit[0], "action": hit[1], "domain": domain}


class FirstStepsTools:
    """`ToolSource` du fil « Premiers pas »."""

    first_steps_only = True

    def __init__(self, *, service: Any, pairing: Any = None, bot_username: str = "", connectors: Callable[[], Any] = lambda: None,
                 account_of: Callable[[str], Any] = lambda sender: None) -> None:
        self.service, self.pairing, self.bot_username = service, pairing, (bot_username or "").strip().lstrip("@")
        self.connectors, self.account_of = connectors, account_of
        spec = lambda name, desc, params: ToolSpec(name=name, description=desc, parameters=params, effect=Effect.READ,  # noqa: E731
                                                   core=True, source=SOURCE)
        self._specs = [
            spec("first_steps_state", T.TOOL_STATE, _NO),
            spec("first_steps_telegram_link", T.TOOL_TELEGRAM, _NO),
            spec("first_steps_oauth_link", T.TOOL_OAUTH, {
                "type": "object", "additionalProperties": False, "required": ["provider"],
                "properties": {"provider": {"type": "string", "enum": ["google", "microsoft"]},
                               "services": {"type": "array", "items": {"type": "string", "enum": ["mail", "calendar"]}}}}),
            spec("first_steps_mail_provider", T.TOOL_PROVIDER, {
                "type": "object", "additionalProperties": False, "required": ["address"],
                "properties": {"address": {"type": "string", "maxLength": 320}}}),
            spec("first_steps_mail_test", T.TOOL_MAIL_TEST, _NO),
        ]

    def specs(self) -> list[ToolSpec]:
        return list(self._specs)

    def call(self, name: str, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult:
        def out(obj: Any, error: bool = False) -> ToolResult:
            return ToolResult(call_id="", name=name, content=json.dumps(obj, ensure_ascii=False), is_error=error)

        sender = ctx.sender or ""
        mine = self.service.thread_of(sender) if sender.startswith("us_") else None
        if mine is None or mine.id != ctx.thread_id:
            return out({"error": "unavailable"}, True)  # jamais hors du fil Premiers pas DU compte
        args = arguments or {}
        if name == "first_steps_state":
            v = self.service.view(sender)
            lang = (self.service.lang_of(sender) or "fr")[:2]
            lang = lang if lang in T.LANGS else "fr"
            names, words, marks = T.STEP_NAMES[lang], T.STATE_WORDS[lang], T.STATE_MARKS
            # Des LIGNES prêtes à recopier, avec leur symbole : le modèle ajoutait « ✅ » à une étape à confirmer (qa 07.12). Jamais d'identifiant.
            def label(st: dict[str, Any]) -> str:
                key = "household_member" if st.get("variant") == "member" else st["id"]  # membre qui a rejoint : « Rejoindre ton foyer »
                return names.get(key) or names[st["id"]]

            lines = [f"{marks[s['status']]} {label(s)} — {words[s['status']]}" for s in v["steps"] if s["id"] in names]
            nxt = names.get(v["next"] or "")
            return out({"list": lines, "next": nxt, "done": v["done"], "total": v["total"]})
        if name == "first_steps_telegram_link":
            if self.pairing is None or not self.bot_username:
                return out({"error": "telegram_disabled"}, True)
            code, expires_at = self.pairing.issue(sender)
            return out({"code": code, "link": f"https://t.me/{self.bot_username}?start={code}", "expires_at": expires_at.isoformat()})
        if name == "first_steps_mail_provider":
            res = detect_provider(str(args.get("address") or ""))
            return out(res, "error" in res)
        conn, account = self.connectors(), self.account_of(sender)
        if conn is None or account is None:
            return out({"error": "connectors_off"}, True)
        from nokker.connectors.errors import ConnectorError

        try:
            if name == "first_steps_oauth_link":
                provider = str(args.get("provider") or "")
                if provider not in ("google", "microsoft") or provider not in self.service.providers():
                    return out({"error": "provider_off"}, True)
                # Le lien OAuth ne passe JAMAIS par le modèle (le caviardage casse `state` et `code_challenge`, et un lien est un
                # identifiant) : le bouton est dans le panneau Premiers pas (`action` oauth_<fournisseur`), la personne clique.
                return out({"ready": True, "where": "panel", "provider": provider})
            if name == "first_steps_mail_test":
                res = conn.test(account.account_id, "mail")
                return out({"ok": bool(res.get("ok")), "code": res.get("code") or ""})
        except ConnectorError as e:
            return out({"error": e.code}, True)
        return out({"error": "unknown_tool"}, True)


__all__ = ["FirstStepsTools", "PROVIDERS", "SOURCE", "detect_provider"]
