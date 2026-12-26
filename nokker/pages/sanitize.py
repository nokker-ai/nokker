"""nokker/pages/sanitize.py — une page du modèle RÉÉCRITE en liste blanche : rien du HTML reçu n'est recopié.

Les pages sont servies SANS script (CSP `sandbox` sans `allow-scripts`, `pages/store.py::PAGES_CSP`) ; la CSP ne ferme pas
tout (mesure de front du 23.12.2026) : `<meta http-equiv=refresh>`, `<link rel=dns-prefetch|preconnect>`, `<a ping>`, `<base>`,
les cadres (le navigateur RÉSOUT le nom même quand `frame-src 'none'` bloque le chargement). `html.parser` ne sert qu'à DÉCOUPER :
la page est ré-émise balise par balise d'après une liste de balises et d'attributs PERMIS. Ce que le navigateur lirait autrement
que `html.parser` (commentaire fermé tout de suite par `<!-->`, CDATA, `<textarea>`, `<title>`, `<xmp>` en texte brut…) ne change
rien : commentaires, CDATA, déclarations et instructions de traitement ne sont jamais recopiés ; un seul doctype, écrit ici ; tout
texte est ré-échappé, sauf `<style>` où `</style` et `<!--` sont neutralisés. Même filtre que le relais (`deploy/gateway/relay.py`,
copie autonome) ; la ligne « interactif désactivé » est ajoutée par le relais seul. Pure."""
from __future__ import annotations

import re
from html import escape
from html.parser import HTMLParser

_ALLOWED_TAGS = frozenset({
    "html", "head", "body", "title", "meta", "style",
    "h1", "h2", "h3", "h4", "h5", "h6", "p", "div", "span", "section", "article", "header", "footer", "nav", "main", "aside",
    "address", "blockquote", "pre", "code", "kbd", "samp", "var", "em", "strong", "b", "i", "u", "s", "small", "sub", "sup",
    "mark", "abbr", "cite", "q", "time", "del", "ins", "br", "hr", "wbr", "ul", "ol", "li", "dl", "dt", "dd",
    "table", "caption", "colgroup", "col", "thead", "tbody", "tfoot", "tr", "th", "td",
    "figure", "figcaption", "details", "summary", "a", "img",
})
_VOID_TAGS = frozenset({"meta", "br", "hr", "wbr", "col", "img"})
# Retirées AVEC leur contenu (le texte qu'elles portent n'est pas du texte de page, ou le navigateur le lit autrement).
_DROP_WITH_CONTENT = frozenset({
    "script", "iframe", "frameset", "frame", "object", "embed", "portal", "fencedframe", "svg", "math", "template",
    "noscript", "noframes", "noembed", "textarea", "xmp", "plaintext", "select", "applet", "audio", "video", "canvas",
    "base", "link", "input", "source", "track", "param", "area"})
_VOID_DROPPED = frozenset({"frame", "embed", "base", "link", "input", "source", "track", "param", "area"})  # sans fin
_GLOBAL_ATTRS = frozenset({"class", "id", "title", "lang", "dir", "style", "role", "data-nokker-mirror-banner"})  # le bandeau de copie miroir
_TAG_ATTRS = {
    "a": {"href"}, "img": {"src", "alt", "width", "height"}, "td": {"colspan", "rowspan", "width", "headers", "align"},
    "th": {"colspan", "rowspan", "width", "scope", "headers", "align"}, "col": {"span", "width"}, "colgroup": {"span"},
    "ol": {"start", "type", "reversed"}, "li": {"value"}, "time": {"datetime"}, "del": {"datetime"}, "ins": {"datetime"},
    "details": {"open"}, "table": {"width", "align", "border", "cellpadding", "cellspacing", "bgcolor"}, "tbody": {"align", "valign"}, "meta": {"name", "content"}, "q": {"cite"},
    "blockquote": {"cite"}, "tr": {"align"}, "p": {"align"}, "div": {"align"}, "abbr": set(),
}
_ABS_URL = re.compile(r"^(https?:)?//|^https?:", re.IGNORECASE)
_CTRL = re.compile(r"[\x00-\x20\x7f-\x9f\u200b-\u200f\u2028\u2029\ufeff]+")
_META_OK = frozenset({"viewport", "description", "color-scheme", "theme-color", "author", "generator", "robots"})


def _url_ok(tag: str, name: str, value: str) -> bool:
    """`href` (a) : adresse http(s), ancre `#…` ou mailto ; `src` (img) : http(s) ou data:image/. Espaces et caractères de contrôle
    retirés avant le contrôle (le navigateur les ignore dans le schéma). Un schéma autre (javascript:, vbscript:, data: ailleurs…) : non."""
    v = _CTRL.sub("", value).lower()
    if not v:
        return False
    if tag == "a" and name == "href":
        return v.startswith("#") or v.startswith("mailto:") or bool(_ABS_URL.match(v))
    if tag == "img" and name == "src":
        return v.startswith("data:image/")
    return False


_CSS_ESC = re.compile(r"\\(?:([0-9a-fA-F]{1,6})[ \t\r\n\f]?|(.))", re.DOTALL)
_CSS_COMMENT = re.compile(r"/\*.*?\*/", re.DOTALL)
_CSS_URL = re.compile(r"url\(\s*(\"[^\"]*\"|'[^']*'|[^)]*)\s*\)", re.IGNORECASE)
_CSS_FUNC = re.compile(r"(?<![a-z-])(?:-webkit-)?(?:image-set|image|src|cross-fade|element|paint)\((?:[^()]|\([^()]*\))*\)",
                       re.IGNORECASE)
_CSS_FUNC_OPEN = re.compile(r"(?<![a-z-])(?:-webkit-)?(?:image-set|image|src|cross-fade|element|paint)\(", re.IGNORECASE)
_CSS_IMPORT = re.compile(r"@import\b[^;{}]*;?", re.IGNORECASE)
_CSS_FETCH = re.compile(r"@import|url\(", re.IGNORECASE)


def _css_decode(text: str) -> str:
    """Le texte comme le moteur CSS le lit : commentaires retirés, échappements décodés (`u\\72l(` est un `url(`)."""
    text = _CSS_COMMENT.sub("", text)

    def one(m: re.Match) -> str:
        if m.group(1):
            n = int(m.group(1), 16)
            return chr(n) if 0 < n < 0x110000 else "\ufffd"
        return m.group(2)
    return _CSS_ESC.sub(one, text)


def _css_clean(text: str) -> str:
    """Feuille ou déclaration sans RIEN qui parte chercher une ressource (24.12.2026) : `@import` neutralisé, `url(` gardé
    seulement vers `data:`, fonctions d'image (`image-set(`, `image(`, `src(`, `cross-fade(`, `element(`, `paint(`) rendues
    invalides. Un échappement CSS qui ne sert qu'à cacher l'un d'eux : la feuille entière est vidée (échec fermé)."""
    plain = _CSS_COMMENT.sub("", text)
    if "\\" in plain:
        decoded = _css_decode(text)
        if (_CSS_FETCH.search(decoded) or _CSS_FUNC_OPEN.search(decoded)) and not (_CSS_FETCH.search(plain) or _CSS_FUNC_OPEN.search(plain)):
            return ""

    def url(m: re.Match) -> str:
        inner = m.group(1).strip().strip("\"'").strip()
        return m.group(0) if _CTRL.sub("", inner).lower().startswith("data:") else "url()"
    plain = _CSS_IMPORT.sub("", plain)
    plain = _CSS_URL.sub(url, plain)
    plain = _CSS_FUNC.sub("none", plain)
    return _CSS_FUNC_OPEN.sub("none(", plain)  # une fonction mal fermée : rendue invalide


def _style_text(text: str) -> str:
    """Texte brut d'un `<style>` : `</style` et `<!--` neutralisés (le reste de la feuille ne peut plus fermer l'élément), puis
    aucune ressource externe (`_css_clean`)."""
    text = re.sub(r"</\s*style", "<\\/style", text, flags=re.IGNORECASE)
    return _css_clean(re.sub(r"<!--|-->", " ", text))


def _style_attr(value: str) -> str:
    return _css_clean(value.replace("\x00", ""))


class _PageClean(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.interactive = False
        self.form = False  # un formulaire ou un champ (retirés à la lecture)
        self.embed = False  # cadre, objet, SVG, média… (retirés à la lecture)
        self.skip = 0  # profondeur d'une balise retirée avec son contenu
        self.skip_tag = ""
        self.in_style = 0
        self.stack: list[str] = []

    def _attrs(self, tag: str, attrs: list) -> str:
        allowed = _GLOBAL_ATTRS | _TAG_ATTRS.get(tag, set())
        seen: set[str] = set()
        parts = []
        for name, value in attrs:
            n = (name or "").lower()
            if n.startswith("on"):
                self.interactive = True
                continue
            if n in seen:
                continue
            if n not in allowed and not n.startswith("aria-"):
                continue
            seen.add(n)
            if value is None and n not in ("href", "src", "style"):
                parts.append(f" {n}")  # attribut booléen (`open`, `reversed`, bandeau miroir) : tel quel
                continue
            v = "" if value is None else value
            if n in ("href", "src") and not _url_ok(tag, n, v):
                continue
            if n == "style":
                v = _style_attr(v)
            parts.append(f' {n}="{escape(v, quote=True)}"')
        return "".join(parts)

    def _open(self, tag: str, attrs: list, selfclose: bool) -> None:
        if self.skip:
            if tag == self.skip_tag and not selfclose:
                self.skip += 1
            return
        if tag == "script":
            self.interactive = True
        if tag in ("form", "input", "button", "select", "textarea"):
            self.form = True
        if tag in ("iframe", "frame", "frameset", "object", "embed", "portal", "fencedframe", "svg", "math", "video", "audio", "canvas",
                   "applet"):
            self.embed = True
        if tag in _DROP_WITH_CONTENT:
            if tag not in _VOID_DROPPED:
                self.skip, self.skip_tag = 1, tag
            return
        if tag not in _ALLOWED_TAGS:
            return  # balise inconnue : retirée, son texte reste (ré-échappé)
        if tag == "img":
            d = {(n or "").lower(): v for n, v in attrs}
            if not _CTRL.sub("", str(d.get("src") or "")).lower().startswith("data:image/"):
                alt = str(d.get("alt") or "")  # pas de requête : le texte alternatif à la place de l'image
                if alt:
                    self.out.append(escape(alt, quote=False))
                return
        if tag == "meta":
            d = {(n or "").lower(): v for n, v in attrs}
            if any(k in d for k in ("http-equiv", "itemprop", "property")):
                return
            if str(d.get("charset") or "").lower() in ("utf-8", "utf8") and "name" not in d:
                self.out.append('<meta charset="utf-8">')  # l'en-tête Content-Type fait foi ; toute autre valeur est retirée
                return
            if str(d.get("name") or "").lower() not in _META_OK:
                return
        self.out.append(f"<{tag}{self._attrs(tag, attrs)}>")
        if tag == "style":
            self.in_style += 1
        if tag not in _VOID_TAGS:
            self.stack.append(tag)

    def handle_starttag(self, tag: str, attrs: list) -> None:
        self._open(tag.lower(), attrs, False)

    def handle_startendtag(self, tag: str, attrs: list) -> None:
        tag = tag.lower()
        if tag in _DROP_WITH_CONTENT and tag not in _VOID_DROPPED:
            self._open(tag, attrs, False)  # `<iframe />` : pour le navigateur un cadre ouvert, la suite part avec lui (échec fermé)
        else:
            self._open(tag, attrs, True)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if self.skip:
            if tag == self.skip_tag:
                self.skip -= 1
            return
        if tag in _ALLOWED_TAGS and tag not in _VOID_TAGS and tag in self.stack:
            while self.stack:
                top = self.stack.pop()
                self.out.append(f"</{top}>")
                if top == "style":
                    self.in_style -= 1
                if top == tag:
                    break

    def handle_data(self, data: str) -> None:
        if self.skip:
            return
        self.out.append(_style_text(data) if self.in_style else escape(data, quote=False))

    # Jamais recopiés : commentaires (conditionnels compris), CDATA, déclarations, instructions de traitement.
    def handle_comment(self, data: str) -> None:
        return

    def handle_decl(self, decl: str) -> None:
        return

    def handle_pi(self, data: str) -> None:
        return

    def unknown_decl(self, data: str) -> None:
        return

    def finish(self) -> str:
        while self.stack:
            self.out.append(f"</{self.stack.pop()}>")
        return "".join(self.out)


# Texte GELÉ par HPC (clé `page.script_disabled`, 23.12.2026), le MÊME que celui du relais (`deploy/gateway/relay.py`) ;
# empreinte = sha256 de json.dumps({fr,en,de,it}, ensure_ascii=False, sort_keys=True, separators=(",", ":")), vérifiée par un
# test. Langue : `Accept-Language`, repli fr.
SCRIPT_NOTICE = {
    "fr": "Par sécurité, les éléments interactifs de cette page sont désactivés pour l'instant ; son contenu reste lisible.",
    "en": "For safety, the interactive parts of this page are disabled for now; its content stays readable.",
    "de": "Aus Sicherheitsgründen sind die interaktiven Elemente dieser Seite vorübergehend deaktiviert; ihr Inhalt bleibt lesbar.",
    "it": "Per sicurezza, gli elementi interattivi di questa pagina sono disattivati per ora; il contenuto resta leggibile.",
}
SCRIPT_NOTICE_FP = "03e2c770965bd3c3b31ecf13667411ee437d78dd9eb4fd4d3c5bd1cc5108c7f6"
_BODY_OPEN = re.compile(rb"<body\b[^>]*>", re.IGNORECASE)
_DOCTYPE_OPEN = re.compile(rb"<!doctype[^>]*>", re.IGNORECASE)


def notice_lang(accept_language: str | None) -> str:
    """La langue de la ligne : la première de l'en-tête `Accept-Language` qu'on a (fr, en, de, it), sinon fr."""
    for part in (accept_language or "").split(","):
        code = part.split(";")[0].strip().lower()[:2]
        if code in SCRIPT_NOTICE:
            return code
    return "fr"


def inert_page(content: bytes, accept_language: str | None = None, *, notice: bool = False) -> bytes:
    """`content` réécrit en liste blanche. Échec du parseur : une page vide (jamais l'original). `notice` : une page qui avait un
    `<script>` ou un attribut `on…` reçoit EN TÊTE (après `<body>`, sinon après le doctype) la ligne statique du texte gelé
    `SCRIPT_NOTICE`, dans la langue d'`accept_language` (même balise que le relais) ; une page sans script sort identique."""
    try:
        p = _PageClean()
        p.feed(content.decode("utf-8", errors="replace"))
        p.close()
        out = b"<!doctype html>" + p.finish().encode("utf-8")
    except Exception:  # noqa: BLE001 — une page qu'on ne sait pas lire ne part pas telle quelle
        return b""
    if not (notice and p.interactive):
        return out
    note = (f'<p data-nokker-notice dir="auto" style="margin:0;padding:8px 12px;font:14px/1.4 system-ui,sans-serif;'
            f'background:#fff4d6;color:#4a3b00;color-scheme:light;text-align:center">'
            f'{escape(SCRIPT_NOTICE[notice_lang(accept_language)])}</p>').encode()
    for rx in (_BODY_OPEN, _DOCTYPE_OPEN):
        m = rx.search(out)
        if m:
            return out[:m.end()] + note + out[m.end():]
    return note + out


# Textes vus du MODÈLE, gelés par HPC (23.12.2026, français seulement comme les descriptions d'outils ; empreinte = sha256 du JSON
# compact trié de {"fr": texte} : tests/unit/test_pages_model_texts.py). Ils décrivent CE QUE LE FILTRE ci-dessus laisse passer.
PAGE_TOOL_DESCRIPTION = (
    "Montre une page HTML du dossier de travail dans le chat (bulle « artefact », aperçu vivant) : un seul fichier .html "
    "autonome, qui reste privé. La page est servie sans script, sans formulaire, sans cadre, sans SVG ni canvas, sans audio ni "
    "vidéo, et sans aucun chargement réseau : écris-la pour qu'elle soit complète sans JavaScript, avec le CSS en ligne "
    "(<style> ou style=), les images en data:image/…, et sans lien vers d'autres fichiers (il serait retiré). Ses modifications "
    "suivantes mettent l'aperçu à jour d'elles-mêmes.")
PAGE_FILE_ERROR = "une page est un seul fichier .html (CSS en ligne, images en data:, sans script ni formulaire)"


def page_traits(content: bytes) -> dict[str, bool]:
    """Ce que la liste blanche retire d'une page, en booléens SEULEMENT (jamais un nom ni un bout de contenu) : `script` (un
    `<script>` ou un `on…`), `form` (formulaire ou champ), `embed` (cadre, objet, SVG, média). Page illisible : tout vrai."""
    try:
        p = _PageClean()
        p.feed(content.decode("utf-8", errors="replace"))
        p.close()
    except Exception:  # noqa: BLE001
        return {"script": True, "form": True, "embed": True}
    return {"script": p.interactive, "form": p.form, "embed": p.embed}


__all__ = ["PAGE_FILE_ERROR", "PAGE_TOOL_DESCRIPTION", "SCRIPT_NOTICE", "SCRIPT_NOTICE_FP", "inert_page", "notice_lang", "page_traits"]
