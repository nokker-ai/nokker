"""nokker/tools/secret_env.py — `terminal_secret_env` : un programme du bac à sable docker, avec des secrets du coffre dans
l'environnement de CE seul processus, sur carte FORTE à chaque appel (docs/TERMINAL-SECRET-ENV.md).

  - Les liaisons sont DÉCLARÉES par la personne (`local.code.secret_env`) : `{<liaison>: {secret, env, programs}}`. Le
    modèle ne cite que des NOMS de liaison, jamais un nom de variable ni un nom du coffre.
  - argv, pas de shell : `docker exec -i -e NOM -w <dossier> <bac> timeout -k 5 N <programme> <args…>`. Aucun `bash -c`
    ni `sh -c` : `$VAR`, `env`, `>`, `;`, `|`, `$()` n'existent pas. Le NOM seul est dans l'argv ; la valeur est dans
    l'environnement du CLIENT docker (comme les serveurs MCP stdio, `CodeToolSource.script_command(env_names=…)`).
  - Hors snapshot : le processus n'est pas lancé par l'environnement de session (`env.execute`, shell de connexion et
    `export -p`) ni par `sandbox_env` : le secret n'entre ni dans le snapshot du bac, ni dans `docker create`.
  - Plancher (`SecretEnvToolSource.floor`, branché devant les permissions comme `SshToolSource.floor`) : carte FORTE
    `ops:prod:secret_env` quel que soit le mode, aucune règle `allow` (session, « toujours ») ni GO écrit ne la lève ;
    `deny` et mode plan refusent encore ; commande « hardline » : refus sans carte. Liaison inconnue, programme non
    listé, secret absent du coffre, backend autre que docker : refus AVANT la carte, message sans valeur.
  - La valeur est lue au coffre APRÈS l'approbation (`SecretResolver.value`, dans `secrets_scope` des noms déclarés),
    ajoutée au caviardage AVANT le lancement, remplacée par `[secret:NOM]` dans la sortie (valeur entière, chaque ligne
    qui la contient, et ses encodages courants), puis le dossier de travail est balayé : un fichier modifié pendant
    l'appel qui la contient est réécrit.
"""
from __future__ import annotations

import base64
import binascii
import logging
import os
import re
import shlex
import subprocess
import threading
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from nokker.approvals.rule_labels import _l
from nokker.core.person_texts import pick
from nokker.core.ports import ToolContext, ToolSpec
from nokker.core.turn import Decision, Effect, Gate, ToolCall, ToolResult, Turn, Verdict
from nokker.secrets.base import NAME_RE, SecretsError
from nokker.secrets.refs import secrets_scope

logger = logging.getLogger(__name__)

TOOL = "terminal_secret_env"
RULE = "ops:prod:secret_env"            # carte forte (préfixe `ops:prod:` : clé d'appareil, jamais de règle durable)
REFUSED_RULE = "ops:secret_env_refused"  # refus avant carte
MAX_BINDINGS = 4
MAX_VARIABLES = 6                        # variables au total par appel (toutes liaisons confondues)
DEFAULT_DENY_ARGS = ("--debug", "--verbose", "-vvv")  # `aws --debug` imprime l'en-tête d'autorisation signé
MAX_PAIRS = 6                            # paires {secret, env} par liaison
DEFAULT_TIMEOUT_S = 60
MAX_TIMEOUT_S = 300
MAX_ARGS = 64
MAX_ARG_CHARS = 4096
MAX_ARGV_CHARS = 16_000
MIN_SECRET_LEN = 8                       # en dessous, le caviardage exact abîmerait tout texte : refus
MAX_OUTPUT_BYTES = 1_000_000
SWEEP_MAX_ENTRIES = 200_000
SWEEP_MAX_FILE_BYTES = 8 * 1024 * 1024
SWEEP_SLACK_NS = 2_000_000_000          # horodatages de fichiers : 2 s de marge avant le lancement
SWEEP_SKIP_DIRS = frozenset({".git"})
SWEEP_LISTED = 10

_BINDING_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_ENV_NAME = re.compile(r"^[A-Z_][A-Z0-9_]*$")
_PROGRAM = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$")
_FORBIDDEN_ENV = frozenset({"PATH", "HOME", "SHELL", "USER", "BASH_ENV", "ENV", "IFS", "NODE_OPTIONS", "PERL5OPT",
                            "PERL5LIB", "RUBYOPT", "RUBYLIB"})
_FORBIDDEN_ENV_PREFIXES = ("LD_", "SSL_CERT_", "NOKKER_", "PYTHON", "DOCKER_")  # DOCKER_* : la valeur passe par le client
_FORBIDDEN_ENV_SUFFIXES = ("_PROXY",)

# ─────────────────────────── textes (à geler HPC, docs/TERMINAL-SECRET-ENV.md) ───────────────────────────
DESCRIPTION = ("Lance UN programme du bac à sable (argv, sans shell) avec des secrets du coffre dans son seul "
               "environnement, après une carte d'approbation forte à chaque appel. Tu ne cites que des liaisons ; la "
               "valeur ne t'est jamais montrée. Liaisons : {bindings}.")
T_NOT_DOCKER = "terminal_secret_env : réservé au bac à sable docker (refusé en backend {backend})."
T_NO_SESSION = "terminal_secret_env : pas de session de code sur ce fil."
T_UNKNOWN_BINDING = "liaison inconnue : {name} (liaisons déclarées : {known})."
T_BINDINGS_REQUIRED = "bindings : au moins une liaison attendue (liste de noms)."
T_TOO_MANY = "bindings : {n} liaisons demandées, {max} au plus."
T_DUPLICATE_BINDING = "bindings : la liaison {name} est citée deux fois."
T_DUPLICATE_ENV = "bindings : la variable {env} est posée deux fois (liaisons {a} et {b})."
T_ARG_DENIED = "argument {arg} refusé avec la liaison {name} : il fait afficher des en-têtes ou des valeurs d'autorisation."
T_CONFIG_DENY = "{where} : `deny_args` doit être une liste d'options (textes sans espace, 32 au plus)."
T_TOO_MANY_VARS = "bindings : {n} variables à poser, {max} au plus par appel."
T_PROGRAM_BAD = "program : un nom de programme seul (sans « / », ni espace), pas un chemin ni une commande."
T_PROGRAM_NOT_LISTED = "programme {program} non autorisé par la liaison {name} (autorisés : {programs})."
T_ARGS_BAD = ("args : une liste de textes ({max} au plus, {chars} caractères chacun, sans caractère nul) ; aucun shell "
              "n'interprète ces arguments.")
T_TIMEOUT_BAD = "timeout : un nombre de secondes (défaut {default}, max {max})."
T_SECRET_MISSING = "secret {secret} de la liaison {name} absent du coffre (nokker secret set {secret})."
T_SECRET_UNAVAILABLE = "secret {secret} de la liaison {name} : coffre indisponible ({why})."
T_SECRET_SHORT = "secret {secret} de la liaison {name} : valeur trop courte pour être caviardée, refusée."
T_SECRET_BAD = "secret {secret} de la liaison {name} : valeur inutilisable dans un environnement (caractère nul)."
T_NOT_CONFIGURED = "terminal_secret_env : aucune liaison déclarée (local.code.secret_env)."
T_START_FAILED = "terminal_secret_env : le client docker n'a pas pu démarrer ({why})."
T_HINT_TIMEOUT = "Délai dépassé : le programme a été interrompu (timeout)."
T_HINT_NOT_FOUND = "Programme introuvable dans le bac à sable (ou non exécutable)."
T_NOTE_SWEPT = ("Valeur d'un secret retrouvée dans {n} fichier(s) du dossier de travail, réécrite avec [secret:NOM] : "
                "{files}.")
T_NOTE_SWEEP_FAILED = "Valeur d'un secret retrouvée mais NON réécrite (droits) dans : {files}. Supprime ces fichiers."
T_NOTE_SWEEP_PARTIAL = "Balayage du dossier de travail incomplet (limite atteinte) : relis les fichiers écrits."
T_CONFIG_ROOT = "local.code.secret_env : un objet {{liaison: {{secret, env, programs}}}} est attendu."
T_CONFIG_NAME = "local.code.secret_env : nom de liaison invalide {name!r} (lettres, chiffres, « _ », « . », « - »)."
T_CONFIG_KEYS = ("local.code.secret_env.{name} : clés attendues programs et secrets (liste de paires {{secret, env}}) "
                 "ou secret + env (reçu : {keys}).")
T_CONFIG_PAIRS = "local.code.secret_env.{name} : `secrets` : 1 à {max} paires {{secret, env}}, sans variable en double."
T_CONFIG_SECRET = "local.code.secret_env.{name} : `secret` doit être un nom du coffre valide."
T_CONFIG_ENV = "local.code.secret_env.{name} : `env` doit être un nom de variable en MAJUSCULES ([A-Z_][A-Z0-9_]*)."
T_CONFIG_ENV_FORBIDDEN = "local.code.secret_env.{name} : la variable {env} est interdite."
T_CONFIG_PROGRAMS = ("local.code.secret_env.{name} : `programs` doit être une liste non vide de noms de programme seuls "
                     "(sans « / »).")
T_CONFIG_TOO_MANY = "local.code.secret_env : {n} liaisons, 64 au plus."

# (A) Vus de la PERSONNE, en quatre langues (gelés HPC 22.12 : une empreinte par texte dans tests/unit/tools/test_secret_env.py) :
# le motif de la carte et la jonction de sa cible (`programme args` + jonction + noms de liaison). Choisis dans la langue du tour.
CARD_REASON = _l(
    "{program} utilise les secrets {names} : confirmation forte demandée à chaque appel, aucune règle ni accord écrit ne la remplace.",
    "{program} uses the secrets {names}: strong confirmation on every call; no rule or written approval replaces it.",
    "{program} verwendet die Zugangsdaten {names}: starke Bestätigung bei jedem Aufruf; keine Regel und keine schriftliche "
    "Zustimmung ersetzt sie.",
    "{program} usa le credenziali {names}: conferma forte a ogni chiamata; nessuna regola né consenso scritto la sostituisce.")
CARD_JOIN = _l(" — secrets : ", " — secrets: ", " — Zugangsdaten: ", " — credenziali: ")

# (B) vus du MODÈLE et (C) de l'opérateur : français seulement (comme `ssh` et `terminal`), gelés HPC.
TEXTS = {k: v for k, v in sorted(globals().items()) if k.startswith("T_") or k == "DESCRIPTION"}


class Refused(Exception):
    """Appel refusé avant tout lancement ; le message est destiné au modèle et ne contient jamais une valeur."""


@dataclass(frozen=True)
class Binding:
    name: str
    pairs: tuple[tuple[str, str], ...]  # (nom au coffre, variable posée)
    programs: tuple[str, ...]
    deny_args: tuple[str, ...] | None = None  # None : la liste globale (`local.code.secret_env_deny_args`)

    @property
    def secrets(self) -> tuple[str, ...]:
        return tuple(sec for sec, _ in self.pairs)

    @property
    def envs(self) -> tuple[str, ...]:
        return tuple(env for _, env in self.pairs)


def forbidden_env(env: str) -> bool:
    return env in _FORBIDDEN_ENV or env.startswith(_FORBIDDEN_ENV_PREFIXES) or env.endswith(_FORBIDDEN_ENV_SUFFIXES)


def parse_deny_args(raw: Any, where: str = "local.code.secret_env_deny_args") -> tuple[str, ...] | None:
    """Liste d'arguments refusés (`[]` = aucun) ; None si absente. ValueError sinon."""
    if raw is None:
        return None
    if (not isinstance(raw, list) or len(raw) > 32
            or not all(isinstance(a, str) and a and not any(c.isspace() for c in a) for a in raw)):
        raise ValueError(T_CONFIG_DENY.format(where=where))
    return tuple(dict.fromkeys(raw))


def parse_bindings(raw: Any) -> dict[str, Binding]:
    """`local.code.secret_env` validé (ValueError au démarrage, message sans valeur). Absent ou vide : aucune liaison."""
    if raw is None or raw == {}:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(T_CONFIG_ROOT)
    if len(raw) > 64:
        raise ValueError(T_CONFIG_TOO_MANY.format(n=len(raw)))
    out: dict[str, Binding] = {}
    for name, spec in raw.items():
        if not isinstance(name, str) or not _BINDING_NAME.fullmatch(name):
            raise ValueError(T_CONFIG_NAME.format(name=name))
        keys = set(spec) - {"deny_args"} if isinstance(spec, dict) else set()
        if not isinstance(spec, dict) or keys not in ({"secret", "env", "programs"}, {"secrets", "programs"}):
            raise ValueError(T_CONFIG_KEYS.format(name=name, keys=sorted(keys) if isinstance(spec, dict) else "?"))
        programs = spec["programs"]
        raw_pairs = spec["secrets"] if "secrets" in spec else [{"secret": spec["secret"], "env": spec["env"]}]
        if (not isinstance(raw_pairs, list) or not 1 <= len(raw_pairs) <= MAX_PAIRS
                or not all(isinstance(x, dict) and set(x) == {"secret", "env"} for x in raw_pairs)):
            raise ValueError(T_CONFIG_PAIRS.format(name=name, max=MAX_PAIRS))
        pairs = []
        for x in raw_pairs:
            secret, env = x["secret"], x["env"]
            if not isinstance(secret, str) or not NAME_RE.fullmatch(secret):
                raise ValueError(T_CONFIG_SECRET.format(name=name))
            if not isinstance(env, str) or not _ENV_NAME.fullmatch(env):
                raise ValueError(T_CONFIG_ENV.format(name=name))
            if forbidden_env(env):
                raise ValueError(T_CONFIG_ENV_FORBIDDEN.format(name=name, env=env))
            pairs.append((secret, env))
        if len({e for _, e in pairs}) != len(pairs):
            raise ValueError(T_CONFIG_PAIRS.format(name=name, max=MAX_PAIRS))
        if (not isinstance(programs, list) or not programs or len(programs) > 16
                or not all(isinstance(p, str) and _PROGRAM.fullmatch(p) for p in programs)):
            raise ValueError(T_CONFIG_PROGRAMS.format(name=name))
        out[name] = Binding(name, tuple(pairs), tuple(dict.fromkeys(programs)),
                            parse_deny_args(spec.get("deny_args"), f"local.code.secret_env.{name}"))
    return out


@dataclass(frozen=True)
class Prepared:
    program: str
    args: tuple[str, ...]
    bindings: tuple[Binding, ...]
    timeout: int

    def command_line(self) -> str:
        return shlex.join([self.program, *self.args])


def _variants(value: str) -> list[str]:
    """Formes sous lesquelles une valeur peut se retrouver dans un fichier ou une sortie : brute, base64 (standard et
    URL, avec ou sans bourrage), hexadécimal, URL-encodée. Les plus longues d'abord."""
    raw = value.encode("utf-8")
    forms = {value}
    for enc in (base64.b64encode(raw), base64.urlsafe_b64encode(raw)):
        s = enc.decode("ascii")
        forms.update({s, s.rstrip("=")})
    h = binascii.hexlify(raw).decode("ascii")
    forms.update({h, h.upper(), urllib.parse.quote(value, safe=""), urllib.parse.quote_plus(value)})
    return sorted((f for f in forms if f), key=len, reverse=True)


def scrub(text: str, pairs: list[tuple[str, str]]) -> str:
    """`text` sans les valeurs (`pairs` : (nom, valeur)) : valeur entière, chaque ligne d'une valeur multiligne, puis
    ses encodages courants, remplacés par `[secret:NOM]`. Les valeurs les plus longues d'abord."""
    for name, value in sorted(pairs, key=lambda p: len(p[1]), reverse=True):
        pieces = {f for f in _variants(value.strip())}
        pieces.update(ln.strip() for ln in value.splitlines() if len(ln.strip()) >= 16)
        for piece in sorted(pieces, key=len, reverse=True):
            if piece:
                text = text.replace(piece, f"[secret:{name}]")
    return text


def sweep_workspace(root: str, since_ns: int, pairs: list[tuple[str, str]]) -> tuple[list[str], list[str], bool]:
    """Fichiers de `root` modifiés depuis `since_ns` qui contiennent une valeur (ou un encodage courant) : réécrits avec
    `[secret:NOM]`. Rend (réécrits, non réécrits, balayage incomplet), chemins relatifs."""
    forms = [(name, [v.encode("utf-8") for v in _variants(value.strip())]) for name, value in pairs]
    fixed: list[str] = []
    failed: list[str] = []
    seen = 0
    partial = False
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [d for d in dirnames if d not in SWEEP_SKIP_DIRS]
        for fname in filenames:
            seen += 1
            if seen > SWEEP_MAX_ENTRIES:
                return fixed, failed, True
            path = os.path.join(dirpath, fname)
            try:
                st = os.lstat(path)
                if not os.path.isfile(path) or os.path.islink(path) or st.st_mtime_ns < since_ns:
                    continue
                if st.st_size > SWEEP_MAX_FILE_BYTES:
                    partial = True
                    continue
                with open(path, "rb") as f:
                    data = f.read()
            except OSError:
                partial = True
                continue
            new = data
            for name, variants in forms:
                for form in variants:
                    if form in new:
                        new = new.replace(form, f"[secret:{name}]".encode())
            if new == data:
                continue
            rel = os.path.relpath(path, root)
            try:
                with open(path, "r+b") as f:
                    f.seek(0)
                    f.write(new)
                    f.truncate()
                fixed.append(rel)
            except OSError:
                failed.append(rel)
    return fixed, failed, partial


def run_client(cmd: list[str], env: dict[str, str], timeout: int) -> tuple[int | None, bytes]:
    """Le client docker, sans shell, entrée standard fermée ; sortie (stdout + stderr) bornée à MAX_OUTPUT_BYTES ;
    délai dur à `timeout` + 15 s (le `timeout` du bac coupe d'abord). (code, octets) ; code None = abandon."""
    proc = subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    chunks: list[bytes] = []
    total = 0
    timer = threading.Timer(timeout + 15, proc.kill)
    timer.start()
    try:
        assert proc.stdout is not None
        while True:
            block = proc.stdout.read(65536)
            if not block:
                break
            if total < MAX_OUTPUT_BYTES:
                chunks.append(block[:MAX_OUTPUT_BYTES - total])
                total += len(chunks[-1])
        proc.wait()
    finally:
        timer.cancel()
        if proc.poll() is None:
            proc.kill()
        if proc.stdout is not None:
            proc.stdout.close()
    return proc.returncode, b"".join(chunks)


@dataclass
class SecretEnvToolSource:
    """`ToolSource` de `terminal_secret_env`. `resolve(fil)` rend la `CodeToolSource` du fil (backend, `root`,
    `script_command`) ou None ; `resolver` : `SecretResolver` du coffre (`value`, `has`) ; `known` : le caviardage du
    noyau (`add(nom, valeur)`) ; `runner` : lance le client docker (remplaçable par les tests)."""

    bindings: dict[str, Binding]
    resolver: Any
    known: Any
    resolve: Callable[[str], Any]
    runner: Callable[[list[str], dict[str, str], int], tuple[int | None, bytes]] = run_client
    deny_args: tuple[str, ...] = DEFAULT_DENY_ARGS  # liste globale, pour les liaisons sans `deny_args`
    core: bool = False
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    # ── schéma ──
    def specs(self) -> list[ToolSpec]:
        listing = "; ".join(f"{b.name} ({'/'.join(b.programs)})" for b in self.bindings.values()) or "aucune"
        return [ToolSpec(
            name=TOOL, description=DESCRIPTION.format(bindings=listing), effect=Effect.DESTRUCTIVE, core=self.core,
            source="builtin:secret_env", fresh=True, parameters={
                "type": "object", "required": ["program", "bindings"], "properties": {
                    "program": {"type": "string", "description": "nom du programme seul (ex. aws), sans chemin"},
                    "args": {"type": "array", "items": {"type": "string"},
                             "description": "arguments, un par élément ; aucun shell ne les interprète"},
                    "bindings": {"type": "array", "items": {"type": "string"}, "maxItems": MAX_BINDINGS,
                                 "description": "noms de liaison (jamais de valeur)"},
                    "timeout": {"type": "integer", "default": DEFAULT_TIMEOUT_S,
                                "description": f"secondes (défaut {DEFAULT_TIMEOUT_S}, max {MAX_TIMEOUT_S})"}}})]

    # ── validation commune (plancher, appel) ──
    def prepare(self, arguments: dict[str, Any]) -> Prepared:
        if not self.bindings:
            raise Refused(T_NOT_CONFIGURED)
        names = arguments.get("bindings")
        if not isinstance(names, list) or not names or not all(isinstance(n, str) for n in names):
            raise Refused(T_BINDINGS_REQUIRED)
        if len(names) > MAX_BINDINGS:
            raise Refused(T_TOO_MANY.format(n=len(names), max=MAX_BINDINGS))
        used: list[Binding] = []
        for n in names:
            b = self.bindings.get(n)
            if b is None:
                raise Refused(T_UNKNOWN_BINDING.format(name=n[:64], known=", ".join(self.bindings) or "aucune"))
            if b in used:
                raise Refused(T_DUPLICATE_BINDING.format(name=n))
            for env in b.envs:
                clash = next((o for o in used if env in o.envs), None)
                if clash is not None:
                    raise Refused(T_DUPLICATE_ENV.format(env=env, a=clash.name, b=b.name))
            used.append(b)
        total = sum(len(b.pairs) for b in used)
        if total > MAX_VARIABLES:
            raise Refused(T_TOO_MANY_VARS.format(n=total, max=MAX_VARIABLES))
        program = arguments.get("program")
        if not isinstance(program, str) or not _PROGRAM.fullmatch(program):
            raise Refused(T_PROGRAM_BAD)
        for b in used:
            if program not in b.programs:
                raise Refused(T_PROGRAM_NOT_LISTED.format(program=program, name=b.name, programs=", ".join(b.programs)))
        args = arguments.get("args", [])
        if (not isinstance(args, list) or len(args) > MAX_ARGS
                or not all(isinstance(a, str) and len(a) <= MAX_ARG_CHARS and "\x00" not in a for a in args)
                or sum(len(a) for a in args) > MAX_ARGV_CHARS):
            raise Refused(T_ARGS_BAD.format(max=MAX_ARGS, chars=MAX_ARG_CHARS))
        for b in used:
            denied = self.deny_args if b.deny_args is None else b.deny_args
            hit = next((a for a in args for d in denied if a == d or a.startswith(d + "=")), None)
            if hit is not None:
                raise Refused(T_ARG_DENIED.format(arg=hit[:64].split("=")[0], name=b.name))
        raw_timeout = arguments.get("timeout")
        if raw_timeout is None:
            timeout = DEFAULT_TIMEOUT_S
        elif isinstance(raw_timeout, bool) or not isinstance(raw_timeout, int):
            raise Refused(T_TIMEOUT_BAD.format(default=DEFAULT_TIMEOUT_S, max=MAX_TIMEOUT_S))
        else:
            timeout = max(1, min(raw_timeout, MAX_TIMEOUT_S))
        return Prepared(program, tuple(args), tuple(used), timeout)

    def _backend_problem(self, thread_id: str) -> tuple[Any, str | None]:
        src = self.resolve(thread_id.split("/sa-", 1)[0])
        if src is None:
            return None, T_NO_SESSION
        backend = getattr(src, "backend", "docker")
        if backend != "docker":
            return src, T_NOT_DOCKER.format(backend=backend)
        return src, None

    def _present(self, b: Binding) -> str | None:
        """Message de refus si un secret de la liaison n'est pas au coffre (sans lire aucune valeur)."""
        try:
            with secrets_scope(b.secrets):
                for secret in b.secrets:
                    if not self.resolver.has(secret):
                        return T_SECRET_MISSING.format(secret=secret, name=b.name)
        except SecretsError as e:
            return T_SECRET_UNAVAILABLE.format(secret=b.secrets[0], name=b.name, why=e.code)
        return None

    # ── plancher (avant les permissions) ──
    def floor(self, call: ToolCall, spec: ToolSpec | None, turn: Turn) -> Verdict | None:
        if call.name != TOOL:
            return None

        def verdict(decision: Decision, rule: str, reason: str, strength: str | None = None) -> Verdict:
            return Verdict(gate=Gate.ACTION, decision=decision, layer=1, rule=rule, reason=reason, subject=call.id,
                           strength=strength)

        _, problem = self._backend_problem(getattr(turn, "thread_id", "") or "")
        if problem is not None:
            return verdict(Decision.DENY, REFUSED_RULE, problem)
        try:
            prep = self.prepare(call.arguments)
        except Refused as e:
            return verdict(Decision.DENY, REFUSED_RULE, str(e))
        from nokker.tools.code import hardline_reason

        why = hardline_reason(prep.command_line())
        if why:
            return verdict(Decision.DENY, "ops:hardline", why)
        for b in prep.bindings:
            if (missing := self._present(b)) is not None:
                return verdict(Decision.DENY, REFUSED_RULE, missing)
        return verdict(Decision.HITL, RULE, pick(CARD_REASON).format(program=prep.program,
                                                                      names=", ".join(b.name for b in prep.bindings)),
                       "strong")

    def describe(self, name: str, arguments: dict[str, Any], thread_id: str) -> dict[str, Any] | None:
        """Champs du journal d'audit : programme et liaisons, jamais les arguments ni une valeur."""
        if name != TOOL:
            return None
        return {"target": f"secret_env:{arguments.get('program')}",
                "bindings": [n for n in arguments.get("bindings", []) if isinstance(n, str)][:MAX_BINDINGS]}

    # ── appel ──
    def call(self, name: str, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult:
        def out(text: str, error: bool = False, exit_code: int | None = None) -> ToolResult:
            return ToolResult(call_id="", name=name, content=text, is_error=error, exit_code=exit_code)

        if name != TOOL:
            return out(f"outil inconnu : {name}", True)
        src, problem = self._backend_problem(ctx.thread_id)
        if problem is not None:  # défense en profondeur : le plancher a déjà refusé
            return out(problem, True)
        try:
            prep = self.prepare(arguments)
            from nokker.tools.code import hardline_reason

            if (why := hardline_reason(prep.command_line())):
                raise Refused(why)
            values = self._values(prep)  # APRÈS l'approbation : la valeur n'est lue qu'ici
        except Refused as e:
            return out(str(e), True)
        pairs = [(secret, values[env]) for b in prep.bindings for secret, env in b.pairs]
        for secret, value in pairs:  # AVANT le lancement : tout ce que le processus dira est déjà caviardé
            self.known.add(secret, value)
        try:
            cmd = src.script_command(ctx.thread_id, ["timeout", "-k", "5", str(prep.timeout), prep.program, *prep.args],
                                     env_names=sorted(values))
        except (PermissionError, RuntimeError) as e:
            return out(scrub(T_START_FAILED.format(why=type(e).__name__), pairs), True)
        client_env = {**os.environ, **values}  # valeurs dans l'environnement du client docker seulement
        started = time.time_ns() - SWEEP_SLACK_NS
        logger.info("terminal_secret_env: %s, liaisons %s", prep.program, [b.name for b in prep.bindings])
        try:
            rc, raw = self.runner(cmd, client_env, prep.timeout)
        except OSError as e:
            return out(scrub(T_START_FAILED.format(why=type(e).__name__), pairs), True)
        text = scrub(raw.decode("utf-8", errors="replace"), pairs)
        notes: list[str] = []
        root = getattr(src, "root", None)
        if root and os.path.isdir(root):
            fixed, failed, partial = sweep_workspace(root, started, pairs)
            if fixed:
                notes.append(T_NOTE_SWEPT.format(n=len(fixed), files=_listed(fixed)))
            if failed:
                notes.append(T_NOTE_SWEEP_FAILED.format(files=_listed(failed)))
            if partial:
                notes.append(T_NOTE_SWEEP_PARTIAL)
        meta: dict[str, Any] = {"returncode": rc, "program": prep.program, "secrets": [b.name for b in prep.bindings]}
        if rc == 124:
            meta["hint"] = T_HINT_TIMEOUT
        elif rc in (126, 127) or "executable file not found" in text:
            meta["hint"] = T_HINT_NOT_FOUND
        from nokker.qa.untrusted import fenced_result
        from nokker.tools.code import _clip

        body = fenced_result(meta, "secret_env:output", _clip(text))
        if notes:
            body += "\n" + "\n".join(notes)
        return out(body, False, exit_code=rc if isinstance(rc, int) else None)

    def _values(self, prep: Prepared) -> dict[str, str]:
        """Valeurs de l'appel `{VARIABLE: valeur}`, lues au coffre dans la portée des noms déclarés."""
        values: dict[str, str] = {}
        with secrets_scope(sec for b in prep.bindings for sec in b.secrets):
            for b in prep.bindings:
                for secret, env in b.pairs:
                    try:
                        value = self.resolver.value(secret)
                    except SecretsError as e:
                        raise Refused(T_SECRET_MISSING.format(secret=secret, name=b.name) if e.code == "missing"
                                      else T_SECRET_UNAVAILABLE.format(secret=secret, name=b.name,
                                                                       why=e.code)) from None
                    if "\x00" in value:
                        raise Refused(T_SECRET_BAD.format(secret=secret, name=b.name))
                    if len(value.strip()) < MIN_SECRET_LEN:
                        raise Refused(T_SECRET_SHORT.format(secret=secret, name=b.name))
                    values[env] = value
        return values


def _listed(files: list[str]) -> str:
    shown = ", ".join(files[:SWEEP_LISTED])
    return shown + (f" (+{len(files) - SWEEP_LISTED})" if len(files) > SWEEP_LISTED else "")


def card_text(arguments: dict[str, Any]) -> str | None:
    """Cible de la carte : `programme args — secrets : <liaisons>` (jamais une valeur : le modèle n'en a pas ; la jonction suit la
    langue de la personne, `CARD_JOIN`)."""
    program = arguments.get("program")
    if not isinstance(program, str) or not program.strip():
        return None
    args = arguments.get("args")
    argv = [program, *[a for a in args if isinstance(a, str)]] if isinstance(args, list) else [program]
    names = arguments.get("bindings")
    shown = ", ".join(n for n in names if isinstance(n, str)) if isinstance(names, list) else ""
    return f"{shlex.join(argv)}{pick(CARD_JOIN)}{shown or '?'}"


__all__ = ["Binding", "CARD_JOIN", "CARD_REASON", "DEFAULT_DENY_ARGS", "MAX_BINDINGS", "MAX_VARIABLES", "REFUSED_RULE", "RULE", "Refused", "SecretEnvToolSource", "TEXTS", "TOOL",
           "card_text", "forbidden_env", "parse_bindings", "parse_deny_args", "run_client", "scrub", "sweep_workspace"]
