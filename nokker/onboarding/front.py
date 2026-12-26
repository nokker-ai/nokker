"""Client des invitations de `nokker-beta-api` (front1, routes /internal/invitations/*, Bearer BETA_INTERNAL_TOKEN).

Les candidatures et les jetons d'invitation restent en Suisse sur front1 : ce client ne détient jamais de jeton, il
l'envoie à front1 pour vérification (`check`), consommation (`redeem`) ou restitution (`release`). Le point d'entrée de
l'opérateur (console) n'utilise que `send`, `invitations` et `preview`, avec l'id front1 de la candidature (`source_id`).
Si le processus meurt entre `redeem` et `release`, le jeton reste consommé : l'opérateur renvoie une invitation, qui
remplace la précédente.
"""
from __future__ import annotations

import json
import secrets
from collections.abc import Callable
from typing import Any, Protocol
from urllib import error as urllib_error
from urllib import request as urllib_request


class FrontError(Exception):
    """Refus ou panne de front1. `code` : `template_not_approved`, `unknown_candidature`, `invalid_token`,
    `not_releasable`, `onboarding_url_missing`, `send_failed`, `invalid`, `unauthorized`, `unavailable`."""

    def __init__(self, code: str, status: int = 0):
        super().__init__(code)
        self.code, self.status = code, status


class Front(Protocol):
    def send(self, candidature_id: int, lang: str | None, actor: str, beta_coupon: bool = False) -> dict[str, Any]: ...
    def invitations(self, candidature_id: int) -> list[dict[str, Any]]: ...
    def preview(self, candidature_id: int, lang: str | None = None) -> dict[str, Any]: ...
    def check(self, token: str) -> dict[str, Any]: ...
    def redeem(self, token: str) -> dict[str, Any]: ...
    def release(self, invitation_id: int) -> None: ...
    def send_code(self, email: str, code: str, lang: str) -> None: ...
    def voucher_invite(self, email: str, lang: str, code: str) -> dict[str, Any]: ...
    def household_invite(self, email: str, lang: str, inviter_first_name: str, household_name: str,
                         invite_id: str, invitee_account: str = "") -> dict[str, Any]: ...
    def send_device_notice(self, email: str, lang: str, kind: str, info: dict[str, Any]) -> None: ...


Transport = Callable[[str, dict[str, Any], dict[str, str], float], tuple[int, dict[str, Any]]]


def _urllib_post(url: str, body: dict[str, Any], headers: dict[str, str], timeout_s: float) -> tuple[int, dict[str, Any]]:
    req = urllib_request.Request(url, data=json.dumps(body).encode(), method="POST", headers=headers)
    try:
        with urllib_request.urlopen(req, timeout=timeout_s) as resp:  # noqa: S310 — URL fixée par la config
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib_error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {}


class FrontInvitations:
    """`base_url` = http://<front>:8122 (adresse privée du front) ou https://intake.nokker.ai ; `token` =
    BETA_INTERNAL_TOKEN ; `extra_headers` = jeton de service CF Access (CF-Access-Client-Id / -Secret) derrière intake."""

    def __init__(self, base_url: str, token: str, timeout_s: float = 30.0, transport: Transport | None = None,
                 extra_headers: dict[str, str] | None = None):
        if not base_url or not token:
            raise ValueError("base_url et token requis")
        self._base, self._timeout = base_url.rstrip("/"), timeout_s
        # User-Agent explicite : derrière intake.nokker.ai, Cloudflare refuse celui de urllib (« error code: 1010 »,
        # vu depuis le pod OVH le 21.10 — toute invitation répondait front_unavailable).
        self._headers = {**(extra_headers or {}), "Authorization": f"Bearer {token}", "Content-Type": "application/json",
                         "User-Agent": "nokker-core/1"}
        self._post = transport or _urllib_post

    def _call(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        return self._internal(f"invitations/{path}", body)

    def _internal(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        try:
            status, data = self._post(f"{self._base}/internal/{path}", body, self._headers, self._timeout)
        except (OSError, ValueError):
            raise FrontError("unavailable") from None
        if status == 200 and data.get("ok"):
            return data
        if status == 401:
            raise FrontError("unauthorized", status)
        raise FrontError(str(data.get("error") or "unavailable"), status)

    def send(self, candidature_id: int, lang: str | None, actor: str, beta_coupon: bool = False) -> dict[str, Any]:
        r = self._call("send", {"candidature_id": candidature_id, "lang": lang, "actor": actor,
                                "beta_coupon": bool(beta_coupon)})
        # Un front1 d'avant C16 ignore le champ et ne le rend pas : l'éligibilité n'est alors PAS posée, on le dit.
        return {**{k: r[k] for k in ("invitation_id", "sent_at", "expires_at", "lang")},
                "beta_coupon": r.get("beta_coupon") is True}

    def invitations(self, candidature_id: int) -> list[dict[str, Any]]:
        return self._call("list", {"candidature_id": candidature_id})["invitations"]

    def preview(self, candidature_id: int, lang: str | None = None) -> dict[str, Any]:
        r = self._call("preview", {"candidature_id": candidature_id, "lang": lang})
        return {k: r[k] for k in ("to", "lang", "subject", "text", "html", "template_sha")}

    def check(self, token: str) -> dict[str, Any]:
        r = self._call("check", {"token": token})
        return {"valid": True, "lang": r["lang"], "prenom": r["prenom"]} if r.get("valid") else {"valid": False}

    def redeem(self, token: str) -> dict[str, Any]:
        r = self._call("redeem", {"token": token})
        out = {**{k: r[k] for k in ("invitation_id", "email", "lang", "prenom")}, "beta_coupon": r.get("beta_coupon") is True}
        hid = r.get("household_invite_id")
        if isinstance(hid, str) and hid:  # jeton d'une invitation AU FOYER : l'inscription y fait entrer (Onboarding._create). Perdu ici (liste de clés fixe) = qa 07.12
            out["household_invite_id"] = hid
        return out

    def release(self, invitation_id: int) -> None:
        self._call("release", {"invitation_id": invitation_id})

    def send_code(self, email: str, code: str, lang: str) -> None:
        """Code de connexion (6 chiffres) : front1 l'envoie avec son gabarit figé, seulement à une adresse invitée."""
        self._internal("auth/code/send", {"email": email, "code": code, "lang": lang})

    def voucher_invite(self, email: str, lang: str, code: str) -> dict[str, Any]:
        """Invitation ouverte par un code de campagne (`voucher_grants_invite`) : front1 crée l'invitation de cette
        adresse et l'envoie (lien d'invitation avec `code=` pour le Checkout). Le noyau a déjà refusé ou réservé."""
        r = self._internal("voucher/invite", {"email": email, "lang": lang, "code": code})
        return {k: r[k] for k in ("invitation_id", "expires_at") if k in r}

    def household_invite(self, email: str, lang: str, inviter_first_name: str, household_name: str,
                         invite_id: str, invitee_account: str = "") -> dict[str, Any]:
        """Mail d'invitation à un foyer (contrat proposé le 06.12, à valider avec onboarding : route
        `POST /internal/household/invite`). front1 envoie le mail « {prénom} t'invite à rejoindre le foyer « {foyer} » » avec
        UN bouton, crée au besoin l'invitation bêta de cette adresse (elle peut alors recevoir son code de connexion) et rend
        `{kind: "new", invitation_id, expires_at, link, lang}` ; si `invitee_account` est non vide (le compte existe), front1 choisit la
        variante « compte existant » : `{kind: "existing", link, lang}` (lien `?household=<invite_id>`, ni jeton ni candidature,
        donc pas d'`invitation_id`). Le lien porte `?household=<invite_id>` : l'acceptation exige déjà d'être l'adresse
        invitée connectée, l'id n'est pas un secret. Rien d'autre que ces champs ne part chez front1."""
        body = {"email": email, "lang": lang, "household_name": household_name, "invite_id": invite_id,
                "invitee_account": invitee_account, "kind": "household"}
        first = " ".join(str(inviter_first_name or "").split())[:40]
        if first:  # un prénom VIDE est refusé par la validation de front1 (400 « invalid », prod 06.12) : le champ est ABSENT sans prénom
            body["inviter_first_name"] = first
        r = self._internal("household/invite", body)
        return {k: r[k] for k in ("kind", "invitation_id", "expires_at", "link", "lang") if k in r}

    def send_device_notice(self, email: str, lang: str, kind: str, info: dict[str, Any]) -> None:
        """Mail de la récupération différée d'un appareil fort (`kind` : recovery_opened | recovery_cancelled | recovery_done ;
        `info` : recovery_id, device_name, code, ip, effective_at, cancel_url). Route à créer côté front1 (onboarding) :
        `POST /internal/device/notice`, gabarit gelé FR/EN. Le lien `cancel_url` annule, il n'ouvre aucune session."""
        self._internal("device/notice", {"email": email, "lang": lang, "kind": kind, **info})

    def send_trial_reminder(self, email: str, lang: str, kind: str, info: dict[str, Any]) -> None:
        """Rappel de fin d'essai (voucher) : `kind` = `trial_7d` | `trial_2d`, `info` = {plan, first_charge_at, price}.
        Le front l'envoie avec son gabarit figé (expéditeur commercial, repli beta@)."""
        self._internal("billing/trial-reminder", {"email": email, "lang": lang, "kind": kind, **info})


class MemoryFront:
    """Faux front1 en mémoire (tests de la console et du parcours). Un jeton émis par `send` se lit dans `.tokens`."""

    def __init__(self, candidates: dict[int, dict[str, str]] | None = None):
        self.candidates = candidates or {}
        self.tokens: dict[str, dict[str, Any]] = {}
        self.sent: list[dict[str, Any]] = []
        self.codes: list[tuple[str, str, str]] = []  # (adresse, code, langue) envoyés par send_code
        self.fail_send = False
        self.household_mails: list[dict[str, Any]] = []  # envoyés par household_invite
        self.device_notices: list[dict[str, Any]] = []  # envoyés par send_device_notice

    def send(self, candidature_id: int, lang: str | None, actor: str, beta_coupon: bool = False) -> dict[str, Any]:
        cand = self.candidates.get(candidature_id)
        if cand is None:
            raise FrontError("unknown_candidature", 404)
        if self.fail_send:
            raise FrontError("send_failed", 502)
        for t in self.tokens.values():
            if t["candidature_id"] == candidature_id:
                t["superseded"] = True
        inv_id = len(self.tokens) + 1
        token = secrets.token_urlsafe(16)
        lang = lang or cand.get("lang", "fr")
        self.tokens[token] = {"id": inv_id, "candidature_id": candidature_id, "email": cand["email"], "lang": lang,
                              "prenom": cand.get("prenom", ""), "redeemed": False, "superseded": False,
                              "beta_coupon": bool(beta_coupon)}
        r = {"invitation_id": inv_id, "sent_at": "2026-10-22T09:00:00Z", "expires_at": "2026-10-29T09:00:00Z",
             "lang": lang, "beta_coupon": bool(beta_coupon)}
        self.sent.append({**r, "to": cand["email"], "actor": actor})
        return r

    def invitations(self, candidature_id: int) -> list[dict[str, Any]]:
        return [{"id": t["id"], "lang": t["lang"],
                 "state": "redeemed" if t["redeemed"] else "superseded" if t["superseded"] else "sent"}
                for t in self.tokens.values() if t["candidature_id"] == candidature_id]

    def preview(self, candidature_id: int, lang: str | None = None) -> dict[str, Any]:
        cand = self.candidates.get(candidature_id)
        if cand is None:
            raise FrontError("unknown_candidature", 404)
        return {"to": cand["email"], "lang": lang or cand.get("lang", "fr"), "subject": "…", "text": "…",
                "html": "…", "template_sha": "0" * 64}

    def _live(self, token: str) -> dict[str, Any] | None:
        t = self.tokens.get(token)
        return t if t and not t["redeemed"] and not t["superseded"] else None

    def check(self, token: str) -> dict[str, Any]:
        t = self._live(token)
        return {"valid": True, "lang": t["lang"], "prenom": t["prenom"]} if t else {"valid": False}

    def redeem(self, token: str) -> dict[str, Any]:
        t = self._live(token)
        if t is None:
            raise FrontError("invalid_token", 410)
        t["redeemed"] = True
        out = {"invitation_id": t["id"], "email": t["email"], "lang": t["lang"], "prenom": t["prenom"],
               "beta_coupon": bool(t.get("beta_coupon"))}
        if t.get("household_invite_id"):
            out["household_invite_id"] = t["household_invite_id"]
        return out

    def release(self, invitation_id: int) -> None:
        for t in self.tokens.values():
            if t["id"] == invitation_id and t["redeemed"] and not t["superseded"]:
                t["redeemed"] = False
                return
        raise FrontError("not_releasable", 409)

    def send_code(self, email: str, code: str, lang: str) -> None:
        if self.fail_send:
            raise FrontError("send_failed", 502)
        self.codes.append((email, code, lang))

    def voucher_invite(self, email: str, lang: str, code: str) -> dict[str, Any]:
        if self.fail_send:
            raise FrontError("send_failed", 502)
        inv_id = len(self.tokens) + 1
        token = secrets.token_urlsafe(16)
        self.tokens[token] = {"id": inv_id, "candidature_id": None, "email": email, "lang": lang, "prenom": "",
                              "redeemed": False, "superseded": False, "voucher": code}
        self.sent.append({"invitation_id": inv_id, "to": email, "lang": lang, "voucher": code, "actor": "voucher"})
        return {"invitation_id": inv_id, "expires_at": "2026-10-29T09:00:00Z"}

    def send_device_notice(self, email: str, lang: str, kind: str, info: dict[str, Any]) -> None:
        if self.fail_send:
            raise FrontError("send_failed", 502)
        self.device_notices.append({"to": email, "lang": lang, "kind": kind, **info})

    def household_invite(self, email: str, lang: str, inviter_first_name: str, household_name: str,
                         invite_id: str, invitee_account: str = "") -> dict[str, Any]:
        if self.fail_send:
            raise FrontError("send_failed", 502)
        self.household_mails.append({"to": email, "lang": lang, "inviter_first_name": inviter_first_name,
                                    "household_name": household_name, "invite_id": invite_id,
                                    "invitee_account": invitee_account})
        link = f"https://app.nokker.ai/?household={invite_id}"
        if invitee_account:
            return {"kind": "existing", "link": link, "lang": lang}
        inv_id = len(self.tokens) + 1000  # front1 crée l'invitation bêta de cette adresse : un jeton qui porte l'id de l'invitation au foyer
        token = secrets.token_urlsafe(16)
        self.tokens[token] = {"id": inv_id, "candidature_id": None, "email": email, "lang": lang, "prenom": "", "redeemed": False,
                              "superseded": False, "household_invite_id": invite_id}
        return {"kind": "new", "invitation_id": inv_id, "expires_at": "2026-12-20T09:00:00Z", "link": link, "lang": lang}
