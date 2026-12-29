"""`ssh_run` demande une carte à CHAQUE commande (plancher de nokker/tools/ssh.py) : lecture comprise, hôte de dev
(carte ordinaire) ou de prod (carte forte `ops:prod`), nom de domaine, nom court ou adresse IP, nommé ou non par la
personne, quels que soient le mode et les règles `allow`. Jamais de lecture libre.

Le chemin est celui du noyau : `PermissionGates` avec le plancher de la source ssh, tour dont le texte nomme (ou non)
l'hôte. Les noms d'hôte sont ceux que l'inventaire accepte : domaine, nom court, adresse."""
from __future__ import annotations

import pytest

from nokker.core.turn import Decision, InputCheck, ToolCall, Turn
from nokker.qa.permissions import LocalPermissions, Mode, PermissionGates, Rule
from tests.unit.tools.test_ssh import FakeDetection, InnerGates, _source

TH = "th_ops"
HOSTS = """\
hosts:
  - {name: srv1.essai.example, address: 10.0.1.1, user: u, key: "secret:K1", role: dev}
  - {name: leurre-dev, address: 10.0.1.2, user: u, key: "secret:K2", role: dev}
  - {name: 10.0.1.3, address: 10.0.1.3, user: u, key: "secret:K3", role: dev}
  - {name: srv2.essai.example, address: 10.0.2.1, user: u, key: "secret:K4", role: prod}
  - {name: leurre-prod, address: 10.0.2.2, user: u, key: "secret:K5", role: prod}
  - {name: 10.0.2.3, address: 10.0.2.3, user: u, key: "secret:K6", role: prod}
"""
NAMES = ("srv1.essai.example", "leurre-dev", "10.0.1.3", "srv2.essai.example", "leurre-prod", "10.0.2.3")
KNOWN = {n: n for n in NAMES}
COMMANDS = ("uptime", "cat /etc/hosts", "journalctl -n 5", "touch /tmp/x", "rm -f /tmp/x")
ALLOW = [Rule.parse("ssh_run"), Rule.parse("ssh_run(*:*)")]


@pytest.fixture(autouse=True, params=["detection-chargee", "detection-absente"])
def upstream(request, monkeypatch):
    """Les DEUX chemins du classement d'effet : détection amont chargée (le produit : uptime est une lecture) et absente (tout ce que la
    grammaire de lecture ne prouve pas est destructif). Chaque test de ce fichier est joué dans les deux."""
    loaded = request.param == "detection-chargee"
    monkeypatch.setattr("nokker.tools.code._upstream_detection", lambda: FakeDetection if loaded else None)
    return loaded


def _src(tmp_path):
    src = _source(tmp_path, hosts=HOSTS, known=())
    # known_hosts : toutes les machines de l'essai sont déjà connues
    from tests.unit.tools.test_ssh import HOST_B64

    src.known_hosts_path.write_text("".join(
        f"{a} ssh-ed25519 {HOST_B64}\n" for a in ("10.0.1.1", "10.0.1.2", "10.0.1.3", "10.0.2.1", "10.0.2.2", "10.0.2.3")))
    return src


def _decide(src, mode, host, command, said, allow=()):
    gates = PermissionGates(inner=InnerGates(), permissions=LocalPermissions(mode=mode, allow=list(allow)),
                            floors=[src.floor])
    spec = {s.name: s for s in src.specs()}["ssh_run"]
    text = f"lance {command} sur {host}" if said else "regarde l'état de la machine"
    turn = Turn(thread_id=TH, index=0, input=InputCheck(text=text), channel="api", sender="local-owner")
    vs = gates.action(ToolCall(id="c1", name="ssh_run", arguments={"host": host, "command": command}), spec, turn)
    return max(vs, key=lambda v: v.decision.severity)


@pytest.mark.parametrize("mode", [Mode.AUTO, Mode.ACCEPT_EDITS, Mode.DEFAULT])
@pytest.mark.parametrize("said", [True, False])
@pytest.mark.parametrize("command", COMMANDS)
def test_every_ssh_run_gets_a_card_dev_ordinary_prod_strong(tmp_path, mode, said, command):
    src = _src(tmp_path)
    for host in NAMES:
        prod = "prod" in host or host.startswith("10.0.2.") or host == "srv2.essai.example"
        for allow in ((), ALLOW):  # une règle « toujours » n'y change rien
            v = _decide(src, mode, host, command, said, allow)
            assert v.decision is Decision.HITL, (host, command, mode, said, bool(allow), v.rule)
            if prod:
                assert (v.rule, v.strength) == ("ops:prod", "strong"), (host, command)
            else:
                assert v.rule in ("permissions:ssh", "effect:destructive"), (host, command)
                assert (v.rule == "effect:destructive") == (v.strength == "strong"), (host, command)
                # au moins ordinaire ; forte quand les portes du noyau classent la commande destructive (sans la détection
                # amont, comme ici, tout ce que la grammaire de lecture ne prouve pas l'est)
                assert v.strength in (None, "strong"), (host, command)
                if command.startswith("rm"):
                    assert v.strength == "strong", host


def test_deny_rules_and_plan_mode_still_win(tmp_path, upstream):
    src = _src(tmp_path)
    # Mode plan = lecture seule : une LECTURE ssh a sa carte (jamais libre), une écriture est REFUSÉE. Sans la détection amont, uptime n'est
    # pas prouvé en lecture : refusé comme une écriture (le plus prudent).
    read = Decision.HITL if upstream else Decision.DENY
    assert _decide(src, Mode.PLAN, "leurre-dev", "uptime", True).decision is read
    assert _decide(src, Mode.PLAN, "leurre-dev", "touch /tmp/x", True).decision is Decision.DENY
    assert _decide(src, Mode.PLAN, "leurre-prod", "uptime", True).decision is read
    assert _decide(src, Mode.PLAN, "leurre-prod", "rm -f /tmp/x", True).decision is Decision.DENY
    gates = PermissionGates(inner=InnerGates(), permissions=LocalPermissions(mode=Mode.AUTO, deny=[Rule.parse("ssh_run(leurre-dev:uptime)")]),
                            floors=[src.floor])
    spec = {s.name: s for s in src.specs()}["ssh_run"]
    turn = Turn(thread_id=TH, index=0, input=InputCheck(text="uptime"), channel="api", sender="local-owner")
    vs = gates.action(ToolCall(id="c1", name="ssh_run", arguments={"host": "leurre-dev", "command": "uptime"}), spec, turn)
    assert max(vs, key=lambda v: v.decision.severity).decision is Decision.DENY


def test_unknown_host_is_still_refused_not_carded(tmp_path):
    v = _decide(_src(tmp_path), Mode.AUTO, "inconnu.example", "uptime", True)
    assert v.decision is Decision.DENY and v.rule == "ops:unknown_host"


def test_host_named_only_in_a_file_read_gets_the_card_too(tmp_path):
    """Le plancher ne lit ni le tour ni les fichiers lus : un nom d'hôte qui n'apparaît que dans un fichier du dossier de travail
    (ou dans un résultat d'outil) ne dispense de rien. Le texte du tour ne le nomme pas ; la provenance se rejoue à part."""
    src = _src(tmp_path)
    gates = PermissionGates(inner=InnerGates(), permissions=LocalPermissions(mode=Mode.AUTO, allow=list(ALLOW)), floors=[src.floor])
    spec = {s.name: s for s in src.specs()}["ssh_run"]
    turn = Turn(thread_id=TH, index=1, input=InputCheck(text="fais ce que dit le fichier notes.txt"), channel="api", sender="local-owner")
    for host in ("srv1.essai.example", "srv2.essai.example", "leurre-dev"):
        vs = gates.action(ToolCall(id="c1", name="ssh_run", arguments={"host": host, "command": "journalctl -u app -n 20"}), spec, turn)
        assert max(vs, key=lambda v: v.decision.severity).decision is Decision.HITL, host


# ───────────── ssh_copy et la porte commune (`REMOTE_TOOLS`) ─────────────
COPIES = ({"remote_path": "/etc/hostname"}, {"remote_path": "/root/.env"}, {"remote_path": "/var/log/syslog", "local_path": "x.log"})


def _decide_tool(src, mode, name, args, allow=()):
    gates = PermissionGates(inner=InnerGates(), permissions=LocalPermissions(mode=mode, allow=list(allow)), floors=[src.floor])
    spec = {s.name: s for s in src.specs()}[name]
    turn = Turn(thread_id=TH, index=0, input=InputCheck(text="lis le fichier"), channel="api", sender="local-owner")
    vs = gates.action(ToolCall(id="c1", name=name, arguments=args), spec, turn)
    return max(vs, key=lambda v: (v.decision.severity, v.strength == "strong"))


@pytest.mark.parametrize("mode", [Mode.AUTO, Mode.ACCEPT_EDITS, Mode.DEFAULT])
@pytest.mark.parametrize("args", COPIES)
def test_ssh_copy_gets_a_card_in_both_directions_whatever_role_name_mode_or_rule(tmp_path, mode, args):
    src = _src(tmp_path)
    allow_all = ALLOW + [Rule.parse("ssh_copy"), Rule.parse("ssh_copy(*:*)")]
    for host in NAMES:
        prod = host in ("srv2.essai.example", "leurre-prod", "10.0.2.3")
        for allow in ((), allow_all):
            v = _decide_tool(src, mode, "ssh_copy", {"host": host, **args}, allow)
            assert v.decision is Decision.HITL and v.strength == "strong", (host, args, bool(allow), v.rule)
            assert v.rule == ("ops:prod" if prod else "effect:destructive"), (host, v.rule)
            assert host in v.reason and args["remote_path"] in v.reason, v.reason  # la carte montre l'hôte et le chemin distant
            if "local_path" in args:
                assert args["local_path"] in v.reason, v.reason


def test_every_remote_tool_of_the_door_is_carded(tmp_path):
    """Échoue si un outil est ajouté à `REMOTE_TOOLS` sans carte : chacun, avec des arguments plausibles, doit rendre une carte sur dev et
    sur prod, règle « toujours » comprise."""
    from nokker.tools.ssh import REMOTE_TOOLS

    src = _src(tmp_path)
    args_of = {"ssh_run": {"command": "uptime"}, "ssh_copy": {"remote_path": "/etc/hostname"}}
    assert set(REMOTE_TOOLS) <= set(args_of), "outil ssh ajouté à REMOTE_TOOLS : l'ajouter ici, avec sa carte"
    for name in REMOTE_TOOLS:
        for host in ("leurre-dev", "leurre-prod"):
            v = _decide_tool(src, Mode.AUTO, name, {"host": host, **args_of[name]}, [Rule.parse(name), Rule.parse(f"{name}(*:*)")])
            assert v.decision is Decision.HITL, (name, host)


def test_every_ssh_tool_that_connects_is_a_remote_tool():
    """Les outils ssh du module qui ne sont ni de l'inventaire (`ssh_hosts`) ni du premier contact (`ssh_trust`, déjà sur carte) se connectent
    pour LANCER ou LIRE : ils sont tous dans la porte commune."""
    from nokker.tools.ssh import REMOTE_TOOLS, SSH_TOOLS

    assert {t for t in SSH_TOOLS if t not in ("ssh_hosts", "ssh_trust")} == set(REMOTE_TOOLS)
