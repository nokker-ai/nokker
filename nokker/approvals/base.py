"""Logique commune aux deux backends `Approvals` (`memory.InMemoryApprovals`, `pg.PgApprovals`) —
docs/APPROVALS.md §2-§4. Un backend concret n'a qu'à fournir les primitives de stockage ci-dessous
(`_load_*`/`_store_*`/`_consume_nonce`/...) ; toute la logique de preuve (signature, TOTP, Telegram,
anti-rejeu, anti-falsification des arguments) vit ICI, une seule fois, pour ne jamais diverger entre
les deux implémentations.

`BaseApprovals` couvre aussi l'enrôlement d'appareil et les sessions (docs/CLIENT-API.md) : ce ne sont
pas des méthodes du Protocol `Approvals` (core/ports.py, qui ne porte que ce dont `Kernel` a besoin),
mais `nokker/api/server.py` et `nokker/cli.py` en ont besoin sur le MÊME backend (une seule source de
vérité pour devices/sessions/nonces/totp)."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import secrets
import threading
import time
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from nokker.approvals.crypto import (
    SignatureError, TelegramInitDataError, WebAuthnError, args_sha256, new_nonce, totp_matching_step,
    verify_p1363_signature, verify_telegram_init_data, verify_webauthn_assertion,
)
from nokker.approvals.errors import (
    ApprovalExpired, ApprovalNotFound, ApprovalNotPending, DeviceNotApproved, DeviceNotFound, NotLocalApproval,
    ProofInvalid, RecoveryRefused, StrongDeviceRequired,
)
from nokker.approvals.notify import ApprovalNotifier, NullNotifier
from nokker.approvals.target import card_target
from nokker.approvals.types import DEVICE_KINDS, Device, Session
from nokker.core.ports import Approval, Challenge, Proof
from nokker.core.stops import note_card
from nokker.core.turn import ToolCall, Turn, Verdict
from nokker.tenancy.context import INTERNAL_TENANT, current_tenant_or_none, tenant_of_thread, tenant_scope

GUARDIAN_RULE = "household:guardian"  # = nokker.household.model.GUARDIAN_RULE (sans dépendre du foyer)
PAY_RULE = "payments:to_pay"  # = nokker.payments.service.PAY_RULE (sans dépendre des paiements)
LOCAL_PASSKEY_RP_ID = "localhost"

logger = logging.getLogger("nokker.approvals")

DEFAULT_TTL_S = 24 * 3600.0
CHALLENGE_TTL_S = 120.0
SESSION_TTL_S = 12 * 3600.0
EXECUTING_STALE_S = 900.0  # 15 min : une carte `executing` plus ancienne est `interrupted` (processus mort pendant l'outil)
MIN_EXECUTING_STALE_S = 60.0  # plancher du réglage : jamais interrompre l'outil d'un tour qui vient de démarrer


# Appareils nés d'une simple connexion (code e-mail, SSO OIDC d'une équipe, et Google plus tard) : ils ouvrent une
# session, ils ne décident jamais d'une approbation (décision produit du 21.10.2026 — scope §16).
LOGIN_ONLY_VIA = ("email-code", "google", "sso:")


def is_deciding_device(device: Device) -> bool:
    """Un appareil approuvé qui n'est pas « connexion seulement » : il peut signer une carte forte (docs/APPROVALS.md §3.1ter)."""
    return device.status == "approved" and not (device.approved_via or "").startswith(LOGIN_ONLY_VIA)


# Appareils dont la preuve peut être BIOMÉTRIQUE (cartes fortes) : Mini App Telegram (`telegram_user_id`), appareil confirmé par la
# co-signature d'un appareil fort (`device:`) ou par une récupération (`recovery:`), appareil Telegram confirmé (`telegram:`), ou clé qui a déjà
# présenté une assertion WebAuthn (passkey). L'appareil web d'une invitation (`invitation:<id>`) n'en est PAS un : sa clé est logicielle.
BIOMETRIC_VIA = ("device:", "recovery:", "telegram:")


def is_biometric_candidate(device: Device, webauthn_seen: bool = False) -> bool:
    """Vrai si cet appareil décide d'une carte FORTE (docs/APPROVALS.md §1) : approuvé, pas « connexion seulement », et une preuve
    biométrique possible. Sert à « Premiers pas » (étape `strong_device`) ; `is_deciding_device` reste la règle des cartes standard."""
    return is_deciding_device(device) and (bool(device.telegram_user_id) or (device.approved_via or "").startswith(BIOMETRIC_VIA)
                                           or webauthn_seen)


def _require_deciding_device(device: Device) -> None:
    if (device.approved_via or "").startswith(LOGIN_ONLY_VIA):
        raise StrongDeviceRequired("strong_device_required")


def _default_authorized(user: str | None) -> bool:
    from nokker.qa.invariants import GoAuthorizedSenders

    return GoAuthorizedSenders().authorized(user)


def _rp_id_of(origin: str | None) -> str:
    """rpId WebAuthn attendu : le nom d'hôte de l'origine configurée (même dérivation que `RemoteApprovals`/le relais).
    Origine sans hôte : preuve refusée, jamais « on ne vérifie pas le rpIdHash »."""
    host = urlsplit(origin or "").hostname
    if not host:
        raise ProofInvalid("vérification WebAuthn : rpId introuvable dans l'origine configurée")
    return host


@dataclass
class BaseApprovals:
    notifier: ApprovalNotifier = field(default_factory=NullNotifier)
    is_authorized: Callable[[str | None], bool] = _default_authorized
    telegram_bot_token: str | None = None
    telegram_max_age_s: int = 600
    # Origine attendue dans `clientDataJSON.origin` pour une preuve WebAuthn (web/passkey, ADR
    # `nokker-apps/docs/adr/0001-webauthn-vs-ecdsa-contrat.md`) — `None` = WebAuthn refusé (pas une
    # preuve qu'on peut valider sans savoir quelle origine est légitime).
    webauthn_origin: str | None = None
    default_ttl_s: float = DEFAULT_TTL_S
    # Ancienneté (s) au-delà de laquelle une carte `executing` passe `interrupted` (`interrupt_stale_executing`) ; bornée à
    # `MIN_EXECUTING_STALE_S` au plus bas (config `approvals.executing_stale_s`).
    executing_stale_s: float = EXECUTING_STALE_S
    challenge_ttl_s: float = CHALLENGE_TTL_S
    session_ttl_s: float = SESSION_TTL_S
    clock: Callable[[], float] = time.time
    # Coffre de valeurs connues (`KnownSecrets`, câblé par `build_approvals`) : le champ `target` d'une carte est caviardé
    # comme l'historique, valeurs du coffre comprises. `None` = motifs seulement.
    known: Any = None
    # Publié à chaque transition notable (`approval.requested`/`approval.decided`, docs/CLIENT-API.md
    # §Événements) — `nokker/api/server.py` y branche l'EventBus de `/v1/events` (SSE). `None` = silence
    # (tous les tests unitaires de ce module).
    on_event: Callable[[str, dict], None] | None = None
    # Bulle `approval` du fil (drapeau `approval_bubbles`, `BubbleHub`) : `approval_pending(carte)` quand la carte part
    # aux humains (`notify_pending`), `approval_card_changed(carte)` à chaque changement de statut (décision, exécution,
    # échec, expiration). `None` = aucune bulle (drapeau éteint).
    card_observer: Any = None
    # Multi-locataire (docs/TENANCY.md §5) : locataire d'un compte `us_…` actif, `None` sinon
    # (`nokker.tenancy.resolve.account_tenant_fn`, câblé par `serve`). `None` = aucun testeur ne décide jamais rien.
    account_tenant: Callable[[str | None], str | None] | None = None
    # Carte d'un testeur : notifiée à SON compte (son Telegram relié, `telegram/notify.py`), jamais à `notifier` qui écrit
    # aux opérateurs internes. `None` = pas de notification pour les testeurs (la carte reste visible dans l'app web).
    tester_notifier: Callable[[Approval], None] | None = None
    # Foyer (lot X23) : locataire d'un profil mineur → compte de son représentant légal, seul décideur des cartes
    # `household:guardian` (`Household.guardian_for_tenant`). `None` = aucune carte de ce genre ne se décide.
    guardian_of: Callable[[str], str | None] | None = None
    # Récupération différée d'un appareil fort (docs/APPROVALS.md §3.1ter, chemin B) : `device_notice(kind, user, info)` est
    # appelé à l'ouverture (`recovery_opened`, avec `cancel_token` en clair pour le lien du mail), à l'annulation
    # (`recovery_cancelled`) et à l'échéance (`recovery_done`) : le serveur y branche e-mail, Telegram et bulles. `None` = silence.
    device_notice: Callable[[str, str, dict], None] | None = None
    # Sessions de code multi-utilisateur (docs/LOKKAL.md §7.28) : fil → compte propriétaire de sa session (sous-agents
    # `<fil>/sa-<id>` compris), ou None hors session (`CodeSessions.owner_of_thread`). Une carte d'un tel fil n'est
    # décidée, listée et annoncée qu'à ce compte, pas aux autres membres du locataire. `None` = rien ne change.
    thread_owner: Callable[[str], str | None] | None = None
    # Paiements (docs/PAYMENTS.md, drapeau `payments`) : `nokker.payments.service.Payments`. Une carte « à payer »
    # (outil `pay_request`) porte un mandat : construit à la demande, lié au défi, scellé par la passkey à
    # l'approbation. `None` (défaut) = rien ne change, aucune carte n'est concernée.
    payment_mandates: Any = None
    # Carte « périmée » dont le contexte a disparu (ex. tâche confiée à une machine hors ligne) : `stale_reason(carte)` rend le MOTIF
    # d'expiration (texte court) ou None ; consulté avec l'échéance de 24 h à chaque lecture. `None` = rien ne change.
    stale_reason: Callable[[Approval], str | None] | None = None
    # Une décision (locale, signée, ou venue par nokker.ai) passe la carte de `pending` à `approved|rejected` sous ce
    # verrou : deux décisions concurrentes de la même carte (le propriétaire en local ET son téléphone, lot X10) n'en
    # appliquent qu'une, jamais les deux.
    _decision_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False, compare=False)
    # Dernier `signCount` WebAuthn vu par appareil (anti-clonage) pour un appareil SANS ligne locale : la mémoire, et
    # l'appareil d'un compte lié que nokker.ai rend à la machine (`decide_remote`, jamais enrôlé ici).
    _sign_counts: dict[str, int] = field(default_factory=dict, init=False, repr=False, compare=False)
    _sign_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False, compare=False)
    # Cartes dont l'outil tourne EN CE PROCESSUS (posé à `mark_executing`, retiré par `end_executing` dans un `finally` de
    # l'exécuteur) : le balayage `interrupt_stale_executing` ne les touche jamais, quel que soit leur âge. Mémoire du
    # processus seulement : limite documentée (docs/APPROVALS.md), un battement de cœur partagé serait hors périmètre.
    _in_flight: set[str] = field(default_factory=set, init=False, repr=False, compare=False)
    _flight_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False, compare=False)

    # ─────────────────────── primitives de stockage (sous-classe) ───────────────────────

    def _load_approval(self, approval_id: str) -> Approval | None:
        raise NotImplementedError

    def _store_approval(self, approval: Approval) -> None:
        raise NotImplementedError

    def _list_pending_approvals(self, user: str | None) -> list[Approval]:
        raise NotImplementedError

    def _append_event(self, approval_id: str, event_type: str, data: dict) -> None:
        raise NotImplementedError

    def _load_events(self, approval_id: str) -> list[tuple[str, dict]]:
        """Journal d'une carte, du plus ancien au plus récent : `(type, données)`. Défaut : aucun (un backend qui ne
        sait pas le relire ne rend jamais le décideur de l'hôte ; l'écriture, elle, a eu lieu)."""
        return []

    def decision_context(self, approval: Approval) -> dict[str, str]:
        """`{on_behalf_of, via}` de la DERNIÈRE décision de la carte quand l'hôte les a transmis (décision locale
        `decide_local`), sinon `{}`. Lu au journal des événements : pas de colonne, la carte garde `decided_by` (le
        jeton qui a décidé) et le décideur réel vit dans l'événement `approved`/`rejected`."""
        with tenant_scope(self.tenant_of(approval)):
            events = self._load_events(approval.id)
        for etype, data in reversed(events):
            if etype in ("approved", "rejected"):
                return {k: str(data[k]) for k in ("on_behalf_of", "via") if data.get(k)}
        return {}

    def _reserve_nonce(self, nonce: str, scope_id: str, exp: float) -> None:
        raise NotImplementedError

    def _consume_nonce(self, nonce: str, scope_id: str) -> bool:
        """Consomme un nonce à usage unique : `True` s'il existait, n'était pas expiré, n'avait pas déjà
        été consommé, et portait bien `scope_id` — en marquant atomiquement l'opération faite. `False`
        sinon (rejeu, expiration, ou nonce inconnu)."""
        raise NotImplementedError

    def _load_device(self, device_id: str) -> Device | None:
        raise NotImplementedError

    def _load_device_by_code(self, code: str) -> Device | None:
        raise NotImplementedError

    def _store_device(self, device: Device) -> None:
        raise NotImplementedError

    def _list_devices(self, user: str | None) -> list[Device]:
        raise NotImplementedError

    def _delete_device(self, device_id: str) -> None:
        raise NotImplementedError

    def _append_device_event(self, event: dict[str, Any]) -> None:
        raise NotImplementedError

    def _store_recovery(self, rec: dict[str, Any]) -> None:
        raise NotImplementedError

    def _load_recovery(self, recovery_id: str) -> dict[str, Any] | None:
        raise NotImplementedError

    def _recoveries_of(self, user: str) -> list[dict[str, Any]]:
        raise NotImplementedError

    def _recoveries_due(self, now: float) -> list[dict[str, Any]]:
        raise NotImplementedError

    def _device_events(self, user: str, limit: int) -> list[dict[str, Any]]:
        raise NotImplementedError

    def _load_sign_count(self, device_id: str) -> int | None:
        """Dernier `signCount` WebAuthn accepté pour cet appareil, `None` s'il n'en a jamais présenté."""
        with self._sign_lock:
            return self._sign_counts.get(device_id)

    def _advance_sign_count(self, device_id: str, count: int) -> bool:
        """Pose `count` comme dernier `signCount` vu SI il est strictement supérieur au précédent (comparer-et-poser,
        atomique) ; `False` sinon (une preuve concurrente est passée avant)."""
        with self._sign_lock:
            last = self._sign_counts.get(device_id)
            if last is not None and count <= last:
                return False
            self._sign_counts[device_id] = count
            return True

    def _check_sign_count(self, device: Device, count: int) -> None:
        """Anti-clonage (W3C WebAuthn §7.2, étape « signCount »). Un compteur à 0 EN PERMANENCE (passkeys synchronisés,
        iCloud/Google) n'est pas un signal : accepté, sans protection. Dès qu'un compteur non nul a été vu, tout
        compteur qui ne le dépasse pas strictement — y compris un retour à 0 — est refusé : la clé a pu être clonée."""
        last = self._load_sign_count(device.id)
        if count == 0 and not last:
            return
        if (last is not None and count <= last) or not self._advance_sign_count(device.id, count):
            raise ProofInvalid("compteur de signature non croissant : clé possiblement clonée")

    def _load_totp(self, user: str) -> tuple[str, int | None] | None:
        """`(secret_b32, dernier_step_consommé_ou_None)`."""
        raise NotImplementedError

    def _store_totp_secret(self, user: str, secret_b32: str) -> None:
        raise NotImplementedError

    def _set_totp_last_step(self, user: str, step: int) -> None:
        raise NotImplementedError

    def _last_session_at(self, device_id: str) -> float | None:
        """Instant de la session la plus récente ouverte par cet appareil, ou None (jamais de session)."""
        raise NotImplementedError

    def device_last_used(self, device: Device) -> float:
        """Dernière utilisation d'un appareil : sa session la plus récente, sinon sa création (jamais utilisé depuis)."""
        try:
            last = self._last_session_at(device.id)
        except NotImplementedError:
            last = None
        return max(float(last or 0.0), float(device.created_at or 0.0))

    def _store_session(self, session: Session) -> None:
        raise NotImplementedError

    def _load_session(self, token: str) -> Session | None:
        raise NotImplementedError

    # ─────────────────────── événements ───────────────────────

    def _emit(self, event_type: str, data: dict, thread_id: str | None = None) -> None:
        if self.on_event is not None:
            try:
                owner = self._owner(thread_id) if thread_id else None
                if owner is not None:  # carte d'une session de code : son propriétaire seul l'entend
                    data = {**data, "_audience": [owner]}
                self.on_event(event_type, data)
            except Exception:  # noqa: BLE001 — un abonné qui plante ne doit jamais casser le flux métier
                logger.exception("on_event a levé pour %s", event_type)

    # ─────────────────────── locataire (docs/TENANCY.md §3, §5) ───────────────────────

    @staticmethod
    def tenant_of(approval: Approval) -> str:
        """Locataire d'une carte : celui du fil où elle a été posée."""
        return tenant_of_thread(approval.thread_id)

    @staticmethod
    def visible(approval: Approval) -> bool:
        """Une carte n'existe que dans son locataire. Hors de tout `tenant_scope` (tests unitaires du backend,
        CLI d'exploitation), pas de filtre : la frontière est ailleurs."""
        tid = current_tenant_or_none()
        return tid is None or BaseApprovals.tenant_of(approval) == tid

    def user_tenant(self, user: str | None) -> str | None:
        """Locataire d'un utilisateur d'appareil ou d'un décideur : un `us_…` par son compte, un utilisateur
        autorisé par la config → interne, tout autre → `None`."""
        if user and user.startswith("us_"):
            return self.account_tenant(user) if self.account_tenant is not None else None
        return INTERNAL_TENANT if self.is_authorized(user) else None

    def decider_allowed(self, decided_by: str | None, card_tenant: str, approval: Approval | None = None) -> bool:
        """Un décideur n'est accepté que dans le locataire de la carte : les opérateurs internes sur les cartes internes,
        le compte du testeur sur les SIENNES ; jamais l'opérateur chez un testeur, jamais un testeur chez un autre.

        Exception unique, la carte d'un profil mineur d'un foyer (`household:guardian`, lot X23) : SEUL son
        représentant (le payeur du foyer, `guardian_of(locataire de la carte)`) la décide, depuis ses appareils ; le
        mineur lui-même, jamais."""
        if approval is not None and approval.rule == GUARDIAN_RULE:
            guardian = self.guardian_of(card_tenant) if self.guardian_of is not None else None
            return bool(decided_by) and guardian is not None and decided_by == guardian
        if approval is not None and not self.visible_to(decided_by, approval):
            return False  # carte d'une session de code (ou d'un de ses sous-agents) : son propriétaire seul
        return bool(decided_by) and self.user_tenant(decided_by) == card_tenant

    def _owner(self, thread_id: str) -> str | None:
        if self.thread_owner is None:
            return None
        try:
            return self.thread_owner(thread_id)
        except Exception:  # noqa: BLE001 — propriétaire illisible : échec fermé (personne ne la voit ni ne la décide)
            logger.exception("propriétaire du fil %s illisible", thread_id)
            return ""

    def visible_to(self, user: str | None, approval: Approval) -> bool:
        """Une carte est-elle pour `user` ? Toujours, sauf celle d'une session de code d'un autre compte
        (`thread_owner`)."""
        owner = self._owner(approval.thread_id)
        return owner is None or (bool(owner) and user == owner)

    def device_visible(self, device: Device) -> bool:
        tid = current_tenant_or_none()
        return tid is None or self.user_tenant(device.user) == tid

    # ─────────────────────── port Approvals (core/ports.py) ───────────────────────

    def _card_target_with_host(self, turn: Turn, call: ToolCall) -> str | None:
        """Cible de la carte ; pour un dépôt de fichier par le navigateur, l'hôte de la page qui le recevra s'y ajoute (le fichier part vers cet hôte)."""
        target = card_target(call.name, call.arguments, self.known)
        if target and call.name == "browser_file_upload":
            from urllib.parse import urlsplit

            from nokker.tools import url_guard

            page = url_guard.browser_page(current_tenant_or_none() or "", turn.thread_id)
            host = urlsplit(page[0]).hostname if page and page[0] else None
            target = f"{target}\n→ {host or 'site inconnu'}"
        return target

    def request(self, turn: Turn, call: ToolCall, verdict: Verdict, advice: str | None, *,
                notify: bool = True) -> Approval:
        """`notify=False` : la carte n'est pas encore poussée aux humains (relecteur automatique en cours, §8) ;
        `notify_pending` le fait si elle leur revient."""
        now = self.clock()
        approval = Approval(
            id=str(uuid.uuid4()), thread_id=turn.thread_id, turn_index=turn.index, channel=turn.channel,
            tool_name=call.name, arguments=dict(call.arguments), args_sha256=args_sha256(call.arguments),
            strength=verdict.strength or "standard", rule=verdict.rule, reason=verdict.reason, advice=advice,
            status="pending", created_at=now, expires_at=now + self.default_ttl_s, call_id=call.id or None,
            reason_code=verdict.code, target=self._card_target_with_host(turn, call),
        )
        note_card(approval.id)  # génération d'arrêt à la création : approuvée après un arrêt du fil, elle ne s'exécute pas
        self._store_approval(approval)
        self._append_event(approval.id, "requested", {"rule": approval.rule, "strength": approval.strength})
        if self._pays(approval):
            self.payment_mandates.on_request(approval, turn.sender)
        self._emit("approval.requested", {"approval": approval}, approval.thread_id)
        if notify:
            self.notify_pending(approval)
        return approval

    def pending_duplicate(self, thread_id: str, tool_name: str, digest: str) -> Approval | None:
        """Carte DÉJÀ en attente pour la même action (même fil, même outil, mêmes arguments : empreinte `args_sha256`),
        la plus ancienne ; None sinon. Le noyau la rend au modèle qui redemande une action encore en attente, au lieu
        d'en poser une 2e : décidées, deux cartes identiques exécuteraient l'écriture deux fois."""
        same = [a for a in self.pending() if a.thread_id == thread_id and a.tool_name == tool_name
                and a.args_sha256 == digest]
        return min(same, key=lambda a: a.created_at) if same else None

    def _observe_card(self, method: str, approval: Approval, *extra: Any) -> None:
        obs = self.card_observer
        if obs is None:
            return
        try:
            getattr(obs, method)(approval, *extra)
        except Exception:  # noqa: BLE001 — une bulle ratée ne bloque jamais la carte elle-même
            logger.exception("bulle de la carte %s non suivie (%s)", approval.id, method)

    def notify_pending(self, approval: Approval) -> Approval:
        """Pousse la carte aux humains qui la décident (notificateur des opérateurs, ou celui du testeur)."""
        self._observe_card("approval_pending", approval)
        if self.tenant_of(approval) != INTERNAL_TENANT:
            # Le notificateur Telegram écrit aux opérateurs internes : une carte de testeur ne leur part jamais. La carte
            # d'un profil mineur (X23) ne part pas non plus au mineur : son représentant la décide (/v1/household/approvals).
            if self.tester_notifier is not None and approval.rule != GUARDIAN_RULE:
                try:
                    self.tester_notifier(approval)
                except Exception:  # noqa: BLE001
                    logger.exception("notification testeur en échec pour l'approbation %s", approval.id)
            return approval
        try:
            self.notifier.notify(approval)
        except Exception:  # noqa: BLE001 — une notification ratée ne bloque jamais la demande elle-même
            logger.exception("notifier.notify a échoué pour l'approbation %s", approval.id)
        return approval

    def _load_visible(self, approval_id: str) -> Approval | None:
        approval = self._load_approval(approval_id)
        return approval if approval is not None and self.visible(approval) else None

    def get(self, approval_id: str) -> Approval | None:
        approval = self._load_visible(approval_id)
        if approval is not None:
            self._expire_if_needed(approval)
        return approval

    def pending(self, user: str | None = None) -> list[Approval]:
        items = [a for a in self._list_pending_approvals(user) if self.visible(a)]
        for a in items:
            self._expire_if_needed(a)
        return [a for a in items if a.status == "pending"]

    # ─────────────────────── règles suggérées (docs/APPROVALS.md §7) ───────────────────────
    # Primitives optionnelles : un backend qui ne les a pas ne propose rien (liste vide), jamais une erreur de route.

    def _list_history(self, since: float) -> list[Approval]:
        return []

    def _load_suggestion_marks(self, user: str) -> dict[str, dict]:
        return {}

    def _store_suggestion_mark(self, suggestion_id: str, user: str, state: str, rule: str,
                               provenance: dict) -> None:
        raise NotImplementedError

    def history(self, since: float) -> list[Approval]:
        """Cartes du locataire courant créées depuis `since`, tous statuts (lecture seule, pour les suggestions)."""
        return [a for a in self._list_history(since) if self.visible(a)]

    def suggestion_marks(self, user: str) -> dict[str, dict]:
        """{id de suggestion: {state: accepted|dismissed, rule, provenance, at}} de `user` dans le locataire courant."""
        return self._load_suggestion_marks(user)

    def mark_suggestion(self, suggestion_id: str, user: str, state: str, rule: str, provenance: dict) -> None:
        if state not in ("accepted", "dismissed"):
            raise ValueError(f"état de suggestion inconnu : {state!r}")
        self._store_suggestion_mark(suggestion_id, user, state, rule, provenance)

    def _expire_if_needed(self, approval: Approval) -> None:
        if approval.status != "pending":
            return
        reason = None
        if self.clock() <= approval.expires_at and self.stale_reason is not None:
            try:
                reason = self.stale_reason(approval)
            except Exception:  # noqa: BLE001 — un contrôle de péremption ne casse jamais une lecture
                reason = None
            if not reason:
                return
        elif self.clock() <= approval.expires_at:
            return
        approval.status = "expired"
        self._store_approval(approval)
        self._append_event(approval.id, "expired", {"reason": str(reason)[:200]} if reason else {})
        self._observe_card("approval_card_changed", approval)

    def expire_false_positive(self, approval_id: str, reason: str) -> Approval | None:
        """Ferme PROPREMENT une carte en attente posée à tort (faux positif, ex. lecture du plan `todo` classée en écriture, QA 06.12) :
        statut `expired`, événement `expired` portant la raison, bulle suivie. Une carte qui n'est plus `pending` (décidée, déjà échue) n'est
        pas touchée : rend None. Jamais une décision : rien n'est exécuté."""
        approval = self._load_approval(approval_id)
        if approval is None or approval.status != "pending":
            return None
        approval.status = "expired"
        self._store_approval(approval)
        self._append_event(approval.id, "expired", {"reason": str(reason)[:200], "false_positive": True})
        self._observe_card("approval_card_changed", approval)
        return approval

    def mark_executing(self, approval_id: str) -> Approval:
        """Posé par l'exécuteur au démarrage de l'outil d'une carte approuvée : `approved` → `executing` (instant dans
        `executing_at`), événement `executing`, `approval.executing` sur le flux et bulle suivie. Une carte qui n'est plus
        `approved` (déjà en cours, terminée, refusée) n'est pas touchée : l'appelant lit le statut rendu."""
        approval = self._load_approval(approval_id)
        if approval is None:
            raise ApprovalNotFound(approval_id)
        if approval.status != "approved":
            return approval
        approval.status, approval.executing_at = "executing", self.clock()
        with self._flight_lock:
            self._in_flight.add(approval.id)
        self._store_approval(approval)
        self._append_event(approval.id, "executing", {})
        self._emit("approval.executing", {"approval_id": approval.id, "tool_name": approval.tool_name,
                                          "executing_at": approval.executing_at}, approval.thread_id)
        self._observe_card("approval_card_changed", approval)
        return approval

    # ─────────────────────── cartes `executing` interrompues (processus mort pendant l'outil) ───────────────────────

    def end_executing(self, approval_id: str) -> None:
        """L'outil de cette carte ne tourne plus en ce processus (succès, échec, exception, annulation) : idempotent."""
        with self._flight_lock:
            self._in_flight.discard(approval_id)

    def _flying(self) -> frozenset[str]:
        with self._flight_lock:
            return frozenset(self._in_flight)

    def _interrupt_stale_rows(self, cutoff: float, exclude: frozenset[str] = frozenset()) -> list[Approval]:
        """Primitive de stockage : passe ATOMIQUEMENT `executing` → `interrupted` les cartes du locataire courant dont
        l'instant de début (`executing_at`, sinon la décision, sinon la création) est antérieur à `cutoff`, et rend
        les cartes ainsi changées (une carte déjà passée, ou terminée entre-temps, n'y figure pas) ; les ids de `exclude` (exécutions en vol dans ce
        processus) ne sont jamais touchés."""
        raise NotImplementedError

    def tenants(self) -> list[str] | None:
        """Locataires à balayer hors de tout `tenant_scope` ; `None` = un seul passage sans scope (backend mémoire)."""
        return None

    def interrupt_stale_executing(self, older_than_s: float = EXECUTING_STALE_S, now: float | None = None) -> list[str]:
        """Une carte `executing` depuis plus de `older_than_s` (borné à `MIN_EXECUTING_STALE_S`) passe `interrupted` : le
        processus est mort pendant l'outil, son résultat est inconnu. Statut FINAL, jamais relancé (au plus une exécution) :
        l'exécuteur ne la reprend pas, `APPROVED_LIVE` ne la compte pas, `mark_executed`/`mark_failed` ne l'écrasent pas. Une carte
        dont l'outil tourne EN CE PROCESSUS (`_in_flight`) n'est JAMAIS marquée, même vieille ; au démarrage l'ensemble est vide. Un événement `interrupted` par carte (ancienneté
        et ancien statut, aucune donnée de la carte), `approval.interrupted` sur le flux, bulle suivie. Idempotent
        (le second passage ne trouve plus rien). Dans une requête : le locataire courant ; balayeur de fond (hors scope) :
        un passage par locataire connu, chacun dans son `tenant_scope` (RLS). Rend les ids passés `interrupted`."""
        t = self.clock() if now is None else now
        cutoff = t - max(MIN_EXECUTING_STALE_S, float(older_than_s))
        tenants = self.tenants()
        if current_tenant_or_none() is not None or tenants is None:
            return self._interrupt_pass(cutoff, t)
        ids: list[str] = []
        for tid in tenants:
            try:
                with tenant_scope(tid):
                    ids += self._interrupt_pass(cutoff, t)
            except Exception:  # noqa: BLE001 — un locataire en échec n'arrête pas le balayage des autres
                logger.exception("balayage des cartes executing en échec pour %s", tid)
        return ids

    def _interrupt_pass(self, cutoff: float, now: float) -> list[str]:
        ids: list[str] = []
        for a in self._interrupt_stale_rows(cutoff, self._flying()):
            ids.append(a.id)
            age = max(0, int(now - (a.executing_at or a.decided_at or a.created_at)))
            logger.warning("carte %s executing depuis %ss : interrompue (résultat inconnu)", a.id, age)
            try:
                self._append_event(a.id, "interrupted", {"from": "executing", "age_s": age})
                self._emit("approval.interrupted", {"approval_id": a.id, "tool_name": a.tool_name, "age_s": age},
                           a.thread_id)
            except Exception:  # noqa: BLE001 — la carte est déjà passée : le journal manqué ne la rend pas à l'exécuteur
                logger.exception("événement interrupted de la carte %s non écrit", a.id)
            self._observe_card("approval_card_changed", a)
        return ids

    def mark_executed(self, approval_id: str, result_summary: str) -> Approval:
        """Posé par `nokker.approvals.executor.ApprovalExecutor` APRÈS un `decide(..., 'approve')`
        réussi et l'exécution réelle de l'outil — pas dans le Protocol `Approvals` (core/ports.py, qui ne
        porte que ce dont `Kernel` a besoin), seulement sur le backend concret."""
        approval = self._load_approval(approval_id)
        if approval is None:
            raise ApprovalNotFound(approval_id)
        self.end_executing(approval_id)
        if approval.status == "interrupted":  # statut FINAL : un résultat tardif ne l'écrase jamais
            logger.warning("carte %s interrompue : résultat executed ignoré", approval_id)
            return approval
        approval.status, approval.result_summary, approval.error = "executed", result_summary, None
        self._store_approval(approval)
        self._append_event(approval.id, "executed", {})
        self._observe_card("approval_card_changed", approval)
        return approval

    def mark_failed(self, approval_id: str, error: str) -> Approval:
        approval = self._load_approval(approval_id)
        if approval is None:
            raise ApprovalNotFound(approval_id)
        self.end_executing(approval_id)
        if approval.status == "interrupted":
            logger.warning("carte %s interrompue : résultat failed ignoré", approval_id)
            return approval
        approval.status, approval.error = "failed", error
        self._store_approval(approval)
        self._append_event(approval.id, "failed", {"error": error})
        self._observe_card("approval_card_changed", approval)
        return approval

    def challenge(self, approval_id: str, ttl_s: float | None = None, *, bind_tool: bool = False) -> Challenge:
        """`ttl_s` : durée du défi (défaut `challenge_ttl_s`, 120 s) ; une carte relayée vers nokker.ai (lot X10) en
        demande une plus longue, bornée par l'expiration de la carte elle-même. `bind_tool` : le nom de l'outil entre
        dans le défi (cartes relayées : nokker.ai vérifie lui-même qu'une preuve d'envoi porte sur CET outil, X20b)."""
        approval = self._load_visible(approval_id)
        if approval is None:
            raise ApprovalNotFound(approval_id)
        self._expire_if_needed(approval)
        if approval.status == "expired":
            raise ApprovalExpired(approval_id)
        if approval.status != "pending":
            raise ApprovalNotPending(approval.status)
        now = self.clock()
        nonce = new_nonce()
        exp = min(now + (self.challenge_ttl_s if ttl_s is None else ttl_s), approval.expires_at)
        self._reserve_nonce(nonce, approval_id, exp)
        return Challenge(approval_id=approval_id, args_sha256=approval.args_sha256, nonce=nonce, exp=exp,
                         tool=approval.tool_name if bind_tool else None,
                         mandate_sha256=self.payment_mandates.binding(approval) if self._pays(approval) else None)

    def _pays(self, approval: Approval) -> bool:
        """Carte « à payer » avec le drapeau `payments` allumé (docs/PAYMENTS.md)."""
        return self.payment_mandates is not None and self.payment_mandates.covers(approval)

    def _refuse_unsigned_payment(self, approval: Approval, decision: str) -> None:
        """Une carte « à payer » ne s'approuve qu'avec la passkey de la personne (`decide`) : ni jeton local, ni
        attestation, ni décision relayée. Refuser reste possible partout."""
        if decision == "approve" and self._pays(approval):
            raise ProofInvalid("carte « à payer » : approbation par passkey exigée (mandat signé)")

    def _pending_card(self, approval_id: str, decision: str) -> Approval:
        """La carte à décider, encore en attente ; lève sinon. Appelée SOUS `_decision_lock`."""
        if decision not in ("approve", "reject"):
            raise ProofInvalid(f"décision inconnue : {decision!r}")
        approval = self._load_visible(approval_id)
        if approval is None:
            raise ApprovalNotFound(approval_id)
        self._expire_if_needed(approval)
        if approval.status == "expired":
            raise ApprovalExpired(approval_id)
        if approval.status != "pending":
            raise ApprovalNotPending(approval.status)
        return approval

    @staticmethod
    def _check_challenge(approval: Approval, proof: Proof) -> str:
        """Le défi de la preuve porte sur CETTE carte, l'audience des décisions et des arguments inchangés ; rend son
        nonce (pas encore consommé)."""
        if not proof.challenge:
            raise ProofInvalid("preuve sans défi (`challenge` manquant)")
        try:
            challenge_obj = json.loads(proof.challenge)
        except json.JSONDecodeError as e:
            raise ProofInvalid(f"défi illisible : {e}") from e
        if not isinstance(challenge_obj, dict):
            raise ProofInvalid("défi illisible : objet JSON attendu")
        if challenge_obj.get("approval_id") != approval.id:
            raise ProofInvalid("le défi porte sur une autre approbation")
        if challenge_obj.get("aud") != "nokker-approval":
            raise ProofInvalid("audience du défi invalide")
        # Anti-falsification : l'empreinte dans le défi ET l'empreinte recalculée MAINTENANT sur les
        # arguments stockés doivent toutes les deux valoir l'empreinte posée à la demande — une
        # divergence de l'une ou l'autre dit que quelque chose a changé entre la demande et la décision.
        fresh_hash = args_sha256(approval.arguments)
        if fresh_hash != approval.args_sha256 or challenge_obj.get("args_sha256") != approval.args_sha256:
            raise ProofInvalid("empreinte des arguments modifiée depuis la demande (args_sha256)")
        if "tool" in challenge_obj and challenge_obj["tool"] != approval.tool_name:
            raise ProofInvalid("le défi porte sur un autre outil")
        nonce = challenge_obj.get("nonce")
        if not nonce or not isinstance(nonce, str):
            raise ProofInvalid("nonce de défi invalide, expiré, ou déjà utilisé")
        return nonce

    @staticmethod
    def _reason_extra(decision: str, reason: str | None, extra: dict | None = None) -> dict | None:
        """Motif d'un REFUS donné par la personne (`decision_reason`) : écrit à l'événement `rejected` et à `approval.decided`.
        Sur une approbation, ou sans motif : ignoré, `extra` rendu tel quel."""
        if decision != "approve" and reason:
            return {**(extra or {}), "decision_reason": reason}
        return extra

    def decision_reason(self, approval_id: str) -> str | None:
        """Motif donné avec le refus de cette carte (lu au journal de la carte : aucun champ ni colonne de plus), ou None."""
        for kind, data in reversed(self._load_events(approval_id)):
            if kind == "rejected" and isinstance(data, dict):
                return str(data["decision_reason"]) if data.get("decision_reason") else None
        return None

    def _commit(self, approval: Approval, decision: str, decided_by: str, decided_via: str,
                extra: dict | None = None) -> Approval:
        approval.status = "approved" if decision == "approve" else "rejected"
        approval.decided_by, approval.decided_via, approval.decided_at = decided_by, decided_via, self.clock()
        self._store_approval(approval)
        self._append_event(approval.id, approval.status,
                           {"decided_by": decided_by, "decided_via": decided_via, **(extra or {})})
        return approval

    def note_forwarded(self, approval: Approval, machine_id: str | None = None) -> None:
        """Carte forte déposée chez nokker.ai (lot X10, `nokker/local/remote_approvals.py`) : le lien de décision est
        parti au téléphone. `approval.forwarded {approval_id, thread_id}` dit aux clients locaux (éditeurs) où la
        carte attend ; rien ne change dans la carte (le terminal peut toujours la décider).
        `machine_id` (`mc_<16 hex>`, l'identifiant que nokker.ai a donné à cette machine) : posé dans l'événement et dans
        l'état de la bulle `approval`, pour que le web de nokker.ai lise et décide la carte par la route des machines
        (`/v1/link/machines/<machine_id>/approvals/<id>`) et non par celle des cartes du compte (docs/RELAYED-CARDS-FRONT.md)."""
        data = {"approval_id": approval.id, "thread_id": approval.thread_id}
        if machine_id:
            data["machine_id"] = machine_id
        with tenant_scope(self.tenant_of(approval)):
            self._emit("approval.forwarded", data, approval.thread_id)
        if machine_id:
            self._observe_card("approval_forwarded", approval, machine_id)

    def _emit_decided(self, approval: Approval, host: dict[str, str] | None = None) -> None:
        if approval.status == "rejected" and self._pays(approval):  # mandat refusé avec sa carte (budget libéré)
            try:
                self.payment_mandates.on_rejected(approval)
            except Exception:  # noqa: BLE001 — la carte est refusée quoi qu'il arrive au mandat
                logger.exception("mandat de la carte %s non marqué refusé", approval.id)
        self._emit("approval.decided", {"approval_id": approval.id, "decision": approval.status,
                                        "by": approval.decided_by, "via": approval.decided_via, **(host or {})},
                   approval.thread_id)
        self._observe_card("approval_card_changed", approval)

    def decide(self, approval_id: str, decision: str, proof: Proof, *, reason: str | None = None) -> Approval:
        with self._decision_lock:
            approval = self._pending_card(approval_id, decision)
            nonce = self._check_challenge(approval, proof)
            if not self._consume_nonce(nonce, approval_id):
                raise ProofInvalid("nonce de défi invalide, expiré, ou déjà utilisé")
            decided_by, decided_via = self._verify_proof(approval, decision, proof)
            if not self.decider_allowed(decided_by, self.tenant_of(approval), approval):
                raise ProofInvalid(f"utilisateur non autorisé à décider : {decided_by!r}")
            if decision == "approve" and approval.rule == "phone:enroll" \
                    and (proof.device_id or "") == str((approval.arguments or {}).get("requested_from") or "-"):
                # Inscription d'un téléphone (P7a) : jamais signée par l'appareil qui la demande (un téléphone volé ne
                # s'inscrit pas seul) ; un AUTRE appareil enrôlé du membre.
                raise ProofInvalid("inscription d'un téléphone : à signer sur un autre de tes appareils")
            if decision == "approve" and self._pays(approval):
                try:  # le mandat est scellé AVANT l'approbation : pas de carte approuvée sans mandat signé
                    self.payment_mandates.check_and_seal(
                        approval, proof, self._load_device(proof.device_id or ""), decided_by, decided_via,
                        origin=self.webauthn_origin, rp_id=None)
                except ValueError as e:
                    raise ProofInvalid(str(e)) from e
            extra = self._reason_extra(decision, reason)
            approval = self._commit(approval, decision, decided_by, decided_via, extra)
        self._emit_decided(approval, extra)
        return approval

    def dismiss(self, approval_id: str, user: str, *, reason: str | None = None) -> Approval:
        """REFUS par la SESSION du propriétaire de la carte, sans preuve d'appareil (QA 06.12 : depuis un navigateur connecté par code, même
        « Refuser » échouait en 403). Refuser ne fait rien d'irréversible : n'importe quelle force de carte. JAMAIS une approbation : cette
        méthode ne sait que refuser (`decided_via` = `session-dismiss`, au journal comme toute décision)."""
        with self._decision_lock:
            approval = self._pending_card(approval_id, "reject")
            who = (user or "").strip().lower()
            if not who or not self.decider_allowed(who, self.tenant_of(approval), approval):
                raise ProofInvalid(f"utilisateur non autorisé à refuser : {who!r}")
            extra = self._reason_extra("reject", reason)
            approval = self._commit(approval, "reject", who, "session-dismiss", extra)
        self._emit_decided(approval, extra)
        return approval

    def decide_local_passkey(self, approval_id: str, decision: str, proof: Proof, *, origin: str,
                             local_ok: Callable[[Approval], bool], owner: str, reason: str | None = None) -> Approval:
        """Décision signée par une passkey LOCALE (Lokkal, rpId `localhost`, origine `http://localhost:<port>`) —
        docs/PAY-AGENT.md §11. N'est acceptée QUE pour une carte `payments:to_pay` dont le mandat est own_card
        (`local_ok`) : toute autre carte lève `NotLocalApproval` et continue de se signer chez nokker.ai. Mêmes
        contrôles que `decide` (défi de CETTE carte, usage unique du nonce, appareil approuvé qui décide, UV exigé), et
        le mandat est scellé par la même preuve, vérifiée contre l'origine locale."""
        if urlsplit(origin or "").hostname != LOCAL_PASSKEY_RP_ID:
            raise ProofInvalid("origine de la passkey locale invalide (http://localhost:<port> attendu)")
        with self._decision_lock:
            approval = self._pending_card(approval_id, decision)
            if approval.rule != PAY_RULE or not local_ok(approval):
                raise NotLocalApproval("carte non signable en local : à signer sur nokker.ai")
            device = self._load_device(proof.device_id or "")
            if device is None:
                raise ProofInvalid("appareil inconnu")
            if not proof.webauthn_signature:
                raise ProofInvalid("preuve WebAuthn attendue (passkey locale)")
            nonce, decided_via = self.verify_signed_decision(approval, decision, proof, device, origin=origin,
                                                             rp_id=LOCAL_PASSKEY_RP_ID)
            if not self._consume_nonce(nonce, approval_id):
                raise ProofInvalid("nonce de défi invalide, expiré, ou déjà utilisé")
            decided_by = device.user
            # Le propriétaire de la machine, sur SA machine (Lokkal : locataire interne) : son appareil seulement, sur
            # une carte qu'il voit. (`decider_allowed` ne s'applique pas : `local-owner` n'est ni un compte us_… ni un
            # opérateur de la config.)
            if decided_by != owner.strip().lower() or self.tenant_of(approval) != INTERNAL_TENANT \
                    or not self.visible_to(owner, approval):
                raise ProofInvalid(f"utilisateur non autorisé à décider : {decided_by!r}")
            if decision == "approve" and self._pays(approval):
                try:
                    self.payment_mandates.check_and_seal(approval, proof, device, decided_by, decided_via,
                                                         origin=origin, rp_id=LOCAL_PASSKEY_RP_ID)
                except ValueError as e:
                    raise ProofInvalid(str(e)) from e
            extra = self._reason_extra(decision, reason)
            approval = self._commit(approval, decision, decided_by, "local-passkey", extra)
        self._emit_decided(approval, extra)
        return approval

    def decide_local(self, approval_id: str, decision: str, decided_by: str, *, on_behalf_of: str | None = None,
                     via: str | None = None, reason: str | None = None) -> Approval:
        """Décision par le propriétaire de la machine (Nokker Lokkal, jeton local, docs/LOKKAL.md §7.4.3) : mêmes
        contrôles d'état et d'empreinte des arguments que `decide`, sans signature d'appareil. Appelée seulement par
        la route locale, jamais par une route qu'on peut joindre depuis la passerelle.

        `on_behalf_of` / `via` (hôte qui pilote le noyau : l'utilisateur de l'hôte qui a vraiment décidé, et le rail —
        `web`, `teams`, `rule`…) : écrits à l'événement `approved`/`rejected` et à `approval.decided`, jamais dans
        `decided_by` (qui reste le jeton local) ; absents, comportement inchangé."""
        with self._decision_lock:
            approval = self._pending_card(approval_id, decision)
            if args_sha256(approval.arguments) != approval.args_sha256:
                raise ProofInvalid("empreinte des arguments modifiée depuis la demande (args_sha256)")
            self._refuse_unsigned_payment(approval, decision)
            if decision == "approve" and approval.rule == GUARDIAN_RULE:
                # Profil mineur (X23) : seul le représentant approuve, à la clé de SON appareil (decide).
                raise ProofInvalid("carte d'un profil mineur : son représentant l'approuve depuis ses appareils")
            if decision == "approve" and (approval.rule == "ops:prod" or approval.rule.startswith("ops:prod:")):
                # Plancher prod (lot X11) : approuver se fait à la clé d'appareil seulement, jamais au jeton local
                # (défense en profondeur : la route locale refuse déjà) ; refuser reste possible ici.
                raise ProofInvalid("carte prod : clé d'appareil exigée (docs/APPROVALS.md), pas le jeton local")
            if decision == "approve" and approval.rule == "home:strong":
                # Maison (docs/HOME-ASSISTANT.md) : serrure, alarme, garage, portail, caméra, script ou automatisation,
                # chauffage hors bornes — passkey ou Mini App seulement ; refuser reste possible ici.
                raise ProofInvalid("action sensible de la maison : clé d'appareil exigée, pas le jeton local")
            if decision == "approve" and approval.rule == "home_watch:strong":
                # Veille du foyer (docs/HOME-WATCH.md) : direct d'une caméra, pause d'un appareil, relance d'une
                # sauvegarde — passkey ou Mini App seulement ; refuser reste possible ici.
                raise ProofInvalid("veille du foyer : clé d'appareil exigée, pas le jeton local")
            if decision == "approve" and approval.rule == "pages:publish":
                # Publier une page (docs/LOKKAL.md §7.26) : une sortie vers le public, signée à la clé d'appareil
                # seulement ; refuser reste possible au jeton local.
                raise ProofInvalid("publication de page : clé d'appareil exigée, pas le jeton local")
            host = {k: v for k, v in (("on_behalf_of", on_behalf_of), ("via", via)) if v}
            host = self._reason_extra(decision, reason, host) or {}
            approval = self._commit(approval, decision, decided_by, "local-token", host or None)
        self._emit_decided(approval, host or None)
        return approval

    # ─────────────────────── relecteur automatique (docs/APPROVALS.md §8) ───────────────────────

    def decide_auto(self, approval_id: str, decision: str, reason: str, *, model: str = "", by_rule: bool = False,
                    effect: str | None = None) -> Approval:
        """Décision du relecteur automatique sur une carte `standard` encore en attente : `approve` | `reject` la
        décident (`decided_by = decided_via = "auto-review"`), `escalate` la laisse en attente pour l'humain. Dans tous
        les cas la relecture est rangée sur la carte (`auto_review`) et journalisée. Une carte de la liste fermée
        (`auto_review.excluded`) lève `ProofInvalid` : défense en profondeur, le noyau ne la soumet déjà pas."""
        from nokker.approvals.auto_review import DECIDED_BY, DECIDED_VIA, DECISIONS, excluded

        if decision not in DECISIONS:
            raise ProofInvalid(f"décision inconnue : {decision!r}")
        with self._decision_lock:
            approval = self._pending_card(approval_id, "approve")
            why = excluded(approval, effect)
            if why is not None:
                raise ProofInvalid(f"carte hors du relecteur automatique ({why})")
            if args_sha256(approval.arguments) != approval.args_sha256:
                raise ProofInvalid("empreinte des arguments modifiée depuis la demande (args_sha256)")
            approval.auto_review = {"decision": decision, "reason": reason, "model": model, "at": self.clock(),
                                    "by_rule": by_rule}
            extra = {"auto_review": dict(approval.auto_review)}
            if decision == "escalate":
                self._store_approval(approval)
                self._append_event(approval.id, "auto_review", extra)
            else:
                approval = self._commit(approval, decision, DECIDED_BY, DECIDED_VIA, extra)
        if decision == "escalate":
            self._emit("approval.auto_review", {"approval_id": approval.id, "decision": decision, "reason": reason},
                       approval.thread_id)
        else:
            self._emit_decided(approval)
        return approval

    def revoke_auto_review(self, approval_id: str, user: str) -> Approval:
        """Le propriétaire révoque après coup une décision du relecteur automatique. Refus révoqué : la carte revient
        en attente (`pending`, ou `expired` si son délai est passé) et part aux humains. Approbation révoquée : la
        carte reste ce qu'elle est (l'effet a eu lieu, la carte le dit). Dans les deux cas : `auto_review.revoked_by`
        / `revoked_at`, événement `auto_review_revoked`."""
        from nokker.approvals.auto_review import DECIDED_VIA

        with self._decision_lock:
            approval = self._load_visible(approval_id)
            if approval is None:
                raise ApprovalNotFound(approval_id)
            rec = dict(approval.auto_review or {})
            if rec.get("revoked_by"):
                raise ApprovalNotPending("décision automatique déjà révoquée")
            if approval.decided_via != DECIDED_VIA or rec.get("decision") not in ("approve", "reject"):
                raise ApprovalNotPending("aucune décision du relecteur automatique à révoquer")
            if not self.decider_allowed(user, self.tenant_of(approval), approval):
                raise ProofInvalid(f"utilisateur non autorisé à révoquer : {user!r}")
            now = self.clock()
            rec.update(revoked_by=user, revoked_at=now)
            approval.auto_review = rec
            previous = approval.status
            if rec["decision"] == "reject":
                approval.status = "pending" if now <= approval.expires_at else "expired"
                approval.decided_by = approval.decided_via = approval.decided_at = None
            self._store_approval(approval)
            self._append_event(approval.id, "auto_review_revoked", {"by": user, "previous": previous,
                                                                    "decision": rec["decision"]})
        self._emit("approval.auto_review_revoked", {"approval_id": approval.id, "by": user,
                                                    "decision": rec["decision"], "status": approval.status},
                   approval.thread_id)
        if approval.status == "pending":
            self.notify_pending(approval)
        return approval

    def record_rollback(self, approval_id: str, user: str, *, checkpoint_id: str, restored: list[str],
                        conflicts: list[str]) -> None:
        """Journal des approbations : restauration du point de retour d'une approbation automatique révoquée
        (`POST /v1/approvals/{id}/auto-review/rollback`) — qui, quand, fichiers restaurés, conflits. Événement
        `auto_review_rollback` et `approval.auto_review_rollback` sur le bus."""
        with self._decision_lock:
            approval = self._load_visible(approval_id)
            if approval is None:
                raise ApprovalNotFound(approval_id)
            data = {"by": user, "at": self.clock(), "checkpoint_id": checkpoint_id, "restored": list(restored),
                    "conflicts": list(conflicts)}
            self._append_event(approval.id, "auto_review_rollback", data)
        self._emit("approval.auto_review_rollback", {"approval_id": approval.id, **data}, approval.thread_id)

    def decide_remote(self, approval_id: str, decision: str, proof: Proof, device: Device, *, origin: str,
                      decided_by: str, rp_id: str | None = None, reason: str | None = None) -> Approval:
        """Décision venue par nokker.ai (lot X10, docs/LOKKAL.md §7.3) : la preuve est vérifiée ICI, sur la machine,
        exactement comme une décision signée locale (`_verify_device_proof` : mêmes règles d'appareil, UV exigé pour
        une carte forte), mais contre la clé publique d'un appareil du compte lié (`device`, donnée par nokker.ai) et
        l'origine WebAuthn de nokker.ai (`origin`, `rp_id`). nokker.ai n'a aucune clé privée d'appareil : il ne peut
        rien décider seul.

        Le nonce n'est consommé qu'APRÈS une preuve valide : une preuve fausse (relais fautif, compte volé) ne brûle pas
        le défi de la carte, l'appareil légitime peut encore signer. Le rejeu reste impossible : une preuve valide
        consomme le nonce, et une seconde preuve sur le même défi est refusée. `decided_by` : l'identité locale sous
        laquelle l'outil s'exécute (le propriétaire de la machine) ; l'appareil et le compte vont au journal."""
        with self._decision_lock:
            approval = self._pending_card(approval_id, decision)
            if decision == "approve" and approval.rule == GUARDIAN_RULE:
                raise ProofInvalid("carte d'un profil mineur : son représentant l'approuve depuis ses appareils")
            self._refuse_unsigned_payment(approval, decision)
            nonce, via = self.verify_signed_decision(approval, decision, proof, device, origin=origin, rp_id=rp_id)
            if not self._consume_nonce(nonce, approval_id):
                raise ProofInvalid("nonce de défi invalide, expiré, ou déjà utilisé")
            approval = self._commit(approval, decision, decided_by, via, self._reason_extra(
                decision, reason, {"remote": True, "device_id": device.id, "account": device.user}))
        self._emit_decided(approval, self._reason_extra(decision, reason))
        return approval

    def decide_attested(self, approval_id: str, decision: str, challenge: str, *, decided_by: str, account: str,
                        device_id: str, jti: str, reason: str | None = None) -> Approval:
        """Décision par la Mini App Telegram, sur la foi d'une ATTESTATION de nokker.ai (lot X10, docs/LOKKAL.md §7.3).
        La signature de l'attestation, son `aud`, son `sub`, son `approval_id`, son `challenge_sha256`, son âge et son
        `jti` sont vérifiés par l'appelant (`RemoteApprovals`) ; ici, l'état de la carte et le défi, comme pour une preuve
        d'appareil : carte forte en attente, défi sur CETTE carte et les arguments inchangés, nonce consommé. Ici la
        machine croit nokker.ai pour cette carte : les cartes dont le plancher est la clé d'appareil (prod, publication
        de page, profil mineur) et celles des connecteurs relayés (nokker.ai y veut la signature de l'appareil lui-même)
        sont refusées. `decided_via` = `telegram-attested`."""
        with self._decision_lock:
            approval = self._pending_card(approval_id, decision)
            if approval.strength != "strong":
                raise ProofInvalid("attestation : carte forte seulement")
            self._require_device_key_free(approval)
            self._refuse_unsigned_payment(approval, decision)
            nonce = self._check_challenge(approval, Proof(challenge=challenge))
            if not self._consume_nonce(nonce, approval_id):
                raise ProofInvalid("nonce de défi invalide, expiré, ou déjà utilisé")
            approval = self._commit(approval, decision, decided_by, "telegram-attested", self._reason_extra(
                decision, reason, {"remote": True, "device_id": device_id, "account": account, "attestation_jti": jti}))
        self._emit_decided(approval, self._reason_extra(decision, reason))
        return approval

    def decide_physical(self, approval_id: str, *, decided_by: str, evidence: dict) -> Approval:
        """Approbation par geste physique de présence (heurtoir, docs/KNOCK.md §5.3) : un toc toc toc entendu dans
        une pièce où la carte était armée, ET la présence d'un membre autorisé recoupée (Home Assistant ou Wi-Fi). Le
        noyau des déclencheurs (`nokker/knock/hub.py`) a déjà vérifié présence, fraîcheur et armement ; ici, l'état de
        la carte, la liste FERMÉE (`knock_refusal` : standard seulement, jamais une carte à clé d'appareil),
        l'empreinte des arguments et le décideur dans le locataire de la carte. Approuver seulement (un toc ne refuse
        pas). `decided_via` = `knock+presence` ; `evidence` (pièce, source du toc, sources de présence) va au journal."""
        from nokker.knock.policy import DECIDED_VIA, knock_refusal

        with self._decision_lock:
            approval = self._pending_card(approval_id, "approve")
            why = knock_refusal(approval)
            if why:
                raise ProofInvalid(f"heurtoir : {why}")
            if args_sha256(approval.arguments) != approval.args_sha256:
                raise ProofInvalid("empreinte des arguments modifiée depuis la demande (args_sha256)")
            if not self.decider_allowed(decided_by, self.tenant_of(approval), approval):
                raise ProofInvalid(f"utilisateur non autorisé à décider : {decided_by!r}")
            approval = self._commit(approval, "approve", decided_by, DECIDED_VIA, {"physical": dict(evidence)})
        self._emit_decided(approval)
        return approval

    @staticmethod
    def _require_device_key_free(approval: Approval) -> None:
        from nokker.qa.permissions import RELAY_CARD_RULE

        rule = approval.rule or ""
        if rule == GUARDIAN_RULE:
            raise ProofInvalid("carte d'un profil mineur : son représentant l'approuve depuis ses appareils")
        if rule == "ops:prod" or rule.startswith("ops:prod:") or rule == "pages:publish":
            raise ProofInvalid("carte prod ou publication de page : clé d'appareil exigée (passkey), pas une "
                               "attestation de nokker.ai")
        if rule == RELAY_CARD_RULE:
            raise ProofInvalid("carte de connecteur relayé : nokker.ai exige la signature de l'appareil lui-même "
                               "(passkey)")

    def verify_signed_decision(self, approval: Approval, decision: str, proof: Proof, device: Device, *,
                               origin: str, rp_id: str | None = None) -> tuple[str, str]:
        """Vérification PURE d'une décision signée par un appareil donné (sans état : rien n'est consommé ni écrit) :
        le défi porte sur CETTE carte (id, audience, empreinte des arguments, outil s'il est lié), la preuve nomme
        CET appareil, pas de TOTP, puis `_verify_device_proof` (appareil approuvé et qui décide, UV exigé pour une carte
        forte, origine et rpId WebAuthn). Rend `(nonce du défi, decided_via)` ; lève `ProofInvalid`.

        Une seule routine pour la machine (`decide_remote`, lot X10) et pour nokker.ai quand il vérifie lui-même la
        preuve d'un envoi relayé (lot X20b, `nokker/cloud/relay.py`) : chacun tient ensuite son propre usage unique."""
        nonce = self._check_challenge(approval, proof)
        if proof.totp:
            raise ProofInvalid("TOTP non accepté pour une décision à distance — clé d'appareil requise")
        if proof.device_id != device.id:
            raise ProofInvalid("la preuve nomme un autre appareil")
        return nonce, self._verify_device_proof(approval, decision, proof, device, origin=origin, rp_id=rp_id)

    def _verify_proof(self, approval: Approval, decision: str, proof: Proof) -> tuple[str, str]:
        """Renvoie `(decided_by, decided_via)` ou lève `ProofInvalid`. `proof.challenge` a déjà été
        validé (nonce/audience/args_sha256) par `decide()` — ici on ne vérifie que l'IDENTITÉ."""
        if proof.totp:
            if approval.strength == "strong":
                raise ProofInvalid("TOTP non accepté pour une approbation « strong » — clé d'appareil requise")
            user = (proof.totp_user or "").strip().lower()
            if not user:
                raise ProofInvalid("`totp_user` manquant")
            secret_info = self._load_totp(user)
            if secret_info is None:
                raise ProofInvalid(f"aucun secret TOTP enrôlé pour {user!r}")
            secret_b32, last_step = secret_info
            step = totp_matching_step(secret_b32, proof.totp)
            if step is None:
                raise ProofInvalid("code TOTP invalide")
            if last_step is not None and step <= last_step:
                raise ProofInvalid("code TOTP déjà utilisé")
            self._set_totp_last_step(user, step)
            return user, "totp"

        if proof.device_id and (proof.webauthn_signature or proof.signature):
            device = self._load_device(proof.device_id)
            if device is None:
                raise ProofInvalid("appareil inconnu")
            return device.user, self._verify_device_proof(approval, decision, proof, device,
                                                          origin=self.webauthn_origin)

        raise ProofInvalid("aucune preuve exploitable (signature d'appareil, WebAuthn, ou TOTP)")

    def _verify_device_proof(self, approval: Approval, decision: str, proof: Proof, device: Device, *,
                             origin: str | None, rp_id: str | None = None) -> str:
        """Preuve d'un appareil (WebAuthn ou signature P1363) sur `"<challenge>.<decision>"` ; rend `decided_via` ou
        lève `ProofInvalid`. Une seule routine pour la décision locale (`decide`) et celle venue par nokker.ai
        (`decide_remote`) : mêmes règles d'appareil (approuvé, pas de simple connexion), UV exigé pour une carte
        forte, clé logicielle refusée pour une carte forte."""
        if device.status != "approved":
            raise ProofInvalid(f"appareil non approuvé (statut={device.status!r})")
        _require_deciding_device(device)
        if proof.webauthn_signature:
            if not origin:
                raise ProofInvalid("vérification WebAuthn non configurée côté serveur (origine attendue absente)")
            expected_challenge = hashlib.sha256(f"{proof.challenge}.{decision}".encode("utf-8")).digest()
            try:
                sign_count = verify_webauthn_assertion(
                    device.public_key_spki, proof.webauthn_client_data_json or "",
                    proof.webauthn_authenticator_data or "", proof.webauthn_signature,
                    expected_challenge=expected_challenge, expected_origin=origin,
                    require_uv=approval.strength == "strong", expected_rp_id=rp_id or _rp_id_of(origin))
            except (WebAuthnError, SignatureError) as e:
                raise ProofInvalid(str(e)) from e
            self._check_sign_count(device, sign_count)
            return "webauthn"
        if not proof.signature:
            raise ProofInvalid("aucune preuve exploitable (signature d'appareil, WebAuthn, ou TOTP)")
        message = f"{proof.challenge}.{decision}".encode("utf-8")
        try:
            verify_p1363_signature(device.public_key_spki, message, proof.signature)
        except SignatureError as e:
            raise ProofInvalid(str(e)) from e
        via = "signature"
        if proof.telegram_init_data:
            if not self.telegram_bot_token:
                raise ProofInvalid("validation Telegram non configurée côté serveur")
            try:
                info = verify_telegram_init_data(proof.telegram_init_data, self.telegram_bot_token,
                                                 self.telegram_max_age_s)
            except TelegramInitDataError as e:
                raise ProofInvalid(str(e)) from e
            tg_user_id = str((info.get("user") or {}).get("id", ""))
            if not device.telegram_user_id or tg_user_id != device.telegram_user_id:
                raise ProofInvalid("initData Telegram ne correspond pas à l'appareil")
            via = "signature+telegram"
        if approval.strength == "strong" and via != "signature+telegram":
            # Une clé logicielle (CLI : trousseau ou fichier 0600) n'est PAS libérée par biométrie : elle ne
            # suffit qu'au niveau standard. strong = Mini App (clé libérée par BiometricManager, initData
            # vérifié), passkey avec UV, ou plus tard app native attestée (docs/APPROVALS.md §1).
            raise StrongDeviceRequired("niveau « strong » : signature d'une clé logicielle refusée — approuver "
                                       "depuis la Mini App Telegram, une passkey ou l'app native")
        return via

    # ─────────────────────── appareils (docs/CLIENT-API.md) ───────────────────────

    def enroll_device(self, user: str, name: str, public_key_spki: str,
                      telegram_user_id: str | None = None) -> Device:
        device = Device(id=str(uuid.uuid4()), code=uuid.uuid4().hex[:6], user=user.strip().lower(), name=name,
                        public_key_spki=public_key_spki, status="pending", created_at=self.clock(),
                        telegram_user_id=telegram_user_id)
        self._store_device(device)
        return device

    def has_device(self, device_id: str) -> bool:
        """L'appareil existe (sans filtre de locataire : l'existence seule, jamais son contenu)."""
        return self._load_device(device_id) is not None

    def device_kind(self, device_id: str) -> str:
        """Nature de l'appareil d'une session (`person` | `headless` | `background`) ; inconnu ou invalide : `person`
        (le bon sens de l'erreur : jamais une personne limitée par méprise)."""
        device = self._load_device(device_id)
        kind = getattr(device, "kind", "person") if device is not None else "person"
        return kind if kind in DEVICE_KINDS else "person"

    def get_device(self, device_id: str) -> Device | None:
        device = self._load_device(device_id)
        return device if device is not None and self.device_visible(device) else None

    def list_devices(self, user: str | None = None) -> list[Device]:
        return [d for d in self._list_devices(user) if self.device_visible(d)]

    def delete_device(self, device_id: str) -> None:
        self._delete_device(device_id)

    def confirm_device_totp(self, device_id: str, totp: str, totp_user: str) -> Device:
        device = self._load_device(device_id)
        if device is None:
            raise DeviceNotFound(device_id)
        user = totp_user.strip().lower()
        secret_info = self._load_totp(user)
        if secret_info is None:
            raise ProofInvalid(f"aucun secret TOTP enrôlé pour {user!r}")
        secret_b32, last_step = secret_info
        step = totp_matching_step(secret_b32, totp)
        if step is None:
            raise ProofInvalid("code TOTP invalide")
        if last_step is not None and step <= last_step:
            raise ProofInvalid("code TOTP déjà utilisé")
        self._set_totp_last_step(user, step)
        if not self.is_authorized(user):
            raise ProofInvalid(f"utilisateur non autorisé à confirmer un appareil : {user!r}")
        if device.user != user:
            # Enrôlement web (docs/APPROVALS.md §3.1bis) : l'appareil DÉCLARE son utilisateur ; seul le TOTP de CET
            # utilisateur le confirme (sinon le TOTP d'un opérateur confirmerait l'appareil d'un autre).
            raise ProofInvalid("le TOTP doit être celui du propriétaire de l'appareil")
        device.status, device.approved_at, device.approved_via = "approved", self.clock(), "totp"
        self._store_device(device)
        return device

    def confirm_device_cli(self, code: str, kind: str | None = None) -> Device:
        """`python -m nokker devices approve <code> [--kind headless]` (nokker/cli.py) — confirmation locale sur l'hôte,
        pas d'identité réseau à vérifier (celui qui a un shell root EST déjà un opérateur de confiance). `kind` : nature de
        l'appareil, liste fermée (`DEVICE_KINDS`) ; absent = `person`."""
        device = self._load_device_by_code(code)
        if device is None:
            raise DeviceNotFound(f"aucun appareil en attente avec le code {code!r}")
        if kind is not None:
            if kind not in DEVICE_KINDS:
                raise ValueError(f"nature d'appareil inconnue : {kind!r} ({' | '.join(DEVICE_KINDS)})")
            device.kind = kind
        device.status, device.approved_at, device.approved_via = "approved", self.clock(), "cli"
        self._store_device(device)
        return device

    def confirm_device_by_invitation(self, device_id: str, invitation_id: str | int) -> Device:
        """Confirme l'appareil enrôlé dans le parcours d'invitation (nokker/onboarding). L'APPELANT a déjà vérifié et
        consommé le jeton (une invitation = un appareil) ; ici on ne confirme qu'un appareil encore en attente, et la
        trace de l'invitation reste dans `approved_via` (« invitation:<id> »)."""
        device = self._load_device(device_id)
        if device is None:
            raise DeviceNotFound(device_id)
        if device.status != "pending":
            raise ProofInvalid(f"appareil {device_id!r} déjà {device.status} : une invitation ne confirme qu'un appareil en attente")
        device.status, device.approved_at, device.approved_via = "approved", self.clock(), f"invitation:{invitation_id}"
        self._store_device(device)
        return device

    def confirm_device_by_telegram(self, device_id: str, telegram_user_id: str) -> Device:
        """Confirme l'appareil que la Mini App vient d'enrôler, quand l'initData (vérifié par le jeton du bot) est celui
        du compte Telegram RELIÉ à ce compte Nokker (décision produit du 26.10 : Telegram est l'ancre de confiance des
        cartes signées au téléphone). La clé reste libérée par la biométrie ; l'appareil décide (pas LOGIN_ONLY_VIA)."""
        device = self._load_device(device_id)
        if device is None:
            raise DeviceNotFound(device_id)
        if device.status != "pending":
            raise ProofInvalid(f"appareil {device_id!r} déjà {device.status}")
        if not telegram_user_id or device.telegram_user_id != telegram_user_id:
            raise ProofInvalid("appareil sans lien Telegram correspondant")
        device.status, device.approved_at = "approved", self.clock()
        device.approved_via = f"telegram:{telegram_user_id}"
        self._store_device(device)
        return device

    # ─────────────── appareil fort ajouté par co-signature (docs/APPROVALS.md §3.1ter, chemin A) ───────────────

    def log_device_event(self, event: str, user: str, device_id: str, *, ip: str | None = None, detail: str = "") -> None:
        """Journal du compte pour les appareils : essais refusés compris, avec l'IP (jamais le secret ni la signature)."""
        try:
            self._append_device_event({"event": event, "user": user, "device_id": device_id, "ip": ip or "",
                                       "detail": detail[:200], "at": self.clock()})
        except Exception:  # noqa: BLE001 — le journal ne casse jamais une preuve
            logger.warning("journal des appareils : écriture en échec", exc_info=True)

    def device_events(self, user: str, limit: int = 100) -> list[dict[str, Any]]:
        return self._device_events(user, limit)

    @staticmethod
    def _spki_sha(device: Device) -> str:
        return hashlib.sha256(device.public_key_spki.encode("utf-8")).hexdigest()

    def _cosign_pair(self, new_device_id: str, approver_device_id: str) -> tuple[Device, Device]:
        new = self._load_device(new_device_id)
        approver = self._load_device(approver_device_id)
        if new is None:
            raise DeviceNotFound(new_device_id)
        if approver is None:
            raise DeviceNotFound(approver_device_id)
        if new.status != "pending":
            raise ProofInvalid(f"appareil {new_device_id!r} déjà {new.status} : la co-signature ne confirme qu'un appareil en attente")
        if approver.user != new.user:
            raise ProofInvalid("l'appareil qui co-signe doit être du même compte")
        if not is_deciding_device(approver):
            raise StrongDeviceRequired("strong_device_required")
        self._require_live_account(approver)
        return new, approver

    def cosign_challenge(self, new_device_id: str, approver_device_id: str) -> Challenge:
        """Défi de co-signature : lié à l'empreinte de la clé publique du NOUVEL appareil (`args_sha256`), 120 s, nonce à usage
        unique. L'appareil fort le signe (WebAuthn UV) : une session volée ne peut pas faire signer une autre clé."""
        new, _approver = self._cosign_pair(new_device_id, approver_device_id)
        nonce = new_nonce()
        exp = self.clock() + self.challenge_ttl_s
        scope = f"cosign:{new.id}"
        self._reserve_nonce(nonce, scope, exp)
        return Challenge(approval_id=scope, args_sha256=self._spki_sha(new), nonce=nonce, exp=exp,
                         aud="nokker-device-cosign")

    def cosign(self, new_device_id: str, approver_device_id: str, challenge: str, webauthn: dict[str, str],
               *, ip: str | None = None) -> Device:
        """Confirme `new_device_id` (en attente) par la signature WebAuthn UV de `approver_device_id` (fort, même compte)."""
        user = ""
        try:
            new, approver = self._cosign_pair(new_device_id, approver_device_id)
            user = new.user
            try:
                obj = json.loads(challenge)
            except json.JSONDecodeError as e:
                raise ProofInvalid(f"défi illisible : {e}") from e
            scope = f"cosign:{new.id}"
            if obj.get("approval_id") != scope or obj.get("aud") != "nokker-device-cosign" \
                    or obj.get("args_sha256") != self._spki_sha(new):
                raise ProofInvalid("défi de co-signature invalide pour cet appareil (clé ou appareil différent)")
            nonce = obj.get("nonce")
            if not nonce or not self._consume_nonce(nonce, scope):
                raise ProofInvalid("nonce de co-signature invalide, expiré, ou déjà utilisé")
            if not self.webauthn_origin:
                raise ProofInvalid("vérification WebAuthn non configurée côté serveur (origine attendue absente)")
            expected = hashlib.sha256(f"{challenge}.cosign".encode("utf-8")).digest()
            try:
                count = verify_webauthn_assertion(
                    approver.public_key_spki, (webauthn or {}).get("client_data_json", ""),
                    (webauthn or {}).get("authenticator_data", ""), (webauthn or {}).get("signature", ""),
                    expected_challenge=expected, expected_origin=self.webauthn_origin, require_uv=True,
                    expected_rp_id=_rp_id_of(self.webauthn_origin))
            except WebAuthnError as e:
                raise ProofInvalid(str(e)) from e
            self._check_sign_count(approver, count)
        except (ProofInvalid, DeviceNotFound) as e:
            self.log_device_event("cosign_refused", user, new_device_id, ip=ip, detail=type(e).__name__ + ": " + str(e))
            raise
        new.status, new.approved_at, new.approved_via = "approved", self.clock(), f"device:{approver.id}"
        self._store_device(new)
        self.log_device_event("cosigned", new.user, new.id, ip=ip, detail=f"approver={approver.id}")
        self._notice("cosigned", new.user, {"device_name": new.name, "code": new.code, "approver_device_name": approver.name,
                                             "ip": ip or ""})
        return new

    # ─────────────── récupération différée (docs/APPROVALS.md §3.1ter, chemin B) ───────────────

    RECOVERY_DELAY_S = 24 * 3600.0
    RECOVERY_MAX_PER_30D = 3

    def _notice(self, kind: str, user: str, info: dict[str, Any]) -> None:
        if self.device_notice is None:
            return
        try:
            self.device_notice(kind, user, info)
        except Exception:  # noqa: BLE001 — une notification en panne ne casse jamais la récupération (journal, autres canaux)
            logger.warning("notification d'appareil %s en échec", kind, exc_info=True)

    def has_biometric_device(self, user: str) -> bool:
        """Le compte a-t-il un appareil qui peut signer une carte FORTE (passkey, Mini App Face ID) ? Voir `is_biometric_candidate`."""
        return any(is_biometric_candidate(d, self._load_sign_count(d.id) is not None) for d in self._list_devices(user))

    def has_deciding_device(self, user: str) -> bool:
        return any(is_deciding_device(d) for d in self._list_devices(user))

    def recovery_open(self, device_id: str, user: str, *, ip: str | None = None) -> tuple[dict[str, Any], str]:
        """Ouvre la récupération de `device_id` (en attente, du compte `user`) : décide après 24 h incompressibles si personne
        n'annule. L'APPELANT a déjà vérifié le code e-mail FRAIS de cette opération. Rend `(récupération, jeton d'annulation en
        clair)` ; le jeton ne sert qu'au lien du mail (usage : annuler, jamais ouvrir une session)."""
        user = (user or "").strip().lower()
        try:
            device = self._load_device(device_id)
            if device is None:
                raise RecoveryRefused("not_found", "appareil inconnu")
            if device.user != user:
                raise RecoveryRefused("wrong_account", "cet appareil n'appartient pas à ce compte")
            if device.status != "pending":
                raise RecoveryRefused("device_not_pending", f"appareil déjà {device.status}")
            if self.has_deciding_device(user):
                raise RecoveryRefused("strong_device_exists",
                                      "le compte a déjà un appareil fort : confirme le nouvel appareil depuis celui-là")
            now = self.clock()
            mine = self._recoveries_of(user)
            if any(r["state"] == "pending" for r in mine):
                raise RecoveryRefused("recovery_open", "une récupération est déjà en cours pour ce compte")
            if sum(1 for r in mine if r["created_at"] > now - 30 * 86400) >= self.RECOVERY_MAX_PER_30D:
                raise RecoveryRefused("recovery_limit", f"{self.RECOVERY_MAX_PER_30D} récupérations par 30 jours au plus")
        except RecoveryRefused as e:
            self.log_device_event("recovery_refused", user, device_id, ip=ip, detail=e.code)
            raise
        token = secrets.token_urlsafe(24)
        rec = {"id": "rc_" + secrets.token_hex(8), "device_id": device_id, "user": user, "created_at": now,
               "effective_at": now + self.RECOVERY_DELAY_S, "state": "pending", "ip": ip or "",
               "cancel_sha256": hashlib.sha256(token.encode("utf-8")).hexdigest()}
        self._store_recovery(rec)
        self.log_device_event("recovery_opened", user, device_id, ip=ip, detail=rec["id"])
        self._notice("recovery_opened", user, {"recovery_id": rec["id"], "device_name": device.name, "code": device.code,
                                               "ip": ip or "", "effective_at": rec["effective_at"], "cancel_token": token})
        return dict(rec), token

    def recovery_cancel(self, recovery_id: str, *, user: str | None = None, token: str | None = None,
                        ip: str | None = None) -> dict[str, Any]:
        """Annule une récupération en cours : depuis une session du compte (`user`) OU par le jeton à usage unique du mail
        (`token`). N'ouvre AUCUNE session et ne confirme rien : elle annule, c'est tout."""
        rec = self._load_recovery(recovery_id)
        ok = False
        if rec is not None and rec["state"] == "pending":
            if user is not None and user.strip().lower() == rec["user"]:
                ok = True
            elif token and hmac.compare_digest(hashlib.sha256(token.encode("utf-8")).hexdigest(), rec["cancel_sha256"]):
                ok = True
        if not ok:
            self.log_device_event("recovery_cancel_refused", (rec or {}).get("user", user or ""), (rec or {}).get("device_id", ""),
                                  ip=ip, detail=recovery_id)
            raise RecoveryRefused("not_found", "récupération inconnue, déjà terminée, ou jeton invalide")
        rec["state"] = "cancelled"
        self._store_recovery(rec)
        self.log_device_event("recovery_cancelled", rec["user"], rec["device_id"], ip=ip, detail=recovery_id)
        self._notice("recovery_cancelled", rec["user"], {"recovery_id": recovery_id})
        return dict(rec)

    def recovery_sweep(self, user: str | None = None) -> list[dict[str, Any]]:
        """Termine les récupérations échues : l'appareil devient fort (`approved_via = "recovery:<id>"`). Appelé par un balayage
        périodique et au premier usage ; une récupération annulée entre-temps n'est jamais appliquée."""
        done: list[dict[str, Any]] = []
        for rec in self._recoveries_due(self.clock()):
            if user is not None and rec["user"] != user.strip().lower():
                continue
            with self._decision_lock:  # un seul balayeur applique : l'état est relu sous verrou
                cur = self._load_recovery(rec["id"])
                if cur is None or cur["state"] != "pending" or cur["effective_at"] > self.clock():
                    continue
                cur["state"] = "done"
                self._store_recovery(cur)
            device = self._load_device(cur["device_id"])
            if device is not None and device.status == "pending":
                device.status, device.approved_at, device.approved_via = "approved", self.clock(), f"recovery:{cur['id']}"
                self._store_device(device)
                self.log_device_event("recovery_done", cur["user"], device.id, ip=cur.get("ip"), detail=cur["id"])
                self._notice("recovery_done", cur["user"], {"recovery_id": cur["id"], "device_name": device.name})
                done.append(dict(cur))
        return done

    def recoveries(self, user: str) -> list[dict[str, Any]]:
        self.recovery_sweep(user)
        return [{k: v for k, v in r.items() if k != "cancel_sha256"} for r in self._recoveries_of(user.strip().lower())]

    def confirm_device_by_email_code(self, device_id: str) -> Device:
        """Confirme un appareil après un code e-mail valide (nokker/onboarding/emailcode.py, qui a vérifié et brûlé le
        code). L'appareil sert à se connecter, jamais à décider : `approved_via` commence par « email-code »."""
        device = self._load_device(device_id)
        if device is None:
            raise DeviceNotFound(device_id)
        if device.status != "pending":
            raise ProofInvalid(f"appareil {device_id!r} déjà {device.status}")
        device.status, device.approved_at, device.approved_via = "approved", self.clock(), "email-code"
        self._store_device(device)
        return device

    def confirm_device_by_sso(self, device_id: str, connection_id: str) -> Device:
        """Confirme un appareil après une connexion OIDC vérifiée (nokker/sso/service.py : `state` consommé, ID token
        vérifié, clé de cet appareil prouvée). Connexion seulement : `approved_via` = « sso:<connexion> », jamais une
        décision ; `approved_at` = l'heure de la connexion SSO (« SSO obligatoire » mesure son âge)."""
        device = self._load_device(device_id)
        if device is None:
            raise DeviceNotFound(device_id)
        if device.status != "pending":
            raise ProofInvalid(f"appareil {device_id!r} déjà {device.status}")
        device.status, device.approved_at, device.approved_via = "approved", self.clock(), f"sso:{connection_id}"
        self._store_device(device)
        return device

    # ─────────────────────── TOTP (provisionnement) ───────────────────────

    def enroll_totp_secret(self, user: str, secret_b32: str) -> None:
        """Pose le secret TOTP d'un utilisateur. Hors API (docs/CLIENT-API.md n'expose aucune route pour
        ça) — provisionné par un outil d'exploitation direct sur le backend (le gestionnaire de mots de
        passe distribue le secret au vrai utilisateur séparément). Jamais relu par `decide()`/l'API : seul le CODE est
        vérifié, jamais le secret lui-même renvoyé."""
        self._store_totp_secret(user.strip().lower(), secret_b32)

    # ─────────────────────── sessions (docs/CLIENT-API.md §Authentification) ───────────────────────

    def _require_live_account(self, device: Device) -> None:
        """Appareil d'un testeur (`us_…`, confirmé par invitation) : son compte doit exister et être actif dans
        `Tenancy`. Un compte inconnu ou suspendu n'ouvre plus de session. Les appareils internes ne changent pas."""
        if device.user.startswith("us_") and self.user_tenant(device.user) is None:
            raise ProofInvalid(f"compte inconnu ou inactif : {device.user!r}")

    def login_challenge(self, device_id: str) -> Challenge:
        device = self._load_device(device_id)
        if device is None:
            raise DeviceNotFound(device_id)
        if device.status != "approved":
            raise DeviceNotApproved(f"appareil non approuvé (statut={device.status!r})", status=device.status)
        self._require_live_account(device)
        now = self.clock()
        nonce = new_nonce()
        exp = now + self.challenge_ttl_s
        scope = f"login:{device_id}"
        self._reserve_nonce(nonce, scope, exp)
        return Challenge(approval_id=scope, args_sha256="", nonce=nonce, exp=exp, aud="nokker-login")

    def create_session(self, device_id: str, challenge: str, signature: str | None = None, *,
                       webauthn: dict[str, str] | None = None) -> Session:
        """`signature` : chemin brut (CLI, Mini App — signe `challenge + ".login"`, IEEE P1363).
        `webauthn` : chemin web/passkey (ADR `nokker-apps/docs/adr/0001-*.md`) —
        `{"client_data_json", "authenticator_data", "signature"}` (signature DER) ; PAS de suffixe
        `.decision` pour une connexion, le challenge WebAuthn est `sha256(challenge)` tel quel."""
        device = self._load_device(device_id)
        if device is None:
            raise DeviceNotFound(device_id)
        if device.status != "approved":
            raise DeviceNotApproved(f"appareil non approuvé (statut={device.status!r})", status=device.status)
        self._require_live_account(device)
        try:
            challenge_obj = json.loads(challenge)
        except json.JSONDecodeError as e:
            raise ProofInvalid(f"défi illisible : {e}") from e
        scope = f"login:{device_id}"
        if challenge_obj.get("approval_id") != scope or challenge_obj.get("aud") != "nokker-login":
            raise ProofInvalid("défi de connexion invalide pour cet appareil")
        nonce = challenge_obj.get("nonce")
        if not nonce or not self._consume_nonce(nonce, scope):
            raise ProofInvalid("nonce de connexion invalide, expiré, ou déjà utilisé")

        if webauthn is not None:
            if not self.webauthn_origin:
                raise ProofInvalid("vérification WebAuthn non configurée côté serveur (origine attendue absente)")
            expected_challenge = hashlib.sha256(challenge.encode("utf-8")).digest()
            try:
                sign_count = verify_webauthn_assertion(
                    device.public_key_spki, webauthn.get("client_data_json", ""),
                    webauthn.get("authenticator_data", ""), webauthn.get("signature", ""),
                    expected_challenge=expected_challenge, expected_origin=self.webauthn_origin, require_uv=False,
                    expected_rp_id=_rp_id_of(self.webauthn_origin))
            except WebAuthnError as e:
                raise ProofInvalid(str(e)) from e
            self._check_sign_count(device, sign_count)
        elif signature:
            message = f"{challenge}.login".encode("utf-8")
            try:
                verify_p1363_signature(device.public_key_spki, message, signature)
            except SignatureError as e:
                raise ProofInvalid(str(e)) from e
        else:
            raise ProofInvalid("aucune preuve de connexion (ni signature, ni webauthn)")

        now = self.clock()
        session = Session(token=uuid.uuid4().hex + uuid.uuid4().hex, user=device.user, device_id=device.id,
                          created_at=now, expires_at=now + self.session_ttl_s)
        self._store_session(session)
        return session

    def _device_gone(self, session: Session) -> bool:
        """L'appareil de la session n'existe plus, ou son statut est `revoked` : la session ne vaut plus rien (une session ne survit jamais
        à son appareil). Lit la table des appareils, hors RLS comme `_load_session`."""
        device = self._load_device(session.device_id)
        return device is None or device.status == "revoked"

    def verify_session(self, token: str) -> Session | None:
        session = self._load_session(token)
        if session is None or self.clock() > session.expires_at:
            return None
        if self._device_gone(session):  # révocation : invalide aussi les sessions DÉJÀ orphelines, sans écriture en base
            return None
        return session

    def revoked_among(self, tokens: Iterable[str]) -> set[str]:
        """Parmi ces jetons de session, ceux dont la session est absente OU l'appareil absent / révoqué : réponse CERTAINE. Une base qui
        ne répond pas LÈVE (l'appelant garde alors ce qu'il a : jamais « révoqué » par défaut). Une requête pour tous (surchargé en Postgres)."""
        return {t for t in set(tokens) if self.session_revoked(t)}

    def session_revoked(self, token: str) -> bool:
        """Pour un flux déjà ouvert : la session a été supprimée, ou son appareil supprimé / révoqué. L'EXPIRATION n'en fait pas partie
        (un flux ouvert n'est pas coupé par l'horloge, comme avant) : seule la révocation le coupe."""
        session = self._load_session(token)
        return session is None or self._device_gone(session)


__all__ = ["BaseApprovals", "CHALLENGE_TTL_S", "DEFAULT_TTL_S", "SESSION_TTL_S"]
