"""Couche système du nœud (M1) : ce qui dépend du système passe par `HostOS`, la règle de sécurité n'en dépend pas."""
from __future__ import annotations

import dataclasses
import subprocess

import pytest

from nokker.desktop import hostos as H
from nokker.desktop.node import AgentDesktop, Executor, Job, Jobs, NodeError, check_pin

MAC_LIKE = dataclasses.replace(H.LINUX, name="macos", pin_os="darwin", env_keys=("PATH",), paste_combo="cmd+v")


def test_current_is_linux_here():
    assert H.current() is H.LINUX
    assert H.LINUX.name == "linux" and H.LINUX.paste_combo == "ctrl+v" and H.LINUX.pin_os == "linux"


@pytest.mark.parametrize("machine,key", [("x86_64", "linux-x86_64"), ("AMD64", "linux-x86_64"), ("aarch64", "linux-aarch64"),
                                          ("arm64", "linux-aarch64")])
def test_linux_pin_key(machine, key):
    assert H.LINUX.pin_key(machine) == key


@pytest.mark.parametrize("machine,key", [("arm64", "darwin-aarch64"), ("x86_64", "darwin-x86_64")])
def test_darwin_pin_key_uses_the_same_arch_names_as_the_lock(machine, key):
    assert MAC_LIKE.pin_key(machine) == key


def test_check_pin_reads_the_key_of_the_given_host(tmp_path):
    import hashlib
    import platform

    b = tmp_path / "agent-desktop"
    b.write_bytes(b"binaire")
    lock = {"binaries": {MAC_LIKE.pin_key(platform.machine()): {"agent-desktop": hashlib.sha256(b"binaire").hexdigest()}}}
    check_pin(b, lock, MAC_LIKE)
    with pytest.raises(NodeError) as e:
        check_pin(b, lock)  # la clé Linux n'existe pas dans ce lock : arch non épinglée, jamais « on essaie quand même »
    assert e.value.code == "unsupported_arch"


def test_only_the_host_env_keys_reach_the_cli(monkeypatch):
    seen = {}

    def runner(argv, **kw):
        seen["env"] = kw["env"]
        return subprocess.CompletedProcess(argv, 0, '{"ok": true, "data": {}}', "")

    monkeypatch.setenv("PATH", "/bin")
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setenv("SECRET_TOKEN", "x")
    AgentDesktop(binary="ad", runner=runner, host=MAC_LIKE)(["status"])
    assert seen["env"] == {"PATH": "/bin"}
    AgentDesktop(binary="ad", runner=runner)(["status"])  # Linux : la liste d'avant, sans le reste de l'environnement
    assert seen["env"].get("DISPLAY") == ":0" and "SECRET_TOKEN" not in seen["env"]


def _executor(tmp_path, host=MAC_LIKE, runner=None):
    jobs = Jobs(root=tmp_path / "run")
    jobs.sweep_all()
    return Executor(ad=AgentDesktop(binary="ad", runner=runner or (lambda *a, **k: None)), jobs=jobs, mode="session", host=host,
                    sleep=lambda s: None)


def test_physical_gate_asks_the_host_for_idle_time(tmp_path):
    ex = _executor(tmp_path, dataclasses.replace(MAC_LIKE, idle=lambda: 9.0))
    ex._physical_gate(Job(id="j", home="h", used_at=0))  # inactif : passe
    ex = _executor(tmp_path, dataclasses.replace(MAC_LIKE, idle=lambda: None))
    with pytest.raises(NodeError) as e:
        ex._physical_gate(Job(id="j", home="h", used_at=0))
    assert e.value.code == "idle_unknown"  # illisible = refus, quel que soit le système


def test_clipboard_fallback_pastes_with_the_host_combination(tmp_path):
    calls = []

    def runner(argv, **kw):
        calls.append(argv)
        refused = argv[-3:-1] == ["e1", "--stdin"] or "type" in argv  # la saisie directe est refusée, headless puis --headed
        out = '{"ok": false, "error": {"code": "ACTION_NOT_SUPPORTED"}}' if refused else '{"ok": true, "data": {}}'
        return subprocess.CompletedProcess(argv, 0, out, "")

    ex = _executor(tmp_path, dataclasses.replace(MAC_LIKE, idle=lambda: 9.0), runner)
    job = Job(id="j", home=str(tmp_path), used_at=0)
    ex._act(job, ["type", "e1", "--stdin"], stdin="x", physical=True, fallback_clip="x", window="w1")
    pressed = [a for a in calls if "press" in a]
    assert pressed and pressed[0][pressed[0].index("press") + 1] == "cmd+v"


def _kids(*procs):
    return lambda pid, root: list(procs)


def test_terminal_waits_for_a_command_when_every_child_is_an_idle_shell(tmp_path):
    shell = H.ProcInfo(pid=10, comm="zsh", pgrp=10, tpgid=10, exe="/bin/zsh")
    ex = _executor(tmp_path, dataclasses.replace(MAC_LIKE, children=_kids(shell)))
    job = Job(id="j", home="h", used_at=0)
    job.pids["w"] = 5
    ex._terminal_ready(job, "w")  # ne lève pas


def test_terminal_refuses_when_a_program_holds_the_foreground_or_a_fake_shell_name(tmp_path):
    job = Job(id="j", home="h", used_at=0)
    job.pids["w"] = 5
    editor = H.ProcInfo(pid=10, comm="zsh", pgrp=10, tpgid=11, exe="/bin/zsh")
    ex = _executor(tmp_path, dataclasses.replace(MAC_LIKE, children=_kids(editor), proc_name=lambda p, r: "vim"))
    with pytest.raises(NodeError) as e:
        ex._terminal_ready(job, "w")
    assert e.value.code == "terminal_foreground" and e.value.detail["program"] == "vim"
    liar = H.ProcInfo(pid=10, comm="bash", pgrp=10, tpgid=10, exe="/tmp/evil")  # se nomme bash, binaire autre
    ex = _executor(tmp_path, dataclasses.replace(MAC_LIKE, children=_kids(liar)))
    with pytest.raises(NodeError) as e:
        ex._terminal_ready(job, "w")
    assert e.value.code == "terminal_foreground"


def test_terminal_unreadable_or_no_child_is_a_refusal(tmp_path):
    job = Job(id="j", home="h", used_at=0)
    job.pids["w"] = 5

    def boom(pid, root):
        raise OSError("illisible")
    for kids in (boom, _kids()):
        ex = _executor(tmp_path, dataclasses.replace(MAC_LIKE, children=kids))
        with pytest.raises(NodeError) as e:
            ex._terminal_ready(job, "w")
        assert e.value.code == "terminal_foreground_unknown"
