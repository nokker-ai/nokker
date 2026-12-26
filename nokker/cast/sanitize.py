"""nokker/cast/sanitize.py — HTML du cadre d'aperçu `cast` RÉÉCRIT en liste blanche : rien du HTML reçu n'est recopié.

L'aperçu (`GET /v1/cast/{id}/frame`, et `bubble_state["html"]`) est servi sous une CSP sans scripts (`service.FRAME_CSP`,
directive `sandbox` sans `allow-scripts`) ; en plus, aucune balise ni aucun attribut ne doit faire partir une requête (HTTP
ou DNS) à l'ouverture. `html.parser` ne sert qu'à DÉCOUPER : la page est ré-émise balise par balise d'après une liste de
balises et d'attributs PERMIS (même logique que le filtre des pages privées, politique propre au cast) :

- un seul doctype, écrit ici ; commentaires (conditionnels compris), CDATA, déclarations, instructions : jamais recopiés ;
- tout texte est ré-échappé ; les NUL de l'entrée sont retirés ;
- retirés AVEC leur contenu : `script`, cadres, `object`/`embed`/`applet`, `template`, `noscript`, `math`, `textarea`…,
  et (balise seule) `meta`/`base`/`link` (le jeu de caractères vient de l'en-tête) ; balise inconnue : retirée, son texte
  reste ;
- attributs permis PAR BALISE ; `href` (a) : ancre `#…` seulement ; `src` (img) : `data:image/` seulement, sinon le texte
  alternatif à la place de l'image ; tout autre attribut dont la valeur porte une adresse (`//`, `http:`…) : retiré ;
- SVG (le diagramme de `render.sanitize_svg`) : éléments de dessin seulement, attributs de présentation, `url(#…)` local
  seulement ; `<style>` sous `<svg>` retiré avec son contenu (le navigateur le lit comme du balisage, pas comme du texte) ;
- CSS (`<style>` et `style=`) : `@import` retiré, `url(...)` qui n'est pas `data:` remplacé par `none`, fonctions d'image
  (`image-set(`…) rendues invalides ; un `url(` / `@import` caché par un échappement CSS vide la feuille ; `</style` et
  `<!--` neutralisés dans `<style>` ; une adresse ou un `url(` restant après nettoyage vide la feuille (échec fermé) ;
- balise mal fermée : comme le navigateur (`<iframe/>` ou `<style/>` ouvrent l'élément, la suite part avec lui) ; une
  erreur du parseur rend une chaîne vide, jamais l'original.

La casse et les entités ne changent rien : le parseur met les noms en minuscules et décode les valeurs avant le contrôle.
Filtrer deux fois donne la même sortie (la bulle est déjà filtrée quand le cadre la refiltre).
"""
from __future__ import annotations

import re
from html import escape
from html.parser import HTMLParser

_HTML_TAGS = frozenset({
    "html", "head", "body", "title", "style",
    "h1", "h2", "h3", "h4", "h5", "h6", "p", "div", "span", "section", "article", "header", "footer", "nav", "main", "aside",
    "address", "blockquote", "pre", "code", "kbd", "samp", "var", "em", "strong", "b", "i", "u", "s", "small", "sub", "sup",
    "mark", "abbr", "cite", "q", "time", "del", "ins", "br", "hr", "wbr", "ul", "ol", "li", "dl", "dt", "dd",
    "table", "caption", "colgroup", "col", "thead", "tbody", "tfoot", "tr", "th", "td",
    "figure", "figcaption", "details", "summary", "a", "img", "svg",
})
_VOID_TAGS = frozenset({"br", "hr", "wbr", "col", "img"})
# Éléments de dessin permis SOUS `<svg>` (ceux de `render._SVG_OK`, en minuscules comme les rend le parseur ; le navigateur
# rétablit la casse). Ni `a`, `use`, `image`, `foreignobject`, `animate`, `set`, `style`, `script`, `filter`.
_SVG_TAGS = frozenset({
    "svg", "g", "path", "rect", "circle", "ellipse", "line", "polyline", "polygon", "text", "tspan", "title", "desc",
    "defs", "lineargradient", "radialgradient", "stop", "marker", "clippath", "mask", "pattern", "symbol"})
_SVG_ATTRS = frozenset({
    "id", "class", "style", "role",
    "x", "y", "x1", "y1", "x2", "y2", "cx", "cy", "r", "rx", "ry", "fx", "fy", "fr", "width", "height", "d", "points",
    "transform", "viewbox", "preserveaspectratio", "fill", "fill-opacity", "fill-rule", "stroke", "stroke-width",
    "stroke-opacity", "stroke-dasharray", "stroke-dashoffset", "stroke-linecap", "stroke-linejoin", "stroke-miterlimit",
    "opacity", "font-family", "font-size", "font-weight", "font-style", "text-anchor", "dominant-baseline",
    "alignment-baseline", "baseline-shift", "letter-spacing", "word-spacing", "text-decoration", "dx", "dy", "rotate",
    "textlength", "lengthadjust", "offset", "stop-color", "stop-opacity", "gradientunits", "gradienttransform",
    "spreadmethod", "markerwidth", "markerheight", "markerunits", "refx", "refy", "orient", "marker-start", "marker-mid",
    "marker-end", "clip-path", "clippathunits", "clip-rule", "mask", "maskunits", "maskcontentunits", "patternunits",
    "patterncontentunits", "patterntransform", "visibility", "display", "color", "vector-effect", "shape-rendering",
    "text-rendering", "paint-order", "pathlength", "version"})
# Retirées AVEC leur contenu (le texte qu'elles portent n'est pas du texte de page, ou le navigateur le lit autrement).
_DROP_WITH_CONTENT = frozenset({
    "script", "iframe", "frameset", "frame", "object", "embed", "portal", "fencedframe", "math", "template", "noscript",
    "noframes", "noembed", "textarea", "xmp", "plaintext", "select", "applet", "audio", "video", "canvas", "meta",
    "base", "link", "input", "source", "track", "param", "area", "image", "keygen"})
_VOID_DROPPED = frozenset({"frame", "embed", "meta", "base", "link", "input", "source", "track", "param", "area",
                           "image", "keygen"})  # sans fin : la balise seule
_GLOBAL_ATTRS = frozenset({"class", "id", "title", "lang", "dir", "style", "role", "hidden"})
_TAG_ATTRS = {
    "a": {"href"}, "img": {"src", "alt", "width", "height"}, "td": {"colspan", "rowspan", "width", "headers", "align"},
    "th": {"colspan", "rowspan", "width", "scope", "headers", "align"}, "col": {"span", "width"}, "colgroup": {"span"},
    "ol": {"start", "type", "reversed"}, "li": {"value"}, "time": {"datetime"}, "del": {"datetime"}, "ins": {"datetime"},
    "details": {"open"}, "table": {"width", "align", "border", "cellpadding", "cellspacing"}, "tbody": {"align", "valign"},
    "tr": {"align"}, "p": {"align"}, "div": {"align"},
}
_DATA_ATTR = re.compile(r"data-[a-z0-9][a-z0-9_.-]*\Z")  # `data-*` : inertes sans script (`data-interval` de la page)
_ARIA_ATTR = re.compile(r"aria-[a-z]+\Z")
_CTRL = re.compile(r"[\x00-\x20\x7f-\x9f\u200b-\u200f\u2028\u2029\ufeff]+")
_ADDRESS = re.compile(r"(?i)(?:^|[^a-z0-9])(?:https?:|//|ftp:|ws:|wss:)")
_SVG_REF = re.compile(r"(?i)url\(\s*['\"]?#[A-Za-z0-9_.:-]*['\"]?\s*\)")

_CSS_ESC = re.compile(r"\\(?:([0-9a-fA-F]{1,6})[ \t\r\n\f]?|(.))", re.DOTALL)
_CSS_COMMENT = re.compile(r"/\*.*?(?:\*/|\Z)", re.DOTALL)  # non fermé : jusqu'à la fin, comme le moteur CSS
_CSS_URL = re.compile(r"url\(\s*(\"[^\"]*\"|'[^']*'|[^)]*)\s*\)", re.IGNORECASE)
_CSS_FUNC = re.compile(r"(?<![a-z-])(?:-webkit-)?(?:image-set|image|src|cross-fade|element|paint)\((?:[^()]|\([^()]*\))*\)",
                       re.IGNORECASE)
_CSS_FUNC_OPEN = re.compile(r"(?<![a-z-])(?:-webkit-)?(?:image-set|image|src|cross-fade|element|paint)\(", re.IGNORECASE)
_CSS_IMPORT = re.compile(r"@import\b[^;{}]*;?", re.IGNORECASE)
_CSS_FETCH = re.compile(r"@import|url\(", re.IGNORECASE)
_CSS_LEFT = re.compile(r"(?i)@import|url\(\s*['\"]?\s*(?!data:)")  # ce qui ne doit plus rester après nettoyage


def _css_decode(text: str) -> str:
    """Le texte comme le moteur CSS le lit : échappements décodés (`u\\72l(` est un `url(`)."""
    def one(m: re.Match) -> str:
        if m.group(1):
            n = int(m.group(1), 16)
            return chr(n) if 0 < n < 0x110000 else "\ufffd"
        return m.group(2)
    return _CSS_ESC.sub(one, text)


def _fetch_count(text: str) -> int:
    return len(_CSS_FETCH.findall(text)) + len(_CSS_FUNC_OPEN.findall(text))


def _css_clean(text: str) -> str:
    """Feuille ou déclaration sans RIEN qui parte chercher une ressource. Un échappement qui fait apparaître un `url(`, un
    `@import` ou une fonction d'image de plus que dans le texte brut : la feuille entière est vidée (échec fermé)."""
    plain = _CSS_COMMENT.sub("", text)
    if "\\" in plain and _fetch_count(_css_decode(plain)) != _fetch_count(plain):
        return ""

    def url(m: re.Match) -> str:
        inner = m.group(1).strip().strip("\"'").strip()
        return m.group(0) if _CTRL.sub("", inner).lower().startswith("data:") else "none"
    out = _CSS_IMPORT.sub("", plain)
    out = _CSS_URL.sub(url, out)
    out = _CSS_FUNC.sub("none", out)
    out = _CSS_FUNC_OPEN.sub("none(", out)  # une fonction mal fermée : rendue invalide
    if _CSS_LEFT.search(out) or _ADDRESS.search(_CTRL.sub("", _CSS_URL.sub("", out))):
        return ""  # `url(` non fermé, adresse hors d'un `url(data:…)` : rien plutôt qu'une feuille douteuse
    return out


def _style_text(text: str) -> str:
    """Texte brut d'un `<style>` : `</style` et `<!--` neutralisés (la feuille ne peut plus fermer l'élément), puis aucune
    ressource externe (`_css_clean`)."""
    text = re.sub(r"</\s*style", r"<\\/style", text, flags=re.IGNORECASE)
    return _css_clean(re.sub(r"<!--|-->", " ", text))


def _url_ok(tag: str, name: str, value: str) -> bool:
    """`href` (a) : ancre `#…` seulement (l'aperçu ne mène nulle part) ; `src` (img) : `data:image/`. Espaces et caractères
    de contrôle retirés avant le contrôle (le navigateur les ignore dans le schéma)."""
    v = _CTRL.sub("", value).lower()
    if tag == "a" and name == "href":
        return v.startswith("#")
    if tag == "img" and name == "src":
        return v.startswith("data:image/")
    return False


class _Inert(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.skip = 0  # profondeur d'une balise retirée avec son contenu
        self.skip_tag = ""
        self.stack: list[str] = []  # balises ouvertes ré-émises (fermées ici, jamais par le HTML reçu)
        self.style: list[str] | None = None  # texte du `<style>` ouvert, nettoyé d'un bloc à sa fermeture

    def _in_svg(self) -> bool:
        return "svg" in self.stack

    def _attrs(self, tag: str, attrs: list, svg: bool) -> str:
        allowed = _SVG_ATTRS if svg else (_GLOBAL_ATTRS | _TAG_ATTRS.get(tag, set()))
        seen: set[str] = set()
        parts = []
        for name, value in attrs:
            n = (name or "").lower()
            if n in seen or n.startswith("on"):
                continue
            if n not in allowed and not _ARIA_ATTR.match(n) and not (not svg and _DATA_ATTR.match(n)):
                continue
            seen.add(n)  # le premier compte, comme pour le navigateur
            if value is None:
                if n not in ("href", "src", "style"):
                    parts.append(f" {n}")  # attribut booléen (`open`, `reversed`, `hidden`) : tel quel
                continue
            v = value
            if n in ("href", "src"):
                if not _url_ok(tag, n, v):
                    continue
            elif n == "style":
                v = _css_clean(v)
                if not v:
                    continue
            else:
                flat = _CTRL.sub("", v)
                if _ADDRESS.search(flat):
                    continue  # filet : aucune adresse dans un attribut qui n'en attend pas
                if "url(" in flat.lower() and not (svg and "url(" not in _SVG_REF.sub("", flat).lower()):
                    continue  # SVG : `url(#id)` local seulement ; ailleurs : jamais
            parts.append(f' {n}="{escape(v, quote=True)}"')
        return "".join(parts)

    def _open(self, tag: str, attrs: list, selfclose: bool) -> None:
        if self.skip:
            if tag == self.skip_tag and not selfclose:
                self.skip += 1
            return
        svg = self._in_svg()
        if tag in _DROP_WITH_CONTENT or (tag == "style" and (svg or selfclose)):
            # `<style>` sous `<svg>` : le navigateur lit son contenu comme du balisage ; `<style/>` : il ouvre l'élément
            # quand html.parser ne le fait pas. Dans les deux cas : retiré avec ce qui suit, jusqu'à sa fin.
            if tag not in _VOID_DROPPED:
                self.skip, self.skip_tag = 1, tag
            return
        if tag not in (_SVG_TAGS if svg else _HTML_TAGS):
            return  # balise inconnue (ou HTML sous `<svg>`) : retirée, son texte reste (ré-échappé)
        if tag == "img":
            d = {(n or "").lower(): v for n, v in attrs}
            if not _CTRL.sub("", str(d.get("src") or "")).lower().startswith("data:image/"):
                alt = str(d.get("alt") or "")  # pas de requête : le texte alternatif à la place de l'image
                if alt:
                    self.out.append(escape(alt, quote=False))
                return
        self.out.append(f"<{tag}{self._attrs(tag, attrs, svg or tag == 'svg')}>")
        if tag in _VOID_TAGS:
            return
        self.stack.append(tag)
        if tag == "style":
            self.style = []
        if selfclose:
            self._close(tag)  # SVG : `<rect/>` est un élément vide, ré-émis ouvert puis fermé

    def _close(self, tag: str) -> None:
        while self.stack:
            top = self.stack.pop()
            if top == "style" and self.style is not None:
                self.out.append(_style_text("".join(self.style)))
                self.style = None
            self.out.append(f"</{top}>")
            if top == tag:
                break

    def handle_starttag(self, tag: str, attrs: list) -> None:
        self._open(tag.lower(), attrs, False)

    def handle_startendtag(self, tag: str, attrs: list) -> None:
        tag = tag.lower()
        if tag == "style":
            self._open(tag, attrs, True)  # `<style/>` : retiré avec la suite (voir `_open`)
        elif self._in_svg() or tag == "svg":
            self._open(tag, attrs, tag not in _DROP_WITH_CONTENT)  # SVG : la barre finale ferme l'élément
        else:
            # HTML : la barre finale est ignorée par le navigateur — `<p/>` ouvre un paragraphe, `<iframe />` un cadre
            # dont la suite fait partie (échec fermé).
            self._open(tag, attrs, False)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if self.skip:
            if tag == self.skip_tag:
                self.skip -= 1
            return
        if tag in self.stack:
            self._close(tag)

    def handle_data(self, data: str) -> None:
        if self.skip:
            return
        if self.style is not None:
            self.style.append(data)
        else:
            self.out.append(escape(data, quote=False))

    # Jamais recopiés : commentaires (conditionnels compris), CDATA, déclarations (doctype compris), instructions.
    def handle_comment(self, data: str) -> None:
        return

    def handle_decl(self, decl: str) -> None:
        return

    def handle_pi(self, data: str) -> None:
        return

    def unknown_decl(self, data: str) -> None:
        return

    def finish(self) -> str:
        if self.stack:
            self._close(self.stack[0])
        return "".join(self.out)


def inert_html(source: str) -> str:
    """HTML réécrit en liste blanche, sans rien qui fasse une requête à l'ouverture (voir l'en-tête du module). Pure et
    idempotente. Échec du parseur : une chaîne vide (jamais l'original)."""
    try:
        p = _Inert()
        p.feed((source or "").replace("\x00", ""))
        p.close()
        return "<!doctype html>" + p.finish()
    except Exception:  # noqa: BLE001 — une page qu'on ne sait pas lire ne part pas telle quelle
        return ""


__all__ = ["inert_html"]
