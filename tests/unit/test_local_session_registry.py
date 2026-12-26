"""Enregistrement des sessions locales sur disque (nokker/local/session_registry.py) : format versionné, 0600, écriture
atomique, aucune valeur d'en-tête d'amont, échec fermé sur fichier ou enregistrement illisible."""
from __future__ import annotations

import json
import logging
import os
import stat

import pytest

from nokker.ledger.session_budget import SessionBudgets
from nokker.local import session_registry as sr


def _rec(tid="th_reg1", cwd="/srv/projets/app", **over):
    rec = {"thread_id": tid, "cwd": cwd, "root": "/srv/projets", "opened_at": "2026-01-01T00:00:00+00:00",
           "deny_tools": ["terminal"], "memory": "off", "upstream_headers": None, "escalate": False,
           "budget": {"max_cost_chf": None, "max_cost_usd": None, "max_total_tokens": 1000}}
    rec.update(over)
    return rec


def test_without_a_path_nothing_is_written_and_nothing_is_blocked(tmp_path):
    reg = sr.SessionRegistry(None)
    reg.load()
    reg.put(_rec())
    assert reg.state == sr.OFF and not reg.blocked("th_reg1") and list(tmp_path.iterdir()) == []


def test_put_writes_a_versioned_0600_file_atomically(tmp_path, monkeypatch):
    path = tmp_path / sr.FILE_NAME
    reg = sr.SessionRegistry(path)
    reg.load()
    assert reg.state == sr.ABSENT and not path.exists()
    calls = []
    real_replace, real_fsync = os.replace, os.fsync
    monkeypatch.setattr(os, "fsync", lambda fd: calls.append("fsync") or real_fsync(fd))
    monkeypatch.setattr(os, "replace", lambda a, b: calls.append(("replace", os.path.dirname(a))) or real_replace(a, b))
    reg.put(_rec())
    assert calls[0] == "fsync" and calls[1] == ("replace", str(tmp_path))  # fsync du temporaire PUIS rename, même dossier
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    data = json.loads(path.read_text())
    assert data["version"] == sr.VERSION and data["threads"]["th_reg1"]["deny_tools"] == ["terminal"]
    assert [p.name for p in tmp_path.iterdir() if p.name.endswith(".tmp")] == []


def test_a_failed_write_leaves_the_previous_file_untouched(tmp_path, monkeypatch):
    path = tmp_path / sr.FILE_NAME
    reg = sr.SessionRegistry(path)
    reg.load()
    reg.put(_rec())
    before = path.read_bytes()

    def boom(fd):
        raise OSError("disque plein")

    monkeypatch.setattr(os, "fsync", boom)
    with pytest.raises(OSError):
        reg.put(_rec("th_reg2"))
    assert path.read_bytes() == before
    assert [p.name for p in tmp_path.iterdir() if p.name.endswith(".tmp")] == []


def test_upstream_record_keeps_names_and_closed_class_only():
    out = sr.upstream_record({"X-Gate-Session": "sess-val-1", "X-Gate-Org": "org-val-2", "X-Gate-Class": "confidential"})
    assert out == {"names": ["X-Gate-Class", "X-Gate-Org", "X-Gate-Session"], "class": "confidential"}
    opaque = sr.upstream_record({"X-Gate-Class": "tier-opaque-42"})
    assert opaque == {"names": ["X-Gate-Class"], "class": None}
    assert sr.upstream_record({}) is None


def test_reload_reads_records_and_reopen_clears_to_reopen(tmp_path):
    path = tmp_path / sr.FILE_NAME
    first = sr.SessionRegistry(path)
    first.load()
    first.put(_rec())
    again = sr.SessionRegistry(path)
    again.load()
    assert again.state == sr.OK and again.to_reopen() == ["th_reg1"] and again.cwd_of("th_reg1") == "/srv/projets/app"
    assert not again.blocked("th_reg1")
    again.put(_rec(deny_tools=[]))
    assert again.to_reopen() == [] and json.loads(path.read_text())["threads"]["th_reg1"]["deny_tools"] == []
    assert again.remove("th_reg1") and json.loads(path.read_text())["threads"] == {}
    assert not again.remove("th_reg1")


@pytest.mark.parametrize("field,value", [("memory", "maybe"), ("deny_tools", "terminal"), ("escalate", True),
                                         ("cwd", "relatif"), ("budget", {"max_total_tokens": -1}),
                                         ("upstream_headers", {"names": ["X-Gate-Session"], "class": "opaque"}),
                                         ("thread_id", "th_autre"), ("extra", 1)])
def test_one_bad_record_blocks_that_thread_only(tmp_path, caplog, field, value):
    path = tmp_path / sr.FILE_NAME
    bad = _rec("th_bad1", **{field: value})
    path.write_text(json.dumps({"version": 1, "threads": {"th_bad1": bad, "th_good1": _rec("th_good1")}}))
    os.chmod(path, 0o600)
    reg = sr.SessionRegistry(path)
    with caplog.at_level(logging.WARNING, logger="nokker.local.session_registry"):
        reg.load()
    assert reg.state == sr.OK
    assert reg.blocked("th_bad1") and reg.blocked("th_bad1/sa-x") and not reg.blocked("th_good1")
    assert not reg.blocked("th_plain1")  # un fil sans session n'est pas touché
    assert "th_bad1" not in reg.records() and "th_bad1" in reg.to_reopen()
    assert any("th_bad1" in r.getMessage() for r in caplog.records)
    if isinstance(value, str) and field != "thread_id":  # jamais la valeur lue dans le journal
        assert not any(value in r.getMessage() for r in caplog.records)
    reg.put(_rec("th_good1"))  # une autre écriture garde l'enregistrement invalide tel quel : le fil reste refusé au redémarrage
    assert json.loads(path.read_text())["threads"]["th_bad1"] == bad
    reg.put(_rec("th_bad1"))  # réouverture : le fil est de nouveau servi
    assert not reg.blocked("th_bad1")


@pytest.mark.parametrize("content", ["{pas du json", json.dumps({"version": 2, "threads": {}}),
                                     json.dumps({"threads": {}}), json.dumps([1])])
def test_unreadable_file_blocks_every_thread_until_reopened(tmp_path, caplog, content):
    path = tmp_path / sr.FILE_NAME
    path.write_text(content)
    os.chmod(path, 0o600)
    reg = sr.SessionRegistry(path)
    with caplog.at_level(logging.ERROR, logger="nokker.local.session_registry"):
        reg.load()
    assert reg.state == sr.UNREADABLE and len([r for r in caplog.records if r.levelno == logging.ERROR]) == 1
    assert reg.blocked("th_any1") and reg.blocked("th_plain1/sa-1")
    assert path.read_text() == content and len(list(tmp_path.iterdir())) == 1  # lecture seule au démarrage
    reg.put(_rec("th_any1"))  # première ouverture : le fichier illisible est mis de côté, un nouveau est écrit
    aside = [p for p in tmp_path.iterdir() if p.name.startswith(sr.FILE_NAME + ".corrupt-")]
    assert len(aside) == 1 and aside[0].read_text() == content
    assert list(json.loads(path.read_text())["threads"]) == ["th_any1"]
    assert not reg.blocked("th_any1") and reg.blocked("th_other1")  # les autres fils restent refusés dans ce processus


def test_group_writable_file_is_unreadable(tmp_path):
    path = tmp_path / sr.FILE_NAME
    path.write_text(json.dumps({"version": 1, "threads": {}}))
    os.chmod(path, 0o666)
    reg = sr.SessionRegistry(path)
    reg.load()
    assert reg.state == sr.UNREADABLE and reg.blocked("th_any1")


def test_budget_restore_is_memory_only_and_never_overrides(tmp_path):
    class Ledger:
        prices = None

        def fetch_calls(self, **_):
            return []

    file = tmp_path / "session-budgets.json"
    budgets = SessionBudgets(ledger=Ledger(), path=file)
    assert budgets.restore("th_b1", {"max_total_tokens": 500}) and not file.exists()
    assert budgets.public_limits_of("th_b1") == {"max_cost_chf": None, "max_cost_usd": None, "max_total_tokens": 500}
    budgets.set("th_b2", {"max_total_tokens": 10})
    assert not budgets.restore("th_b2", {"max_total_tokens": 9999})  # le fichier des plafonds fait foi
    assert budgets.limits_of("th_b2")["max_total_tokens"] == 10
