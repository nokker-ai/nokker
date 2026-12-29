"""« Venu du web » ne se perd pas : trois contrôles de COUVERTURE sur le code, qui échouent si une forme du défaut revient.

1. tout site de `nokker/` qui crée un tour (`Turn`, `TurnInput`) passe `relayed=` ;
2. `relayed=False` n'est écrit en dur que dans une liste fermée de points d'entrée ou de porteurs de carte, chacun justifié ;
3. aucune décision de sécurité ne compare un canal à `relay`/`lokkal-relay`/`RELAY_CHANNEL(S)` hors de `qa/origin.py` et de la liste fermée.
"""
from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3] / "nokker"

# Points d'entrée locaux ou porteurs de carte : `relayed=False` y est justifié (le fil relayé reste relayé par la marque du fil).
FALSE_OK = {
    "api/server.py": "entrées HTTP : la valeur vient de `_via_relay()` ; les autres sont des reprises sur un fil déjà marqué",
    "account/delete.py": "porteur d'une carte forte : le verdict est posé, aucune garde ne lit l'origine",
    "cloud/phone.py": "porteur de carte (enrôlement d'un téléphone)",
    "connectors/service.py": "porteur de carte (partage d'un connecteur)",
    "plan/delivery.py": "porteur de carte (livraison du point)",
    "zones/scenarios.py": "porteur de carte (scénario de zone)",
    "desktop/service.py": "porteur de carte (enrôlement du bureau)",
    "pages/public.py": "porteur de carte (publication)",
    "screens/service.py": "porteur de carte (publication d'un écran)",
    "improve/proposal.py": "porteur de carte (proposition)",
    "improve/benches.py": "tours de banc",
    "cloud/seed.py": "historique recopié, pas un tour vivant",
    "core/history_import.py": "historique importé, pas un tour vivant",
    "approvals/executor.py": "reprise après carte : le fil porte la marque ; un canal « relay » est relayé de toute façon",
    "channels/common.py": "messageries (Slack, WhatsApp) : entrée directe de la personne ; la marque du fil joue",
    "cli.py": "ligne de commande locale",
    "folder/run.py": "dossier local",
    "knock/hub.py": "voix locale",
    "telegram/adapter.py": "Telegram du compte",
}
# Comparaisons de canal tolérées (aucune n'est une garde d'origine) : stockage de l'origine d'un objectif, affichage, hors-sujet.
COMPARE_OK = {
    "qa/origin.py", "api/server.py", "core/turn.py", "cloud/relay.py", "goals/service.py",
    "cloud/egress.py",  # liste de canaux sans humain pour un contrôle de sortie réseau, à relire à part
}
RELAY_NAMES = {"RELAY_CHANNEL", "RELAY_CHANNELS"}
RELAY_LITERALS = {"relay", "lokkal-relay"}


def _files():
    for p in sorted(ROOT.rglob("*.py")):
        yield p.relative_to(ROOT).as_posix(), ast.parse(p.read_text(encoding="utf-8"))


def _call_name(n: ast.Call) -> str:
    f = n.func
    return f.id if isinstance(f, ast.Name) else (f.attr if isinstance(f, ast.Attribute) else "")


def test_every_turn_creation_passes_its_origin():
    missing = []
    for rel, tree in _files():
        for n in ast.walk(tree):
            if isinstance(n, ast.Call) and _call_name(n) in ("Turn", "TurnInput"):
                kws = {k.arg for k in n.keywords}
                if "relayed" not in kws and None not in kws:
                    missing.append(f"{rel}:{n.lineno}")
    assert not missing, f"tour créé sans transmettre l'origine : {missing}"


def test_a_hard_coded_local_origin_is_only_written_in_the_closed_list():
    stray = []
    for rel, tree in _files():
        for n in ast.walk(tree):
            if isinstance(n, ast.Call) and _call_name(n) in ("Turn", "TurnInput"):
                for k in n.keywords:
                    if k.arg == "relayed" and isinstance(k.value, ast.Constant) and k.value.value is False and rel not in FALSE_OK:
                        stray.append(f"{rel}:{n.lineno}")
    assert not stray, f"origine locale écrite en dur hors de la liste fermée : {stray}"
    assert all(FALSE_OK.values())
    assert all((ROOT / rel).is_file() for rel in FALSE_OK)  # la liste ne garde pas de fichier disparu


def test_no_security_decision_compares_a_channel_to_the_relay():
    found = []
    for rel, tree in _files():
        if rel in COMPARE_OK:
            continue
        for n in ast.walk(tree):
            if not isinstance(n, ast.Compare):
                continue
            for part in [n.left, *n.comparators]:
                for sub in ast.walk(part):
                    hit = (isinstance(sub, ast.Name) and sub.id in RELAY_NAMES) or (isinstance(sub, ast.Attribute) and sub.attr in RELAY_NAMES) \
                        or (isinstance(sub, ast.Constant) and isinstance(sub.value, str) and sub.value in RELAY_LITERALS)
                    if hit:
                        found.append(f"{rel}:{n.lineno}")
    assert not found, f"comparaison de canal au relais hors de qa/origin.py : {found}"


def test_functions_that_start_a_turn_default_to_an_unknown_origin():
    """`direct_call`, `app_tool_call`, `_run_background_turn`, `send_message`, `action` : sans origine donnée, l'origine est INCONNUE (donc relayée)."""
    targets = {("core/loop.py", "direct_call"), ("core/loop.py", "_direct_call"), ("core/loop.py", "app_tool_call"),
               ("bubbles/hub.py", "_run_background_turn"), ("bubbles/hub.py", "send_message"), ("bubbles/hub.py", "action")}
    seen = set()
    for rel, tree in _files():
        for n in ast.walk(tree):
            if isinstance(n, ast.FunctionDef) and (rel, n.name) in targets:
                args = n.args.args + n.args.kwonlyargs
                defaults = [None] * (len(n.args.args) - len(n.args.defaults)) + list(n.args.defaults) + list(n.args.kw_defaults)
                found = {a.arg: d for a, d in zip(args, defaults, strict=False)}
                assert "relayed" in found, (rel, n.name)
                d = found["relayed"]
                assert isinstance(d, ast.Constant) and d.value is None, (rel, n.name, "défaut de `relayed` : None exigé")
                seen.add((rel, n.name))
    assert seen == targets


ALLOWED_CALLS = {"inherit", "effective", "from_channel", "from_storage", "_via_relay"}


def _enclosing(tree):
    """Pour chaque nœud, TOUTES les fonctions qui le contiennent (une fermeture lit les paramètres de la fonction extérieure)."""
    owner: dict[int, list] = {}
    for fn in ast.walk(tree):
        if isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
            for sub in ast.walk(fn):
                owner.setdefault(id(sub), []).append(fn)
    return owner


def _none_default_params(fn) -> set[str]:
    args = fn.args.posonlyargs + fn.args.args
    defaults = [None] * (len(args) - len(fn.args.defaults)) + list(fn.args.defaults)
    pairs = list(zip(args, defaults, strict=False)) + list(zip(fn.args.kwonlyargs, fn.args.kw_defaults, strict=False))
    return {a.arg for a, d in pairs if isinstance(d, ast.Constant) and d.value is None}


def _bad_values(tree, rel: str) -> list[str]:
    """Valeurs de `relayed=` qui ne sont ni une constante None, ni (liste fermée seulement) False, ni un appel à l'un des helpers d'origine, ni un
    paramètre de la fonction dont le défaut est None : une valeur CALCULÉE à la main pourrait être fausse sans que personne la voie."""
    owner = _enclosing(tree)
    out = []
    for n in ast.walk(tree):
        if not (isinstance(n, ast.Call) and _call_name(n) in ("Turn", "TurnInput")):
            continue
        for k in n.keywords:
            if k.arg != "relayed":
                continue
            v = k.value
            ok = isinstance(v, ast.Constant) and (v.value is None or (v.value is False and rel in FALSE_OK))
            if isinstance(v, ast.Call) and _call_name(v) in ALLOWED_CALLS:
                ok = True
            if isinstance(v, ast.Name) and any(v.id in _none_default_params(fn) for fn in owner.get(id(n), [])):
                ok = True
            if not ok:
                out.append(f"{rel}:{n.lineno} relayed={ast.unparse(v)}")
    return out


def test_the_value_of_relayed_is_never_computed_by_hand():
    bad = [b for rel, tree in _files() for b in _bad_values(tree, rel)]
    assert not bad, f"valeur de relayed= non admise : {bad}"


def test_the_value_check_catches_a_computed_or_wrong_value():
    for src in ("def f(x):\n    return Turn(relayed=x.ok)", "def f(c):\n    return TurnInput(relayed=(c == 'api'))",
                "def f(relayed=False):\n    return Turn(relayed=relayed)", "def f():\n    return Turn(relayed=True)",
                "def f(a):\n    return Turn(relayed=a and False)"):
        assert _bad_values(ast.parse(src), "autre/fichier.py"), src
    for src in ("def f(relayed=None):\n    return Turn(relayed=relayed)", "def f(t):\n    return Turn(relayed=origin.inherit(t))",
                "def f(s):\n    return TurnInput(relayed=s._via_relay())", "def f():\n    return Turn(relayed=None)"):
        assert not _bad_values(ast.parse(src), "autre/fichier.py"), src
    assert _bad_values(ast.parse("def f():\n    return Turn(relayed=False)"), "autre/fichier.py")
    assert not _bad_values(ast.parse("def f():\n    return Turn(relayed=False)"), "cli.py")


def test_agent_runs_keep_an_unknown_origin_so_every_destructive_send_or_spend_takes_the_strong_card():
    """Décision de MASTER (9.48.4) : tout agent qui supprime, envoie ou paie prend la carte forte malgré une règle allow. `AgentEngine` passe donc
    `relayed=None` (inconnue = relayée) ; la règle fine « l'agent garde l'origine de son créateur » est pour la 9.49 (page, §8)."""
    tree = dict(_files())["agents/engine.py"]
    values = [k.value for n in ast.walk(tree) if isinstance(n, ast.Call) and _call_name(n) in ("Turn", "TurnInput")
              for k in n.keywords if k.arg == "relayed"]
    assert len(values) >= 2 and all(isinstance(v, ast.Constant) and v.value is None for v in values), [ast.unparse(v) for v in values]
