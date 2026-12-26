"""Pages créées dans une session (docs/BUBBLES.md §10, docs/LOKKAL.md §6.6) : le magasin du noyau local.

Une page = un fichier HTML autonome du dossier de travail, déclaré par l'outil `page_create`. Le noyau en garde une
COPIE par version (`<root>/<page_id>/v<N>.html` + `meta.json`) : la page reste servable si le fichier bouge, si le
dépôt change de branche, et le miroir (L5) n'aura qu'à copier ce dossier. Jamais de fichiers annexes en v1 (servir un
dossier exposerait le dépôt), jamais autre chose que du HTML (pas de SVG, qui exécute du script).

Publication (docs/LOKKAL.md §7.26) : une page est privée tant que l'utilisateur ne l'a pas publiée, sur une carte forte
(`nokker/pages/public.py`). Publier fige UNE version (celle que la carte montrait) et tire un id public au hasard
(`public_id`, 24 caractères), distinct du `page_id` : l'URL publique `https://<nom>--pub.nokker.app/<public_id>` ne
partage rien avec un lien privé. Dépublier efface l'id (l'URL meurt pour toujours ; republier en tire un neuf). Une
page épinglée `local` (`locality: "local"`) ne quitte jamais la machine : ni copie au miroir, ni publication.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from nokker.pages.sanitize import PAGE_FILE_ERROR

MAX_BYTES = 5 * 1024 * 1024  # par version
LINK_TTL_S = 3600.0  # lien signé de l'iframe et de « ouvrir »
PAGE_SUFFIXES = (".html", ".htm")
_ID = re.compile(r"^pg_[0-9a-f]{16}$")
_PUBLIC_ID = re.compile(r"^[A-Za-z0-9_-]{24}$")
_SIG_HEX_LEN = 32


class PageError(ValueError):
    """Page refusée (taille, type) : le message revient au modèle tel quel. `code` : identifiant du refus, s'il en a un."""

    def __init__(self, message: str, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


# Une page qui demande un mot de passe ne devient jamais PUBLIQUE (hameçonnage sous un domaine nokker) : la page privée
# reste permise. Code du refus (route de publication, `PageError` à l'exécution, copie publique de nokker.ai ignorée).
PASSWORD_FIELD_CODE = "page_password_field"
# Texte GELÉ (fr, en) : refus de la publication publique d'une page qui porte un champ de mot de passe. Empreinte :
# sha256 de json.dumps({fr, en}, ensure_ascii=False, sort_keys=True, separators=(",", ":")) — tests/unit/test_public_pages.py.
PASSWORD_FIELD_TEXTS = {
    "fr": "Publication publique refusée : la page contient un champ de mot de passe (risque d'hameçonnage). "
          "Elle reste disponible en privé ; retire ce champ pour la publier.",
    "en": "Public publishing refused: the page contains a password field (phishing risk). "
          "It stays available privately; remove this field to publish it.",
}


def password_field_error() -> PageError:
    """Le refus, avec le texte gelé dans la langue de la requête/du tour (même choix partout : route et exécution)."""
    from nokker.approvals import rule_labels

    return PageError(password_field_message(rule_labels.current_lang()), code=PASSWORD_FIELD_CODE)


def password_field_message(lang: str | None) -> str:
    """Le texte gelé dans la langue demandée (fr sinon en ; toute autre langue : l'anglais)."""
    return PASSWORD_FIELD_TEXTS["fr" if (lang or "").lower().startswith("fr") else "en"]
_PASSWORD_AUTOCOMPLETE = frozenset({"current-password", "new-password"})


def has_password_field(content: bytes | str) -> bool:
    """La page porte-t-elle un champ de mot de passe : `<input type=password>` (casse, espaces, guillemets absents,
    entités : le parseur met les noms en minuscules et décode les valeurs) ou `autocomplete` `current-password` /
    `new-password` ? Décodée comme le navigateur (BOM UTF-16/UTF-8 d'abord, sinon UTF-8). Erreur du parseur : oui
    (échec fermé)."""
    from html.parser import HTMLParser

    if isinstance(content, bytes):
        if content.startswith((b"\xff\xfe", b"\xfe\xff")):
            text = content.decode("utf-16", "replace")
        else:
            text = content.decode("utf-8-sig", "replace")
    else:
        text = content
    found = False

    class _Finder(HTMLParser):
        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            nonlocal found
            if tag != "input" or found:
                return
            for name, value in attrs:
                v = (value or "").strip().lower()
                if (name == "type" and v == "password") or \
                        (name == "autocomplete" and _PASSWORD_AUTOCOMPLETE & set(v.split())):
                    found = True
                    return

        handle_startendtag = handle_starttag

    try:
        finder = _Finder(convert_charrefs=True)
        finder.feed(text)
        finder.close()
    except Exception:  # noqa: BLE001 — illisible : on ne publie pas ce qu'on n'a pas pu lire
        return True
    return found


MODERATED_MESSAGE = ("page retirée par la modération de nokker.ai : la republier demande l'opérateur "
                     "(nokker.ai/report)")


@dataclass
class PageMeta:
    page_id: str
    thread_id: str
    path: str  # chemin tel que l'outil le voit (relatif au dossier de travail, ou sous le point de montage)
    title: str
    version: int
    size: int
    public: bool
    created_at: float
    updated_at: float
    sha256: str
    mime: str = "text/html"
    # Publication (§7.26) : id public tiré au hasard (jamais dérivé du page_id), version figée par la carte, indexation
    # par les moteurs (non par défaut). None = privée.
    public_id: str | None = None
    public_version: int | None = None
    public_index: bool = False
    # Localité choisie par l'utilisateur : "local" = ne quitte jamais la machine (ni miroir, ni publication) ; None =
    # rien d'épinglé (la page reste locale tant qu'aucun choix explicite ne la fait sortir).
    locality: str | None = None
    # Retirée par la modération de nokker.ai (§7.26, point 6) : heure où la machine l'a appris, et ce qui l'a désignée
    # (`page` : son page_id ; `pub:<empreinte>` : son ancienne adresse publique). Gardée à l'auteur, jamais republiée
    # tant que nokker.ai la liste (`apply_moderation`).
    moderated_at: float | None = None
    moderated_key: str | None = None
    # Exposé des motifs (DSA art. 17, décision du 25.10) : `{at, reason, appeal: {fr, en}}` tel que nokker.ai l'a dit
    # (`moderation_notices`) : date du retrait, motif nettoyé (aucune adresse), comment contester. None hors retrait.
    moderation: dict | None = None

    def state(self) -> dict:
        """`state` de la bulle `artifact` (§10) : jamais le contenu, jamais l'id public (il est dans `/link`).
        `moderated_at` non nul = « retirée par la modération » (§7.26, point 6)."""
        out = {"page_id": self.page_id, "path": self.path, "title": self.title, "mime": self.mime,
               "version": self.version, "size": self.size, "public": self.public,
               "public_version": self.public_version, "public_index": self.public_index,
               "locality": self.locality, "updated_at": self.updated_at, "moderated_at": self.moderated_at}
        if self.moderated_at is not None and self.moderation is not None:
            out["moderation"] = dict(self.moderation)  # `{at, reason, appeal}` ; absent hors retrait
        return out


def _moderation(meta: PageMeta, key: str, notices: list | None, known: dict | None) -> dict:
    """`{at, reason, appeal}` d'une page retirée : la note de nokker.ai qui la désigne (par son `page_id`, ou par
    l'empreinte de son ancienne adresse publique), sinon ce qu'on savait, sinon la date vue ici et la phrase fixe."""
    from nokker.cloud.moderation import APPEAL

    if notices is None:
        return known or {"at": meta.moderated_at, "reason": None, "appeal": dict(APPEAL)}
    sha = key[4:] if key.startswith("pub:") else None
    note = next((n for n in notices if isinstance(n, dict) and n.get("page_id") == meta.page_id), None) \
        or next((n for n in notices if isinstance(n, dict) and sha and n.get("public_sha256") == sha), None)
    if note is None:
        return {"at": meta.moderated_at, "reason": None, "appeal": dict(APPEAL)}
    return {"at": note.get("at") if note.get("at") is not None else meta.moderated_at, "reason": note.get("reason"),
            "appeal": note.get("appeal") or dict(APPEAL)}


def is_page_id(value: str) -> bool:
    return bool(_ID.match(value or ""))


def is_public_id(value: str) -> bool:
    return bool(_PUBLIC_ID.match(value or ""))


class PageStore:
    def __init__(self, root: Path, secret: bytes | None = None, clock=time.time) -> None:
        self.root = Path(root)
        self.secret = secret or secrets.token_bytes(32)  # un redémarrage invalide les liens signés (on en redemande)
        self.clock = clock
        self._mu = threading.Lock()
        self._meta: dict[str, PageMeta] | None = None

    # ── lecture ──
    def _load(self) -> dict[str, PageMeta]:
        if self._meta is None:
            self._meta = {}
            if self.root.is_dir():
                for d in self.root.iterdir():
                    f = d / "meta.json"
                    if is_page_id(d.name) and f.is_file():
                        try:
                            raw = json.loads(f.read_text(encoding="utf-8"))
                            known = set(PageMeta.__dataclass_fields__)
                            self._meta[d.name] = PageMeta(**{k: v for k, v in raw.items() if k in known})
                        except (ValueError, TypeError, AttributeError):
                            continue
        return self._meta

    def get(self, page_id: str) -> PageMeta | None:
        if not is_page_id(page_id):
            return None
        with self._mu:
            return self._load().get(page_id)

    def all(self) -> list[PageMeta]:
        with self._mu:
            return sorted(self._load().values(), key=lambda m: m.created_at)

    def by_path(self, thread_id: str, path: str) -> PageMeta | None:
        with self._mu:
            return next((m for m in self._load().values() if m.thread_id == thread_id and m.path == path), None)

    def read(self, page_id: str, version: int | None = None, accept_language: str | None = None, *, notice: bool = False,
             raw: bool = False) -> tuple[PageMeta, bytes] | None:
        meta = self.get(page_id)
        if meta is None:
            return None
        v = meta.version if version is None else version
        if not 1 <= v <= meta.version:
            return None
        f = self.root / page_id / f"v{v}.html"
        from nokker.pages.sanitize import inert_page

        # Liste blanche (sans script, `on…`, formulaire, cadre, meta refresh, base, link, ping). `notice` : la page SERVIE qui avait
        # un script reçoit la ligne statique gelée (pages privées et publiques) ; les autres lectures (publication, miroir,
        # empreintes) la lisent sans.
        if not f.is_file():
            return None
        if raw:  # le FICHIER de la version, tel quel : pour ce dont l'empreinte doit être la sienne (miroir : nokker.ai vérifie
            return meta, f.read_bytes()  # sha256(html) ; il réécrit lui-même la copie qu'il sert, `mirror_pages.copy_for_relay`)
        return meta, inert_page(f.read_bytes(), accept_language, notice=notice)

    # ── écriture ──
    def _save(self, meta: PageMeta, content: bytes | None) -> None:
        d = self.root / meta.page_id
        d.mkdir(parents=True, exist_ok=True, mode=0o700)
        if content is not None:
            (d / f"v{meta.version}.html").write_bytes(content)
        tmp = d / "meta.json.tmp"
        tmp.write_text(json.dumps(asdict(meta), ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, d / "meta.json")

    @staticmethod
    def check(path: str, content: bytes) -> None:
        if not path.lower().endswith(PAGE_SUFFIXES):
            raise PageError(PAGE_FILE_ERROR)
        if len(content) > MAX_BYTES:
            raise PageError(f"page trop grande ({len(content)} octets, {MAX_BYTES} au plus)")

    def create(self, thread_id: str, path: str, title: str, content: bytes) -> PageMeta:
        """Déclare une page, ou rend celle qui existe déjà pour (fil, chemin) avec une nouvelle version si le contenu
        a changé."""
        self.check(path, content)
        existing = self.by_path(thread_id, path)
        if existing is not None:
            if title and title != existing.title:
                with self._mu:
                    existing.title = title[:200]
                    self._save(existing, None)
            return self.snapshot(existing.page_id, content)
        now = self.clock()
        meta = PageMeta(page_id=f"pg_{secrets.token_hex(8)}", thread_id=thread_id, path=path,
                        title=(title or os.path.basename(path))[:200], version=1, size=len(content), public=False,
                        created_at=now, updated_at=now, sha256=hashlib.sha256(content).hexdigest())
        with self._mu:
            self._load()[meta.page_id] = meta
            self._save(meta, content)
        return meta

    def snapshot(self, page_id: str, content: bytes) -> PageMeta:
        """Nouvelle version si le contenu a changé ; sinon la page telle quelle."""
        with self._mu:
            meta = self._load()[page_id]
            self.check(meta.path, content)
            sha = hashlib.sha256(content).hexdigest()
            if sha == meta.sha256:
                return meta
            meta.version += 1
            meta.size, meta.sha256, meta.updated_at = len(content), sha, self.clock()
            self._save(meta, content)
            return meta

    def update(self, page_id: str, *, thread_id: str | None = None) -> PageMeta | None:
        """Le fil d'une page (glisser vers une autre session, §10.5). Rendre publique ne passe JAMAIS par ici : seulement
        par `publish`, après la carte forte (§7.26)."""
        with self._mu:
            meta = self._load().get(page_id)
            if meta is None:
                return None
            if thread_id is not None:
                meta.thread_id = thread_id
            self._save(meta, None)
            return meta

    # ── publication (§7.26) ──
    def by_public_id(self, public_id: str) -> PageMeta | None:
        """La page publique de cet id (comparaison à temps constant), ou None : id inconnu, dépubliée, ou épinglée
        `local` (défense en profondeur : épingler dépublie déjà)."""
        if not is_public_id(public_id):
            return None
        with self._mu:
            for m in self._load().values():
                if m.public and m.public_id and hmac.compare_digest(m.public_id, public_id) \
                        and m.locality != "local" and m.public_version:
                    return m
        return None

    def publish(self, page_id: str, version: int, sha256: str, index: bool = False) -> PageMeta:
        """Rend publique la version `version` de la page, à condition qu'elle ait toujours l'empreinte `sha256` (celle
        que la carte a montrée). Garde l'id public d'une page déjà publique (une nouvelle version approuvée garde son
        URL) ; en tire un sinon. PageError si la page est épinglée `local` ou si la version ne correspond plus."""
        with self._mu:
            meta = self._load().get(page_id)
            if meta is None:
                raise PageError("page inconnue")
            if meta.locality == "local":
                raise PageError("page épinglée `local` : elle ne quitte pas la machine")
            if meta.moderated_at is not None:
                raise PageError(MODERATED_MESSAGE)
            f = self.root / page_id / f"v{int(version)}.html"
            if not (1 <= int(version) <= meta.version and f.is_file()
                    and hashlib.sha256(f.read_bytes()).hexdigest() == sha256):
                raise PageError("cette version de la page n'est plus celle de la carte : republie")
            if has_password_field(f.read_bytes()):  # carte posée avant ce refus : jamais publique non plus
                raise password_field_error()
            meta.public, meta.public_version, meta.public_index = True, int(version), bool(index)
            meta.public_id = meta.public_id or secrets.token_urlsafe(18)
            self._save(meta, None)
            return meta

    def unpublish(self, page_id: str) -> PageMeta | None:
        """Retire la publication : l'id public est effacé (son URL ne revivra jamais)."""
        with self._mu:
            meta = self._load().get(page_id)
            if meta is None:
                return None
            meta.public, meta.public_id, meta.public_version, meta.public_index = False, None, None, False
            self._save(meta, None)
            return meta

    def apply_moderation(self, moderated: dict, now: float | None = None) -> list[PageMeta]:
        """Pages de cette machine retirées par l'opérateur de nokker.ai (`{page_ids, public_sha256}` de
        `GET /v1/gateway/machine`, §7.26 point 6) : une page désignée est dépubliée (son id public meurt) et marquée
        `moderated_at` ; une page qui n'est plus désignée (rendue par l'opérateur) perd sa marque et reste privée.
        Rend les pages changées (la bulle suit)."""
        ids = set(moderated.get("page_ids") or [])
        shas = set(moderated.get("public_sha256") or [])
        notices = moderated.get("notices")  # None : nokker.ai d'avant l'exposé des motifs (on garde ce qu'on sait)
        at = self.clock() if now is None else now
        changed = []
        with self._mu:
            for meta in self._load().values():
                sha = hashlib.sha256(meta.public_id.encode()).hexdigest() if meta.public_id else None
                if meta.page_id in ids:
                    key: str | None = "page"
                elif sha is not None and sha in shas:
                    key = f"pub:{sha}"
                elif (meta.moderated_key or "").startswith("pub:") and meta.moderated_key[4:] in shas:
                    key = meta.moderated_key
                else:
                    key = None
                if key is not None and meta.moderated_at is None:
                    meta.public, meta.public_id, meta.public_version, meta.public_index = False, None, None, False
                    meta.moderated_at, meta.moderated_key = at, key
                    meta.moderation = _moderation(meta, key, notices, None)
                elif key is None and meta.moderated_at is not None:
                    meta.moderated_at = meta.moderated_key = meta.moderation = None
                elif key is not None and (fresh := _moderation(meta, key, notices, meta.moderation)) != meta.moderation:
                    meta.moderation = fresh  # motif précisé (ou appris d'un nokker.ai mis à jour) : la bulle suit
                else:
                    continue
                self._save(meta, None)
                changed.append(meta)
        return changed

    def set_locality(self, page_id: str, local: bool) -> PageMeta | None:
        """Épingle la page `local` (elle ne quittera plus la machine : dépubliée ici, la copie et le choix du miroir
        sont retirés par l'appelant) ou retire l'épingle."""
        with self._mu:
            meta = self._load().get(page_id)
            if meta is None:
                return None
            meta.locality = "local" if local else None
            if local:
                meta.public, meta.public_id, meta.public_version, meta.public_index = False, None, None, False
            self._save(meta, None)
            return meta

    def delete(self, page_id: str) -> bool:
        """Supprime la page et toutes ses versions (`DELETE /v1/pages/{id}`). Une copie gardée chez nokker.ai part au
        passage suivant du miroir (la page n'existe plus ici : la machine en demande la purge)."""
        import shutil

        if not is_page_id(page_id):
            return False
        with self._mu:
            if self._load().pop(page_id, None) is None:
                return False
            shutil.rmtree(self.root / page_id, ignore_errors=True)
            return True

    # ── liens signés (même schéma que les images d'aperçu, docs/BUBBLES.md §9.3) ──
    def _sig(self, page_id: str, exp: str, download: bool) -> str:
        msg = f"page:{page_id}.{exp}.{'dl' if download else 'view'}"  # la signature couvre le téléchargement
        return hmac.new(self.secret, msg.encode("ascii"), hashlib.sha256).hexdigest()[:_SIG_HEX_LEN]

    def link(self, page_id: str, ttl_s: float = LINK_TTL_S, download: bool = False) -> tuple[str, float]:
        exp = int(self.clock() + ttl_s)
        dl = "&dl=1" if download else ""
        return f"/v1/pages/{page_id}?exp={exp}{dl}&sig={self._sig(page_id, str(exp), download)}", float(exp)

    def verify(self, page_id: str, exp: str, sig: str, download: bool = False) -> bool:
        try:
            if int(exp) < self.clock():
                return False
        except (TypeError, ValueError):
            return False
        return hmac.compare_digest(self._sig(page_id, exp, download), sig or "")


# En-têtes de toute réponse qui sert une page (docs/GATEWAY.md §5) : origine opaque, ni cookie, ni stockage, ni appel
# authentifié à l'API — même servie depuis 127.0.0.1 à côté de l'interface locale.
# 23.12.2026 (mesures de front, vrai Chromium) : une page écrite par le modèle envoyait une valeur à un écouteur (fetch, image,
# formulaire, sendBeacon, window.open) ; une CSP resserrée AVEC scripts ne ferme pas la navigation de la page sur elle-même
# (location, meta refresh, a.click) ni WebRTC. Les pages sont donc servies SANS SCRIPT, sans formulaire, sans fenêtre, sans
# cadre, sans aucun appel réseau : du HTML, du CSS en ligne, des images/polices en data: ou blob:. Les balises que la CSP ne
# ferme pas (meta http-equiv, base, link, ping) sont retirées à la lecture (`pages/sanitize.py`). = relais
# (`deploy/gateway/relay.py::PAGES_CSP`, test d'égalité).
PAGES_CSP = ("default-src 'none'; img-src data: blob:; style-src 'unsafe-inline'; font-src data:; form-action 'none'; base-uri 'none'; frame-src 'none'; sandbox")
PAGE_HEADERS = {
    "Content-Type": "text/html; charset=utf-8",
    "Content-Security-Policy": PAGES_CSP,  # = relais
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}

# Aperçu d'une appli en cours d'exécution (serveur de développement d'une session de code, Lokkal seulement, route
# `/v1/local/preview/…`) : une appli a besoin de ses scripts, de ses appels à elle-même et de ses formulaires ; origine
# opaque comme avant. NON resserré par la décision du 23.12.2026 (pages du modèle) : limite écrite, à rouvrir avec la personne.
# 24.12.2026 : une appli de dev appelle SA PROPRE origine (scripts, /api, websocket de rechargement) mais plus rien d'autre : aucune image
# ni appel vers l'extérieur ('self' = l'origine qui sert l'aperçu ; l'origine du document reste opaque, sans cookie).
PREVIEW_CSP = ("default-src 'none'; script-src 'self' 'unsafe-inline' 'unsafe-eval'; style-src 'self' 'unsafe-inline'; "
               "img-src 'self' data: blob:; font-src 'self' data:; media-src 'self' data: blob:; connect-src 'self'; "
               "form-action 'self'; base-uri 'self'; sandbox allow-scripts allow-forms allow-popups allow-modals allow-downloads")
PREVIEW_HEADERS = {**PAGE_HEADERS, "Content-Security-Policy": PREVIEW_CSP}

def download_name(meta: PageMeta) -> str:
    """Nom du fichier téléchargé : le titre (ou le nom du fichier), sans caractère qui casse l'en-tête."""
    base = re.sub(r"[^\w .()-]+", "", meta.title or "", flags=re.UNICODE).strip() or \
        os.path.splitext(os.path.basename(meta.path))[0] or meta.page_id
    return base[:80] + ".html"


# En-têtes d'une page PUBLIQUE servie par le noyau (le relais pose les siens par-dessus, docs/LOKKAL.md §7.26) : son
# propre JS en ligne seulement, aucune source externe, aucun appel réseau ni formulaire, jamais dans un cadre.
PUBLIC_PAGES_CSP = ("default-src 'none'; img-src data: blob:; style-src 'unsafe-inline'; font-src data:; form-action 'none'; base-uri 'none'; frame-src 'none'; frame-ancestors 'none'; sandbox")  # = relais (`PUBLIC_CSP`) : sans script, sans fenêtre, jamais dans un cadre
PUBLIC_PAGE_HEADERS = {
    "Content-Type": "text/html; charset=utf-8",
    "Content-Security-Policy": PUBLIC_PAGES_CSP,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
}

__all__ = ["PREVIEW_CSP", "PASSWORD_FIELD_CODE", "PASSWORD_FIELD_TEXTS", "password_field_message", "password_field_error", "LINK_TTL_S", "MODERATED_MESSAGE", "download_name", "MAX_BYTES", "PAGE_HEADERS", "PREVIEW_CSP", "PAGES_CSP", "PREVIEW_HEADERS", "PUBLIC_PAGES_CSP", "PUBLIC_PAGE_HEADERS", "PageError", "PageMeta",
           "PageStore", "is_page_id", "is_public_id"]
