"""Nombre de comptes DISTINCTS par jour, par événement de plafond : refusés par chaque règle (`limits:hard_turns_per_day`,
`limits:calls_per_day`, foyer…), passés à 80 % d'un plafond. NOMBRES seulement, jamais un identifiant : un compte n'est gardé
que sous une empreinte HMAC salée tronquée, le temps de compter « distinct » (purge à J+2). Lisible par la console
(`GET /admin/v1/usage/summary`) et par l'alerting ; personne ne garde les journaux du noyau de la bêta.

Jamais d'exception vers un tour : un compteur en panne ne coupe ni ne refuse rien."""
from __future__ import annotations

import hashlib
import hmac
import logging
import time
import os
import secrets
import threading
from datetime import date, timedelta
from typing import Any

logger = logging.getLogger("nokker.usage_stats")

KEEP_DAYS = 2
WARN_RATIO = 0.8
SALT_ENV = "NOKKER_USAGE_SALT"


_PROCESS_SALT = secrets.token_bytes(32)
_DB_SALT: bytes | None = None


def load_salt(dsn: str) -> None:
    """Charge le sel CRÉÉ par la migration (table `usage_salt`, 32 octets aléatoires, une ligne) : jamais affiché ni journalisé. La base
    porte déjà les comptes en clair ailleurs ; garder le sel avec elle ne fait rien perdre, et personne n'a un secret à poser.
    `NOKKER_USAGE_SALT` reste une SURCHARGE facultative. Base illisible : le sel de processus (un redémarrage recompte, jamais un trou)."""
    global _DB_SALT
    try:
        import psycopg

        with psycopg.connect(dsn, autocommit=True) as conn:
            row = conn.execute("SELECT salt FROM usage_salt WHERE id = 1").fetchone()
        _DB_SALT = bytes(row[0]) if row else None
    except Exception:  # noqa: BLE001
        logger.warning("sel du compteur d'usage illisible : sel de processus", exc_info=True)
        _DB_SALT = None


def _salt() -> bytes:
    raw = os.environ.get(SALT_ENV, "")
    return raw.encode() if raw else (_DB_SALT or _PROCESS_SALT)


def digest_with(salt: bytes, account: str) -> str:
    return hmac.new(salt, account.encode(), hashlib.sha256).hexdigest()[:16]


def digest(account: str) -> str:
    return digest_with(_salt(), account)


def refused_event(rule: str) -> str:
    return "refused:" + rule.removeprefix("limits:")


def warned_event(window: str) -> str:
    return "warned80:" + window


class UsageStats:
    """En mémoire ; `PgUsageStats` ci-dessous pour la base partagée avec la console."""

    def __init__(self) -> None:
        self._seen: dict[tuple[date, str], set[str]] = {}
        self._lock = threading.Lock()

    def record(self, day: date, event: str, account: str) -> None:
        with self._lock:
            self._seen.setdefault((day, event), set()).add(digest(account))
            for key in [k for k in self._seen if k[0] < day - timedelta(days=KEEP_DAYS)]:
                del self._seen[key]

    def summary(self, today: date, days: int = 2) -> dict[str, dict[str, int]]:
        out: dict[str, dict[str, int]] = {}
        with self._lock:
            for (d, event), who in sorted(self._seen.items()):
                if d > today - timedelta(days=days):
                    out.setdefault(d.isoformat(), {})[event] = len(who)
        return out


class PgUsageStats:
    def __init__(self, dsn: str) -> None:
        self.dsn = dsn
        self._purged: date | None = None
        load_salt(dsn)

    def _conn(self) -> Any:
        import psycopg

        return psycopg.connect(self.dsn, autocommit=True)

    def record(self, day: date, event: str, account: str) -> None:
        with self._conn() as conn:
            conn.execute("INSERT INTO usage_distinct (day, event, who) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
                         (day, event, digest(account)))
            if self._purged != day:
                conn.execute("DELETE FROM usage_distinct WHERE day < %s", (day - timedelta(days=KEEP_DAYS),))
                self._purged = day

    def summary(self, today: date, days: int = 2) -> dict[str, dict[str, int]]:
        out: dict[str, dict[str, int]] = {}
        with self._conn() as conn:
            for d, event, n in conn.execute("SELECT day, event, count(*) FROM usage_distinct WHERE day > %s "
                                            "GROUP BY day, event ORDER BY day, event", (today - timedelta(days=days),)):
                out.setdefault(d.isoformat(), {})[event] = int(n)
        return out


def note(stats: Any, day: date, event: str, account: str) -> None:
    """Enregistre sans jamais lever."""
    if stats is None or not account:
        return
    try:
        stats.record(day, event, account)
    except Exception:  # noqa: BLE001 — un compteur en panne ne refuse ni ne coupe rien
        logger.warning("compteur d'usage : écriture en échec", exc_info=True)
        return
    journal(stats, day)


JOURNAL_EVERY_S = 3600.0
journal_logger = logging.getLogger("nokker.tenancy.usage")
_now = time.time  # remplaçable par les tests


def journal_line(counts: dict[str, int]) -> str:
    """`quota-jour : refused[<règle>]=N … warned80[day]=N warned80[week]=N` : nombres du jour, JAMAIS un identifiant. Format stable
    (lu par l'alerting dans `kubectl logs`) : les règles refusées sont triées, `warned80[day]` et `warned80[week]` toujours présents."""
    parts = [f"refused[{e.split(':', 1)[1]}]={n}" for e, n in sorted(counts.items()) if e.startswith("refused:")]
    parts += [f"warned80[{w}]={counts.get('warned80:' + w, 0)}" for w in ("day", "week")]
    return "quota-jour : " + " ".join(parts)


def journal(stats: Any, day: date) -> None:
    """Une ligne INFO quand un compteur change, au plus une par heure ; plus une à la bascule de 12:00 UTC (la première écriture du
    nouveau jour émet d'abord le total FINAL de la veille). Jamais d'exception ; sans écriture, pas de ligne."""
    try:
        state = getattr(stats, "_journal", None) or {"at": float("-inf"), "day": day, "dirty": False}
        stats._journal = state
        if day != state["day"]:  # bascule : total final de la veille, puis on repart
            if state["dirty"]:
                journal_logger.info(journal_line(stats.summary(state["day"], 1).get(state["day"].isoformat(), {})))
            state.update(day=day, dirty=False, at=float("-inf"))
        state["dirty"] = True
        now = _now()
        if now - state["at"] >= JOURNAL_EVERY_S:
            state.update(at=now, dirty=False)
            journal_logger.info(journal_line(stats.summary(day, 1).get(day.isoformat(), {})))
    except Exception:  # noqa: BLE001
        logger.debug("journal d'usage en échec", exc_info=True)


def render_metrics(stats: Any, today: date) -> str:
    """Lignes Prometheus des comptes distincts du jour (page `/metrics` lue de l'intérieur du cluster) : nombres seulement."""
    try:
        day = stats.summary(today, 1).get(today.isoformat(), {}) if stats is not None else {}
    except Exception:  # noqa: BLE001 — la page de métriques ne tombe jamais pour un compteur
        return ""
    lines = ["# HELP nokker_usage_distinct_accounts Comptes distincts du jour par événement de plafond (refus par règle, passages à 80 %).",
             "# TYPE nokker_usage_distinct_accounts gauge"]
    for event, n in sorted(day.items()):
        kind, _, name = event.partition(":")
        lines.append(f'nokker_usage_distinct_accounts{{kind="{kind}",name="{name}"}} {int(n)}')
    return "\n".join(lines) + "\n"
