"""M1 macOS, partie « sans le Mac » : identité par bundle id, tables, touches, lock darwin, garde d'écran verrouillé, consentement.
Tout est testé contre un faux amont et un hôte `MACOS` aux sondes remplacées : rien ici ne prouve le comportement du vrai macOS (spike)."""
from __future__ import annotations

import dataclasses
import hashlib
import json
import re
import subprocess
from pathlib import Path

import pytest

from nokker.desktop import hostos as H
from nokker.desktop import policy as P
from nokker.desktop import texts_macos as TM
from nokker.desktop.node import AgentDesktop, Executor, Job, Jobs, NodeError, check_pin, health

from .fake_ad import FakeAD

ROOT = Path(__file__).resolve().parents[3]
LOCK = json.loads((ROOT / "deploy/desktop/agent-desktop.lock.json").read_text())
MAC = dataclasses.replace(H.MACOS, idle=lambda: 9.0, locked=lambda: False)


def _app_dir(tmp_path, bundle_id: str, name: str = "Thing") -> str:
    import plistlib

    d = tmp_path / "Applications" / f"{name}.app" / "Contents"
    (d / "MacOS").mkdir(parents=True)
    (d / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": bundle_id}))
    (d / "MacOS" / name).write_text("x")
    return str(d / "MacOS" / name)


# ── lock ──
@pytest.mark.parametrize("arch", ["aarch64", "x86_64"])
def test_lock_pins_the_darwin_tarball_and_both_binaries(arch):
    t = LOCK["tarballs"][f"darwin-{arch}"]
    assert t["url"].startswith("https://github.com/vercel-labs/agent-desktop/releases/download/v1.2.0/") and t["url"].endswith(f"{arch}-apple-darwin.tar.gz")
    assert re.fullmatch(r"[0-9a-f]{64}", t["sha256"])
    b = LOCK["binaries"][f"darwin-{arch}"]
    assert set(b) == {"agent-desktop", "agent-desktop-macos-helper"} and all(re.fullmatch(r"[0-9a-f]{64}", v) for v in b.values())


def test_lock_keeps_the_linux_pin_unchanged():
    assert LOCK["tarballs"]["linux-x86_64"]["sha256"] == "591ae7f4a38479dc045df97e27447c0c8b530441730ab6b990e27c813162af44"
    assert LOCK["binaries"]["linux-x86_64"]["agent-desktop"] == "da52a1eb2152cdc21b756ab20e6208d242da8062c73cd20bc8a8ae2a0384392c"


def test_the_helper_next_to_the_binary_is_pinned_too(tmp_path):
    import platform

    key = H.MACOS.pin_key(platform.machine())
    main, helper = tmp_path / "agent-desktop", tmp_path / "agent-desktop-macos-helper"
    main.write_bytes(b"a")
    helper.write_bytes(b"b")
    lock = {"binaries": {key: {"agent-desktop": hashlib.sha256(b"a").hexdigest(), "agent-desktop-macos-helper": hashlib.sha256(b"b").hexdigest()}}}
    check_pin(main, lock, H.MACOS)
    helper.write_bytes(b"evil")
    with pytest.raises(NodeError) as e:
        check_pin(main, lock, H.MACOS)
    assert e.value.code == "binary_mismatch" and e.value.detail["file"] == "agent-desktop-macos-helper"


# ── touches ──
def test_cmd_shortcuts_are_in_the_grammar_with_the_command_alias():
    assert P.parse_keys("cmd+s") == "cmd+s" and P.parse_keys("Command+S") == "cmd+s"
    assert P.parse_keys("cmd+shift+alt+z") == "cmd+shift+alt+z"


@pytest.mark.parametrize("keys", ["cmd+q", "cmd+shift+q", "cmd+opt+shift+q", "cmd+ctrl+q", "cmd+opt+esc", "cmd+space", "cmd+tab",
                                  "cmd+shift+delete", "cmd+shift+backspace", "cmd+ctrl+alt+x"])
def test_system_and_session_shortcuts_are_forbidden(keys):
    assert P.parse_keys(keys) is None


def test_cmd_backspace_is_a_deletion_and_cmd_return_is_a_send():
    assert P.keys_class(P.parse_keys("cmd+backspace")) is P.Effect.DESTRUCTIVE
    assert P.keys_class(P.parse_keys("cmd+delete")) is P.Effect.DESTRUCTIVE
    assert P.keys_class(P.parse_keys("cmd+return")) is P.Effect.SEND_EXTERNAL
    assert P.keys_class(P.parse_keys("cmd+s")) is P.Effect.WRITE


def test_a_linux_node_refuses_cmd_and_a_macos_node_accepts_it(tmp_path):
    jobs = Jobs(root=tmp_path / "run")
    jobs.sweep_all()
    for host, ok in ((H.LINUX, False), (MAC, True)):
        ex = Executor(ad=AgentDesktop(binary="ad", runner=FakeAD(), host=host), jobs=jobs, host=host)
        assert host.key_refused("cmd+s") is (not ok)
        assert ex.host.key_refused("ctrl+s") is False


# ── tables par bundle id ──
@pytest.mark.parametrize("bundle", [
    "com.apple.UserNotificationCenter", "com.apple.coreservices.uiagent", "com.apple.universalaccessauthwarn", "com.apple.tccd",
    "com.apple.SecurityAgent", "com.apple.loginwindow", "com.apple.systempreferences", "com.apple.keychainaccess",
    "com.apple.ActivityMonitor", "com.apple.DiskUtility", "com.apple.installer", "com.apple.SoftwareUpdate", "com.apple.MigrateAssistant",
    "com.apple.Console", "com.apple.Maps", "com.apple.Passbook", "com.1password.1password", "com.apple.Safari"])
def test_permanently_denied_bundles_stay_denied_even_when_the_person_lists_them(bundle):
    assert P.app_verdict(bundle, [bundle], terminal=True) == "app_denied"


def test_an_apple_bundle_outside_the_known_foreground_apps_is_denied():
    assert P.app_verdict("com.apple.somedaemon", ["com.apple.somedaemon"]) == "app_denied"
    assert P.app_verdict("com.apple.TextEdit", ["com.apple.TextEdit"]) is None
    assert P.app_verdict("com.apple.TextEdit", []) == "app_not_allowed"


@pytest.mark.parametrize("bundle", ["com.apple.Terminal", "com.googlecode.iterm2", "com.mitchellh.ghostty", "dev.warp.Warp-Stable",
                                    "net.kovidgoyal.kitty", "org.alacritty", "com.github.wez.wezterm"])
def test_macos_terminals_are_terminals_by_bundle_id(bundle):
    assert P.is_terminal(bundle)
    assert P.app_verdict(bundle, [bundle]) == "terminal_denied"  # drapeau terminal éteint : refusé comme sous Linux
    assert P.app_verdict(bundle, [bundle], terminal=True) is None


def test_enter_is_a_send_on_macos_except_in_the_calculator():
    assert P.enter_context_ok("com.apple.calculator", "", "", "") is True
    assert P.enter_context_ok("com.apple.TextEdit", "Untitled", "textfield", "", ["scrollarea"]) is False
    assert P.enter_context_ok("com.apple.Notes", "Save", "textfield", "", ["dialog:Save"]) is False


# ── identité ──
def _apps(*rows):
    return lambda: list(rows)


def test_identity_is_the_bundle_id_proved_by_the_executable_path_and_the_plist(tmp_path):
    exe = _app_dir(tmp_path, "com.example.thing")
    got = H.mac_identify(_apps({"pid": 7, "name": "Thing", "bundle_id": "com.Example.Thing"}), 7, "Thing",
                         exe_of=lambda pid: exe, roots=(str(tmp_path / "Applications") + "/",))
    assert got == "com.example.thing"


def test_a_claimed_bundle_that_the_plist_does_not_carry_is_not_an_identity(tmp_path):
    exe = _app_dir(tmp_path, "com.example.other")
    got = H.mac_identify(_apps({"pid": 7, "bundle_id": "com.apple.TextEdit"}), 7, "TextEdit",
                         exe_of=lambda pid: exe, roots=(str(tmp_path / "Applications") + "/",))
    assert got == ""  # un programme qui se dit TextEdit : ni le nom, ni le titre, ni la déclaration ne comptent


@pytest.mark.parametrize("bundle", ["com.apple.textedit.exe", "com.apple.textedit.bin", "com.apple.textedit.2", "com.bitwarden.desktop"])
def test_a_bundle_id_the_name_normalisation_would_change_is_not_an_identity(tmp_path, bundle):
    """`norm_app` retire `.exe`, `.bin`, `.desktop` et un numéro final : un bundle `com.apple.textedit.exe` se confondrait avec TextEdit."""
    exe = _app_dir(tmp_path, bundle)
    got = H.mac_identify(_apps({"pid": 7, "bundle_id": bundle}), 7, "x", exe_of=lambda p: exe, roots=(str(tmp_path / "Applications") + "/",))
    assert got == ""


@pytest.mark.parametrize("case", ["outside_roots", "no_exe", "unknown_pid", "not_in_app"])
def test_identity_fails_closed(tmp_path, case):
    exe = _app_dir(tmp_path, "com.example.thing")
    roots = (str(tmp_path / "Applications") + "/",)
    row = {"pid": 7, "bundle_id": "com.example.thing"}
    if case == "outside_roots":
        got = H.mac_identify(_apps(row), 7, "x", exe_of=lambda p: "/tmp/x/Thing.app/Contents/MacOS/Thing", roots=roots)
    elif case == "no_exe":
        got = H.mac_identify(_apps(row), 7, "x", exe_of=lambda p: None, roots=roots)
    elif case == "unknown_pid":
        got = H.mac_identify(_apps(row), 8, "x", exe_of=lambda p: exe, roots=roots)
    else:
        got = H.mac_identify(_apps(row), 7, "x", exe_of=lambda p: str(tmp_path / "Applications" / "tool"), roots=roots)
    assert got == ""


class MacAD(FakeAD):
    """Faux amont macOS : list-windows et list-apps ; refuse (échoue) `permissions --request` et `--guide`."""
    windows_rows: list[dict] = []
    apps_rows: list[dict] = []

    def __call__(self, argv, input=None, **kw):  # noqa: A002
        a = list(argv[1:])
        assert "--request" not in a and "--guide" not in a, f"appel interdit à l'amont : {a}"
        if a[:1] == ["list-windows"]:
            self.calls.append((list(argv), input, None))
            return subprocess.CompletedProcess(argv, 0, json.dumps({"ok": True, "data": {"windows": self.windows_rows}}), "")
        if a[:1] == ["list-apps"]:
            self.calls.append((list(argv), input, None))
            return subprocess.CompletedProcess(argv, 0, json.dumps({"ok": True, "data": {"apps": self.apps_rows}}), "")
        return super().__call__(argv, input=input, **kw)


def _mac_exec(tmp_path, ident, ad=None):
    jobs = Jobs(root=tmp_path / "run")
    jobs.sweep_all()
    host = dataclasses.replace(MAC, identify=lambda la, pid, name: ident(pid))
    ad = ad or MacAD()
    return Executor(ad=AgentDesktop(binary="ad", runner=ad, host=host), jobs=jobs, mode="session", host=host, sleep=lambda s: None), ad


def test_windows_are_listed_under_their_proved_bundle_id_and_unproved_ones_are_invisible(tmp_path):
    ex, ad = _mac_exec(tmp_path, lambda pid: {7: "com.apple.textedit"}.get(pid, ""))
    ad.windows_rows = [{"id": "w1", "app": "TextEdit", "title": "a", "pid": 7}, {"id": "w2", "app": "TextEdit", "title": "b", "pid": 99}]
    job = Job(id="j", home=str(tmp_path), used_at=0)
    out = ex._list_windows(job, {}, ("com.apple.textedit",), False, {})
    assert [w["window"] for w in out["windows"]] == ["w1"] and out["windows"][0]["app"] == "com.apple.textedit"
    assert "w2" not in job.windows  # le même nom affiché, sans preuve d'identité : jamais listée


def test_the_app_filter_is_applied_by_bundle_id_here_not_passed_by_name_to_the_cli(tmp_path):
    ex, ad = _mac_exec(tmp_path, lambda pid: {7: "com.apple.textedit", 8: "com.apple.notes"}[pid])
    ad.windows_rows = [{"id": "w1", "app": "TextEdit", "pid": 7}, {"id": "w2", "app": "Notes", "pid": 8}]
    out = ex._list_windows(Job(id="j", home=str(tmp_path), used_at=0), {"app": "com.apple.notes"},
                           ("com.apple.textedit", "com.apple.notes"), False, {})
    assert [w["window"] for w in out["windows"]] == ["w2"]
    assert not any("--app" in c[0] for c in ad.calls if c[0][1:2] == ["list-windows"])


# ── écran verrouillé ──
def test_a_locked_or_unreadable_screen_refuses_the_physical_gesture(tmp_path):
    job = Job(id="j", home="h", used_at=0)
    for locked, code in ((True, "screen_locked"), (None, "idle_unknown")):
        ex, _ = _mac_exec(tmp_path, lambda pid: "")
        ex.host = dataclasses.replace(ex.host, locked=lambda v=locked: v)
        with pytest.raises(NodeError) as e:
            ex._physical_gate(job)
        assert e.value.code == code
    ex, _ = _mac_exec(tmp_path, lambda pid: "")
    ex._physical_gate(job)  # déverrouillé et inactif : passe


# ── permissions : jamais `--request` ni `--guide` ──
def test_the_node_never_calls_permissions_request_or_guide(tmp_path):
    """Le faux amont échoue (assert) si l'une de ces options lui arrive : `health` et les lectures n'y touchent jamais."""
    ex, ad = _mac_exec(tmp_path, lambda pid: "com.apple.textedit")
    ad.windows_rows = [{"id": "w1", "app": "TextEdit", "pid": 7}]
    assert health(ex.ad)["desktop"] == "on"
    ex._list_windows(Job(id="j", home=str(tmp_path), used_at=0), {}, ("com.apple.textedit",), False, {})
    assert not any(c[0][1:2] == ["permissions"] for c in ad.calls)


def test_no_source_line_of_the_node_can_ask_the_os_for_a_permission():
    src = "".join(p.read_text() for p in (ROOT / "nokker/desktop").glob("*.py") if p.name != "hostos.py")
    assert '"--request"' not in src and '"--guide"' not in src and "'--request'" not in src and "'--guide'" not in src
    assert not re.search(r'["\']permissions["\']\s*,\s*["\']--', src)


def test_health_on_macos_tells_where_to_grant_it_and_that_an_update_can_stale_it():
    ad = FakeAD()
    ad.status = {"ok": True, "data": {"permissions": {"accessibility": {"state": "denied"}}, "supported_surfaces": ["window"]}}
    got = health(AgentDesktop(binary="ad", runner=ad, host=MAC))
    assert got == {"desktop": "degraded", "reason": "a11y_denied_macos"}
    assert "mise à jour" in TM.REASON_WORDS["a11y_denied_macos"] and "Nokker Desktop" in TM.REASON_WORDS["a11y_denied_macos"]
    assert health(AgentDesktop(binary="ad", runner=ad, host=H.LINUX))["reason"] == "a11y_denied"  # Linux : inchangé


# ── sondes macOS ──
def test_parse_ps_keeps_only_processes_with_a_terminal_and_the_real_path():
    out = "  10   1  10  10 ttys001 /bin/zsh\n  11  10  11  11 ??      /usr/libexec/helper\n  12  10  12  13 ttys001 /usr/bin/vim\n"
    kids = H.parse_ps(out)
    assert [(k.pid, k.comm, k.pgrp, k.tpgid, k.exe) for k in kids] == [(10, "zsh", 10, 10, "/bin/zsh"), (12, "vim", 12, 13, "/usr/bin/vim")]


def test_macos_children_are_the_terminals_own_processes(monkeypatch):
    out = "  10   1  10  10 ttys001 /Applications/Terminal.app/Contents/MacOS/Terminal\n  20  10  20  20 ttys001 /bin/zsh\n  30   1  30  30 ttys002 /bin/bash\n"
    monkeypatch.setattr(H.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, out, ""))
    assert [k.pid for k in H.MACOS.children(10, Path("/proc"))] == [20]


def test_macos_runtime_dir_and_env_are_private_to_the_user(monkeypatch):
    monkeypatch.setenv("TMPDIR", "/var/folders/xx/T/")
    assert H.MACOS.runtime_dir() == Path("/var/folders/xx/T/nokker-desktop")
    assert "DISPLAY" not in H.MACOS.env_keys and H.MACOS.paste_combo == "cmd+v"


# ── textes et consentement ──
TEXTS_SHA256 = "d6fead4b5087d57acce90476ef3a58d5164aca31ba433709a98ee3d09ca189c9"


def test_macos_texts_fingerprint_is_the_one_to_review():
    canon = json.dumps(TM.ALL_MACOS_TEXTS, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    assert hashlib.sha256(canon.encode("utf-8")).hexdigest() == TEXTS_SHA256


def test_consent_says_the_permission_covers_all_apps_and_that_nokker_never_grants_it():
    for t, all_, never_grants in ((TM.CONSENT, "TOUTES", "ne l'accorde jamais lui-même"), (TM.CONSENT_EN, "ALL", "never grants it itself")):
        assert "Nokker Desktop" in t and ("Accessibilité" in t or "Accessibility" in t)
        assert all_ in t and never_grants in t
        assert "Terminal" in t and ("jamais" in t or "never" in t)  # le Terminal n'y figure que pour dire qu'il ne la reçoit pas


def test_the_state_reason_read_by_the_model_gives_no_instruction_to_act_in_system_settings():
    r = TM.REASON_WORDS["a11y_denied_macos"]
    assert "la personne doit la retirer puis la remettre elle-même" in r
    assert "n'ouvre pas Réglages Système et n'y clique pas à sa place" in r


def _enroll_card(tmp_path, **body):
    from .test_desktop import FakeApprovals, NodeKey, build_desktop

    svc = build_desktop({"enabled": True}, tmp_path / "st")
    svc.approvals = FakeApprovals()
    key = NodeKey.spki(NodeKey(tmp_path / "k.pem").load())
    svc.enroll({"name": "bureau", "mode": "virtual", "public_key_spki": key, **body})
    return svc.approvals.cards[-1]


def test_the_enrollment_card_of_a_mac_carries_the_consent_in_both_languages(tmp_path):
    card = _enroll_card(tmp_path, platform="macos")
    assert TM.CONSENT in card.note and card.call.arguments["platform"] == "macos"
    assert card.call.arguments["card"]["notice_en"] == TM.CONSENT_EN


def test_the_enrollment_card_of_a_linux_desktop_has_no_macos_consent(tmp_path):
    card = _enroll_card(tmp_path)
    assert TM.CONSENT not in card.note and "platform" not in card.call.arguments
    assert "notice_en" not in card.call.arguments["card"]
    assert card.note == "Nokker pourra piloter les applis permises de ce bureau."  # la phrase d'avant, octet pour octet


def test_the_enrollment_header_has_its_english_version_on_every_system(tmp_path):
    for body in ({}, {"platform": "macos"}):
        assert _enroll_card(tmp_path, **body).call.arguments["card"]["note_en"] == "Nokker will be able to drive the allowed apps on this desktop."


def test_an_unknown_platform_is_refused(tmp_path):
    with pytest.raises(Exception) as e:
        _enroll_card(tmp_path, platform="windows")
    assert getattr(e.value, "status", 400) == 400


# ── emballage (fichiers de deploy/desktop/macos) ──
MAC_DEPLOY = ROOT / "deploy/desktop/macos"


def test_the_launchagent_and_app_plists_parse_and_carry_the_expected_identity():
    import plistlib

    la = plistlib.loads((MAC_DEPLOY / "ch.nokker.desktop.plist").read_bytes())
    assert la["Label"] == "ch.nokker.desktop" and la["RunAtLoad"] is True and la["LimitLoadToSessionType"] == "Aqua"
    assert la["EnvironmentVariables"]["NOKKER_DESKTOP_MODE"] == "session"  # jamais « virtual » sous macOS (pas de conteneur)
    info = plistlib.loads((MAC_DEPLOY / "Info.plist").read_bytes())
    assert info["CFBundleIdentifier"] == "ch.nokker.desktop" and info["CFBundleName"] == "Nokker Desktop"
    assert "ch.nokker.desktop" in P.DENIED_APPS  # le nœud ne se pilote pas lui-même


@pytest.mark.parametrize("script", ["install.sh", "uninstall.sh"])
def test_macos_scripts_are_valid_shell(script):
    assert subprocess.run(["bash", "-n", str(MAC_DEPLOY / script)], capture_output=True).returncode == 0


def test_install_verifies_against_the_lock_and_never_asks_for_the_permission():
    src = (MAC_DEPLOY / "install.sh").read_text()
    code = "\n".join(x for x in src.splitlines() if not x.lstrip().startswith("#"))
    assert "shasum -a 256" in code and "sha256 différent du lock" in code and "checksums.txt" not in code
    assert "--request" not in src and "--guide" not in src and "tccutil" not in src  # l'autorisation est accordée par la personne
    assert "codesign --force --sign - --identifier ch.nokker.desktop" in src


def test_uninstall_removes_the_permission_the_state_and_the_secrets():
    src = (MAC_DEPLOY / "uninstall.sh").read_text()
    assert "tccutil reset All ch.nokker.desktop" in src and 'rm -rf "$HOME/Applications/Nokker Desktop.app" "$SUPPORT"' in src
    assert "launchctl bootout" in src


def test_the_macos_requirements_are_pinned_by_version_and_sha256():
    text = (MAC_DEPLOY / "requirements-macos.txt").read_text()
    body = "\n".join(x for x in text.splitlines() if x.strip() and not x.lstrip().startswith("#")).replace(" \\\n", " ")
    reqs = body.splitlines()
    assert reqs and all(re.fullmatch(r"[A-Za-z0-9_.-]+==[0-9][0-9A-Za-z.]*( +--hash=sha256:[0-9a-f]{64})+", r.strip()) for r in reqs), reqs
    assert {r.split("==")[0].lower() for r in reqs} >= {"cryptography", "httpx", "httpcore", "anyio", "cffi", "typing_extensions"}  # fermeture complète


def test_install_installs_only_hashed_binary_wheels_and_only_on_apple_silicon():
    src = (MAC_DEPLOY / "install.sh").read_text()
    assert "--require-hashes --only-binary=:all:" in src and "Apple Silicon seulement" in src


def _compiled_launcher(tmp_path):
    import shutil

    cc = shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")
    if cc is None:
        pytest.skip("pas de compilateur C")
    out = tmp_path / "nokker-desktop"
    r = subprocess.run([cc, "-O2", "-Wall", "-Wextra", "-Werror", "-o", str(out), str(MAC_DEPLOY / "launcher.c")], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return out


def _fake_support(tmp_path, body):
    support = tmp_path / "support"
    py = support / "venv" / "bin" / "python"
    py.parent.mkdir(parents=True)
    py.write_text("#!/bin/sh\n" + body)
    py.chmod(0o755)
    return support


def test_the_compiled_launcher_runs_the_node_as_a_child_with_exactly_three_arguments_and_returns_its_exit_code(tmp_path):
    out = tmp_path / "args.txt"
    support = _fake_support(tmp_path, f'printf "%s\\n" "$@" > {out}\nexit 3\n')
    r = subprocess.run([str(_compiled_launcher(tmp_path))], env={"NOKKER_DESKTOP_SUPPORT": str(support), "PATH": "/usr/bin:/bin"})
    assert r.returncode == 3
    assert out.read_text().split("\n")[:-1] == ["-m", "nokker.desktop.node", "--state", f"{support}/state"]


def test_the_compiled_launcher_forwards_termination_to_the_node(tmp_path):
    import signal
    import time

    marker = tmp_path / "started"
    support = _fake_support(tmp_path, f'trap "exit 41" TERM\ntouch {marker}\nwhile true; do sleep 0.1; done\n')
    p = subprocess.Popen([str(_compiled_launcher(tmp_path))], env={"NOKKER_DESKTOP_SUPPORT": str(support), "PATH": "/usr/bin:/bin"})
    for _ in range(100):
        if marker.exists():
            break
        time.sleep(0.05)
    p.send_signal(signal.SIGTERM)
    assert p.wait(timeout=10) == 41  # le nœud a reçu le signal et sa sortie est rendue telle quelle


def test_the_compiled_launcher_refuses_a_missing_node_with_a_clear_code(tmp_path):
    r = subprocess.run([str(_compiled_launcher(tmp_path))], env={"NOKKER_DESKTOP_SUPPORT": str(tmp_path / "absent"), "PATH": "/usr/bin:/bin"},
                       capture_output=True, text=True)
    assert r.returncode == 71 and "lancement impossible" in r.stderr  # jamais un succès silencieux


def test_the_launcher_never_replaces_itself_by_exec():
    src = re.sub(r"/\*.*?\*/", "", (MAC_DEPLOY / "launcher.c").read_text(), flags=re.S)
    assert "execv" not in src and "execl" not in src and "posix_spawn(" in src and "waitpid" in src


def test_install_requires_python_3_14_like_the_core():
    code = _install_code()
    assert "sys.version_info >= (3, 14)" in code and "(3, 12)" not in code


def test_requirements_are_pinned_for_cp314_and_no_cp312_wheel_is_left():
    src = (MAC_DEPLOY / "requirements-macos.txt").read_text()
    assert "Python 3.14" in src and "cp312" not in src and "Python 3.12" not in src
    assert src.count("--hash=sha256:") >= 11  # cffi et cryptography ont une roue cp314 ou abi3 : jamais de compilation


def test_the_script_launcher_is_gone_and_install_has_no_script_fallback():
    assert not (MAC_DEPLOY / "launcher.sh").exists()
    code = _install_code()
    assert "launcher.sh" not in code and "command -v cc" in code and "die \"compilation de launcher.c impossible\"" in code


def test_install_says_the_node_only_starts_through_launchd():
    assert "QUE par launchd" in (MAC_DEPLOY / "install.sh").read_text()


def _install_code():
    src = (MAC_DEPLOY / "install.sh").read_text()
    return "\n".join(x for x in src.splitlines() if not x.lstrip().startswith("#"))


def _run_uninstall(tmp_path, tccutil_rc):
    home = tmp_path / "home"
    (home / "Applications" / "Nokker Desktop.app").mkdir(parents=True)
    (home / "Library" / "Application Support" / "nokker-desktop").mkdir(parents=True)
    (home / "Library" / "LaunchAgents").mkdir(parents=True)
    (home / "Library" / "LaunchAgents" / "ch.nokker.desktop.plist").write_text("x")
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    seen = tmp_path / "seen"
    (bin_ / "tccutil").write_text(f'#!/bin/bash\n[ -d "{home}/Applications/Nokker Desktop.app" ] && echo "app-present $*" > "{seen}" || echo "app-absent $*" > "{seen}"\nexit {tccutil_rc}\n')
    (bin_ / "launchctl").write_text("#!/bin/bash\nexit 0\n")
    for f in bin_.iterdir():
        f.chmod(0o755)
    r = subprocess.run(["bash", str(MAC_DEPLOY / "uninstall.sh")], env={"HOME": str(home), "PATH": f"{bin_}:/usr/bin:/bin"}, capture_output=True, text=True)
    return r, home, seen.read_text().strip()


def test_uninstall_resets_the_permission_while_the_app_is_still_installed(tmp_path):
    r, home, seen = _run_uninstall(tmp_path, 0)
    assert seen == "app-present reset All ch.nokker.desktop"  # mesuré : après la suppression de l'app, tccutil ne trouve plus le bundle id
    assert r.returncode == 0 and "autorisations" in r.stdout and not (home / "Applications" / "Nokker Desktop.app").exists()


def test_uninstall_does_not_claim_the_permission_is_gone_when_tccutil_fails(tmp_path):
    r, home, _ = _run_uninstall(tmp_path, 1)
    assert r.returncode == 2 and "l'autorisation n'a pas pu l'être" in r.stderr and "retiré (" not in r.stdout
    assert not (home / "Applications" / "Nokker Desktop.app").exists() and not (home / "Library" / "Application Support" / "nokker-desktop").exists()
