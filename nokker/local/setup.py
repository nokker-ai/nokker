"""Premier lancement de Nokker Lokkal (docs/LOKKAL.md §7.1) : modèles, coffre local, état de l'onboarding.

- **Coffre local** (`LocalVault`) : clés BYOK et clé du Router, portée `system` du coffre (nokker/secrets/, lot X4) ;
  fournisseur `file` par défaut : chiffrées au repos (Fernet) dans `vault.bin` (0600), avec une clé que l'installeur
  génère dans le `.env` du compose (`NOKKER_LOCAL_SECRET_KEY`) ; `openbao` sur choix explicite. Sans clé, le coffre
  refuse d'écrire : jamais une clé d'API en clair sur le disque. Les clés sont désignées par leur nom (`router`,
  `byok:<nom>`) et ne sortent jamais par l'API.
- **Modèles** : Router (compte lié), BYOK (tout point d'accès compatible OpenAI) ou modèle local (Ollama détecté sur
  l'hôte). Choisir le modèle par défaut rebranche les paliers du noyau en direct (`apply`), sans redémarrage.
- **État** (`setup.json`, à côté du coffre) : ce qui n'est pas secret — points d'accès, modèle par défaut, fait ou non.
"""
from __future__ import annotations

import json
import logging
import os
import platform
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from nokker.secrets.base import SecretsError, SecretsProvider
from nokker.secrets.file import FileSecrets

from nokker.local.tunnel import revocation_code  # noqa: E402

logger = logging.getLogger("nokker.local.setup")
LINK_STATE_NAME = "link_state"  # copie gardée de l'état du lien : `link_state.revoked-<horodatage>` (JSON)
LINK_STATE_KEYS = ("account", "relay_host", "machine_id", "inference_base", "jwks")

SECRET_KEY_ENV = "NOKKER_LOCAL_SECRET_KEY"
ROUTER_URL = "https://router.sokkan.ch/v1"
OLLAMA_CANDIDATES = ("http://127.0.0.1:11434",)
# Profil compose `local-llm` : le service `ollama` du compose (http://ollama:11434), posé par le compose dans cette
# variable (liste séparée par des virgules) ; sans elle, le candidat ci-dessus. `host.docker.internal` n'en fait plus
# partie : dans Lokkal, core sort par egress, qui refuse l'hôte (adresse privée) — un modèle de l'hôte ou du LAN se
# déclare explicitement ici, ou passe par un service de la pile en NO_PROXY (docs/LOKKAL-CORE-EGRESS.md).
OLLAMA_URLS_ENV = "NOKKER_OLLAMA_URLS"


def ollama_candidates() -> tuple[str, ...]:
    urls = tuple(u.strip().rstrip("/") for u in os.environ.get(OLLAMA_URLS_ENV, "").split(",") if u.strip())
    return urls or OLLAMA_CANDIDATES


# Coffre inutilisable (clé absente, fichier illisible, OpenBao scellé ou injoignable) : l'erreur du coffre (X4).
VaultError = SecretsError


class LocalVault:
    """Les clés du noyau (`router`, `byok:<nom>`, `machine_token`) : la portée `system` du coffre (nokker/secrets/),
    donc le fournisseur choisi (`file` : `<state_dir>/vault.bin`, `openbao`). `LocalVault(path)` = fournisseur `file`
    sur ce fichier, clé dans `key_env` seulement (forme d'avant X4, gardée pour les appelants et les tests)."""

    def __init__(self, path: Path | None = None, key_env: str = SECRET_KEY_ENV, *,
                 provider: SecretsProvider | None = None) -> None:
        if provider is None:
            if path is None:
                raise ValueError("LocalVault : path ou provider requis")
            provider = FileSecrets(path=Path(path), scope="system", key_env=key_env, key_file=None, create_key=False)
        self.provider = provider

    def __repr__(self) -> str:
        return f"LocalVault({self.provider!r})"

    def get(self, name: str) -> str | None:
        return self.provider.get(name)

    def put(self, name: str, secret: str) -> None:
        self.provider.set(name, secret)

    def delete(self, name: str) -> None:
        self.provider.delete(name)

    def names(self) -> list[str]:
        try:
            return [i.name for i in self.provider.list()]
        except SecretsError:
            return []


def test_endpoint(base_url: str, api_key: str | None, timeout_s: float = 8.0) -> dict[str, Any]:
    """`GET <base_url>/models` : le point d'accès répond-il, et avec quels modèles ? La clé n'est jamais renvoyée."""
    t0 = time.monotonic()
    try:
        r = httpx.get(base_url.rstrip("/") + "/models", timeout=timeout_s,
                      headers={"Authorization": f"Bearer {api_key}"} if api_key else {})
    except httpx.HTTPError as e:
        return {"ok": False, "models": [], "latency_ms": None, "error": type(e).__name__}
    ms = int((time.monotonic() - t0) * 1000)
    if r.status_code != 200:
        return {"ok": False, "models": [], "latency_ms": ms, "error": f"HTTP {r.status_code}"}
    try:
        models = sorted(str(m.get("id")) for m in (r.json().get("data") or []) if m.get("id"))
    except (ValueError, AttributeError):
        models = []
    return {"ok": True, "models": models, "latency_ms": ms}


def test_anthropic_endpoint(base_url: str, api_key: str | None, timeout_s: float = 8.0) -> dict[str, Any]:
    """Comme `test_endpoint`, pour un point d'accès au format Anthropic : `GET <base_url>/v1/models`, clé en
    `x-api-key`. La clé n'est jamais renvoyée."""
    from nokker.providers.anthropic import DEFAULT_VERSION

    base = base_url.rstrip("/")
    url = base + ("/models" if base.endswith("/v1") else "/v1/models")
    headers = {"anthropic-version": DEFAULT_VERSION}
    if api_key:
        headers["x-api-key"] = api_key
    t0 = time.monotonic()
    try:
        r = httpx.get(url, timeout=timeout_s, headers=headers)
    except httpx.HTTPError as e:
        return {"ok": False, "models": [], "latency_ms": None, "error": type(e).__name__}
    ms = int((time.monotonic() - t0) * 1000)
    if r.status_code != 200:
        return {"ok": False, "models": [], "latency_ms": ms, "error": f"HTTP {r.status_code}"}
    try:
        models = sorted(str(m.get("id")) for m in (r.json().get("data") or []) if m.get("id"))
    except (ValueError, AttributeError):
        models = []
    return {"ok": True, "models": models, "latency_ms": ms}


def byok_format(raw: Any) -> str:
    """Format d'une entrée byok : absent = `openai` ; `anthropic` = `/v1/messages` (docs/NOKKAN-ANTHROPIC.md)."""
    value = str(raw or "openai").strip().lower()
    if value not in ("openai", "anthropic"):
        raise ValueError("byok : format openai | anthropic")
    return value


def detect_local_models(candidates: tuple[str, ...] | None = None) -> list[dict[str, Any]]:
    out = []
    for base in candidates or ollama_candidates():
        try:
            r = httpx.get(base + "/api/tags", timeout=1.5)
        except httpx.HTTPError:
            continue
        if r.status_code == 200:
            names = sorted(str(m.get("name")) for m in (r.json().get("models") or []) if m.get("name"))
            out.append({"runtime": "ollama", "url": base, "models": names})
            break
    return out


@dataclass
class LocalSetup:
    state_path: Path
    vault: LocalVault
    detect: Any = detect_local_models
    test: Any = test_endpoint
    test_anthropic: Any = test_anthropic_endpoint  # entrées byok `format: anthropic`
    state: dict[str, Any] = field(default_factory=dict)
    # Modèle affiché pour « router » sans choix explicite : le palier Ship de la config (posé par `serve`). Le lien
    # ne fige alors AUCUN modèle : Ship et Deep gardent les paliers de la config (Nina sur Ship, Deep en escalade).
    router_default: str = ""
    # Vrai quand un palier de la config sert déjà (sa clé est dans l'environnement : posé par `serve`). Une entrée byok
    # ajoutée sans `default` ne devient alors pas le défaut et ne remplace ni Ship ni Deep à chaud : byok ne sert que
    # le fil ou le défaut que la personne choisit. None (défaut) : le comportement d'avant (docs/LOKKAL.md §7.1).
    tiers_ready: Any = None

    def __post_init__(self) -> None:
        if self.state_path.is_file():
            self.state = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.state.setdefault("done", False)
        self.state.setdefault("byok", [])
        self.state.setdefault("default", None)

    def _save(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.state_path)

    def view(self) -> dict[str, Any]:
        names = set(self.vault.names())
        return {"done": bool(self.state["done"]),
                "models": {"router": {"linked": "router" in names, "account": self.state.get("account"),
                                      "model": self.state.get("router_model") or self.router_default or None},
                           "byok": [{"name": b["name"], "base_url": b["base_url"], "model": b.get("model"),
                                     "ok": b.get("ok"), "models": b.get("models") or [], "has_key": f"byok:{b['name']}" in names,
                                     **({"format": b["format"]} if b.get("format") else {})}
                                    for b in self.state["byok"]],
                           "local": self.detect()},
                "default": self.state["default"],
                "connectors": [],
                "channels": [{"kind": "telegram", "state": self.state.get("telegram", "absent")}]}

    def test_model(self, body: dict[str, Any]) -> dict[str, Any]:
        base = str(body.get("base_url") or "")
        if not base.startswith(("http://", "https://")):
            return {"ok": False, "models": [], "latency_ms": None, "error": "base_url http(s) requise"}
        test = self.test_anthropic if byok_format(body.get("format")) == "anthropic" else self.test
        return test(base, body.get("api_key") or None)

    def put_models(self, body: dict[str, Any]) -> dict[str, Any]:
        """Enregistre les BYOK (clé au coffre, jamais dans l'état) et le modèle par défaut. Tout est validé avant
        d'écrire : un refus (ValueError, 400) ne touche ni l'état ni le coffre."""
        entries = self.state["byok"]
        keys: dict[str, str] = {}
        if "byok" in body:
            entries = []
            for b in body.get("byok") or []:
                name, base = str(b.get("name") or "").strip(), str(b.get("base_url") or "").strip()
                if not name or not base.startswith(("http://", "https://")):
                    raise ValueError("byok : name et base_url http(s) requis")
                fmt = byok_format(b.get("format"))
                if b.get("api_key"):
                    keys[name] = str(b["api_key"])
                model = str(b["model"]).strip() if isinstance(b.get("model"), str) and b["model"].strip() else None
                ok, models = b.get("ok") if isinstance(b.get("ok"), bool) else None, None
                if ok is None:  # pas de verdict du client : le point d'accès est testé ici (jamais la clé renvoyée)
                    prev = next((x for x in self.state["byok"] if x["name"] == name), None)
                    key = keys.get(name) or self.vault.get(f"byok:{name}") or None
                    if (prev is not None and prev["base_url"] == base and prev.get("ok") is not None
                            and not keys.get(name) and byok_format(prev.get("format")) == fmt):
                        ok, models = prev["ok"], prev.get("models")
                    else:
                        t = (self.test_anthropic if fmt == "anthropic" else self.test)(base, key)
                        ok, models = bool(t.get("ok")), list(t.get("models") or [])
                elif isinstance(b.get("models"), list):
                    models = [str(m) for m in b["models"]]
                entry = {"name": name, "base_url": base, "model": model, "ok": ok}
                if models:
                    entry["models"] = models
                if fmt == "anthropic":  # absent = openai : l'état d'une entrée d'avant ne change pas
                    entry["format"] = fmt
                entries.append(entry)
        by_name = {e["name"]: e for e in entries}
        default = self.state["default"]
        if "default" in body:
            default = str(body["default"])
            if not (default == "router" or default.startswith(("byok:", "local:"))):
                raise ValueError("default : router | byok:<nom> | local:<url>|<modèle>")
        if default and default.startswith("byok:"):
            entry = by_name.get(default[5:])
            if entry is None:
                if "default" in body:
                    raise ValueError(f"default : aucune entrée byok « {default[5:]} »")
                default = None  # l'entrée par défaut a été retirée : le défaut est vidé
            elif not entry.get("model"):
                if "default" in body:
                    raise ValueError(f"default : l'entrée byok « {default[5:]} » n'a pas de modèle")
                default = None
        if default is None and self.state["default"] is None and "default" not in body:
            tested = [e for e in entries if e.get("ok") and (e.get("model") or e.get("models"))]
            serving = bool(self.tiers_ready()) if callable(self.tiers_ready) else False
            if len(entries) == 1 and len(tested) == 1 and not serving:  # une seule entrée testée, pas de défaut donné : la sienne
                e = tested[0]
                e["model"] = e.get("model") or e["models"][0]
                default = f"byok:{e['name']}"
        # Écriture.
        for name, key in keys.items():
            self.vault.put(f"byok:{name}", key)
        for old in self.state["byok"]:  # une entrée retirée de la liste emporte sa clé du coffre
            if old["name"] not in by_name:
                self.vault.delete(f"byok:{old['name']}")
        self.state["byok"] = entries
        self.state["default"] = default
        if self.state["done"] and not self.usable():
            self.state["done"] = False  # plus aucun modèle : la configuration est à refaire
        self._save()
        return self.view()

    def usable(self) -> bool:
        """Un modèle par défaut utilisable existe (clé du Router au coffre, ou entrée byok / modèle local avec modèle)."""
        try:
            chosen = self.provider_for_default()
        except SecretsError:
            return False
        # « router » sans modèle choisi : les paliers de la config servent (modèle vide voulu)
        return chosen is not None and (bool(chosen[2]) or self.state.get("default") == "router")

    def has_model(self, tier_keys: bool = False) -> bool:
        """Au moins un modèle joignable en principe : compte relié au Router, entrée byok avec modèle, modèle par défaut
        utilisable, ou (`tier_keys`) palier de la config dont la clé est dans l'environnement. `done` n'y compte pas."""
        try:
            if "router" in self.vault.names() or self.usable():
                return True
        except SecretsError:
            pass
        return tier_keys or any(b.get("model") for b in self.state["byok"])

    def done(self) -> dict[str, Any]:
        self.state["done"] = True
        self._save()
        return {"done": True}

    def model_catalog(self) -> dict[str, tuple[str, str, bool]]:
        """Modèles que la personne peut choisir pour UN fil : modèle -> (base_url, clé, clé_de_la_personne). Entrées byok
        (modèle choisi et modèles testés ; clé de l'entrée), puis modèle du compte relié au Router (clé du lien, qui
        n'est pas celle de la personne), puis modèle local par défaut. Le premier à nommer un modèle le garde. Les clés
        ne sortent pas de la machine (l'appelant en fait un fournisseur) ; coffre illisible : entrées sans clé omises."""
        out: dict[str, tuple[str, str, bool]] = {}
        for b in self.state["byok"]:
            try:
                key = self.vault.get(f"byok:{b['name']}") or ""
            except SecretsError:
                continue
            for m in [b.get("model"), *(b.get("models") or [])]:
                if m:
                    out.setdefault(str(m), (b["base_url"], key, True))
        try:
            router_key = self.vault.get("router")
        except SecretsError:
            router_key = None
        model = self.state.get("router_model") or self.router_default
        if router_key and model:
            out.setdefault(model, (self.state.get("inference_base") or ROUTER_URL, router_key, False))
        d = self.state.get("default") or ""
        if d.startswith("local:"):
            url, _, m = d[6:].partition("|")
            if m:
                out.setdefault(m, (url.rstrip("/") + "/v1", "", True))
        return out

    def model_format(self, model: str) -> str:
        """Format de l'API d'un modèle de `model_catalog` : celui de l'entrée byok qui le nomme la première (même ordre
        que le catalogue), `anthropic` si elle le déclare ; sinon `openai` (Router, modèle local, modèle inconnu)."""
        for b in self.state["byok"]:
            try:
                self.vault.get(f"byok:{b['name']}")
            except SecretsError:
                continue  # entrée omise du catalogue : elle ne nomme rien
            if model in [b.get("model"), *(b.get("models") or [])]:
                return byok_format(b.get("format"))
        return "openai"

    def default_format(self) -> str:
        """Format de l'API du modèle par défaut choisi : `anthropic` pour une entrée byok qui le déclare, sinon
        `openai` (Router, modèle local, entrée byok sans format)."""
        d = self.state.get("default") or ""
        if d.startswith("byok:"):
            b = next((x for x in self.state["byok"] if x["name"] == d[5:]), None)
            return byok_format(b.get("format")) if b else "openai"
        return "openai"

    def default_models(self) -> list[str] | None:
        """Modèles que le point d'accès du défaut `byok:` a rendus à son dernier sondage (`GET /models`), ou None quand on
        ne peut pas le savoir (défaut non byok, entrée sans sondage réussi, catalogue vide)."""
        d = self.state.get("default") or ""
        if not d.startswith("byok:"):
            return None
        b = next((x for x in self.state["byok"] if x["name"] == d[5:]), None)
        names = [str(m) for m in (b.get("models") if b else None) or []]
        return names if (b and b.get("ok") is not False and names) else None

    def provider_for_default(self) -> tuple[str, str, str] | None:
        """(base_url, clé, modèle) du modèle par défaut choisi, ou None s'il n'y en a pas encore."""
        d = self.state.get("default")
        if not d:
            return None
        if d == "router":
            key = self.vault.get("router")
            base = self.state.get("inference_base") or ROUTER_URL
            # modèle vide : « les paliers de la config » (default_model_applier), jamais un modèle figé ici
            return (base, key, self.state.get("router_model") or "") if key else None
        if d.startswith("byok:"):
            name = d[5:]
            b = next((x for x in self.state["byok"] if x["name"] == name), None)
            return (b["base_url"], self.vault.get(d) or "", b.get("model") or "") if b else None
        url, _, model = d[6:].partition("|")  # local:<url>|<modèle>
        return (url.rstrip("/") + "/v1", "", model)





def _notice(raw: Any) -> dict[str, Any] | None:
    """Une note de `moderation_notices` (nokker.ai, §7.26 point 6), réduite à ce que la page garde : `page_id`,
    `public_sha256`, `at`, `reason`, `appeal` {fr, en}. Tout autre champ est jeté ; une note illisible aussi."""
    if not isinstance(raw, dict):
        return None
    page_id, sha = raw.get("page_id"), raw.get("public_sha256")
    if not (isinstance(page_id, str) or isinstance(sha, str)) or not all(v is None or isinstance(v, str)
                                                                         for v in (page_id, sha)):
        return None
    at = raw.get("at")
    reason = raw.get("reason")
    appeal = raw.get("appeal") if isinstance(raw.get("appeal"), dict) else {}
    return {"page_id": page_id, "public_sha256": sha,
            "at": float(at) if isinstance(at, (int, float)) and not isinstance(at, bool) else None,
            "reason": reason[:500] if isinstance(reason, str) and reason else None,
            "appeal": {k: str(appeal[k])[:300] for k in ("fr", "en") if isinstance(appeal.get(k), str)} or None}

def _err(code: str, message: str) -> dict[str, Any]:
    return {"error": {"code": code, "message": message}}


# Valeurs rendues à l'installeur, qui les lit avec `sed` (deploy/lokkal/install.sh, `sites_field`) : ASCII imprimable
# sans guillemet ni barre oblique inverse (donc sans échappement JSON possible), non vides ; registre = hôte[:port].
_SAFE_VALUE = re.compile(r'^[\x21\x23-\x5b\x5d-\x7e]{1,512}$')
_REGISTRY_HOST = re.compile(r"^[A-Za-z0-9.-]+(:[0-9]{1,5})?$")


def _arm64(arch: str) -> bool:
    return str(arch or "").lower() in ("aarch64", "arm64", "armv8", "armv8l")


@dataclass
class LocalLink:
    """Lien de Lokkal avec un compte nokker.ai, par flux d'appareil (docs/LOKKAL.md §7.2), côté machine.

    Côté nokker.ai (à écrire dans le noyau de la bêta, train ≥ 2.11) : `POST /v1/link/device` → `{device_code,
    user_code, verification_uri, expires_in, interval}` ; `POST /v1/link/token {device_code}` → `{state:
    pending|approved|expired|denied, api_key?, account?}` (la clé du Router, limitée à l'inférence, n'est rendue
    qu'une fois) ; `POST /v1/link/revoke` (Bearer = cette clé). Ici : la clé va au coffre local, jamais à l'API."""

    setup: LocalSetup
    base_url: str = "https://app.nokker.ai"
    client: Any = None  # httpx.Client injectable (tests)
    _pending: dict[str, Any] = field(default_factory=dict)
    _pages_public: tuple[bool, float] | None = None  # (droit de publier, lu à), §7.26
    # Pages de cette machine retirées par la modération de nokker.ai (§7.26 point 6), lues dans la même réponse :
    # `{page_ids, public_sha256}` ; None = jamais su (nokker.ai sans registre ou injoignable : on ne touche à rien).
    moderation: dict[str, list[str]] | None = None
    # Appelé (sans argument) une fois que la clé et le jeton de machine sont au coffre : la clé du lien et le tunnel
    # sont pris en compte sans redémarrage (LocalApi.link_approved). Une panne ici ne casse pas la réponse du lien.
    on_approved: Any = None
    machine_arch: Any = platform.machine  # architecture de l'hôte (le conteneur du noyau tourne en natif) ; tests
    _revoke_seen: float | None = None  # 1ʳᵉ réponse de révocation explicite (à confirmer au contrôle suivant)
    _checked_at: float = 0.0  # dernier contrôle du jeton de machine auprès de nokker.ai (révocation côté compte)
    CHECK_EVERY_S = 60.0

    def _http(self) -> Any:
        return self.client or httpx.Client(timeout=10.0)

    def start(self, machine: str) -> dict[str, Any]:
        r = self._http().post(self.base_url.rstrip("/") + "/v1/link/device", json={"client": "lokkal",
                                                                                     "machine": machine})
        r.raise_for_status()
        d = r.json()
        self._pending = {"device_code": d["device_code"], "expires_at": time.time() + int(d.get("expires_in", 600))}
        return {k: d[k] for k in ("user_code", "verification_uri", "expires_in", "interval") if k in d}

    def pages_token(self, page_id: str, embed: bool = False, download: bool = False) -> dict[str, Any] | None:
        """Lien d'entrée sur `<nom>--pages.nokker.app` pour une page de cette machine (docs/BUBBLES.md §10.3), demandé
        à nokker.ai avec le jeton de machine : `{url, expires_at}`, ou None sans lien / nokker.ai injoignable."""
        token = self.setup.vault.get("machine_token")
        if not token:
            return None
        try:
            r = self._http().post(self.base_url.rstrip("/") + "/v1/gateway/pages-token",
                                  json={"page_id": page_id, "embed": bool(embed), "download": bool(download)},
                                  headers={"Authorization": f"Bearer {token}"})
            return r.json() if r.status_code == 200 else None
        except (httpx.HTTPError, ValueError):
            return None

    def sites_registry(self) -> tuple[int, dict[str, Any]]:
        """Identifiants de LECTURE de l'image privée `sites-chrome` (docs/CONNECTED-SITES.md §3.1.1), demandés à
        nokker.ai avec le jeton de machine (`POST /v1/lokkal/sites-registry`) et rendus tels quels à l'appelant
        (installeur, CLI) : ni le coffre, ni l'état, ni le journal n'en gardent rien. (statut, corps) ; erreurs
        `{error: {code, message}}` : unsupported_arch 400, not_linked 409, forbidden 403, quota_exceeded 429 (+
        retry_after_s), sites_registry_unavailable 503, link_unavailable 503. L'installeur lit la réponse avec `sed` :
        une valeur qui contiendrait un guillemet, une barre oblique inverse ou un caractère de contrôle n'est jamais
        rendue (503 sites_registry_unavailable plutôt que du JSON échappé)."""
        if _arm64(self.machine_arch()):  # Google Chrome n'existe qu'en amd64 sous Linux : refus avant tout appel
            return 400, _err("unsupported_arch", "sites connectés : hôte amd64 seulement (Google Chrome n'existe "
                                                 "pas en arm64 sous Linux)")
        token = self.setup.vault.get("machine_token")
        if not token:
            return 409, _err("not_linked", "machine non liée à un compte nokker.ai")
        try:
            r = self._http().post(self.base_url.rstrip("/") + "/v1/lokkal/sites-registry", json={},
                                  headers={"Authorization": f"Bearer {token}"})
        except httpx.HTTPError:
            return 503, _err("link_unavailable", "nokker.ai injoignable")
        # 502/503/504 : passerelle ou service de nokker.ai en panne (page HTML du CDN comprise, vu le 06.11 sur un
        # vrai 502 Cloudflare) : registre indisponible pour l'instant, PAS un lien coupé
        if r.status_code in (502, 503, 504):
            return 503, _err("sites_registry_unavailable", "registre privé des sites connectés indisponible")
        try:
            body = r.json()
        except ValueError:
            return 503, _err("link_unavailable", "réponse illisible de nokker.ai")
        if not isinstance(body, dict):
            return 503, _err("link_unavailable", "réponse illisible de nokker.ai")
        if r.status_code == 200:
            out = {k: body.get(k) for k in ("registry", "username", "password", "expires_at")}
            if not all(isinstance(v, str) and _SAFE_VALUE.match(v) for v in out.values()) \
                    or not _REGISTRY_HOST.match(out["registry"]):
                logger.warning("sites-registry : réponse de nokker.ai inutilisable par l'installeur (valeur vide ou "
                               "caractère interdit) : refusée")
                return 503, _err("sites_registry_unavailable", "identifiants du registre inutilisables")
            return 200, out
        if r.status_code == 429:
            wait = body.get("retry_after_s")
            out = _err("quota_exceeded", "trop de demandes d'accès aujourd'hui : réessayer plus tard")
            out["retry_after_s"] = wait if isinstance(wait, int) and not isinstance(wait, bool) and wait > 0 else 3600
            return 429, out
        if r.status_code in (400, 403):  # nœud téléphone (phone_scope), compte refusé
            return 403, _err("forbidden", "accès à l'image refusé par nokker.ai (compte ou machine)")
        # 401 (jeton de machine révoqué : lien coupé) et tout autre statut
        return 503, _err("link_unavailable", "lien avec nokker.ai coupé ou refusé")

    def pages_public(self, ttl_s: float = 300.0) -> bool:
        """nokker.ai dit-il que ce compte peut publier des pages (abonné ou compte vérifié, §7.26) ? Lu dans
        `GET /v1/gateway/machine` (jeton de machine), gardé `ttl_s` ; faux sans lien ou si nokker.ai ne répond pas."""
        token = self.setup.vault.get("machine_token")
        if not token:
            return False
        now = time.time()
        if self._pages_public is not None and now - self._pages_public[1] < ttl_s:
            return self._pages_public[0]
        try:
            r = self._http().get(self.base_url.rstrip("/") + "/v1/gateway/machine",
                                 headers={"Authorization": f"Bearer {token}"})
            body = (r.json() or {}) if r.status_code == 200 else {}
            ok = body.get("pages_public") is True
        except (httpx.HTTPError, ValueError, AttributeError):
            return False
        if isinstance(body.get("moderated_pages"), list) and isinstance(body.get("moderated_public"), list):
            self.moderation = {"page_ids": [str(x) for x in body["moderated_pages"]],
                               "public_sha256": [str(x) for x in body["moderated_public"]]}
            if isinstance(body.get("moderation_notices"), list):  # exposé des motifs (§7.26 point 6)
                self.moderation["notices"] = [n for n in map(_notice, body["moderation_notices"]) if n is not None]
        self._pages_public = (ok, now)
        return ok

    def purge_public(self, page_id: str) -> str:
        """Dépublier sans miroir en marche : la copie publique de la page, s'il y en a une chez nokker.ai, est retirée
        (`DELETE /v1/mirror/pages/{id}/public`). `done`, `none` (pas de lien), `pending` (nokker.ai injoignable)."""
        token = self.setup.vault.get("machine_token")
        if not token:
            return "none"
        try:
            r = self._http().delete(self.base_url.rstrip("/") + f"/v1/mirror/pages/{page_id}/public",
                                    headers={"Authorization": f"Bearer {token}"})
            return "done" if r.status_code in (200, 404) else "pending"
        except httpx.HTTPError:
            return "pending"

    def _machine_revoked(self) -> bool:
        """Le jeton de machine est-il refusé par nokker.ai (« Délier » côté compte : 401/403/404 sur `GET /v1/gateway/machine`) ? Contrôle borné à
        un par minute ; une panne réseau ou un 5xx ne dit RIEN (le lien est gardé)."""
        token = self.setup.vault.get("machine_token")
        if not token or time.time() - self._checked_at < self.CHECK_EVERY_S:
            return False
        self._checked_at = time.time()
        try:
            r = self._http().get(self.base_url.rstrip("/") + "/v1/gateway/machine", headers={"Authorization": f"Bearer {token}"})
        except httpx.HTTPError:
            self._revoke_seen = None
            return False
        # Révocation = le JSON du NOYAU avec un code reconnu, confirmé par une 2ᵉ réponse identique, au moins CHECK_EVERY_S plus
        # tard : un 401/403/404 d'ingress ou de Cloudflare (HTML) pendant un déploiement n'efface jamais le lien.
        if r.status_code in (401, 403, 404) and revocation_code(r.content):
            if self._revoke_seen is None:
                self._revoke_seen = time.time()
                logger.warning("jeton de machine refusé par nokker.ai : à confirmer au prochain contrôle, lien gardé")
                return False
            return True
        self._revoke_seen = None
        return False

    def forget_revoked(self) -> dict[str, Any]:
        """Retire le lien local d'une machine que nokker.ai a RÉVOQUÉE : rien à révoquer là-bas (c'est déjà fait), seulement la clé, le jeton et l'état d'ici."""
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        try:  # le reste du lien (compte, relais, machine, clés publiques épinglées) : sans lui la clé et le jeton ne suffisent pas
            if not self.setup.vault.get("router") and not self.setup.vault.get("machine_token"):
                raise LookupError("rien à garder (déjà retiré)")
            snap = {k: self.setup.state.get(k) for k in LINK_STATE_KEYS}
            snap["default"] = self.setup.state.get("default") if self.setup.state.get("default") == "router" else None
            self.setup.vault.put(f"{LINK_STATE_NAME}.revoked-{stamp}", json.dumps(snap, ensure_ascii=False))
        except LookupError:
            pass
        except Exception:  # noqa: BLE001
            logger.warning("état de l'ancien lien non gardé")
        for name in ("router", "machine_token"):
            # Le lien n'est pas détruit : la valeur est gardée sous `<nom>.revoked-<horodatage>` (restaurable à la main si la
            # révocation s'avérait fausse) ; seul le nom actif disparaît.
            try:
                value = self.setup.vault.get(name)
                if value:
                    self.setup.vault.put(f"{name}.revoked-{stamp}", value)
            except Exception:  # noqa: BLE001 — coffre en échec : rien n'est gardé, le lien est retiré quand même
                logger.warning("ancien lien non gardé (%s)", name)
            self.setup.vault.delete(name)
        self.setup.state["account"] = None
        self.setup.state["relay_host"] = None
        self.setup.state["machine_id"] = None
        if self.setup.state.get("default") == "router":
            self.setup.state["default"] = None
        self.setup._save()
        return {"state": "unlinked", "revoked": True}

    def restore_revoked(self, stamp: str | None = None) -> dict[str, Any]:
        """Remet en place le lien gardé par `forget_revoked` (révocation jugée fausse) : le plus récent, ou celui de `stamp`
        (`YYYYMMDDTHHMMSSZ`). Refus s'il y a déjà un lien actif. Le tunnel et la clé du Router repartent comme après une
        approbation. Une seule commande : `POST /v1/local/link/restore` (docs/LOKKAL.md)."""
        names = self.setup.vault.names()
        if "router" in names:
            return {"state": "approved", "restored": False, "reason": "lien déjà actif"}
        stamps = sorted(n.split(".revoked-", 1)[1] for n in names if n.startswith(f"{LINK_STATE_NAME}.revoked-"))
        stamps = [t for t in stamps if (stamp is None or t == stamp)
                  and f"router.revoked-{t}" in names and f"machine_token.revoked-{t}" in names]
        if not stamps:
            return {"state": "unlinked", "restored": False, "reason": "aucun ancien lien gardé"}
        chosen = stamps[-1]
        try:
            snap = json.loads(self.setup.vault.get(f"{LINK_STATE_NAME}.revoked-{chosen}") or "{}")
            router, token = self.setup.vault.get(f"router.revoked-{chosen}"), self.setup.vault.get(f"machine_token.revoked-{chosen}")
        except (ValueError, VaultError):
            return {"state": "unlinked", "restored": False, "reason": "ancien lien illisible"}
        if not router or not token or not isinstance(snap, dict):
            return {"state": "unlinked", "restored": False, "reason": "ancien lien incomplet"}
        # nokker.ai refuse-t-il TOUJOURS cette machine ? Alors rien n'est remis (plutôt que remettre puis retirer). Injoignable ou
        # en erreur : on remet (la révocation, si elle est vraie, sera reconfirmée deux fois puis le lien retiré de nouveau).
        try:
            r = self._http().get(self.base_url.rstrip("/") + "/v1/gateway/machine", headers={"Authorization": f"Bearer {token}"})
            if r.status_code in (401, 403, 404) and revocation_code(r.content):
                return {"state": "unlinked", "restored": False, "reason": "machine toujours révoquée par nokker.ai"}
        except httpx.HTTPError:
            pass
        self.setup.vault.put("router", router)
        self.setup.vault.put("machine_token", token)
        for k in LINK_STATE_KEYS:
            if snap.get(k) is not None:
                self.setup.state[k] = snap[k]
        if snap.get("default") == "router" and not self.setup.state.get("default"):
            self.setup.state["default"] = "router"
        self.setup._save()
        for n in (f"router.revoked-{chosen}", f"machine_token.revoked-{chosen}", f"{LINK_STATE_NAME}.revoked-{chosen}"):
            try:  # le jeton est redevenu actif : ses copies ne restent pas au coffre
                self.setup.vault.delete(n)
            except Exception:  # noqa: BLE001
                logger.warning("copie de l'ancien lien non effacée après restauration")
        self._revoke_seen = None
        self._checked_at = 0.0
        if self.on_approved is not None:
            try:
                self.on_approved()
            except Exception as e:  # noqa: BLE001 — le lien est remis ; seul le type est journalisé
                logger.warning("lien restauré mais effets non appliqués (%s)", type(e).__name__)
        return {"state": "approved", "restored": True, "account": self.setup.state.get("account")}

    def status(self) -> dict[str, Any]:
        if "router" in self.setup.vault.names():
            if self._machine_revoked():
                return self.forget_revoked()
            return {"state": "approved", "account": self.setup.state.get("account")}
        if not self._pending:
            return {"state": "unlinked"}  # aucun lien demandé (« expired » = un flux commencé puis échu)
        if time.time() > self._pending["expires_at"]:
            self._pending = {}
            return {"state": "expired"}
        r = self._http().post(self.base_url.rstrip("/") + "/v1/link/token",
                              json={"device_code": self._pending["device_code"]})
        if r.status_code == 429:  # sondé trop vite (nokker.ai, limite par code et par IP) : toujours en attente
            try:
                wait = int((r.json() or {}).get("retry_after_s") or 5)
            except (ValueError, TypeError, AttributeError):
                wait = 5
            return {"state": "pending", "retry_after_s": wait}
        r.raise_for_status()
        d = r.json()
        state = str(d.get("state") or "pending")
        if state == "approved" and d.get("api_key"):
            self.setup.vault.put("router", str(d["api_key"]))
            if d.get("machine_token"):  # passerelle (§7.5) : le tunnel s'authentifie avec, le relais publie relay_host
                self.setup.vault.put("machine_token", str(d["machine_token"]))
                self.setup.state["relay_host"] = d.get("relay_host")
            if d.get("inference_base"):  # §7.2 révisé : l'inférence passe par le noyau de nokker.ai
                self.setup.state["inference_base"] = d["inference_base"]
            self.setup.state["machine_id"] = d.get("machine_id")
            try:  # clés publiques de nokker.ai, épinglées au lien : vérifient les jetons reçus par la passerelle
                jw = self._http().get(self.base_url.rstrip("/") + "/v1/.well-known/jwks.json")
                if jw.status_code == 200:
                    self.setup.state["jwks"] = jw.json()
            except httpx.HTTPError:
                pass
            self.setup.state["account"] = d.get("account")
            if not self.setup.state.get("default"):
                self.setup.state["default"] = "router"
            self.setup._save()
            self._pending = {}
            if self.on_approved is not None:
                try:
                    self.on_approved()
                except Exception as e:  # noqa: BLE001 — le lien est fait ; seul le type est journalisé (jamais la clé)
                    logger.warning("lien approuvé mais effets non appliqués (%s) : redémarrage nécessaire",
                                   type(e).__name__)
            return {"state": "approved", "account": d.get("account")}
        if state in ("expired", "denied"):
            self._pending = {}
        return {"state": state}

    def unlink(self) -> dict[str, Any]:
        key = self.setup.vault.get("router")
        if key:
            try:  # révocation au mieux : la clé est effacée d'ici quoi qu'il arrive
                self._http().post(self.base_url.rstrip("/") + "/v1/link/revoke",
                                  headers={"Authorization": f"Bearer {key}"})
            except httpx.HTTPError:
                pass
            self.setup.vault.delete("router")
        self.setup.vault.delete("machine_token")
        self.setup.state["account"] = None
        self.setup.state["relay_host"] = None
        if self.setup.state.get("default") == "router":
            self.setup.state["default"] = None
        self.setup._save()
        return {"state": "unlinked"}


__all__ = ["LocalLink", "LocalSetup", "LocalVault", "VaultError", "detect_local_models", "test_endpoint"]
