"""Comptes et identités. Un compte = un locataire pendant la bêta (`create_account` crée les deux).

Identités : `device` (id d'appareil enrôlé, docs/APPROVALS.md), `telegram` (id numérique Telegram, appairage), `email`
(adresse d'invitation, posée à la création), `slack` (`<équipe>:<utilisateur>`) et `whatsapp` (wa_id), appairés
comme Telegram (docs/CHANNELS.md). Une identité ne désigne jamais deux comptes (`IdentityTaken`) : c'est la
première ligne de l'isolation — un message Telegram, une session web ou un appareil n'arrivent que dans UN locataire.
"""
from __future__ import annotations

import secrets
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Protocol

KINDS = ("device", "telegram", "email", "slack", "whatsapp")


class IdentityTaken(Exception):
    """L'identité est déjà liée à un autre compte."""


@dataclass(frozen=True)
class Account:
    tenant_id: str
    account_id: str
    email: str
    lang: str | None = None  # fr/en/de/it posée par la personne ; None = pas posée (migration 089). Lecture : `lang or "fr"`
    status: str = "active"
    created_at: datetime | None = None
    first_name: str = ""  # prénom tel que saisi (migration 072) ; vide : nom montré = partie locale de l'adresse
    invitation_id: str | None = None  # invitation front1 dont le compte est né (coupon bêta par compte, 088)
    notify_turn_done: bool = True  # « notifications de fin : oui/non » (migration 106) ; défaut oui (docs/NOTIFY-RULES.md)


def _new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(6)}"


def _clean_lang(lang: str | None) -> str | None:
    """fr/en/de/it, ou None (effacer : « pas posée »). Toute autre valeur, y compris vide : ValueError."""
    if lang is None:
        return None
    code = str(lang).strip().lower()
    if code not in ("fr", "en", "de", "it"):
        raise ValueError("langue inconnue (fr, en, de ou it)")
    return code


def _norm_email(email: str) -> str:
    return (email or "").strip().lower()


class Tenancy(Protocol):
    def create_account(self, email: str, lang: str | None = None, invitation_id: str | None = None) -> Account: ...

    def account(self, account_id: str) -> Account | None: ...

    def account_by_email(self, email: str) -> Account | None: ...

    def bind_identity(self, account_id: str, kind: str, value: str) -> None: ...

    def account_for_identity(self, kind: str, value: str) -> Account | None: ...

    def identities_of(self, account_id: str, kind: str) -> list[str]: ...

    def account_for_tenant(self, tenant_id: str) -> Account | None: ...

    def suspend_for_deletion(self, account_id: str, approval_id: str) -> None: ...

    def set_first_name(self, account_id: str, first_name: str) -> Account | None: ...

    def set_lang(self, account_id: str, lang: str | None) -> Account | None: ...

    def set_notify_turn_done(self, account_id: str, value: bool) -> Account | None: ...


@dataclass
class MemoryTenancy:
    accounts: dict[str, Account] = field(default_factory=dict)
    identities: dict[tuple[str, str], str] = field(default_factory=dict)
    deletions: dict[str, str] = field(default_factory=dict)  # account_id -> approval_id (file d'effacement)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def suspend_for_deletion(self, account_id: str, approval_id: str) -> None:
        import dataclasses

        with self._lock:
            acc = self.accounts[account_id]
            self.accounts[account_id] = dataclasses.replace(acc, status="suspended")
            self.deletions.setdefault(account_id, approval_id)

    def create_account(self, email: str, lang: str | None = None, invitation_id: str | None = None) -> Account:
        email = _norm_email(email)
        if not email or "@" not in email:
            raise ValueError("e-mail invalide")
        with self._lock:
            if any(a.email == email for a in self.accounts.values()):
                raise IdentityTaken(f"compte existant pour {email}")
            acc = Account(tenant_id=_new_id("tn"), account_id=_new_id("us"), email=email,
                          lang=lang if lang in ("en", "de", "it") else None, created_at=datetime.now(timezone.utc),
                          invitation_id=invitation_id)
            self.accounts[acc.account_id] = acc
            self.identities[("email", email)] = acc.account_id
            return acc

    def account(self, account_id: str) -> Account | None:
        return self.accounts.get(account_id)

    def set_first_name(self, account_id: str, first_name: str) -> Account | None:
        """Prénom déjà nettoyé (`nokker/tenancy/names.py::clean_first_name`) ; vide l'efface."""
        import dataclasses

        with self._lock:
            acc = self.accounts.get(account_id)
            if acc is None:
                return None
            acc = dataclasses.replace(acc, first_name=first_name)
            self.accounts[account_id] = acc
            return acc

    def set_lang(self, account_id: str, lang: str | None) -> Account | None:
        """Langue de la personne (fr/en/de/it ; None l'efface = « pas posée » ; autre valeur : ValueError). `fr` posé ici est
        un choix : il se distingue de NULL (migration 089)."""
        import dataclasses

        lang = _clean_lang(lang)
        with self._lock:
            acc = self.accounts.get(account_id)
            if acc is None:
                return None
            acc = dataclasses.replace(acc, lang=lang)
            self.accounts[account_id] = acc
            return acc

    def set_notify_turn_done(self, account_id: str, value: bool) -> Account | None:
        """Interrupteur « notifications de fin » du compte (booléen strict, sinon ValueError)."""
        import dataclasses

        if not isinstance(value, bool):
            raise ValueError("booléen attendu")
        with self._lock:
            acc = self.accounts.get(account_id)
            if acc is None:
                return None
            acc = dataclasses.replace(acc, notify_turn_done=value)
            self.accounts[account_id] = acc
            return acc

    def account_by_email(self, email: str) -> Account | None:
        return self.account_for_identity("email", _norm_email(email))

    def bind_identity(self, account_id: str, kind: str, value: str) -> None:
        if kind not in KINDS or not value:
            raise ValueError(f"identité invalide : {kind}")
        value = _norm_email(value) if kind == "email" else str(value)
        with self._lock:
            if account_id not in self.accounts:
                raise KeyError(account_id)
            owner = self.identities.get((kind, value))
            if owner is not None and owner != account_id:
                raise IdentityTaken(f"{kind} déjà lié à un autre compte")
            self.identities[(kind, value)] = account_id

    def identities_of(self, account_id: str, kind: str) -> list[str]:
        return sorted(v for (k, v), owner in self.identities.items() if k == kind and owner == account_id)

    def account_for_identity(self, kind: str, value: str) -> Account | None:
        owner = self.identities.get((kind, str(value)))
        acc = self.accounts.get(owner) if owner else None
        return acc if acc is not None and acc.status == "active" else None

    def account_for_tenant(self, tenant_id: str) -> Account | None:
        return next((a for a in self.accounts.values() if a.tenant_id == tenant_id and a.status == "active"), None)


class PgTenancy:
    def __init__(self, dsn: str) -> None:
        self.dsn = dsn

    def _conn(self):
        import psycopg
        from psycopg.rows import dict_row

        return psycopg.connect(self.dsn, row_factory=dict_row)

    def _key(self, key: str):
        """`accounts` est sous RLS (migration 058) : lue avant le locataire par sa clé (identifiant `us_…` ou adresse),
        une seule ligne. `account_identities` reste hors RLS (aucun locataire)."""
        from psycopg.rows import dict_row

        from nokker.store.conn import connect_key

        return connect_key(self.dsn, key, row_factory=dict_row)

    @staticmethod
    def _acc(row) -> Account | None:
        if row is None:
            return None
        return Account(tenant_id=row["tenant_id"], account_id=row["id"], email=row["email"], lang=row["lang"],
                       status=row["status"], created_at=row["created_at"], first_name=row.get("first_name") or "",
                       invitation_id=row.get("invitation_id"), notify_turn_done=row.get("notify_turn_done") is not False)

    def create_account(self, email: str, lang: str | None = None, invitation_id: str | None = None) -> Account:
        import psycopg

        email = _norm_email(email)
        if not email or "@" not in email:
            raise ValueError("e-mail invalide")
        tenant_id, account_id = _new_id("tn"), _new_id("us")
        try:
            with self._conn() as conn, conn.cursor() as cur:
                cur.execute("SELECT set_config('app.tenant_id', %s, true)", (tenant_id,))  # RLS : le nouveau locataire
                cur.execute("INSERT INTO tenants (id) VALUES (%s)", (tenant_id,))
                cur.execute("INSERT INTO accounts (id, tenant_id, email, lang, invitation_id) VALUES (%s,%s,%s,%s,%s) "
                            "RETURNING *", (account_id, tenant_id, email, lang if lang in ("en", "de", "it") else None, invitation_id))
                row = cur.fetchone()
                cur.execute("INSERT INTO account_identities (kind, value, account_id) VALUES ('email', %s, %s)",
                            (email, account_id))
        except psycopg.errors.UniqueViolation as e:
            raise IdentityTaken(f"compte existant pour {email}") from e
        return self._acc(row)  # type: ignore[return-value]

    def account(self, account_id: str) -> Account | None:
        with self._key(account_id) as conn:
            return self._acc(conn.execute("SELECT * FROM accounts WHERE id=%s", (account_id,)).fetchone())

    def set_first_name(self, account_id: str, first_name: str) -> Account | None:
        """Prénom déjà nettoyé (`nokker/tenancy/names.py::clean_first_name`) ; vide l'efface. Écrit par la clé du compte
        (politique `key_lookup` de 058, SELECT et UPDATE)."""
        with self._key(account_id) as conn:
            return self._acc(conn.execute("UPDATE accounts SET first_name = %s WHERE id = %s RETURNING *",
                                          (first_name, account_id)).fetchone())

    def set_lang(self, account_id: str, lang: str | None) -> Account | None:
        """Langue de la personne (fr/en/de/it, None l'efface ; autre valeur : ValueError), par la clé du compte."""
        lang = _clean_lang(lang)
        with self._key(account_id) as conn:
            return self._acc(conn.execute("UPDATE accounts SET lang = %s WHERE id = %s RETURNING *",
                                          (lang, account_id)).fetchone())

    def set_notify_turn_done(self, account_id: str, value: bool) -> Account | None:
        """Interrupteur « notifications de fin » (migration 106), par la clé du compte ; booléen strict, sinon ValueError."""
        if not isinstance(value, bool):
            raise ValueError("booléen attendu")
        with self._key(account_id) as conn:
            return self._acc(conn.execute("UPDATE accounts SET notify_turn_done = %s WHERE id = %s RETURNING *",
                                          (value, account_id)).fetchone())

    def suspend_for_deletion(self, account_id: str, approval_id: str) -> None:
        """Compte et locataire suspendus (plus aucune requête), ligne dans la file d'effacement (migration 017) : une
        seule transaction. L'effacement lui-même est fait par l'outil d'opérateur (`nokker erase --pending`)."""
        with self._key(account_id) as conn, conn.cursor() as cur:
            cur.execute("UPDATE accounts SET status = 'suspended' WHERE id = %s RETURNING tenant_id", (account_id,))
            row = cur.fetchone()
            if row is None:
                raise KeyError(account_id)
            cur.execute("SELECT set_config('app.tenant_id', %s, true)", (row["tenant_id"],))  # file d'effacement : RLS
            cur.execute("UPDATE tenants SET status = 'suspended' WHERE id = %s", (row["tenant_id"],))
            cur.execute("INSERT INTO account_deletions (account_id, tenant_id, approval_id) VALUES (%s, %s, %s) "
                        "ON CONFLICT (account_id) DO NOTHING", (account_id, row["tenant_id"], approval_id))

    def account_by_email(self, email: str) -> Account | None:
        return self.account_for_identity("email", _norm_email(email))

    def bind_identity(self, account_id: str, kind: str, value: str) -> None:
        if kind not in KINDS or not value:
            raise ValueError(f"identité invalide : {kind}")
        value = _norm_email(value) if kind == "email" else str(value)
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute("INSERT INTO account_identities (kind, value, account_id) VALUES (%s,%s,%s) "
                        "ON CONFLICT (kind, value) DO NOTHING", (kind, value, account_id))
            cur.execute("SELECT account_id FROM account_identities WHERE kind=%s AND value=%s", (kind, value))
            owner = cur.fetchone()["account_id"]
            if owner != account_id:
                raise IdentityTaken(f"{kind} déjà lié à un autre compte")

    def identities_of(self, account_id: str, kind: str) -> list[str]:
        with self._conn() as conn:
            rows = conn.execute("SELECT value FROM account_identities WHERE account_id=%s AND kind=%s ORDER BY value",
                                (account_id, kind)).fetchall()
        return [r["value"] for r in rows]

    def account_for_identity(self, kind: str, value: str) -> Account | None:
        from nokker.store.conn import set_lookup_key

        with self._conn() as conn:
            ident = conn.execute("SELECT account_id FROM account_identities WHERE kind=%s AND value=%s",
                                 (kind, str(value))).fetchone()
            if ident is None:
                return None
            set_lookup_key(conn, ident["account_id"], local=True)
            row = conn.execute("SELECT * FROM accounts WHERE id=%s AND status='active'",
                               (ident["account_id"],)).fetchone()
        return self._acc(row)

    def account_for_tenant(self, tenant_id: str) -> Account | None:
        from psycopg.rows import dict_row

        from nokker.store.conn import connect_tenant

        if not tenant_id:
            return None
        with connect_tenant(self.dsn, tenant_id, row_factory=dict_row) as conn:
            return self._acc(conn.execute("SELECT * FROM accounts WHERE tenant_id=%s AND status='active'",
                                          (tenant_id,)).fetchone())


__all__ = ["Account", "IdentityTaken", "KINDS", "MemoryTenancy", "PgTenancy", "Tenancy"]
