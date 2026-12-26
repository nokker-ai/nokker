"""Contrat noyau → `egress-atelier` (docs/ATELIER.md §6), validé avec la session qui tient egress et le compose.

Séparation par CONSTRUCTION, pas par règle : le bac d'un script est sur un réseau dédié (`nokker-atelier`) qui ne mène qu'au
service `egress-atelier` (407 sans jeton valide, toujours) ; l'egress historique, core et postgres lui sont invisibles. Le
noyau pose la politique d'un passage par un socket unix (`/run/nokker/atelier/ctl.sock`, volume dédié monté dans core et
egress-atelier, dans aucun bac), AVANT de lancer le conteneur, et la retire à la fin :

    PUT    /v1/tokens/<id>  {token, domains[], expires_at, bytes_out_max, profile: "script"}
    DELETE /v1/tokens/<id>  → {bytes_out, bytes_in, denied[≤ 20 noms d'hôte], connections}
    GET    /v1/healthz

Un secret partagé (fichier 0600) accompagne chaque appel. Pas de profil « public » : les essais de l'Atelier utilisent le même
profil `script`, avec les domaines du BROUILLON (ceux que la carte montrera), sans donnée de la personne dans le bac.
Échec fermé : socket absent ou refus = `RunError("egress_unavailable")`, le conteneur n'est pas lancé."""
from __future__ import annotations

import secrets
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from nokker.atelier.runner import RunError, RunSpec
from nokker.atelier.spec import Manifest

CTL_SOCKET = "/run/nokker/atelier/ctl.sock"
CTL_SECRET = "/run/nokker/atelier/ctl.secret"   # NOKKER_ATELIER_CTL_SECRET_FILE, même volume que le socket
PROXY_HOST = "egress-atelier:3128"
TTL_MARGIN_S = 30
TRIAL_BYTES_OUT = 32 * 1024     # plafond sortant d'un ESSAI (en-têtes compris) : le code vient du modèle, qui voit la conversation


def ensure_secret(path: str | Path) -> str:
    """Le secret partagé (32 octets aléatoires, 0600) : créé par le noyau s'il manque, jamais journalisé."""
    import os

    p = Path(path)
    if p.is_file():
        return p.read_text(encoding="utf-8").strip()
    p.parent.mkdir(parents=True, exist_ok=True)
    value = secrets.token_hex(32)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(value)
    return value


class EgressCtl:
    def __init__(self, socket_path: str = CTL_SOCKET, secret_path: str | Path = "", *,
                 transport: httpx.BaseTransport | None = None) -> None:
        self.secret = ""
        if secret_path and Path(secret_path).is_file():
            self.secret = Path(secret_path).read_text(encoding="utf-8").strip()
        self.client = httpx.Client(transport=transport or httpx.HTTPTransport(uds=socket_path),
                                   base_url="http://egress-atelier", timeout=5.0)

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.secret}"} if self.secret else {}

    def put(self, run_id: str, token: str, manifest: Manifest, now: float, bytes_out_max: int | None = None) -> None:
        body = {"token": token, "domains": list(manifest.domains), "profile": "script",
                "expires_at": int(now + manifest.budget["seconds_per_run"] + TTL_MARGIN_S),
                "bytes_out_max": bytes_out_max if bytes_out_max is not None else manifest.budget["bytes_out_mb"] * 1024 * 1024,
                "max_connections": 16}
        try:
            r = self.client.put(f"/v1/tokens/{run_id}", json=body, headers=self._headers())
        except httpx.HTTPError:
            raise RunError("egress_unavailable", "la sortie réseau du bac ne répond pas : aucun passage") from None
        if r.status_code not in (200, 201, 204):
            raise RunError("egress_unavailable", f"la sortie réseau du bac refuse la politique (HTTP {r.status_code})")

    def delete(self, run_id: str) -> dict[str, Any]:
        try:
            r = self.client.delete(f"/v1/tokens/{run_id}", headers=self._headers())
            data = r.json() if r.status_code == 200 else {}
        except (httpx.HTTPError, ValueError):
            return {}
        return {"bytes_out": int(data.get("bytes_out") or 0), "bytes_in": int(data.get("bytes_in") or 0),
                "denied": [str(h)[:80] for h in (data.get("denied") or [])][:20],
                "connections": int(data.get("connections") or 0)} if isinstance(data, dict) else {}


def guarded_run(ctl: EgressCtl, spec: RunSpec, run_fn: Callable[[RunSpec], dict[str, Any]], *, now: float,
                bytes_out_max: int | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """Pose la politique, lance, la retire TOUJOURS. Rend (résultat du script, rapport d'egress). Le jeton est tiré ici,
    jamais journalisé, jamais dans le code du script ; la liste de domaines vient du manifeste approuvé."""
    token = secrets.token_urlsafe(24)
    ctl.put(spec.run_id, token, spec.manifest, now, bytes_out_max)
    proxied = RunSpec(**{**spec.__dict__, "proxy_url": f"http://nokker:{token}@{PROXY_HOST}"})
    try:
        out = run_fn(proxied)
    finally:
        report = ctl.delete(spec.run_id)
    return out, report


__all__ = ["CTL_SECRET", "CTL_SOCKET", "TRIAL_BYTES_OUT", "EgressCtl", "PROXY_HOST", "ensure_secret", "guarded_run"]
