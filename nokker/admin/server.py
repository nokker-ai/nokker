"""Console opérateur, lot A0 : second écouteur du processus (bibliothèque standard, comme `api/server.py`).

Routes (toutes sauf `/admin/healthz` exigent un jeton Cloudflare Access vérifié ET un e-mail présent dans
`operators`) :
  GET /admin/            interface (HTML/JS natif, `nokker/admin/ui/index.html`)
  GET /admin/v1/me       e-mail et rôle de l'opérateur
  GET /admin/v1/applications?statut=&q=&limit=&offset=   liste
  GET /admin/v1/applications/<id>                        fiche (journalisée : application.view)
  GET /admin/v1/stats    compteurs (profils, langues, « nous a connus par », jours)
  GET /admin/v1/audit    journal (owner seulement)
  GET /admin/v1/accounts comptes et locataires de la bêta, palier (owner/ops ; journalisé : accounts.list)
  GET /admin/v1/usage?days=  tours par compte et par jour, plafonds effectifs (owner/ops ; journalisé : usage.list)
  GET /admin/v1/usage/summary?days=  comptes DISTINCTS refusés par règle / passés à 80 % par jour : nombres seulement (owner/ops)
  GET /admin/v1/flags    drapeaux allumés de la config (owner/ops)
  GET /admin/v1/stats    sans module candidatures : agrégats de la bêta (comptes, tours du jour) au lieu des candidatures
Module candidatures désactivé (`admin_candidatures: false`, bêta OVH) : /applications*, /invite* répondent 404
`candidatures_disabled` ; aucune donnée de candidature ne transite par ce processus. Comptes et usage ne portent que des
identifiants et des agrégats, jamais le contenu des conversations.
  GET  /admin/v1/applications/<id>/invitations          invitations de la candidature (front1)
  GET  /admin/v1/applications/<id>/invite/preview?lang=  aperçu du mail (front1, sans envoi)
  POST /admin/v1/applications/<id>/invite {lang, beta_coupon?}   ENVOI (ops/owner, en-tête X-Nokker-Console) ; audit
                                                       après l'appel. `beta_coupon: true` = compte éligible à « Solo
                                                       offert 6 mois » (C16, décision manuelle), porté par front1
Le rôle `lecteur` ne reçoit jamais une adresse e-mail ni un nom de famille en clair (espace-admin §6).
Vouchers d'essai (nokker/billing/voucher.py), si le service est passé :
  GET  /admin/v1/vouchers                               bilan anonyme par campagne et par code partagé (tous rôles)
  GET  /admin/v1/vouchers/<campagne>/codes?free=1       codes uniques à distribuer (owner ; journalisé voucher.export)
  POST /admin/v1/vouchers {campaign, kind, code?, count?, max_uses?, expires, note?}   (owner/ops ; voucher.create)
  POST /admin/v1/vouchers/<code>/disable                (owner/ops ; voucher.disable)
Image privée des sites connectés (docs/CONNECTED-SITES.md §3.1.1, nokker/cloud/sites_registry.py) :
  POST /admin/v1/accounts/<us_…>/beta-coupon           offre bêta « Solo offert 6 mois » posée après coup (C16 ;
                                                       owner/ops, en-tête X-Nokker-Console ; idempotente, journalisée
                                                       beta_coupon.grant) → {account_id, granted, state}
  POST /admin/v1/accounts/<us_…>/sites-registry/revoke  supprime le robot Harbor `lokkal-<compte>` (owner/ops, en-tête
       X-Nokker-Console ; journalisé sites_registry.revoke) → {revoked: bool} | 503 sites_registry_unavailable | 502
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from nokker.admin.access import AccessDenied, AccessVerifier
from nokker.admin.overview import MAX_DAYS, Overview, accounts_view, now_utc, usage_view
from nokker.admin.store import AdminStore

logger = logging.getLogger("nokker.admin.server")

UI_DIR = Path(__file__).resolve().parent / "ui"
_APP_RE = re.compile(r"^/admin/v1/applications/(\d+)$")
_INVITE_RE = re.compile(r"^/admin/v1/applications/(\d+)/(invitations|invite/preview|invite)$")
_VCODES_RE = re.compile(r"^/admin/v1/vouchers/([a-z0-9][a-z0-9_-]{0,47})/codes$")
_VDISABLE_RE = re.compile(r"^/admin/v1/vouchers/([A-Z0-9][A-Z0-9-]{2,39})/disable$")
_SITESREG_RE = re.compile(r"^/admin/v1/accounts/(us_[a-z0-9]{1,64})/sites-registry/revoke$")
_BETACOUPON_RE = re.compile(r"^/admin/v1/accounts/(us_[a-z0-9]{1,64})/beta-coupon$")
WRITE_ROLES = ("owner", "ops")


def mask_email(email: str) -> str:
    local, _, domain = (email or "").partition("@")
    return f"{local[:1]}***@{domain}" if domain else "***"


def for_role(app: dict[str, Any], role: str) -> dict[str, Any]:
    out = {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in app.items()}
    if role == "lecteur":
        out["email"] = mask_email(str(app.get("email", "")))
        out["nom"] = (str(app.get("nom") or "")[:1] + ".") if app.get("nom") else ""
        out["referrer"] = ""
    return out


def _jsonable(obj: Any) -> Any:
    if isinstance(obj, datetime):
        return obj.isoformat()
    raise TypeError(type(obj).__name__)


def make_admin_handler(store: AdminStore, verifier: AccessVerifier, front: Any = None, *,
                       overview: Overview | None = None, candidatures: bool = True,
                       candidatures_console: str = "admin.nokker.ai", limits: dict[str, Any] | None = None,
                       billing_plans: dict[str, dict[str, int]] | None = None,
                       flags: list[str] | None = None, vouchers: Any = None,
                       sites_registry: Any = None, beta_grants: Any = None) -> type[BaseHTTPRequestHandler]:
    """`front` : client des invitations de front1 (`nokker/onboarding/front.py::FrontInvitations`) ; None = pas
    d'invitation depuis cette console. `candidatures=False` : module candidatures coupé (bêta OVH). `overview` : lecture
    des comptes et de l'usage ; `flags` : drapeaux allumés (noms)."""
    note = f"candidatures : console Suisse ({candidatures_console})"
    class AdminHandler(BaseHTTPRequestHandler):
        server_version = "nokker-admin/0"

        def log_message(self, fmt: str, *args: Any) -> None:
            # Journal expédié hors du nœud : la query (noms + valeurs) n'y entre pas (S2, backlog bêta 15.11) ; pas d'IP ici.
            logger.info("admin %s", re.sub(r"\?[^\s\"]*", "?…", fmt % args))

        def _send(self, status: int, body: bytes, ctype: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, obj: Any) -> None:
            self._send(status, json.dumps(obj, ensure_ascii=False, default=_jsonable).encode(), "application/json")

        def _operator(self) -> tuple[str, str] | None:
            """(e-mail, rôle) d'un jeton Access valide pour un opérateur connu ; sinon répond 401/403 et None."""
            token = self.headers.get("Cf-Access-Jwt-Assertion", "")
            if not token:  # le navigateur passe aussi le cookie CF_Authorization
                for part in self.headers.get("Cookie", "").split(";"):
                    k, _, v = part.strip().partition("=")
                    if k == "CF_Authorization":
                        token = v
            try:
                claims = verifier.verify(token)
            except AccessDenied as e:
                self._json(401, {"error": "access", "detail": str(e)})
                return None
            email = str(claims["email"]).strip().lower()
            role = store.role_of(email)
            if role is None:
                logger.warning("console : e-mail authentifié mais pas opérateur")
                self._json(403, {"error": "not_operator"})
                return None
            return email, role

        def do_GET(self) -> None:  # noqa: N802
            url = urlparse(self.path)
            path = url.path.rstrip("/") or "/"
            if path == "/admin/healthz":
                self._json(200, {"ok": True})
                return
            if path == "/favicon.ico":  # l'icône est dans la page (SVG inline) : rien à servir, pas de 404 au journal
                self.send_response(204)
                self.end_headers()
                return
            if path in ("/", "/admin"):
                if self._operator() is None:
                    return
                self._send(200, (UI_DIR / "index.html").read_bytes(), "text/html; charset=utf-8")
                return
            if not path.startswith("/admin/v1/"):
                self._json(404, {"error": "not_found"})
                return
            op = self._operator()
            if op is None:
                return
            email, role = op
            qs = {k: v[-1] for k, v in parse_qs(url.query).items()}
            try:
                if path == "/admin/v1/me":
                    self._json(200, {"email": email, "role": role, "candidatures": candidatures,
                                     "candidatures_note": "" if candidatures else note})
                elif path in ("/admin/v1/accounts", "/admin/v1/usage", "/admin/v1/usage/summary", "/admin/v1/flags"):
                    self._beta_get(path, email, role, qs)
                elif path == "/admin/v1/vouchers" or _VCODES_RE.match(path):
                    self._vouchers_get(path, email, role, qs)
                elif not candidatures and (path == "/admin/v1/applications" or _INVITE_RE.match(path)
                                           or _APP_RE.match(path)):
                    self._json(404, {"error": "candidatures_disabled", "detail": note})
                elif path == "/admin/v1/stats" and not candidatures:
                    self._beta_get(path, email, role, qs)
                elif path == "/admin/v1/applications":
                    limit = max(1, min(500, int(qs.get("limit", 100))))
                    items, total = store.list_applications(statut=qs.get("statut", ""), q=qs.get("q", "")[:200],
                                                           limit=limit, offset=max(0, int(qs.get("offset", 0))))
                    self._json(200, {"total": total, "items": [for_role(a, role) for a in items]})
                elif m := _INVITE_RE.match(path):
                    self._invite_get(int(m.group(1)), m.group(2), role, qs)
                elif m := _APP_RE.match(path):
                    app = store.view_application(int(m.group(1)), email)
                    if app is None:
                        self._json(404, {"error": "not_found"})
                    else:
                        self._json(200, for_role(app, role))
                elif path == "/admin/v1/stats":
                    self._json(200, store.stats())
                elif path == "/admin/v1/audit":
                    if role != "owner":
                        self._json(403, {"error": "role"})
                    else:
                        self._json(200, {"items": store.audit(limit=max(1, min(500, int(qs.get("limit", 100)))))})
                else:
                    self._json(404, {"error": "not_found"})
            except ValueError:
                self._json(400, {"error": "bad_request"})
            except Exception:  # noqa: BLE001
                logger.exception("console : %s en échec", path)
                self._json(500, {"error": "internal"})

        def _beta_get(self, path: str, email: str, role: str, qs: dict[str, str]) -> None:
            """Comptes, usage, drapeaux, agrégats de la bêta : owner/ops, identifiants et agrégats seulement."""
            if role not in WRITE_ROLES:
                self._json(403, {"error": "role"})
                return
            if path == "/admin/v1/flags":
                self._json(200, {"items": list(flags or [])})
                return
            if overview is None:
                self._json(503, {"error": "overview_unconfigured"})
                return
            now = now_utc()
            if path == "/admin/v1/accounts":
                plans = overview.plans()
                store.record(email, "accounts.list", "accounts")
                self._json(200, accounts_view(overview.accounts(), plans, role))
                return
            if path == "/admin/v1/usage/summary":
                days = max(1, min(3, int(qs.get("days", 2))))
                fn = getattr(overview, "usage_summary", None)
                self._json(200, {"days": fn(days, now) if fn is not None else {}, "keep_days": 2,
                                 "note": "comptes distincts par jour et par événement ; aucun identifiant"})
                return
            days = max(1, min(MAX_DAYS, int(qs.get("days", 7))))
            rows, plans = overview.usage_rows(days, now)
            usage = usage_view(rows, plans, limits, billing_plans, now, days)
            if path == "/admin/v1/usage":
                store.record(email, "usage.list", "usage", {"days": days})
                self._json(200, usage)
                return
            acc = accounts_view(overview.accounts(), plans, role)  # /stats sans candidatures
            self._json(200, {"accounts": acc["total"], "by_status": acc["by_status"], "by_plan": acc["by_plan"],
                             **usage["totals"], "by_day": usage["by_day"]})

        def _vouchers_get(self, path: str, email: str, role: str, qs: dict[str, str]) -> None:
            if vouchers is None:
                self._json(503, {"error": "vouchers_unconfigured"})
                return
            if path == "/admin/v1/vouchers":
                self._json(200, vouchers.report())
                return
            if role != "owner":
                self._json(403, {"error": "role"})
                return
            campaign = _VCODES_RE.match(path).group(1)  # type: ignore[union-attr]
            codes = vouchers.store.codes(campaign, qs.get("free", "1") != "0")
            store.record(email, "voucher.export", f"campaign:{campaign}", {"count": len(codes)})
            self._json(200, {"campaign": campaign, "codes": codes})

        def _vouchers_post(self, path: str) -> None:
            from nokker.billing.voucher import VoucherError

            if self.headers.get("X-Nokker-Console") != "1":
                self._json(403, {"error": "csrf"})
                return
            op = self._operator()
            if op is None:
                return
            email, role = op
            if role not in WRITE_ROLES:
                self._json(403, {"error": "role"})
                return
            if vouchers is None:
                self._json(503, {"error": "vouchers_unconfigured"})
                return
            if m := _VDISABLE_RE.match(path):
                ok = vouchers.store.disable(m.group(1), now_utc())
                if ok:
                    store.record(email, "voucher.disable", f"voucher:{m.group(1)}")
                self._json(200 if ok else 404, {"disabled": ok} if ok else {"error": "not_found"})
                return
            length = min(int(self.headers.get("Content-Length", 0) or 0), 16_384)
            try:
                body = json.loads(self.rfile.read(length) or b"{}") if length else {}
                codes = vouchers.create(campaign=str(body.get("campaign") or ""), kind=str(body.get("kind") or ""),
                                        expires=str(body.get("expires") or ""), actor=email,
                                        code=str(body.get("code") or ""), count=int(body.get("count") or 1),
                                        max_uses=body.get("max_uses"), note=str(body.get("note") or ""))
            except (json.JSONDecodeError, ValueError, TypeError):
                self._json(400, {"error": "bad_request"})
                return
            except VoucherError as e:
                self._json(e.status, {"error": e.code})
                return
            store.record(email, "voucher.create", f"campaign:{body.get('campaign')}",
                         {"kind": body.get("kind"), "count": len(codes)})
            # Un lot de codes uniques ne revient pas ici : il se lit par l'export (owner, journalisé).
            self._json(201, {"created": len(codes), **({"code": codes[0]} if body.get("kind") == "shared" else {})})

        def _beta_coupon_grant(self, account: str) -> None:
            """Offre « Solo offert 6 mois » posée APRÈS la création du compte (C16) : idempotent, journalisé. Un compte
            dont l'invitation portait déjà l'offre n'en reçoit pas une seconde ; une offre déjà utilisée reste utilisée."""
            from nokker.billing.beta_coupon import account_key

            if self.headers.get("X-Nokker-Console") != "1":
                self._json(403, {"error": "csrf"})
                return
            op = self._operator()
            if op is None:
                return
            email, role = op
            if role not in WRITE_ROLES:
                self._json(403, {"error": "role"})
                return
            if beta_grants is None:
                self._json(503, {"error": "billing_unconfigured"})
                return
            row = next((a for a in (overview.accounts() if overview is not None else []) if a.get("id") == account), None)
            if row is None:
                self._json(404, {"error": "not_found"})
                return
            inv = row.get("invitation_id")
            existing = beta_grants.get(str(inv)) if inv else None
            key = str(inv) if existing is not None else account_key(account)
            created = False if existing is not None else beta_grants.grant(key, email, now_utc())
            state = (beta_grants.get(key) or {}).get("state")
            store.record(email, "beta_coupon.grant", f"account:{account}",
                         {"created": created, "state": state, "via": "invitation" if existing is not None else "console"})
            self._json(200, {"account_id": account, "granted": created, "state": state})

        def _sites_registry_revoke(self, account: str) -> None:
            """Supprime le robot de lecture `lokkal-<compte>` du projet Harbor `lokkal-private` (§3.1.1)."""
            from nokker.cloud.sites_registry import SitesRegistryError

            if self.headers.get("X-Nokker-Console") != "1":
                self._json(403, {"error": "csrf"})
                return
            op = self._operator()
            if op is None:
                return
            email, role = op
            if role not in WRITE_ROLES:
                self._json(403, {"error": "role"})
                return
            if sites_registry is None or not getattr(sites_registry, "available", False):
                self._json(503, {"error": "sites_registry_unavailable"})
                return
            try:
                revoked = sites_registry.revoke(account, "operator")
            except SitesRegistryError:
                self._json(502, {"error": "sites_registry_upstream"})
                return
            store.record(email, "sites_registry.revoke", f"account:{account}", {"revoked": revoked})
            self._json(200, {"revoked": revoked})

        def _front_app(self, app_id: int, role: str) -> dict[str, Any] | None:
            """Candidature venue de front1, opérateur qui peut agir ; sinon répond et None."""
            if role not in WRITE_ROLES:
                self._json(403, {"error": "role"})
                return None
            if front is None:
                self._json(503, {"error": "front_unconfigured"})
                return None
            app = store.application(app_id)
            if app is None or app.get("source") != "front1":
                self._json(404, {"error": "not_found"})
                return None
            return app

        def _invite_get(self, app_id: int, what: str, role: str, qs: dict[str, str]) -> None:
            from nokker.onboarding.front import FrontError

            app = self._front_app(app_id, role)
            if app is None:
                return
            try:
                if what == "invitations":
                    self._json(200, {"items": front.invitations(int(app["source_id"]))})
                elif what == "invite/preview":
                    self._json(200, front.preview(int(app["source_id"]), qs.get("lang") or None))
                else:
                    self._json(405, {"error": "method"})
            except FrontError as e:
                self._json(502 if e.code in ("unavailable", "unauthorized") else 409, {"error": e.code})

        def do_POST(self) -> None:  # noqa: N802
            from nokker.onboarding.front import FrontError

            path = urlparse(self.path).path.rstrip("/")
            if path == "/admin/v1/vouchers" or _VDISABLE_RE.match(path):
                self._vouchers_post(path)
                return
            if m := _SITESREG_RE.match(path):
                self._sites_registry_revoke(m.group(1))
                return
            if m := _BETACOUPON_RE.match(path):
                self._beta_coupon_grant(m.group(1))
                return
            m = _INVITE_RE.match(path)
            if not m or m.group(2) != "invite":
                self._json(404, {"error": "not_found"})
                return
            if not candidatures:  # avant tout : pas d'appel vers front1, pas de lecture du corps
                self._json(404, {"error": "candidatures_disabled", "detail": note})
                return
            # Une page tierce ne peut pas poser cet en-tête sans pré-vol CORS, refusé : pas de requête forgée avec le
            # cookie Access de l'opérateur.
            if self.headers.get("X-Nokker-Console") != "1":
                self._json(403, {"error": "csrf"})
                return
            op = self._operator()
            if op is None:
                return
            email, role = op
            app = self._front_app(int(m.group(1)), role)
            if app is None:
                return
            length = int(self.headers.get("Content-Length", 0) or 0)
            try:
                body = json.loads(self.rfile.read(length) or b"{}") if length else {}
            except json.JSONDecodeError:
                body = {}
            lang = body.get("lang") if body.get("lang") in ("fr", "en") else None
            obj = f"application:{app['id']}"
            try:
                sent = front.send(int(app["source_id"]), lang, email, beta_coupon=body.get("beta_coupon") is True)
            except FrontError as e:
                store.record(email, "invitation.send_failed", obj, {"code": e.code})
                self._json(502 if e.code in ("unavailable", "unauthorized", "send_failed") else 409, {"error": e.code})
                return
            store.record(email, "invitation.sent", obj, sent)
            self._json(200, sent)

    return AdminHandler


def serve_admin(store: AdminStore, verifier: AccessVerifier, host: str, port: int, front: Any = None,
                **settings: Any) -> ThreadingHTTPServer:
    """Démarre l'écouteur dans un thread (le processus principal garde l'API du noyau)."""
    import threading

    httpd = ThreadingHTTPServer((host, port), make_admin_handler(store, verifier, front, **settings))
    threading.Thread(target=httpd.serve_forever, name="nokker-admin", daemon=True).start()
    logger.info("console opérateur sur %s:%d", host, port)
    return httpd


__all__ = ["for_role", "make_admin_handler", "mask_email", "serve_admin"]
