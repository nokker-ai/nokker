"""Routes de nokker.ai pour Nokker Lokkal (docs/LOKKAL.md §7.2 révisé, §7.5). Branché comme `nokker/onboarding/http.py` :

    from nokker.cloud import http as cloud_http
    cloud_http.configure(CloudLink(...))                  # une fois au démarrage (config `cloud_link`)
    if cloud_http.handle(self, "GET" | "POST", path): return

Routes (rien d'autre n'est exposé ; `handle` rend False tant que `configure` n'a pas été appelé) :
    POST /v1/link/device   {machine}            → codes du flux d'appareil (public, limité par IP)
    GET  /v1/link/pending?code=… (session du compte) → {machine_name, expires_in} | 404 (inconnu ou expiré)
    POST /v1/link/approve  {user_code, decision} (session du compte) → {state, machine_id, host}
    POST /v1/link/token    {device_code}        → {state, api_key, machine_token, account, relay_host, inference_base}
    POST /v1/link/revoke   (Bearer jeton de machine)
    GET  /v1/gateway/machine (Bearer jeton de machine) → {machine_id, name, tenant, inference}  (pour le relais)
    GET  /v1/gateway/machine/usage (Bearer jeton de machine) → {unit: turns, day, week, non_person, inference_calls}  (nombres, lecture seule)
    POST /v1/gateway/machine/load {charge} (Bearer jeton de machine) → {stored, at}  (charge de la machine, lot X5)
    POST /v1/gateway/token (session du compte) → {access_token, expires_in}  (navigateur → <nom>.nokker.app)
    GET  /v1/.well-known/jwks.json (aussi /.well-known/jwks.json en interne)
    POST /v1/inference/chat/completions (Bearer jeton de machine) → relayé au Router, compté au locataire
    POST /v1/mirror/turns {turns} | GET /v1/mirror/turns?since= (Bearer jeton de machine, abonnés) → miroir (L5)
    POST /v1/mirror/erase (Bearer jeton de machine) → {erased_turns} : efface les copies de cette machine
    GET  /v1/gateway/connectors (Bearer jeton de machine) → connecteurs du compte et leurs outils (lot X20)
    POST /v1/gateway/connectors/{id}/call {tool, arguments, approval?} (Bearer jeton de machine) → résultat caviardé,
         compté et audité (nokker/cloud/relay.py, docs/LOKKAL.md §7.12)
Approbations fortes par la passerelle (lot X10, docs/LOKKAL.md §7.3, nokker/cloud/approvals.py) :
    POST /v1/gateway/approvals {approval_id, title, reason, strength, expires_at, challenge, advice?} (jeton de machine)
    GET  /v1/gateway/approvals/decisions?wait=25 (jeton de machine, attente longue) → {decisions: [...]}
    POST /v1/gateway/approvals/{approval_id}/result {status, outcome?, error?} (jeton de machine)
    GET  /v1/gateway/devices (jeton de machine) → {devices: [{device_id, public_key_spki, status, can_decide, name}]}
    GET  /v1/link/machines/{machine_id}/approvals[/{approval_id}] (session du compte)
    POST /v1/link/machines/{machine_id}/approvals/{approval_id}/decision {decision, proof} (session) → 202 forwarded
        proof Telegram {device_id, signature, telegram_init_data} (Mini App) : session OU `initData` (en-tête
        `X-Telegram-Init-Data` / champ de la preuve) ; nokker.ai vérifie et remet à la machine une attestation signée
    GET  /v1/mirror/projects, GET|POST /v1/mirror/projects/{id}/notes (Bearer jeton de machine) → équipe (X17,
         drapeau `team`, nokker/team/http.py ; 404 drapeau éteint)
Délégation web → Lokkal par besoin (lot X21, docs/LOKKAL.md §7.16, nokker/cloud/handoff.py) :
    POST /v1/gateway/machine/resources {repos, hosts, connectors, mcp} (jeton de machine) → {stored, at} (noms seuls)
    POST /v1/gateway/handoffs/{handoff_id}/result {turn_index, reply, pending_approvals} (jeton de machine)
    GET  /v1/handoffs?thread_id= | GET /v1/handoffs/{handoff_id} (session du compte) → demandes du compte
    POST /v1/handoffs/{handoff_id}/accept | /refuse (session du compte) → la demande (l'acceptation lance la session)
    POST /v1/mirror/notes {notes, forget} (jeton de machine, abonnés) → {accepted, refused, forgotten} (notes `both`)
    GET  /v1/mirror/notes (jeton de machine) → {notes: [{project, name}]} : ce que nokker.ai garde de cette machine
Pages servies depuis le miroir, machine éteinte (docs/LOKKAL.md §7.23, nokker/cloud/mirror_pages.py) :
    GET    /v1/mirror/pages (jeton de machine) → {pages: [{page_id, title, version, size, sha256, …}], used, quota}
    PUT    /v1/mirror/pages/{page_id} {title, version, sha256, locality, html_b64} (jeton de machine, abonnés)
    DELETE /v1/mirror/pages/{page_id} (jeton de machine ; un droit, abonnement échu compris) → {deleted}
    POST   /v1/gateway/mirror/page {host, tenant, machine?, page_id?} (clé du relais, X-Nokker-Relay-Key) → copie
Pages publiques (docs/LOKKAL.md §7.26) :
    GET    /v1/gateway/machine → … + pages_public (le compte peut publier : abonné ou compte vérifié)
    PUT    /v1/mirror/pages/{page_id} … + public: {id_sha256, index, version} | null
    DELETE /v1/mirror/pages/{page_id}/public (jeton de machine ; un droit) → {unpublished}
    POST   /v1/gateway/mirror/public-page {host, public_id} (clé du relais) → {page} : copie publique, machine éteinte
    POST   /v1/gateway/pages-jti {jti, exp} (clé du relais) → 200 {first: true} | 409 : jetons de pages, toutes répliques
Modération des pages publiques (§7.26, point 6 ; nokker/cloud/moderation.py, migration 040) :
    POST   /v1/gateway/public-page/check {host, public_id, page_id?, size?} (clé du relais) → 200 {allowed} | 410
           moderated | 404 : demandé par le relais AVANT de servir une page publique ; la vue est inscrite au registre
    GET    /v1/gateway/machine → … + moderated_pages, moderated_public : pages de cette machine retirées par l'opérateur ;
           moderation_notices [{page_id, public_sha256, at, reason, appeal: {fr, en}}] (exposé des motifs, migration 041)
    POST   /v1/gateway/mirror/public-page → 410 moderated pour une copie publique retirée
Deck multi-machines et agents placés (lot X15, docs/LOKKAL.md §7.19, nokker/cloud/crew.py) :
    GET  /v1/link/deck (session du compte) → toutes les machines du compte, leurs sessions, leurs agents, leurs cartes
    POST /v1/gateway/machine/deck {v, sessions, agents, threads (v2), pending_approvals} (jeton de machine) → {stored, at}
    POST /v1/gateway/notify {kind, thread_id, title|null, approval_id? (awaiting_approval seul : le lien ouvre la carte si elle est connue), count? (fins regroupées)} (jeton de machine, 30/min, sinon 429 + Retry-After ; 202 envoyée, 200 {sent: false, reason: "present"|"disabled"} pour une fin supprimée)
         → 202 {queued, channels} | 400 bad_kind | bad_thread : notification SANS
         contenu aux appareils du propriétaire (docs/LOKKAL-PHONE.md §1.2 point 5)
    POST /v1/gateway/presence {online} (jeton de machine, appelé par le relais) → {stored, online}
    POST /v1/gateway/agent-runs/{run_id}/result {status, thread_id?, summary?, cost?} (jeton de machine) → {stored, status}
Image privée des sites connectés (docs/CONNECTED-SITES.md §3.1.1, nokker/cloud/sites_registry.py) :
    POST /v1/lokkal/sites-registry (jeton de machine Lokkal ; un jeton de téléphone : 403 phone_scope)
         → 200 {registry, username, password, expires_at} | 429 sites_registry_quota | 503 sites_registry_unavailable
         | 502 sites_registry_upstream : robot Harbor de lecture du compte, créé ou renouvelé (jamais dupliqué)
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections import defaultdict, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx

from nokker.config import valid_client_tag
from nokker.cloud.link import GatewayNameError, LinkService, Signer

logger = logging.getLogger("nokker.cloud.http")
RATE_MAX, RATE_WINDOW_S = 20, 60.0
# Connexion par la passerelle (§7.3) : `token|refresh|revoke` sont appelés par le RELAIS, qui transmet l'IP réelle du
# navigateur (`CF-Connecting-IP`, relais 60ff099) : 30 par minute et par IP suffisent à un navigateur (un
# renouvellement toutes les 15 min), réglable (`cloud_link.gateway_rate_max`) ; un même jeton de renouvellement ne sert
# qu'une fois par rotation, 10 essais par minute suffisent largement.
GATEWAY_RATE_MAX = 30
GATEWAY_TOKEN_RATE_MAX = 10
# Flux d'appareil (§7.2) : la machine sonde `/v1/link/token` toutes les 5 s (`interval`) ; 30 par minute et par
# `device_code` laissent deux onglets de l'écran de lien ouvert. `/v1/link/token` par IP : un bureau peut lier plusieurs
# machines à la fois derrière la même adresse.
DEVICE_POLL_RATE_MAX = 30
LINK_TOKEN_IP_RATE_MAX = 60
# Code d'appareil saisi (`user_code`, 8 caractères parmi 28, ~3,8·10^11) : au plus 10 codes faux par compte ET par IP en
# 15 min, puis 429 (même pour le bon code) jusqu'à ce que le plus ancien essai sorte de la fenêtre ; et chaque code meurt
# après `LinkService.max_guesses_per_code` codes faux, tous comptes confondus, depuis sa création.
LINK_CODE_FAILS_MAX, LINK_CODE_FAILS_WINDOW_S = 10, 900.0
MAX_LOAD_BYTES = 16 * 1024  # une charge fait quelques centaines d'octets (docs/LOKKAL.md §7.2)
MAX_RELAY_BYTES = 16 * 1024  # carte, preuve ou résultat d'approbation relayée : quelques Kio au plus
MAX_RESOURCES_BYTES = 64 * 1024  # inventaire : 4 natures × 200 noms de 64 car. au plus
MAX_RESULT_BYTES = 64 * 1024  # résultat d'un tour délégué (la réponse est bornée à 8 000 car. à l'arrivée)
MAX_NOTES_BYTES = 1024 * 1024  # 200 notes de 4 000 car. au plus
MAX_INFERENCE_BYTES = 8 * 1024 * 1024  # un contexte long tient en quelques Mio ; au-delà : 413


@dataclass
class CloudLink:
    links: LinkService
    signer: Signer
    identity: Callable[[Any], str | None]  # handler → compte vérifié (session d'appareil), ou None
    tenant_of: Callable[[str], str | None]  # compte → locataire
    router_base: str
    router_key: Callable[[], str]
    # (locataire, machine, usage, durée s, modèle), appelé dans tenant_scope(locataire)
    record_usage: Callable[..., None] | None = None
    store: Any = None  # Store du noyau : miroir web ⇄ Lokkal (nokker/cloud/mirror.py)
    first_name_of: Callable[[str], str] | None = None  # compte → prénom (nom de passerelle par défaut : « alex-7f2a »)
    mirror_allowed: Callable[[str], bool] | None = None  # compte → miroir permis (abonnés) ; None = miroir éteint
    gateway_auth: Any = None  # nokker.cloud.gateway_auth.GatewayAuth : connexion par la passerelle (§7.3)
    relay: Any = None  # nokker.cloud.relay.ConnectorRelay : connecteurs relayés vers Lokkal (lot X20) ; None = éteints
    # Approbations fortes par la passerelle (lot X10) : boîte aux lettres (nokker.cloud.approvals.RelayService), appareils
    # du compte (compte → [Device], le backend d'approbations), notification Telegram d'une carte déposée.
    approvals_relay: Any = None
    devices_of: Callable[[str], list[Any]] | None = None
    notify_approval: Callable[[Any, Any], None] | None = None
    # Décision d'une carte machine par la Mini App Telegram : nokker.ai vérifie la preuve Telegram et remet à la machine
    # une attestation signée (nokker.cloud.attest.TelegramAttestor) ; None = cette voie est fermée (la page web et la
    # passkey restent).
    attestor: Any = None
    # Délégation web → Lokkal (lot X21) : demandes de relais ; None = routes /v1/handoffs absentes (404).
    handoffs: Any = None
    mirror_notes: Any = None  # notes en miroir (MemoryMirrorNotes / PgMirrorNotes, migration 025)
    # Plancher de classe du relais d'inférence : `(machine, session) -> "standard" | "confidential" | None`. Le relais ne peut
    # jamais ABAISSER la classe annoncée par la machine : la plus stricte des deux part au Router. None = pas de plancher propre.
    class_floor: Callable[[Any, str], str | None] | None = None
    # Pages copiées pour être servies machine éteinte (MemoryMirrorPages / PgMirrorPages, migration 033) ; None = routes
    # absentes (404). Plafond par compte, toutes machines ; clé que le relais présente pour lire une copie ("" = route
    # du relais fermée : sans clé, rien n'est servi depuis le miroir).
    mirror_pages: Any = None
    mirror_pages_quota: int = 50 * 1024 * 1024
    relay_key: str = ""
    # Pages publiques (§7.26) : compte → peut publier (abonné ou compte vérifié) ; None = personne. Registre des jti
    # des jetons de pages pour un relais à plusieurs répliques (MemoryUsedJti / PgUsedJti, migration 035).
    pages_public_allowed: Callable[[str], bool] | None = None
    used_jti: Any = None
    # Registre de modération des pages publiques (§7.26, point 6 : MemoryPublicPages / PgPublicPages, migration 040) ;
    # None = route du relais fermée (404) : le relais ne sert alors aucune page publique (échec fermé).
    public_pages: Any = None
    # Deck multi-machines et agents placés (lot X15) : nokker.cloud.crew.CloudCrew ; None = routes absentes (404).
    crew: Any = None
    agents: Any = None  # AgentsHub de nokker.ai (agents du deck), posé par serve
    # Notifications sans contenu d'une machine (`POST /v1/gateway/notify`) : nokker.cloud.notify.MachineNotifier,
    # posé par serve ; None = route ouverte, aucune voie (`notified: false`).
    notify_machine: Any = None
    # Nœud téléphone (P7a, nokker/cloud/phone.py) : PhoneService si `cloud_link.phone_nodes`, sinon None (404) ;
    # `session_device(h)` : l'appareil enrôlé de la session (inscription : la carte se signe sur un AUTRE appareil).
    phone: Any = None
    session_device: Any = None
    # Inférence relayée (revue du train du 2.11, décision 1) : plafonds du compte (`TenantLimits` du noyau, qui suit
    # l'abonnement quand la facturation le lui dit), modèles permis (ceux de la config du noyau sur le point d'accès
    # relayé), débit par machine et appels par jour et par compte. `models` vide = aucun modèle imposé (tests anciens).
    limits: Any = None
    models: frozenset[str] = frozenset()
    default_model: str = ""
    inference_rate_max: int = 60  # appels par minute et par machine (une session de code enchaîne vite)
    inference_calls_per_day: int = 2000  # appels par jour de quota et par compte, suites de tour comprises
    # Quota commun du foyer (X23, nokker/household/quota.py::HouseholdQuota, posé par configure_household) : un appel
    # relayé qui ouvre un tour passe par le même contrôle qu'un tour du noyau ; None = foyer éteint.
    household: Any = None
    gateway_rate_max: int = GATEWAY_RATE_MAX  # `token|refresh|revoke` par minute et par IP du navigateur (§7.3)
    # Image privée `sites-chrome` (docs/CONNECTED-SITES.md §3.1.1) : nokker.cloud.sites_registry.SitesRegistry ; None
    # ou sans émetteur (identifiants Harbor absents de l'env) = 503 sites_registry_unavailable.
    sites_registry: Any = None
    _hits: dict[str, deque[float]] = field(default_factory=lambda: defaultdict(deque), init=False, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _sweep_at: float = field(default=0.0, init=False, repr=False)

    def rate_wait(self, key: str, limit: int = RATE_MAX, window_s: float = RATE_WINDOW_S, *,
                  record: bool = True) -> int:
        """0 = permis (et compté si `record`) ; sinon le nombre de secondes avant qu'un essai repasse (`retry_after_s`).
        Fenêtre glissante, en mémoire du processus (un seul réplica, comme la présence)."""
        now = time.monotonic()
        with self._lock:
            if now - self._sweep_at > 600 and len(self._hits) > 10_000:  # clés (IP, jetons) mortes : mémoire bornée
                self._sweep_at = now
                for k in [k for k, q in self._hits.items() if not q or now - q[-1] > LINK_CODE_FAILS_WINDOW_S]:
                    del self._hits[k]
            q = self._hits[key]
            while q and now - q[0] > window_s:
                q.popleft()
            if len(q) >= limit:
                return max(1, int(window_s - (now - q[0])) + 1)
            if record:
                q.append(now)
            return 0

    def rate_ok(self, ip: str, limit: int = RATE_MAX) -> bool:
        return self.rate_wait(ip, limit) == 0


_cloud: CloudLink | None = None


_RE_MACHINE = re.compile(r"^/v1/link/machines/(mc_[0-9a-f]{16})/(revoke|pages-token|rename)$")
_RE_PAGE_ID = re.compile(r"^pg_[0-9a-f]{16}$")
_RE_RELAY_CALL = re.compile(r"^/v1/gateway/connectors/([a-z_]{1,32})/call$")
RELAY_RATE_MAX = 120  # appels relayés par minute et machine : une session lit volontiers une boîte en rafale
_RE_ACCOUNT_RELAY = re.compile(r"^/v1/link/machines/(mc_[0-9a-f]{16})/approvals(?:/([A-Za-z0-9_-]{1,64})(/decision)?)?$")
_RE_MACHINE_RESULT = re.compile(r"^/v1/gateway/approvals/([A-Za-z0-9_-]{1,64})/result$")
_RE_HANDOFF = re.compile(r"^/v1/handoffs(?:/(ho_[0-9a-f]{16})(?:/(accept|refuse))?)?$")
_RE_HANDOFF_RESULT = re.compile(r"^/v1/gateway/handoffs/(ho_[0-9a-f]{16})/result$")
_RE_AGENT_RUN_RESULT = re.compile(r"^/v1/gateway/agent-runs/(ar_[0-9a-f]{16})/result$")
_RE_MIRROR_PAGE = re.compile(r"^/v1/mirror/pages(?:/([^/]+)(/public)?)?$")
_RE_PHONE_ENROLL = re.compile(r"^/v1/link/phone(?:/(registrations/)?([A-Za-z0-9_-]{1,64})(/tasks)?)?$")
_RE_PHONE_CAMERA = re.compile(r"^/v1/link/phone/([A-Za-z0-9_-]{1,64})/camera/(?:(events)|(thumb)|([A-Za-z0-9._-]{1,64})/thumb)$")
_RE_PHONE_LAN = re.compile(r"^/v1/link/phone/([A-Za-z0-9_-]{1,64})/lan/services$")
_RE_PHONE_TASK = re.compile(r"^/v1/gateway/phone/tasks/([A-Za-z0-9_-]{1,64})/(lease|result)$")
_RE_PHONE_MEDIA = re.compile(r"^/v1/gateway/phone/blobs/([A-Za-z0-9_.-]{20,600})$")
MAX_DECK_BYTES = 128 * 1024  # deck d'une machine : 100 sessions, 200 agents et (v2) 100 fils, noms et états


# État du lien vu de `/healthz` (`gateway`) : `on` (clé lue, routes servies), `off` (pas de bloc `cloud_link`),
# `no_key` (bloc posé, clé absente : inerte), `invalid_key` (clé illisible : inerte, ERROR au démarrage).
GATEWAY_STATES = frozenset({"on", "off", "no_key", "invalid_key"})
_gateway_state = "off"


def configure(cloud: CloudLink | None, state: str | None = None) -> None:
    global _cloud, _gateway_state
    _cloud = cloud
    _gateway_state = state if state in GATEWAY_STATES else ("on" if cloud is not None else "off")


def gateway_state() -> str:
    return _gateway_state


def _limited(h: Any, c: CloudLink, *checks: tuple[str, int] | tuple[str, int, float]) -> bool:
    """Contrôles (clé, limite[, fenêtre]) dans l'ordre ; au premier dépassé : `429 {error: rate, retry_after_s}` et True."""
    for key, limit, *window in checks:
        wait = c.rate_wait(key, limit, *window)
        if wait:
            h._json(429, {"error": "rate", "retry_after_s": wait})
            return True
    return False


def _code_locked(h: Any, c: CloudLink, account: str, ip: str) -> bool:
    """Trop de codes d'appareil faux depuis ce compte ou cette IP (devinette) : 429, même pour le bon code."""
    for key in (f"code-fail:acct:{account}", f"code-fail:ip:{ip}"):
        wait = c.rate_wait(key, LINK_CODE_FAILS_MAX, LINK_CODE_FAILS_WINDOW_S, record=False)
        if wait:
            h._json(429, {"error": "rate", "retry_after_s": wait})
            return True
    return False


def _code_failed(c: CloudLink, account: str, ip: str) -> None:
    for key in (f"code-fail:acct:{account}", f"code-fail:ip:{ip}"):
        c.rate_wait(key, 10 ** 9, LINK_CODE_FAILS_WINDOW_S)


def _sha(s: str) -> str:
    import hashlib

    return hashlib.sha256(s.encode()).hexdigest()[:32]


def _bearer(h: Any) -> str:
    auth = h.headers.get("Authorization", "")
    return auth[7:].strip() if auth.startswith("Bearer ") else ""


def handle(h: Any, method: str, path: str) -> bool:
    c = _cloud
    if c is None:
        return False
    # Ingress public d'app.nokker.ai : seul ^/v1/ va au noyau (le reste au web) — d'où le chemin sous /v1 (23.10).
    if path in ("/v1/.well-known/jwks.json", "/.well-known/jwks.json") and method == "GET":
        h._json(200, c.signer.jwks())
        return True
    if path == "/v1/handoffs" or path.startswith("/v1/handoffs/"):
        _account_handoffs(h, c, method, path)
        return True
    if not path.startswith(("/v1/link/", "/v1/gateway/", "/v1/inference/", "/v1/mirror/", "/v1/lokkal/")):
        return False
    ip = h.headers.get("CF-Connecting-IP") or h.client_address[0]
    if path == "/v1/link/device" and method == "POST":
        if _limited(h, c, (f"device:{ip}", RATE_MAX)):
            return True
        body = h._read_json_body()
        h._json(200, c.links.device(str(body.get("machine") or "machine")))
        return True
    if path == "/v1/link/token" and method == "POST":
        if _limited(h, c, (f"link-token:{ip}", LINK_TOKEN_IP_RATE_MAX)):
            return True
        device_code = str(h._read_json_body().get("device_code") or "")
        # Un même code sondé plus vite que l'`interval` annoncé (5 s), même depuis plusieurs IP.
        if _limited(h, c, (f"link-poll:{_sha(device_code)}", DEVICE_POLL_RATE_MAX)):
            return True
        h._json(200, c.links.token(device_code))
        return True
    if path == "/v1/link/pending" and method == "GET":
        account = c.identity(h)
        if not account or not c.tenant_of(account):
            h._json(401, {"error": {"message": "session du compte requise"}})
            return True
        # pas de devinette de codes depuis un compte ni depuis une IP
        if _limited(h, c, (f"pending:{account}", RATE_MAX), (f"link-code:{ip}", 2 * RATE_MAX)) \
                or _code_locked(h, c, account, ip):
            return True
        from urllib.parse import parse_qs, urlsplit

        code = (parse_qs(urlsplit(h.path).query).get("code") or [""])[0]
        found = c.links.pending(code)
        if not found:
            _code_failed(c, account, ip)
        h._json(200, found) if found else h._json(404, {"error": {"message": "code inconnu ou expiré"}})
        return True
    if path in ("/v1/gateway/token", "/v1/gateway/refresh", "/v1/gateway/revoke") and method == "POST" \
            and _limited(h, c, (f"gw:{ip}", c.gateway_rate_max)):
        return True
    if path in ("/v1/gateway/authorize", "/v1/gateway/refresh", "/v1/gateway/revoke") and method == "POST" or (
            path == "/v1/gateway/token" and method == "POST" and c.gateway_auth is not None and _has_code(h)):
        _gateway_login(h, c, path)
        return True
    if path in ("/v1/link/approve", "/v1/gateway/token") and method == "POST":
        account = c.identity(h)
        tenant = c.tenant_of(account) if account else None
        if not account or not tenant:
            h._json(401, {"error": {"message": "session du compte requise"}})
            return True
        if path == "/v1/gateway/token":
            if _limited(h, c, (f"gw-session:{account}", RATE_MAX)):
                return True
            h._json(200, {"access_token": c.signer.access_token(account, tenant), "expires_in": 900})
            return True
        if _limited(h, c, (f"approve:{account}", RATE_MAX), (f"link-code:{ip}", 2 * RATE_MAX)) \
                or _code_locked(h, c, account, ip):
            return True
        body = h._read_json_body()
        try:
            try:
                first = (c.first_name_of(account) if c.first_name_of is not None else "") or ""
            except Exception:  # noqa: BLE001 — sans prénom : le nom déclaré par la machine (lisible) ou « machine-xxxx »
                first = ""
            h._json(200, c.links.approve(str(body.get("user_code") or ""), account, tenant,
                                         str(body.get("decision") or "approve"), first_name=first))
        except LookupError as e:
            _code_failed(c, account, ip)
            h._json(404, {"error": {"message": str(e)}})
        return True
    ra = _RE_ACCOUNT_RELAY.match(path)
    if ra:
        _account_relay(h, c, method, ra)
        return True
    if path == "/v1/link/deck":
        _account_deck(h, c, method)
        return True
    pl_ = _RE_PHONE_LAN.match(path)
    if pl_:
        _account_lan(h, c, method, pl_)
        return True
    pc = _RE_PHONE_CAMERA.match(path)
    if pc:
        _account_camera(h, c, method, pc)
        return True
    pe = _RE_PHONE_ENROLL.match(path)
    if pe:
        _account_phone(h, c, method, pe)
        return True
    m = _RE_MACHINE.match(path)
    if path == "/v1/link/machines" or m:
        _account_machines(h, c, method, path, m)
        return True
    if path in ("/v1/gateway/mirror/page", "/v1/gateway/mirror/public-page", "/v1/gateway/pages-jti",
                "/v1/gateway/public-page/check"):
        _relay_mirror_page(h, c, method, path)
        return True
    machine = c.links.machine_for_token(_bearer(h))
    if machine is None:
        h._json(401, {"error": {"message": "jeton de machine requis"}})
        return True
    # Nœud téléphone (P7a) : son jeton ne vaut QUE sur /v1/gateway/phone/* (avec la preuve de sa clé) ; une machine
    # Lokkal n'y entre pas. Ni tunnel, ni inférence, ni deck, ni connecteurs relayés pour un téléphone.
    if machine.kind == "phone" or path.startswith("/v1/gateway/phone/"):
        if machine.kind != "phone" or not path.startswith("/v1/gateway/phone/"):
            h._json(403, {"error": {"code": "phone_scope", "message": "jeton de téléphone : /v1/gateway/phone/* seulement"}})
            return True
        _phone_gateway(h, c, machine, method, path)
        return True
    if path == "/v1/lokkal/sites-registry":
        _sites_registry(h, c, machine, method)
        return True
    if path == "/v1/gateway/pages-token" and method == "POST":
        # Le Lokkal demande lui-même le lien d'une de SES pages, pour une interface servie par la passerelle (qui n'a
        # ni l'id de la machine ni de session app.nokker.ai) : il a déjà vérifié le jeton d'accès du compte.
        _pages_link(h, c, machine, machine.account, machine.tenant, h._read_json_body())
        return True
    if path == "/v1/link/revoke" and method == "POST":
        c.links.revoke(_bearer(h))
        _purge_pages(c, machine.tenant, machine.id)  # machine déliée : ses pages copiées partent avec le lien
        _sites_registry_unlinked(c, machine.account)
        h._json(200, {"revoked": True})
        return True
    if path == "/v1/gateway/machine/usage" and method == "GET":
        _machine_usage(h, c, machine)
        return True
    if path == "/v1/gateway/machine/load" and method == "POST":
        _machine_load(h, c, machine)
        return True
    if path == "/v1/gateway/machine/resources" and method == "POST":
        _machine_resources(h, c, machine)
        return True
    if path == "/v1/gateway/machine/deck" and method == "POST":
        _machine_deck(h, c, machine)
        return True
    if path == "/v1/gateway/presence" and method == "POST":
        _machine_presence(h, c, machine)
        return True
    if path == "/v1/gateway/notify" and method == "POST":
        _machine_notify(h, c, machine)
        return True
    if _RE_AGENT_RUN_RESULT.match(path) and method == "POST":
        _machine_agent_run_result(h, c, machine, _RE_AGENT_RUN_RESULT.match(path).group(1))
        return True
    if _RE_HANDOFF_RESULT.match(path) and method == "POST":
        _machine_handoff_result(h, c, machine, _RE_HANDOFF_RESULT.match(path).group(1))
        return True
    if path == "/v1/gateway/connectors" or _RE_RELAY_CALL.match(path):
        _relay_connectors(h, c, machine, method, path)
        return True
    if path in ("/v1/gateway/approvals", "/v1/gateway/approvals/decisions", "/v1/gateway/devices") \
            or _RE_MACHINE_RESULT.match(path):
        _machine_relay(h, c, machine, method, path)
        return True
    if path == "/v1/gateway/machine" and method == "GET":
        seen = getattr(c.links.store, "seen", None)
        if seen is not None:
            try:
                seen(machine.id, time.time())  # « vue à » de l'écran « mes machines »
            except Exception:  # noqa: BLE001 — le contrôle du relais ne dépend pas de cette date
                pass
        out = {"machine_id": machine.id, "name": machine.name, "tenant": machine.tenant, "host": machine.host,
               "inference": True,  # l'inférence passe par nous dès que la machine est liée (§7.2 révisé)
               "pages_public": _pages_public(c, machine.account)}  # §7.26 : relais et machine le lisent
        if c.public_pages is not None:
            try:  # §7.26 point 6 : la machine dépublie et marque ses pages retirées par l'opérateur
                mod = c.public_pages.moderated_of(machine.id, machine.tenant)
                out.update(moderated_pages=mod["page_ids"], moderated_public=mod["public_sha256"],
                           # exposé des motifs (DSA art. 17) : date, motif nettoyé, comment contester ; aucun compte
                           moderation_notices=c.public_pages.notices_of(machine.id, machine.tenant))
            except Exception:  # noqa: BLE001 — sans la liste, la machine garde ce qu'elle savait ; le relais bloque
                logger.exception("registre de modération illisible (machine %s)", machine.id)
        h._json(200, out)
        return True
    if path == "/v1/mirror/erase" and method == "POST":
        from nokker.cloud import mirror

        # Effacement des copies de CETTE machine : un droit, pas une option de l'abonnement (abonnement échu compris).
        if c.store is None:
            h._json(404, {"error": {"message": "miroir non configuré"}})
            return True
        notes = c.mirror_notes.erase(machine.tenant, machine.id) if c.mirror_notes is not None else 0
        h._json(200, {"erased_turns": mirror.erase(c.store, machine.tenant, machine.id), "erased_notes": notes,
                      "erased_pages": _purge_pages(c, machine.tenant, machine.id)})
        return True
    if path == "/v1/mirror/notes" and method == "GET":
        # Resynchronisation complète (machine) : les clés gardées ici, pour oublier ce que la machine n'a plus.
        keys = c.mirror_notes.keys(machine.tenant, machine.id) if c.mirror_notes is not None else []
        h._json(200, {"notes": [{"project": p, "name": n} for p, n in keys]})
        return True
    mpg = _RE_MIRROR_PAGE.match(path)
    if mpg:
        _machine_mirror_pages(h, c, machine, method, mpg.group(1), public=bool(mpg.group(2)))
        return True
    if path == "/v1/mirror/notes" and method == "POST":
        from nokker.cloud import mirror

        if c.mirror_notes is None or c.mirror_allowed is None or not c.mirror_allowed(machine.account):
            h._json(403, {"error": {"message": "miroir réservé aux abonnés"}})
            return True
        if int(h.headers.get("Content-Length") or 0) > MAX_NOTES_BYTES:
            h._json(413, {"error": {"message": "lot de notes trop grand"}})
            return True
        h._json(200, mirror.push_notes(c.mirror_notes, machine.tenant, machine.id, h._read_json_body()))
        return True
    if path == "/v1/mirror/turns":
        from nokker.cloud import mirror

        if c.store is None or c.mirror_allowed is None or not c.mirror_allowed(machine.account):
            h._json(403, {"error": {"message": "miroir réservé aux abonnés"}})
            return True
        if method == "POST":
            h._json(200, mirror.push(c.store, machine.tenant, machine.id, list(h._read_json_body().get("turns") or [])))
            return True
        if method == "GET":
            from urllib.parse import parse_qs, urlsplit

            since = (parse_qs(urlsplit(h.path).query).get("since") or [None])[0]
            try:
                h._json(200, mirror.pull(c.store, machine.tenant, since))
            except ValueError:
                h._json(400, {"error": {"message": "curseur illisible"}})
            return True
    if path == "/v1/inference/chat/completions" and method == "POST":
        _relay_inference(h, c, machine)
        return True
    if path.startswith("/v1/mirror/projects"):  # équipe (X17, drapeau `team`) : projets du compte de la machine
        from nokker.team import http as team_http

        if team_http.handle_machine(h, method, path, machine):
            return True
    h._json(404, {"error": {"message": "not found"}})
    return True


def _has_code(h: Any) -> bool:
    """`POST /v1/gateway/token` avec un code (échange du relais, §7.3) ou sans (ancien chemin : session du compte)."""
    body = h._read_json_body()
    h._cached_body = body
    return bool(body.get("code"))


def _gateway_login(h: Any, c: CloudLink, path: str) -> None:
    """Connexion à la passerelle (docs/LOKKAL.md §7.3, nokker/cloud/gateway_auth.py). `authorize` : session du compte
    (page app.nokker.ai/gateway/authorize) ; `token`/`refresh`/`revoke` : appelés par le relais, la preuve est dans le
    corps (code + vérificateur PKCE, ou jeton de renouvellement)."""
    from nokker.cloud.gateway_auth import GrantError

    ga = c.gateway_auth
    if ga is None:
        h._json(404, {"error": {"message": "not found"}})
        return
    body = getattr(h, "_cached_body", None) or h._read_json_body()
    host = str(body.get("host") or "")
    if path in ("/v1/gateway/refresh", "/v1/gateway/revoke") and _limited(
            h, c, (f"gw-rt:{_sha(str(body.get('refresh_token') or ''))}", GATEWAY_TOKEN_RATE_MAX)):
        return  # un même jeton de renouvellement rejoué en boucle (une rotation n'en consomme qu'un)
    try:
        if path == "/v1/gateway/authorize":
            account = c.identity(h)
            tenant = c.tenant_of(account) if account else None
            if not account or not tenant:
                h._json(401, {"error": {"message": "session du compte requise"}})
                return
            if _limited(h, c, (f"gw-authorize:{account}", RATE_MAX)):
                return
            if str(body.get("code_challenge_method") or "S256") != "S256":
                h._json(400, {"error": "invalid_request", "message": "code_challenge_method S256 seulement"})
                return
            h._json(200, ga.authorize(account, tenant, host, str(body.get("code_challenge") or "")))
        elif path == "/v1/gateway/token":
            h._json(200, ga.token(str(body.get("code") or ""), str(body.get("code_verifier") or ""), host))
        elif path == "/v1/gateway/refresh":
            h._json(200, ga.refresh(str(body.get("refresh_token") or ""), host))
        else:
            ga.revoke(str(body.get("refresh_token") or ""))
            h._json(200, {"revoked": True})
    except PermissionError:
        h._json(403, {"error": {"message": "cette machine n'est pas liée à ce compte"}})
    except GrantError:
        h._json(400, {"error": "invalid_grant"})


def _account_machines(h: Any, c: CloudLink, method: str, path: str, m: Any) -> None:
    """Écran « mes machines » (onboarding, docs/LOKKAL.md §7.2), session du compte :
    GET /v1/link/machines ; POST /v1/link/machines/{id}/revoke ; POST /v1/link/machines/{id}/pages-token
    {page_id, embed?} → {url, expires_at} (docs/BUBBLES.md §10.3). Une machine d'un autre compte : 404."""
    account = c.identity(h)
    tenant = c.tenant_of(account) if account else None
    if not account or not tenant:
        h._json(401, {"error": {"message": "session du compte requise"}})
        return
    if m is None:
        if method != "GET":
            h._json(404, {"error": {"message": "not found"}})
            return
        now = time.time()
        h._json(200, {"machines": [{"machine_id": x.id, "name": x.name, "host": "" if x.kind == "phone" else x.host,
                                    "url": "" if x.kind == "phone" else f"https://{x.host}",
                                    "name_is_default": x.kind != "phone" and x.name_is_default,
                                    "online": _machine_online(x), "offline_at": x.offline_at,
                                    "created_at": x.created_at,
                                    "last_seen_at": x.last_seen_at, "load": x.load, "load_at": x.load_at,
                                    "load_age_s": None if x.load_at is None else max(0, int(now - x.load_at)),
                                    "resources": x.resources, "resources_at": x.resources_at, "kind": x.kind}
                                   for x in c.links.machines_with_load(account, tenant, phones=True)]})
        return
    machine_id, action = m.group(1), m.group(2)
    if method != "POST":
        h._json(404, {"error": {"message": "not found"}})
        return
    if action == "rename":  # docs/GATEWAY.md §4.1 : nom choisi par le compte ; l'ancien nom cesse de répondre
        if not c.rate_ok(f"rename:{account}"):
            h._json(429, {"error": {"code": "rate", "message": "trop de demandes"}})
            return
        body = h._read_json_body()
        ip = (h.headers.get("CF-Connecting-IP") or "").strip() or (h.client_address[0] if getattr(h, "client_address", None) else None)
        try:
            out = c.links.rename_machine(account, machine_id, str(body.get("name") or ""), ip=ip)
        except GatewayNameError as e:
            h._json(e.status, {"error": {"code": e.code, "message": str(e)}})
            return
        if out is None:
            h._json(404, {"error": {"message": "not found"}})
        else:
            h._json(200, out)
        return
    if action == "revoke":
        if c.links.revoke_machine(account, machine_id):
            _purge_pages(c, tenant, machine_id)
            if c.phone is not None:  # téléphone retiré : ses tâches en file ou en bail sont annulées
                from nokker.tenancy.context import tenant_scope

                with tenant_scope(tenant):
                    c.phone.cancel_all(machine_id)
            _sites_registry_unlinked(c, account)
            h._json(200, {"revoked": True})
        else:
            h._json(404, {"error": {"message": "not found"}})
        return
    machine = c.links.machine_of(account, machine_id)
    if machine is None:
        h._json(404, {"error": {"message": "not found"}})
        return
    _pages_link(h, c, machine, account, tenant, h._read_json_body())


def _machine_online(x: Any) -> bool:
    """En ligne : vue par le relais, et soit jamais déclarée hors ligne, soit une charge reçue APRÈS la fermeture du tunnel (même règle
    que le deck, docs/LOKKAL.md §7.19). Un nœud téléphone n'a pas de tunnel."""
    if x.kind == "phone" or x.last_seen_at is None:
        return False
    return x.offline_at is None or (x.load_at is not None and x.load_at > x.offline_at)


def _machine_usage(h: Any, c: CloudLink, machine: Any) -> None:
    """`GET /v1/gateway/machine/usage` (jeton de machine, comme `GET /v1/gateway/machine`) : où en est le COMPTE de la machine, en nombres :
    tours du jour et de la semaine avec plafond et pourcentage, tours hors personne et leur part, appels relayés, heure de reprise. Lecture
    seule, rien n'est compté ; aucun identifiant. Erreurs JSON `{"error": {"code", "message"}}` comme `GET /v1/gateway/machine`."""
    from nokker.tenancy.context import INTERNAL_TENANT, tenant_scope
    from nokker.tenancy.limits import day_window

    if not c.rate_ok(f"usage:{machine.id}"):
        h._json(429, {"error": {"code": "rate", "message": "trop d'appels", "retry_after_s": int(RATE_WINDOW_S)}})
        return
    lim = c.limits
    if lim is None or machine.tenant == INTERNAL_TENANT:
        h._json(200, {"unit": "turns", "limited": False})  # locataire interne ou quotas éteints : aucun plafond
        return
    with tenant_scope(machine.tenant):
        out = lim.snapshot(machine.account)
        day = day_window(lim.clock())[0].date()
        used = lim.counter.read(machine.tenant, f"{machine.account}#inference", day, "turns")
    out["limited"] = True
    out["inference_calls"] = {"used": used, "cap": c.inference_calls_per_day,
                              "percent": round(100.0 * used / c.inference_calls_per_day, 1) if c.inference_calls_per_day else None}
    h._json(200, out)


def _machine_load(h: Any, c: CloudLink, machine: Any) -> None:
    """Charge envoyée par la machine liée (lot X5, docs/LOKKAL.md §7.2) : toutes les 60 s et à l'ouverture du tunnel.
    Une ligne courante par machine ; 20 envois par minute au plus par machine."""
    if not c.rate_ok(f"load:{machine.id}"):
        h._json(429, {"error": "rate", "retry_after_s": int(RATE_WINDOW_S)})
        return
    if int(h.headers.get("Content-Length") or 0) > MAX_LOAD_BYTES:
        h._json(413, {"error": {"message": "charge trop grande"}})
        return
    load = c.links.report_load(machine, h._read_json_body())
    if load is None:
        h._json(400, {"error": {"message": "charge illisible"}})
        return
    h._json(200, {"stored": True, "at": int(time.time())})
    _machine_back(c, machine)


def _machine_presence(h: Any, c: CloudLink, machine: Any) -> None:
    """Présence dite par le relais (X15, docs/LOKKAL.md §7.19) : `{"online": bool}` à l'ouverture du tunnel et à sa
    fermeture sans remplaçant, avec le jeton de la machine. Au mieux : la fraîcheur de la charge reste l'autorité."""
    if not c.rate_ok(f"presence:{machine.id}"):
        h._json(429, {"error": "rate", "retry_after_s": int(RATE_WINDOW_S)})
        return
    body = h._read_json_body()
    online = body.get("online") if isinstance(body, dict) else None
    if not isinstance(online, bool):
        h._json(400, {"error": {"message": "online (booléen) requis"}})
        return
    c.links.presence(machine, online)
    h._json(200, {"stored": True, "online": online})
    if online:
        _machine_back(c, machine)


def _machine_back(c: CloudLink, machine: Any) -> None:
    """La machine donne signe de vie : ce qui l'attendait repart (relais X21, passages d'agents X15)."""
    if c.handoffs is not None:  # la machine est de retour : ses demandes acceptées qui l'attendaient partent (X21)
        try:
            c.handoffs.machine_online(machine)
        except Exception:  # noqa: BLE001 — la charge est gardée, la reprise retentera au prochain envoi
            logger.exception("reprise des relais de %s en échec", machine.id)
    if c.crew is not None:  # et les passages d'agents qui attendaient une machine (X15)
        try:
            c.crew.machine_online(machine)
        except Exception:  # noqa: BLE001
            logger.exception("reprise des passages d'agents de %s en échec", machine.id)


def _raw_body(h: Any, limit: int = 70 * 1024) -> bytes:
    n = int(h.headers.get("Content-Length") or 0)
    if n > limit:
        raise ValueError("corps trop grand")
    return h.rfile.read(n) if n > 0 else b""


def _account_phone(h: Any, c: CloudLink, method: str, m: Any) -> None:
    """Routes du membre (contrat de front) : `POST /v1/link/phone` (inscription, carte forte), `GET /v1/link/phone`
    (ses téléphones), `GET /v1/link/phone/registrations/{id}` (retrait du jeton chiffré, une fois ; alias
    `/v1/link/phone/{id}`), `GET /v1/link/phone/{machine}/tasks` (journal sans contenu). Drapeau `phone_nodes`."""
    from nokker.cloud.phone import PhoneError, err

    svc = c.phone
    if svc is None:
        h._json(404, err("not_found"))
        return
    account = c.identity(h)
    tenant = c.tenant_of(account) if account else None
    if not account or not tenant:
        h._json(401, err("unauthorized", "session du compte requise"))
        return
    from nokker.tenancy.context import tenant_scope

    regs, ident, tasks = m.group(1), m.group(2), m.group(3)
    try:
        with tenant_scope(tenant):
            if ident is None and method == "POST":
                device = c.session_device(h) if c.session_device is not None else None
                h._json(202, svc.enroll(account, tenant, h._read_json_body(), device))
            elif ident is None and method == "GET":
                h._json(200, svc.phones(account))
            elif ident is not None and tasks and not regs and method == "GET":
                h._json(*svc.task_log(account, ident))
            elif ident is not None and not tasks and method == "GET":
                h._json(*svc.pickup(account, ident))
            else:
                h._json(404, err("not_found"))
    except PhoneError as e:
        h._json(e.status, err(e.code, str(e)))


def _account_camera(h: Any, c: CloudLink, method: str, m: Any) -> None:
    """Caméra du nœud maison (P10c), session du TITULAIRE : `GET …/camera/events?after=`, `POST …/camera/thumb {id}`
    (alias `GET …/camera/{id}/thumb`). Lecture directe du nœud ; url et clé de la vignette : réponse no-store, jamais
    écrites en base ni journalisées."""
    from urllib.parse import parse_qs, urlsplit

    from nokker.cloud import phone_camera
    from nokker.cloud.phone import PhoneError, err
    from nokker.tenancy.context import tenant_scope

    cam = phone_camera.service()
    if c.phone is None or cam is None:
        h._json(404, err("not_found"))
        return
    account = c.identity(h)
    tenant = c.tenant_of(account) if account else None
    if not account or not tenant:
        h._json(401, err("unauthorized", "session du compte requise"))
        return
    machine_id, events, thumb, rid = m.group(1), m.group(2), m.group(3), m.group(4)
    try:
        with tenant_scope(tenant):
            if events and method == "GET":
                q = parse_qs(urlsplit(h.path).query)
                try:
                    after = float((q.get("after") or ["0"])[0])
                except ValueError:
                    h._json(400, err("bad_request", "after : epoch en secondes"))
                    return
                out = cam.events(account, machine_id, after)
            elif (thumb and method == "POST") or (rid and method == "GET"):
                body = h._read_json_body() if thumb else {"id": rid}
                out = cam.thumb(account, machine_id, body.get("id") if isinstance(body, dict) else None)
            else:
                h._json(404, err("not_found"))
                return
    except phone_camera.CameraError as e:
        h._json(e.status, err(e.code))
        return
    except PhoneError as e:
        h._json(e.status, err(e.code))
        return
    raw = json.dumps(out, ensure_ascii=False).encode("utf-8")
    h.send_response(200)
    h.send_header("Content-Type", "application/json")
    h.send_header("Content-Length", str(len(raw)))
    h.send_header("Cache-Control", "no-store")
    h.end_headers()
    h.wfile.write(raw)


def _account_lan(h: Any, c: CloudLink, method: str, m: Any) -> None:
    """Découverte du réseau de la maison (P10d), session du TITULAIRE : `GET …/lan/services?types=a,b`. Rien gardé."""
    from urllib.parse import parse_qs, urlsplit

    from nokker.cloud import phone_lan
    from nokker.cloud.phone import PhoneError, err
    from nokker.tenancy.context import tenant_scope

    lan = phone_lan.service()
    if c.phone is None or lan is None or method != "GET":
        h._json(404, err("not_found"))
        return
    account = c.identity(h)
    tenant = c.tenant_of(account) if account else None
    if not account or not tenant:
        h._json(401, err("unauthorized", "session du compte requise"))
        return
    q = parse_qs(urlsplit(h.path).query)
    types = [t for t in ",".join(q.get("types") or []).split(",") if t] or None
    try:
        with tenant_scope(tenant):
            out = lan.services(account, m.group(1), types)
    except phone_lan.LanError as e:
        h._json(e.status, err(e.code))
        return
    except PhoneError as e:
        h._json(e.status, err(e.code))
        return
    raw = json.dumps(out, ensure_ascii=False).encode("utf-8")
    h.send_response(200)
    h.send_header("Content-Type", "application/json")
    h.send_header("Content-Length", str(len(raw)))
    h.send_header("Cache-Control", "no-store")
    h.end_headers()
    h.wfile.write(raw)


def _phone_gateway(h: Any, c: CloudLink, machine: Any, method: str, path: str) -> None:
    """Routes du nœud téléphone : la preuve de sa clé sur CHAQUE requête (corps brut), dans le locataire du membre."""
    from urllib.parse import parse_qs, urlsplit

    from nokker.cloud.phone import PROOF_HEADER, PhoneError, err
    from nokker.tenancy.context import tenant_scope

    svc = c.phone
    if svc is None:
        h._json(404, err("not_found"))
        return
    try:
        # un résultat de fetch.get (P11) va jusqu'à 1 Mio de texte : marge pour l'échappement JSON ; 70 Kio ailleurs
        raw = _raw_body(h, 3 * 1024 * 1024 if path.endswith("/result") else 70 * 1024)
    except ValueError:
        h._json(413, err("too_large"))
        return
    try:
        with tenant_scope(machine.tenant):
            node = svc.store.node(machine.id)
            if node is None:
                raise PhoneError(401, "machine_unknown", "nœud inconnu")
            svc.check_proof(machine, node, method, h.headers.get("Host") or "", h.path, raw, h.headers.get(PROOF_HEADER))
            body = json.loads(raw) if raw else {}
            route = urlsplit(path).path
            if route == "/v1/gateway/phone/beat" and method == "POST":
                h._json(200, svc.beat(machine, body))
                return
            if route == "/v1/gateway/phone/tasks" and method == "GET":
                q = parse_qs(urlsplit(h.path).query)
                try:
                    wait = float((q.get("wait") or ["0"])[0])
                except ValueError:
                    wait = 0.0
                h._json(200, {"tasks": svc.poll(machine, wait)})
                return
            mt = _RE_PHONE_TASK.match(route)
            if mt and method == "POST":
                if mt.group(2) == "lease":
                    h._json(200, svc.lease(machine, mt.group(1)))
                else:
                    h._json(200, svc.result(machine, mt.group(1), body))
                return
            mm = _RE_PHONE_MEDIA.match(route)
            if mm and method == "GET":
                ref = svc.take_media(machine, mm.group(1))
                got = svc.media_source(machine.account, ref) if svc.media_source is not None else None
                if got is None:
                    raise PhoneError(404, "not_found")
                data, mime = got
                h.send_response(200)
                h.send_header("Content-Type", mime)
                h.send_header("Content-Length", str(len(data)))
                h.send_header("Cache-Control", "no-store")
                h.end_headers()
                h.wfile.write(data)
                return
            h._json(404, err("not_found"))
    except PhoneError as e:
        h._json(e.status, err(e.code, str(e)))
    except ValueError:
        h._json(400, err("bad_json", "corps JSON attendu"))


def _account_deck(h: Any, c: CloudLink, method: str) -> None:
    """`GET /v1/link/deck` (lot X15, session du compte) : la vue agrégée de toutes les machines du compte — charge,
    sessions actives, agents, cartes en attente — plus les agents `web` et `auto`. Noms et états seulement."""
    if c.crew is None or method != "GET":
        h._json(404, {"error": {"message": "not found"}})
        return
    account = c.identity(h)
    tenant = c.tenant_of(account) if account else None
    if not account or not tenant:
        h._json(401, {"error": {"message": "session du compte requise"}})
        return
    h._json(200, c.crew.deck(account, tenant, c.agents))


def _machine_deck(h: Any, c: CloudLink, machine: Any) -> None:
    """Deck publié par la machine (X15) : nettoyé par `clean_deck` (noms et états bornés), une ligne par machine."""
    if c.crew is None:
        h._json(404, {"error": {"message": "not found"}})
        return
    if not c.rate_ok(f"deck:{machine.id}"):
        h._json(429, {"error": "rate", "retry_after_s": int(RATE_WINDOW_S)})
        return
    if int(h.headers.get("Content-Length") or 0) > MAX_DECK_BYTES:
        h._json(413, {"error": {"message": "deck trop grand"}})
        return
    if c.crew.report_deck(machine, h._read_json_body()) is None:
        h._json(400, {"error": {"message": "deck illisible"}})
        return
    h._json(200, {"stored": True, "at": int(time.time())})


def _machine_notify(h: Any, c: CloudLink, machine: Any) -> None:
    """Notification SANS contenu d'une machine à son propriétaire (docs/LOKKAL-PHONE.md §1.2 point 5,
    nokker/cloud/notify.py) : 30 par minute et par machine ; titre seulement sous la règle du miroir."""
    from nokker.cloud.notify import RATE_MAX as NOTIFY_RATE_MAX
    from nokker.cloud.notify import NotifyError, clean_notify

    wait = c.rate_wait(f"notify:{machine.id}", NOTIFY_RATE_MAX)
    if wait:  # contrat C4 : 429 au-delà de 30/min par machine, avec `Retry-After`
        body = json.dumps({"error": "rate", "retry_after_s": wait}).encode()
        h.send_response(429)
        h.send_header("Content-Type", "application/json")
        h.send_header("Retry-After", str(int(wait)))
        h.send_header("Content-Length", str(len(body)))
        h.end_headers()
        h.wfile.write(body)
        return
    if int(h.headers.get("Content-Length") or 0) > 4096:
        h._json(413, {"error": "too_large"})
        return
    titles = bool(c.crew is not None and c.crew.titles_allowed and c.crew.titles_allowed(machine.account))
    try:
        event = clean_notify(h._read_json_body(), titles=titles)
    except NotifyError as e:
        h._json(400, {"error": e.code, "message": str(e)})
        return
    used: list[str] = []
    suppressed = getattr(c.notify_machine, "suppressed", None)
    if callable(suppressed):  # une « fin » que le compte ne veut pas ou n'a pas besoin de recevoir : 200, jamais une erreur
        try:
            reason = suppressed(machine, event)
        except Exception:  # noqa: BLE001
            logger.exception("règles de notification de la machine %s en échec", machine.id)
            reason = None
        if reason:
            h._json(200, {"sent": False, "reason": reason})
            return
    if c.notify_machine is not None:
        try:
            used = list(c.notify_machine(machine, event) or [])
        except Exception:  # noqa: BLE001 — la machine n'a rien à refaire : la notification est perdue, journalisée
            logger.exception("notification de la machine %s en échec", machine.id)
    h._json(202, {"queued": c.notify_machine is not None, "channels": used})


def _machine_agent_run_result(h: Any, c: CloudLink, machine: Any, run_id: str) -> None:
    """État d'un passage d'agent envoyé à CETTE machine (X15) ; un passage d'une autre machine : 404."""
    if c.crew is None:
        h._json(404, {"error": {"message": "not found"}})
        return
    if not c.rate_ok(f"agent-run:{machine.id}", RELAY_RATE_MAX):
        h._json(429, {"error": "rate", "retry_after_s": int(RATE_WINDOW_S)})
        return
    if int(h.headers.get("Content-Length") or 0) > MAX_RESULT_BYTES:
        h._json(413, {"error": {"message": "résultat trop grand"}})
        return
    h._json(*c.crew.result(machine, run_id, h._read_json_body()))


def _machine_resources(h: Any, c: CloudLink, machine: Any) -> None:
    """Inventaire des ressources `local` de la machine (lot X21) : noms seulement, nettoyés par `clean_resources`
    (un chemin, un contenu sont jetés) ; une ligne courante par machine, sous RLS (migration 025)."""
    if not c.rate_ok(f"resources:{machine.id}"):
        h._json(429, {"error": "rate", "retry_after_s": int(RATE_WINDOW_S)})
        return
    if int(h.headers.get("Content-Length") or 0) > MAX_RESOURCES_BYTES:
        h._json(413, {"error": {"message": "inventaire trop grand"}})
        return
    if c.links.report_resources(machine, h._read_json_body()) is None:
        h._json(400, {"error": {"message": "inventaire illisible"}})
        return
    h._json(200, {"stored": True, "at": int(time.time())})


def _machine_handoff_result(h: Any, c: CloudLink, machine: Any, handoff_id: str) -> None:
    """Résultat d'un tour d'une session déléguée, envoyé par la machine (après une carte décidée au téléphone, ou en
    même temps que la réponse synchrone : rangé une seule fois par tour). Demande d'une autre machine : 404."""
    if c.handoffs is None:
        h._json(404, {"error": {"message": "not found"}})
        return
    if not c.rate_ok(f"handoff:{machine.id}", RELAY_RATE_MAX):
        h._json(429, {"error": "rate", "retry_after_s": int(RATE_WINDOW_S)})
        return
    if int(h.headers.get("Content-Length") or 0) > MAX_RESULT_BYTES:
        h._json(413, {"error": {"message": "résultat trop grand"}})
        return
    body = h._read_json_body()
    body = body if isinstance(body, dict) else {}
    try:
        turn_index = int(body.get("turn_index"))
        pending = int(body.get("pending_approvals") or 0)
    except (TypeError, ValueError):
        h._json(400, {"error": {"message": "turn_index entier requis"}})
        return
    known = c.handoffs.store.get(machine.tenant, handoff_id)
    if known is None or known.machine_id != machine.id:
        h._json(404, {"error": {"message": "not found"}})
        return
    done = c.handoffs.result(machine.tenant, handoff_id, machine_id=machine.id, reply=str(body.get("reply") or ""),
                             turn_index=turn_index, pending_approvals=pending)
    # `stored: false` : tour déjà rangé (réponse synchrone arrivée avant) ou demande close ; rien à refaire.
    h._json(200, {"stored": done is not None, "state": (done or known).state})


def _account_handoffs(h: Any, c: CloudLink, method: str, path: str) -> None:
    """Demandes de relais du compte (lot X21) : liste, lecture, acceptation ou refus. Une demande d'un autre compte
    n'existe pas (404). Accepter est le SEUL geste qui lance une session sur une machine."""
    from nokker.cloud.handoff import HandoffError, view
    from nokker.tenancy.context import scoped_thread_id

    m = _RE_HANDOFF.match(path)
    if c.handoffs is None or m is None:
        h._json(404, {"error": {"message": "not found"}})
        return
    account = c.identity(h)
    tenant = c.tenant_of(account) if account else None
    if not account or not tenant:
        h._json(401, {"error": {"message": "session du compte requise"}})
        return
    handoff_id, action = m.group(1), m.group(2)
    try:
        if method == "GET" and handoff_id is None:
            from urllib.parse import parse_qs, urlsplit

            thread = (parse_qs(urlsplit(h.path).query).get("thread_id") or [None])[0]
            web_thread = scoped_thread_id(tenant, thread) if thread else None
            h._json(200, {"handoffs": [view(x) for x in c.handoffs.list(tenant, account, web_thread)]})
            return
        if method == "GET" and action is None:
            h._json(200, view(c.handoffs.get(tenant, account, handoff_id)))
            return
        if method == "POST" and action is not None:
            if not c.rate_ok(f"handoff-decide:{account}"):
                h._json(429, {"error": "rate", "retry_after_s": int(RATE_WINDOW_S)})
                return
            h._json(200, view(c.handoffs.decide(tenant, account, handoff_id, action)))
            return
        h._json(404, {"error": {"message": "not found"}})
    except HandoffError as e:
        h._json(e.status, {"error": {"message": str(e)}})


def _relay_connectors(h: Any, c: CloudLink, machine: Any, method: str, path: str) -> None:
    """Connecteurs relayés (lot X20, nokker/cloud/relay.py) : la machine liée liste les outils des connecteurs de son
    compte et les appelle ; l'identifiant reste ici. Relais éteint : 404 (comme une route absente)."""
    from nokker.cloud.relay import MAX_CALL_BYTES

    if c.relay is None:
        h._json(404, {"error": {"message": "not found"}})
        return
    if path == "/v1/gateway/connectors":
        if method != "GET":
            h._json(404, {"error": {"message": "not found"}})
            return
        h._json(200, c.relay.listing(machine))
        return
    if method != "POST":
        h._json(404, {"error": {"message": "not found"}})
        return
    if not c.rate_ok(f"relay:{machine.id}", RELAY_RATE_MAX):
        h._json(429, {"error": "rate", "retry_after_s": int(RATE_WINDOW_S)})
        return
    if int(h.headers.get("Content-Length") or 0) > MAX_CALL_BYTES:
        h._json(413, {"error": {"code": "too_large", "message": "appel trop grand"}})
        return
    status, out = c.relay.call(machine, _RE_RELAY_CALL.match(path).group(1), h._read_json_body())
    h._json(status, out)
def _too_big(h: Any, limit: int = MAX_RELAY_BYTES) -> bool:
    if int(h.headers.get("Content-Length") or 0) > limit:
        h._json(413, {"error": {"message": "corps trop grand"}})
        return True
    return False


def _machine_relay(h: Any, c: CloudLink, machine: Any, method: str, path: str) -> None:
    """Côté machine de la boîte aux lettres (lot X10) : la machine dépose ses cartes fortes, relève les preuves, rend
    son verdict ; elle lit aussi les clés publiques des appareils de son compte pour vérifier ces preuves elle-même. Le
    jeton de machine ne décide jamais : aucune de ces routes ne pose `approved` sans que la machine l'ait vérifié."""
    from nokker.cloud.approvals import RelayError

    if c.approvals_relay is None:
        h._json(404, {"error": {"message": "approbations relayées non configurées"}})
        return
    try:
        if path == "/v1/gateway/devices" and method == "GET":
            from nokker.approvals.base import LOGIN_ONLY_VIA

            devices = c.devices_of(machine.account) if c.devices_of is not None else []
            h._json(200, {"devices": [
                {"device_id": d.id, "public_key_spki": d.public_key_spki, "status": d.status, "name": d.name,
                 # appareil de simple connexion (code e-mail, Google) : ouvre une session, ne décide jamais
                 "can_decide": d.status == "approved" and not (d.approved_via or "").startswith(LOGIN_ONLY_VIA)}
                for d in devices if d.user == machine.account]})
            return
        if path == "/v1/gateway/approvals/decisions" and method == "GET":
            if not c.rate_ok(f"relay-poll:{machine.id}"):
                h._json(429, {"error": "rate", "retry_after_s": int(RATE_WINDOW_S)})
                return
            from urllib.parse import parse_qs, urlsplit

            try:
                wait = float((parse_qs(urlsplit(h.path).query).get("wait") or ["25"])[0])
            except ValueError:
                wait = 25.0
            h._json(200, {"decisions": [
                {"approval_id": a.approval_id, "decision": a.decision, "proof": a.proof, "challenge": a.challenge,
                 "decided_at": a.decided_at} for a in c.approvals_relay.decisions(machine, wait)]})
            return
        if method != "POST":
            h._json(404, {"error": {"message": "not found"}})
            return
        from nokker.cloud.approvals import MAX_ARGS_BYTES

        # un dépôt peut porter les arguments d'une carte relayée (X20c) : un corps de mail, 256 Kio au plus
        if _too_big(h, MAX_RELAY_BYTES + (MAX_ARGS_BYTES if path == "/v1/gateway/approvals" else 0)):
            return
        if not c.rate_ok(f"relay:{machine.id}"):
            h._json(429, {"error": "rate", "retry_after_s": int(RATE_WINDOW_S)})
            return
        body = h._read_json_body()
        body = body if isinstance(body, dict) else {}
        m = _RE_MACHINE_RESULT.match(path)
        if m:
            from nokker.cloud.approvals import view

            h._json(200, view(c.approvals_relay.result(machine, m.group(1), body), time.time()))
            return
        if path != "/v1/gateway/approvals":
            h._json(404, {"error": {"message": "not found"}})
            return
        card, new = c.approvals_relay.deposit(machine, body)
        if new and c.notify_approval is not None:
            notify = c.notify_approval

            def _send() -> None:
                try:
                    notify(machine, card)
                except Exception:  # noqa: BLE001 — une notification ratée ne fait pas échouer le dépôt
                    logger.exception("notification de la carte relayée %s en échec", card.approval_id)

            threading.Thread(target=_send, name="nokker-relay-notify", daemon=True).start()
        h._json(201 if new else 200, {"approval_id": card.approval_id, "status": card.status,
                                      "url": f"{c.links.base_url.rstrip('/')}/approve/{machine.id}/{card.approval_id}"})
    except RelayError as e:
        h._json(e.status, {"error": {"message": str(e)}})


def _account_relay(h: Any, c: CloudLink, method: str, m: Any) -> None:
    """Côté compte (page https://app.nokker.ai/approve/<machine_id>/<approval_id>, ou Mini App Telegram) : lire les
    cartes d'une de SES machines, transmettre une décision signée par un appareil. nokker.ai garde la preuve d'une
    passkey sans la croire (202 `forwarded`) : c'est la machine qui la vérifie et rend le statut final. Une preuve
    Telegram (Mini App) est différente : la machine n'a pas le jeton du bot, nokker.ai la vérifie lui-même et remet à la
    machine une attestation signée, liée à la carte (`nokker/cloud/attest.py`). Identité : session du compte, ou
    `initData` Telegram valide d'un Telegram appairé au compte (en-tête `X-Telegram-Init-Data` de la Mini App). Machine
    d'un autre compte : 404."""
    from nokker.cloud.approvals import RelayError

    machine_id, approval_id, decide = m.group(1), m.group(2), bool(m.group(3))
    posting = method == "POST" and decide
    if posting and _too_big(h):
        return
    body = h._read_json_body() if posting else {}
    body = body if isinstance(body, dict) else {}
    raw_proof = body.get("proof") if isinstance(body.get("proof"), dict) else {}
    telegram = bool(raw_proof.get("telegram_init_data"))
    account = c.identity(h)
    if not account and c.attestor is not None:  # la Mini App n'a pas de session : son initData fait foi
        init = h.headers.get("X-Telegram-Init-Data") or raw_proof.get("telegram_init_data")
        account = c.attestor.identify(init) if isinstance(init, str) and init else None
    tenant = c.tenant_of(account) if account else None
    if not account or not tenant:
        h._json(401, {"error": {"message": "session du compte requise"}})
        return
    machine = c.links.machine_of(account, machine_id)
    if c.approvals_relay is None or machine is None:
        h._json(404, {"error": {"message": "not found"}})
        return
    try:
        if method == "GET" and not decide:
            if approval_id is None:
                h._json(200, {"approvals": c.approvals_relay.list(tenant, machine_id)})
                return
            found = c.approvals_relay.get(tenant, machine_id, approval_id)
            h._json(200, found) if found else h._json(404, {"error": {"message": "carte inconnue"}})
            return
        if posting:
            if not c.rate_ok(f"relay-decide:{account}"):
                h._json(429, {"error": "rate", "retry_after_s": int(RATE_WINDOW_S)})
                return
            if telegram:
                _attested_decision(h, c, machine, tenant, account, approval_id, body)
                return
            c.approvals_relay.decide(tenant, machine_id, approval_id, body)
            h._json(202, {"status": "forwarded"})
            return
        h._json(404, {"error": {"message": "not found"}})
    except RelayError as e:
        h._json(e.status, {"error": {"message": str(e)}})


def _attested_decision(h: Any, c: CloudLink, machine: Any, tenant: str, account: str, approval_id: str,
                       body: dict[str, Any]) -> None:
    """Preuve Telegram d'une carte machine : nokker.ai la vérifie, signe l'attestation, la met dans la décision que la
    machine relève (`forwarded`). Rien n'est décidé ici : la machine accepte ou refuse l'attestation."""
    from nokker.cloud.approvals import RelayError
    from nokker.cloud.attest import AttestError

    if c.attestor is None:
        h._json(404, {"error": {"message": "décision par Telegram non configurée"}})
        return
    card = c.approvals_relay.card(tenant, machine.id, approval_id)
    if card is None:
        h._json(404, {"error": {"message": "carte inconnue"}})
        return
    decision = body.get("decision")
    try:
        proof = c.attestor.attest(machine_id=machine.id, account=account, card=card, decision=decision,
                                  proof=body["proof"])
        c.approvals_relay.decide_attested(tenant, machine.id, approval_id, decision, proof)
    except (AttestError, RelayError) as e:
        h._json(e.status, {"error": {"message": str(e)}})
        return
    h._json(202, {"status": "forwarded"})


def _pages_link(h: Any, c: CloudLink, machine: Any, account: str, tenant: str, body: dict[str, Any]) -> None:
    page_id = str(body.get("page_id") or "")
    if not _RE_PAGE_ID.match(page_id):
        h._json(404, {"error": {"message": "not found"}})
        return
    from urllib.parse import quote

    token = c.signer.pages_token(account, tenant, machine.id)
    pages_host = machine.host.replace(".", "--pages.", 1)  # <nom>.nokker.app → <nom>--pages.nokker.app
    to = f"/{page_id}?dl=1" if body.get("download") else f"/{page_id}"
    url = f"https://{pages_host}/_auth?token={quote(token)}&to={quote(to, safe='/')}"
    # embed : lien de l'iframe (le relais redirige vers une capacité d'URL, sans cookie tiers) ; sinon, un onglet.
    h._json(200, {"url": url + ("&embed=1" if body.get("embed") else ""), "expires_at": int(time.time()) + 60})


def _sites_registry(h: Any, c: CloudLink, machine: Any, method: str) -> None:
    """`POST /v1/lokkal/sites-registry` (docs/CONNECTED-SITES.md §3.1.1) : identifiants de LECTURE du projet Harbor
    `lokkal-private` pour le compte de cette machine. Une machine Lokkal seulement (un nœud téléphone n'installe rien).
    La réponse porte le secret (appel de machine à serveur, jamais d'un navigateur) ; le journal ne le porte pas."""
    from nokker.cloud.sites_registry import QuotaExceeded, SitesRegistryError

    if method != "POST":
        h._json(405, {"error": {"code": "method", "message": "POST seulement"}})
        return
    if getattr(machine, "kind", "lokkal") != "lokkal":
        h._json(403, {"error": {"code": "phone_scope", "message": "jeton de téléphone : refusé ici"}})
        return
    reg = c.sites_registry
    if reg is None or not reg.available:
        h._json(503, {"error": {"code": "sites_registry_unavailable",
                                "message": "registre privé des sites connectés non configuré"}})
        return
    try:
        h._json(200, reg.issue(machine.account, machine.id))
    except QuotaExceeded as e:
        h._json(429, {"error": {"code": "sites_registry_quota", "message": "6 émissions par jour et par compte"},
                      "retry_after_s": e.retry_after_s})
    except ValueError:
        h._json(400, {"error": {"code": "sites_registry_account", "message": "compte illisible"}})
    except SitesRegistryError as e:
        logger.warning("sites-registry : émission en échec pour %s (%s)", machine.account, e)
        h._json(502, {"error": {"code": "sites_registry_upstream", "message": "registre injoignable"}})


def _sites_registry_unlinked(c: CloudLink, account: str) -> None:
    """Déliaison : la dernière machine Lokkal du compte partie, son robot de lecture est supprimé. Au mieux : la
    déliaison est faite quoi qu'il arrive (le robot expire seul, et l'effacement du compte le supprime)."""
    reg = c.sites_registry
    if reg is None or not reg.available:
        return
    if any(getattr(m, "kind", "lokkal") == "lokkal" for m in c.links.machines_of(account)):
        return
    try:
        reg.revoke(account, "unlink")
    except Exception as e:  # noqa: BLE001
        logger.warning("sites-registry : suppression du robot de %s en échec (%s)", account, type(e).__name__)


def _purge_pages(c: CloudLink, tenant: str, machine_id: str) -> int:
    """Copies des pages d'une machine effacées (effacement des copies, révocation, déliaison) ; 0 sans miroir des pages."""
    if c.mirror_pages is None:
        return 0
    from nokker.tenancy.context import tenant_scope

    try:
        with tenant_scope(tenant):
            return int(c.mirror_pages.erase(tenant, machine_id))
    except Exception:  # la révocation est faite ; la purge est rejouée par `nokker erase` au pire
        logger.exception("purge des pages copiées de %s en échec", machine_id)
        return 0


def _pages_public(c: CloudLink, account: str) -> bool:
    try:
        return c.pages_public_allowed is not None and bool(c.pages_public_allowed(account))
    except Exception:  # noqa: BLE001 — une règle en panne ne publie rien
        logger.exception("droit de publier illisible pour %s", account)
        return False


def _machine_mirror_pages(h: Any, c: CloudLink, machine: Any, method: str, page_id: str | None,
                          public: bool = False) -> None:
    """`GET /v1/mirror/pages` (liste, resynchronisation), `PUT|DELETE /v1/mirror/pages/{page_id}` (jeton de machine),
    `DELETE /v1/mirror/pages/{page_id}/public` (dépublier, §7.26). Copier exige le miroir (abonnés) ; retirer une copie
    ou sa publication est un droit, abonnement échu compris."""
    from nokker.cloud import mirror_pages as mp
    from nokker.tenancy.context import tenant_scope

    if c.mirror_pages is None:
        h._json(404, {"error": {"message": "pages en miroir non configurées"}})
        return
    with tenant_scope(machine.tenant):
        if page_id is None and method == "GET":
            h._json(200, {"pages": c.mirror_pages.of_machine(machine.tenant, machine.id),
                          "used": c.mirror_pages.used(machine.tenant), "quota": c.mirror_pages_quota})
            return
        if page_id is None or not mp.is_page_id(page_id):
            h._json(404, {"error": {"message": "not found"}})
            return
        if public:
            if method != "DELETE":
                h._json(404, {"error": {"message": "not found"}})
                return
            h._json(200, {"unpublished": bool(c.mirror_pages.clear_public(machine.tenant, machine.id, page_id))})
            return
        if method == "DELETE":
            h._json(200, {"deleted": bool(c.mirror_pages.delete(machine.tenant, machine.id, page_id))})
            return
        if method != "PUT":
            h._json(404, {"error": {"message": "not found"}})
            return
        if c.mirror_allowed is None or not c.mirror_allowed(machine.account):
            h._json(403, {"error": {"code": "mirror_subscription", "message": "miroir réservé aux abonnés"}})
            return
        if int(h.headers.get("Content-Length") or 0) > mp.MAX_PUT_BYTES:
            h._json(413, {"error": {"code": "too_big", "message": "copie trop grande"}})
            return
        if not c.rate_ok(f"mirror-pages:{machine.id}", 120):
            h._json(429, {"error": "rate", "retry_after_s": int(RATE_WINDOW_S)})
            return
        h._json(*mp.push_page(c.mirror_pages, machine.tenant, machine.id, page_id, h._read_json_body(),
                              c.mirror_pages_quota, time.time(), public_allowed=_pages_public(c, machine.account)))


def _relay_mirror_page(h: Any, c: CloudLink, method: str, path: str = "/v1/gateway/mirror/page") -> None:
    """Le RELAIS, avec sa clé : copie d'une page machine éteinte (docs/LOKKAL.md §7.23 : il a vérifié la preuve du
    navigateur et en donne le locataire, et la machine du jeton) ; copie PUBLIQUE (§7.26 : `{host, public_id}`) ;
    registre des jti des jetons de pages (`{jti, exp}`, plusieurs répliques). Sans la clé du relais, ou sans le magasin
    voulu : 404, comme une route que personne ne sert."""
    import hmac as _hmac

    from nokker.cloud import mirror_pages as mp

    key = h.headers.get("X-Nokker-Relay-Key") or ""
    store = {"/v1/gateway/pages-jti": c.used_jti, "/v1/gateway/public-page/check": c.public_pages}.get(
        path, c.mirror_pages)
    if method != "POST" or store is None or len(c.relay_key) < 32 \
            or not _hmac.compare_digest(key.encode(), c.relay_key.encode()):
        h._json(404, {"error": {"message": "not found"}})
        return
    body = h._read_json_body()
    if path == "/v1/gateway/pages-jti":
        h._json(*mp.use_jti(store, body, time.time()))
        return
    if path == "/v1/gateway/public-page/check":
        from nokker.cloud.moderation import check_view

        h._json(*check_view(store, c.links, c.pages_public_allowed, body, time.time()))
        return
    if path == "/v1/gateway/mirror/public-page":
        got = mp.public_copy_for_relay(c.mirror_pages, c.links, c.mirror_allowed, c.pages_public_allowed,
                                       host=str(body.get("host") or ""), public_id=str(body.get("public_id") or ""),
                                       moderation=c.public_pages)
        if got is not None and got.get("moderated"):
            from nokker.cloud.moderation import REMOVED

            h._json(410, {"error": {"code": "moderated", "message": f"page {REMOVED}"}})
            return
        h._json(200, got) if got is not None else h._json(404, {"error": {"message": "not found"}})
        return
    got = mp.copy_for_relay(c.mirror_pages, c.links, c.mirror_allowed, host=str(body.get("host") or ""),
                            tenant=str(body.get("tenant") or ""), machine=str(body.get("machine") or "") or None,
                            page_id=str(body.get("page_id") or "") or None)
    h._json(200, got) if got is not None else h._json(404, {"error": {"message": "not found"}})


def _served_headers(upstream: Any) -> list[tuple[str, str]]:
    """En-têtes de réponse du Router relayés au Lokkal : `X-Model-Served` et `X-Sokkan-Upstream` SEULEMENT (liste fermée),
    valeurs bornées par `clean_served` (≤ 200 caractères, sans caractère de contrôle), ASCII. Jamais un autre en-tête."""
    from nokker.core.model_served import SERVED_HEADER, UPSTREAM_HEADER, served_from_headers

    served, up = served_from_headers(upstream)
    return [(n, v) for n, v in ((SERVED_HEADER, served), (UPSTREAM_HEADER, up)) if v and v.isascii()]


GATE_CLASSES = ("standard", "confidential")  # liste FERMÉE des valeurs de `X-Gate-Class` relayées (docs/DATA-CLASS.md)


def _relayed_gate_class(h: Any, c: CloudLink, machine: Any) -> tuple[str | None, str | None]:
    """`(classe à relayer, erreur)`. Valeur du client : exactement `standard` ou `confidential`, sinon erreur (400, jamais relayée
    brute) ; absente : rien n'est inventé (c'est le plancher de la clé côté Router). Le plancher du relais (`class_floor`, s'il
    en a un pour ce compte ou ce fil) ne peut qu'ÉLEVER : `confidential` l'emporte toujours ; un plancher illisible vaut
    `confidential` (échec fermé)."""
    raw = h.headers.get("X-Gate-Class")
    sent = None
    if raw is not None:
        sent = raw.strip()
        if sent not in GATE_CLASSES:
            return None, "X-Gate-Class : standard ou confidential"
    floor = None
    if c.class_floor is not None:
        try:
            floor = c.class_floor(machine, str(h.headers.get("X-Session-Id") or "")[:128])
        except Exception:  # noqa: BLE001 — plancher illisible : confidentiel
            logger.warning("relais d'inférence : plancher de classe illisible", exc_info=True)
            floor = "confidential"
        if floor is not None and floor not in GATE_CLASSES:
            floor = "confidential"
    if "confidential" in (sent, floor):
        return "confidential", None
    return (sent or floor), None


def _relay_inference(h: Any, c: CloudLink, machine: Any) -> None:
    """Relaie un appel compatible OpenAI au Router, avec la clé de nokker.ai ; l'usage est compté au locataire de la
    machine. Flux SSE relayé tel quel quand `stream` est demandé.

    Gardes (revue du train du 2.11, décision 1), dans cet ordre, avant tout appel au Router : taille (413), débit par
    machine (429), modèle de la config du noyau (400, absent = celui de la config), plafonds du compte (403
    `quota_exceeded`) : appels par jour, et un appel qui OUVRE un tour (dernier message `user`) compte comme un tour du
    web : quota commun du foyer pour un membre actif (`HouseholdQuota.check`), puis `TenantLimits.check_turn` (mêmes
    plafonds, ceux de l'abonnement s'il y en a un ; `shared` pour un membre de foyer). L'usage est rangé au ledger avec
    l'étiquette du foyer (`SpendTag.household_id`), un indice par tour (`_turn_index`). Budget de projet d'équipe : non
    appliqué, rien dans l'appel ne relie la session Lokkal à un projet (docs/LOKKAL.md §7.27, reste ouvert)."""
    from nokker.tenancy.context import tenant_scope

    length = int(h.headers.get("Content-Length") or 0)
    if length > MAX_INFERENCE_BYTES:
        h._json(413, {"error": {"message": "requête trop grande"}})
        return
    if not c.rate_ok(f"inference:{machine.id}", c.inference_rate_max):
        h._json(429, {"error": {"code": "rate", "message": "trop d'appels pour cette machine"},
                      "retry_after_s": int(RATE_WINDOW_S)})
        return
    raw = h.rfile.read(length) if length else b"{}"
    try:
        body = json.loads(raw)
    except json.JSONDecodeError:
        h._json(400, {"error": {"message": "invalid JSON"}})
        return
    if not isinstance(body, dict):
        h._json(400, {"error": {"message": "objet JSON attendu"}})
        return
    gate_class, gate_err = _relayed_gate_class(h, c, machine)
    if gate_err is not None:
        h._json(400, {"error": {"code": "bad_gate_class", "message": gate_err}})
        return
    model = str(body.get("model") or c.default_model or "")
    if c.models and model not in c.models:
        h._json(400, {"error": {"code": "model_not_allowed",
                                "message": f"modèle non proposé par nokker.ai : {model or '(aucun)'} ; "
                                           f"modèles : {', '.join(sorted(c.models))}"}})
        return
    if model and body.get("model") != model:
        body["model"] = model
        raw = json.dumps(body).encode()
    session = str(h.headers.get("X-Session-Id") or "")[:128]  # fil de la session Lokkal (affinité du Router)
    turn_id = str(h.headers.get("X-Nokker-Turn") or "")[:64]
    # Origine transmise par le Lokkal, authentifiée par le jeton de MACHINE : elle ne peut que DURCIR (jamais « personne » pour un
    # appel que le justificatif du cloud classe autrement) ; absente (Lokkal ancien) : personne, compté sans être limité.
    from nokker.tenancy import origin as origin_mod

    origin = origin_mod.harden(origin_mod.PERSON, h.headers.get(origin_mod.HEADER))
    with tenant_scope(machine.tenant):
        ticket = _inference_quota(c, machine, body, session, turn_id, origin)
    if ticket.refused is not None:
        _forget_turn_id(turn_id, machine.id)
        err: dict[str, Any] = {"code": "quota_exceeded", "message": ticket.refused}
        if ticket.rule == "limits:non_person_share":
            err["rule"] = ticket.rule  # un programme comprend que c'est SA limite (pas celle de la personne), sans lire le texte
        if ticket.retry_at is not None:  # fin de la période en cours (ISO 8601 UTC) ; absent quand elle n'est pas calculable
            err["retry_at"] = ticket.retry_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        h._json(403, {"error": err})
        return
    t0 = time.monotonic()
    url = c.router_base.rstrip("/") + "/chat/completions"
    headers = {"Authorization": f"Bearer {c.router_key()}", "Content-Type": "application/json"}
    tag = str(h.headers.get("X-Nokker-Client") or "")
    if valid_client_tag(tag):  # étiquette de déploiement de la machine, relayée telle quelle ; invalide : ignorée
        headers["X-Nokker-Client"] = tag
    if gate_class is not None:  # classe du tour (liste fermée), jamais abaissée ; absente : rien d'ajouté (plancher de la clé)
        headers["X-Gate-Class"] = gate_class
    try:
        if body.get("stream"):
            with httpx.Client(timeout=httpx.Timeout(30.0, read=600.0)) as client, \
                    client.stream("POST", url, headers=headers, content=raw) as r:
                h._begin_stream(r.status_code, r.headers.get("content-type", "text/event-stream"))
                for name, value in _served_headers(r.headers):
                    h.send_header(name, value)
                h.end_headers()
                usage: dict[str, Any] = {}
                scan = _UsageScanner()
                for chunk in r.iter_raw():
                    h._write_chunk(chunk)
                    usage = scan.feed(chunk) or usage
                usage = scan.finish() or usage
                h._write_chunk(b"")
        else:
            r = httpx.post(url, headers=headers, content=raw, timeout=600.0)
            data = r.content
            h.send_response(r.status_code)
            h.send_header("Content-Type", r.headers.get("content-type", "application/json"))
            h.send_header("Content-Length", str(len(data)))
            for name, value in _served_headers(r.headers):
                h.send_header(name, value)
            h.end_headers()
            h.wfile.write(data)
            try:
                usage = json.loads(data).get("usage") or {}
            except (json.JSONDecodeError, AttributeError):
                usage = {}
    except httpx.HTTPError as e:
        logger.warning("relais d'inférence en échec : %s", e)
        h._json(502, {"error": {"message": "Router injoignable"}})
        return
    if c.record_usage is not None:
        try:
            # Dans le locataire de la machine : le ledger Postgres (RLS) lève NoTenant sans lui. Membre actif d'un
            # foyer : la ligne porte l'étiquette du foyer (quota commun, §7.29.3), sous la politique RESTRICTIVE
            # `household_spend_tag` (ce compte, membre de CE foyer).
            from nokker.ledger.attribution import spend_tag

            with tenant_scope(machine.tenant), spend_tag(ticket.tag):
                c.record_usage(machine.tenant, machine.id, usage, time.monotonic() - t0, model, ticket.turn_index)
        except Exception:  # noqa: BLE001 — la réponse est déjà partie : on ne la casse pas, on le dit fort
            logger.error("comptage de l'inférence relayée en échec (machine %s, locataire %s) : appel NON compté",
                         machine.id, machine.tenant, exc_info=True)


_TURN_IDS_MAX = 8192
_turn_ids_seen: dict[tuple[str, str], None] = {}  # (machine, identifiant de tour du Lokkal) déjà comptés, les plus anciens d'abord
_TURN_ID_RE = re.compile(r"[0-9a-f]{8,64}")


def _forget_turn_id(turn_id: str, machine_id: str) -> None:
    """Appel refusé : son identifiant n'a PAS ouvert de tour ; une nouvelle tentative avec le même identifiant doit repasser les portes."""
    with _turns_lock:
        _turn_ids_seen.pop((machine_id, turn_id), None)


def _opens_turn(body: dict[str, Any], turn_id: str = "", machine_id: str = "") -> bool:
    """Un appel ouvre un tour.

    Avec l'identifiant de tour du Lokkal (`X-Nokker-Turn`, nokker/core/turn_key.py) : UN tour par identifiant NOUVEAU pour la
    machine, quels que soient le nombre d'appels et les messages `user` que le noyau injecte en cours de route (reprise après
    coupure, note d'enlisement, cartes tranchées). Sans lui (Lokkal ancien, ou valeur invalide) : le dernier message (hors
    système) vient de l'utilisateur ; la suite d'un tour finit par un résultat d'outil ou une réponse de l'assistant."""
    if turn_id and machine_id and _TURN_ID_RE.fullmatch(turn_id):
        key = (machine_id, turn_id)
        with _turns_lock:
            if key in _turn_ids_seen:
                return False
            _turn_ids_seen[key] = None
            while len(_turn_ids_seen) > _TURN_IDS_MAX:
                _turn_ids_seen.pop(next(iter(_turn_ids_seen)))
        return True
    msgs = [m for m in (body.get("messages") or []) if isinstance(m, dict) and m.get("role") != "system"]
    return not msgs or msgs[-1].get("role") == "user"


# Indice de tour d'un appel relayé au ledger (fil `lokkal-<machine>`) : le quota du foyer compte des TOURS, une paire
# (fil, indice) par tour. Un appel qui ouvre un tour prend un indice neuf, croissant (secondes depuis cette origine,
# jamais en dessous du dernier + 1 : unique dans le processus, et après un redémarrage dès que l'horloge a dépassé le
# dernier indice donné) ; une suite reprend celui du tour ouvert par la même session (`X-Session-Id` du Lokkal), sinon
# l'indice 0 (« hors tour » : une suite dont on a perdu le tour, après un redémarrage, ne fait pas un tour de plus).
_TURN_EPOCH = 1_767_225_600  # 2026-01-01T00:00:00Z ; l'indice tient dans un INTEGER Postgres jusqu'en 2094
_TURN_SESSIONS_MAX = 4096


@dataclass
class _InferenceTicket:
    """Ce que garde un appel relayé admis : l'étiquette du ledger (foyer) et l'indice de tour où le ranger."""
    refused: str | None = None
    retry_at: datetime | None = None  # fin de la période du quota atteint (UTC) ; None : inconnue, jamais inventée
    rule: str = ""  # code de machine STABLE de la règle qui refuse (« limits:non_person_share »…), non traduit ; vide : inconnu
    tag: Any = None  # nokker.ledger.attribution.SpendTag | None
    turn_index: int = 0


_turns_lock = threading.Lock()
_turn_last: dict[str, int] = {}  # machine → dernier indice donné
_turn_of_session: dict[tuple[str, str], int] = {}  # (machine, session Lokkal) → indice du tour en cours


def _turn_index(machine_id: str, session: str, opens: bool) -> int:
    with _turns_lock:
        if not opens:
            return _turn_of_session.get((machine_id, session), 0) if session else 0
        idx = max(int(time.time()) - _TURN_EPOCH, _turn_last.get(machine_id, 0) + 1)
        _turn_last[machine_id] = idx
        if session:
            _turn_of_session.pop((machine_id, session), None)
            _turn_of_session[(machine_id, session)] = idx
            while len(_turn_of_session) > _TURN_SESSIONS_MAX:  # les plus anciennes sessions d'abord (ordre d'insertion)
                _turn_of_session.pop(next(iter(_turn_of_session)))
        return idx


def _household_tag(c: CloudLink, machine: Any, opens: bool) -> tuple[Any, str | None, datetime | None]:
    """(étiquette du foyer | None, refus | None, fin de la fenêtre du refus | None). Un appel qui ouvre un tour passe par `HouseholdQuota.check`, comme un
    tour du noyau (`Kernel.run_turn`, 0 bis) ; une suite de tour est seulement étiquetée (un tour commencé finit)."""
    q = c.household
    if q is None:
        return None, None, None
    if not opens:
        return q.tag(machine.account), None, None
    ticket = q.check(f"lokkal-{machine.id}", machine.account)
    if ticket is None:
        return None, None, None
    if ticket.verdict is not None:
        logger.info("inférence relayée refusée (%s) : %s", ticket.verdict.rule, ticket.verdict.reason)
        return None, ticket.reply, ticket.resets_at
    return ticket.tag, None, None


def _inference_quota(c: CloudLink, machine: Any, body: dict[str, Any], session: str = "",
                     turn_id: str = "", origin: str = "person") -> _InferenceTicket:
    """`refused` None : l'appel passe (et il est compté) ; sinon le message du refus. Appelé dans
    `tenant_scope(machine.tenant)`. Le locataire interne n'a pas de plafond (comme ses tours).

    Ordre (celui de `Kernel.run_turn`) : appels par jour et par compte, foyer (quota commun, plafond du membre), puis
    plafonds du compte, `shared` pour un membre actif d'un foyer (seule la garde de coût du compte coupe alors)."""
    from nokker.tenancy.context import INTERNAL_TENANT
    from nokker.tenancy.limits import day_window

    opens = _opens_turn(body, turn_id, machine.id)
    lim = c.limits
    if machine.tenant == INTERNAL_TENANT:
        return _InferenceTicket(turn_index=_turn_index(machine.id, session, opens))
    calls_key = f"{machine.account}#inference"  # compteur à part, même table : jamais mêlé aux tours du compte
    day = day_window(lim.clock())[0].date() if lim is not None else None
    if lim is not None and not lim.counter.take(machine.tenant, calls_key, day, "turns", c.inference_calls_per_day):
        from nokker.tenancy import usage_stats as us

        us.note(getattr(lim, "stats", None), day, us.refused_event("calls_per_day"), machine.account)
        return _InferenceTicket(
            refused=(f"Limite du jour atteinte pour l'inférence de Nokker Lokkal : {c.inference_calls_per_day} appels "
                     "par jour et par compte. Elle repart avec le compteur du jour."),
            retry_at=day_window(lim.clock())[1], rule="limits:calls_per_day")

    def give_back() -> None:
        if lim is not None:
            lim.counter.give_back(machine.tenant, calls_key, day, "turns")

    tag, refused, refused_until = _household_tag(c, machine, opens)
    if refused is not None:
        give_back()
        from nokker.tenancy import usage_stats as us

        us.note(getattr(lim, "stats", None), day, us.refused_event("household"), machine.account)
        return _InferenceTicket(refused=refused, retry_at=refused_until, rule="limits:household")
    if opens and lim is not None:
        verdict = lim.check_turn(machine.account, shared=tag is not None,
                                 **({"origin": origin} if origin != "person" else {}))
        if verdict is not None:
            give_back()
            logger.info("inférence relayée refusée (%s) : %s", verdict.rule, verdict.reason)
            return _InferenceTicket(refused=lim.reply(verdict), retry_at=lim.resets_at(verdict), rule=verdict.rule)
    return _InferenceTicket(tag=tag, turn_index=_turn_index(machine.id, session, opens))


def ledger_usage_recorder(ledger: Any, default_model: str) -> Callable[..., None]:
    """`CloudLink.record_usage` sur le ledger du noyau : une ligne par appel relayé, fil `lokkal-<machine>` du
    locataire de la machine, au tour `turn_index`. L'étiquette courante (`spend_tag`, foyer) est lue par le ledger."""
    from nokker.core.turn import LLMCall, Tier, Usage
    from nokker.tenancy.context import scoped_thread_id

    def record(tenant: str, machine: str, usage: dict[str, Any], seconds: float, model: str = "",
               turn_index: int = 0) -> None:
        # Appelé dans tenant_scope(tenant) : le ledger Postgres est sous RLS.
        # `cached_tokens` : le Router le renvoie quand l'amont le donne ; absent = « non mesuré » (`cached_reported`
        # faux), jamais 0. Sans cette lecture, tout appel relayé (palier Lokkal) restait « non mesuré » au ledger.
        details = usage.get("prompt_tokens_details")
        measured = isinstance(details, dict) and "cached_tokens" in details
        cdetails = usage.get("completion_tokens_details")
        call = LLMCall(tier=Tier.DEEP, model=model or default_model, reasoning=False, prefix_sha256="",
                       layer_tokens={}, usage=Usage(prompt=int(usage.get("prompt_tokens") or 0),
                                                    completion=int(usage.get("completion_tokens") or 0),
                                                    cached=int(details.get("cached_tokens") or 0) if measured else 0,
                                                    cached_reported=measured,
                                                    reasoning=int(cdetails.get("reasoning_tokens") or 0)
                                                    if isinstance(cdetails, dict) else 0,
                                                    reasoning_reported=isinstance(cdetails, dict)
                                                    and "reasoning_tokens" in cdetails),
                       latency_s=seconds, route_reason=f"lokkal:{machine}")
        ledger.record(scoped_thread_id(tenant, f"lokkal-{machine}"), turn_index, call)

    return record


def _last_usage(chunk: bytes) -> dict[str, Any] | None:
    for line in reversed(chunk.split(b"\n")):
        if line.startswith(b"data: ") and b'"usage"' in line:
            try:
                return json.loads(line[6:]).get("usage")
            except json.JSONDecodeError:
                return None
    return None


class _UsageScanner:
    """Dernier `usage` d'un flux SSE relayé, lu LIGNE par ligne même quand une ligne est coupée entre deux lectures réseau.

    L'ancien code cherchait `"usage"` dans UN chunk réseau : la ligne finale (`data: {"usage": …}`) coupée entre deux lectures
    n'était plus du JSON dans aucun des deux, l'usage valait `{}` et n'était pas compté au locataire (sous-comptage). Ici le
    reste d'une ligne incomplète est gardé jusqu'à son `\n` (borné : une ligne démesurée est abandonnée, jamais accumulée)."""

    MAX_PENDING = 1024 * 1024

    def __init__(self) -> None:
        self._pending = b""
        self.dropped = 0  # lignes d'usage illisibles (comptées pour le journal)

    def feed(self, chunk: bytes) -> dict[str, Any] | None:
        *lines, self._pending = (self._pending + chunk).split(b"\n")
        if len(self._pending) > self.MAX_PENDING:
            self._pending = b""
        last = None
        for line in lines:
            last = self._parse(line) or last
        return last

    def finish(self) -> dict[str, Any] | None:
        """Fin du flux : la dernière ligne n'a peut-être pas de `\n` final."""
        line, self._pending = self._pending, b""
        return self._parse(line)

    def _parse(self, line: bytes) -> dict[str, Any] | None:
        line = line.rstrip(b"\r")
        if not (line.startswith(b"data:") and b'"usage"' in line):
            return None
        try:
            usage = json.loads(line[5:].strip()).get("usage")
        except (json.JSONDecodeError, AttributeError):
            self.dropped += 1
            logger.warning("relais d'inférence : ligne d'usage illisible (%d octets)", len(line))
            return None
        return usage if isinstance(usage, dict) and usage else None


__all__ = ["DEVICE_POLL_RATE_MAX", "GATEWAY_RATE_MAX", "GATEWAY_STATES", "GATEWAY_TOKEN_RATE_MAX", "LINK_CODE_FAILS_MAX",
           "CloudLink", "configure", "gateway_state", "handle"]
