"""Exécuteur borné d'un script de l'Atelier (docs/ATELIER.md §4) : UN passage dans le bac `sandboxd`, sans modèle.

Le script n'a aucune donnée de la personne hors son dossier propre (écriture) et les dossiers déclarés (lecture seule) ;
aucun secret dans l'environnement ; son réseau passe par egress, qui n'ouvre QUE les domaines du manifeste. La sortie est
UN objet JSON sur la dernière ligne de stdout (≤ 64 Kio) : `{"value": <JSON>, "summary": "<texte ≤ 500>"}` — « value » est
ce que le passage compare à la dernière valeur. Ce module construit la commande (testable sans docker) et lit le résultat."""
from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from nokker.atelier.spec import Manifest

OUT_MAX = 64 * 1024
SUMMARY_MAX = 500
IMAGE_DEFAULT = "python:3.14-slim"
WORKDIR = "/work"
SANDBOX_LABEL = "nokker.sandbox"
INSTANCE_LABEL = "nokker.instance"
NETWORK_DEFAULT = "nokker-atelier"      # réseau DÉDIÉ (NOKKER_ATELIER_NETWORK) : il ne mène qu'à egress-atelier, jamais à egress, core ni postgres
_HOST_SOCKETS = ("/var/run/docker.sock", "/run/docker.sock")


class RunError(Exception):
    """Un passage a échoué : `code` stable (`timeout`, `exit`, `output_invalid`, `output_too_big`, `launch`)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class RunSpec:
    script_id: str
    run_id: str
    manifest: Manifest
    code_dir: Path          # le code approuvé (monté en lecture seule), tel que le VOIT le démon docker
    data_dir: Path          # le dossier propre du script (lecture et écriture), idem
    proxy_url: str          # `http://nokker:<jeton>@egress-atelier:3128` : le jeton du passage identifie le script (la liste
                            # de domaines est posée côté egress-atelier par le noyau, jamais ici ; 407 sans jeton valide)
    instance: str           # étiquette `nokker.instance` du noyau (exigée par le proxy du socket docker)
    network: str = NETWORK_DEFAULT
    image: str = IMAGE_DEFAULT


def build_argv(spec: RunSpec) -> list[str]:
    """La commande `docker run` d'un passage. Rien n'est hérité de la machine : pas d'env, pas de /root, pas de socket."""
    b = spec.manifest.budget
    argv = ["docker", "run", "--rm", "--name", f"atl-{spec.script_id}-{spec.run_id}"[:60],
            "--label", f"{SANDBOX_LABEL}=atelier", "--label", f"{INSTANCE_LABEL}={spec.instance}",
            "--network", spec.network, "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--pids-limit", "128", "--memory", f"{b['memory_mb']}m", "--memory-swap", f"{b['memory_mb']}m",
            "--cpus", "1", "--user", "65534:65534", "--tmpfs", "/tmp:rw,noexec,nosuid,size=64m",
            "-w", WORKDIR, "-v", f"{spec.code_dir}:/code:ro", "-v", f"{spec.data_dir}:{WORKDIR}:rw"]
    for i, m in enumerate(spec.manifest.mounts):
        argv += ["-v", f"{Path(m).expanduser()}:/mnt/{i}:ro"]
    env = {"HTTPS_PROXY": spec.proxy_url, "HTTP_PROXY": spec.proxy_url, "https_proxy": spec.proxy_url,
           "http_proxy": spec.proxy_url, "NO_PROXY": "", "PYTHONDONTWRITEBYTECODE": "1", "HOME": WORKDIR,
           "ATELIER_SCRIPT": spec.script_id}
    for k, v in env.items():
        argv += ["-e", f"{k}={v}"]
    return [*argv, spec.image, "timeout", "-k", "5", str(b["seconds_per_run"]), "python", f"/code/{spec.manifest.entry}"]


def parse_output(stdout: str) -> dict[str, Any]:
    """La dernière ligne non vide de stdout : un objet JSON `{value, summary?}`."""
    if len(stdout.encode()) > OUT_MAX * 4:
        raise RunError("output_too_big", "sortie trop volumineuse")
    lines = [ln for ln in stdout.splitlines() if ln.strip()]
    if not lines:
        raise RunError("output_invalid", "aucune sortie")
    last = lines[-1].strip()
    if len(last.encode()) > OUT_MAX:
        raise RunError("output_too_big", "sortie trop volumineuse")
    try:
        obj = json.loads(last)
    except ValueError:
        raise RunError("output_invalid", "la dernière ligne n'est pas du JSON") from None
    if not isinstance(obj, dict) or "value" not in obj:
        raise RunError("output_invalid", "objet {value, summary?} attendu")
    summary = obj.get("summary")
    return {"value": obj["value"], "summary": summary[:SUMMARY_MAX] if isinstance(summary, str) else ""}


def sandbox_env(environ: dict[str, str] | None = None) -> dict[str, str]:
    """L'environnement du client docker : UNIQUEMENT le proxy du socket (`DOCKER_HOST`, sandboxd) ; jamais le socket de
    l'hôte, jamais de repli. `RunError("sandbox_unavailable")` si `DOCKER_HOST` manque ou vise le socket de l'hôte."""
    env = os.environ if environ is None else environ
    host = (env.get("DOCKER_HOST") or "").strip()
    if not host:
        raise RunError("sandbox_unavailable", "pas de bac à sable (DOCKER_HOST absent) : aucun passage, aucun repli local")
    low = host.lower()
    if low.startswith("unix://") and low[len("unix://"):] in _HOST_SOCKETS or low in _HOST_SOCKETS:
        raise RunError("sandbox_unavailable", "le socket docker de l'hôte est refusé : seul le proxy du bac à sable est permis")
    if not (low.startswith("tcp://") or low.startswith("unix://")):
        raise RunError("sandbox_unavailable", "DOCKER_HOST illisible")
    return {"DOCKER_HOST": host, "PATH": env.get("PATH", "/usr/local/bin:/usr/bin:/bin"), "HOME": env.get("HOME", "/tmp")}


def run_docker(spec: RunSpec, *, runner: Callable[..., Any] | None = None,
               environ: dict[str, str] | None = None) -> dict[str, Any]:
    """Lance le passage PAR LE PROXY DU BAC À SABLE (échec fermé sinon) ; lève `RunError`. `timeout` du processus = durée du
    budget + marge (le bac se coupe lui-même)."""
    runner = runner or subprocess.run  # résolu à l'appel (les tests le remplacent)
    env = sandbox_env(environ)
    try:
        v = runner(["docker", "version", "--format", "{{.Server.Version}}"], capture_output=True, text=True, timeout=5,
                   check=False, env=env)
    except (OSError, subprocess.SubprocessError):
        raise RunError("sandbox_unavailable", "le bac à sable ne répond pas") from None
    if v.returncode != 0:
        raise RunError("sandbox_unavailable", "le bac à sable ne répond pas")
    budget = spec.manifest.budget["seconds_per_run"]
    try:
        p = runner(build_argv(spec), capture_output=True, text=True, timeout=budget + 15, check=False, env=env)
    except subprocess.TimeoutExpired:
        raise RunError("timeout", f"plus de {budget} s") from None
    except OSError as e:
        raise RunError("launch", f"docker illisible : {type(e).__name__}") from None
    if p.returncode in (124, 137):
        raise RunError("timeout", f"plus de {budget} s")
    if p.returncode != 0:
        tail = " ".join((p.stderr or "").split())[-300:]
        raise RunError("exit", f"code {p.returncode} : {tail}")
    return parse_output(p.stdout or "")
