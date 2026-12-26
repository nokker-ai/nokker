"""`PgApprovals` — backend `Approvals` Postgres (docs/APPROVALS.md §4, prod). Même logique de preuve que
`memory.InMemoryApprovals` (partagée dans `base.BaseApprovals`) ; ici, psycopg 3 + les tables de
`migrations/0001_approvals.sql`. Le secret TOTP est chiffré (Fernet) si `NOKKER_APPROVALS_ENC_KEY` est
posée dans l'environnement, stocké en clair sinon (limite documentée, docs/APPROVALS.md §3) — dans les
DEUX cas, aucune route de `nokker/api/server.py` ne le renvoie jamais."""
from __future__ import annotations

import os
import threading
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from psycopg.types.json import Jsonb

from nokker.approvals.base import BaseApprovals
from nokker.approvals.types import Device, Session
from nokker.core.ports import Approval
from nokker.store.conn import AdminConn, TenantConn, known_tenants, migrate

MIGRATION_SQL = (Path(__file__).parent / "migrations" / "0001_approvals.sql").read_text(encoding="utf-8")
# Marques des règles suggérées (docs/APPROVALS.md §7) : migration du store, rejouée aussi ici (après la table approvals).
SUGGESTIONS_SQL = (Path(__file__).parent.parent / "store" / "migrations"
                   / "047_approval_suggestions.sql").read_text(encoding="utf-8")
# Relecteur automatique (docs/APPROVALS.md §8) : colonne `auto_review` de la carte.
AUTO_REVIEW_SQL = (Path(__file__).parent.parent / "store" / "migrations"
                   / "051_approval_auto_review.sql").read_text(encoding="utf-8")
# Code stable du motif de la carte : colonne `reason_code` (nullable).
REASON_CODE_SQL = (Path(__file__).parent.parent / "store" / "migrations"
                   / "087_approval_reason_code.sql").read_text(encoding="utf-8")

# Statut `executing` : colonne `executing_at` (nullable).
EXECUTING_SQL = (Path(__file__).parent.parent / "store" / "migrations"
                 / "091_approval_executing.sql").read_text(encoding="utf-8")

# Cible lisible figée de la carte : colonne `target` (nullable).
TARGET_SQL = (Path(__file__).parent.parent / "store" / "migrations"
              / "095_approval_target.sql").read_text(encoding="utf-8")

# Journal des appareils et récupérations différées (docs/APPROVALS.md §3.1ter) : tables d'authentification, hors RLS.
DEVICE_COSIGN_SQL = (Path(__file__).parent.parent / "store" / "migrations"
                     / "098_device_cosign.sql").read_text(encoding="utf-8")

_ENC_KEY_ENV = "NOKKER_APPROVALS_ENC_KEY"


def _fernet_or_none():
    key = os.environ.get(_ENC_KEY_ENV, "").strip()
    if not key:
        return None
    from cryptography.fernet import Fernet

    return Fernet(key.encode("utf-8"))


def _enc_approval(a: Approval) -> dict[str, Any]:
    return {"id": a.id, "thread_id": a.thread_id, "turn_index": a.turn_index, "channel": a.channel,
            "tool_name": a.tool_name, "arguments": a.arguments, "args_sha256": a.args_sha256,
            "strength": a.strength, "rule": a.rule, "reason": a.reason, "advice": a.advice,
            "status": a.status, "created_at": a.created_at, "expires_at": a.expires_at,
            "decided_by": a.decided_by, "decided_via": a.decided_via, "decided_at": a.decided_at,
            "result_summary": a.result_summary, "error": a.error, "call_id": a.call_id,
            "auto_review": Jsonb(a.auto_review) if a.auto_review is not None else None,
            "reason_code": a.reason_code, "executing_at": a.executing_at, "target": a.target}


def _row_to_approval(row: tuple) -> Approval:
    (aid, thread_id, turn_index, channel, tool_name, arguments, args_sha256, strength, rule, reason, advice,
     status, created_at, expires_at, decided_by, decided_via, decided_at, result_summary, error, call_id,
     auto_review, reason_code, executing_at, target) = row
    return Approval(id=aid, thread_id=thread_id, turn_index=turn_index, channel=channel, tool_name=tool_name,
                    arguments=dict(arguments), reason_code=reason_code, args_sha256=args_sha256, strength=strength, rule=rule,
                    reason=reason or "", advice=advice, status=status, created_at=created_at,
                    expires_at=expires_at, decided_by=decided_by, decided_via=decided_via,
                    decided_at=decided_at, result_summary=result_summary, error=error, call_id=call_id,
                    auto_review=dict(auto_review) if auto_review else None, executing_at=executing_at, target=target)


_APPROVAL_COLUMNS = ("id, thread_id, turn_index, channel, tool_name, arguments, args_sha256, strength, rule, "
                    "reason, advice, status, created_at, expires_at, decided_by, decided_via, decided_at, "
                    "result_summary, error, call_id, auto_review, reason_code, executing_at, target")


@dataclass
class PgApprovals(BaseApprovals):
    dsn: str = ""

    def __post_init__(self) -> None:
        if not self.dsn:
            raise ValueError("PgApprovals requiert un DSN Postgres")
        migrate(self.dsn, MIGRATION_SQL, SUGGESTIONS_SQL, AUTO_REVIEW_SQL, REASON_CODE_SQL, EXECUTING_SQL, TARGET_SQL,
                DEVICE_COSIGN_SQL)  # en propriétaire, puis la RLS (nokker/store/conn.py)
        self._db = TenantConn(self.dsn)
        # Tables d'authentification (devices, sessions, totp_secrets, used_nonces) : hors RLS, lues AVANT de connaître
        # le locataire (verify_session, login_challenge, create_session). Même DSN, donc même rôle nokker_app, mais une
        # connexion à part qui ne porte jamais app.tenant_id ; filtrage par compte dans base.py.
        self._auth_db = AdminConn(self.dsn)  # même reconnexion à l'acquisition que `_db`, sans locataire
        self._lock = threading.Lock()
        self._fernet = _fernet_or_none()

    @property
    def _conn(self) -> Any:
        return self._db.get()  # app.tenant_id = locataire courant, reposé à chaque usage (NoTenant hors scope)

    @property
    def _auth(self) -> Any:
        return self._auth_db.get()

    def close(self) -> None:
        self._db.close()
        self._auth_db.close()

    # ─────────────────────── approbations ───────────────────────

    def _load_approval(self, approval_id: str) -> Approval | None:
        with self._lock, self._conn.cursor() as cur:
            cur.execute(f"SELECT {_APPROVAL_COLUMNS} FROM approvals WHERE id = %s", (approval_id,))
            row = cur.fetchone()
        return _row_to_approval(row) if row else None

    def _store_approval(self, approval: Approval) -> None:
        d = _enc_approval(approval)
        with self._lock, self._conn.cursor() as cur:
            cur.execute(
                "INSERT INTO approvals (id, thread_id, turn_index, channel, tool_name, arguments, args_sha256, "
                "strength, rule, reason, advice, status, created_at, expires_at, decided_by, decided_via, "
                "decided_at, result_summary, error, call_id, auto_review, reason_code, executing_at, target) "
                "VALUES (%(id)s, %(thread_id)s, %(turn_index)s, %(channel)s, %(tool_name)s, %(arguments)s, "
                "%(args_sha256)s, %(strength)s, %(rule)s, %(reason)s, %(advice)s, %(status)s, %(created_at)s, "
                "%(expires_at)s, %(decided_by)s, %(decided_via)s, %(decided_at)s, %(result_summary)s, %(error)s, %(call_id)s, "
                "%(auto_review)s, %(reason_code)s, %(executing_at)s, %(target)s) "
                "ON CONFLICT (id) DO UPDATE SET status=%(status)s, decided_by=%(decided_by)s, "
                "decided_via=%(decided_via)s, decided_at=%(decided_at)s, result_summary=%(result_summary)s, "
                "error=%(error)s, arguments=%(arguments)s, args_sha256=%(args_sha256)s, auto_review=%(auto_review)s, "
                "executing_at=%(executing_at)s",
                {**d, "arguments": Jsonb(d["arguments"])})

    def _list_pending_approvals(self, user: str | None) -> list[Approval]:
        with self._lock, self._conn.cursor() as cur:
            cur.execute(f"SELECT {_APPROVAL_COLUMNS} FROM approvals WHERE status = 'pending'")
            rows = cur.fetchall()
        return [_row_to_approval(r) for r in rows]

    def _interrupt_stale_rows(self, cutoff: float, exclude: frozenset[str] = frozenset()) -> list[Approval]:
        # UPDATE conditionnel : atomique (deux processus ne passent jamais la même carte), sous la RLS du locataire courant.
        with self._lock, self._conn.cursor() as cur:
            cur.execute("UPDATE approvals SET status = 'interrupted' WHERE status = 'executing' "
                        "AND COALESCE(executing_at, decided_at, created_at) < %s AND NOT (id = ANY(%s)) "
                        f"RETURNING {_APPROVAL_COLUMNS}", (cutoff, list(exclude)))
            rows = cur.fetchall()
        return [_row_to_approval(r) for r in rows]

    def tenants(self) -> list[str] | None:
        return known_tenants(self.dsn)

    def _list_history(self, since: float) -> list[Approval]:
        with self._lock, self._conn.cursor() as cur:
            cur.execute(f"SELECT {_APPROVAL_COLUMNS} FROM approvals WHERE created_at >= %s", (since,))
            rows = cur.fetchall()
        return [_row_to_approval(r) for r in rows]

    def _load_suggestion_marks(self, user: str) -> dict[str, dict]:
        with self._lock, self._conn.cursor() as cur:
            cur.execute('SELECT suggestion_id, state, rule, provenance, at FROM approval_suggestion_marks '
                        'WHERE "user" = %s', (user,))
            rows = cur.fetchall()
        return {sid: {"state": state, "rule": rule, "provenance": dict(prov or {}), "at": at}
                for sid, state, rule, prov, at in rows}

    def _store_suggestion_mark(self, suggestion_id: str, user: str, state: str, rule: str,
                               provenance: dict) -> None:
        with self._lock, self._conn.cursor() as cur:
            cur.execute('INSERT INTO approval_suggestion_marks ("user", suggestion_id, state, rule, provenance, at) '
                        "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (tenant_id, \"user\", suggestion_id) "
                        "DO UPDATE SET state = EXCLUDED.state, rule = EXCLUDED.rule, "
                        "provenance = EXCLUDED.provenance, at = EXCLUDED.at",
                        (user, suggestion_id, state, rule, Jsonb(provenance), self.clock()))

    def _append_event(self, approval_id: str, event_type: str, data: dict) -> None:
        with self._lock, self._conn.cursor() as cur:
            cur.execute("INSERT INTO approval_events (approval_id, event_type, data) VALUES (%s, %s, %s)",
                        (approval_id, event_type, Jsonb(data)))

    def _load_events(self, approval_id: str) -> list[tuple[str, dict]]:
        with self._lock, self._conn.cursor() as cur:
            cur.execute("SELECT event_type, data FROM approval_events WHERE approval_id = %s ORDER BY id",
                        (approval_id,))
            return [(t, dict(d or {})) for t, d in cur.fetchall()]

    # ─────────────────────── nonces ───────────────────────

    def _reserve_nonce(self, nonce: str, scope_id: str, exp: float) -> None:
        with self._lock, self._auth.cursor() as cur:
            cur.execute("INSERT INTO used_nonces (nonce, scope_id, exp, used) VALUES (%s, %s, %s, FALSE)",
                        (nonce, scope_id, exp))

    def _consume_nonce(self, nonce: str, scope_id: str) -> bool:
        with self._lock, self._auth.cursor() as cur:
            cur.execute(
                "UPDATE used_nonces SET used = TRUE "
                "WHERE nonce = %s AND scope_id = %s AND used = FALSE AND exp >= %s "
                "RETURNING nonce", (nonce, scope_id, self.clock()))
            return cur.fetchone() is not None

    # ─────────────────────── appareils ───────────────────────

    def _device_row_to_obj(self, row: tuple) -> Device:
        (did, code, user, name, pub, status, created_at, approved_at, approved_via, tg_id, kind) = row
        return Device(id=did, code=code, user=user, name=name, public_key_spki=pub, status=status,
                      created_at=created_at, approved_at=approved_at, approved_via=approved_via,
                      telegram_user_id=tg_id, kind=kind or "person")

    def _load_device(self, device_id: str) -> Device | None:
        with self._lock, self._auth.cursor() as cur:
            cur.execute('SELECT id, code, "user", name, public_key_spki, status, created_at, approved_at, '
                       'approved_via, telegram_user_id, kind FROM devices WHERE id = %s', (device_id,))
            row = cur.fetchone()
        return self._device_row_to_obj(row) if row else None

    def _load_device_by_code(self, code: str) -> Device | None:
        with self._lock, self._auth.cursor() as cur:
            cur.execute('SELECT id, code, "user", name, public_key_spki, status, created_at, approved_at, '
                       'approved_via, telegram_user_id, kind FROM devices WHERE code = %s', (code,))
            row = cur.fetchone()
        return self._device_row_to_obj(row) if row else None

    def _store_device(self, device: Device) -> None:
        with self._lock, self._auth.cursor() as cur:
            cur.execute(
                'INSERT INTO devices (id, code, "user", name, public_key_spki, status, created_at, approved_at, '
                'approved_via, telegram_user_id, kind) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) '
                'ON CONFLICT (id) DO UPDATE SET status=%s, approved_at=%s, approved_via=%s, kind=%s',
                (device.id, device.code, device.user, device.name, device.public_key_spki, device.status,
                 device.created_at, device.approved_at, device.approved_via, device.telegram_user_id, device.kind,
                 device.status, device.approved_at, device.approved_via, device.kind))

    def _list_devices(self, user: str | None) -> list[Device]:
        with self._lock, self._auth.cursor() as cur:
            if user is None:
                cur.execute('SELECT id, code, "user", name, public_key_spki, status, created_at, approved_at, '
                           'approved_via, telegram_user_id, kind FROM devices')
            else:
                cur.execute('SELECT id, code, "user", name, public_key_spki, status, created_at, approved_at, '
                           'approved_via, telegram_user_id, kind FROM devices WHERE "user" = %s', (user,))
            rows = cur.fetchall()
        return [self._device_row_to_obj(r) for r in rows]

    _REC_COLS = "id, device_id, \"user\", created_at, effective_at, state, ip, cancel_sha256"

    @staticmethod
    def _rec(row: tuple) -> dict[str, Any]:
        return {"id": row[0], "device_id": row[1], "user": row[2], "created_at": row[3], "effective_at": row[4],
                "state": row[5], "ip": row[6], "cancel_sha256": row[7]}

    def _store_recovery(self, rec: dict[str, Any]) -> None:
        with self._lock, self._auth.cursor() as cur:
            cur.execute(f"INSERT INTO device_recoveries ({self._REC_COLS}) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) "
                        "ON CONFLICT (id) DO UPDATE SET state = EXCLUDED.state",
                        (rec["id"], rec["device_id"], rec["user"], rec["created_at"], rec["effective_at"], rec["state"],
                         rec.get("ip", ""), rec["cancel_sha256"]))

    def _load_recovery(self, recovery_id: str) -> dict[str, Any] | None:
        with self._lock, self._auth.cursor() as cur:
            cur.execute(f"SELECT {self._REC_COLS} FROM device_recoveries WHERE id = %s", (recovery_id,))
            row = cur.fetchone()
        return self._rec(row) if row else None

    def _recoveries_of(self, user: str) -> list[dict[str, Any]]:
        with self._lock, self._auth.cursor() as cur:
            cur.execute(f'SELECT {self._REC_COLS} FROM device_recoveries WHERE "user" = %s ORDER BY created_at', (user,))
            rows = cur.fetchall()
        return [self._rec(r) for r in rows]

    def _recoveries_due(self, now: float) -> list[dict[str, Any]]:
        with self._lock, self._auth.cursor() as cur:
            cur.execute(f"SELECT {self._REC_COLS} FROM device_recoveries WHERE state = 'pending' AND effective_at <= %s", (now,))
            rows = cur.fetchall()
        return [self._rec(r) for r in rows]

    def _append_device_event(self, event: dict[str, Any]) -> None:
        with self._lock, self._auth.cursor() as cur:
            cur.execute('INSERT INTO device_events ("user", device_id, event, ip, detail, at) VALUES (%s,%s,%s,%s,%s,%s)',
                        (event["user"], event["device_id"], event["event"], event["ip"], event["detail"], event["at"]))

    def _device_events(self, user: str, limit: int) -> list[dict[str, Any]]:
        with self._lock, self._auth.cursor() as cur:
            cur.execute('SELECT event, device_id, ip, detail, at FROM device_events WHERE "user" = %s '
                        'ORDER BY at DESC, id DESC LIMIT %s', (user, int(limit)))
            rows = cur.fetchall()
        return [{"event": r[0], "device_id": r[1], "ip": r[2], "detail": r[3], "at": r[4], "user": user}
                for r in reversed(rows)]

    def _delete_device(self, device_id: str) -> None:
        conn = self._auth
        # RÉVOCATION : les sessions de cet appareil partent avec lui, dans UNE transaction (la connexion est en autocommit : sans
        # `transaction()` chaque ordre serait la sienne), sans clé étrangère ni migration ; celles des autres appareils du compte restent
        with self._lock, conn.transaction(), conn.cursor() as cur:
            # ORDRE : la ligne de l'appareil d'abord, ses sessions ensuite (même transaction : un lecteur voit les deux ou aucun ; et même
            # sans transaction, un `verify_session` qui lit entre les deux voit l'appareil ABSENT et refuse)
            cur.execute("DELETE FROM devices WHERE id = %s", (device_id,))
            cur.execute("DELETE FROM sessions WHERE device_id = %s", (device_id,))
        with self._sign_lock:
            self._sign_counts.pop(device_id, None)

    # Dernier `signCount` WebAuthn : colonne `devices.sign_count` (même table hors RLS que le reste de l'authentification,
    # même connexion `_auth`). Un appareil sans ligne ici (celui d'un compte lié, rendu par nokker.ai à `decide_remote`)
    # retombe sur le dictionnaire de la base : tenu par processus seulement.
    def _load_sign_count(self, device_id: str) -> int | None:
        with self._lock, self._auth.cursor() as cur:
            cur.execute("SELECT sign_count FROM devices WHERE id = %s", (device_id,))
            row = cur.fetchone()
        if row is None:
            return super()._load_sign_count(device_id)
        return int(row[0]) if row[0] is not None else None

    def _advance_sign_count(self, device_id: str, count: int) -> bool:
        with self._lock, self._auth.cursor() as cur:
            cur.execute("UPDATE devices SET sign_count = %s WHERE id = %s AND (sign_count IS NULL OR sign_count < %s) "
                        "RETURNING id", (count, device_id, count))
            if cur.fetchone() is not None:
                return True
            cur.execute("SELECT 1 FROM devices WHERE id = %s", (device_id,))
            known = cur.fetchone() is not None
        return False if known else super()._advance_sign_count(device_id, count)

    # ─────────────────────── TOTP ───────────────────────

    def _load_totp(self, user: str) -> tuple[str, int | None] | None:
        with self._lock, self._auth.cursor() as cur:
            cur.execute('SELECT secret, encrypted, last_step FROM totp_secrets WHERE "user" = %s', (user,))
            row = cur.fetchone()
        if row is None:
            return None
        secret, encrypted, last_step = row
        if encrypted and self._fernet is not None:
            secret = self._fernet.decrypt(secret.encode("utf-8")).decode("utf-8")
        return secret, last_step

    def _store_totp_secret(self, user: str, secret_b32: str) -> None:
        encrypted = self._fernet is not None
        stored = self._fernet.encrypt(secret_b32.encode("utf-8")).decode("utf-8") if encrypted else secret_b32
        with self._lock, self._auth.cursor() as cur:
            cur.execute(
                'INSERT INTO totp_secrets ("user", secret, encrypted, last_step) VALUES (%s, %s, %s, NULL) '
                'ON CONFLICT ("user") DO UPDATE SET secret = %s, encrypted = %s, last_step = NULL',
                (user, stored, encrypted, stored, encrypted))

    def _set_totp_last_step(self, user: str, step: int) -> None:
        with self._lock, self._auth.cursor() as cur:
            cur.execute('UPDATE totp_secrets SET last_step = %s WHERE "user" = %s', (step, user))

    # ─────────────────────── sessions ───────────────────────

    def _last_session_at(self, device_id: str) -> float | None:
        with self._lock, self._auth.cursor() as cur:
            cur.execute("SELECT max(created_at) FROM sessions WHERE device_id = %s", (device_id,))
            row = cur.fetchone()
        return float(row[0]) if row and row[0] is not None else None

    def verify_session(self, token: str) -> Session | None:
        """UNE requête (session + statut de son appareil) : le contrôle de révocation ne double pas les lectures de chaque requête."""
        with self._lock, self._auth.cursor() as cur:
            cur.execute('SELECT s.token, s."user", s.device_id, s.created_at, s.expires_at, d.status FROM sessions s '
                        'LEFT JOIN devices d ON d.id = s.device_id WHERE s.token = %s', (token,))
            row = cur.fetchone()
        if row is None or self.clock() > row[4] or row[5] is None or row[5] == "revoked":
            return None
        return Session(token=row[0], user=row[1], device_id=row[2], created_at=row[3], expires_at=row[4])

    def revoked_among(self, tokens: Iterable[str]) -> set[str]:
        """UNE requête pour tous les flux ouverts : les jetons dont la session et un appareil non révoqué existent encore sont VIVANTS, les
        autres sont révoqués. Une erreur de la base lève (l'appelant garde ses flux)."""
        wanted = sorted(set(tokens))
        if not wanted:
            return set()
        with self._lock, self._auth.cursor() as cur:
            cur.execute("SELECT s.token FROM sessions s JOIN devices d ON d.id = s.device_id "
                        "WHERE s.token = ANY(%s) AND d.status <> 'revoked'", (wanted,))
            alive = {r[0] for r in cur.fetchall()}
        return set(wanted) - alive

    def _store_session(self, session: Session) -> None:
        with self._lock, self._auth.cursor() as cur:
            cur.execute('INSERT INTO sessions (token, "user", device_id, created_at, expires_at) '
                       'VALUES (%s, %s, %s, %s, %s)',
                       (session.token, session.user, session.device_id, session.created_at, session.expires_at))

    def _load_session(self, token: str) -> Session | None:
        with self._lock, self._auth.cursor() as cur:
            cur.execute('SELECT token, "user", device_id, created_at, expires_at FROM sessions WHERE token = %s',
                       (token,))
            row = cur.fetchone()
        if row is None:
            return None
        return Session(token=row[0], user=row[1], device_id=row[2], created_at=row[3], expires_at=row[4])


__all__ = ["MIGRATION_SQL", "PgApprovals"]
