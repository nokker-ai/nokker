"""nokker/tools/ssh.py — outils ops de Nokker Lokkal : commandes et lecture de fichiers sur les hôtes de l'inventaire
(lot X11, docs/LOKKAL.md §7.14 ; drapeau `local.ops`).

Outils :
  - `ssh_hosts`  : les hôtes de l'inventaire (nom, rôle, adresse, saut, clé d'hôte connue ou non) — READ ;
  - `ssh_run`    : une commande sur un hôte ; effet = celui de la commande, classée comme `terminal`
                   (`classify_command`) ; une commande « hardline » n'est jamais lancée ;
  - `ssh_copy`   : lit un fichier distant (READ), ou le copie dans le dossier de travail (`local_path` : WRITE local) ;
  - `ssh_trust`  : premier contact. Sans `fingerprint` : montre l'empreinte que l'hôte présente (READ). Avec : ajoute
                   CETTE clé à known_hosts, toujours sur carte (l'empreinte est dans les arguments de la carte).

Plancher par rôle (`floor`, branché devant les permissions par `PermissionGates.floors`) :
  - hôte absent de l'inventaire du fil : refus ;
  - clé d'hôte (ou de son saut) absente de known_hosts : refus, avec la marche à suivre (`ssh_trust`) — jamais de
    `StrictHostKeyChecking=no` ni d'`accept-new` vers le known_hosts de l'utilisateur ;
  - `ssh_run` sur un hôte `prod` dont la commande n'est pas une lecture : carte FORTE (`ops:prod`), quel que soit le
    mode, et aucune règle `allow` (session ou « always ») ni GO textuel ne la lève ; les `deny` et le mode plan
    refusent toujours. Une carte `ops:prod` ne se décide pas au jeton local : clé d'appareil (docs/APPROVALS.md) ;
  - `ssh_trust` avec empreinte : carte (`ops:trust_host`), quel que soit le mode et les règles.

La clé privée : lue au coffre (X4, référence `secret:NOM` de l'inventaire) au moment de l'appel, passée au bac à sable
par l'entrée standard (jamais dans la ligne de commande), écrite dans un fichier 0600 d'un dossier temporaire du bac à
sable, effacée à la fin de la commande. Elle n'entre jamais dans un argument d'outil, un résultat ou le contexte du
modèle ; sa valeur est de toute façon caviardée (coffre → `redact_result`). Le client ssh tourne DANS le bac à sable
du fil (comme `terminal`), avec un known_hosts réduit aux lignes des hôtes touchés, dans un PROCESSUS NEUF à
environnement fixe (`CodeToolSource.run_hook`), jamais par le shell de l'exécuteur ni son instantané ; une lecture sans
carte passe aussi côté distant par `env -i` + bash sans démarrage (`remote_fresh`).

Bac à sable docker de Lokkal (réseau interne) : le client sort par le proxy `egress` en CONNECT (`NOKKER_SSH_PROXY`,
posé par dockerproxy ; `nc -X connect`). egress n'ouvre que les adresses ET ports déclarés : le noyau lui écrit la liste
à l'ouverture de session (`egress_allow_path`, depuis l'inventaire VALIDÉ ; un hôte derrière un saut n'y est pas, c'est
le saut qui le joint). Un uid que l'image ne connaît pas (≠ 1000) : entrée passwd fournie par nss_wrapper, le temps de
la commande, sinon le client ssh refuse de tourner.
"""
from __future__ import annotations

import base64
import contextlib
import json
import logging
import time
import re
import shlex
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from nokker.core import model_texts as mt
from nokker.core import ssh_session_texts as st
from nokker.core.ports import ToolContext, ToolSpec, call_effect
from nokker.core.turn import Decision, Effect, Gate, ToolCall, ToolResult, Turn, Verdict
from nokker.qa.permissions import OVER_USER_ASK
from nokker.qa.untrusted import fenced_result as fenced
from nokker.tools.code import classify_command, hardline_reason
from nokker.tools.ssh_grammar import (
    REFUSED_MARK,
    REFUSED_RC,
    Refused,
    admitted_form,
    compound_reads,
    remote_command,
    validate,
)
from nokker.tools.ssh_session import (
    SESSION_RULE,
    ActiveWindow,
    DiagSessions,
    MAX_HOSTS,
    clean_reason,
    commands_text,
    card_fields,
    iso,
    scrub_output,
    why_text,
)
from nokker.tools.hosts import (
    Host,
    Inventory,
    append_known,
    fingerprint,
    known_entries,
    known_lines,
    load_inventory,
    parse_scanned,
)

logger = logging.getLogger("nokker.tools.ssh.timing")


@contextlib.contextmanager
def _timed(step: str):
    """Chronomètre d'une étape de `ssh_run` (journal DEBUG `nokker.tools.ssh.timing` : `ssh_run <étape> <ms>`), sans aucun contenu :
    sert à situer les secondes d'avant et d'après le conteneur. Coût nul hors DEBUG."""
    if not logger.isEnabledFor(logging.DEBUG):
        yield
        return
    t0 = time.perf_counter()
    try:
        yield
    finally:
        logger.debug("ssh_run %s %.0f ms", step, (time.perf_counter() - t0) * 1000)


SSH_TOOLS = ("ssh_hosts", "ssh_run", "ssh_copy", "ssh_trust")
DIAG_TOOLS = ("ssh_session_open", "ssh_session_close")  # seulement avec `local.ops.diag_session.enabled` (docs/SSH-SESSION-CARD.md)
SESSION_ALLOW_RULE = "ops:session"  # ALLOW du plancher : une commande admise par la grammaire, dans la fenêtre
REMOTE_TOOLS = ("ssh_run", "ssh_copy")  # touchent un hôte : toujours au journal d'audit, même en lecture
DEFAULT_TIMEOUT_S = 60
MAX_TIMEOUT_S = 600
READ_MAX_BYTES = 20_000  # ssh_copy sans local_path : ce qui entre dans la fenêtre ; au-delà, local_path
READ_HARD_MAX = 25_000
PROD_RULE = "ops:prod"
SSH_CARD_RULE = "permissions:ssh"  # carte ordinaire d'une commande hors prod (même libellé que le mode de permissions)
TRUST_RULE = "ops:trust_host"
SUBAGENT_MARK = "/sa-"

# (thread_id, commande, stdin, délai) -> (code de sortie ou None, sortie) : le bac à sable du fil
# (`SessionCodeTools.run_hook` : processus neuf, docker exec dans le container de la session, ou l'hôte en local).
Sandbox = Callable[[str, str, str, int], tuple[int | None, str]]

# Options communes du client : aucune config (-F /dev/null : ni ~/.ssh/config, ni /etc/ssh/ssh_config, donc ni Include,
# ni Match exec, ni ProxyCommand/LocalCommand venus d'un fichier), TOUT en ligne de commande ; pas d'agent, pas de
# redirection, pas de mot de passe, pas de commande locale, pas de multiplexage (connexion NEUVE à chaque appel :
# ControlMaster=no, ControlPath=none ; la clé est effacée après CHAQUE commande), known_hosts fourni par nous seul.
# ProxyCommand : posée par le script (`none`, egress ou le saut) ; ProxyJump=none ne l'empêche pas (vérifié, OpenSSH 9.6).
_BASE_OPTS = ("-F", "/dev/null", "-o", "BatchMode=yes", "-o", "ProxyJump=none", "-o", "LocalCommand=none",
              "-o", "CertificateFile=none", "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none",
              "-o", "GlobalKnownHostsFile=/dev/null", "-o", "UpdateHostKeys=no", "-o", "CheckHostIP=no",
              "-o", "HashKnownHosts=no", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=15",
              "-o", "ServerAliveCountMax=2", "-o", "ControlMaster=no", "-o", "ControlPath=none",
              "-o", "ForwardAgent=no", "-o", "ForwardX11=no", "-o", "ClearAllForwardings=yes",
              "-o", "PermitLocalCommand=no", "-o", "PasswordAuthentication=no",
              "-o", "KbdInteractiveAuthentication=no", "-o", "GSSAPIAuthentication=no", "-o", "LogLevel=ERROR")
_KH_MARK = "@@nokker-known-hosts@@"
# Sortie par egress (bac à sable docker de Lokkal) : `hôte:port` du proxy, posé par dockerproxy ; toute autre forme est
# ignorée (connexion directe, comme en backend local).
_PROXY_LINES = (
    'PX=""; case "${NOKKER_SSH_PROXY:-}" in ""|*[!A-Za-z0-9.:_-]*) ;; *) PX=$NOKKER_SSH_PROXY;; esac',
    'JPX="\'-oProxyCommand=none\'"; [ -z "$PX" ] || JPX="\'-oProxyCommand=nc -X connect -x $PX %%h %%p\'"',
    'PC=none; [ -z "$PX" ] || PC="nc -X connect -x $PX %h %p"',
)
# Lecture distante SANS carte (et commande de la session de diagnostic) : le shell de login distant lit ses fichiers de
# démarrage (qu'une commande approuvée a pu modifier) ; la commande y passe par `env -i` + bash sans démarrage, en
# CHEMINS ABSOLUS (un alias ou une fonction ne détourne pas un mot qui contient un `/`).
_REMOTE_ENV = ("/usr/bin/env", "-i", "PATH=/usr/bin:/bin:/usr/sbin:/sbin:/usr/local/bin:/usr/local/sbin",
               "LANG=C.UTF-8", "LC_ALL=C.UTF-8", "TERM=dumb", "/bin/bash", "--noprofile", "--norc", "-c")


def remote_fresh(command: str) -> str:
    """La commande distante d'une lecture : processus neuf à environnement fixe sur l'hôte (voir `_REMOTE_ENV`)."""
    return shlex.join([*_REMOTE_ENV, command])


# uid inconnu de l'image (le bac à sable tourne sous l'uid de l'utilisateur) : le client ssh refuse de tourner sans
# entrée passwd ; nss_wrapper la fournit le temps de la commande, dans le dossier temporaire.
_NSS_LINES = (
    'if ! getent passwd "$(id -u)" >/dev/null 2>&1; then',
    '  w=""; for f in /usr/lib/*/libnss_wrapper.so /usr/lib/libnss_wrapper.so; do [ -e "$f" ] && { w=$f; break; }; done',
    '  if [ -n "$w" ]; then',
    '    { printf \'nokker:x:%s:%s:nokker:%s:/bin/sh\\n\' "$(id -u)" "$(id -g)" "${HOME:-/tmp}"; cat /etc/passwd; } > "$d/pw"',
    '    { printf \'nokker:x:%s:\\n\' "$(id -g)"; cat /etc/group; } > "$d/gr"',
    '    export LD_PRELOAD="$w" NSS_WRAPPER_PASSWD="$d/pw" NSS_WRAPPER_GROUP="$d/gr"',
    '  fi',
    'fi',
)


def _specs() -> list[tuple[str, str, Effect, dict[str, Any]]]:
    return [
        ("ssh_hosts", ("Liste les hôtes ssh de l'inventaire de l'utilisateur (nom, rôle prod/preprod/dev, adresse, "
                       "saut, clé d'hôte connue)."), Effect.READ, {"type": "object", "properties": {}}),
        ("ssh_run", ("Lance une commande sur un hôte de l'inventaire, par son nom (ssh). Sur un hôte prod, toute "
                     "commande qui n'est pas une lecture demande une approbation forte."), Effect.DESTRUCTIVE, {
            "type": "object", "required": ["host", "command"], "properties": {
                "host": {"type": "string", "description": "nom de l'hôte (ssh_hosts)"},
                "command": {"type": "string", "description": "commande shell distante"},
                "timeout": {"type": "integer", "description": "secondes (défaut 60, max 600)", "default": 60}}}),
        ("ssh_copy", ("Lit un fichier d'un hôte de l'inventaire ; avec local_path, le copie dans le dossier de "
                      "travail."), Effect.READ, {
            "type": "object", "required": ["host", "remote_path"], "properties": {
                "host": {"type": "string"},
                "remote_path": {"type": "string", "description": "chemin du fichier sur l'hôte"},
                "local_path": {"type": "string", "description": "facultatif : destination relative au dossier de "
                                                                "travail (le fichier n'entre pas dans la réponse)"},
                "max_bytes": {"type": "integer", "description": "lecture : octets rendus (défaut 20000, max 25000)",
                              "default": READ_MAX_BYTES}}}),
        ("ssh_trust", ("Premier contact avec un hôte : sans fingerprint, montre l'empreinte de sa clé ; avec "
                       "fingerprint, l'ajoute à known_hosts après approbation de l'utilisateur."), Effect.READ, {
            "type": "object", "required": ["host"], "properties": {
                "host": {"type": "string"},
                "fingerprint": {"type": "string", "description": "SHA256:… lue avec ssh_trust sans fingerprint"}}}),
    ]


def _diag_specs(diag: DiagSessions) -> list[tuple[str, str, Effect, dict[str, Any]]]:
    cfg = diag.cfg
    return [
        ("ssh_session_open", (f"Demande UNE session de diagnostic en LECTURE SEULE sur des hôtes de l'inventaire : une carte "
                              f"forte, signée par l'utilisateur, puis {cfg.max_commands} commandes de lecture au plus pendant "
                              f"{cfg.minutes_default} minutes (défaut ; {cfg.minutes_max} au plus) passent par ssh_run sans une "
                              f"carte par commande. Commandes admises : {commands_text()}. Rien d'autre n'est dispensé ; la "
                              "session ne se prolonge pas."), Effect.WRITE, {
            "type": "object", "required": ["hosts", "reason"], "properties": {
                "hosts": {"type": "array", "items": {"type": "string"}, "maxItems": MAX_HOSTS,
                          "description": "noms d'hôtes de l'inventaire (ssh_hosts)"},
                "minutes": {"type": "integer", "description": f"durée (défaut {cfg.minutes_default}, max {cfg.minutes_max})"},
                "reason": {"type": "string", "description": "pourquoi : montré à l'utilisateur sur la carte"}}}),
        ("ssh_session_close", "Ferme tout de suite la session de diagnostic du fil (retour aux cartes par commande).",
         Effect.READ, {"type": "object", "properties": {}}),
    ]


def _effect_of(name: str) -> Callable[[dict[str, Any]], Effect] | None:
    if name == "ssh_run":
        # Hôte DISTANT : le noyau ne voit pas ses fichiers ; une commande qui nomme un chemin n'est jamais une lecture.
        return lambda a: classify_command(str(a.get("command", "")), remote=True)
    if name == "ssh_copy":
        # Rapatrier un fichier d'un hôte DISTANT le LIT (dans la réponse, ou dans le dossier de travail puis `read_file`) : comme
        # `cat`, le noyau ne voit pas ce fichier (secret, .env, clé) : jamais une lecture sans carte (22.12.2026). Le sens
        # local → distant n'existe pas dans cet outil. DESTRUCTIVE = la carte (forte) est GARANTIE quel que soit le mode.
        return lambda a: Effect.DESTRUCTIVE
    if name == "ssh_trust":
        return lambda a: Effect.WRITE if str(a.get("fingerprint") or "").strip() else Effect.READ
    return None


def _card_subject(name: str, a: dict[str, Any], host: str) -> str:
    """Ce que la carte montre, ENTIER et sans caractère trompeur : l'hôte, puis la commande (`ssh_run`) ou le chemin DISTANT et, s'il y en a un, le
    chemin local (`ssh_copy`). Même texte que la cible de la carte (`approvals/target.py`)."""
    from nokker.approvals.target import visible

    if name == "ssh_copy":
        remote = str(a.get("remote_path") or "").strip()
        local = str(a.get("local_path") or "").strip()
        return f"{visible(host)} : {visible(remote)}" + (f" → {visible(local)}" if local else "")
    return f"{visible(host)} : {visible(str(a.get('command') or ''))}"


def _q(s: str) -> str:
    return shlex.quote(s)


@dataclass
class SshToolSource:
    """`ToolSource` des outils ops. `sandbox` exécute dans le bac à sable du fil ; `secret(nom)` lit la portée
    `user` du coffre (lève `SecretsError`, message sans valeur) ; `workspace_path(fil, chemin)` donne le chemin d'une
    destination dans le bac à sable (borné au dossier de travail)."""

    sandbox: Sandbox
    secret: Callable[[str], str]
    hosts_path: Path
    known_hosts_path: Path
    workspace_path: Callable[[str, str], str] | None = None
    core: bool = False
    egress_allow_path: Path | None = None  # liste des hôtes ouverts par egress (Lokkal), écrite à l'ouverture de session
    # Session de diagnostic en lecture seule (docs/SSH-SESSION-CARD.md) : None = éteinte, rien ne change (ni outil, ni
    # plancher, ni chemin d'exécution). `known_secrets` : le coffre de valeurs connues (`KnownSecrets`), pour caviarder les sorties.
    diag: DiagSessions | None = None
    known_secrets: Callable[[], Any] | None = None
    # Caviardage OBLIGATOIRE des lectures sans carte de `ssh_run` (`nokker/tools/read_output_guard.py`, 23.12.2026) :
    # câblé par le serveur (`tool_scrubber(invariants.redact_result)`) ; None ou `scrub_enabled` faux = aucune commande
    # distante n'est une lecture sans carte, et une sortie de lecture exécutée sans carte n'est pas rendue.
    scrubber: Any = None
    scrub_enabled: bool = True
    _read_guard: Any = field(default=None, init=False, repr=False)
    _inventories: dict[str, Inventory] = field(default_factory=dict, init=False, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    def guard(self) -> Any:
        from nokker.tools.read_output_guard import ReadOutputGuard

        if self._read_guard is None:
            self._read_guard = ReadOutputGuard(provider=lambda: (self.scrubber, self.scrub_enabled))
        return self._read_guard

    def _run_effect(self, a: dict[str, Any]) -> Effect:
        """`ssh_run` : classement distant ; une lecture dont la sortie ne peut pas être caviardée devient une carte."""
        command = str(a.get("command", ""))
        eff = classify_command(command, remote=True)
        if eff is Effect.READ:
            with _timed("needs_card"):
                if self.guard().needs_card(command):
                    return Effect.WRITE
        return eff

    # ── session ──
    def open_session(self, thread_id: str) -> dict[str, Any]:
        """Lit l'inventaire pour CE fil (une fois, à l'ouverture). Rend le bloc `ops` de la réponse d'ouverture."""
        inv = load_inventory(self.hosts_path)
        with self._lock:
            self._inventories[thread_id] = inv
            self._write_egress_allow(inv)
        block = {"enabled": True, "hosts": len(inv.hosts), "roles": {r: sum(h.role == r for h in inv.hosts.values())
                                                                       for r in ("prod", "preprod", "dev")},
                 "notices": inv.notices}
        if self.diag is not None:  # session de diagnostic (docs/SSH-SESSION-CARD.md) : absent tant que le drapeau est éteint
            block["diag_session"] = {"minutes_default": self.diag.cfg.minutes_default, "minutes_max": self.diag.cfg.minutes_max,
                                     "max_commands": self.diag.cfg.max_commands}
        return block

    def _write_egress_allow(self, inv: Inventory) -> None:
        """`ssh-hosts.json` pour egress : adresse et port des hôtes joints DEPUIS le bac à sable (sans saut ; un saut
        n'a jamais lui-même de saut). Seulement si le dossier existe (posé par l'installeur Lokkal) ; écriture
        atomique, 0640 (egress la lit par le groupe de l'utilisateur). Rien d'autre : ni nom, ni utilisateur, ni clé."""
        path = self.egress_allow_path
        if path is None or not path.parent.is_dir():
            return
        hosts = sorted({(h.address, h.port) for h in inv.hosts.values() if not h.jump})
        data = json.dumps({"v": 1, "hosts": [{"address": a, "port": p} for a, p in hosts]}, ensure_ascii=False)
        tmp = path.with_name(f".{path.name}.{threading.get_ident()}.tmp")
        try:
            tmp.write_text(data + "\n", encoding="utf-8")
            tmp.chmod(0o640)
            tmp.replace(path)
        except OSError:
            tmp.unlink(missing_ok=True)

    def inventory(self, thread_id: str) -> Inventory | None:
        """L'inventaire du fil ; un sous-agent (`<fil>/sa-<id>`) a celui de son fil parent."""
        with self._lock:
            return self._inventories.get(thread_id.split(SUBAGENT_MARK, 1)[0])

    def known(self, host: Host) -> bool:
        return bool(known_entries(self.known_hosts_path, host.known_key))

    def _hosts_configured(self) -> bool:
        """Au moins un hôte valide dans l'inventaire. Relu seulement quand le fichier change (mtime, taille) : `specs()` est
        appelé à chaque tour. Fichier absent ou sans hôte : faux."""
        try:
            st = self.hosts_path.stat()
            stamp = (st.st_mtime_ns, st.st_size)
        except OSError:
            return False
        cached = self.__dict__.get("_hosts_stamp")
        if cached is None or cached[0] != stamp:
            cached = (stamp, bool(load_inventory(self.hosts_path).hosts))
            self.__dict__["_hosts_stamp"] = cached
        return cached[1]

    def specs(self) -> list[ToolSpec]:
        # `ssh_run` est PRÉSENTÉ d'emblée (outil cœur, schéma dans le préfixe stable) dès qu'un hôte est configuré : sans cela le
        # modèle passe d'abord par `tool_find` (un appel modèle de plus, ~3,5 s mesuré sur la Lokkal de relais). Sans hôte : outil
        # trouvé à la demande, comme avant.
        run_core = self.core or self._hosts_configured()
        # `fresh` : une lecture distante change sans qu'aucun outil d'ici n'écrive (état d'un service, journal) :
        # jamais resservie par le cache des lectures du tour.
        specs = [ToolSpec(name=n, description=d, parameters=p, effect=e, core=run_core if n == "ssh_run" else self.core,
                          source="builtin:ssh",
                          effect_of=self._run_effect if n == "ssh_run" else _effect_of(n), fresh=n != "ssh_hosts")
                 for n, d, e, p in _specs()]
        if self.diag is not None:
            specs += [ToolSpec(name=n, description=d, parameters=p, effect=e, core=self.core, source="builtin:ssh",
                               effect_of=None, fresh=True) for n, d, e, p in _diag_specs(self.diag)]
        return specs

    # ── plancher (avant les permissions) ──
    def floor(self, call: ToolCall, spec: ToolSpec | None, turn: Turn) -> Verdict | None:
        """Verdict imposé quel que soit le mode et les règles (DENY ou HITL), ou None : les permissions décident."""
        if self.diag is not None and call.name in DIAG_TOOLS:
            return self._session_floor(call, turn)
        if call.name not in SSH_TOOLS or call.name == "ssh_hosts":
            return None

        def verdict(decision: Decision, rule: str, reason: str, strength: str | None = None,
                    code: str | None = None) -> Verdict:
            return Verdict(gate=Gate.ACTION, decision=decision, layer=1, rule=rule, reason=reason, subject=call.id,
                           strength=strength, code=code)

        inv = self.inventory(getattr(turn, "thread_id", "") or "")
        if inv is None:
            return verdict(Decision.DENY, "ops:no_session", mt.pick(mt.SSH_NO_INVENTORY_SESSION))
        name = str(call.arguments.get("host") or "").strip()
        host = inv.get(name)
        if host is not None and call.name in REMOTE_TOOLS:
            from nokker.approvals.target import has_hidden_char

            written = [str(call.arguments.get(k) or "") for k in ("command", "remote_path", "local_path")]
            if any(has_hidden_char(t) for t in written):  # refus d'office : ce que la carte montrerait n'est pas ce que le shell lirait
                return verdict(Decision.DENY, "ops:hidden_chars", _card_subject(call.name, call.arguments, host.name))
        if host is None:
            known = ", ".join(inv.names()) or mt.pick(mt.TOOL_NONE)
            return verdict(Decision.DENY, "ops:unknown_host",
                           mt.pick(mt.SSH_GATE_UNKNOWN_HOST).format(name=repr(name), known=known))
        if call.name == "ssh_trust":
            fp = str(call.arguments.get("fingerprint") or "").strip()
            if not fp:
                return None
            return verdict(Decision.HITL, TRUST_RULE,
                           f"premier contact : faire confiance à la clé {fp} de {host.name} ({host.address}:"
                           f"{host.port}, {host.role}) ? Vérifie l'empreinte par un autre moyen.", "standard")
        missing = [h.name for h in inv.chain(host) if not self.known(h)]
        if missing:
            return verdict(Decision.DENY, "ops:first_contact",
                           mt.pick(mt.SSH_GATE_FIRST_CONTACT).format(hosts=", ".join(missing), first=repr(missing[0])))
        if call.name == "ssh_run":
            command = str(call.arguments.get("command") or "")
            why = hardline_reason(command)
            if why:
                return verdict(Decision.DENY, "ops:hardline", why)
            channel = str(getattr(turn, "channel", "") or "")
            refused = self._window_refusal(getattr(turn, "thread_id", "") or "", host, command, channel)
            if refused:  # `over_user_ask` + fenêtre ouverte, 1er essai d'une famille connue ou d'une composée de lectures
                return verdict(Decision.DENY, "ops:session_refused", refused)
            if self.diag is not None and self._window_admits(getattr(turn, "thread_id", "") or "", host, command, channel):
                # Fenêtre de diagnostic : commande de LECTURE admise par la grammaire, sur un hôte de la carte. Le noyau
                # la reconstruira lui-même à l'exécution ; toute autre commande suit le chemin normal ci-dessous.
                return verdict(Decision.ALLOW, SESSION_ALLOW_RULE, st.pick(st.RULE_LABEL),
                               code=OVER_USER_ASK if self.diag.cfg.over_user_ask else None)

        # PORTE COMMUNE : tout outil qui se connecte à un hôte par ssh (`REMOTE_TOOLS`) demande une carte, à CHAQUE appel, lecture comprise,
        # sans égard au rôle, au nom de l'hôte, au mode ni aux règles `allow` (un plancher n'est levé par aucune). Un nouvel outil ssh ajouté à
        # `REMOTE_TOOLS` la reçoit ici ; tests/unit/tools/test_ssh_card_always.py échoue sinon.
        if call.name in REMOTE_TOOLS:
            effect = call_effect(spec, call.arguments)
            shown = _card_subject(call.name, call.arguments, host.name)
            if host.role == "prod":
                return verdict(Decision.HITL, PROD_RULE, f"hôte de prod {host.name} : commande à effet {effect.value} ({shown})", "strong")
            if effect is Effect.DESTRUCTIVE:  # carte forte des portes du noyau, conservée
                return verdict(Decision.HITL, "effect:destructive", shown, "strong")
            return verdict(Decision.HITL, SSH_CARD_RULE, shown)
        return None

    # ── session de diagnostic ──
    def _window_refusal(self, thread_id: str, host: Host, command: str, channel: str = "") -> str | None:
        """Texte de refus (vu du modèle) d'une commande qui sort de la grammaire de la fenêtre, SEULEMENT si l'option
        `over_user_ask` est vraie, la fenêtre ouverte sur cet hôte et la commande d'une famille connue (`admitted_form`, avec
        la forme admise) ou composée de lectures (`compound_read`). UNE fois par commande et par fenêtre : le second essai à
        l'identique, option éteinte, fenêtre fermée ou autre hôte → None (le chemin normal, donc une carte). Ne compte pas
        dans les commandes de la fenêtre."""
        if self.diag is None or not self.diag.cfg.over_user_ask or self.diag.admits(thread_id, host.name, channel) is None:
            return None
        policy = self.diag.cfg.policy
        try:
            validate(command.strip(), policy)
            return None
        except Refused as e:
            why = st.pick(st.REFUSED).format(why=st.refusal(e.code, e.detail))
            form = admitted_form(command, e.code)
            if form:
                text = why + " " + st.pick(st.ADMITTED_FORM).format(form=form)
            elif compound_reads(command, policy):
                text = why + " " + st.pick(st.COMPOUND_READ)
            else:
                return None
        return text if self.diag.first_refusal(thread_id, host.name, command) else None

    def _window_admits(self, thread_id: str, host: Host, command: str, channel: str = "") -> bool:
        assert self.diag is not None
        if self.diag.admits(thread_id, host.name, channel) is None:
            return False
        try:
            validate(command.strip(), self.diag.cfg.policy)
        except Refused:
            return False
        self.diag.grant(thread_id, host.name, command.strip())
        return True

    def _session_args(self, arguments: dict[str, Any], inv: Inventory) -> tuple[list[str], int, str]:
        """(hôtes, minutes, raison) ou `_SessionArgError(règle, motif)`."""
        assert self.diag is not None
        raw = arguments.get("hosts")
        if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_HOSTS or not all(isinstance(h, str) for h in raw):
            raise _SessionArgError("ops:session_args", st.pick(st.BAD_ARGS).format(why="hosts"))
        hosts = list(dict.fromkeys(h.strip() for h in raw))
        for name in hosts:
            if inv.get(name) is None:
                known = ", ".join(inv.names()) or mt.pick(mt.TOOL_NONE)
                raise _SessionArgError("ops:unknown_host",
                                       mt.pick(mt.SSH_GATE_UNKNOWN_HOST).format(name=repr(name), known=known))
        missing = [h.name for n in hosts for h in inv.chain(inv.get(n)) if not self.known(h)]  # type: ignore[arg-type]
        if missing:
            raise _SessionArgError("ops:first_contact", mt.pick(mt.SSH_GATE_FIRST_CONTACT).format(
                hosts=", ".join(missing), first=repr(missing[0])))
        try:
            minutes = self.diag.cfg.minutes_for(arguments.get("minutes"))
        except ValueError:
            raise _SessionArgError("ops:session_args", st.pick(st.BAD_ARGS).format(why="minutes")) from None
        reason = arguments.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            raise _SessionArgError("ops:session_args", st.pick(st.BAD_ARGS).format(why="reason"))
        return hosts, minutes, reason

    def _session_floor(self, call: ToolCall, turn: Turn) -> Verdict | None:
        """Plancher des outils de session : `ssh_session_close` passe (c'est une révocation) ; `ssh_session_open` est UNE
        carte FORTE (`ops:prod:session` : clé d'appareil, jamais « toujours », jamais relue), quel que soit le mode et
        les règles ; refusée d'avance si la fenêtre existe déjà (elle ne se prolonge pas) ou si un hôte n'est pas valide."""
        if call.name != "ssh_session_open":
            return None
        assert self.diag is not None

        def verdict(decision: Decision, rule: str, reason: str, strength: str | None = None) -> Verdict:
            return Verdict(gate=Gate.ACTION, decision=decision, layer=1, rule=rule, reason=reason, subject=call.id,
                           strength=strength)

        thread_id = getattr(turn, "thread_id", "") or ""
        inv = self.inventory(thread_id)
        if inv is None:
            return verdict(Decision.DENY, "ops:no_session", mt.pick(mt.SSH_NO_INVENTORY_SESSION))
        try:
            self._session_args(call.arguments, inv)
        except _SessionArgError as e:
            return verdict(Decision.DENY, e.rule, e.why)
        live = self.diag.get(thread_id)
        if live is not None:
            return verdict(Decision.DENY, "ops:session_active",
                           st.pick(st.ALREADY_OPEN).format(until=iso(live.until)))
        fields = card_fields(call.arguments, self.diag.cfg, self._known())
        return verdict(Decision.HITL, SESSION_RULE, st.pick(st.CARD).format(**fields) + " " + st.pick(st.CARD_LOGS), "strong")

    def _known(self) -> Any:
        try:
            return self.known_secrets() if self.known_secrets is not None else None
        except Exception:  # noqa: BLE001
            return None

    def _session_call(self, name: str, arguments: dict[str, Any], ctx: ToolContext, out: Any) -> ToolResult:
        assert self.diag is not None
        if name == "ssh_session_close":
            w = self.diag.close(ctx.thread_id)
            if w is None:
                return out(st.pick(st.NOT_OPEN))
            return out({"closed": True, "used": w.used, "message": st.pick(st.CLOSED).format(used=w.used)})
        if not ctx.approval_id:  # défense en profondeur : le plancher impose la carte ; sans carte approuvée, rien
            return out(st.pick(st.NEEDS_CARD), True)
        inv = self.inventory(ctx.thread_id)
        if inv is None:
            return out(mt.pick(mt.SSH_NO_INVENTORY), True)
        try:
            hosts, minutes, reason = self._session_args(arguments, inv)
        except _SessionArgError as e:
            return out(e.why, True)
        try:
            w = self.diag.open(ctx.thread_id, hosts, minutes, clean_reason(reason, self._known()), ctx.channel)
        except ActiveWindow as e:
            return out(st.pick(st.ALREADY_OPEN).format(until=iso(e.window.until)), True)
        return out({"opened": True, **w.view(), "minutes": minutes, "commands": commands_text().split(", "),
                    "message": st.pick(st.OPENED).format(hosts=", ".join(w.hosts), until=iso(w.until), max=w.max,
                                                         commands=commands_text())})

    def describe(self, name: str, arguments: dict[str, Any], thread_id: str) -> dict[str, Any] | None:
        """Champs du journal d'audit pour un appel ssh (cible, rôle, adresse)."""
        if name not in SSH_TOOLS:
            return None
        inv = self.inventory(thread_id)
        host = inv.get(str(arguments.get("host") or "")) if inv is not None else None
        if host is None:
            return {"target": f"ssh:{arguments.get('host')}"}
        return {"target": f"ssh:{host.name}", "role": host.role, "address": f"{host.address}:{host.port}"}

    # ── appels ──
    def call(self, name: str, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult:
        def out(payload: Any, error: bool = False) -> ToolResult:
            text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
            return ToolResult(call_id="", name=name, content=text, is_error=error)

        if self.diag is not None and name in DIAG_TOOLS:
            return self._session_call(name, arguments, ctx, out)
        if name not in SSH_TOOLS:
            return out(mt.pick(mt.UNKNOWN_TOOL_BARE).format(name=name), True)
        inv = self.inventory(ctx.thread_id)
        if inv is None:
            return out(mt.pick(mt.SSH_NO_INVENTORY), True)
        if name == "ssh_hosts":
            return out({"hosts": [{**h.view(), "host_key_known": self.known(h)} for h in inv.hosts.values()],
                        "notices": inv.notices})
        host = inv.get(str(arguments.get("host") or ""))
        if host is None:  # défense en profondeur : le plancher a déjà refusé
            return out(mt.pick(mt.SSH_UNKNOWN_HOST).format(names=", ".join(inv.names()) or mt.pick(mt.SSH_NO_HOST)), True)
        try:
            if name == "ssh_trust":
                return self._trust(ctx.thread_id, inv, host, str(arguments.get("fingerprint") or "").strip(), out)
            with _timed("known_hosts"):
                missing = [h.name for h in inv.chain(host) if not self.known(h)]
            if missing:
                return out(mt.pick(mt.SSH_KEY_MISSING).format(hosts=", ".join(missing)), True)
            if name == "ssh_run":
                return self._run(ctx.thread_id, inv, host, arguments, out,
                                 carded=bool(ctx.approval_id or ctx.auto_approval_id))
            return self._copy(ctx.thread_id, inv, host, arguments, out)
        except PermissionError as e:
            res = out(mt.pick(mt.REFUSED_WHY).format(why=e), True)
            if getattr(e, "outside_root", False):   # `local_path` hors du dossier de travail : refus pour l'hôte
                res.refused, res.reason = True, "outside_root"
            return res
        except Exception as e:  # noqa: BLE001 — l'erreur revient au modèle (sans valeur de secret : SecretsError)
            return out(f"{type(e).__name__}: {e}", True)

    # ── construction du script du bac à sable ──
    def _target_opts(self, host: Host, key_file: str, kh_file: str, strict: str) -> list[str]:
        """Options d'une cible, en mots déjà prêts pour bash (les chemins `$d/…` restent entre guillemets doubles)."""
        return [*map(_q, _BASE_OPTS), f'"-oIdentityFile={key_file}"', f'"-oUserKnownHostsFile={kh_file}"',
                f"-oStrictHostKeyChecking={strict}", "-p", str(host.port), "-l", _q(host.user)]

    def _proxy(self, jump: Host) -> str:
        """`ProxyCommand` du saut : même client, clé du saut, known_hosts réduit (le saut doit y être)."""
        # `$JPX` : la ProxyCommand du saut vers egress (bac à sable docker), `none` ailleurs ; `%%h` pour que CETTE
        # commande-ci (développée par le ssh extérieur) rende `%h` au ssh du saut.
        inner = ["ssh", *_BASE_OPTS, "-oIdentityFile=$d/j", "-oUserKnownHostsFile=$d/h",
                 "-oStrictHostKeyChecking=yes", "$JPX", "-p", str(jump.port), "-l", jump.user, "-W", "%h:%p",
                 jump.address]
        return f'"-oProxyCommand={" ".join(inner)}"'

    def _script(self, inv: Inventory, host: Host, *, remote: str | None, timeout: int, tail: str = "",
                scan: bool = False) -> tuple[str, str, list[tuple[str, str]]]:
        """(script bash, entrée standard, clés utilisées). L'entrée porte les clés privées, rien d'autre ; le script
        les écrit dans un dossier temporaire 0700 (fichiers 0600), lance ssh, puis efface le dossier."""
        chain = inv.chain(host)
        jump = chain[0] if len(chain) == 2 else None
        payload, lines, used = "", [], []
        keys = [("k", host)] + ([("j", jump)] if jump is not None else [])
        if scan:  # premier contact : pas de clé pour l'hôte lui-même (aucune authentification n'est tentée)
            keys = [("j", jump)] if jump is not None else []
        for fname, h in keys:
            with _timed("secret"):
                value = self.secret(h.key)
            used.append((h.key, value))
            value = value if value.endswith("\n") else value + "\n"
            data = value.encode()
            payload += value
            lines.append(f'dd bs=1 count={len(data)} of="$d/{fname}" status=none 2>/dev/null')
        kh = known_lines(self.known_hosts_path, [h.known_key for h in chain if not (scan and h is host)])
        lines.append(f"printf '%s' {_q(base64.b64encode(kh.encode()).decode())} | base64 -d > \"$d/h\"")
        if scan:
            opts = [*map(_q, _BASE_OPTS), '"-oUserKnownHostsFile=$d/s"', "-oStrictHostKeyChecking=accept-new",
                    "-oPubkeyAuthentication=no", "-oPreferredAuthentications=none", "-p", str(host.port),
                    "-l", _q(host.user)]
        else:
            opts = self._target_opts(host, "$d/k", "$d/h", "yes")
        if jump is not None:
            opts.append(self._proxy(jump))
        else:
            opts.append('"-oProxyCommand=$PC"')
        ssh = " ".join(["$T", "ssh", *opts, "-n", "-T", _q(host.address), *([_q(remote)] if remote else [])])
        body = "\n".join([
            "umask 077",
            ('d=$(mktemp -d "${XDG_RUNTIME_DIR:-/tmp}/.nokker-ssh.XXXXXXXX") || '
             '{ echo "nokker: dossier temporaire impossible dans le bac à sable" >&2; exit 97; }'),
            "trap 'rm -rf \"$d\"' EXIT HUP INT TERM",
            *lines,
            *_PROXY_LINES,
            *_NSS_LINES,
            f'T=""; command -v timeout >/dev/null 2>&1 && T="timeout -k 5 {int(timeout)}"',
            ssh + (" " + tail if tail else ""),
            "rc=$?",
            *([f'echo {_KH_MARK}; cat "$d/s" 2>/dev/null'] if scan else []),
            'rm -rf "$d"',
            "exit $rc",
        ])
        return f"(\n{body}\n)", payload, used

    def _exec(self, thread_id: str, prepared: tuple[str, str, list[tuple[str, str]]],
              timeout: int) -> tuple[int | None, str]:
        """Lance le script ; la sortie est rendue sans les clés utilisées (un hôte hostile qui renverrait la clé :
        valeur entière et chacune de ses lignes remplacées par `[secret:NOM]`, avant même le caviardage du noyau,
        qui ne la reconnaîtrait plus une fois le résultat encodé en JSON, retours à la ligne compris)."""
        script, stdin, used = prepared
        with _timed("sandbox"):
            rc, output = self.sandbox(thread_id.split(SUBAGENT_MARK, 1)[0], script, stdin, timeout + 20)
        for name, value in used:
            for piece in sorted({value.strip(), *(ln.strip() for ln in value.splitlines() if len(ln.strip()) >= 16)},
                                key=len, reverse=True):
                if piece:
                    output = output.replace(piece, f"[secret:{name}]")
        return rc, output

    @staticmethod
    def _hint(rc: int | None, output: str) -> str | None:
        if "Proxy error" in output and " 403" in output:
            return mt.pick(mt.SSH_HINT_EGRESS_REFUSED)
        if "Proxy error" in output and (" 502" in output or " 504" in output):
            return mt.pick(mt.SSH_HINT_EGRESS_UNREACHABLE)
        if "Host key verification failed" in output or "REMOTE HOST IDENTIFICATION HAS CHANGED" in output:
            return mt.pick(mt.SSH_HINT_HOST_KEY)
        if rc == 255 and ("Permission denied" in output or "Connection refused" in output
                          or "timed out" in output or "Could not resolve" in output):
            return mt.pick(mt.SSH_HINT_AUTH)
        if rc == 124:
            return mt.pick(mt.SSH_HINT_TIMEOUT)
        if "No user exists for uid" in output:
            return mt.pick(mt.SSH_HINT_UID)
        return None

    def _run(self, thread_id: str, inv: Inventory, host: Host, a: dict[str, Any], out: Any,
             carded: bool = False) -> ToolResult:
        command = str(a.get("command") or "").strip()
        if not command:
            return out(mt.pick(mt.EMPTY_COMMAND), True)
        why = hardline_reason(command)
        if why:
            return out(mt.pick(mt.HARDLINE_REFUSED).format(why=why), True)
        if self.diag is not None:
            state, window, ended = self.diag.take(thread_id, host.name, command)
            if state == "ended":  # la fenêtre a pris fin entre le plancher et l'exécution : jamais lancée telle quelle
                return out(st.pick(st.WINDOW_ENDED).format(why=why_text(ended)), True)
            if state == "ok":
                return self._run_diag(thread_id, inv, host, command, window, out)
        timeout = max(1, min(int(a.get("timeout") or DEFAULT_TIMEOUT_S), MAX_TIMEOUT_S))
        # Lecture SANS carte (classée lecture, aucune carte approuvée pour cet appel) : caviardage obligatoire ICI.
        guarded = not carded and classify_command(command, remote=True) is Effect.READ
        with _timed("script"):
            prepared = self._script(inv, host, remote=remote_fresh(command) if guarded else command, timeout=timeout, tail="2>&1")
        rc, output = self._exec(thread_id, prepared, timeout)
        if guarded:
            with _timed("scrub"):
                clean = self.guard().scrub(command, output)
            if clean is None:
                return out(mt.pick(mt.OUTPUT_UNVERIFIED), True)
            output = clean
        result: dict[str, Any] = {"host": host.name, "role": host.role, "returncode": rc}
        if (hint := self._hint(rc, output)) is not None:
            result["hint"] = hint
        return out(fenced(result, f"ssh:{host.name}:output", output))

    def _run_diag(self, thread_id: str, inv: Inventory, host: Host, command: str, window: Any, out: Any) -> ToolResult:
        """Une commande de la fenêtre : analysée, validée par la grammaire, RECONSTRUITE (jamais la chaîne du modèle),
        lancée avec un délai distant ET local, sortie plafonnée en octets, puis caviardée AVANT le modèle."""
        assert self.diag is not None
        cfg = self.diag.cfg
        try:
            adm = validate(command, cfg.policy)
        except Refused as e:
            return out(st.pick(st.REFUSED).format(why=st.refusal(e.code, e.detail)), True)
        remote = remote_fresh(remote_command(adm, cfg.policy, cfg.command_timeout_s))
        limit = cfg.output_bytes
        tail = f'> "$d/o" 2>&1; rc=$?; head -c {limit + 1} "$d/o"; (exit $rc)'
        local_timeout = cfg.command_timeout_s + 5
        rc, output = self._exec(thread_id, self._script(inv, host, remote=remote, timeout=local_timeout, tail=tail),
                                local_timeout)
        raw = output.encode("utf-8", "replace")
        truncated = len(raw) > limit
        text = raw[:limit].decode("utf-8", "replace")
        if rc == REFUSED_RC and REFUSED_MARK in text:
            return out(st.pick(st.PATH_REFUSED), True)
        text, secret = scrub_output(text, self._known())
        if truncated:
            text += "\n" + st.pick(st.TRUNCATED).format(n=limit)
        result: dict[str, Any] = {"host": host.name, "role": host.role, "returncode": rc, "command": adm.display(),
                                  "session": window.view() if window is not None else None}
        if secret:
            result["redacted"] = True
        if truncated:
            result["truncated"] = True
        if (hint := self._hint(rc, text)) is not None:
            result["hint"] = hint
        return out(fenced(result, f"ssh:{host.name}:output", text))

    def _copy(self, thread_id: str, inv: Inventory, host: Host, a: dict[str, Any], out: Any) -> ToolResult:
        remote = str(a.get("remote_path") or "").strip()
        if not remote:
            return out(mt.pick(mt.SSH_REMOTE_PATH_REQUIRED), True)
        local = str(a.get("local_path") or "").strip()
        if local:
            if self.workspace_path is None:
                return out(mt.pick(mt.SSH_NO_LOCAL_COPY), True)
            dest = self.workspace_path(thread_id, local)
            part = dest + ".nokker-part"
            tail = (f"> {_q(part)} 2>\"$d/e\"; rc=$?; if [ $rc -eq 0 ]; then mv -f -- {_q(part)} {_q(dest)} && "
                    f"wc -c < {_q(dest)}; else rm -f -- {_q(part)}; cat \"$d/e\"; fi; (exit $rc)")
            rc, output = self._exec(thread_id, self._script(inv, host, remote=f"cat -- {_q(remote)}",
                                                            timeout=MAX_TIMEOUT_S, tail=tail), MAX_TIMEOUT_S)
            if rc != 0:
                return out(fenced({"host": host.name, "remote_path": remote, "returncode": rc,
                                   **({"hint": h} if (h := self._hint(rc, output)) else {})},
                                  f"ssh:{host.name}:error", output.strip()), True)
            size = output.strip().splitlines()[-1] if output.strip() else "?"
            return out({"host": host.name, "remote_path": remote, "local_path": local, "bytes": size})
        limit = max(1, min(int(a.get("max_bytes") or READ_MAX_BYTES), READ_HARD_MAX))
        tail = '2>"$d/e"; rc=$?; [ $rc -eq 0 ] || cat "$d/e"; (exit $rc)'
        rc, output = self._exec(thread_id, self._script(inv, host, remote=f"head -c {limit + 1} -- {_q(remote)}",
                                                        timeout=120, tail=tail), 120)
        if rc != 0:
            return out(fenced({"host": host.name, "remote_path": remote, "returncode": rc,
                               **({"hint": h} if (h := self._hint(rc, output)) else {})},
                              f"ssh:{host.name}:error", output.strip()), True)
        if "\x00" in output:
            return out({"host": host.name, "remote_path": remote,
                        "error": mt.pick(mt.SSH_BINARY)}, True)
        truncated = len(output.encode()) > limit
        content = output.encode()[:limit].decode(errors="replace") if truncated else output
        return out(fenced({"host": host.name, "remote_path": remote, "truncated": truncated},
                          f"ssh:{host.name}:file", content))

    def _scan(self, thread_id: str, inv: Inventory, host: Host) -> tuple[list[tuple[str, str, str]], str | None]:
        """(clés présentées par l'hôte, indice si aucune : refus d'egress, hôte injoignable…)."""
        rc, output = self._exec(thread_id, self._script(inv, host, remote=None, timeout=20, tail="2>&1", scan=True), 20)
        head, _, scanned = output.partition(_KH_MARK)
        keys = [(k, t, b) for k, t, b in parse_scanned(scanned) if k == host.known_key]
        return keys, (None if keys else self._hint(255 if rc in (0, None) else rc, head))

    def _trust(self, thread_id: str, inv: Inventory, host: Host, fp: str, out: Any) -> ToolResult:
        jump = inv.chain(host)[0] if host.jump else None
        if jump is not None and not self.known(jump):
            return out(mt.pick(mt.SSH_JUMP_UNKNOWN).format(name=jump.name), True)
        existing = known_entries(self.known_hosts_path, host.known_key)
        scanned, why = self._scan(thread_id, inv, host)
        if not fp:
            if not scanned:
                return out({"host": host.name, "error": mt.pick(mt.SSH_NO_KEY_RECEIVED),
                            **({"hint": why} if why else {})}, True)
            return out({"host": host.name, "address": f"{host.address}:{host.port}", "role": host.role,
                        "known": bool(existing),
                        "keys": [{"type": t, "fingerprint": fingerprint(b),
                                  "known": any(b == eb for _, eb in existing)} for _, t, b in scanned],
                        "next": mt.pick(mt.SSH_NEXT)})
        if existing:
            return out(mt.pick(mt.SSH_KEY_EXISTS).format(name=host.name), True)
        match = [(t, b) for _, t, b in scanned if fingerprint(b) == fp]
        if not match:
            seen = ", ".join(fingerprint(b) for _, _, b in scanned) or mt.pick(mt.TOOL_NONE)
            return out(mt.pick(mt.SSH_FP_MISMATCH).format(fp=fp, seen=seen), True)
        key_type, key_b64 = match[0]
        append_known(self.known_hosts_path, host.known_key, key_type, key_b64)
        return out({"host": host.name, "trusted": True, "fingerprint": fp, "type": key_type})


class _SessionArgError(Exception):
    def __init__(self, rule: str, why: str) -> None:
        super().__init__(why)
        self.rule, self.why = rule, why


def ssh_subject(call_name: str, arguments: dict[str, Any]) -> str | None:
    """Sujet d'une règle de permission pour un outil ssh : `hôte:commande` ou `hôte:chemin` (ex. `ssh_run(web1:git
    status*)`)."""
    host = str(arguments.get("host") or "").strip()
    if call_name == "ssh_run":
        # espaces et tabulations répétés → un espace ; les RETOURS À LA LIGNE sont gardés : ils séparent des commandes
        # (nokker/qa/command_pieces.py) ; les écraser en espaces ferait passer `docker ps⏎rm x` pour `docker ps rm x`.
        return f"{host}:{re.sub(r'[ \t]+', ' ', str(arguments.get('command') or '')).strip()}"
    if call_name == "ssh_copy":
        return f"{host}:{str(arguments.get('remote_path') or '').strip()}"
    if call_name == "ssh_trust":
        return host
    return None


def is_prod_card(rule: str | None) -> bool:
    """Une carte du plancher prod : décidée par une clé d'appareil seulement (jamais au jeton local)."""
    return bool(rule) and (rule == PROD_RULE or rule.startswith(PROD_RULE + ":"))


__all__ = ["DIAG_TOOLS", "PROD_RULE", "REMOTE_TOOLS", "SSH_CARD_RULE", "SSH_TOOLS", "TRUST_RULE", "SshToolSource", "is_prod_card", "ssh_subject"]
