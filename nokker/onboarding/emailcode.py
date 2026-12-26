"""Connexion par code e-mail (écran sans mot de passe, doc interne nokker/scope-v1-2026-10.md §16).

    POST /v1/auth/email/start  {email, lang}                          → 200 {sent: true}, TOUJOURS
    POST /v1/auth/email/verify {email, code, name, public_key_spki}   → 200 {device_id, user} | 401 invalid_code

Ce que voit l'appelant ne dépend jamais de l'existence du compte : même corps, même code HTTP, même délai (l'envoi
part dans un fil à part), même 429. Le code (6 chiffres) n'est émis que pour un compte actif ; il vit 10 minutes, sert
une fois, et 5 essais faux le brûlent. front1 l'envoie avec un gabarit figé, seulement à une adresse invitée, dans la langue du COMPTE (sinon celle de
l'invitation, sinon celle reçue de la page de connexion, c'est-à-dire du navigateur).

Un appareil né d'un code se connecte et discute, mais ne décide JAMAIS d'une approbation (`approved_via`
« email-code:… », refusé par `BaseApprovals._verify_proof`) : l'approbation forte reste à l'appareil de l'invitation
et à Telegram (décision produit du 21.10.2026).
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import threading
import time
from collections import defaultdict, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from nokker.approvals.base import BaseApprovals
from nokker.approvals.crypto import load_p256_public_key_spki
from nokker.onboarding.front import Front
from nokker.tenancy.context import tenant_scope
from nokker.tenancy.store import Tenancy

logger = logging.getLogger("nokker.onboarding.emailcode")

TTL = timedelta(minutes=10)
MAX_ATTEMPTS = 5
MAX_LOGIN_DEVICES = 5  # appareils de simple connexion gardés par compte (les plus anciens partent)
# Limites (fenêtre glissante) : par adresse pour les envois, par IP pour tout. Un seul pod noyau en bêta : en mémoire.
START_PER_EMAIL, START_PER_IP, VERIFY_PER_IP, WINDOW_S = 3, 10, 30, 900.0
_LANGS = ("fr", "en")  # langues du gabarit de front1 (site/beta-api/authcodes.py)


class CodeError(Exception):
    """`invalid_code` (401, uniforme), `invalid_key` (400), `rate` (429)."""

    STATUS = {"invalid_code": 401, "invalid_key": 400, "rate": 429, "send_failed": 502}

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code

    @property
    def status(self) -> int:
        return self.STATUS.get(self.code, 400)


def _sha(account_id: str, code: str) -> str:
    return hashlib.sha256(f"{account_id}:{code}".encode()).hexdigest()


def _norm(email: str) -> str:
    return (email or "").strip().lower()


class CodeStore(Protocol):
    def put(self, account_id: str, code_sha: str, expires_at: datetime) -> None: ...
    def attempt(self, account_id: str) -> tuple[str, datetime, int] | None: ...
    def burn(self, account_id: str) -> None: ...


@dataclass
class MemoryCodes:
    _rows: dict[str, list[Any]] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def put(self, account_id: str, code_sha: str, expires_at: datetime) -> None:
        with self._lock:
            self._rows[account_id] = [code_sha, expires_at, 0]

    def attempt(self, account_id: str) -> tuple[str, datetime, int] | None:
        with self._lock:
            row = self._rows.get(account_id)
            if row is None:
                return None
            row[2] += 1
            return row[0], row[1], row[2]

    def burn(self, account_id: str) -> None:
        with self._lock:
            self._rows.pop(account_id, None)


class PgCodes:
    def __init__(self, dsn: str) -> None:
        self.dsn = dsn

    def _conn(self):
        import psycopg
        return psycopg.connect(self.dsn)

    @staticmethod
    def _split(key: str) -> tuple[str, str] | None:
        """« <usage>:<compte> » (ex. `recovery:us_…`) → (usage, compte) ; une clé de connexion (le compte seul) → None."""
        purpose, sep, account = key.partition(":")
        return (purpose, account) if sep else None

    def put(self, account_id: str, code_sha: str, expires_at: datetime) -> None:
        with self._conn() as conn:
            sp = self._split(account_id)
            if sp is not None:  # code à usage précis : table dédiée (clé (compte, usage)), jamais la colonne liée à accounts
                conn.execute("INSERT INTO auth_email_purpose_codes (account_id, purpose, code_sha256, expires_at) VALUES (%s,%s,%s,%s) "
                             "ON CONFLICT (account_id, purpose) DO UPDATE SET code_sha256 = EXCLUDED.code_sha256, "
                             "expires_at = EXCLUDED.expires_at, attempts = 0, created_at = now()",
                             (sp[1], sp[0], code_sha, expires_at))
                return
            conn.execute("INSERT INTO auth_email_codes (account_id, code_sha256, expires_at) VALUES (%s,%s,%s) "
                         "ON CONFLICT (account_id) DO UPDATE SET code_sha256 = EXCLUDED.code_sha256, "
                         "expires_at = EXCLUDED.expires_at, attempts = 0, created_at = now()",
                         (account_id, code_sha, expires_at))

    def attempt(self, account_id: str) -> tuple[str, datetime, int] | None:
        # Compté AVANT la comparaison, atomiquement : deux essais simultanés ne passent pas sous la limite.
        with self._conn() as conn:
            sp = self._split(account_id)
            if sp is not None:
                row = conn.execute("UPDATE auth_email_purpose_codes SET attempts = attempts + 1 WHERE account_id = %s AND purpose = %s "
                                   "RETURNING code_sha256, expires_at, attempts", (sp[1], sp[0])).fetchone()
            else:
                row = conn.execute("UPDATE auth_email_codes SET attempts = attempts + 1 WHERE account_id = %s "
                                   "RETURNING code_sha256, expires_at, attempts", (account_id,)).fetchone()
        return (row[0], row[1], row[2]) if row else None

    def burn(self, account_id: str) -> None:
        with self._conn() as conn:
            sp = self._split(account_id)
            if sp is not None:
                conn.execute("DELETE FROM auth_email_purpose_codes WHERE account_id = %s AND purpose = %s", (sp[1], sp[0]))
            else:
                conn.execute("DELETE FROM auth_email_codes WHERE account_id = %s", (account_id,))


class _Limiter:
    def __init__(self) -> None:
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def ok(self, key: str, limit: int, now: float | None = None) -> bool:
        t = time.monotonic() if now is None else now
        with self._lock:
            q = self._hits[key]
            while q and t - q[0] > WINDOW_S:
                q.popleft()
            if len(q) >= limit:
                return False
            q.append(t)
            return True


def _send_in_background(fn: Callable[[], None]) -> None:
    threading.Thread(target=fn, name="nokker-email-code", daemon=True).start()


@dataclass
class EmailCodes:
    front: Front
    tenancy: Tenancy
    approvals: BaseApprovals
    store: CodeStore
    now: Callable[[], datetime] = lambda: datetime.now(UTC)
    dispatch: Callable[[Callable[[], None]], None] = _send_in_background  # synchrone dans les tests
    # Langue de l'invitation d'une adresse (`email → "fr"|"en"|None`), repli quand le compte n'a pas de langue
    # utilisable. None : pas de repli par l'invitation (le compte porte déjà celle de son invitation, posée à la
    # création par `OnboardingService.accept`).
    invitation_lang: Callable[[str], str | None] | None = None
    _limits: _Limiter = field(default_factory=_Limiter, repr=False)

    def start(self, email: str, lang: str, ip: str | None) -> dict[str, bool]:
        email = _norm(email)
        # Les deux limites sont consommées dans tous les cas : un 429 ne dit rien du compte.
        by_email = self._limits.ok(f"start:{email}", START_PER_EMAIL)
        by_ip = self._limits.ok(f"start-ip:{ip or '?'}", START_PER_IP)
        if not (by_email and by_ip):
            raise CodeError("rate")
        account = self.tenancy.account_by_email(email) if "@" in email else None
        if account is not None and account.status == "active":
            code = f"{secrets.randbelow(10**6):06d}"
            lang = self._mail_lang(account, email, lang)

            def send() -> None:  # écriture ET envoi hors de la requête : même délai que pour une adresse inconnue
                try:
                    self.store.put(account.account_id, _sha(account.account_id, code), self.now() + TTL)
                    self.front.send_code(email, code, lang)
                except Exception:
                    logger.exception("envoi du code de connexion en échec (compte %s)", account.account_id)

            self.dispatch(send)
        return {"sent": True}

    # ── code FRAIS pour la récupération d'un appareil fort (docs/APPROVALS.md §3.1ter, chemin B) ──
    # Distinct du code de connexion : autre clé de stockage (`recovery:<compte>`), 10 minutes, 5 essais, usage unique. Le mail
    # part par le gabarit DÉDIÉ `recovery_code` de front1 (`send_device_notice`), jamais par celui de la connexion.
    RECOVERY_TTL = timedelta(minutes=10)

    def start_recovery(self, account_id: str, email: str, lang: str, ip: str | None) -> None:
        if not self._limits.ok(f"rcv-start:{account_id}", START_PER_EMAIL):
            raise CodeError("rate")
        code = f"{secrets.randbelow(10**6):06d}"
        key = f"recovery:{account_id}"
        # SYNCHRONE (rare : 3 par fenêtre et par compte) : la réponse dit la vérité. Avant le 06.12 le code partait dans un fil de fond et
        # la route répondait « sent: true » même quand le stockage ou l'envoi échouait (rien n'est parti en prod : clé étrangère).
        try:
            self.store.put(key, _sha(key, code), self.now() + self.RECOVERY_TTL)
            # Gabarit DÉDIÉ (`recovery_code`, /internal/device/notice) : jamais le gabarit « code de connexion », trompeur
            # pour la récupération d'un appareil fort. Pas de repli sur `send_code`.
            self.front.send_device_notice(email, lang if lang in _LANGS else "fr", "recovery_code",
                                          {"code": code, "ttl_minutes": int(self.RECOVERY_TTL.total_seconds() // 60)})
        except Exception as e:  # noqa: BLE001
            logger.exception("envoi du code de récupération en échec (compte %s) : %s", account_id, type(e).__name__)
            try:
                self.store.burn(key)  # pas de code vivant que la personne n'a pas reçu
            except Exception:  # noqa: BLE001
                pass
            raise CodeError("send_failed") from None

    def check_recovery(self, account_id: str, code: str) -> bool:
        """Vrai (et code brûlé) si `code` est le code FRAIS de récupération de ce compte ; faux sinon. Brûlé aussi après
        MAX_ATTEMPTS essais ou à l'expiration."""
        key = f"recovery:{account_id}"
        row = self.store.attempt(key)
        if row is None:
            return False
        code_sha, expires_at, attempts = row
        good = hmac.compare_digest(code_sha, _sha(key, (code or "").strip()))
        if attempts > MAX_ATTEMPTS or expires_at < self.now() or not good:
            if attempts >= MAX_ATTEMPTS or expires_at < self.now():
                self.store.burn(key)
            return False
        self.store.burn(key)
        return True

    def _mail_lang(self, account: Any, email: str, received: str) -> str:
        """Langue du mail du code : celle du compte, sinon celle de l'invitation, sinon celle reçue (le navigateur).
        Lue seulement pour un compte actif (aucun mail sinon) : la réponse et le délai n'en dépendent pas."""
        own = getattr(account, "lang", None)
        if own is None and account is not None:
            own = "fr"  # compte sans langue posée (NULL, migration 089) : le français, comme avant — le mail ne change pas
        if own in _LANGS:
            return str(own)
        invited = self._invitation_lang(email)  # lue seulement si le compte n'a pas de langue utilisable
        if invited in _LANGS:
            return str(invited)
        return received if received in _LANGS else "fr"

    def _invitation_lang(self, email: str) -> str | None:
        if self.invitation_lang is None:
            return None
        try:
            return self.invitation_lang(email)
        except Exception:  # invitation illisible : langue reçue
            logger.warning("langue de l'invitation illisible", exc_info=True)
            return None

    def verify(self, email: str, code: str, name: str, public_key_spki: str, ip: str | None) -> dict[str, str]:
        if not self._limits.ok(f"verify-ip:{ip or '?'}", VERIFY_PER_IP):
            raise CodeError("rate")
        try:
            load_p256_public_key_spki(public_key_spki)
        except Exception:  # noqa: BLE001 — refus avant tout essai : ne consomme pas le code
            raise CodeError("invalid_key") from None
        account = self.tenancy.account_by_email(_norm(email))
        if account is None or account.status != "active":
            raise CodeError("invalid_code")
        row = self.store.attempt(account.account_id)
        if row is None:
            raise CodeError("invalid_code")
        code_sha, expires_at, attempts = row
        good = hmac.compare_digest(code_sha, _sha(account.account_id, (code or "").strip()))
        if attempts > MAX_ATTEMPTS or expires_at < self.now() or not good:
            if attempts >= MAX_ATTEMPTS or expires_at < self.now():
                self.store.burn(account.account_id)
            raise CodeError("invalid_code")
        self.store.burn(account.account_id)  # usage unique, avant de créer quoi que ce soit
        with tenant_scope(account.tenant_id):
            same = self._login_device_of(account.account_id, public_key_spki)
            if same is not None:  # même navigateur (même clé) : on réutilise son appareil, pas un de plus dans « Mon compte »
                return {"device_id": same.id, "user": account.account_id}
            device = self.approvals.enroll_device(account.account_id, (name or "Mon appareil")[:80], public_key_spki)
            try:
                self.approvals.confirm_device_by_email_code(device.id)
                self.tenancy.bind_identity(account.account_id, "device", device.id)
            except Exception:
                self.approvals.delete_device(device.id)
                raise
            self._prune_login_devices(account.account_id, keep=device.id)
        return {"device_id": device.id, "user": account.account_id}

    def _login_devices(self, user: str) -> list:
        """Appareils de SIMPLE connexion du compte (`approved_via` « email-code ») : jamais un appareil qui décide."""
        return [d for d in self.approvals.list_devices(user)
                if d.status == "approved" and str(d.approved_via or "").startswith("email-code")]

    def _login_device_of(self, user: str, public_key_spki: str):
        for d in self._login_devices(user):
            if d.public_key_spki == public_key_spki:
                return d
        return None

    def _prune_login_devices(self, user: str, keep: str) -> None:
        """Au plus MAX_LOGIN_DEVICES appareils de connexion par compte : les plus INACTIFS partent d'abord (dernière session la plus ancienne ;
        un appareil qui ouvre encore des sessions, comme la sonde de qa, ne part pas). Un appareil qui décide (invitation, Telegram, TOTP,
        co-signature…) n'est JAMAIS touché ; chaque connexion par code en créait un de plus, sans fin."""
        old = sorted((d for d in self._login_devices(user) if d.id != keep), key=self.approvals.device_last_used)
        for d in old[:max(0, len(old) + 1 - MAX_LOGIN_DEVICES)]:
            try:
                self.approvals.delete_device(d.id)
            except Exception:  # noqa: BLE001 — le ménage ne casse jamais une connexion
                logger.warning("appareil de connexion non retiré", exc_info=True)


__all__ = ["MAX_ATTEMPTS", "MAX_LOGIN_DEVICES", "TTL", "CodeError", "EmailCodes", "MemoryCodes", "PgCodes"]
