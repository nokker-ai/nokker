"""Garde EXHAUSTIVE de classe (docs/DATA-CLASS.md) : tout site du noyau qui envoie du contenu à un modèle ou à un service de voix
doit passer par une porte de classe, ou figurer dans la liste FERMÉE et commentée `ALLOWED` ci-dessous. Un nouveau site absent des
deux fait échouer la suite : on l'équipe (`class_gate=judge_class_gate(config)`, ou un palier qui sait porter `gate_class`) ou on
l'ajoute ici AVEC sa raison, relue.

Ce que le test parcourt (AST de `nokker/`, tests exclus) :
  - la CONSTRUCTION de `HttpJudgeTransport` : doit porter `class_gate=` ;
  - la construction de `SokkanProvider` / `AnthropicProvider` : paliers sous la porte du noyau (`Loop._class_gate`) ; les sites de
    construction sont listés. `SokkanProvider.complete` accepte `gate_class` (la classe calculée part au Router) ;
    `AnthropicProvider` ne l'accepte PAS : la porte refuse alors tout palier RESTREINT qu'il sert (échec fermé, pas de fuite) ;
  - les chaînes de caractères (hors docstrings) qui désignent un point d'accès de modèle ou de voix (`chat/completions`, `/messages`,
    `/audio/`, `text-to-speech`, `speech-to-text`, `/embeddings`, `generateContent`, `api.elevenlabs.io`) ; les chaînes de
    `nokker/voice/tts.py` (les fournisseurs de TTS eux-mêmes : le transport) ne sont pas listées une à une, mais chaque APPEL d'un
    fournisseur (`.synthesize(` / `.stream(` / `timed(` sur `provider` ou `tts`) doit se trouver dans une fonction qui passe par la
    garde de classe de la voix (`class_gate`, `check_class`, `speech_ok`) : sinon il est listé ci-dessous avec sa raison.
Limite assumée : un appel dont l'URL est construite sans l'une de ces chaînes échappe à l'analyse (le test de construction des
transports couvre la voie habituelle)."""
from __future__ import annotations

import ast
import re
from collections import Counter
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
TOKENS = re.compile(r"chat/completions|/messages|/audio/|text-to-speech|speech-to-text|/embeddings|generateContent|"
                    r"api\.elevenlabs\.io", re.I)
JUDGE = "HttpJudgeTransport"
TIERS = ("SokkanProvider", "AnthropicProvider")

TIER = "provider de palier : sous la porte du noyau (`Loop._class_gate` : `gate_class`, ou refus d'un palier restreint)"
INBOUND = "route ou chemin ENTRANT du noyau (pas un appel sortant vers un modèle)"
RELAY = "relais vers un autre noyau ou vers le Router, pas un appel de modèle direct"
PROVIDER_FILES = frozenset({"nokker/voice/tts.py", "nokker/nina_live.py"})  # transport de voix : gardé à l'APPEL (`VOICE_CALLS`) ou, pour Nina live, à ses 2 routes
VOICE_CALLS = frozenset({"synthesize", "stream", "timed"})
VOICE_GATE_NAMES = frozenset({"class_gate", "check_class", "speech_ok"})

# (fichier, fonction, nature) -> (nombre de sites exactement, raison). Liste FERMÉE : toute entrée sans site, ou tout site de plus,
# fait échouer le test.
ALLOWED: dict[tuple[str, str, str], tuple[int, str]] = {
    # ── paliers (le `complete` des deux classes accepte `gate_class`, vérifié plus bas) ──
    ("nokker/providers/select.py", "tier_provider", "call:SokkanProvider"): (1, TIER),
    ("nokker/providers/select.py", "anthropic_provider", "call:AnthropicProvider"): (1, TIER),
    ("nokker/api/server.py", "build_router_provider", "call:SokkanProvider"): (1, TIER + " (routeur vocal de delegate, drapeau éteint)"),
    ("nokker/api/server.py", "lokkal_provider", "call:SokkanProvider"): (1, TIER),
    ("nokker/api/server.py", "default_model_applier.use_default_model", "call:SokkanProvider"): (1, TIER),
    ("nokker/home/source.py", "_local_provider", "call:SokkanProvider"):
        (1, "palier local de l'agent maison : `base_url` posée par l'opérateur (modèle local de la machine), sans contenu de conversation"),
    ("nokker/providers/sokkan.py", "SokkanProvider._post_with_retry", "str:chat/completions"): (1, TIER),
    ("nokker/providers/sokkan.py", "SokkanProvider._stream_once", "str:chat/completions"): (1, TIER),
    ("nokker/providers/anthropic.py", "AnthropicProvider._url", "str:/messages"): (2, TIER),
    ("nokker/qa/judge.py", "HttpJudgeTransport.post", "str:chat/completions"):
        (3, "le transport du juge : `class_gate` (refus avant toute requête) et `X-Gate-Class: standard`"),
    # ── exceptions assumées ──
    ("nokker/review/cli.py", "run", "call:HttpJudgeTransport"):
        (1, "outil CLI autonome de relecture de diff (hors noyau et hors config de classe) : lancé par la personne sur SON dépôt"),
    ("nokker/cloud/http.py", "_relay_inference", "str:chat/completions"):
        (1, RELAY + " : le relais retransmet `X-Gate-Class` (liste fermée, jamais abaissé), tests/unit/test_cloud_http.py"),
    ("nokker/cloud/handoff.py", "HandoffService._run_inner", "str:chat/completions"): (1, RELAY + " (délégation web → Lokkal)"),
    ("nokker/cloud/lokkal_session.py", "LokkalSessionTools.call", "str:chat/completions"): (1, RELAY + " (session Lokkal)"),
    ("nokker/api/server.py", "", "str:/messages"): (2, INBOUND + " (expressions de routes)"),
    ("nokker/api/server.py", "", "str:chat/completions"): (1, INBOUND),
    ("nokker/api/server.py", "make_handler.Handler.do_POST", "str:chat/completions"): (1, INBOUND),
    ("nokker/cli.py", "build_parser", "str:chat/completions"): (1, "aide du CLI : appelle le noyau, pas un modèle"),
    ("nokker/cloud/http.py", "handle", "str:chat/completions"): (1, INBOUND),
    ("nokker/local/delegation.py", "DelegatedSessions.allows", "str:chat/completions"): (1, INBOUND),
    ("nokker/house/http.py", "handle", "str:/messages"): (2, INBOUND + " (messages du foyer)"),
    ("nokker/channels/whatsapp.py", "WhatsAppApi._messages", "str:/messages"): (1, "API de messagerie WhatsApp, pas un modèle"),
    # ── voix : appels de fournisseur de TTS hors de la garde de classe ──
    ("nokker/voice/ack.py", "AckAudioCache.get", "voice:synthesize"):
        (1, "phrases d'attente PRÉENREGISTRÉES (catalogue fixe du noyau) : rien de la conversation, permises sous toute classe"),
}


class _Scan(ast.NodeVisitor):
    def __init__(self, rel: str) -> None:
        self.rel, self.stack, self.fns = rel, [], []
        self.sites: list[tuple[str, str, str, bool]] = []  # (fichier, fonction, nature, gardé)

    def _scope(self, node: ast.AST) -> None:
        self.stack.append(node.name)  # type: ignore[attr-defined]
        isfn = isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        if isfn:
            self.fns.append(node)
        self.generic_visit(node)
        if isfn:
            self.fns.pop()
        self.stack.pop()

    def _passes_voice_gate(self) -> bool:
        """La fonction qui appelle le fournisseur de voix passe-t-elle par la garde de classe (un nom de `VOICE_GATE_NAMES`) ?"""
        fn = self.fns[-1] if self.fns else None
        return fn is not None and any((isinstance(n, ast.Attribute) and n.attr in VOICE_GATE_NAMES)
                                      or (isinstance(n, ast.Name) and n.id in VOICE_GATE_NAMES) for n in ast.walk(fn))

    visit_FunctionDef = visit_AsyncFunctionDef = visit_ClassDef = _scope

    def visit_Call(self, node: ast.Call) -> None:
        name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
        if name == JUDGE:
            self.sites.append((self.rel, ".".join(self.stack), f"call:{name}", any(k.arg == "class_gate" for k in node.keywords)))
        elif name in TIERS:
            self.sites.append((self.rel, ".".join(self.stack), f"call:{name}", False))
        elif name in VOICE_CALLS and (
                (isinstance(node.func, ast.Name) and name == "timed")
                or (isinstance(node.func, ast.Attribute) and ast.unparse(node.func.value).split(".")[-1] in ("provider", "tts"))):
            self.sites.append((self.rel, ".".join(self.stack), f"voice:{name}", self._passes_voice_gate()))
        self.generic_visit(node)

    def visit_Expr(self, node: ast.Expr) -> None:
        if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            return  # docstring ou chaîne seule : pas un site d'appel
        self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant) -> None:
        if self.rel in PROVIDER_FILES:
            return  # transport des fournisseurs de TTS : gardé à l'appel (`voice:*`)
        if isinstance(node.value, str) and len(node.value) < 300 and (m := TOKENS.search(node.value)):
            self.sites.append((self.rel, ".".join(self.stack), f"str:{m.group(0).lower()}", False))


def scan_source(text: str, rel: str) -> list[tuple[str, str, str, bool]]:
    v = _Scan(rel)
    v.visit(ast.parse(text))
    return v.sites


def scan_tree() -> list[tuple[str, str, str, bool]]:
    out: list[tuple[str, str, str, bool]] = []
    for p in sorted((ROOT / "nokker").rglob("*.py")):
        out += scan_source(p.read_text(encoding="utf-8"), p.relative_to(ROOT).as_posix())
    return out


def _unlisted(sites: list[tuple[str, str, str, bool]], allowed: dict) -> list[str]:
    """Sites ni gardés ni listés (ou plus nombreux que listés), et entrées listées sans site."""
    seen = Counter((f, fn, kind) for f, fn, kind, gated in sites
                   if not ((kind == f"call:{JUDGE}" or kind.startswith("voice:")) and gated))
    problems = [f"{k} : {n} site(s), {allowed.get(k, (0,))[0]} listé(s)" for k, n in sorted(seen.items())
                if n != allowed.get(k, (0, ""))[0]]
    problems += [f"{k} : listé mais sans site (liste périmée)" for k in sorted(allowed) if k not in seen]
    return problems


def test_every_outbound_model_call_site_is_gated_or_in_the_closed_list():
    assert _unlisted(scan_tree(), ALLOWED) == []


def test_every_listed_exception_has_a_reason():
    assert all(isinstance(reason, str) and len(reason) > 12 for _n, reason in ALLOWED.values())


def test_tier_providers_either_carry_the_class_or_are_refused_by_the_gate():
    """Les sites de construction de paliers ne sont listés que parce que la porte du noyau les couvre : `SokkanProvider` porte
    `gate_class` ; `AnthropicProvider` ne le porte pas, donc un palier restreint servi par lui est REFUSÉ (échec fermé).
    Si un jour il le porte, ce test change exprès."""
    from nokker.core.loop import accepts_on_delta
    from nokker.providers.anthropic import AnthropicProvider
    from nokker.providers.sokkan import SokkanProvider

    assert accepts_on_delta(SokkanProvider(base_url="http://x/v1", api_key="", model="m"), "gate_class") is True
    assert accepts_on_delta(AnthropicProvider(base_url="http://x", api_key="", model="m"), "gate_class") is False


# ── le scanner lui-même : la mutation « retirer la porte d'un site » est TOUJOURS détectée ──

def test_scanner_flags_an_ungated_judge_transport():
    src = "def build(config):\n    return HttpJudgeTransport(base_url='u', model='m')\n"
    assert _unlisted(scan_source(src, "nokker/x.py"), {}) == ["('nokker/x.py', 'build', 'call:HttpJudgeTransport') : 1 site(s), 0 listé(s)"]


def test_scanner_accepts_a_gated_judge_transport():
    src = "def build(config):\n    return HttpJudgeTransport(base_url='u', class_gate=judge_class_gate(config))\n"
    assert _unlisted(scan_source(src, "nokker/x.py"), {}) == []


def test_scanner_flags_a_new_model_endpoint_string_and_a_new_provider():
    src = ("def go(base):\n    return httpx.post(base + '/chat/completions', json={})\n"
           "def mk():\n    return SokkanProvider(base_url='u', api_key='k', model='m')\n")
    problems = _unlisted(scan_source(src, "nokker/y.py"), {})
    assert len(problems) == 2 and any("chat/completions" in p for p in problems) and any("SokkanProvider" in p for p in problems)


def test_scanner_ignores_docstrings_and_flags_stale_list_entries():
    src = 'def f():\n    """POST /v1/chat/completions"""\n    return 1\n'
    assert scan_source(src, "nokker/z.py") == []
    stale = {("nokker/gone.py", "f", "str:chat/completions"): (1, "une raison assez longue")}
    assert _unlisted([], stale) == ["('nokker/gone.py', 'f', 'str:chat/completions') : listé mais sans site (liste périmée)"]


def test_scanner_flags_one_more_site_in_a_listed_function():
    key = ("nokker/w.py", "f", "str:chat/completions")
    src = "def f():\n    a = '/v1/chat/completions'\n    b = '/v1/chat/completions'\n"
    assert _unlisted(scan_source(src, "nokker/w.py"), {key: (1, "une raison assez longue")}) == [f"{key} : 2 site(s), 1 listé(s)"]


@pytest.mark.parametrize("path,fn,kind", [("nokker/api/server.py", "judge_transport", f"call:{JUDGE}"),
                                          ("nokker/api/server.py", "configure_guide", f"call:{JUDGE}"),
                                          ("nokker/api/server.py", "build_policy", f"call:{JUDGE}")])
def test_the_known_judge_transports_are_really_scanned_and_gated(path, fn, kind):
    rows = [r for r in scan_tree() if r[:3] == (path, fn, kind)]
    assert rows and all(r[3] for r in rows)


# ── la garde de la voix : la mutation « retirer la garde d'un appel de fournisseur » est TOUJOURS détectée ──

def test_scanner_flags_an_ungated_voice_provider_call_and_accepts_a_gated_one():
    bad = "def go(self, t):\n    return self.provider.synthesize(t, 'fr')\n"
    assert _unlisted(scan_source(bad, "nokker/v.py"), {}) == ["('nokker/v.py', 'go', 'voice:synthesize') : 1 site(s), 0 listé(s)"]
    ok = "def go(self, t):\n    if not self.class_gate.speech_ok(None, t):\n        return None\n    return self.tts.synthesize(t, 'fr')\n"
    assert _unlisted(scan_source(ok, "nokker/v.py"), {}) == []
    other = "def go(self, t):\n    self.check_class(None, t)\n    return self.provider.stream(t, 'fr')\n"
    assert _unlisted(scan_source(other, "nokker/v.py"), {}) == []


def test_the_tts_services_are_really_scanned_and_gated():
    rows = {r[:3]: r[3] for r in scan_tree() if r[2].startswith("voice:")}
    for key in (("nokker/voice/tts.py", "VoiceReplies.render", "voice:synthesize"),
                ("nokker/voice/web.py", "WebSpeech.open", "voice:stream"),
                ("nokker/voice/web.py", "WebSpeech.timed", "voice:timed"),
                ("nokker/ambient/room_audio.py", "RoomAudio._speak", "voice:synthesize")):
        assert rows.get(key) is True, key


def test_nina_live_is_gated_at_both_entry_routes():
    """`nina_live.py` (agent ElevenLabs : voix ET dictée chez lui) sort de la liste fermée parce que ses DEUX routes d'entrée
    (ouverture de session, Custom LLM) passent par `dictation_ok` ; le comportement est prouvé par tests/unit/test_nina_live_class_gate.py."""
    src = (ROOT / "nokker" / "api" / "server.py").read_text(encoding="utf-8")
    assert src.count("voice_class_gate_mod.for_kernel(kernel).dictation_ok(") == 2
    assert (ROOT / "tests" / "unit" / "test_nina_live_class_gate.py").is_file()
