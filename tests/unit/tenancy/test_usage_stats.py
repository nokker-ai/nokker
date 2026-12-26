"""Comptes DISTINCTS par jour : refusés par règle, passés à 80 % ; nombres seulement, jamais un identifiant."""
from __future__ import annotations

import json
import re
from datetime import UTC, date, datetime, timedelta

from nokker.tenancy import usage_stats as us
from nokker.tenancy.context import INTERNAL_TENANT, tenant_scope
from nokker.tenancy.limits import MemoryUsage, TenantLimits

T = "tn_aaaaaaaaaaaa"
DAY = date(2026, 10, 28)


def rig(**kw):
    stats = us.UsageStats()
    now = [datetime(2026, 10, 28, 9, 0, tzinfo=UTC)]
    return TenantLimits(counter=MemoryUsage(), clock=lambda: now[0], stats=stats, **kw), stats


def today(stats):
    return stats.summary(DAY, 2).get("2026-10-27", {})  # fenêtre du jour : 12:00 UTC de la veille


def test_distinct_accounts_refused_by_the_safety_cap_are_counted_once_each():
    limits, stats = rig(turns_per_day=100, turns_per_week=100, hard_turns_per_day=2)
    with tenant_scope(T):
        for who in ("us_a", "us_b"):
            for _ in range(5):  # le même compte refusé 3 fois : UN compte
                limits.check_turn(who)
    assert today(stats)["refused:hard_turns_per_day"] == 2


def test_eighty_percent_counts_the_account_once_when_it_crosses():
    limits, stats = rig(turns_per_day=100, turns_per_week=1000, hard_turns_per_day=10)
    with tenant_scope(T):
        for _ in range(7):
            limits.check_turn("us_a")
        assert "warned80:day" not in today(stats)  # 7/10 : pas encore
        for _ in range(2):
            limits.check_turn("us_a")  # 8e et 9e : franchi, UN compte
            limits.check_turn("us_b")
    assert today(stats).get("warned80:day") == 1


def test_nothing_is_counted_for_the_internal_tenant_or_without_stats():
    limits, stats = rig(hard_turns_per_day=1)
    with tenant_scope(INTERNAL_TENANT):
        for _ in range(3):
            limits.check_turn("us_a")
    assert stats.summary(DAY, 3) == {}
    bare = TenantLimits(counter=MemoryUsage(), hard_turns_per_day=1)
    with tenant_scope(T):
        assert bare.check_turn("us_a") is None and bare.check_turn("us_a") is not None  # sans stats : comme avant


def test_a_failing_counter_never_changes_the_verdict():
    class Broken:
        def record(self, *a):
            raise RuntimeError("base injoignable")

    limits = TenantLimits(counter=MemoryUsage(), hard_turns_per_day=1, stats=Broken())
    with tenant_scope(T):
        assert limits.check_turn("us_a") is None
        assert limits.check_turn("us_a").rule == "limits:hard_turns_per_day"


def test_only_numbers_and_a_salted_digest_are_kept():
    limits, stats = rig(hard_turns_per_day=1)
    with tenant_scope(T):
        limits.check_turn("us_secretaccount")
        limits.check_turn("us_secretaccount")
    assert "us_secretaccount" not in json.dumps(stats.summary(DAY, 3)) and "us_secretaccount" not in repr(stats._seen)
    assert all(re.fullmatch(r"[0-9a-f]{16}", w) for who in stats._seen.values() for w in who)


def test_old_days_are_purged_after_two_days():
    stats = us.UsageStats()
    stats.record(DAY - timedelta(days=5), "refused:x", "a")
    stats.record(DAY, "refused:x", "a")
    assert list(stats.summary(DAY, 9)) == [DAY.isoformat()]


def test_the_salt_comes_from_the_environment(monkeypatch):
    monkeypatch.setenv(us.SALT_ENV, "sel-un")
    a = us.digest("us_a")
    monkeypatch.setenv(us.SALT_ENV, "sel-deux")
    assert us.digest("us_a") != a


def test_the_salt_comes_from_the_database_unless_overridden(monkeypatch):
    monkeypatch.delenv(us.SALT_ENV, raising=False)
    monkeypatch.setattr(us, "_DB_SALT", b"d" * 32)
    from_db = us.digest("alice")
    assert from_db == us.digest("alice") and len(from_db) == 16
    monkeypatch.setenv(us.SALT_ENV, "override")  # la surcharge facultative gagne
    assert us.digest("alice") != from_db
    monkeypatch.delenv(us.SALT_ENV)
    monkeypatch.setattr(us, "_DB_SALT", None)  # base illisible : sel de processus, jamais un plantage
    assert len(us.digest("alice")) == 16


def test_migration_creates_the_salt_once_and_never_replaces_it():
    import pathlib
    sql = pathlib.Path("nokker/store/migrations/108_usage_distinct.sql").read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS usage_salt" in sql and "ON CONFLICT (id) DO NOTHING" in sql and "gen_random_uuid" in sql


def test_metrics_lines_have_numbers_only():
    import datetime as dt

    class S:
        def summary(self, today, days):
            return {today.isoformat(): {"refused:turns_per_day": 3, "warned80:day": 2}}

    out = us.render_metrics(S(), dt.date(2026, 12, 23))
    assert 'kind="refused",name="turns_per_day"} 3' in out and 'kind="warned80",name="day"} 2' in out and "us_" not in out
    assert us.render_metrics(None, dt.date(2026, 12, 23)).count("\n") == 2


def test_journal_line_has_a_stable_format_and_no_identifier(caplog):
    import datetime as dt
    import logging
    import re

    clock = [1000.0]
    us._now = lambda: clock[0]
    try:
        s = us.UsageStats()
        day = dt.date(2026, 12, 23)
        with caplog.at_level(logging.INFO, logger="nokker.tenancy.usage"):
            us.note(s, day, "refused:turns_per_day", "alice@example.org")
            us.note(s, day, "refused:turns_per_day", "bob")
            us.note(s, day, "warned80:day", "alice@example.org")  # même heure : pas de seconde ligne
            lines = [r.getMessage() for r in caplog.records if r.name == "nokker.tenancy.usage"]
            assert lines == ["quota-jour : refused[turns_per_day]=1 warned80[day]=0 warned80[week]=0"]  # 1re écriture seule
            clock[0] += 3601
            us.note(s, day, "refused:household", "carol")
            lines = [r.getMessage() for r in caplog.records if r.name == "nokker.tenancy.usage"]
            assert lines[-1] == "quota-jour : refused[household]=1 refused[turns_per_day]=2 warned80[day]=1 warned80[week]=0"
            us.note(s, day, "warned80:day", "erin")  # changement non émis (même heure)...
            clock[0] += 5  # ...bascule : le total FINAL de la veille sort tout de suite, puis le nouveau jour émet sa 1re ligne
            us.note(s, day + dt.timedelta(days=1), "warned80:week", "dave")
        lines = [r.getMessage() for r in caplog.records if r.name == "nokker.tenancy.usage"]
        assert len(lines) == 4 and lines[2] == "quota-jour : refused[household]=1 refused[turns_per_day]=2 warned80[day]=2 warned80[week]=0"
        assert lines[3] == "quota-jour : warned80[day]=0 warned80[week]=1"
        pattern = re.compile(r"^quota-jour : (refused\[[a-z_]+\]=\d+ )*warned80\[day\]=\d+ warned80\[week\]=\d+$")
        assert all(pattern.match(x) for x in lines)
        text = " ".join(lines)
        assert not any(w in text for w in ("alice", "bob", "carol", "dave", "erin", "example.org", "@"))
    finally:
        import time
        us._now = time.time


def test_erase_finds_the_accounts_rows_with_the_same_digest_as_the_kernel(monkeypatch):
    """L'effacement d'un compte cherche `who` avec le MÊME HMAC que le noyau (sel de la table, ou surcharge d'environnement)."""
    from nokker.admin import erase

    class Conn:
        def __init__(self, salt):
            self.salt = salt

        def transaction(self):
            import contextlib
            return contextlib.nullcontext()

        def execute(self, sql, params=()):
            assert "usage_salt" in sql
            return self

        def fetchone(self):
            return None if self.salt is None else (self.salt,)

    monkeypatch.delenv(us.SALT_ENV, raising=False)
    assert erase._usage_who(Conn(b"s" * 32), "us_alice") == us.digest_with(b"s" * 32, "us_alice")
    assert erase._usage_who(Conn(b"s" * 32), "us_alice") != erase._usage_who(Conn(b"t" * 32), "us_alice")
    monkeypatch.setenv(us.SALT_ENV, "override")
    assert erase._usage_who(Conn(None), "us_alice") == us.digest_with(b"override", "us_alice")  # la surcharge gagne, sans lire la table
    monkeypatch.delenv(us.SALT_ENV)
    assert erase._usage_who(Conn(None), "us_alice") is None  # sel absent : None, JAMAIS d'exception (un effacement n'est pas bloquable)

    class Broken:
        def transaction(self):
            raise RuntimeError("table illisible")

    assert erase._usage_who(Broken(), "us_alice") is None


def test_erase_declares_the_two_tables():
    from nokker.admin import erase

    assert "usage_salt" in erase.UNSCOPED_OK and "usage_distinct" in erase._BY_KEY and "usage_distinct" not in erase.UNSCOPED_OK


def test_report_carries_the_not_erased_note():
    from nokker.admin.erase import USAGE_NOT_ERASED, Report

    r = Report(account_id="us_a", tenant_id="tn_a", email="a@b.test", devices=[])
    r.notes.append(USAGE_NOT_ERASED)
    assert "usage_distinct : non effacé (sel absent) : purge automatique à J+2" in r.render()
