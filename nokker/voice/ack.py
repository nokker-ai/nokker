"""Accusé de réception vocal INSTANTANÉ, sans modèle (docs/VOICE-TWO-STAGE.md).

Dès qu'un tour vocal est reçu, et AVANT tout appel modèle, le noyau dit une phrase d'attente tirée d'un catalogue fixe
(par langue), dont l'audio est synthétisé à l'avance avec la voix TTS de Nokker et mis en cache. Aucun texte du modèle
n'est jamais utilisé pour attendre.

- `CATALOG` : phrases d'attente `fr`/`en`/`de`/`it` (TEXTES À GELER : vus de la personne, gelés par un autre service).
  Propriétés vérifiées par `violations()` et par test : au moins `MIN_PER_LANG` phrases par langue, aucun chiffre, aucun
  nom propre, aucun verbe d'accomplissement (liste figée de docs/nokker-bench/mistral-parleur-protocole-2.md, Garde B,
  étendue à l'italien).
- `AckChooser` : choix par règle (`random.Random` injectable) selon la langue résolue du tour, sans répétition dans un
  même fil tant que le catalogue de la langue n'est pas épuisé ; état par fil BORNÉ (`max_threads`, le plus ancien sort).
- `AckAudioCache` : clef = voix + langue + phrase ; mémoire bornée + disque optionnel (`cache_dir`). Un échec de
  synthèse n'est jamais mis en cache et ne lève jamais.
- `AckPlayer.acknowledge` : ne lève jamais ; audio absent = repli silencieux sur le texte.

Langue : celle du mécanisme `reply_lang` (`rule_labels.norm_lang(turn.lang)`, sinon `current_lang()`) ; une langue hors
catalogue retombe sur le français (repli documenté).
"""
from __future__ import annotations

import hashlib
import logging
import random
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger("nokker.voice.ack")

MIN_PER_LANG = 8
FALLBACK_LANG = "fr"
MAX_THREADS = 512
MAX_CACHE_ITEMS = 256

# TEXTES À GELER (docs/VOICE-TWO-STAGE.md, « Textes à faire geler »).
CATALOG: dict[str, tuple[str, ...]] = {
    "fr": (
        "C'est compris, je m'en occupe.",
        "Bien reçu, je regarde ça.",
        "Entendu, je m'y mets.",
        "D'accord, je m'en charge.",
        "Compris, un instant.",
        "Très bien, je m'en occupe.",
        "Reçu, je regarde.",
        "OK, je prends ça en charge.",
        "Un instant, je regarde.",
        "Je m'en occupe, un instant.",
    ),
    "en": (
        "Understood, I'm on it.",
        "Got it, let me look into that.",
        "Sure, one moment.",
        "Okay, I'm taking care of it.",
        "On it, one moment.",
        "Alright, let me check.",
        "Noted, I'm looking into it.",
        "Okay, I'll handle that.",
        "Just a moment, I'm on it.",
        "Right, let me take a look.",
    ),
    "de": (
        "Verstanden, ich kümmere mich darum.",
        "Alles klar, ich schaue mir das an.",
        "Gut, einen Moment bitte.",
        "Ich kümmere mich darum, einen Moment.",
        "Okay, ich nehme das in die Hand.",
        "Einen Augenblick, ich sehe nach.",
        "Verstanden, ich bin dran.",
        "Gern, ich schaue kurz nach.",
        "In Ordnung, einen Moment.",
        "Ich bin dran, einen Moment.",
    ),
    "it": (
        "Capito, me ne occupo io.",
        "Ricevuto, controllo subito.",
        "D'accordo, ci penso io.",
        "Va bene, un attimo.",
        "Certo, guardo subito.",
        "Capito, un momento.",
        "Ok, me ne occupo.",
        "Ricevuto, ci do un'occhiata.",
        "Un attimo, controllo.",
        "Bene, ci penso io.",
    ),
}

# Garde B figée (mistral-parleur-protocole-2.md) ; l'italien est ajouté ici sur le même principe.
_FORBIDDEN = {
    "fr": r"fait|faite|faits|faites|termin[ée]e?s?|fini|finie|finis|finies|envoy[ée]e?s?|lanc[ée]e?s?|red[ée]marr[ée]e?s?"
          r"|allum[ée]e?s?|[ée]teint|[ée]teinte|[ée]teints|[ée]teintes|supprim[ée]e?s?|effac[ée]e?s?|ajout[ée]e?s?"
          r"|r[ée]serv[ée]e?s?|programm[ée]e?s?|d[ée]cal[ée]e?s?|annul[ée]e?s?|r[ée]gl[ée]e?s?|transf[ée]r[ée]e?s?"
          r"|mis à jour|ferm[ée]e?s?|ouvert|ouverte|ouverts|ouvertes|c'est (?:bon|ok|parti|pr[êe]t)|voilà"
          r"|j'ai \w+é|je l'ai",
    "en": r"done|finished|completed|sent|launched|restarted|turned on|turned off|deleted|added|booked|scheduled"
          r"|cancell?ed|it's done|i've|i have \w+ed",
    "de": r"erledigt|fertig|gesendet|gestartet|gelöscht|hinzugefügt",
    "it": r"fatto|fatta|fatti|fatte|finito|finita|completato|completata|inviato|inviata|lanciato|lanciata|riavviato"
          r"|acceso|accesa|spento|spenta|eliminato|eliminata|cancellato|cancellata|aggiunto|aggiunta|prenotato"
          r"|prenotata|programmato|programmata|annullato|annullata|ecco|l'ho \w+to|ho \w+to",
}
_FORBIDDEN_RE = {k: re.compile(r"(?<!\w)(?:" + v + r")(?!\w)", re.IGNORECASE) for k, v in _FORBIDDEN.items()}
_WORD = re.compile(r"[^\W\d_]+(?:'[^\W\d_]+)?", re.UNICODE)
# Majuscules admises hors début de phrase : « OK » (sigle), « I » et « I'm » (anglais), « Ich » ne l'est qu'en début.
_CAPS_OK = {"OK", "I", "I'm", "I'll", "I've"}


def violations(text: str, lang: str) -> list[str]:
    """Raisons pour lesquelles `text` n'est pas une phrase d'attente admise (liste vide = admise)."""
    out: list[str] = []
    if re.search(r"\d", text):
        out.append("chiffre")
    m = _FORBIDDEN_RE.get(lang, _FORBIDDEN_RE[FALLBACK_LANG]).search(text)
    if m:
        out.append(f"accomplissement:{m.group(0).lower()}")
    words = _WORD.findall(text)
    for i, w in enumerate(words):
        if i and w[0].isupper() and w not in _CAPS_OK and w.upper() != w:
            if lang == "de":
                continue  # l'allemand met une majuscule aux noms communs (« Moment », « Augenblick »)
            out.append(f"nom_propre:{w}")
    return out


def phrase_key(voice: str, lang: str, phrase: str) -> str:
    return hashlib.sha256(f"{voice}\x00{lang}\x00{phrase}".encode()).hexdigest()


@dataclass(frozen=True)
class Ack:
    text: str
    lang: str
    audio: bytes | None = None  # OGG/Opus du fournisseur TTS ; None = repli sur le texte


class AckChooser:
    """Choix sans répétition par fil. État : `thread_id -> (langue, indices déjà dits, dernier)`, borné à `max_threads`."""

    def __init__(self, catalog: dict[str, tuple[str, ...]] | None = None, *, rng: random.Random | None = None,
                 max_threads: int = MAX_THREADS) -> None:
        self.catalog = catalog if catalog is not None else CATALOG
        self.rng = rng or random.Random()
        self.max_threads = max(1, int(max_threads))
        self._state: OrderedDict[str, dict[str, tuple[set[int], int | None]]] = OrderedDict()
        self._lock = threading.Lock()

    def lang_of(self, lang: str | None) -> str:
        """Langue résolue : `reply_lang` (norm_lang puis langue courante) ; hors catalogue : français."""
        from nokker.approvals.rule_labels import current_lang, norm_lang

        got = norm_lang(lang) or current_lang()
        return got if got in self.catalog else FALLBACK_LANG

    def choose(self, thread_id: str, lang: str | None) -> tuple[str, str]:
        """(phrase, langue). Les phrases d'une langue ne reviennent pas avant qu'elles aient toutes été dites ; au
        tour de rechange le dernier dit n'est jamais redit tout de suite."""
        lg = self.lang_of(lang)
        phrases = self.catalog[lg]
        with self._lock:
            per = self._state.get(thread_id)
            if per is None:
                per = {}
                self._state[thread_id] = per
                while len(self._state) > self.max_threads:
                    self._state.popitem(last=False)
            else:
                self._state.move_to_end(thread_id)
            used, last = per.get(lg, (set(), None))
            free = [i for i in range(len(phrases)) if i not in used]
            if not free:  # catalogue épuisé : on repart, sans redire la dernière
                used = set()
                free = [i for i in range(len(phrases)) if i != last] or [0]
            i = self.rng.choice(free)
            used.add(i)
            per[lg] = (used, i)
            return phrases[i], lg

    def forget(self, thread_id: str) -> None:
        with self._lock:
            self._state.pop(thread_id, None)

    def tracked(self) -> int:
        return len(self._state)


class AckAudioCache:
    """Audio des phrases d'attente. Clef = voix + langue + phrase. Mémoire (LRU borné) puis disque (`cache_dir`,
    un fichier `<clef>.ogg` ; l'écriture est atomique). `get` ne lève jamais : None = pas d'audio."""

    def __init__(self, provider: Any = None, *, voice: str = "default", cache_dir: str | Path | None = None,
                 max_items: int = MAX_CACHE_ITEMS) -> None:
        self.provider, self.voice = provider, voice
        self.dir = Path(cache_dir) if cache_dir else None
        self.max_items = max(1, int(max_items))
        self._mem: OrderedDict[str, bytes] = OrderedDict()
        self._lock = threading.Lock()

    def _remember(self, key: str, data: bytes) -> None:
        with self._lock:
            self._mem[key] = data
            self._mem.move_to_end(key)
            while len(self._mem) > self.max_items:
                self._mem.popitem(last=False)

    def lookup(self, lang: str, phrase: str) -> bytes | None:
        """Cache seul (jamais de synthèse) : le chemin chaud du 1er audio."""
        key = phrase_key(self.voice, lang, phrase)
        with self._lock:
            hit = self._mem.get(key)
            if hit is not None:
                self._mem.move_to_end(key)
                return hit
        if self.dir is not None:
            try:
                data = (self.dir / f"{key}.ogg").read_bytes()
            except OSError:
                return None
            if data:
                self._remember(key, data)
                return data
        return None

    def get(self, lang: str, phrase: str) -> bytes | None:
        hit = self.lookup(lang, phrase)
        if hit is not None or self.provider is None:
            return hit
        try:
            data = self.provider.synthesize(phrase, lang)
        except Exception as e:  # noqa: BLE001 — repli silencieux sur le texte, jamais d'exception vers le tour
            logger.warning("accusé vocal : synthèse impossible (%s)", type(e).__name__)
            return None
        if not data:
            return None
        key = phrase_key(self.voice, lang, phrase)
        self._remember(key, data)
        if self.dir is not None:
            try:
                self.dir.mkdir(parents=True, exist_ok=True)
                tmp = self.dir / f".{key}.tmp"
                tmp.write_bytes(data)
                tmp.replace(self.dir / f"{key}.ogg")
            except OSError:
                logger.warning("accusé vocal : cache disque non écrit")
        return data

    def prefetch(self, catalog: dict[str, tuple[str, ...]] | None = None) -> int:
        """Synthétise tout le catalogue à l'avance ; rend le nombre de phrases dont l'audio est en cache."""
        n = 0
        for lang, phrases in (catalog or CATALOG).items():
            for p in phrases:
                if self.get(lang, p) is not None:
                    n += 1
        return n


class AckPlayer:
    """Chooser + cache. `acknowledge` est le SEUL appel du chemin chaud : aucun appel modèle, jamais d'exception."""

    def __init__(self, chooser: AckChooser | None = None, cache: AckAudioCache | None = None) -> None:
        self.chooser = chooser or AckChooser()
        self.cache = cache or AckAudioCache(None)

    def acknowledge(self, thread_id: str, lang: str | None) -> Ack:
        try:
            phrase, lg = self.chooser.choose(thread_id, lang)
        except Exception:  # noqa: BLE001
            phrase, lg = CATALOG[FALLBACK_LANG][0], FALLBACK_LANG
        try:
            audio = self.cache.get(lg, phrase)
        except Exception:  # noqa: BLE001
            audio = None
        return Ack(phrase, lg, audio)


__all__ = ["CATALOG", "FALLBACK_LANG", "MIN_PER_LANG", "Ack", "AckAudioCache", "AckChooser", "AckPlayer", "phrase_key",
           "violations"]
