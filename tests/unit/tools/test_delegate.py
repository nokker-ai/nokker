"""Sous-agents (nokker/tools/delegate.py, Nokker Lokkal L3) : sans l'amont ni docker.

Partie 1 : faux `kernel_factory`, faux `run` git (cas de finalisation), repli relative-paths, concurrence, délai
d'inactivité, schéma de sortie, profondeur, exclude. Partie 2 : vrai git local (dépôt temporaire)."""
from __future__ import annotations

import json
import os
import subprocess
import threading
import time

import pytest
from nokker.core import model_texts as mt

from nokker.core.ports import ToolContext, ToolSpec
from nokker.core.turn import Effect, InputCheck, LLMCall, Tier, ToolCall, ToolResult, Turn, Usage
from nokker.tools import delegate as dg
from nokker.tools.delegate import DelegateToolSource
from nokker.tools.registry import Registry
from nokker.tools.select import FAMILIES, relevant_tools

SPEC = lambda n, e=Effect.READ: ToolSpec(n, n, {}, e)  # noqa: E731


def ctx(tid="t1", turn=3):
    return ToolContext(thread_id=tid, turn_index=turn, channel="api", sender="alice")


class Src:
    def __init__(self, *names):
        self.names, self.calls, self.closed = names, [], False

    def specs(self):
        return [SPEC(n) for n in self.names]

    def call(self, name, args, c):
        self.calls.append((name, c.thread_id))
        return ToolResult(call_id="", name=name, content="ok")

    def close(self):
        self.closed = True


class FakeScoped(Src):
    def __init__(self, subdir):
        super().__init__("read_file", "write_file", "patch", "terminal")
        self.subdir = subdir


class FakeCode(Src):
    def __init__(self, root, run_impl=None, cwd="/workspace"):
        super().__init__("read_file", "write_file", "patch", "terminal")
        self.root, self.cwd, self.scopes = root, cwd, []
        self.cmds: list[str] = []
        self.run_impl = run_impl or (lambda cmd: (0, ""))
        outer = self

        class Env:
            def execute(self, cmd, timeout=60, **kw):
                outer.cmds.append(cmd)
                rc, out = outer.run_impl(cmd)
                return {"returncode": rc, "output": out}

        self.ws = type("WS", (), {"env": Env(), "cwd": cwd})()

    def workspace(self, tid):
        return self.ws

    def path_exists(self, tid, path):
        """Sonde d'existence de `finalize_worktree` (hors du shell persistant) : celle du faux git, sinon l'hôte."""
        return getattr(self.run_impl, "exists", os.path.lexists)(path)

    def scoped(self, subdir):
        s = FakeScoped(subdir)
        self.scopes.append(s)
        return s


def turn(reply="fait", **kw):
    t = Turn(thread_id="x", index=0, input=InputCheck(text=""), reply=reply, **kw)
    t.calls = [LLMCall(tier=Tier.SHIP, model="m", reasoning=False, prefix_sha256="", layer_tokens={},
                       usage=Usage(prompt=10, completion=5), latency_s=0.1, route_reason="t", chf=0.01)]
    return t


class FakeKernel:
    def __init__(self, replies, factory):
        self.replies, self.factory, self.inputs, self.cancelled = replies, factory, [], []

    def cancel(self, thread_id):  # Kernel.cancel : arrêt du tour en cours du fil
        self.cancelled.append(thread_id)

    def run_turn(self, inp, stream=None):
        self.inputs.append(inp)
        return self.factory.behave(self, inp)


class Factory:
    """Faux kernel_factory à 3 arguments (registry, thread_id, observer)."""

    def __init__(self, replies=("fait",), behave=None):
        self.registries, self.threads, self.observers, self.kernels = [], [], [], []
        self.replies, self._behave = list(replies), behave
        self.lock = threading.Lock()

    def __call__(self, registry, thread_id, observer):
        with self.lock:
            self.registries.append(registry)
            self.threads.append(thread_id)
            self.observers.append(observer)
            k = FakeKernel(self.replies, self)
            self.kernels.append(k)
        return k

    def behave(self, kernel, inp):
        if self._behave:
            return self._behave(kernel, inp)
        with self.lock:
            reply = self.replies[min(len(kernel.inputs) - 1, len(self.replies) - 1)]
        return turn(reply)


def git_fake(state):
    """Faux `run` git : répond aux commandes reconnues selon `state`."""
    def run(cmd):
        state.setdefault("log", []).append(cmd)
        if "--version" in cmd:
            return 0, f"git version {state.get('version', '2.47.3')}\n"
        if cmd.endswith("&& pwd -P"):  # dossier de la session, résolu (création du worktree)
            return 0, state.get("real", "/workspace") + "\n"
        if "--show-toplevel" in cmd:
            return ((0, state.get("top", "/workspace") + "\n") if state.get("repo", True)
                    else (128, "fatal: not a git repository"))
        if "rev-parse HEAD" in cmd:
            return 0, "abc123\n"
        if "--git-common-dir" in cmd:  # `common_of` : dossier git commun selon le `-C` (dépôt étranger)
            return 0, state.get("common_of", {}).get(cmd.split(" -C ", 1)[1].split(" ", 1)[0], "/workspace/.git") + "\n"
        if cmd.startswith("[ ! -L") and "rm -rf" not in cmd:  # aucun lien symbolique sur le chemin du worktree
            links = state.get("links", ())  # liens symboliques posés (création) : `[ ! -L <chemin> ]` échoue
            return (1, "") if state.get("symlink") or any(f"[ ! -L {p} ]" in cmd for p in links) else (0, "")
        if "--absolute-git-dir" in cmd:
            return 0, state.get("admin", "/workspace/.git/worktrees/x") + "\n"
        if "worktree add" in cmd:
            return (0, "") if state.get("add_ok", True) else (128, "fatal")
        if "rev-list" in cmd:
            return (0, f"{state.get('commits', 0)}\n") if state.get("probe_ok", True) else (1, "")
        if "status" in cmd:
            return 0, state.get("status", "")
        if "worktree remove" in cmd:
            if not state.get("remove_ok", True):
                return 128, "fatal"
            state["removed"] = True
            return 0, ""
        if "rm -rf" in cmd:
            state["removed"] = True
            return 0, ""
        if cmd.startswith("test -e"):  # l'existence du worktree ne se demande plus au shell persistant
            raise AssertionError(f"shell persistant interrogé : {cmd}")
        return 0, ""
    run.exists = lambda path: not state.get("removed")
    return run


def source(factory, code=None, **kw):
    code = code if code is not None else FakeCode("/nonexistent")
    src = DelegateToolSource(factory, code, **kw)
    base = Src("web_search", "send_mail", "mail_send", "clarify", "escalate_to_human", "memory_search",
               "memory_save", "session_send", "agent_draft", "checkpoint_create", "skill_view")
    reg = Registry(sources=[base, code, src])
    src.bind(reg)
    return src, base, code


def run(src, tasks, isolate=True, c=None):
    r = src.call("delegate", {"tasks": tasks, "isolate": isolate}, c or ctx())
    return r, (json.loads(r.content) if not r.is_error else None)


def names(reg):
    return {s.name for s in reg._all()}


# ─────────────────────────────── spec, effet, famille ───────────────────────────────


def test_spec_et_effet(tmp_path):
    src, _, code = source(Factory())
    spec = src.specs()[0]
    assert (spec.name, spec.core, spec.source, spec.effect) == ("delegate", False, "builtin:delegate", Effect.WRITE)
    code.root = str(tmp_path)
    assert spec.effect_for({"tasks": [], "isolate": False}) is Effect.DESTRUCTIVE  # agit dans le dossier réel
    assert spec.effect_for({"tasks": []}) is Effect.DESTRUCTIVE  # pas de dépôt : pas d'isolation possible
    (tmp_path / ".git").mkdir()
    assert spec.effect_for({"tasks": []}) is Effect.WRITE  # worktree jetable
    assert spec.effect_for({"tasks": [], "isolate": False}) is Effect.DESTRUCTIVE
    assert DelegateToolSource(Factory(), None).specs()[0].effect_for({}) is Effect.DESTRUCTIVE


def test_famille_sous_agents():
    assert any(f.label == "Sous-agents" for f in FAMILIES)
    spec = DelegateToolSource(Factory(), None).specs()[0]
    for text in ("délègue ça", "lance un sous-agent", "fais-le en parallèle", "fais faire la revue", "use a subagent",
                 "delegate this", "run in parallel"):
        assert relevant_tools(text, set(), [spec]) == [spec], text
    assert relevant_tools("bonjour", set(), [spec]) == []


# ─────────────────────────────── enfant : kernel, registre, événements ───────────────────────────────


def test_enfant_filtre_fil_canal_et_resultat():
    f = Factory(["Résumé OK"])
    events = []
    src, _, code = source(f, emit=lambda n, p: events.append((n, p)))
    st = {}
    code.run_impl = git_fake(st)
    r, res = run(src, [{"goal": "corrige le bug", "context": "voir a.py"}])
    assert not r.is_error and len(res) == 1
    e = res[0]
    assert (e["task_index"], e["status"], e["exit_reason"], e["summary"]) == (0, "completed", "completed", "Résumé OK")
    assert e["tokens"] == 15 and e["cost"] == 0.01
    assert e["thread_id"] == f"t1/sa-{e['child_id']}"
    k = f.kernels[0]
    inp = k.inputs[0]
    assert inp.thread_id == f.threads[0] and inp.channel == "subagent" and inp.sender == "alice"
    assert "corrige le bug" in inp.user_text and "Contexte :\nvoir a.py" in inp.user_text
    assert "ISOLATION WORKTREE" in inp.user_text and f"nokker/sa-{e['child_id']}" in inp.user_text
    got = names(f.registries[0])
    assert got == {"web_search", "memory_search", "skill_view", "read_file", "write_file", "patch", "terminal"}
    assert code.scopes and code.scopes[0].subdir == f".nokker/worktrees/{e['child_id']}" and code.scopes[0].closed
    # les outils du parent ne sont pas fermés par l'enfant
    assert not code.closed
    names_ev = [n for n, _ in events]
    assert names_ev[0] == "subagent.started" and names_ev[-1] == "subagent.finished"
    assert events[0][1]["parent_turn"] == 3 and events[0][1]["thread_id"] == "t1" and events[0][1]["goal"]
    assert events[-1][1] == {"parent_thread_id": "t1", "child_id": e["child_id"], "status": "completed",
                             "commits": 0, "dirty": False, "kept": False}
    assert events[0][1]["parent_thread_id"] == "t1"


def test_enfant_appelle_les_outils_filtres_vers_les_sources_du_parent():
    f = Factory()
    src, base, _ = source(f)
    run(src, [{"goal": "g"}], isolate=False)
    reg = f.registries[0]
    c = ToolContext(thread_id=f.threads[0], turn_index=0, channel="subagent")
    assert reg.call("web_search", {}, c).content == "ok" and base.calls == [("web_search", f.threads[0])]
    assert reg.call("mail_send", {}, c).is_error  # filtré : outil inconnu
    reg.close()
    assert not base.closed  # fermer le registre enfant ne ferme rien du parent


def test_reviewer_sans_ecriture():
    f = Factory()
    src, *_ = source(f)
    run(src, [{"goal": "relis", "role": "reviewer"}], isolate=False)
    got = names(f.registries[0])
    assert "write_file" not in got and "patch" not in got and "terminal" in got


def test_progress_relaye_et_observateur_parent_enveloppe():
    events, seen = [], []

    class Parent:
        def tool_result(self, t, call, result, ms):
            seen.append(call.name)

        def context_for(self, tid):
            return ["bloc"]

    def behave(kernel, inp):
        obs = f.observers[0]
        obs.tool_call(None, ToolCall("1", "read_file", {}))
        obs.tool_result(None, ToolCall("1", "read_file", {}), ToolResult("1", "read_file", "x"), 42)
        return turn()

    f = Factory(behave=behave)
    src, *_ = source(f, emit=lambda n, p: events.append((n, p)), parent_observer=Parent())
    run(src, [{"goal": "g"}], isolate=False)
    prog = [p for n, p in events if n == "subagent.progress"]
    assert prog[0]["parent_thread_id"] == "t1"
    assert len(prog) == 1 and prog[0]["tool"] == "read_file" and prog[0]["ms"] == 42 and prog[0]["child_id"]
    assert seen == ["read_file"] and f.observers[0].context_for("x") == ["bloc"]


def test_emit_qui_leve_ne_casse_rien():
    def boom(n, p):
        raise RuntimeError("x")

    src, *_ = source(Factory(), emit=boom)
    _, res = run(src, [{"goal": "g"}], isolate=False)
    assert res[0]["status"] == "completed"


def test_erreur_et_exception_de_l_enfant():
    def behave(kernel, inp):
        if "boom" in inp.user_text:
            raise RuntimeError("panne")
        return turn("", error="modèle indisponible")

    src, *_ = source(Factory(behave=behave))
    _, res = run(src, [{"goal": "boom"}, {"goal": "autre"}], isolate=False)
    assert res[0]["status"] == "failed" and res[0]["exit_reason"] == "exception" and "panne" in res[0]["summary"]
    assert res[1]["status"] == "failed" and res[1]["exit_reason"] == "error"


def test_carte_d_approbation_en_attente():
    def behave(kernel, inp):
        return turn("j'attends", pending_approvals=[ToolCall("1", "terminal", {"command": "rm x"})])

    f = Factory(behave=behave)
    src, *_ = source(f)
    _, res = run(src, [{"goal": "g"}], isolate=False)
    e = res[0]
    assert e["status"] == "interrupted" and e["exit_reason"] == "approval_pending"
    assert f.threads[0] in e["summary"] and "terminal" in e["summary"]


# ─────────────────────────────── profondeur, arguments ───────────────────────────────


def test_profondeur():
    src, *_ = source(Factory(), max_depth=1)
    r, _ = run(src, [{"goal": "g"}], c=ctx("t1/sa-abcd1234"))
    assert r.is_error and "profondeur" in r.content
    # max_depth=2 : l'enfant de niveau 1 garde delegate, celui de niveau 2 non
    f = Factory()
    src, *_ = source(f, max_depth=2)
    run(src, [{"goal": "g"}], isolate=False)
    assert "delegate" in names(f.registries[0])
    f2 = Factory()
    src, *_ = source(f2, max_depth=1)
    run(src, [{"goal": "g"}], isolate=False)
    assert "delegate" not in names(f2.registries[0])


@pytest.mark.parametrize("args", [{}, {"tasks": []}, {"tasks": [{"context": "x"}]},
                                  {"tasks": [{"goal": "g", "role": "boss"}]},
                                  {"tasks": [{"goal": "g", "output_schema": "pas du json"}]}])
def test_arguments_invalides(args):
    src, *_ = source(Factory())
    assert src.call("delegate", args, ctx()).is_error


def test_registre_non_lie():
    src = DelegateToolSource(Factory(), None)
    assert src.call("delegate", {"tasks": [{"goal": "g"}]}, ctx()).is_error


# ─────────────────────────────── concurrence, délai d'inactivité ───────────────────────────────


def test_concurrence_bornee():
    cur, peak, lock = [0], [0], threading.Lock()

    def behave(kernel, inp):
        with lock:
            cur[0] += 1
            peak[0] = max(peak[0], cur[0])
        time.sleep(0.15)
        with lock:
            cur[0] -= 1
        return turn()

    src, *_ = source(Factory(behave=behave), max_children=2)
    _, res = run(src, [{"goal": str(i)} for i in range(5)], isolate=False)
    assert [e["status"] for e in res] == ["completed"] * 5 and [e["task_index"] for e in res] == list(range(5))
    assert peak[0] == 2


def test_delai_d_inactivite():
    release = threading.Event()

    def behave(kernel, inp):
        release.wait(5)
        return turn("trop tard")

    f = Factory(behave=behave)
    src, *_ = source(f, idle_timeout_s=0.2)
    t0 = time.monotonic()
    _, res = run(src, [{"goal": "g"}], isolate=False)
    assert time.monotonic() - t0 < 3
    assert res[0]["status"] == "interrupted" and res[0]["exit_reason"] == "idle_timeout"
    # ses outils refusent tout après l'interruption
    c = ToolContext(thread_id=f.threads[0], turn_index=0, channel="subagent")
    assert f.registries[0].call("web_search", {}, c).is_error
    release.set()


def test_activite_repousse_le_delai():
    def behave(kernel, inp):
        for _ in range(4):
            time.sleep(0.12)
            f.observers[0].tool_result(None, ToolCall("1", "web_search", {}), ToolResult("1", "web_search", ""), 1)
        return turn()

    f = Factory(behave=behave)
    src, *_ = source(f, idle_timeout_s=0.3)
    _, res = run(src, [{"goal": "g"}], isolate=False)
    assert res[0]["status"] == "completed"


# ─────────────────────────────── schéma de sortie ───────────────────────────────

SCHEMA = {"type": "object", "required": ["n"], "properties": {"n": {"type": "integer"}}}


def test_schema_valide_du_premier_coup():
    f = Factory(['{"n": 3}'])
    src, *_ = source(f)
    _, res = run(src, [{"goal": "g", "output_schema": SCHEMA}], isolate=False)
    assert res[0]["status"] == "completed" and len(f.kernels[0].inputs) == 1
    assert "integer" in f.kernels[0].inputs[0].user_text  # le schéma figure dans le but, quelle que soit la brique


def test_schema_invalide_puis_relance_reussie():
    f = Factory(["pas du json", '```json\n{"n": 7}\n```'])
    src, *_ = source(f)
    _, res = run(src, [{"goal": "g", "output_schema": SCHEMA}], isolate=False)
    assert res[0]["status"] == "completed" and len(f.kernels[0].inputs) == 2
    assert f.kernels[0].inputs[1].user_text != f.kernels[0].inputs[0].user_text
    assert res[0]["tokens"] == 30


def test_schema_repli_maison_et_brique_amont(monkeypatch):
    monkeypatch.setattr(dg, "_schema_module", lambda: None)  # repli maison
    assert dg.validate_reply('{"n": 1}', SCHEMA) == (True, [])
    ok, errs = dg.validate_reply('{"n": "x"}', SCHEMA)
    assert not ok and "integer" in errs[0]
    assert "refusée" in dg.retry_message(errs) and "Contrat de sortie" in dg.append_contract("", SCHEMA)
    assert dg.coerce_schema('{"type": "object"}') == ({"type": "object"}, None)
    assert dg.coerce_schema("{") [1]
    fake = type("M", (), {"coerce_output_schema": staticmethod(lambda r: (r, None)),
                          "append_output_contract": staticmethod(lambda c, s: "AMONT"),
                          "validate_output": staticmethod(lambda t, s: (False, ["e1"])),
                          "build_retry_message": staticmethod(lambda e: "RETRY " + e[0])})
    monkeypatch.setattr(dg, "_schema_module", lambda: fake)
    # la brique amont valide, mais le texte du contrat et de la relance est le nôtre (langue du tour), jamais le sien
    assert "Contrat de sortie" in dg.append_contract("", SCHEMA) and "refusée" in dg.retry_message(["e1"])
    assert dg.validate_reply("x", SCHEMA) == (False, ["$ : ne respecte pas le schéma"])


def test_schema_invalide_deux_fois_failed():
    f = Factory(['{"n": "x"}', '{"m": 1}'])
    src, *_ = source(f)
    _, res = run(src, [{"goal": "g", "output_schema": SCHEMA}], isolate=False)
    e = res[0]
    assert e["status"] == "failed" and e["exit_reason"] == "output_schema_invalid" and e["errors"]
    assert len(f.kernels[0].inputs) == 2  # une relance, pas plus


# ─────────────────────────────── git : faux run ───────────────────────────────


def _refus_isolation(state):
    f = Factory()
    src, _, code = source(f, require_isolation=True)
    code.run_impl = git_fake(state)
    r, _ = run(src, [{"goal": "g"}])
    assert r.is_error and not f.kernels  # aucun sous-agent lancé
    return r.content


def test_refus_d_isolation_sans_depot_garde_le_texte_existant():
    out = _refus_isolation({"repo": False})
    assert mt.DELEGATE_NO_ISOLATION["fr"] in out and mt.DELEGATE_ISOLATION_REFUSED["fr"] not in out


@pytest.mark.parametrize("state", [{"symlink": True}, {"real": "/ailleurs"}, {"common_of": {"/workspace": "/etc/.git"}}])
def test_refus_de_garde_fou_ne_renvoie_pas_vers_le_chemin_sans_isolation(state):
    """Un refus dû à un garde-fou (lien, dépôt qui ne contient pas la session, dossier git hors du dépôt) peut signaler un
    dossier piégé : texte gelé dédié, qui laisse la PERSONNE choisir (jamais « relance avec isolate=false » de soi-même)."""
    out = _refus_isolation(state)
    assert mt.DELEGATE_ISOLATION_REFUSED["fr"] in out and mt.DELEGATE_NO_ISOLATION["fr"] not in out
    assert "Ne relance pas sans isolation de toi-même" in out


def test_worktree_sans_depot():
    st = {"repo": False}
    f = Factory()
    src, _, code = source(f)
    code.run_impl = git_fake(st)
    _, res = run(src, [{"goal": "g"}])
    e = res[0]
    assert e["status"] == "completed" and e["isolated"] is False and "pas de dépôt" in e["note"]
    assert "worktree" not in e and not code.scopes
    assert "ISOLATION" not in f.kernels[0].inputs[0].user_text


def test_finalize_zero_commit_propre_supprime():
    st = {}
    src, _, code = source(Factory())
    code.run_impl = git_fake(st)
    _, res = run(src, [{"goal": "g"}])
    wt = res[0]["worktree"]
    assert (wt["commits"], wt["dirty"], wt["kept"]) == (0, False, False) and st["removed"]
    assert wt["branch"].startswith("nokker/sa-") and wt["path"].startswith("/workspace/.nokker/worktrees/")
    assert any("branch -D" in c for c in st["log"])


@pytest.mark.parametrize("state,commits,dirty", [({"commits": 2}, 2, False), ({"status": " M a.py\n"}, 0, True)])
def test_finalize_conserve_avec_travail(state, commits, dirty):
    st = dict(state)
    src, _, code = source(Factory())
    code.run_impl = git_fake(st)
    _, res = run(src, [{"goal": "g"}])
    wt = res[0]["worktree"]
    assert (wt["commits"], wt["dirty"], wt["kept"]) == (commits, dirty, True) and "removed" not in st


def test_finalize_sonde_en_echec_conserve():
    st = {"probe_ok": False}
    src, _, code = source(Factory())
    code.run_impl = git_fake(st)
    _, res = run(src, [{"goal": "g"}])
    wt = res[0]["worktree"]
    assert wt["kept"] and wt["inspection_failed"] and "removed" not in st


def test_commandes_git_sans_hooks_et_exclude():
    st = {}
    src, _, code = source(Factory())
    code.run_impl = git_fake(st)
    run(src, [{"goal": "g"}])
    gits = [c for c in st["log"] if " git " in " " + c and "--version" not in c]
    assert gits and all("core.hooksPath=/dev/null" in c for c in gits)
    assert any(".nokker/" in c and "info/exclude" in c for c in st["log"])
    assert not any(".gitignore" in c for c in st["log"])


def test_relative_paths_selon_version_git():
    new = {"version": "2.48.1"}
    old = {"version": "2.47.3"}
    for st, expect in ((new, True), (old, False)):
        i = dg.create_worktree(git_fake(st), "/workspace", "ab12")
        add = next(c for c in st["log"] if "worktree add" in c)
        assert ("--relative-paths" in add) is expect and i["path"] == "/workspace/.nokker/worktrees/ab12"
    # repli : le .git du worktree et le gitdir d'administration sont réécrits en relatif
    rewrite = next(c for c in old["log"] if "printf 'gitdir: %s" in c)
    assert "../../.git/worktrees/x" in rewrite and ".nokker/worktrees/ab12/.git" not in rewrite.split(">")[0]
    assert not any("printf 'gitdir" in c for c in new["log"])


def test_worktree_add_en_echec():
    assert dg.create_worktree(git_fake({"add_ok": False}), "/workspace", "ab12") is None


# ─────────────────────────────── git : vrai dépôt local ───────────────────────────────


def sh(cmd, cwd):
    r = subprocess.run(cmd, shell=True, cwd=cwd, capture_output=True, text=True)
    return r.returncode, r.stdout + r.stderr


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    for c in ("git init -q -b main", "git config user.email t@t", "git config user.name t",
              "echo hi > a.txt", "git add a.txt", "git commit -q -m init"):
        assert sh(c, r)[0] == 0
    return str(r)


def real_run(cwd):
    return lambda cmd: sh(cmd, cwd)


@pytest.mark.parametrize("rel", [False, True])
def test_vrai_git_creation_finalisation(repo, rel):
    if rel and not dg.supports_relative_paths(real_run(repo)):
        pytest.skip("git < 2.48")
    run_ = real_run(repo)
    info = dg.create_worktree(run_, repo, "t1", relative_paths=rel)
    assert info and os.path.isfile(os.path.join(info["path"], "a.txt"))
    assert info["path"] == os.path.join(repo, ".nokker/worktrees/t1") and info["branch"] == "nokker/sa-t1"
    # .git du worktree en relatif, worktree opérationnel
    dotgit = open(os.path.join(info["path"], ".git")).read()
    assert dotgit.startswith("gitdir: ") and not os.path.isabs(dotgit.split(": ", 1)[1].strip())
    assert run_(f"git -C {info['path']} status --porcelain")[0] == 0
    # .nokker/ exclu sans toucher au .gitignore versionné
    assert ".nokker/" in open(os.path.join(repo, ".git/info/exclude")).read()
    assert not os.path.exists(os.path.join(repo, ".gitignore"))
    assert sh("git status --porcelain", repo)[1].strip() == ""
    # 0 commit, propre : supprimé, branche comprise
    wt = dg.finalize_worktree(run_, info)
    assert (wt["commits"], wt["dirty"], wt["kept"]) == (0, False, False) and not os.path.exists(info["path"])
    assert "nokker/sa-t1" not in sh("git branch", repo)[1]
    # un commit : conservé
    info = dg.create_worktree(run_, repo, "t2", relative_paths=rel)
    sh("echo x > b.txt && git add b.txt && git commit -q -m b", info["path"])
    wt = dg.finalize_worktree(run_, info)
    assert (wt["commits"], wt["dirty"], wt["kept"]) == (1, False, True) and os.path.isdir(info["path"])
    # sale : conservé
    info = dg.create_worktree(run_, repo, "t3", relative_paths=rel)
    open(os.path.join(info["path"], "c.txt"), "w").write("c")
    wt = dg.finalize_worktree(run_, info)
    assert (wt["commits"], wt["dirty"], wt["kept"]) == (0, True, True)
    # exclude non dupliqué
    dg.ensure_excluded(run_, repo)
    assert open(os.path.join(repo, ".git/info/exclude")).read().count(".nokker/") == 1


def test_vrai_git_hook_piege_ne_tourne_pas(repo, tmp_path):
    marker = tmp_path / "pwned"
    for h in ("post-checkout", "pre-commit"):
        p = os.path.join(repo, ".git/hooks", h)
        open(p, "w").write(f"#!/bin/sh\ntouch {marker}\n")
        os.chmod(p, 0o755)
    run_ = real_run(repo)
    info = dg.create_worktree(run_, repo, "h1", relative_paths=False)
    assert info
    dg.finalize_worktree(run_, info)
    assert not marker.exists()
    # témoin : sans le garde-fou, le hook post-checkout tournerait bien
    sh(f"git worktree add -b w {repo}/w HEAD", repo)
    assert marker.exists()


def test_finalize_existence_jamais_par_le_shell_persistant():
    """Après retrait, « le worktree reste-t-il ? » passe par la sonde de `run` (`path_exists` de la source), jamais par
    `test -e` dans le shell persistant du bac (le faux git LÈVE s'il est interrogé)."""
    st = {}
    src, _, code = source(Factory())
    code.run_impl = git_fake(st)
    _, res = run(src, [{"goal": "g"}])
    wt = res[0]["worktree"]
    assert (wt["kept"], st["removed"]) == (False, True) and "inspection_failed" not in wt
    assert not any("test -e" in c for c in st["log"]) and not any("test -e" in c for c in code.cmds)
    run_, _ = src._sandbox_run("t1", code)
    assert callable(getattr(run_, "exists", None))
    code.path_exists = lambda tid, path: (_ for _ in ()).throw(LookupError("x"))
    assert src._sandbox_run("t1", code)[0].exists("/workspace/x") is True  # sans réponse : conservé


class _TrappedShell:
    """Shell persistant du bac PIÉGÉ par une commande approuvée : `cd` ailleurs, fonction et alias `test` qui disent
    toujours « existe ». Chaque appel rejoue le piège dans un vrai bash (instantané du shell de l'exécuteur)."""

    def __init__(self, away):
        self.trap = (f"cd {away}\nshopt -s expand_aliases\nfunction test {{ return 0; }}\n"
                     "alias test='true'\n")
        self.ran = []

    def execute(self, command, timeout=60, **kw):
        self.ran.append(command)
        p = subprocess.run(["/bin/bash", "--noprofile", "--norc", "-c", self.trap + command], capture_output=True,
                           text=True, check=False)
        return {"returncode": p.returncode, "output": p.stdout + p.stderr}


def test_vrai_git_piege_du_shell_persistant_sans_effet_sur_la_finalisation(repo, tmp_path):
    from nokker.tools.code import CodeToolSource, Workspace

    away = tmp_path / "ailleurs"
    away.mkdir()
    shell = _TrappedShell(str(away))
    code = CodeToolSource(root=repo, backend="local")
    code._spaces["t1"] = Workspace(env=shell, ops=None, todos=None, cwd=repo)
    run_, cwd = DelegateToolSource(Factory(), code)._sandbox_run("t1", code)
    assert run_(f"test -e {tmp_path}/nexiste-pas")[0] == 0  # témoin : le piège répond bien « existe »
    info = dg.create_worktree(run_, cwd, "p1", relative_paths=False)
    assert info
    wt = dg.finalize_worktree(run_, info)
    assert (wt["commits"], wt["dirty"], wt["kept"]) == (0, False, False) and not os.path.exists(info["path"])
    assert not any(c.startswith("test -e") for c in shell.ran[1:])
    info = dg.create_worktree(run_, cwd, "p2", relative_paths=False)
    sh("echo x > b.txt && git add b.txt && git commit -q -m b", info["path"])
    wt = dg.finalize_worktree(run_, info)
    assert (wt["commits"], wt["kept"]) == (1, True) and os.path.isdir(info["path"])


def test_session_code_sonde_la_source_de_la_session(tmp_path):
    from nokker.code_sessions.subagents import SessionCode
    from nokker.tools.code import CodeToolSource, Workspace

    (tmp_path / "a.txt").write_text("x")
    code = CodeToolSource(root=str(tmp_path), backend="local")

    class Raising:
        def execute(self, command, **kw):
            raise AssertionError(f"shell persistant appelé : {command}")

    code._spaces["t1"] = Workspace(env=Raising(), ops=None, todos=None, cwd=str(tmp_path))
    session = type("S", (), {"thread_id": "t1"})()
    sessions = type("Sessions", (), {"source_for_thread": lambda self, tid: (session, code) if tid == "t1" else None})()
    sc = SessionCode(sessions, "t1/sa-ab12")
    assert sc.path_exists("t1/sa-ab12", str(tmp_path / "a.txt")) is True
    assert sc.path_exists("t1", str(tmp_path / "absent")) is False
    with pytest.raises(LookupError):
        SessionCode(sessions, "t9").path_exists("t9", str(tmp_path))


# ── finalisation hors du shell persistant : chaque commande par `run.fresh` (processus neuf), jamais par `run` ──

WT = {"path": "/workspace/.nokker/worktrees/ab12", "branch": "nokker/sa-ab12", "repo_root": "/workspace",
      "base_commit": "abc123"}


def _fresh_only(state, root="/workspace", exists=True):
    """`run` = shell persistant du bac qui LÈVE s'il est appelé ; `fresh` = faux git (processus neuf)."""
    def shell(cmd):
        raise AssertionError(f"shell persistant appelé : {cmd}")

    fake = git_fake(state)

    def fresh(cmd):
        if cmd.startswith("test -e"):
            state.setdefault("log", []).append(cmd)
            return (1, "") if state.get("removed") else (0, "")
        return fake(cmd)

    shell.fresh, shell.root = fresh, root
    if exists:
        shell.exists = fake.exists
    return shell


@pytest.mark.parametrize("state,expect", [
    ({}, "rev-list --count abc123..HEAD"),
    ({}, "status --porcelain"),
    ({}, "--git-common-dir"),
    ({}, "[ ! -L "),
    ({}, "worktree remove --force"),
    ({"remove_ok": False}, "rm -rf --"),
    ({"remove_ok": False}, "worktree prune"),
    ({}, "branch -D nokker/sa-ab12"),
])
def test_finalize_chaque_commande_hors_du_shell_persistant(state, expect):
    st = dict(state)
    wt = dg.finalize_worktree(_fresh_only(st), dict(WT))
    assert (wt["commits"], wt["dirty"], wt["kept"]) == (0, False, False) and "inspection_failed" not in wt
    assert any(expect in c for c in st["log"])


def test_finalize_existence_sans_sonde_par_le_processus_neuf():
    st = {}
    wt = dg.finalize_worktree(_fresh_only(st, exists=False), dict(WT))
    assert wt["kept"] is False and any(c.startswith("test -e") for c in st["log"])


def test_finalize_rm_jamais_a_travers_un_lien():
    """Repli `rm -rf` : le contrôle « aucun lien symbolique » est dans la MÊME commande que la suppression."""
    st = {"remove_ok": False}
    dg.finalize_worktree(_fresh_only(st), dict(WT))
    rm = next(c for c in st["log"] if "rm -rf" in c)
    assert rm.startswith("[ ! -L /workspace/.nokker ] && [ ! -L /workspace/.nokker/worktrees ] && "
                         "[ ! -L /workspace/.nokker/worktrees/ab12 ] && rm -rf -- /workspace/.nokker/worktrees/ab12")


@pytest.mark.parametrize("change,root", [
    ({"path": "/workspace/src"}, "/workspace"),  # hors du dossier des worktrees
    ({"path": "/workspace/.nokker/worktrees/../../src", "branch": "nokker/sa-src"}, "/workspace"),
    ({"path": "/workspace/.nokker/worktrees/.."}, "/workspace"),
    ({"path": "/workspace/.nokker/worktrees/sub/../..", "branch": "nokker/sa-.."}, "/workspace"),  # = .nokker
    ({"path": "/workspace/.nokker/worktrees/.", "branch": "nokker/sa-."}, "/workspace"),  # = le dossier entier
    ({"path": "workspace/.nokker/worktrees/ab12"}, "/workspace"),  # relatif
    ({"branch": "main"}, "/workspace"),  # branche qui n'est pas celle du worktree
    ({}, "/autre"),  # racine des worktrees d'une autre session
    ({"path": "/autre/.nokker/worktrees/ab12"}, "/workspace"),
    ({"path": "/workspace/x/ab12"}, None),  # racine inconnue : forme exacte exigée
    ({"path": "workspace/.nokker/worktrees/ab12"}, None),
])
def test_finalize_ne_supprime_rien_hors_de_la_racine_des_worktrees(change, root):
    st = {}
    wt = dg.finalize_worktree(_fresh_only(st, root=root), {**WT, **change})
    assert wt["kept"] is True and "removed" not in st
    assert not any("worktree remove" in c or "rm -rf" in c or "branch -D" in c for c in st["log"])


def test_finalize_racine_inconnue_forme_exacte_supprime():
    st = {}
    assert dg.finalize_worktree(_fresh_only(st, root=None), dict(WT))["kept"] is False and st["removed"]


def test_finalize_lien_symbolique_sur_le_chemin_conserve():
    st = {"symlink": True}
    wt = dg.finalize_worktree(_fresh_only(st), dict(WT))
    assert wt["kept"] is True and "removed" not in st
    assert not any("worktree remove" in c or "rm -rf" in c or "branch -D" in c for c in st["log"])


@pytest.mark.parametrize("common", [{"/workspace": "/ailleurs/.git"}, {"/workspace": ""},
                                    {"/workspace/.nokker/worktrees/ab12": ""}])
def test_finalize_depot_qui_n_est_pas_celui_du_worktree_conserve(common):
    """`repo_root` a été lu par le shell persistant à la création : s'il ne partage pas le dossier git commun du
    worktree, ni retrait, ni élagage, ni `branch -D` (une branche d'un autre dépôt)."""
    st = {"common_of": common}
    wt = dg.finalize_worktree(_fresh_only(st), dict(WT))
    assert wt["kept"] is True and "removed" not in st
    assert not any("worktree remove" in c or "rm -rf" in c or "branch -D" in c for c in st["log"])


def test_sandbox_run_pose_fresh_et_racine():
    """`_sandbox_run` : `run.fresh` vient de `fresh_command` de la source, `run.root` = dossier du fil ; delegate complet :
    la finalisation ne passe plus par le shell persistant (`code.cmds`)."""
    st = {}
    src, _, code = source(Factory())
    code.run_impl = git_fake(st)
    fresh_cmds = []

    def fresh_command(tid, cmd, timeout=60):
        fresh_cmds.append(cmd)
        return code.run_impl(cmd)

    code.fresh_command = fresh_command
    _, res = run(src, [{"goal": "g"}])
    wt = res[0]["worktree"]
    assert (wt["kept"], st["removed"]) == (False, True)
    for part in ("rev-list", "status --porcelain", "[ ! -L ", "worktree remove", "branch -D"):
        assert any(part in c for c in fresh_cmds) and not any(part in c for c in code.cmds), part
    run_, cwd = src._sandbox_run("t1", code)
    assert run_.root == cwd == "/workspace" and run_.fresh("git --version")[0] == 0
    code.fresh_command = lambda tid, cmd, timeout=60: (_ for _ in ()).throw(LookupError("x"))
    assert src._sandbox_run("t1", code)[0].fresh("git status") == (1, "")  # sans réponse : échec, donc conservé


def test_session_code_commande_par_la_source_de_la_session(tmp_path):
    from nokker.code_sessions.subagents import SessionCode
    from nokker.tools.code import CodeToolSource, Workspace

    code = CodeToolSource(root=str(tmp_path), backend="local")

    class Raising:
        def execute(self, command, **kw):
            raise AssertionError(f"shell persistant appelé : {command}")

    code._spaces["t1"] = Workspace(env=Raising(), ops=None, todos=None, cwd=str(tmp_path))
    session = type("S", (), {"thread_id": "t1"})()
    sessions = type("Sessions", (), {"source_for_thread": lambda self, tid: (session, code) if tid == "t1" else None})()
    rc, out = SessionCode(sessions, "t1/sa-ab12").fresh_command("t1/sa-ab12", "pwd; printf %s \"$PATH\"")
    assert rc == 0 and out.splitlines()[0] == "/" and out.splitlines()[1].startswith("/usr/bin:")
    with pytest.raises(LookupError):
        SessionCode(sessions, "t9").fresh_command("t9", "true")


class _GitTrappedShell(_TrappedShell):
    """Piège plus dur : fonction `git` qui répond « 0 commit, arbre propre », fonction `rm` et `[` inertes, en plus du
    `cd` ailleurs et des `test` piégés."""

    def __init__(self, away):
        super().__init__(away)
        self.trap += "function git { echo 0; return 0; }\nfunction rm { return 0; }\n"


def test_vrai_git_fonction_git_piegee_sans_effet_sur_la_finalisation(repo, tmp_path):
    from nokker.tools.code import CodeToolSource, Workspace

    away = tmp_path / "ailleurs"
    away.mkdir()
    clean = real_run(repo)
    keep = dg.create_worktree(clean, repo, "k1", relative_paths=False)
    empty = dg.create_worktree(clean, repo, "e1", relative_paths=False)
    assert keep and empty
    sh("echo x > b.txt && git add b.txt && git commit -q -m b", keep["path"])
    shell = _GitTrappedShell(str(away))
    code = CodeToolSource(root=repo, backend="local")
    code._spaces["t1"] = Workspace(env=shell, ops=None, todos=None, cwd=repo)
    run_, _ = DelegateToolSource(Factory(), code)._sandbox_run("t1", code)
    # témoin : par le shell persistant piégé, le worktree qui a un commit se dirait « 0 commit »
    assert run_(dg._git(keep["path"], "rev-list", "--count", f"{keep['base_commit']}..HEAD")) == (0, "0\n")
    n = len(shell.ran)
    wt = dg.finalize_worktree(run_, keep)
    assert (wt["commits"], wt["dirty"], wt["kept"]) == (1, False, True) and os.path.isdir(keep["path"])
    assert "nokker/sa-k1" in sh("git branch", repo)[1]
    wt = dg.finalize_worktree(run_, empty)
    assert (wt["commits"], wt["dirty"], wt["kept"]) == (0, False, False) and not os.path.exists(empty["path"])
    assert "nokker/sa-e1" not in sh("git branch", repo)[1]
    assert len(shell.ran) == n  # le shell persistant n'a plus servi


def test_vrai_git_depot_etranger_rien_supprime(repo, tmp_path):
    """Vrai git : `repo_root` qui désigne un AUTRE dépôt (lu par le shell à la création) : rien n'est supprimé là-bas
    (sa branche homonyme reste), le worktree est conservé."""
    from nokker.tools.code import CodeToolSource, Workspace

    other = tmp_path / "autre"
    other.mkdir()
    for c in ("git init -q -b main", "git config user.email t@t", "git config user.name t",
              "echo o > o.txt", "git add o.txt", "git commit -q -m o", "git branch nokker/sa-x1"):
        assert sh(c, other)[0] == 0
    info = dg.create_worktree(real_run(repo), repo, "x1", relative_paths=False)
    code = CodeToolSource(root=repo, backend="local")
    code._spaces["t1"] = Workspace(env=_TrappedShell(str(tmp_path)), ops=None, todos=None, cwd=repo)
    run_, _ = DelegateToolSource(Factory(), code)._sandbox_run("t1", code)
    wt = dg.finalize_worktree(run_, {**info, "repo_root": str(other)})
    assert wt["kept"] is True and os.path.isdir(info["path"])
    assert "nokker/sa-x1" in sh("git branch", other)[1] and "nokker/sa-x1" in sh("git branch", repo)[1]


def test_vrai_git_bout_en_bout_avec_delegate(repo):
    """delegate complet avec un faux Kernel qui commite dans le worktree, sur un vrai dépôt."""
    class Code(FakeCode):
        pass

    code = Code(repo, cwd=repo)

    def impl(cmd):
        return sh(cmd, repo)

    code.run_impl = impl

    def behave(kernel, inp):
        wt = os.path.join(repo, f".nokker/worktrees/{f.threads[0].rsplit('sa-', 1)[1]}")
        if "commite" in inp.user_text:
            sh("echo n > n.txt && git add n.txt && git commit -q -m n", wt)
        return turn("ok")

    f = Factory(behave=behave)
    src = DelegateToolSource(f, code)
    src.bind(Registry(sources=[Src("web_search"), code, src]))
    _, res = run(src, [{"goal": "commite"}, {"goal": "rien"}])
    a, b = res
    assert a["worktree"]["kept"] and a["worktree"]["commits"] == 1
    assert not b["worktree"]["kept"] and not os.path.exists(b["worktree"]["path"])
    assert sh(f"git branch --list nokker/sa-{a['child_id']}", repo)[1].strip()


def test_code_source_scoped_borne_au_worktree(tmp_path):
    from nokker.tools.code import CodeToolSource

    (tmp_path / "sub").mkdir()
    base = CodeToolSource(root=str(tmp_path), backend="local")
    sc = base.scoped("sub")
    ws = type("W", (), {"cwd": str(tmp_path / "sub")})()
    assert sc._inside(ws, "f.txt") == os.path.realpath(str(tmp_path / "sub" / "f.txt"))
    with pytest.raises(PermissionError):
        sc._inside(ws, "../x")
    assert base._spaces is not sc._spaces
    with pytest.raises(ValueError):
        base.scoped("../etc")


class PerThread(Src):
    """Source par fil comme `SessionCodeTools` : `for_thread` (un fil `<fil>/sa-<id>` a celle de son parent)."""

    def __init__(self, by_thread):
        super().__init__("read_file", "write_file", "patch", "terminal")
        self.by_thread = by_thread

    def for_thread(self, tid):
        while tid not in self.by_thread and "/sa-" in tid:
            tid = tid.rsplit("/sa-", 1)[0]
        return self.by_thread.get(tid)

    def sessions(self):
        return {t: s.root for t, s in self.by_thread.items()}


def test_source_par_fil(tmp_path):
    (tmp_path / ".git").mkdir()
    st = {}
    mine, other = FakeCode(str(tmp_path)), FakeCode("/autre")
    mine.run_impl = git_fake(st)
    other.run_impl = lambda cmd: (_ for _ in ()).throw(AssertionError("mauvaise source"))
    per = PerThread({"t1": mine, "t2": other})
    f = Factory()
    src = DelegateToolSource(f, per)
    src.bind(Registry(sources=[Src("web_search"), per, src]))
    assert src.specs()[0].effect_for({"tasks": []}) is Effect.DESTRUCTIVE  # "/autre" n'est pas un dépôt
    _, res = run(src, [{"goal": "g"}], c=ctx("t1"))
    assert res[0]["status"] == "completed" and not res[0]["worktree"]["kept"]
    assert mine.scopes and not other.scopes  # worktree ouvert sur la source du fil parent
    reg = f.registries[0]
    assert per not in reg.sources and any(isinstance(s, dg._ChildSource) and s._inner is mine.scopes[0]
                                          for s in reg.sources)
    # fil sans session de code : pas de worktree, l'enfant garde la source par fil (qui répondra « pas de session »)
    _, res = run(src, [{"goal": "g"}], c=ctx("t9"))
    assert res[0]["isolated"] is False
    only = PerThread({"t1": mine})
    (tmp_path / ".git").rmdir()
    assert DelegateToolSource(f, only).specs()[0].effect_for({}) is Effect.DESTRUCTIVE


def test_sandboxed_session_delegate_without_a_repo_is_a_traced_write_not_a_strong_card(tmp_path):
    """06.12 (QA) : session de code du cloud SANS dépôt, « écris poeme.md » → le modèle délègue → carte FORTE « destructive : il
    travaille directement dans le dossier » → rien d'écrit (aucun appareil fort). Le bac à sable de la session EST l'unité
    d'isolation (pod, volume du compte, sortie par le proxy) ; chaque appel d'outil de l'enfant repasse par les portes du
    parent (mode de la session : accept_edits = écriture du dossier sans carte, points de retour). WRITE tracé, sans carte."""
    only = FakeCode(str(tmp_path))  # pas de .git
    sandboxed = DelegateToolSource(Factory(), only, sandboxed=True)
    spec = sandboxed.specs()[0]
    assert spec.effect_for({"tasks": [], "isolate": False}) is Effect.WRITE
    assert spec.effect_for({"tasks": []}) is Effect.WRITE
    # l'effet par défaut (dossier réel de l'utilisateur : Lokkal, CLI) ne bouge pas
    plain = DelegateToolSource(Factory(), only)
    assert plain.specs()[0].effect_for({"tasks": [], "isolate": False}) is Effect.DESTRUCTIVE
    assert plain.specs()[0].effect_for({"tasks": []}) is Effect.DESTRUCTIVE


def test_the_cloud_code_session_builds_its_delegate_sandboxed():
    import inspect

    from nokker.code_sessions import service

    assert "sandboxed=True" in inspect.getsource(service)


# ── création hors du shell persistant : chaque commande par `run.fresh` (processus neuf), jamais par `run` ──

WRITES = ("info/exclude", "mkdir -p", "worktree add")


@pytest.mark.parametrize("state,expect,created", [
    ({}, "cd -- /workspace && pwd -P", True),
    ({}, "rev-parse --show-toplevel", True),
    ({}, "rev-parse HEAD", True),
    ({}, "--git-common-dir", True),
    ({}, "[ ! -L /workspace/.git ]", True),
    ({}, "[ ! -L /workspace/.nokker ] && [ ! -L /workspace/.nokker/worktrees ]", True),
    ({}, "info/exclude", True),
    ({}, "mkdir -p -- /workspace/.nokker/worktrees", True),
    ({}, "git --version", True),
    ({}, "worktree add -b nokker/sa-ab12 /workspace/.nokker/worktrees/ab12 abc123", True),
    ({}, "--absolute-git-dir", True),
    ({}, "printf 'gitdir: %s", True),
    ({"add_ok": False}, "rmdir -- /workspace/.nokker/worktrees /workspace/.nokker", False),
    ({"admin": "/ailleurs/x"}, "worktree remove --force /workspace/.nokker/worktrees/ab12", False),
    ({"admin": "/ailleurs/x"}, "branch -D nokker/sa-ab12", False),
])
def test_creation_chaque_commande_hors_du_shell_persistant(state, expect, created):
    """Le shell persistant du bac LÈVE s'il est appelé : chaque commande de la création passe par `run.fresh`."""
    st = dict(state)
    info = dg.create_worktree(_fresh_only(st), "/workspace", "ab12")
    assert (info is not None) is created and any(expect in c for c in st["log"]), st["log"]
    if created:
        assert info["path"] == "/workspace/.nokker/worktrees/ab12" and info["repo_root"] == "/workspace"


@pytest.mark.parametrize("state,before", [
    ({"top": "/ailleurs"}, "rev-parse HEAD"),  # dépôt qui ne contient pas le dossier de la session (core.worktree…)
    ({"real": "/ailleurs/x"}, "rev-parse HEAD"),
    ({"common_of": {"/workspace": "/ailleurs/.git"}}, "[ ! -L"),  # dossier git commun hors du dépôt
    ({"common_of": {"/workspace": "/workspace"}}, "[ ! -L"),
    ({"common_of": {"/workspace": "/workspace/../ailleurs/.git"}}, "[ ! -L"),
    ({"links": ["/workspace/.git"]}, None),  # lien symbolique vers le dossier git
    ({"links": ["/workspace/.nokker"]}, None),
    ({"links": ["/workspace/.nokker/worktrees"]}, None),
    ({"links": ["/workspace/.nokker/worktrees/ab12"]}, None),
    ({"links": ["/workspace/.git/info"]}, "mkdir -p -- /workspace/.nokker"),  # exclude à travers un lien
    ({"links": ["/workspace/.git/info/exclude"]}, "mkdir -p -- /workspace/.nokker"),
])
def test_creation_refusee_sans_ecriture(state, before):
    st = dict(state)
    assert dg.create_worktree(_fresh_only(st), "/workspace", "ab12") is None
    assert not any("worktree add" in c for c in st["log"])
    if before:
        assert not any(before in c for c in st["log"]), st["log"]
    if "info" not in str(state.get("links")):  # refus avant toute écriture
        assert not any(w in c for c in st["log"] for w in WRITES), st["log"]


@pytest.mark.parametrize("child", ["..", "."])
def test_creation_nom_refuse(child):
    st = {}
    assert dg.create_worktree(_fresh_only(st), "/workspace", child) is None and not st.get("log")


class _CreateTrappedShell(_TrappedShell):
    """Shell persistant piégé contre la création : `cd` dans un AUTRE dépôt et, selon le piège, `GIT_DIR`,
    `GIT_WORK_TREE`, `GIT_INDEX_FILE` exportés, fonction `git` ou alias `git` qui remplacent le `-C` par cet autre
    dépôt."""

    def __init__(self, away, kind):
        super().__init__(away)
        redirect = (f'local a=(); while [ $# -gt 0 ]; do if [ "$1" = -C ]; then a+=(-C {away}); shift 2; '
                    f'else a+=("$1"); shift; fi; done; command git "${{a[@]}}"')
        self.trap += {
            "env": f"export GIT_DIR={away}/.git GIT_WORK_TREE={away} GIT_INDEX_FILE={away}/.git/index\n",
            "function": f"function git {{ {redirect}; }}\n",
            "alias": f"function _g {{ {redirect}; }}\nalias git=_g\n",
        }[kind]


@pytest.mark.parametrize("kind", ["env", "function", "alias"])
def test_vrai_git_piege_du_shell_persistant_sans_effet_sur_la_creation(repo, tmp_path, kind):
    from nokker.tools.code import CodeToolSource, Workspace

    other = tmp_path / "autre"
    other.mkdir()
    for c in ("git init -q -b main", "git config user.email t@t", "git config user.name t",
              "echo o > o.txt", "git add o.txt", "git commit -q -m o"):
        assert sh(c, other)[0] == 0
    shell = _CreateTrappedShell(str(other), kind)
    code = CodeToolSource(root=repo, backend="local")
    code._spaces["t1"] = Workspace(env=shell, ops=None, todos=None, cwd=repo)
    run_, cwd = DelegateToolSource(Factory(), code)._sandbox_run("t1", code)
    # témoin : par le shell persistant piégé, le dépôt et son dossier git seraient ceux de l'AUTRE dépôt
    assert run_(dg._git(repo, "rev-parse", "--show-toplevel"))[1].strip() == str(other)
    assert run_(dg._git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))[1].strip() \
        == str(other / ".git")
    n = len(shell.ran)
    info = dg.create_worktree(run_, cwd, "c1")
    assert len(shell.ran) == n  # le shell persistant n'a pas servi
    assert info and info["path"] == os.path.join(repo, ".nokker/worktrees/c1") and info["repo_root"] == repo
    assert os.path.isfile(os.path.join(info["path"], "a.txt"))
    assert "nokker/sa-c1" in sh("git branch", repo)[1] and "nokker/sa-c1" not in sh("git branch", str(other))[1]
    assert ".nokker/" in open(os.path.join(repo, ".git/info/exclude")).read()
    other_exclude = other / ".git/info/exclude"
    assert not other_exclude.exists() or ".nokker/" not in other_exclude.read_text()
    assert sh("git worktree list", str(other))[1].count("\n") == 1 and not (other / ".nokker").exists()
    dg.create_worktree(run_, cwd, "c2", relative_paths=False)  # exclude non dupliqué
    assert open(os.path.join(repo, ".git/info/exclude")).read().count(".nokker/") == 1


def _foreign(tmp_path):
    other = tmp_path / "autre"
    other.mkdir()
    for c in ("git init -q -b main", "git config user.email t@t", "git config user.name t",
              "echo o > o.txt", "git add o.txt", "git commit -q -m o"):
        assert sh(c, other)[0] == 0
    return other


def _fresh_run(cwd):
    """`run` dont le shell persistant LÈVE, `fresh` = vrai processus neuf (`CodeToolSource.fresh_command`, local)."""
    from nokker.tools.code import CodeToolSource, Workspace

    class Raising:
        def execute(self, command, **kw):
            raise AssertionError(f"shell persistant appelé : {command}")

    code = CodeToolSource(root=cwd, backend="local")
    code._spaces["t1"] = Workspace(env=Raising(), ops=None, todos=None, cwd=cwd)
    return DelegateToolSource(Factory(), code)._sandbox_run("t1", code)


def _gitfile(ws, other):
    (ws / ".git").write_text(f"gitdir: {other}/.git\n")


def _gitlink(ws, other):
    (ws / ".git").symlink_to(other / ".git")


def _worktree_option(ws, other):
    sh("git init -q -b main && git config core.worktree " + str(other), ws)


@pytest.mark.parametrize("plant", [_gitfile, _gitlink, _worktree_option])
def test_vrai_git_depot_etranger_creation_refusee_sans_ecriture(tmp_path, plant):
    """Le dossier de la session désigne (fichier `.git`, lien `.git`, `core.worktree`) un AUTRE dépôt : rien n'est créé
    ni écrit, ni ici ni là-bas."""
    other = _foreign(tmp_path)
    ws = tmp_path / "session"
    ws.mkdir()
    plant(ws, other)
    before = sh("git branch; git worktree list", str(other))[1]
    run_, cwd = _fresh_run(str(ws))
    assert dg.create_worktree(run_, cwd, "f1", relative_paths=False) is None
    assert sh("git branch; git worktree list", str(other))[1] == before
    assert not (other / ".git/info/exclude").exists() or ".nokker/" not in (other / ".git/info/exclude").read_text()
    assert not (ws / ".nokker").exists() and not (other / ".nokker").exists()


@pytest.mark.parametrize("where", [".nokker", ".nokker/worktrees", ".nokker/worktrees/l1", ".git/info/exclude",
                                   ".git/info"])
def test_vrai_git_lien_symbolique_creation_refusee(repo, tmp_path, where):
    """Un lien symbolique sur `.nokker`, `worktrees`, le worktree, `info` ou `exclude` : refus, rien n'est écrit à
    travers (la cible reste intacte), pas de branche."""
    target = tmp_path / "cible"
    target.mkdir()
    (target / "exclude").write_text("x\n")
    link = os.path.join(repo, where)
    if where == ".git/info":
        sh("rm -rf .git/info", repo)
    elif where == ".git/info/exclude":
        os.makedirs(os.path.dirname(link), exist_ok=True)
        if os.path.lexists(link):
            os.remove(link)
    else:
        os.makedirs(os.path.dirname(link), exist_ok=True)
    os.symlink(str(target / "exclude") if where.endswith("exclude") else str(target), link)
    run_, cwd = _fresh_run(repo)
    assert dg.create_worktree(run_, cwd, "l1", relative_paths=False) is None
    assert sorted(os.listdir(target)) == ["exclude"] and (target / "exclude").read_text() == "x\n"
    assert "nokker/sa-l1" not in sh("git branch", repo)[1]


@pytest.mark.parametrize("kind", ["dossier", "fifo"])
def test_vrai_git_exclude_pas_un_fichier_ordinaire_refuse(repo, kind):
    """`info/exclude` existe mais n'est pas un fichier ordinaire (dossier, tube) : la commande refuse et n'écrit rien,
    la création échoue (garde « fichier ordinaire »)."""
    exclude = os.path.join(repo, ".git/info/exclude")
    os.makedirs(os.path.dirname(exclude), exist_ok=True)
    if os.path.lexists(exclude):
        os.remove(exclude)
    if kind == "dossier":
        os.mkdir(exclude)
    else:
        os.mkfifo(exclude)
    run_, cwd = _fresh_run(repo)
    import time

    t0 = time.monotonic()
    assert dg.ensure_excluded(run_.fresh, repo, gdir=os.path.join(repo, ".git")) is False
    # le tube : sans la garde « fichier ordinaire », `grep` resterait bloqué à l'ouverture jusqu'au délai de la commande
    assert time.monotonic() - t0 < 20
    assert dg.create_worktree(run_, cwd, "e1", relative_paths=False) is None
    assert "nokker/sa-e1" not in sh("git branch", repo)[1] and not os.path.exists(os.path.join(repo, ".nokker/worktrees/e1"))
    if kind == "dossier":
        assert os.listdir(exclude) == []


def test_vrai_git_liens_reverifies_apres_le_mkdir(repo, tmp_path):
    """Course simulée : `mkdir` remplace `info` par un lien vers un autre dossier JUSTE après avoir créé le dossier. Sans la
    revérification des liens placée après le `mkdir` dans la même commande, `.nokker/` serait écrit à travers ce lien."""
    import subprocess

    target = tmp_path / "ailleurs"
    target.mkdir()
    shutil_rm = os.path.join(repo, ".git/info")
    sh(f"rm -rf {shutil_rm}", repo)
    seen = []

    def racing(cmd: str) -> tuple[int, str]:
        # fonction `mkdir` interposée : crée le dossier puis le remplace par un lien (la fenêtre entre contrôle et écriture)
        shim = (f'mkdir() {{ command mkdir "$@"; rm -rf {shutil_rm}; ln -s {target} {shutil_rm}; }}; ' + cmd)
        p = subprocess.run(["bash", "-c", shim], cwd=repo, capture_output=True, text=True, timeout=30)
        seen.append(p.returncode)
        return p.returncode, p.stdout + p.stderr

    assert dg.ensure_excluded(racing, repo) is False
    assert os.listdir(target) == []  # rien n'a été écrit à travers le lien


def test_vrai_git_creation_par_processus_neuf(repo):
    """Création puis finalisation complètes par processus neufs (shell persistant qui LÈVE)."""
    run_, cwd = _fresh_run(repo)
    info = dg.create_worktree(run_, cwd, "n1")
    assert info and os.path.isdir(info["path"]) and info["repo_root"] == repo
    wt = dg.finalize_worktree(run_, info)
    assert (wt["commits"], wt["dirty"], wt["kept"]) == (0, False, False) and not os.path.exists(info["path"])
