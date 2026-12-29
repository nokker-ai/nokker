"""Approbations fortes depuis le téléphone, côté machine (lot X10, docs/LOKKAL.md §7.3). Le pendant de
`nokker/cloud/approvals.py`.

Machine liée (jeton de machine au coffre, relu à chaque passage) : chaque carte FORTE en attente d'une session locale est
déposée chez nokker.ai (`POST /v1/gateway/approvals`) avec un défi à usage unique de CETTE machine. nokker.ai prévient
le compte (Telegram s'il est appairé), la page https://app.nokker.ai/approve/<machine_id>/<approval_id> fait signer
l'appareil, et nokker.ai garde la preuve sans la croire. Tant qu'une carte attend, la machine relève les preuves
(`GET /v1/gateway/approvals/decisions`, attente longue) et les vérifie ICI :

- clé publique de l'appareil prise dans `GET /v1/gateway/devices` (appareils du compte lié, gardés 5 min, relus sur un
  appareil inconnu), et ÉPINGLÉE à la première vue (`device_pins` de l'état local) : une clé qui change pour le même
  appareil est refusée ;
- `BaseApprovals.decide_remote` : même routine de preuve que la décision signée locale (WebAuthn avec UV pour une carte
  forte, origine et rpId de nokker.ai ; une clé logicielle P1363 ne suffit pas à une carte forte), même défi, nonce
  consommé après une preuve valide seulement : un rejeu, la preuve d'une autre carte ou d'un autre défi, une carte
  expirée ou déjà décidée sont refusés, et une décision ne s'applique qu'une fois ;
- la carte décidée est appliquée par le MÊME chemin que la décision locale (`apply` = `run_decided` de
  `nokker/api/server.py` : l'exécuteur d'approbation) ; le résultat (`approved|rejected|expired`, puis l'issue
  `executed|failed`) est rendu à nokker.ai (`POST /v1/gateway/approvals/{id}/result`). Une preuve refusée rend
  `pending` avec la raison : la carte attend toujours, l'appareil légitime peut signer.

Durée du défi (`local.remote_approvals_ttl_s`, défaut 24 h, bornée à [60 s ; 24 h]) : jamais au-delà de l'expiration de la
carte (`BaseApprovals.challenge`). Cartes STANDARD (`local.remote_approvals_standard`, défaut faux) : déposées aussi, sous
le seul nom de l'outil, sans arguments ni avis ; leur preuve passe par la même routine que la décision locale (clé
logicielle ou TOTP acceptés pour une carte standard, jamais pour une carte forte).

Une carte décidée sur la machine (CLI) pendant qu'elle attend chez nokker.ai : son statut y est rendu aussi. Le jeton de
machine ne décide jamais rien : sans clé privée d'appareil, ni nokker.ai, ni un compte volé, ni le relais ne produisent
de preuve valable.

Décision par la Mini App Telegram (attestation) : la machine n'a pas le jeton du bot, elle ne peut pas vérifier l'`initData`.
nokker.ai le vérifie (appareil du compte, signature, `initData`) et remet une ATTESTATION signée par sa clé de passerelle
(`nokker/cloud/attest.py`) dans la décision relevée : `proof = {attestation, device_id, via: "telegram"}`. La machine la
vérifie ICI (signature par le JWKS épinglé au lien, `typ`, `aud` = cette machine, `sub` = le compte lié, la carte, le défi
qu'elle a déposé, 120 s, `jti` jamais vu — mémoire persistante dans l'état local) puis décide par `decide_attested`
(`decided_via` = `telegram-attested`). Ici la machine fait confiance à nokker.ai pour cette carte, courte et à usage unique ;
`local.remote_approvals_attested: false` le lui interdit (la passkey, vérifiée par la machine, ne dépend pas de nokker.ai).

Connecteurs relayés (X20b) : le défi déposé lie aussi l'outil ; la signature d'une carte approuvée au téléphone, une fois
vérifiée ici, reste en mémoire (`signed_proof`) le temps que l'exécuteur la joigne à l'appel relayé : nokker.ai la
vérifie à son tour avant tout envoi externe ou destructif.

Ce que tu signes (X20c) : une carte forte d'un connecteur RELAYÉ (`RELAY_CARD_RULE`) est déposée avec ses `arguments`,
qui passeront de toute façon par nokker.ai à l'appel ; nokker.ai les confronte à l'empreinte du défi et rend lui-même
le résumé que la page affiche. Une carte forte LOCALE (ssh prod, retour arrière…) ne dépose jamais ses arguments (§6.7) :
la page la montre « décrite par ta machine », avec l'empreinte.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import httpx

from nokker.approvals.errors import ApprovalExpired, ApprovalNotFound, ApprovalNotPending, ProofInvalid, \
    StrongDeviceRequired
from nokker.approvals.reasons import MAX_REASON as DECISION_REASON_MAX
from nokker.approvals.reasons import BadReason, clean_reason, parse_reason
from nokker.approvals.types import Device
from nokker.cloud.link import TokenError, verify_attestation
from nokker.core.ports import Approval, Proof
from nokker.qa.permissions import RELAY_CARD_RULE
from nokker.tenancy.context import INTERNAL_TENANT, tenant_scope

_MACHINE_ID = re.compile(r"^mc_[0-9a-f]{16}$")  # identifiant de machine donné par nokker.ai
logger = logging.getLogger("nokker.local.remote_approvals")

RELAY_TTL_S = 86400.0  # défaut : 24 h (bornée par l'expiration de la carte elle-même, qui vit 24 h au plus)
RELAY_TTL_MIN_S = 60.0
RELAY_TTL_MAX_S = 86400.0  # la limite du dépôt cloud est 24 h + 5 min : jamais un dépôt refusé en 400
DEVICES_TTL_S = 300.0
DEVICES_MIN_REFRESH_S = 5.0  # appareil inconnu : relecture, mais pas plus d'une fois toutes les 5 s
POLL_WAIT_S = 25.0
SCAN_S = 15.0
from nokker.approvals.target import TITLE_MAX as MAX_TITLE  # noqa: E402  (une seule valeur : machine et nokker.ai)

MAX_REASON = 600
MAX_SIGNED = 256  # signatures vérifiées gardées pour les appels relayés (les plus récentes)
MAX_JTI = 2048  # attestations vues (jusqu'à leur expiration) ; au-delà, les plus anciennes sortent de la mémoire
_FINAL = {"approved": "approved", "executing": "approved", "executed": "approved", "failed": "approved", "interrupted": "approved", "rejected": "rejected",
          "expired": "expired"}


def parse_relay_ttl(value: Any) -> tuple[float, str | None]:
    """`local.remote_approvals_ttl_s` : (durée en secondes, avertissement ou None). Absent : défaut, sans avertissement.
    Non numérique, booléen, non fini ou <= 0 : défaut + avertissement. Sinon borné à [60 ; 86400]."""
    if value is None:
        return RELAY_TTL_S, None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or value <= 0 \
            or value == float("inf"):
        return RELAY_TTL_S, f"local.remote_approvals_ttl_s invalide ({value!r}) : défaut {int(RELAY_TTL_S)} s"
    return min(max(float(value), RELAY_TTL_MIN_S), RELAY_TTL_MAX_S), None


def card_title(a: Approval) -> str:
    """Titre lisible d'une carte : l'outil et ce qu'il touche (commande, chemin), sans le reste des arguments."""
    args = a.arguments or {}
    target = args.get("command") or args.get("path") or args.get("cwd") or ""
    return f"{a.tool_name} : {target}" if target else a.tool_name


def display_arguments(arguments: dict[str, Any], known: Any) -> dict[str, Any] | None:
    """Vue des arguments d'une carte relayée où les valeurs du coffre de la machine sont remplacées par leur poignée
    `[secret:…]`, avec la règle de caviardage du résumé de nokker.ai (`nokker/cloud/summary.py`) : texte humain et champs
    inconnus avec les replis, identifiants sans ; destinataires et invités jamais masqués. None : rien à masquer."""
    if not known:
        return None
    from nokker.cloud.summary import ADDRESSES, HUMAN, LABELS
    from nokker.qa.secrets import redact

    out: dict[str, Any] = {}
    for key, value in arguments.items():
        weak = key in HUMAN or key not in LABELS
        if key in ADDRESSES:
            out[key] = value
        elif isinstance(value, str):
            out[key] = redact(value, known, weak=weak).text
        elif isinstance(value, list) and all(isinstance(v, str) for v in value):
            out[key] = [redact(v, known, weak=weak).text for v in value]
        else:
            out[key] = value
    return out if out != arguments else None


def _full_title(a: Approval, scrub: Callable[[str], str]) -> str:
    """Le titre complet, caviardé, AVANT la coupe : les blancs finaux de la commande entière sont retirés d'abord (un retour à la ligne
    final n'est pas du contenu, et nokker.ai refuse un titre qui se termine par un blanc), jamais après la coupe (une commande de
    remplissage dont la fin dangereuse est coupée garde ses 200 caractères : refusée à distance)."""
    return scrub((card_title(a) if a.strength == "strong" else a.tool_name).rstrip())


def deposited_title(a: Approval, scrub: Callable[[str], str]) -> str:
    """Le titre TEL QUE DÉPOSÉ sur nokker.ai (caviardé puis coupé) : seule mesure du critère « commande non lisible »
    (`target.title_reaches_limit`), au dépôt comme au refus, pour que machine et serveur disent la même chose."""
    return _full_title(a, scrub)[:MAX_TITLE]


def title_size(a: Approval, scrub: Callable[[str], str]) -> tuple[int, bool]:
    """(longueur réelle du titre complet, coupé ?) : joints au dépôt (`title_chars`, `title_truncated`) pour que nokker.ai sache la
    longueur d'origine, indépendamment de ce qu'un blanc ou une couche aurait fait du titre."""
    n = len(_full_title(a, scrub))
    return n, n > MAX_TITLE


def unreadable_remotely(a: Approval, scrub: Callable[[str], str]) -> bool:
    """Carte ssh dont le texte entier (hôte, commande, chemins) dépasse ce que la face affiche ou ce que nokker.ai garde du motif : elle n'est
    pas déposée (ni décidée depuis le téléphone), la décision reste sur la machine où le texte s'affiche en entier."""
    from nokker.approvals.target import decide_on_computer

    if decide_on_computer(a.tool_name, a.arguments):
        return True
    return a.tool_name in ("ssh_run", "ssh_copy") and len(scrub(a.reason or "")) > MAX_REASON


@dataclass
class RemoteApprovals:
    base_url: str  # https://app.nokker.ai
    token: Callable[[], str | None]  # jeton de machine (coffre local) ; None ou vide : machine non liée
    account: Callable[[], str | None]  # compte lié (état local du lien)
    approvals: Any  # BaseApprovals du noyau local
    apply: Callable[[Approval], Any]  # même chemin que la décision locale (exécuteur d'approbation)
    scrub: Callable[[str], str] = lambda s: s  # caviardage du noyau (invariants.scrub_output)
    # Coffre de valeurs connues de CETTE machine (`invariants.known`) : nokker.ai ne les connaît pas, la vue masquée
    # `display_arguments` d'une carte relayée les remplace par leur poignée avant le dépôt. None : pas de vue.
    known: Any = None
    origin: str | None = None  # origine WebAuthn attendue ; défaut : base_url (la page de décision)
    decided_by: str = "local-owner"  # identité locale sous laquelle l'outil approuvé s'exécute
    state: dict[str, Any] | None = None  # état local (setup.json) : `device_pins`
    save: Callable[[], None] | None = None
    relay_ttl_s: float = RELAY_TTL_S
    devices_ttl_s: float = DEVICES_TTL_S
    poll_wait_s: float = POLL_WAIT_S
    scan_s: float = SCAN_S
    # `local.remote_approvals_attested` (décision produit, défaut vrai) : accepter l'attestation de nokker.ai pour une carte
    # approuvée dans la Mini App Telegram. Faux : seule une preuve d'appareil vérifiée ICI (passkey) décide.
    attested: bool = True
    client: Any = None  # httpx.Client injectable (tests)
    clock: Callable[[], float] = time.time
    last_status: int | None = None  # statut HTTP de la dernière relève (None : aucune)
    # Cartes qui se signent avec la passkey LOCALE et ne sont donc jamais déposées (carte « à payer » own_card,
    # docs/PAY-AGENT.md §11) ; None : toutes les cartes fortes sont déposées, comme avant.
    local_only: Callable[[Approval], bool] | None = None
    # `local.remote_approvals_standard` (défaut faux) : déposer aussi les cartes STANDARD, sous un titre générique (le nom
    # de l'outil seul : jamais la cible ni les arguments). Faux : seules les cartes fortes partent, comme avant.
    standard: bool = False
    # approval_id → défi déposé (texte exact) : la preuve est vérifiée contre NOTRE défi, pas celui que rend nokker.ai
    _cards: dict[str, str] = field(default_factory=dict, init=False, repr=False)
    _skip: set[str] = field(default_factory=set, init=False, repr=False)  # refusées au dépôt (déjà décidées là-bas)
    # approval_id → signature vérifiée d'une carte approuvée ici (X20b) : jointe à l'appel relayé par l'exécuteur
    _signed: dict[str, dict[str, str]] = field(default_factory=dict, init=False, repr=False)
    _jti_mem: dict[str, float] = field(default_factory=dict, init=False, repr=False)  # sans état local (tests)
    _devices: dict[str, dict[str, Any]] = field(default_factory=dict, init=False, repr=False)
    _devices_at: float = field(default=0.0, init=False, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _stop: threading.Event = field(default_factory=threading.Event, init=False, repr=False)
    _kick: threading.Event = field(default_factory=threading.Event, init=False, repr=False)
    _waiting: threading.Event = field(default_factory=threading.Event, init=False, repr=False)

    # ─────────────── fils de fond ───────────────

    def start(self) -> None:
        threading.Thread(target=self._sync_loop, name="nokker-remote-approvals", daemon=True).start()
        threading.Thread(target=self._poll_loop, name="nokker-remote-decisions", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        self._kick.set()
        self._waiting.set()

    def kick(self, _approval: Any = None) -> None:
        """Une carte vient d'être posée : dépôt sans attendre le prochain passage (appelable depuis n'importe où)."""
        self._kick.set()

    def notify(self, approval: Approval) -> None:  # interface ApprovalNotifier : branché en chaîne par serve
        if approval.strength == "strong" or (self.standard and approval.strength == "standard"):
            self.kick()

    def _sync_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.sync_once()
            except Exception:  # noqa: BLE001 — un passage raté ne tue pas le fil
                logger.debug("approbations relayées : passage en échec", exc_info=True)
            self._kick.wait(self.scan_s)
            self._kick.clear()

    def _poll_loop(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            with self._lock:
                waiting = bool(self._cards)
            if not waiting or not self.token():
                self._waiting.wait(self.scan_s)
                self._waiting.clear()
                continue
            t0 = time.monotonic()
            try:
                self.poll_once(self.poll_wait_s)
                ok = self.last_status == 200
            except Exception:  # noqa: BLE001 — nokker.ai injoignable : on réessaie, de plus en plus lentement
                logger.debug("approbations relayées : relève en échec", exc_info=True)
                ok = False
            if not ok:  # refus (429, 404 d'un nokker.ai sans la route, 401) ou panne : attente croissante
                self._stop.wait(backoff)
                backoff = min(backoff * 2, 60.0)
                continue
            backoff = 1.0
            if time.monotonic() - t0 < 1.0:  # réponse immédiate (preuves rendues) : jamais plus d'une relève par seconde
                self._stop.wait(1.0)

    # ─────────────── HTTP ───────────────

    def _http(self) -> Any:
        if self.client is None:
            self.client = httpx.Client(timeout=httpx.Timeout(10.0, read=self.poll_wait_s + 10.0))
        return self.client

    def _url(self, path: str) -> str:
        return self.base_url.rstrip("/") + path

    def _headers(self, token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    def _result(self, token: str, approval_id: str, status: str, outcome: str | None = None,
                error: str | None = None) -> bool:
        body: dict[str, Any] = {"status": status}
        if outcome:
            body["outcome"] = outcome
        if error:
            body["error"] = error[:300]
        try:
            r = self._http().post(self._url(f"/v1/gateway/approvals/{approval_id}/result"), json=body,
                                  headers=self._headers(token))
        except httpx.HTTPError as e:
            logger.debug("approbations relayées : résultat de %s reporté (%s)", approval_id, type(e).__name__)
            return False
        return r.status_code in (200, 404, 409)  # 404/409 : rien à rendre de plus, on n'insiste pas

    # ─────────────── dépôt et résultats des cartes décidées ici ───────────────

    def sync_once(self) -> int:
        """Dépose les cartes fortes en attente pas encore déposées ; rend le statut de celles décidées ou expirées sur la
        machine entre-temps. Rend le nombre de cartes déposées."""
        token = self.token()
        if not token or not self.account():
            return 0
        deposited = 0
        with tenant_scope(INTERNAL_TENANT):  # le fil de fond n'a pas de requête autour de lui (cf. MirrorWorker)
            for a in self.approvals.pending():
                with self._lock:
                    known = a.id in self._cards or a.id in self._skip
                if known or not (a.strength == "strong" or (self.standard and a.strength == "standard")):
                    continue
                if self.local_only is not None and self.local_only(a):
                    # carte « à payer » own_card (docs/PAY-AGENT.md §11) : elle se signe avec la passkey LOCALE,
                    # jamais chez nokker.ai — elle n'est donc pas déposée
                    continue
                if unreadable_remotely(a, self.scrub):
                    continue  # une commande ou un chemin ssh qui ne tient pas en entier dans la carte déposée : décidée ici, jamais coupée là-bas
                if self._deposit(token, a):
                    deposited += 1
            with self._lock:
                ids = list(self._cards)
            for aid in ids:
                card = self.approvals.get(aid)
                status = "expired" if card is None else card.status
                if status == "pending":
                    continue
                outcome = status if status in ("executed", "failed") else None
                if self._result(token, aid, _FINAL.get(status, "expired"), outcome):
                    with self._lock:
                        self._cards.pop(aid, None)
        if deposited:
            self._waiting.set()
        return deposited

    def _deposit(self, token: str, a: Approval) -> bool:
        strong = a.strength == "strong"
        try:
            # l'outil entre dans le défi : nokker.ai vérifie qu'une signature d'envoi porte sur CET outil (X20b)
            ch = self.approvals.challenge(a.id, ttl_s=self.relay_ttl_s, bind_tool=True)
        except (ApprovalNotFound, ApprovalExpired, ApprovalNotPending):
            return False
        challenge = ch.canonical()
        body: dict[str, Any] = {
            "approval_id": a.id, "title": deposited_title(a, self.scrub),
            **dict(zip(("title_chars", "title_truncated"), title_size(a, self.scrub), strict=True)),
            "reason": self.scrub(a.reason or "")[:MAX_REASON], "strength": a.strength, "expires_at": ch.exp,
            "challenge": challenge}
        if a.advice and strong:  # avis du juge (X8) quand il existe : caviardé comme le motif
            body["advice"] = self.scrub(a.advice)[:MAX_REASON]
        if a.rule == RELAY_CARD_RULE and strong:
            # Connecteur relayé (X20c) : les arguments, tels quels (leur empreinte est celle du défi), pour que
            # nokker.ai montre lui-même ce qui sera signé. Jamais pour une carte locale : ils ne sortent pas (§6.7).
            body["arguments"] = dict(a.arguments or {})
            shown = display_arguments(body["arguments"], self.known)
            if shown is not None:  # une valeur du coffre LOCAL : la page la montre masquée (empreinte inchangée)
                body["display_arguments"] = shown
        try:
            r = self._http().post(self._url("/v1/gateway/approvals"), json=body, headers=self._headers(token))
        except httpx.HTTPError as e:
            logger.debug("approbations relayées : dépôt de %s reporté (%s)", a.id, type(e).__name__)
            return False
        if r.status_code in (200, 201):
            with self._lock:
                self._cards[a.id] = challenge
            note = getattr(self.approvals, "note_forwarded", None)
            if note is not None:  # les éditeurs disent « attend ton téléphone » sur ce signal, pas avant
                mid = str((self.state or {}).get("machine_id") or "")
                if _MACHINE_ID.match(mid):  # le web de nokker.ai lit la carte par la route de CETTE machine
                    note(a, machine_id=mid)
                else:
                    note(a)
            return True
        if r.status_code == 409:  # déjà décidée chez nokker.ai : on ne la redépose pas en boucle
            with self._lock:
                self._skip.add(a.id)
        elif r.status_code in (400, 413):  # refus de forme (arguments trop grands, empreinte) : il ne changera pas
            logger.warning("approbations relayées : dépôt de %s refusé (HTTP %d), la carte reste sur la machine",
                           a.id, r.status_code)
            with self._lock:
                self._skip.add(a.id)
        else:
            logger.debug("approbations relayées : dépôt de %s refusé (HTTP %d)", a.id, r.status_code)
        return False

    def forwarded(self, approval_id: str) -> bool:
        """La carte est-elle déposée chez nokker.ai (lien de décision parti au téléphone) ? Lu par
        `GET /v1/local/approvals` (champ `forwarded`)."""
        with self._lock:
            return approval_id in self._cards

    # ─────────────── relève et vérification des preuves ───────────────

    def poll_once(self, wait_s: float | None = None) -> list[str]:
        """Une relève (attente longue côté nokker.ai) ; chaque preuve est vérifiée et sa carte décidée ici. Rend les
        statuts rendus à nokker.ai, dans l'ordre. Lève `httpx.HTTPError` si nokker.ai est injoignable."""
        token = self.token()
        if not token or not self.account():
            return []
        wait = self.poll_wait_s if wait_s is None else wait_s
        r = self._http().get(self._url("/v1/gateway/approvals/decisions"), params={"wait": wait},
                             headers=self._headers(token))
        self.last_status = r.status_code
        if r.status_code != 200:
            logger.debug("approbations relayées : relève refusée (HTTP %d)", r.status_code)
            return []
        out = []
        with tenant_scope(INTERNAL_TENANT):
            for d in (r.json() or {}).get("decisions") or []:
                if isinstance(d, dict):
                    out.append(self.handle(token, d))
        return out

    def handle(self, token: str, d: dict[str, Any]) -> str:
        """Vérifie UNE preuve relevée et décide la carte comme une décision locale ; rend le statut rendu."""
        aid = str(d.get("approval_id") or "")
        raw = d.get("proof") if isinstance(d.get("proof"), dict) else {}
        with self._lock:
            challenge = self._cards.get(aid)
        # Défi : celui que NOUS avons déposé. Après un redémarrage (carte en base), celui que rend nokker.ai, qui ne
        # passe que si son nonce est encore réservé ici pour CETTE carte (`_consume_nonce`).
        proof = Proof(challenge=challenge or str(d.get("challenge") or ""), device_id=raw.get("device_id"),
                      signature=raw.get("signature"),
                      webauthn_client_data_json=raw.get("webauthn_client_data_json"),
                      webauthn_authenticator_data=raw.get("webauthn_authenticator_data"),
                      webauthn_signature=raw.get("webauthn_signature"))
        origin = (self.origin or self.base_url).rstrip("/")
        attestation = raw.get("attestation")
        reason = None
        if str(d.get("decision") or "") != "approve":  # motif du refus donné par la personne ; invalide : ignoré, jamais un refus de la décision
            try:
                reason = clean_reason(parse_reason(d.get("reason")))
            except BadReason:
                logger.warning("approbation relayée %s : motif du refus ignoré (texte de %d caractères au plus attendu)",
                               aid, DECISION_REASON_MAX)
        try:
            if attestation:  # Mini App Telegram : nokker.ai a vérifié, la machine vérifie son attestation
                decided = self._decide_attested(aid, d, str(attestation), proof.challenge or "", reason)
            else:
                device = self._device(token, str(raw.get("device_id") or ""))
                decided = self.approvals.decide_remote(aid, str(d.get("decision") or ""), proof, device, origin=origin,
                                                       rp_id=urlsplit(origin).hostname, decided_by=self.decided_by,
                                                       **({"reason": reason} if reason else {}))
        except ProofInvalid as e:
            logger.warning("approbation relayée %s : preuve refusée (%s)", aid, e)
            self._result(token, aid, "pending", error=f"preuve refusée par la machine : {e}")
            return "pending"
        except (ApprovalExpired, ApprovalNotFound) as e:
            self._result(token, aid, "expired",
                         error="carte inconnue de la machine" if isinstance(e, ApprovalNotFound) else None)
            self._forget(aid)
            return "expired"
        except ApprovalNotPending:
            card = self.approvals.get(aid)
            status = _FINAL.get(card.status if card is not None else "expired", "expired")
            self._result(token, aid, status)  # déjà décidée (ici ou par une relève précédente) : jamais deux fois
            self._forget(aid)
            return status
        if decided.status == "approved" and not attestation:  # avant l'exécution : jointe à l'appel relayé
            self._keep_signed(aid, proof)
        self._result(token, aid, decided.status)
        self._forget(aid)
        if decided.status == "approved":
            threading.Thread(target=self._run, args=(token, decided), name="nokker-remote-apply", daemon=True).start()
        else:
            self._run(token, decided)
        return decided.status

    def _decide_attested(self, aid: str, d: dict[str, Any], attestation: str, challenge: str,
                         reason: str | None = None) -> Approval:
        """Décide la carte `aid` sur la foi d'une attestation de nokker.ai (voir l'en-tête du module). Lève `ProofInvalid`
        (attestation refusée : la carte reste en attente, l'appareil peut signer à nouveau)."""
        if not self.attested:
            raise ProofInvalid("décision par Telegram désactivée sur cette machine (local.remote_approvals_attested)")
        state = self.state if self.state is not None else {}
        issuer = (self.origin or self.base_url).rstrip("/")
        try:
            claims = verify_attestation(attestation, state.get("jwks") or {}, machine=str(state.get("machine_id") or ""),
                                        account=str(self.account() or ""), approval_id=aid, challenge=challenge,
                                        issuer=issuer, now=self.clock())
        except TokenError as e:
            raise ProofInvalid(f"attestation refusée : {e}") from e
        if claims["decision"] != str(d.get("decision") or ""):
            raise ProofInvalid("attestation refusée : décision différente de celle relevée")
        self._burn_jti(claims["jti"], float(claims["exp"]))
        return self.approvals.decide_attested(aid, claims["decision"], challenge, decided_by=self.decided_by,
                                              account=claims["sub"], device_id=claims["device_id"], jti=claims["jti"],
                                              **({"reason": reason} if reason else {}))

    def _burn_jti(self, jti: str, exp: float) -> None:
        """Une attestation ne sert qu'une fois : son `jti` est gardé dans l'état local jusqu'à son expiration (donc
        après un redémarrage aussi) ; un `jti` déjà vu est refusé."""
        now = self.clock()
        with self._lock:
            seen = self.state.setdefault("attest_jti", {}) if self.state is not None else self._jti_mem
            for k in [k for k, e in seen.items() if not isinstance(e, (int, float)) or e <= now]:
                del seen[k]  # purge : une attestation expirée est refusée de toute façon
            if jti in seen:
                raise ProofInvalid("attestation déjà utilisée (jti rejoué)")
            seen[jti] = exp
            while len(seen) > MAX_JTI:
                seen.pop(next(iter(seen)))
        if self.save is not None and self.state is not None:
            try:
                self.save()
            except Exception:  # noqa: BLE001 — la mémoire du processus tient en attendant
                logger.warning("mémoire des attestations non sauvée", exc_info=True)

    def _run(self, token: str, decided: Approval) -> None:
        """Le chemin de la décision locale (exécuteur), puis l'issue rendue à nokker.ai pour une carte approuvée."""
        try:
            self.apply(decided)
        except Exception:  # noqa: BLE001 — l'échec est sur la carte (mark_failed), comme en local
            logger.exception("approbation relayée %s : exécution en échec", decided.id)
        if decided.status != "approved":
            return
        with tenant_scope(INTERNAL_TENANT):
            card = self.approvals.get(decided.id)
        if card is not None and card.status in ("executed", "failed"):
            self._result(token, decided.id, "approved", outcome=card.status)

    def _forget(self, aid: str) -> None:
        with self._lock:
            self._cards.pop(aid, None)

    def _keep_signed(self, aid: str, proof: Proof) -> None:
        kept = {"challenge": proof.challenge or "", "decision": "approve", "device_id": proof.device_id or ""}
        for k in ("signature", "webauthn_client_data_json", "webauthn_authenticator_data", "webauthn_signature"):
            v = getattr(proof, k)
            if v:
                kept[k] = v
        with self._lock:
            self._signed[aid] = kept
            while len(self._signed) > MAX_SIGNED:
                self._signed.pop(next(iter(self._signed)))

    def signed_proof(self, approval_id: str) -> dict[str, str] | None:
        """Signature d'appareil vérifiée de la carte `approval_id` approuvée au téléphone (X20b), ou None. Ce n'est pas
        un secret (nokker.ai l'a déjà) ; nokker.ai la vérifie lui-même et n'en accepte qu'un usage."""
        with self._lock:
            found = self._signed.get(approval_id)
            return dict(found) if found is not None else None

    # ─────────────── appareils du compte lié ───────────────

    def _refresh_devices(self, token: str) -> None:
        r = self._http().get(self._url("/v1/gateway/devices"), headers=self._headers(token))
        if r.status_code != 200:
            raise ProofInvalid(f"appareils du compte illisibles (HTTP {r.status_code})")
        items = (r.json() or {}).get("devices") or []
        with self._lock:
            self._devices = {str(x["device_id"]): x for x in items
                             if isinstance(x, dict) and x.get("device_id") and x.get("public_key_spki")}
            self._devices_at = self.clock()

    def _device(self, token: str, device_id: str) -> Device:
        if not device_id:
            raise ProofInvalid("preuve sans appareil (`device_id`)")
        now = self.clock()
        with self._lock:
            d = self._devices.get(device_id) if now - self._devices_at < self.devices_ttl_s else None
            may_refresh = now - self._devices_at >= DEVICES_MIN_REFRESH_S
        if d is None and may_refresh:
            try:
                self._refresh_devices(token)
            except httpx.HTTPError as e:
                raise ProofInvalid(f"appareils du compte injoignables ({type(e).__name__})") from e
            with self._lock:
                d = self._devices.get(device_id)
        if d is None:
            raise ProofInvalid("appareil inconnu du compte lié")
        if not d.get("can_decide"):
            raise StrongDeviceRequired("appareil de simple connexion : il ne décide pas d'une approbation")
        spki = str(d["public_key_spki"])
        pins = self.state.setdefault("device_pins", {}) if self.state is not None else {}
        pinned = pins.get(device_id)
        if pinned is not None and pinned != spki:
            # nokker.ai rend une autre clé pour le même appareil : refus net (on ne suit pas une clé qui change).
            raise ProofInvalid("clé de l'appareil changée depuis sa première vue : refusée")
        if pinned is None and self.state is not None:
            pins[device_id] = spki
            if self.save is not None:
                try:
                    self.save()
                except Exception:  # noqa: BLE001 — l'épinglage reste en mémoire
                    logger.debug("épinglage de l'appareil %s non sauvé", device_id, exc_info=True)
        return Device(id=device_id, code="", user=str(self.account() or ""), name=str(d.get("name") or ""),
                      public_key_spki=spki, status=str(d.get("status") or ""), approved_via="nokker.ai")


__all__ = ["RemoteApprovals", "unreadable_remotely", "card_title", "display_arguments", "parse_relay_ttl"]
