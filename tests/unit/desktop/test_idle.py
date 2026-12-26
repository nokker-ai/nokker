"""Inactivité X (garde du geste physique, B2b) : `xprintidle` si le binaire existe, sinon libXss ; illisible = None (refus)."""
from __future__ import annotations

import subprocess

from nokker.desktop import hostos as N


def test_falls_back_to_libxss_when_the_binary_is_missing(monkeypatch):
    def no_binary(*a, **k):
        raise FileNotFoundError("xprintidle")
    monkeypatch.setattr(N.subprocess, "run", no_binary)
    monkeypatch.setattr(N, "_idle_xss", lambda: 3.25)
    assert N.xprintidle() == 3.25


def test_binary_wins_when_present(monkeypatch):
    monkeypatch.setattr(N.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, "4500\n", ""))
    monkeypatch.setattr(N, "_idle_xss", lambda: 99.0)
    assert N.xprintidle() == 4.5


def test_unreadable_is_none_never_an_exception(monkeypatch):
    monkeypatch.setattr(N.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 1, "", "Can't open display"))

    def boom():
        raise OSError("pas d'écran")
    monkeypatch.setattr(N, "_idle_xss", boom)
    assert N.xprintidle() is None  # illisible : le geste physique est refusé (idle_unknown), jamais tenté à l'aveugle
