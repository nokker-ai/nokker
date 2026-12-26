"""`ssh_run` est présenté d'emblée (outil cœur) dès qu'un hôte valide est configuré ; sinon trouvé à la demande, comme avant."""
from __future__ import annotations

import os

from tests.unit.tools.test_ssh import HOSTS, _source


def _core(src) -> dict[str, bool]:
    return {s.name: s.core for s in src.specs()}


def test_ssh_run_is_core_when_a_host_is_configured_and_the_others_are_not(tmp_path):
    got = _core(_source(tmp_path))
    assert got["ssh_run"] is True
    assert [n for n, c in got.items() if c] == ["ssh_run"]  # un seul outil de plus dans le préfixe


def test_no_host_or_no_valid_host_keeps_ssh_run_on_demand(tmp_path):
    assert _core(_source(tmp_path, hosts="hosts: []\n"))["ssh_run"] is False
    assert _core(_source(tmp_path, hosts="hosts:\n  - name: x\n    address: 10.0.0.1\n"))["ssh_run"] is False  # role/key manquants
    src = _source(tmp_path)
    src.hosts_path.unlink()
    assert _core(src)["ssh_run"] is False


def test_the_inventory_is_reread_only_when_the_file_changes(tmp_path, monkeypatch):
    src = _source(tmp_path)
    import nokker.tools.ssh as mod

    calls = []
    real = mod.load_inventory
    monkeypatch.setattr(mod, "load_inventory", lambda p: calls.append(1) or real(p))
    for _ in range(5):
        assert _core(src)["ssh_run"] is True
    assert len(calls) == 1  # un tour = un appel de specs() : pas de relecture YAML à chaque tour
    src.hosts_path.write_text("hosts: []\n")
    os.utime(src.hosts_path, ns=(1, 1))
    assert _core(src)["ssh_run"] is False and len(calls) == 2


def test_explicit_core_flag_is_unchanged(tmp_path):
    src = _source(tmp_path, hosts="hosts: []\n")
    src.core = True
    assert all(_core(src).values())
    assert HOSTS  # le jeu d'hôtes du module d'origine reste celui des autres tests
