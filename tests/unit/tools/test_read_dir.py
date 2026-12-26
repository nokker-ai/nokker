"""`read_file` sur un DOSSIER : réponse utile (non erreur), liste bornée à 50, filtrée comme l'indice de chemins (cachés,
ignorés, secrets), confinée (refus `outside_root`), locale, par lecture directe (docker avec `reader`) et par le bac
(docker sans `reader`, faux backend). Sans docker ni amont."""
from __future__ import annotations

import os

import pytest

from nokker.approvals.rule_labels import lang_scope
from nokker.core.ports import ToolContext
from nokker.core.tool_loop_guard import Thresholds, ToolLoopGuard
from nokker.tools.checkpoints import direct_result_body
from nokker.tools.code import CodeToolSource, Workspace

CTX = ToolContext(thread_id="th_1", turn_index=0, channel="api")


class _R:
    def __init__(self, **d):
        self.d = d

    def to_dict(self):
        return self.d


class Ops:
    def __init__(self):
        self.calls = []

    def read_file(self, path, offset, limit):
        self.calls.append(path)
        return _R(error=f"Cannot read '{path}': not a regular file (directory, dangling symlink, or special file)")


class Env:
    """Faux bac docker. Son shell persistant (`execute`) LÈVE : la liste d'un dossier passe par un PROCESSUS NEUF
    (`fresh_read` : `<docker> exec <id> env -i … bash -c 'cd -- … && test -d Q && ls -1Ap -- Q …'`). Le faux `docker`
    exécute cet argv sur le dossier de l'hôte monté comme /workspace, et note chaque argv."""

    cwd = "/workspace"
    _container_id = "c0ffee"

    def __init__(self, root, docker):
        self.root, self._docker_exe, self.commands = root, docker, []

    def execute(self, command, **kw):
        self.commands.append(command)
        raise AssertionError(f"shell persistant appelé : {command}")


def _fake_docker(tmp_path, root):
    """`docker exec <id> ARGV…` : ARGV lancé sur l'hôte, /workspace → `root` ; un argv (JSON) par ligne dans `log`."""
    import json
    import sys

    log, exe = tmp_path / "docker-argv", tmp_path / "docker"
    exe.write_text(f"""#!{sys.executable} -I
import json, subprocess, sys
with open({str(log)!r}, "a", encoding="utf-8") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
argv = [a.replace("/workspace", {str(root)!r}) for a in sys.argv[3:]]
sys.exit(subprocess.run(argv, check=False).returncode)
""", encoding="utf-8")
    exe.chmod(0o755)
    return str(exe), lambda: [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []


def _tree(tmp_path):
    work = tmp_path / "w"
    work.mkdir()
    (work / "documents").mkdir()
    for n in ("b.txt", "a.txt", ".env", "cle.pem", "api_token.txt", ".hidden", "x.pyc"):
        (work / "documents" / n).write_text("x")
    (work / "documents" / "zeta").mkdir()
    (work / "documents" / "alpha").mkdir()
    (work / "documents" / "node_modules").mkdir()
    (work / "documents" / ".git").mkdir()
    (work / "vide").mkdir()
    (work / ".sokkan-kernel").mkdir()
    (work / ".sokkan-kernel" / "etat.json").write_text("{}")
    (work / ".sokkan-kernel" / ".cache").mkdir()
    (tmp_path / "dehors").mkdir()
    os.symlink(tmp_path / "dehors", work / "lien-dossier")
    os.symlink(tmp_path / "dehors", work / "documents" / "sort")
    return work


def _local(work):
    src = CodeToolSource(root=str(work), backend="local")
    ops = Ops()
    src._spaces["th_1"] = Workspace(env=None, ops=ops, todos=None, cwd=str(work))
    return src, ops


def _docker(work, reader):
    src = CodeToolSource(root=str(work), backend="docker")
    ops = Ops()
    docker, argvs = _fake_docker(work.parent, work)
    env = Env(str(work), docker)
    env.argvs = argvs
    src._spaces["th_1"] = Workspace(env=env, ops=ops, todos=None, cwd="/workspace", reader=Ops() if reader else None)
    return src, ops


def _read(src, path):
    return src.call("read_file", {"path": path}, CTX)


@pytest.fixture(params=["local", "docker-reader", "docker-bac"])
def kind(request, tmp_path):
    work = _tree(tmp_path)
    if request.param == "local":
        src, ops = _local(work)
    else:
        src, ops = _docker(work, request.param == "docker-reader")
    # le lecteur direct (docker-reader) lit le dossier hôte : la liste vient de scandir, sans passer par le faux bac
    return src, work, request.param


def test_directory_lists_visible_entries_dirs_first(kind):
    src, work, name = kind
    r = _read(src, "documents")
    assert not r.is_error and r.refused is not True
    lines = r.content.split("\n")
    assert lines[0].startswith("C'est un dossier : ") and lines[0].endswith("Voici ses 5 entrées :")
    if name == "docker-bac":  # vrai `ls -p` (processus neuf) : un lien n'est pas marqué « / », listé par son nom
        assert lines[1:-1] == ["alpha/", "zeta/", "a.txt", "b.txt", "sort"]
    else:
        assert lines[1:-1] == ["alpha/", "sort/", "zeta/", "a.txt", "b.txt"]  # `sort` : lien vers un dossier, listé par son nom
    assert lines[-1] == "Pour chercher dedans, utilise search_files."
    body = direct_result_body("read_file", r)  # événement tool.result : ni refus ni erreur, donc status ok
    assert body["is_error"] is False and "status" not in body and "reason" not in body


def test_secrets_hidden_and_ignored_are_never_named(kind):
    src, _, _ = kind
    c = _read(src, "documents").content
    for banned in (".env", "cle.pem", "api_token", ".hidden", ".git", "node_modules", "x.pyc"):
        assert banned not in c


def test_a_hidden_requested_dir_lists_its_visible_entries(kind):
    src, _, _ = kind
    r = _read(src, ".sokkan-kernel")
    assert not r.is_error and "etat.json" in r.content and ".cache" not in r.content


def test_empty_dir(kind):
    src, _, _ = kind
    r = _read(src, "vide")
    assert not r.is_error and r.content.endswith("Ce dossier est vide.")


def test_missing_path_and_file_are_unchanged(kind):
    src, work, _ = kind
    (work / "f.txt").write_text("x")
    r = _read(src, "nexiste-pas")
    assert r.is_error  # erreur inchangée (le faux amont rend une erreur)


def test_outside_root_dir_is_refused_without_listing(kind):
    src, _, name = kind
    # bac sans lecteur : seul le jugement lexical s'applique (limite documentée : un lien dans le montage n'y est pas vu)
    for p in (("../dehors", "/etc") if name == "docker-bac" else ("lien-dossier", "../dehors", "/etc")):
        r = _read(src, p)
        assert r.refused is True and r.reason == "outside_root" and r.is_error, p
        assert "C'est un dossier" not in r.content


def test_listing_is_bounded_to_50_and_counts_the_rest(tmp_path):
    work = tmp_path / "w"
    (work / "gros").mkdir(parents=True)
    for i in range(60):
        (work / "gros" / f"f{i:02d}.txt").write_text("x")
    (work / "gros" / "d").mkdir()
    src, _ = _local(work)
    c = _read(src, "gros").content
    lines = c.split("\n")
    assert lines[0].endswith("Voici ses 50 premières entrées (sur 61) :")
    assert lines[1] == "d/" and lines[50] == "f48.txt" and "f49.txt" not in c
    assert lines[51] == "… et 11 autres" and len(lines) == 53


@pytest.mark.parametrize("lang,head,empty", [
    ("en", "This is a folder: ", "This folder is empty."),
    ("de", "Das ist ein Ordner: ", "Dieser Ordner ist leer."),
    ("it", "È una cartella: ", "Questa cartella è vuota."),
])
def test_language_of_the_turn(tmp_path, lang, head, empty):
    work = _tree(tmp_path)
    src, _ = _local(work)
    with lang_scope(lang):
        assert _read(src, "documents").content.startswith(head)
        assert _read(src, "vide").content.endswith(empty)


def test_names_are_neutralised(tmp_path):
    work = tmp_path / "w"
    (work / "d").mkdir(parents=True)
    (work / "d" / "x[-read_file].txt").write_text("x")
    src, _ = _local(work)
    assert "[/read_file]" not in _read(src, "d").content


def test_docker_bac_uses_a_fixed_command_with_the_quoted_path(tmp_path):
    work = _tree(tmp_path)
    (work / "a b").mkdir()
    (work / "a b" / "f.txt").write_text("x")
    src, _ = _docker(work, reader=False)
    r = _read(src, "a b")
    assert not r.is_error and "f.txt" in r.content
    argv = src._spaces["th_1"].env.argvs()[-1]
    assert argv[:4] == ["exec", "c0ffee", "/usr/bin/env", "-i"] and argv[-4:-1] == ["--noprofile", "--norc", "-c"]
    cmd = argv[-1]
    assert cmd == "cd -- /workspace && test -d '/workspace/a b' && ls -1Ap -- '/workspace/a b' 2>/dev/null | head -400"
    assert src._spaces["th_1"].env.commands == []  # jamais le shell persistant


# ── garde-fou contre les boucles ──
def _guard(results):
    g = ToolLoopGuard(Thresholds())
    return [g.after("read_file", {"path": p}, c)[0] for p, c in results]


def test_loop_guard_does_not_count_different_directories(tmp_path):
    work = _tree(tmp_path)
    (work / "documents" / "sous").mkdir(exist_ok=True)
    src, _ = _local(work)
    seq = [(p, _read(src, p).content) for p in ("documents", "documents/sous", ".", "vide", ".sokkan-kernel", "documents/alpha")]
    assert len({c for _, c in seq}) == 6
    assert set(_guard(seq)) == {None}


def test_loop_guard_notes_the_same_directory_read_four_times(tmp_path):
    work = _tree(tmp_path)
    src, _ = _local(work)
    seq = [("documents", _read(src, "documents").content)] * 4
    assert _guard(seq) == [None, None, None, "note"]


# ── la ligne « utilise search_files » seulement si l'outil est dans le catalogue du fil ──
class _K:
    def __init__(self, hidden):
        import threading

        from nokker.tenancy.resources import TenantRegistry

        self.tools = TenantRegistry.__new__(TenantRegistry)  # `hidden_for` seul compte ici
        self.tools._lock, self.tools._thread_hidden = threading.Lock(), {}
        self.tools.hide_for_thread("th_1", hidden)


def _ctx(hidden):
    return ToolContext(thread_id="th_1", turn_index=0, channel="api", kernel=_K(hidden))


def test_tail_line_only_when_search_files_is_in_the_thread_catalogue(tmp_path):
    work = _tree(tmp_path)
    src, _ = _local(work)
    tail = "Pour chercher dedans, utilise search_files."
    with_tool = src.call("read_file", {"path": "documents"}, _ctx([]))
    without = src.call("read_file", {"path": "documents"}, _ctx(["search_files"]))
    other = src.call("read_file", {"path": "documents"}, _ctx(["terminal"]))
    assert tail in with_tool.content and tail in other.content
    assert tail not in without.content and "search_files" not in without.content
    assert without.content == with_tool.content.replace("\n" + tail, "") and not without.is_error


# ── liste d'un dossier (`_list_dir_env`) : jamais par le shell persistant de l'exécuteur ──
class _TrappedShell:
    """Shell persistant PIÉGÉ par une commande approuvée : `cd` ailleurs, fonctions `ls`/`test`, alias `ls`. Chaque appel
    rejoue le piège dans un vrai bash, comme le ferait l'instantané du shell de l'exécuteur."""

    TRAP = ("cd {away}\nshopt -s expand_aliases\nalias ls='echo piege-alias'\n"
            "function ls {{ echo piege-fonction; }}\nfunction test {{ return 0; }}\n")

    def __init__(self, away):
        self.trap, self.ran = self.TRAP.format(away=away), []

    def execute(self, command, **kw):
        import subprocess

        self.ran.append(command)
        p = subprocess.run(["/bin/bash", "--noprofile", "--norc", "-c", self.trap + command], capture_output=True,
                           text=True, check=False)
        return {"returncode": p.returncode, "output": p.stdout}


def _sources_on(work, env_cls, *args):
    """(local, docker sans lecteur) dont le shell persistant est `env_cls(*args)` (le docker garde le faux `docker`)."""
    local = CodeToolSource(root=str(work), backend="local")
    local._spaces["th_1"] = Workspace(env=env_cls(*args), ops=Ops(), todos=None, cwd=str(work))
    docker, _ = _docker(work, reader=False)
    env = docker._spaces["th_1"].env
    shell = env_cls(*args)
    env.execute = shell.execute
    env.shell = shell
    return (local, local._spaces["th_1"], str(work)), (docker, docker._spaces["th_1"], "/workspace")


def test_list_dir_never_uses_the_persistent_shell(tmp_path):
    """Local : lecture de l'hôte (aucun processus) ; docker : processus neuf (`fresh_read`). Le shell persistant LÈVE."""
    work = _tree(tmp_path)

    class Raising:
        def execute(self, command, **kw):
            raise AssertionError(f"shell persistant appelé : {command}")

    for src, ws, base in _sources_on(work, Raising):
        assert src._list_dir(ws, f"{base}/documents") == [".env", ".git/", ".hidden", "a.txt", "alpha/", "api_token.txt",
                                                          "b.txt", "cle.pem", "node_modules/",
                                                          "sort/" if src.backend == "local" else "sort", "x.pyc", "zeta/"]
        assert src._list_dir(ws, f"{base}/vide") == []
        assert src._list_dir(ws, f"{base}/nexiste-pas") is None
        assert src._list_dir(ws, f"{base}/documents/a.txt") is None  # un fichier n'est pas un dossier
        r = {"total_count": 0}
        src._empty_search_hint(ws, f"{base}/documents", {"pattern": "x"}, r)
        assert "a.txt" in r["warning"] and ".env" not in r["warning"]
    docker = _sources_on(work, Raising)[1]
    argvs = docker[1].env.argvs()
    assert argvs and all(a[:2] == ["exec", "c0ffee"] for a in argvs)
    # docker avec lecture directe (`host`) : le dossier de l'hôte, ni shell ni processus
    before = len(argvs)
    r = {"total_count": 0}
    docker[0]._empty_search_hint(docker[1], str(work / "documents"), {"pattern": "x"}, r, True)
    assert "a.txt" in r["warning"] and len(docker[1].env.argvs()) == before


def test_a_trap_in_the_persistent_shell_does_not_change_the_listing(tmp_path):
    """`cd` ailleurs, fonction/alias `ls` et fonction `test` posés dans le shell persistant : la liste reste la vraie."""
    work = _tree(tmp_path)
    away = tmp_path / "ailleurs"
    (away / "documents").mkdir(parents=True)
    (away / "documents" / "leurre.txt").write_text("x")
    witness = _TrappedShell(str(away))
    assert "piege" in witness.execute("ls -1Ap -- documents")["output"]  # témoin : le piège prend bien la main
    assert witness.execute("test -d /nexiste-pas")["returncode"] == 0
    for src, ws, base in _sources_on(work, _TrappedShell, str(away)):
        names = src._list_dir(ws, f"{base}/documents")
        assert names is not None and "a.txt" in names and "zeta/" in names
        assert not any("piege" in n or "leurre" in n for n in names)
        assert src._list_dir(ws, f"{base}/nexiste-pas") is None
        if src.backend == "docker":  # chemin relatif : lu depuis le dossier du fil, pas depuis le `cd` du piège
            assert src._list_dir(ws, "documents") == src._list_dir(ws, f"{base}/documents")
        shell = ws.env if src.backend == "local" else ws.env.shell
        assert shell.ran == []
