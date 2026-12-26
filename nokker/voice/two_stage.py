"""Voix en deux temps : accusé instantané sans modèle, puis le PARLEUR reformule le résultat du PENSEUR.

Chaîne d'un tour vocal (drapeau `voice.two_stage.enabled`, éteint par défaut ; éteint, rien de ce module n'est construit
ni appelé) :
  1. `AckPlayer.acknowledge` : phrase du catalogue + audio en cache, émis AVANT tout appel modèle ;
  2. le penseur = le tour modèle normal (`think()`), lancé après l'émission, dans un fil ;
  3. sans résultat au bout de `wait_s` secondes : UNE 2e phrase d'attente du catalogue (jamais un texte du modèle) ;
  4. le parleur (palier `tier`, défaut ship, sans préfixe bêta) reçoit le prompt `prompts/parleur-a2.md` (TEXTE À GELER) et
     la demande suivie du bloc `[Résultat du penseur]` ; il n'est JAMAIS appelé sans ce bloc (rien rendu par le penseur :
     rien n'est dit de plus). Parleur en échec ou vide : le texte du penseur est dit tel quel (chemin existant).
"""
from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from nokker.voice.ack import Ack, AckAudioCache, AckChooser, AckPlayer

logger = logging.getLogger("nokker.voice.two_stage")

DEFAULT_WAIT_S = 6.0
# Plafond de sortie du parleur : un modèle qui raisonne d'abord (non coupable, ≈ 130 jetons p50, ≈ 205 p95 en effort low)
# rendrait un contenu VIDE sous un plafond trop bas ; 4000 laisse la place au raisonnement ET à 1-2 phrases.
DEFAULT_MAX_TOKENS = 4000
PROMPT_FILE = Path(__file__).resolve().parent.parent / "prompts" / "parleur-a2.md"
RESULT_OPEN, RESULT_CLOSE = "[Résultat du penseur]", "[/Résultat du penseur]"  # TEXTE À GELER (balises du prompt A2)
MAX_RESULT_CHARS = 4000


def load_prompt(path: Path = PROMPT_FILE) -> str:
    return path.read_text(encoding="utf-8").strip()


def speaker_messages(prompt: str, user_text: str, result: str | None) -> list[dict[str, Any]]:
    """Messages du parleur. `result` None : pas de bloc (le prompt ne laisse alors qu'un accusé)."""
    content = user_text
    if result is not None:
        content = f"{user_text}\n\n{RESULT_OPEN}\n{result[:MAX_RESULT_CHARS]}\n{RESULT_CLOSE}".strip()
    return [{"role": "system", "content": prompt}, {"role": "user", "content": content}]


@dataclass
class Settings:
    enabled: bool = False
    wait_s: float = DEFAULT_WAIT_S
    tier: str = "ship"
    cache_dir: str | None = None
    prefetch: bool = False
    max_tokens: int = DEFAULT_MAX_TOKENS

    @classmethod
    def from_config(cls, raw: dict[str, Any] | None) -> Settings:
        c = ((raw or {}).get("two_stage") or {}) if isinstance(raw, dict) else {}
        try:
            wait = float(c.get("wait_s", DEFAULT_WAIT_S))
        except (TypeError, ValueError):
            wait = DEFAULT_WAIT_S
        try:
            mt = int(c.get("max_tokens", DEFAULT_MAX_TOKENS))
        except (TypeError, ValueError):
            mt = DEFAULT_MAX_TOKENS
        return cls(enabled=bool(c.get("enabled", False)), wait_s=wait if wait > 0 else DEFAULT_WAIT_S,
                   tier=str(c.get("tier") or "ship"), cache_dir=c.get("cache_dir") or None,
                   prefetch=bool(c.get("prefetch", False)), max_tokens=mt if mt > 0 else DEFAULT_MAX_TOKENS)


@dataclass
class Spoken:
    kind: str  # "ack" | "wait" | "reply"
    text: str
    audio: bytes | None = None


class TwoStageVoice:
    def __init__(self, speaker: Any, *, player: AckPlayer | None = None, wait_s: float = DEFAULT_WAIT_S,
                 prompt: str | None = None, speaker_model_kwargs: dict[str, Any] | None = None,
                 max_tokens: int = DEFAULT_MAX_TOKENS) -> None:
        self.speaker = speaker  # un Provider (`complete(messages, tools, reasoning=, session_key=)`)
        self.player = player or AckPlayer()
        self.wait_s = wait_s
        self.prompt = prompt if prompt is not None else load_prompt()
        self.kw = speaker_model_kwargs or {}
        self.max_tokens = max_tokens

    def reformulate(self, thread_id: str, user_text: str, result: str) -> str | None:
        """Appel du parleur, TOUJOURS avec un bloc résultat non vide ; None = parleur indisponible."""
        if not (result or "").strip():
            return None
        try:
            from nokker.qa import annex_guard

            messages = annex_guard.scrub_messages(speaker_messages(self.prompt, user_text, result.strip()))  # coffre : question et résultat
            done = self.speaker.complete(messages, [], reasoning=False,
                                         session_key=f"parleur:{thread_id}", max_tokens=self.max_tokens, **self.kw)
            text = (getattr(getattr(done, "message", None), "content", "") or "").strip()
        except Exception as e:  # noqa: BLE001
            logger.warning("parleur indisponible (%s) : texte du penseur dit tel quel", type(e).__name__)
            return None
        return text or None

    def run(self, thread_id: str, user_text: str, lang: str | None, think: Callable[[], str | None],
            say: Callable[[Spoken], None]) -> str | None:
        """Rend le texte final dit (ou None). `say` reçoit chaque partie dans l'ordre ; son exception n'interrompt pas."""
        def emit(part: Spoken) -> None:
            try:
                say(part)
            except Exception:  # noqa: BLE001
                logger.warning("sortie vocale : émission échouée (%s)", part.kind, exc_info=True)

        ack = self.player.acknowledge(thread_id, lang)  # AVANT tout appel modèle
        emit(Spoken("ack", ack.text, ack.audio))
        box: dict[str, Any] = {}

        def work() -> None:
            try:
                box["reply"] = think()
            except BaseException as e:  # noqa: BLE001 — relevée dans le fil appelant
                box["error"] = e

        th = threading.Thread(target=work, name="two-stage-thinker", daemon=True)
        th.start()
        th.join(self.wait_s)
        if th.is_alive():
            wait: Ack = self.player.acknowledge(thread_id, ack.lang)  # 2e phrase DU CATALOGUE, jamais du modèle
            emit(Spoken("wait", wait.text, wait.audio))
            th.join()
        if "error" in box:
            raise box["error"]
        reply = (box.get("reply") or "").strip()
        if not reply:
            return None
        final = self.reformulate(thread_id, user_text, reply) or reply
        emit(Spoken("reply", final))
        return final


def build(config: Any, *, tts_provider: Any = None, speaker: Any = None) -> TwoStageVoice | None:
    """None si le drapeau est éteint (défaut) ou si le palier du parleur manque (le chemin existant reste)."""
    st = Settings.from_config(getattr(config, "voice", None))
    if not st.enabled:
        return None
    if speaker is None:
        from nokker.memory.consolidation.wiring import provider_for

        speaker, _model = provider_for(config, st.tier)
        if speaker is None:
            logger.warning("voix en deux temps : palier %r absent ou sans clé, drapeau sans effet", st.tier)
            return None
    cache = AckAudioCache(tts_provider, cache_dir=st.cache_dir)
    if st.prefetch and tts_provider is not None:
        cache.prefetch()
    return TwoStageVoice(speaker, player=AckPlayer(AckChooser(), cache), wait_s=st.wait_s, max_tokens=st.max_tokens)


__all__ = ["DEFAULT_MAX_TOKENS", "DEFAULT_WAIT_S", "PROMPT_FILE", "RESULT_CLOSE", "RESULT_OPEN", "Settings", "Spoken", "TwoStageVoice", "build",
           "load_prompt", "speaker_messages"]
