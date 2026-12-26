"""Quotas des testeurs (docs/TENANCY.md §5) : par compte (`Turn.sender`), des tours sur deux fenêtres, et des appels
Deep. Le locataire interne n'a aucun quota.

Offre Solo (décision produit du 22.10.2026) : 40 tours par jour et 200 par semaine. Le jour repart à 12:00 UTC, la
semaine le lundi à 06:00 UTC. Les deux fenêtres ne s'alignent pas : chacune a son compteur (`turns` sur la date du
début du jour, `week_turns` sur la date du lundi), jamais une somme de jours.

- Mode `soft` (la bêta : « on compte, on prévient, on ne coupe pas ») : 40/200 ne coupent rien ; le tour qui dépasse
  l'un des deux reçoit UNE fois un avertissement en fin de réponse (`notice`). Seul `hard_turns_per_day` (150, garde
  contre l'emballement de coût) refuse le tour.
- Mode `hard` (offre payante) : le tour au-delà du jour ou de la semaine est refusé.
- Refus : vérifié AVANT le tour (`core/loop.py::Kernel.run_turn`, juste après le contrôle d'entrée), réponse
  `reply(verdict)` sans appel modèle ni rappel, tour gardé dans l'historique, verdict `limits:…` journalisé.
- Deep : `LimitedPolicy` enveloppe la politique ; un appel Deep au-delà du plafond reste sur Ship (motif au ledger).

Compteurs : `tenant_usage` (migrations 007 et 011, RLS) si un DSN est configuré, en mémoire sinon. L'incrément est
atomique et borné (`take`) : deux tours simultanés ne dépassent jamais un plafond qui coupe.
"""
from __future__ import annotations

import contextvars
import dataclasses
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from nokker.approvals.rule_labels import _l
from nokker.core.person_texts import pick
from nokker.core.ports import Policy, RouteDecision, RouteState
from nokker.core.turn import Decision, Gate, Tier, Verdict
from nokker.tenancy.context import INTERNAL_TENANT, current_tenant, tenant_scope
from nokker.tenancy.quota_texts import NON_PERSON_SHARE, NOTICE_USAGE
from nokker.tenancy.usage_stats import WARN_RATIO

logger = logging.getLogger(__name__)
ZURICH = ZoneInfo("Europe/Zurich")
DAY_RESET_UTC_HOUR = 12
WEEK_RESET_UTC_HOUR = 6  # le lundi
DEFAULT_LIMITS: dict[str, Any] = {"mode": "soft", "turns_per_day": 40, "turns_per_week": 200,
                                  "hard_turns_per_day": 150, "deep_per_day": 20}
KINDS = ("turns", "deep", "week_turns", "speech_chars", "byok_turns")  # speech_chars : caractères lus à voix haute (web)
# byok_turns : tours servis par le point d'accès du client (BYOK cloud, migration 066), hors du quota du Router.
UNBOUNDED = 2**31 - 1

LIMIT_REPLY_DAY = (
    "Limite du jour atteinte : {n} messages par jour et par compte. Le compteur repart à {at} (heure suisse) ; ta "
    "conversation est gardée, tu pourras la reprendre là où elle s'est arrêtée.\n\n"
    "Daily limit reached: {n} messages per day and per account. The counter resets at {at} (Swiss time); your "
    "conversation is kept and you can pick it up where you left off.")
LIMIT_REPLY_WEEK = (
    "Limite de la semaine atteinte : {n} messages par semaine et par compte. Le compteur repart lundi à {at} (heure "
    "suisse) ; ta conversation est gardée.\n\n"
    "Weekly limit reached: {n} messages per week and per account. The counter resets on Monday at {at} (Swiss time); "
    "your conversation is kept.")
NOTICE_DAY = (
    "— Tu viens de dépasser les {n} messages du jour prévus par l'offre Solo. Pendant la bêta, rien n'est coupé : on "
    "compte pour régler l'offre. Le compteur repart à {at} (heure suisse).\n"
    "— You just passed the {n} daily messages of the Solo plan. During the beta nothing is cut: we count to tune the "
    "plan. The counter resets at {at} (Swiss time).")
NOTICE_WEEK = (
    "— Tu viens de dépasser les {n} messages de la semaine prévus par l'offre Solo. Pendant la bêta, rien n'est "
    "coupé : on compte pour régler l'offre. Le compteur repart lundi à {at} (heure suisse).\n"
    "— You just passed the {n} weekly messages of the Solo plan. During the beta nothing is cut: we count to tune "
    "the plan. The counter resets on Monday at {at} (Swiss time).")

# Les mêmes quatre textes en fr/en/de/it, vus de la PERSONNE. fr : le texte d'origine ci-dessus, mot pour mot (français
# puis anglais, empreintes testées) ; en/de/it : la seule langue de la personne, avec les mêmes trous ({n}, {at}). La
# langue est celle du tour (`rule_labels.current_lang`, posée par `Kernel.run_turn`), ou `lang` passé explicitement.
_LIMIT_DAY_EN = ("Daily limit reached: {n} messages per day and per account. The counter resets at {at} (Swiss time); "
                 "your conversation is kept and you can pick it up where you left off.")
_LIMIT_WEEK_EN = ("Weekly limit reached: {n} messages per week and per account. The counter resets on Monday at {at} "
                  "(Swiss time); your conversation is kept.")
_NOTICE_DAY_EN = ("— You just passed the {n} daily messages of the Solo plan. During the beta nothing is cut: we count "
                  "to tune the plan. The counter resets at {at} (Swiss time).")
_NOTICE_WEEK_EN = ("— You just passed the {n} weekly messages of the Solo plan. During the beta nothing is cut: we "
                   "count to tune the plan. The counter resets on Monday at {at} (Swiss time).")
LIMIT_REPLY_TEXTS: dict[str, dict[str, str]] = {
    "day": _l(LIMIT_REPLY_DAY, _LIMIT_DAY_EN,
              "Tageslimit erreicht: {n} Nachrichten pro Tag und Konto. Der Zähler startet um {at} (Schweizer Zeit) neu; "
              "dein Gespräch bleibt erhalten, du kannst es dort fortsetzen, wo es aufgehört hat.",
              "Limite giornaliero raggiunto: {n} messaggi al giorno per account. Il contatore riparte alle {at} (ora "
              "svizzera); la tua conversazione è conservata e potrai riprenderla da dove si era fermata."),
    "week": _l(LIMIT_REPLY_WEEK, _LIMIT_WEEK_EN,
               "Wochenlimit erreicht: {n} Nachrichten pro Woche und Konto. Der Zähler startet am Montag um {at} "
               "(Schweizer Zeit) neu; dein Gespräch bleibt erhalten.",
               "Limite settimanale raggiunto: {n} messaggi a settimana per account. Il contatore riparte lunedì alle "
               "{at} (ora svizzera); la tua conversazione è conservata."),
}
NOTICE_TEXTS: dict[str, dict[str, str]] = {
    "day": _l(NOTICE_DAY, _NOTICE_DAY_EN,
              "— Du hast soeben die {n} Nachrichten pro Tag überschritten, die der Solo-Tarif vorsieht. Während der "
              "Beta wird nichts gesperrt: Wir zählen, um den Tarif richtig einzustellen. Der Zähler startet um {at} "
              "(Schweizer Zeit) neu.",
              "— Hai appena superato i {n} messaggi al giorno previsti dal piano Solo. Durante la beta non viene "
              "interrotto nulla: contiamo per tarare il piano. Il contatore riparte alle {at} (ora svizzera)."),
    "week": _l(NOTICE_WEEK, _NOTICE_WEEK_EN,
               "— Du hast soeben die {n} Nachrichten pro Woche überschritten, die der Solo-Tarif vorsieht. Während der "
               "Beta wird nichts gesperrt: Wir zählen, um den Tarif richtig einzustellen. Der Zähler startet am Montag "
               "um {at} (Schweizer Zeit) neu.",
               "— Hai appena superato i {n} messaggi a settimana previsti dal piano Solo. Durante la beta non viene "
               "interrotto nulla: contiamo per tarare il piano. Il contatore riparte lunedì alle {at} (ora svizzera)."),
}


def day_window(now: datetime) -> tuple[datetime, datetime]:
    """[début, fin) du jour de quota contenant `now` : de 12:00 UTC à 12:00 UTC."""
    t = now.astimezone(UTC)
    start = t.replace(hour=DAY_RESET_UTC_HOUR, minute=0, second=0, microsecond=0)
    if t < start:
        start -= timedelta(days=1)
    return start, start + timedelta(days=1)


def week_window(now: datetime) -> tuple[datetime, datetime]:
    """[début, fin) de la semaine de quota contenant `now` : du lundi 06:00 UTC au lundi suivant 06:00 UTC."""
    t = now.astimezone(UTC)
    start = (t - timedelta(days=t.weekday())).replace(hour=WEEK_RESET_UTC_HOUR, minute=0, second=0, microsecond=0)
    if t < start:
        start -= timedelta(days=7)
    return start, start + timedelta(days=7)


def _swiss_hour(at: datetime) -> str:
    return at.astimezone(ZURICH).strftime("%H:%M")


class UsageCounter(Protocol):
    def take(self, tenant_id: str, account: str, day: date, kind: str, cap: int) -> bool:
        """Compte une unité de `kind` si le compteur de `day` est sous `cap` ; False (rien compté) sinon."""
        ...

    def give_back(self, tenant_id: str, account: str, day: date, kind: str) -> None:
        """Rend une unité prise par `take` (tour refusé par une autre fenêtre)."""
        ...

    def read(self, tenant_id: str, account: str, day: date, kind: str) -> int: ...


class MemoryUsage:
    """Compteurs en mémoire (dev, tests, noyau sans Postgres) : remis à zéro au redémarrage."""

    def __init__(self) -> None:
        self._counts: dict[tuple[str, str, date, str], int] = {}
        self._lock = threading.Lock()

    def take(self, tenant_id: str, account: str, day: date, kind: str, cap: int) -> bool:
        key = (tenant_id, account, day, kind)
        with self._lock:
            n = self._counts.get(key, 0)
            if n >= cap:
                return False
            self._counts[key] = n + 1
            return True

    def give_back(self, tenant_id: str, account: str, day: date, kind: str) -> None:
        key = (tenant_id, account, day, kind)
        with self._lock:
            self._counts[key] = max(0, self._counts.get(key, 0) - 1)

    def read(self, tenant_id: str, account: str, day: date, kind: str) -> int:
        with self._lock:
            return self._counts.get((tenant_id, account, day, kind), 0)

    def add(self, tenant_id: str, account: str, day: date, kind: str, n: int) -> int:
        """Compteur sans plafond (ex. caractères lus à voix haute) : ajoute `n`, rend le total du jour."""
        key = (tenant_id, account, day, kind)
        with self._lock:
            self._counts[key] = self._counts.get(key, 0) + max(0, int(n))
            return self._counts[key]


class PgUsage:
    """Table `tenant_usage` (migrations 007, 011). Une connexion par opération, `app.tenant_id` posé avant toute
    requête : la RLS forcée filtre la table sur le locataire courant, et la ligne porte explicitement ce locataire."""

    def __init__(self, dsn: str) -> None:
        self.dsn = dsn

    @staticmethod
    def _kind(kind: str) -> str:
        if kind not in KINDS:
            raise ValueError(f"compteur inconnu : {kind!r}")
        return kind  # colonne tirée de KINDS (liste fermée), jamais d'une entrée

    def _conn(self, tenant_id: str):
        from nokker.store.conn import connect

        # Le locataire est un ARGUMENT (le compteur est appelé aussi hors d'un tenant_scope, ex. cloud/http.py avec le
        # locataire de la machine) : on le fixe le temps d'ouvrir la connexion, puis connect() pose app.tenant_id.
        with tenant_scope(tenant_id):
            return connect(self.dsn, autocommit=True)

    def take(self, tenant_id: str, account: str, day: date, kind: str, cap: int) -> bool:
        k = self._kind(kind)
        if cap <= 0:
            return False
        sql = (f"INSERT INTO tenant_usage AS u (tenant_id, account, day, {k}) VALUES (%s, %s, %s, 1) "
               f"ON CONFLICT (tenant_id, account, day) DO UPDATE SET {k} = u.{k} + 1 WHERE u.{k} < %s "
               f"RETURNING u.{k}")
        with self._conn(tenant_id) as conn:
            row = conn.execute(sql, (tenant_id, account, day, cap)).fetchone()
        return row is not None

    def give_back(self, tenant_id: str, account: str, day: date, kind: str) -> None:
        k = self._kind(kind)
        with self._conn(tenant_id) as conn:
            conn.execute(f"UPDATE tenant_usage SET {k} = GREATEST({k} - 1, 0) "
                         "WHERE tenant_id = %s AND account = %s AND day = %s", (tenant_id, account, day))

    def add(self, tenant_id: str, account: str, day: date, kind: str, n: int) -> int:
        k = self._kind(kind)
        sql = (f"INSERT INTO tenant_usage AS u (tenant_id, account, day, {k}) VALUES (%s, %s, %s, %s) "
               f"ON CONFLICT (tenant_id, account, day) DO UPDATE SET {k} = u.{k} + EXCLUDED.{k} RETURNING u.{k}")
        with self._conn(tenant_id) as conn:
            row = conn.execute(sql, (tenant_id, account, day, max(0, int(n)))).fetchone()
        return int(row[0]) if row else 0

    def read(self, tenant_id: str, account: str, day: date, kind: str) -> int:
        k = self._kind(kind)
        with self._conn(tenant_id) as conn:
            row = conn.execute(f"SELECT {k} FROM tenant_usage WHERE tenant_id = %s AND account = %s AND day = %s",
                               (tenant_id, account, day)).fetchone()
        return int(row[0]) if row else 0


_ACCOUNT: contextvars.ContextVar[str] = contextvars.ContextVar("tenant_limits_account", default="")
_OVERRIDE_KEYS = ("turns_per_day", "turns_per_week", "hard_turns_per_day", "deep_per_day")


def _validated_overrides(raw: Any) -> dict[str, dict[str, int]]:
    """`tenant_limits.overrides` : {compte: {clé: entier > 0}}, clés connues seulement ; une faute REFUSE le démarrage. Journal : le nombre de
    comptes et les clés, jamais un identifiant en clair."""
    if not raw:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("tenant_limits.overrides : un objet {compte: {plafonds}} est attendu")
    out: dict[str, dict[str, int]] = {}
    for account, caps in raw.items():
        if not isinstance(account, str) or not account or not isinstance(caps, dict) or not caps:
            raise ValueError("tenant_limits.overrides : chaque compte porte un objet de plafonds non vide")
        bad = [k for k in caps if k not in _OVERRIDE_KEYS]
        if bad:
            raise ValueError(f"tenant_limits.overrides : clés inconnues {bad} (permises : {list(_OVERRIDE_KEYS)})")
        if any(isinstance(v, bool) or not isinstance(v, int) or v <= 0 for v in caps.values()):
            raise ValueError("tenant_limits.overrides : chaque plafond est un entier > 0")
        out[account] = {k: int(v) for k, v in caps.items()}
    logger.info("dérogations de plafonds par compte : %d compte(s), clés %s", len(out), sorted({k for c in out.values() for k in c}))
    return out


@dataclass
class TenantLimits:
    counter: UsageCounter
    mode: str = DEFAULT_LIMITS["mode"]
    turns_per_day: int | None = DEFAULT_LIMITS["turns_per_day"]
    turns_per_week: int | None = DEFAULT_LIMITS["turns_per_week"]
    hard_turns_per_day: int | None = DEFAULT_LIMITS["hard_turns_per_day"]
    deep_per_day: int = DEFAULT_LIMITS["deep_per_day"]
    clock: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))
    # Plafonds du palier payé (Billing.caps_for, nokker/billing) : None = pas d'abonnement actif → plafonds de la
    # config. Les clés présentes (turns_per_day, turns_per_week, hard_turns_per_day, deep_per_day) remplacent celles-ci.
    caps_for: Callable[[str], dict[str, int] | None] | None = None
    # Comptes distincts refusés / passés à 80 % par jour (nokker/tenancy/usage_stats.py) : nombres seulement. None = pas de compte.
    stats: Any = None
    # Part du plafond du jour que les tours NON-personne (`headless`, `background`, nokker/tenancy/origin.py) peuvent consommer par
    # compte, entre 0 et 1 ; None = on les COMPTE seulement (ligne `<compte>#np`), on ne les refuse jamais. Les tours d'une personne
    # ne sont jamais refusés par cette part.
    non_person_share: float | None = None
    # Dérogations par COMPTE (`tenant_limits.overrides: {<compte>: {hard_turns_per_day, turns_per_day, turns_per_week, deep_per_day}}`),
    # validées au démarrage ; elles passent APRÈS les plafonds de l'abonnement. Journalisées sans identifiant en clair.
    overrides: dict[str, dict[str, int]] = field(default_factory=dict)

    def _for(self, tid: str) -> TenantLimits:
        """Les plafonds qui s'appliquent à CE locataire (abonnement), puis à CE compte (dérogation) : le compte du tour en cours."""
        eff = self._for_tenant(tid)
        own = self.overrides.get(_ACCOUNT.get(""))
        if not own:
            return eff
        return dataclasses.replace(eff, caps_for=None, overrides={}, **own)

    def _for_tenant(self, tid: str) -> TenantLimits:
        caps = None
        if self.caps_for is not None and tid and tid != INTERNAL_TENANT:
            try:
                caps = self.caps_for(tid)
            except Exception:  # noqa: BLE001 — paiement injoignable : plafonds de la bêta, jamais de blocage
                caps = None
        if not caps:
            return self
        keys = ("turns_per_day", "turns_per_week", "hard_turns_per_day", "deep_per_day")
        return dataclasses.replace(self, caps_for=None, **{k: int(v) for k, v in caps.items() if k in keys})


    @classmethod
    def from_config(cls, limits: dict[str, Any] | None, dsn: str = "") -> TenantLimits:
        cfg = {**DEFAULT_LIMITS, **(limits or {})}
        mode = str(cfg["mode"])
        if mode not in ("soft", "hard"):
            raise ValueError(f"tenant_limits.mode inconnu : {mode!r} (soft | hard)")

        def cap(key: str) -> int | None:
            return None if cfg.get(key) is None else int(cfg[key])

        overrides = _validated_overrides(cfg.get("overrides"))
        share = cfg.get("non_person_share")
        if share is not None and not 0 < float(share) <= 1:
            raise ValueError(f"tenant_limits.non_person_share hors de ]0, 1] : {share!r}")
        return cls(counter=PgUsage(dsn) if dsn else MemoryUsage(), mode=mode, overrides=overrides,
                   non_person_share=None if share is None else float(share), turns_per_day=cap("turns_per_day"),
                   turns_per_week=cap("turns_per_week"), hard_turns_per_day=cap("hard_turns_per_day"),
                   deep_per_day=int(cfg["deep_per_day"]))

    # ── fenêtres ──────────────────────────────────────────────────────────────────────────────────────────────────
    def _keys(self) -> tuple[tuple[datetime, datetime], tuple[datetime, datetime]]:
        now = self.clock()
        return day_window(now), week_window(now)

    def _day_cap(self) -> int | None:
        """Plafond qui COUPE dans la fenêtre du jour."""
        if self.mode == "soft":
            return self.hard_turns_per_day
        caps = [c for c in (self.turns_per_day, self.hard_turns_per_day) if c is not None]
        return min(caps) if caps else None

    def _week_cap(self) -> int | None:
        return self.turns_per_week if self.mode == "hard" else None

    # ── tour ──────────────────────────────────────────────────────────────────────────────────────────────────────
    def check_turn(self, sender: str | None, *, shared: bool = False, byok: bool = False,
                   origin: str = "person") -> Verdict | None:
        _ACCOUNT.set(sender or "")  # le compte du tour : `_for` y applique sa dérogation, jusqu'à la réponse (même contexte)
        verdict = self._check_turn(sender, shared=shared, byok=byok, origin=origin)
        if self.stats is not None and sender and current_tenant() != INTERNAL_TENANT:
            self._count(sender, verdict, shared=shared, byok=byok)
        return verdict

    def _count(self, sender: str, verdict: Verdict | None, *, shared: bool, byok: bool) -> None:
        """Comptes distincts : refusés par la règle du verdict ; passés à 80 % du plafond du jour ou de la semaine. Jamais d'exception."""
        from nokker.tenancy import usage_stats as us

        try:
            eff = self._for(current_tenant())
            (day, _), (week, _) = self._keys()
            if verdict is not None:
                us.note(self.stats, day.date(), us.refused_event(verdict.rule), sender)
                return
            if byok:
                return
            tid = current_tenant()
            day_cap, week_cap = (eff.hard_turns_per_day, None) if shared else (eff._day_cap(), eff._week_cap())
            for window, cap, kind, start in (("day", day_cap, "turns", day), ("week", week_cap, "week_turns", week)):
                if cap and eff.counter.read(tid, sender, start.date(), kind) >= us.WARN_RATIO * cap:
                    us.note(self.stats, day.date(), us.warned_event(window), sender)
        except Exception:  # noqa: BLE001
            logger.warning("compteur d'usage : lecture en échec", exc_info=True)

    def _check_turn(self, sender: str | None, *, shared: bool = False, byok: bool = False,
                    origin: str = "person") -> Verdict | None:
        """None : le tour passe (et il est compté). Sinon le verdict à journaliser ; le tour répond `reply(verdict)`.

        `shared` : le compte est membre d'un foyer (lot X23) ; son quota est celui du foyer (nokker/household/quota.py),
        compté à part. Le tour reste compté ici, et seule la garde de coût `hard_turns_per_day` coupe.

        `byok` : tour servi par le point d'accès du client (BYOK cloud, docs/CLOUD-BYOK.md §5). Rien n'est compté au
        quota du Router (`turns`, `week_turns`) ; le tour est compté à part (`byok_turns`) sous la seule garde de débit
        `hard_turns_per_day` (même plafond journalier que la garde de coût)."""
        eff = self._for(current_tenant())
        if eff is not self:
            return eff._check_turn(sender, shared=shared, byok=byok, origin=origin)
        tid = current_tenant()  # hors scope : NoTenant, jamais un tour sans quota par défaut
        if tid == INTERNAL_TENANT:
            return None
        who = sender or ""
        (day, _), (week, _) = self._keys()
        if byok:
            cap = self.hard_turns_per_day
            if not self.counter.take(tid, who, day.date(), "byok_turns", UNBOUNDED if cap is None else cap):
                return Verdict(gate=Gate.SWITCH, decision=Decision.DENY, layer=0, rule="limits:byok_turns_per_day",
                               reason=f"{cap} tours BYOK par jour atteints pour {sender or '(compte inconnu)'}",
                               subject="reply")
            return None
        day_cap, week_cap = self._day_cap(), self._week_cap()
        if shared:
            day_cap, week_cap = self.hard_turns_per_day, None
        if not self.counter.take(tid, who, day.date(), "turns", UNBOUNDED if day_cap is None else day_cap):
            soft = self.mode == "soft" or shared
            return Verdict(gate=Gate.SWITCH, decision=Decision.DENY, layer=0,
                           rule="limits:hard_turns_per_day" if soft else "limits:turns_per_day",
                           reason=f"{day_cap} tours par jour atteints pour {sender or '(compte inconnu)'}",
                           subject="reply")
        np_key = f"{who}#np"  # tours non-personne du compte, jour courant (ligne à part : jamais mêlée aux tours du compte)
        part_key = f"{who}#{'hl' if origin == 'headless' else 'bg'}"  # répartition par origine (notice 80 %), jour ET semaine
        if origin in ("headless", "background"):
            share_cap = int(self.non_person_share * day_cap) if self.non_person_share is not None and day_cap is not None else None
            if not self.counter.take(tid, np_key, day.date(), "turns", UNBOUNDED if share_cap is None else share_cap):
                self.counter.give_back(tid, who, day.date(), "turns")
                return Verdict(gate=Gate.SWITCH, decision=Decision.DENY, layer=0, rule="limits:non_person_share",
                               reason=f"{share_cap} tours par jour hors personne atteints pour {sender or '(compte inconnu)'}",
                               subject="reply")
        if not self.counter.take(tid, who, week.date(), "week_turns", UNBOUNDED if week_cap is None else week_cap):
            self.counter.give_back(tid, who, day.date(), "turns")
            if origin in ("headless", "background"):
                self.counter.give_back(tid, np_key, day.date(), "turns")
            return Verdict(gate=Gate.SWITCH, decision=Decision.DENY, layer=0, rule="limits:turns_per_week",
                           reason=f"{week_cap} tours par semaine atteints pour {sender or '(compte inconnu)'}",
                           subject="reply")
        if origin in ("headless", "background"):  # répartition par origine : comptée seulement quand le tour PASSE
            self.counter.take(tid, part_key, day.date(), "turns", UNBOUNDED)
            self.counter.take(tid, part_key, week.date(), "week_turns", UNBOUNDED)
        return None

    def snapshot(self, account: str) -> dict[str, Any]:
        """Où en est le compte, en NOMBRES (route `GET /v1/gateway/machine/usage`, nokker/cloud/http.py) : unité = les tours ; plafond qui
        coupe et pourcentage pour le jour et la semaine, tours hors personne et leur part, heure de reprise. Rien n'est compté."""
        _ACCOUNT.set(account)
        eff = self._for(current_tenant())
        if eff is not self:
            return eff.snapshot(account)
        tid = current_tenant()
        (day, day_end), (week, week_end) = self._keys()

        def pct(used: int, cap: int | None) -> float | None:
            return None if not cap else round(100.0 * used / cap, 1)

        d_used = self.counter.read(tid, account, day.date(), "turns")
        w_used = self.counter.read(tid, account, week.date(), "week_turns")
        np_used = self.counter.read(tid, f"{account}#np", day.date(), "turns")
        hl, bg = (self.counter.read(tid, f"{account}#{k}", day.date(), "turns") for k in ("hl", "bg"))
        d_cap, w_cap = self._day_cap(), self._week_cap()
        np_cap = int(self.non_person_share * d_cap) if self.non_person_share is not None and d_cap else None
        z = lambda at: at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
        return {"unit": "turns", "mode": self.mode,
                "day": {"used": d_used, "cap": d_cap, "percent": pct(d_used, d_cap), "resets_at": z(day_end)},
                "week": {"used": w_used, "cap": w_cap, "percent": pct(w_used, w_cap), "resets_at": z(week_end)},
                "non_person": {"used": np_used, "cap": np_cap, "share": self.non_person_share, "percent": pct(np_used, np_cap)},
                "by_origin": {"person": max(0, d_used - hl - bg), "programs": hl, "background": bg}}

    def reply(self, verdict: Verdict | None = None, lang: str | None = None) -> str:
        """Refus du tour, dans la langue du tour (`lang`, sinon celle du contexte, sinon `fr`)."""
        eff = self._for(current_tenant())
        if eff is not self:
            return eff.reply(verdict, lang)
        (_, day_end), (_, week_end) = self._keys()
        if verdict is not None and verdict.rule == "limits:turns_per_week":
            return pick(LIMIT_REPLY_TEXTS["week"], lang).format(n=self.turns_per_week, at=_swiss_hour(week_end))
        if verdict is not None and verdict.rule == "limits:non_person_share":
            share_cap = int(self.non_person_share * self._day_cap()) if self.non_person_share is not None and self._day_cap() else 0
            return pick(NON_PERSON_SHARE, lang).format(n=share_cap, at=_swiss_hour(day_end))  # texte GELÉ dédié (nokker/tenancy/quota_texts.py)
        if verdict is not None and verdict.rule in ("limits:hard_turns_per_day", "limits:byok_turns_per_day"):
            return pick(LIMIT_REPLY_TEXTS["day"], lang).format(n=self.hard_turns_per_day, at=_swiss_hour(day_end))
        return pick(LIMIT_REPLY_TEXTS["day"], lang).format(n=self._day_cap(), at=_swiss_hour(day_end))

    def resets_at(self, verdict: Verdict | None) -> datetime | None:
        """Fin de la fenêtre dont le plafond du verdict est atteint (UTC) : lundi 06:00 pour le plafond de semaine,
        12:00 UTC du lendemain pour les plafonds du jour. None sans verdict ou pour une règle inconnue (rien d'inventé)."""
        eff = self._for(current_tenant())
        if eff is not self:
            return eff.resets_at(verdict)
        if verdict is None:
            return None
        (_, day_end), (_, week_end) = self._keys()
        if verdict.rule == "limits:turns_per_week":
            return week_end
        if verdict.rule in ("limits:turns_per_day", "limits:hard_turns_per_day", "limits:byok_turns_per_day",
                            "limits:non_person_share"):
            return day_end
        return None

    def usage_notice(self, sender: str | None, lang: str | None = None) -> str | None:
        """Notice des 80 % vue de la PERSONNE, UNE fois par fenêtre (jour, puis semaine), répartition par origine en nombres. Textes gelés
        (nokker/tenancy/quota_texts.py) ; le compte affiché est vérifié (utilisés = vous + programmes + tâches de fond) : sinon rien."""
        _ACCOUNT.set(sender or "")
        eff = self._for(current_tenant())
        if eff is not self:
            return eff.usage_notice(sender, lang)
        tid = current_tenant()
        if tid == INTERNAL_TENANT or not sender:
            return None
        (day, day_end), (week, week_end) = self._keys()
        day_cap = self.turns_per_day if self.mode == "soft" and self.turns_per_day is not None else self._day_cap()
        windows = (("day", day_cap, day, "turns", day_end), ("week", self.turns_per_week, week, "week_turns", week_end))
        for name, cap, start, kind, end in windows:
            if not cap:
                continue
            used = self.counter.read(tid, sender, start.date(), kind)
            if used < WARN_RATIO * cap or used > cap:  # au-delà du plafond : l'avertissement de dépassement existant parle
                continue
            if not self.counter.take(tid, f"{sender}#w80", start.date(), kind, 1):  # déjà dit dans cette fenêtre
                continue
            programs = self.counter.read(tid, f"{sender}#hl", start.date(), kind)
            background = self.counter.read(tid, f"{sender}#bg", start.date(), kind)
            you = used - programs - background
            if you < 0 or you + programs + background != used:
                return None  # un compte faux affiché à la personne est pire que rien
            text = NOTICE_USAGE[name]["solo" if programs == 0 and background == 0 else "mixed"]
            return pick(text, lang).format(used=used, cap=cap, you=you, programs=programs, background=background,
                                           at=_swiss_hour(end))
        return None

    def notice(self, sender: str | None, *, shared: bool = False, lang: str | None = None) -> str | None:
        """Mode soft : avertissement à ajouter à la réponse du tour qui vient de DÉPASSER le quota du jour ou de la
        semaine (une seule fois par fenêtre : le tour n° cap + 1). None sinon, et toujours None en mode hard ou pour un
        membre d'un foyer (`shared` : son quota est celui du foyer)."""
        eff = self._for(current_tenant())
        if eff is not self:
            return eff.notice(sender, shared=shared, lang=lang)
        tid = current_tenant()
        if self.mode != "soft" or shared or tid == INTERNAL_TENANT:
            return None
        who = sender or ""
        (day, day_end), (week, week_end) = self._keys()
        if self.turns_per_day is not None and \
                self.counter.read(tid, who, day.date(), "turns") == self.turns_per_day + 1:
            return pick(NOTICE_TEXTS["day"], lang).format(n=self.turns_per_day, at=_swiss_hour(day_end))
        if self.turns_per_week is not None and \
                self.counter.read(tid, who, week.date(), "week_turns") == self.turns_per_week + 1:
            return pick(NOTICE_TEXTS["week"], lang).format(n=self.turns_per_week, at=_swiss_hour(week_end))
        return None

    def allow_deep(self, sender: str | None) -> bool:
        eff = self._for(current_tenant())
        if eff is not self:
            return eff.allow_deep(sender)
        tid = current_tenant()
        if tid == INTERNAL_TENANT:
            return True
        (day, _), _ = self._keys()
        return self.counter.take(tid, sender or "", day.date(), "deep", self.deep_per_day)

    def deep_enabled(self) -> bool:
        """Le compte courant a-t-il droit à Deep (plafond du jour > 0) ? Ne lit aucun compteur (le bouton de palier)."""
        eff = self._for(current_tenant())
        if eff is not self:
            return eff.deep_enabled()
        return current_tenant() == INTERNAL_TENANT or self.deep_per_day > 0

    def deep_available(self, sender: str | None) -> bool:
        """Le compte courant peut-il encore appeler Deep aujourd'hui ? Lecture seule : ne compte rien."""
        eff = self._for(current_tenant())
        if eff is not self:
            return eff.deep_available(sender)
        tid = current_tenant()
        if tid == INTERNAL_TENANT:
            return True
        (day, _), _ = self._keys()
        return self.deep_per_day > 0 and self.counter.read(tid, sender or "", day.date(), "deep") < self.deep_per_day

    # ── lecture (GET /v1/account/usage, docs/CLIENT-API.md) ───────────────────────────────────────────────────────
    def usage(self, sender: str) -> dict[str, Any]:
        tid = current_tenant()
        eff = self._for(tid)
        if eff is not self:
            return eff.usage(sender)
        internal = tid == INTERNAL_TENANT
        (day, day_end), (week, week_end) = self._keys()
        used_day = 0 if internal else self.counter.read(tid, sender, day.date(), "turns")
        used_week = 0 if internal else self.counter.read(tid, sender, week.date(), "week_turns")
        cap_day = None if internal else self.turns_per_day
        cap_week = None if internal else self.turns_per_week
        hard = None if internal else self._day_cap() if self.mode == "hard" else self.hard_turns_per_day
        return {
            "tz": "Europe/Zurich", "mode": self.mode, "plan": None,
            "today": {"day": day.date().isoformat(), "resets_at": day_end.astimezone(ZURICH).isoformat(),
                      "turns": {"used": used_day, "cap": cap_day, "over": cap_day is not None and used_day > cap_day,
                                "hard_cap": hard}},
            "week": {"starts": week.astimezone(ZURICH).isoformat(), "resets_at": week_end.astimezone(ZURICH).isoformat(),
                     "turns": {"used": used_week, "cap": cap_week,
                               "over": cap_week is not None and used_week > cap_week}},
        }


def _forced(policy: Any) -> bool:
    """Palier IMPOSÉ (`route/forced.py`, `delegate` avec `tier`) : l'hôte qui le permet le garde, `escalate: false` comprise."""
    return type(policy).__name__ == "ForcedTierPolicy"


@dataclass
class LimitedPolicy:
    """Enveloppe d'une `Policy` : un choix Deep au-delà du plafond du compte reste sur Ship."""

    inner: Policy
    limits: TenantLimits

    def choose(self, state: RouteState) -> RouteDecision:
        route = self.inner.choose(state)
        from nokker.byok.context import active as byok_active

        if byok_active() is not None:  # tour BYOK : un seul point d'accès, celui du client ; aucun Deep décompté
            return route
        if route.forced:  # palier choisi pour le fil (route/thread_tier.py) : jamais rabaissé en silence
            if route.tier is Tier.DEEP and not route.blocked and not route.uncapped \
                    and not self.limits.allow_deep(state.turn.sender):  # compte comme un Deep du routage
                return dataclasses.replace(route, blocked="deep_per_day",
                               reason=f"limits:deep_per_day ({self.limits.deep_per_day}/jour atteints) ; {route.reason}")
            return route
        if route.tier is Tier.DEEP and not _forced(self.inner):
            from nokker.core import session_opts

            if not session_opts.escalation_allowed(state.turn.thread_id):  # `escalate: false` : jamais de montée automatique, rien décompté
                return RouteDecision(tier=Tier.SHIP, reasoning=bool(getattr(self.inner, "ship_reasoning", False)),
                                     reason=f"session escalate:false, reste sur Ship ; demandé : {route.reason}")
        if route.tier is not Tier.DEEP or self.limits.allow_deep(state.turn.sender):
            return route
        return RouteDecision(tier=Tier.SHIP, reasoning=False,
                             reason=f"limits:deep_per_day ({self.limits.deep_per_day}/jour atteints), reste sur Ship ; "
                                    f"demandé : {route.reason}")


__all__ = ["DEFAULT_LIMITS", "LIMIT_REPLY_DAY", "LIMIT_REPLY_TEXTS", "LIMIT_REPLY_WEEK", "NOTICE_TEXTS", "LimitedPolicy",
           "MemoryUsage", "PgUsage", "TenantLimits", "UsageCounter", "day_window", "week_window"]
