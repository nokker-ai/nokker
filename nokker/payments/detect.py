"""Détection d'une étape de paiement dans le navigateur (docs/PAYMENTS.md §2) — pur, sans état ni réseau.

Trois questions, posées par les portes (`nokker/payments/gates.py`) avant tout appel d'outil navigateur à effet :

- `card_field(label)` : ce champ est-il un champ de carte (numéro, CVV/CVC, expiration, titulaire, code 3-D Secure) ?
- `looks_like_pan(text)` : ce texte contient-il un numéro de carte (13 à 19 chiffres, clé de Luhn valide) ?
- `pay_button(label)` : ce bouton déclenche-t-il le paiement (« Payer », « Place order », « Zahlungspflichtig
  bestellen »…) ? Ajouter au panier, continuer, se connecter : non.

Et une quatrième pour les résultats d'outil (`checkout_page(text)`) : la page lue est-elle une page de paiement ?

Libellés comparés en minuscules, sans accents, espaces et tirets normalisés ; FR, DE, IT, EN. Un faux positif coûte une
carte « à payer » de trop (l'humain reprend la main) ; un faux négatif, au pire, un clic que le marchand bloquera de
toute façon sans numéro de carte, que l'agent ne saisit jamais.
"""
from __future__ import annotations

import bisect
import functools
import re
import unicodedata

# Champs de carte : numéro, code de sécurité, expiration, titulaire, 3-D Secure. Attributs `autocomplete` compris
# (`cc-number`, `cc-csc`, `cc-exp`, `cc-name`), tels qu'un instantané d'accessibilité ou un sélecteur les montre.
CARD_FIELD_TERMS = (
    # numéro
    "card number", "cardnumber", "card no", "numero de carte", "numero de la carte", "no de carte", "n de carte",
    "kartennummer", "numero della carta", "numero di carta", "numero carta", "cc number", "cc-number", "ccnumber",
    "credit card", "debit card", "carte de credit", "carte bancaire", "kreditkarte", "carta di credito",
    # code de sécurité
    "cvv", "cvc", "cvv2", "cvc2", "csc", "cc-csc", "security code", "code de securite", "cryptogramme",
    "sicherheitscode", "prufziffer", "prufnummer", "kartenprufnummer", "codice di sicurezza", "card verification",
    # expiration
    "expiry", "expiration date", "exp date", "expiration", "date d expiration", "valable jusqu", "ablaufdatum",
    "gultig bis", "gueltig bis", "scadenza", "cc-exp", "mm/yy", "mm / yy", "mm/aa", "mm / aa", "mm/jj", "mm / jj",
    # titulaire
    "cardholder", "card holder", "name on card", "titulaire de la carte", "nom sur la carte", "karteninhaber",
    "titolare della carta", "cc-name",
    # 3-D Secure et équivalents
    "3-d secure", "3d secure", "3ds", "verified by visa", "securecode", "mastercard id check", "visa secure",
    "safekey",
)

# Boutons qui DÉCLENCHENT le paiement (pas ceux qui y mènent : panier, livraison, connexion).
PAY_BUTTON_TERMS = (
    "payer", "payer maintenant", "pay", "pay now", "place order", "place your order", "complete purchase",
    "complete order", "submit payment", "confirm payment", "confirm and pay", "buy now", "passer la commande",
    "confirmer la commande", "commander et payer", "valider le paiement", "valider et payer", "confirmer le paiement",
    "acheter maintenant", "jetzt bezahlen", "bezahlen", "zahlungspflichtig bestellen",
    "jetzt kaufen", "kaufen", "bestellung abschicken", "kostenpflichtig bestellen", "paga", "paga ora", "acquista ora",
    "conferma ordine", "conferma il pagamento", "ordina e paga",
)

# Page de paiement : au moins un champ de carte, OU un bouton de paiement avec un mot de total/paiement.
_CHECKOUT_CONTEXT = ("checkout", "paiement", "payment", "zahlung", "kasse", "pagamento", "total", "montant",
                     "summe", "totale", "betrag")

_SPACES = re.compile(r"[\s_\-]+")
_NON_WORD = re.compile(r"[^0-9a-z/ ]+")


def normalize(text: str) -> str:
    """Minuscules, sans accents ni ponctuation (sauf « / »), espaces simples."""
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    text = text.replace("'", " ").replace("’", " ")
    text = _NON_WORD.sub(" ", _SPACES.sub(" ", text))
    return " ".join(text.split())


def _has_term(norm: str, terms: tuple[str, ...]) -> str | None:
    padded = f" {norm} "
    for term in terms:
        t = normalize(term)
        if t and f" {t} " in padded:
            return term
    return None


def card_field(label: str | None) -> str | None:
    """Le terme de carte trouvé dans `label`, ou None. Le tiret et le souligné valent une espace (`cc-number`)."""
    if not label:
        return None
    return _has_term(normalize(label), CARD_FIELD_TERMS)


def pay_button(label: str | None) -> str | None:
    """Le libellé de paiement trouvé dans `label`, ou None. « Pay » seul ou suivi d'un montant (« Pay CHF 12.90 »)
    compte ; « Payment method », « Add to cart », « Continuer » ne comptent pas."""
    if not label:
        return None
    norm = normalize(label)
    if norm.startswith(("ajouter", "add to", "in den warenkorb", "aggiungi", "mode de paiement", "payment method",
                        "zahlungsart", "metodo di pagamento", "moyen de paiement")):
        return None
    return _has_term(norm, PAY_BUTTON_TERMS)


_DIGIT_RUN = re.compile(r"(?<!\d)(?:\d(?:\.(?=\d{3})|[ \-\u00a0]{0,2})){12,19}(?!\d)")  # le point sépare des groupes de 3 chiffres ou plus : « …242.0 » est une décimale


def _luhn(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def _real_network(digits: str) -> bool:
    """Préfixe ET longueur d'un réseau de cartes réel : Visa (4 ; 13, 16, 19), Mastercard (51-55 et 2221-2720 ; 16), Amex (34, 37 ; 15), Diners (300-305, 36, 38 ; 14),
    JCB (3528-3589 ; 16-19), Discover (6011, 644-649, 65 ; 16-19), UnionPay (62 ; 16-19), Maestro (50, 56-69 ; 12-19). Avec la clé de Luhn, un identifiant
    quelconque de 16 chiffres (horodatage, colis, identifiant de message) n'est arrêté qu'une fois sur trente environ, pas une fois sur dix."""
    n, p2, p3, p4 = len(digits), int(digits[:2]), int(digits[:3]), int(digits[:4])
    if digits[0] == "4":
        return n in (13, 16, 19)
    if n == 16 and (51 <= p2 <= 55 or 2221 <= p4 <= 2720):
        return True
    if n == 15 and p2 in (34, 37):
        return True
    if n == 14 and (300 <= p3 <= 305 or p2 in (36, 38)):
        return True
    if 16 <= n <= 19 and (3528 <= p4 <= 3589 or p4 == 6011 or 644 <= p3 <= 649 or p2 in (65, 62)):
        return True
    return 12 <= n <= 19 and (p2 == 50 or 56 <= p2 <= 69)


# Longueur ISO 13616 par pays (code pays + clé + numéro de compte, sans espaces). Un pays inconnu de la table : toute longueur de 15 à 34 dont la clé mod 97 est juste.
_IBAN_LENGTH = {"CH": 21, "LI": 21, "DE": 22, "AT": 20, "FR": 27, "IT": 27, "GB": 22, "ES": 24, "NL": 18, "BE": 16, "LU": 20, "PT": 25, "IE": 22, "DK": 18,
                "SE": 24, "NO": 15, "FI": 18, "PL": 28, "CZ": 24, "SK": 24, "HU": 28, "GR": 27, "MC": 27, "SM": 27, "MT": 31, "CY": 28, "HR": 21, "SI": 19,
                "RO": 24, "BG": 22, "LT": 20, "LV": 21, "EE": 20, "IS": 26, "TR": 26, "AE": 23, "SA": 24}
_IBAN_START = re.compile(r"(?<![A-Za-z0-9])[A-Z]{2}\d{2}")


def _iban_at(text: str, i: int, length: int | None) -> tuple[int, str] | None:
    """Lit l'IBAN qui commence à `text[i]` : les caractères alphanumériques, avec UN séparateur (espace, insécable) entre eux au plus ; `length` caractères exactement
    (jamais un mot de plus). Rend (fin, IBAN compact) ou None."""
    got: list[str] = []
    j = i
    while j < len(text) and (length is None or len(got) < length):
        c = text[j]
        if c.isascii() and c.isalnum():
            got.append(c)
        elif c in " \u00a0" and got and j + 1 < len(text) and text[j + 1].isascii() and text[j + 1].isalnum():
            pass
        else:
            break
        j += 1
    return (j, "".join(got)) if got else None


@functools.lru_cache(maxsize=16)
def _valid_iban_spans(text: str) -> tuple[tuple[int, int], ...]:
    """Intervalles (début, fin) des IBAN VALIDES du texte (code pays, deux chiffres, longueur du pays, clé mod 97), calculés UNE fois par texte."""
    from nokker.redact.rules import iban_mod97

    out: list[tuple[int, int]] = []
    for m in _IBAN_START.finditer(text):
        country = m.group(0)[:2]
        length = _IBAN_LENGTH.get(country)
        for n in ([length] if length else range(15, 35)):
            got = _iban_at(text, m.start(), n)
            if got is None:
                continue
            stop, compact = got
            if len(compact) != n or (stop < len(text) and text[stop].isascii() and text[stop].isalnum()):
                continue
            if iban_mod97(compact):
                out.append((m.start(), stop))
                break
    return tuple(out)


def inside_valid_iban(text: str, start: int, end: int) -> bool:
    """Les chiffres `text[start:end]` font-ils partie d'un IBAN VALIDE ? Seuls ces chiffres-là sont écartés, jamais « tout ce qui suit deux lettres » ni un mot voisin."""
    while end > start and text[end - 1] in " -.\u00a0":  # la série de chiffres peut finir par son séparateur
        end -= 1
    while start < end and text[start] in " -.\u00a0":
        start += 1
    spans = _valid_iban_spans(text)
    k = bisect.bisect_right(spans, (start, 1 << 62))
    return any(s <= start and end <= e for s, e in spans[max(0, k - 3):k])


def is_card_number(digits: str) -> bool:
    """LA reconnaissance d'un numéro de carte, pour les chiffres seuls : 12 à 19 chiffres, préfixe et longueur d'un réseau réel, clé de Luhn. Utilisée par le refus
    (`looks_like_pan`) ET par le masquage du texte de la personne (`cardmask`) : un seul jugement."""
    return 12 <= len(digits) <= 19 and digits.isdigit() and _luhn(digits) and _real_network(digits)


_SEP = r"[ \-\u00a0.]"
# Formes de GROUPES d'une carte écrite à la main : 4-4-4-4, 4-6-5 (Amex), 4-6-4 (Diners), 4-4-4-4-3 (19 chiffres). Une série de groupes entiers est jugée seule : « 4111 1111 1111 1111 12/28 »,
# « facture 28 4111 … », « … 1111 123 » ne collent plus la date ou le numéro voisin au numéro (on jugerait 18 chiffres au lieu de 16).
_CARD_SHAPES = tuple(re.compile(rf"(?<![\d]){body}(?![\d])") for body in (
    rf"\d{{4}}{_SEP}\d{{4}}{_SEP}\d{{4}}{_SEP}\d{{4}}{_SEP}\d{{3}}", rf"\d{{4}}{_SEP}\d{{4}}{_SEP}\d{{4}}{_SEP}\d{{4}}",
    rf"\d{{4}}{_SEP}\d{{6}}{_SEP}\d{{5}}", rf"\d{{4}}{_SEP}\d{{6}}{_SEP}\d{{4}}", r"(?<![.\d])\d{13,19}(?!\.?\d|[eE][+-]?\d)"))


def card_shape_spans(text: str) -> list[tuple[int, int]]:
    """Les séries de groupes de la FORME d'une carte (4-4-4-4, 4-6-5, 4-6-4, 4-4-4-4-3) qui sont un numéro de carte (`is_card_number`) et hors d'un IBAN valide."""
    out: list[tuple[int, int]] = []
    for rx in _CARD_SHAPES:
        for m in rx.finditer(text):
            digits = re.sub(r"\D", "", m.group(0))
            if is_card_number(digits) and not inside_valid_iban(text, m.start(), m.end()):
                out.append((m.start(), m.end()))
    return out


def card_last4(text: str) -> str | None:
    """Les quatre derniers chiffres du premier numéro de carte de `text`, pris sur la SOUS-FORME reconnue (jamais sur une série qui déborde sur une date ou un code), ou None."""
    spans = sorted(card_shape_spans(text))
    if spans:
        return re.sub(r"\D", "", text[spans[0][0]:spans[0][1]])[-4:]
    for m in _DIGIT_RUN.finditer(text):
        if is_card_number(re.sub(r"\D", "", m.group(0))) and not inside_valid_iban(text, m.start(), m.end()):
            return re.sub(r"\D", "", m.group(0))[-4:]
    return None


def looks_like_pan(text: str | None) -> bool:
    """Vrai si `text` contient un numéro de carte plausible : 13 à 19 chiffres (espaces ou tirets permis entre eux),
    clé de Luhn valide. Un IBAN (lettres en tête) ou un numéro de suivi qui échoue à Luhn ne compte pas."""
    if not text:
        return False
    text = str(text)
    for m in _DIGIT_RUN.finditer(text):
        if inside_valid_iban(text, m.start(), m.end()):  # chiffres d'un VRAI IBAN (code pays, clé mod 97 juste) : pas une carte ; « voici 4242… » n'en est pas un
            continue
        digits = re.sub(r"\D", "", m.group(0))
        if is_card_number(digits):
            return True
    return bool(card_shape_spans(text))


def looks_like_secret_code(text: str | None) -> bool:
    """3 à 8 chiffres seuls : un CVV, un code 3-D Secure ou un code SMS — refusé dans un champ de carte."""
    return bool(text) and re.fullmatch(r"\s*\d{3,8}\s*", str(text)) is not None


_REF_LINE = re.compile(r"^\s*-?\s*(?P<label>.*?)\s*\[ref=(?P<ref>e\d+)\]", re.MULTILINE)


def refs_of(snapshot: str) -> dict[str, str]:
    """Références `eN` d'un instantané d'accessibilité → leur ligne (rôle et nom accessible), pour savoir ce qu'est
    `ref=e12` quand le modèle ne décrit pas l'élément (`element` absent)."""
    return {m.group("ref"): m.group("label")[:200] for m in _REF_LINE.finditer(snapshot or "")}


def checkout_page(text: str | None) -> bool:
    """Page de paiement : un champ de carte visible, ou un bouton de paiement près d'un mot de total/paiement."""
    if not text:
        return False
    norm = normalize(text[:200_000])
    if _has_term(norm, CARD_FIELD_TERMS):
        return True
    for line in str(text).splitlines():
        if pay_button(line.split("[ref=")[0]) and "button" in line.lower():
            return bool(_has_term(norm, _CHECKOUT_CONTEXT))
    return False


__all__ = ["CARD_FIELD_TERMS", "PAY_BUTTON_TERMS", "card_field", "checkout_page", "looks_like_pan",
           "looks_like_secret_code", "normalize", "pay_button", "refs_of"]
