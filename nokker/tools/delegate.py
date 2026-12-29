"""nokker/tools/delegate.py — sous-agents de Nokker Lokkal (docs/LOKKAL.md §7.4 points 2 et 6, docs/LOKKAL-CLI.md §3.2).

L'outil `delegate(tasks, isolate)` confie des sous-tâches à des enfants qui travaillent en parallèle, chacun dans
son propre worktree git, et rend un résumé par enfant.

Un enfant = UN SECOND `Kernel.run_turn` dans le même processus, sur le fil `<fil parent>/sa-<id>`, canal `subagent`,
même `sender` que le parent. Il passe par nos portes (effets, approbations, juge) comme n'importe quel tour : rien
n'est contourné. Son `Registry` est celui du parent FILTRÉ (sans `delegate` au-delà de la profondeur max, sans
`clarify`, `escalate_to_human`, `send_*`/`*_send`, `session_send`, `agent_*`, outils d'écriture mémoire, installation de
skills ni points de retour) et son `CodeToolSource` est ouvert sur le worktree (`CodeToolSource.scoped`).

Effet de l'outil (`ToolSpec.effect_of`). L'enfant dispose de `terminal`, qui n'est pas en lecture seule : ce que
l'enfant fera ne se juge pas appel par appel au moment de déléguer. Donc
  - `isolate=true` ET le dossier de travail est un dépôt git (présence de `.git`) : WRITE. L'enfant ne peut toucher
    qu'un worktree jetable sur une branche à lui, et ses propres appels d'outils repassent par les portes ;
  - sinon (`isolate=false`, ou pas de dépôt donc pas d'isolation possible) : DESTRUCTIVE, car l'enfant agit dans le
    dossier de travail réel de l'utilisateur.

Git dans le bac à sable, jamais côté noyau (LOKKAL §7.4.6) : toutes les commandes git passent par un `run(cmd) ->
(rc, sortie)` injectable, qui est `ws.env.execute` du fil parent (donc dans le container en docker) ; création et
finalisation des worktrees passent par `run.fresh` (processus neuf, jamais le shell persistant du bac). Chaque commande
git du noyau force `-c core.hooksPath=/dev/null` : les hooks du dépôt de l'utilisateur ne tournent pas. Les worktrees
sont sous `<racine>/.nokker/worktrees/<id>` (`/workspace/.nokker/worktrees/<id>` dans le bac), branche
`nokker/sa-<id>`. Avec git >= 2.48 on crée avec `--relative-paths` ; sinon (git 2.47.3 dans l'image actuelle) on crée
sans, puis on réécrit le fichier `.git` du worktree et le `gitdir` de l'administration en chemins relatifs, de sorte
que le worktree reste valide des deux côtés du montage (hôte et container). `.nokker/` est ajouté à
`.git/info/exclude` (jamais au `.gitignore` versionné). La logique est celle de `subagent_worktree.py` de la brique
amont (preuve avant suppression, note de contexte), réécrite en stdlib.

Fin d'un enfant : `rev-list --count base..HEAD` et `status --porcelain` ; le worktree n'est supprimé qu'avec la
preuve de 0 commit ET d'un arbre propre (les deux sondes ont réussi). Sinon il est conservé et le résultat le dit
(`worktree.kept = true`, `commits`, `dirty`) : au parent de relire la branche et de la fusionner (`git merge --no-ff`
via son `terminal`).

Exécution : au plus `max_children` enfants à la fois (le reste attend), threads DAEMON (un `ThreadPoolExecutor` ne
l'est pas : il retiendrait la fin du processus), délai d'inactivité (`idle_timeout_s` sans appel d'outil ni retour
d'outil ; un enfant interrompu est rendu `interrupted`, ses outils refusent tout et son thread s'éteint à son
prochain retour du modèle), profondeur max (`max_depth`, 1 : un enfant ne délègue pas). Un `delegate` bloque le tour
du parent jusqu'au retour des enfants.

Événements (`emit(name, payload)` injectable, jamais bloquant) : `subagent.started {thread_id, parent_thread_id,
parent_turn, child_id, child_thread_id, goal}`, `subagent.progress {parent_thread_id, child_id, tool, ms}` (relayé
depuis `TurnObserver.tool_result` du Kernel enfant), `subagent.finished {parent_thread_id, child_id, status, commits,
dirty, kept}` : `parent_thread_id` permet au client de les afficher aussi dans le fil parent.

Approbations : l'enfant garde nos portes. Si l'une exige une carte, le Kernel enfant la pose sur le fil enfant
(`Approval.thread_id` = `<parent>/sa-<id>`) : le client la reconnaît au préfixe `<fil parent>/sa-` et l'affiche sous
le nom de l'enfant. L'enfant s'arrête alors, le résultat porte `status: interrupted`, `exit_reason:
approval_pending` ; la carte décidée, l'enfant reprend AVEC SON noyau (voir « Carte décidée après la fin »).

Schéma de sortie : `output_schema` (JSON Schema) est ajouté au but de l'enfant ; sa réponse finale est validée, avec
UNE relance au plus (message d'erreur renvoyé sur le même fil) avant `failed / output_schema_invalid`. Les briques
`delegation_output_schema` du paquet amont sont importées si présentes, repli maison sinon.

Arrière-plan (`background=true`, permis par `DelegateToolSource(background=True)` — serveur local ; jamais dans
`nokker code`, dont le processus s'arrête avec le tour) : mêmes validations, worktrees, portes, filtres, plafond
`max_children` partagé avec le premier plan ; l'appel rend TOUT DE SUITE `{background: true, children: [{child_id,
thread_id, task_index, goal, status, worktree?}]}` et un fil de garde attend les enfants (délai d'inactivité compris),
finalise leurs worktrees et range le résultat. Au plus `max_background` enfants de fond non terminés à la fois (refus
au-delà). Chaque enfant a son fil `<parent>/sa-<id>`, donc son verrou de tour : le fil parent reste libre pour les tours
suivants. Lecture : `delegate_status(ids?, wait_s?)` (READ, jamais resservi par le cache du tour) rend l'état ou le
résultat complet, relisible ; `note(fil, ligne)` prévient le parent, ligne ajoutée au contexte de son PROCHAIN tour.
Annulation : `delegate_cancel(ids?)` (READ comme `process_stop` : il n'arrête que ce que le fil a lancé), ou
`cancel_children(fil)` appelé par l'annulation du fil (`POST /v1/threads/{id}/cancel`) — enfants de fond ET de premier
plan du fil, ou un seul enfant si le fil est `<parent>/sa-<id>` ; l'enfant passe `interrupted / cancelled`, son noyau
reçoit `cancel(<fil enfant>)`, ses outils refusent tout, son worktree est inspecté et conservé. Événements :
`subagent.started|finished` portent `background: true` (et `exit_reason` à la fin) pour un enfant de fond.

Carte décidée après la fin de l'enfant (premier plan ET fond) : un enfant qui s'arrête sur `approval_pending` est
« en attente » — son noyau, son registre filtré et sa source de worktree restent ouverts, son worktree n'est pas
supprimé. `kernel_for_card(<fil enfant>)` le rend à l'exécuteur d'approbation (nokker/approvals/executor.py), qui lance
l'outil puis le tour de suite avec CE noyau, jamais celui du parent. À la fin de ce tour (`turn_done` de son
observateur) : nouvelle carte → toujours en attente ; sinon l'enfant est repris (source fermée, worktree finalisé avec
la preuve habituelle, `subagent.finished` + `resumed: true`, ligne au parent, résultat de fond mis à jour). Annulation
du fil parent, `delegate_cancel` ou éviction (au plus `MAX_PARKED`) : plus de noyau, la carte sera refusée.
"""
from __future__ import annotations

import contextvars
import dataclasses
import fnmatch
import json
import logging
import os
import posixpath
import re
import shlex
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from nokker.qa import origin
from nokker.approvals.rule_labels import current_lang, norm_lang
from nokker.core import model_texts as mt
from nokker.core.ports import ToolContext, ToolSpec
from nokker.core.refusal import refused_text
from nokker.core.turn import Effect, ToolResult, TurnInput
from nokker.tools import router_rules

logger = logging.getLogger("nokker.tools.delegate")

SOURCE = "builtin:delegate"
WORKTREES_DIR = ".nokker/worktrees"
BRANCH_PREFIX = "nokker/sa-"
CHILD_CHANNEL = "subagent"
MAX_TASKS = 10
MAX_STATUS_WAIT_S = 120.0  # `delegate_status(wait_s)` : attente bornée dans le tour du parent
KEEP_FINISHED = 50
MAX_PARKED = 100  # enfants en attente d'une carte, sur la machine (le plus ancien est abandonné au-delà)  # résultats d'enfants de fond gardés par fil parent (les plus anciens partent)
NO_HOOKS = "-c core.hooksPath=/dev/null"
Run = Callable[[str], "tuple[int, str]"]

# Outils que l'enfant n'a jamais (motifs fnmatch). `delegate` est géré à part (profondeur).
DENIED_FOR_CHILD = ("clarify", "escalate_to_human", "send_*", "*_send", "session_send", "agent_*",
                    "memory_save", "memory_write", "memory_propose", "memory_add", "memory_update", "memory_delete",
                    "memory_forget", "memory_remember", "memory_set", "skill_install", "skill_remove",
                    "checkpoint_*")
REVIEWER_DENIED = ("write_file", "patch")

_SPECS_PARAMS: dict[str, Any] = {
    "type": "object", "required": ["tasks"], "properties": {
        "tasks": {"type": "array", "minItems": 1, "maxItems": MAX_TASKS, "items": {
            "type": "object", "required": ["goal"], "properties": {
                "goal": {"type": "string", "description": "ce que l'enfant doit accomplir, complet et autonome"},
                "context": {"type": "string", "description": "ce qu'il doit savoir (fichiers, contraintes)"},
                "role": {"type": "string", "enum": ["worker", "reviewer"], "default": "worker",
                         "description": "reviewer : relit et teste, ne modifie aucun fichier"},
                "output_schema": {"type": "object", "description": "JSON Schema de sa réponse finale"}}}},
        "isolate": {"type": "boolean", "default": True,
                    "description": "true : chaque enfant travaille dans son worktree git (branche nokker/sa-<id>)"}}}
_BACKGROUND_PARAM = {"type": "boolean", "default": False,
                     "description": "true : rend la main tout de suite avec les ids des enfants ; relire avec "
                                    "delegate_status, arrêter avec delegate_cancel"}
# Fork (drapeau `delegate_fork`, `context/fork.py`) : textes vus par le modèle, ajoutés seulement drapeau allumé.
_FORK_PARAM = {"type": "boolean", "default": False,
               "description": "true : chaque sous-agent part de ta conversation actuelle (même contexte, cache "
                              "réutilisé) ; un but court suffit, inutile de réexpliquer"}
# Palier de l'enfant (drapeau `delegate_tier`, éteint par défaut) : textes vus par le modèle, ajoutés seulement allumé.
TIERS = ("ship", "deep")
_TIER_PARAM = {"type": "string", "enum": list(TIERS),
               "description": "palier du modèle des sous-agents : ship (code, DevOps, build, opérations ; rapide) ou "
                              "deep (architecture, analyse longue, problème difficile ; plus coûteux, réservé aux "
                              "comptes qui y ont droit) ; absent : le palier habituel"}
# Lecture seule (même drapeau `delegate_tier`) : le noyau contraint l'enfant, textes vus par le modèle.
_READONLY_PARAM = {"type": "boolean", "default": False,
                   "description": "true : les sous-agents ne pourront que lire et rendre un rapport ou un diagnostic ; "
                                  "aucune écriture, aucune action"}
READONLY_REFUSED = mt.DELEGATE_READONLY["fr"]  # figés ; langue du tour : `model_texts`
READONLY_RULE = "readonly"
DENIED_RULE = "delegate:denied_for_child"
# Description de `delegate` en conversation avec paliers (pas de session de code) : sans git ni worktree.
CONV_DESCRIPTION = ("Confie un travail à un sous-agent et attends son compte rendu : tier ship pour une exécution technique "
                    "bornée (code, build, opérations), tier deep pour une conception ou un diagnostic difficile. Tu "
                    "restes la voix : transmets le compte rendu fidèlement, sans rien ajouter.")


# Paliers choisis par l'hôte (`delegate_tiers`) : textes vus par le modèle, NOUVEAUX (à valider en relecture). Absents tant que
# `delegate_tiers` est vide : les textes ci-dessus restent ceux d'avant.
CONV_DESCRIPTION_NAMED = ("Confie un travail à un sous-agent et attends son compte rendu : choisis le palier qui convient "
                          "à la nature du travail (ne le nomme pas à la personne). Tu restes la voix : transmets le "
                          "compte rendu fidèlement, sans rien ajouter.")
TIER_INVALID_NAMED = mt.DELEGATE_TIER_INVALID_NAMED["fr"]


def tier_param(names: list[str], descriptions: dict[str, str] | None = None) -> dict[str, Any]:
    """Paramètre `tier` de `delegate` avec les paliers choisis par l'hôte : l'enum, et une description qui les cite, chacun
    suivi de sa description entre parenthèses quand l'hôte en a fourni une (sans description : le nom seul)."""
    descriptions = descriptions or {}
    cited = ", ".join(f"{n} ({descriptions[n]})" if descriptions.get(n) else n for n in names)
    return {"type": "string", "enum": list(names),
            "description": "palier du modèle des sous-agents : " + cited
                           + " ; choisis celui qui convient à la tâche ; absent : le palier habituel"}


# ── Routeur (drapeau `delegate_router`, défaut éteint, harnais du 70B) ──
# La voix (profondeur 0) confie et attend, sans choisir qui travaille ; le noyau lance UN enfant « routeur » (son propre
# modèle, `delegate_router_settings.model`) qui choisit ship, deep ou les deux, attend, et rend UN compte rendu.
# Profondeur : voix → routeur → ship/deep (ce chemin seulement). Textes vus par le modèle, NOUVEAUX (à valider).
ROUTER_VOICE_DESCRIPTION = ("Confie un travail à l'équipe technique et attends son compte rendu : décris le but et le "
                            "contexte utile ; elle choisit qui travaille et comment. Avant l'appel, dis en une "
                            "phrase à la personne ce que tu confies et que tu attends la réponse ; ne conclus rien "
                            "avant le compte rendu. Tu restes la voix : transmets-le fidèlement, sans rien ajouter, en "
                            "précisant que c'est l'équipe technique qui répond.")
# Consigne du routeur, v2 (04.11, correctif du banc d'orchestration B : orchestration juste 8/24). NOUVEAU TEXTE, À FAIRE
# VALIDER EN RELECTURE MOT POUR MOT avant la prod. Le noyau tranche lui-même la lecture seule (`router_rules.actions`) et
# le plancher deep (`router_rules.deep_markers`) ; le routeur ne choisit plus que ship ou deep (et le découpage).
ROUTER_PROMPT = ("Tu es le routeur : tu ne réponds pas toi-même à la demande ci-dessous, tu la confies avec "
                 "delegate : un appel par palier nécessaire (un seul si un palier suffit). Pour chaque appel, "
                 "choisis le palier (tier) : ship pour relever, chercher, lister, trier ou comparer des faits, "
                 "ou pour exécuter une action précise ; deep dès qu'il faut juger, recommander, diagnostiquer "
                 "une cause, repérer ce qui manque ou concevoir une organisation, même si la demande commence "
                 "par une recherche. S'il y a un message de la personne, lis-le : c'est lui qui dit ce qu'elle "
                 "veut ; la demande de la voix n'en est qu'un résumé. Écris chaque but complet, avec ce que la "
                 "personne a demandé de faire ou de juger. L'équipe n'envoie aucun message : si la demande en "
                 "exige un, fais préparer le texte et dis dans le compte rendu qu'il reste à l'envoyer. Attends"
                 " les comptes rendus des sous-agents, puis rends UN seul compte rendu, fidèle et complet : "
                 "chiffres, noms et sources tels qu'ils ont été rapportés, ce qui n'a pas été trouvé ou pas "
                 "fait, et ce qui reste à décider ; sans rien inventer ni ajouter. Tu ne parles pas à la "
                 "personne : s'il manque une information, dis-le dans le compte rendu.")
# En-têtes du message du routeur (NOUVEAUX, à faire valider en relecture) : le message de la personne, puis les tâches.
ROUTER_REQUEST_HEADER = "Message de la personne :"
ROUTER_TASKS_HEADER = "Demande de la voix :"
ROUTER_REQUEST_MAX = 2000  # caractères du message de la personne recopiés chez le routeur
# `delegate` du ROUTEUR (NOUVEAUX textes, à faire valider en relecture) : tier obligatoire, raison courte (traces).
_ROUTER_TIER_PARAM = {"type": "string", "enum": list(TIERS),
                      "description": "ship : relever, chercher, lister, trier, comparer des faits, exécuter une action "
                                     "précise ; deep : juger, recommander, diagnostiquer, repérer ce qui manque, "
                                     "concevoir"}
_ROUTER_REASON_PARAM = {"type": "string", "description": "en une phrase courte : pourquoi ce palier"}
_ROUTER_TASK_ITEM = {"type": "object", "required": ["goal"], "properties": {
    "goal": _SPECS_PARAMS["properties"]["tasks"]["items"]["properties"]["goal"],
    "context": _SPECS_PARAMS["properties"]["tasks"]["items"]["properties"]["context"]}}
# Qui a répondu, dans `routed` (texte vu par la voix, validé en relecture le 03.11) ; le modèle reste aux traces.
ROUTER_ROLES = {"ship": "exécution technique", "deep": "analyse approfondie"}
# Reprise après une carte d'un enfant de ROUTEUR, notée dans le fil de la voix (validé en relecture le 03.11) ; ailleurs,
# le gabarit d'avant (`[sous-agent {id}] repris après la carte : …`), inchangé.
ROUTER_RESUMED_NOTE = "[sous-agent {id} — {role}] repris après la carte : {status}, {exit_reason} — {summary}"
ROUTER_MODEL = "mistral/mistral5-nano-95b-a7b"
TRACE_ONLY = ("model", "readonly", "rule")  # champs de `routed` gardés au journal, retirés du résultat rendu à la voix
ROUTER_DEPTH = 2  # voix (0) → routeur (1) → ship/deep (2) ; ship/deep ne délèguent pas
# Fournisseur du modèle du routeur, posé par `build_kernel` drapeau allumé ; None = drapeau éteint (rien ne change).
ROUTER: dict[str, Any] = {"provider": None}


def router_on() -> bool:
    return ROUTER.get("provider") is not None


def person_request(ctx: ToolContext) -> str:
    """Le message de la personne du tour en cours (caviardé par les invariants d'entrée), vide hors tour ou pour la
    suite d'une carte (`origin` posé par le noyau : ce n'est pas un texte de la personne)."""
    inp = getattr(getattr(ctx, "turn", None), "input", None)
    if inp is None or getattr(inp, "origin", ""):
        return ""
    return str(getattr(inp, "text", "") or "")


def voice_delegate_spec(effect_of: Any = None) -> ToolSpec:
    """Le `delegate` de la voix quand le routeur est allumé : tâches seulement, bloquant."""
    return ToolSpec(name="delegate", core=False, source=SOURCE, effect=Effect.WRITE, effect_of=effect_of,
                    description=ROUTER_VOICE_DESCRIPTION, parameters=_VOICE_PARAMS)


def voice_thread() -> bool:
    """Fil courant de profondeur 0 (la voix), ou hors tour."""
    from nokker.tools.scope import current_thread

    return (current_thread() or "").count("/sa-") == 0


_VOICE_PARAMS: dict[str, Any] = {
    "type": "object", "required": ["tasks"], "properties": {
        "tasks": {"type": "array", "minItems": 1, "maxItems": MAX_TASKS, "items": {
            "type": "object", "required": ["goal"], "properties": {
                "goal": _SPECS_PARAMS["properties"]["tasks"]["items"]["properties"]["goal"],
                "context": _SPECS_PARAMS["properties"]["tasks"]["items"]["properties"]["context"],
                "output_schema": _SPECS_PARAMS["properties"]["tasks"]["items"]["properties"]["output_schema"]}}}}}


def read_only_ok(spec: Any, arguments: dict[str, Any] | None = None) -> bool:
    """Enfant en lecture seule : seul un effet READ explicite passe, déclaré ET (si les arguments sont connus) classé
    READ pour CET appel. Spec absente, effet inconnu ou non déclaré, classement qui lève : refusé (fail closed)."""
    try:
        if spec is None or spec.effect is not Effect.READ:
            return False
        if arguments is None or spec.effect_of is None:
            return True
        return spec.effect_of(arguments) is Effect.READ  # classement qui lève : refusé (pas le repli du noyau)
    except Exception:  # noqa: BLE001
        return False


def readonly_refusal(name: str) -> str:
    return refused_text(mt.pick(mt.DELEGATE_READONLY).format(name=name))


class _ReadonlyProvenance:
    """Provenance d'un enfant en lecture seule : le registre est celui du fil racine (l'enfant hérite de ce que le parent
    a lu), mais une décision « carte » devient le REFUS de la même règle, avec le texte de refus de la provenance : un
    enfant ne pose jamais de carte et rien ne passe en silence."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def check(self, call: Any, spec: Any, turn: Any) -> list[Any]:
        from nokker.core.turn import Decision
        from nokker.qa import provenance as pv

        out = []
        for v in self._inner.check(call, spec, turn):
            if v.decision is Decision.HITL:
                fam = v.rule.partition(":")[2]
                tail = pv.TAIL["refus"][pv.RULE_SUBJECT.get(fam, ("", "f"))[1]]
                reason = v.reason[:-len(pv.TAIL["carte"])] + tail if v.reason.endswith(pv.TAIL["carte"]) \
                    else v.reason + tail
                v = dataclasses.replace(v, decision=Decision.DENY, reason=reason, strength=None, code="provenance")
            out.append(v)
        return out

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class _DeniedGates:
    """Portes d'un enfant : un outil INTERDIT à un sous-agent (`DENIED_FOR_CHILD`, rôle relecteur, outils retirés du fil) est refusé AVANT
    les autres portes — jamais une carte pour un appel que l'enfant n'a pas le droit de faire (le registre de l'enfant ne le montre pas, mais
    un appel par son nom, halluciné ou injecté, arriverait sinon aux portes et poserait une carte qui trompe la personne)."""

    def __init__(self, inner: Any, denied: tuple[str, ...], child: Any = None) -> None:
        self._inner, self._denied, self._child = inner, denied, child

    def action(self, call: Any, spec: Any, turn: Any) -> list[Any]:
        if any(fnmatch.fnmatchcase(str(call.name), p) for p in self._denied):
            if self._child is not None and str(call.name) not in self._child.denied_tools:
                self._child.denied_tools.append(str(call.name))  # le parent le saura : rien ne doit laisser croire que c'est fait
            from nokker.core.turn import Decision, Gate, Verdict
            from nokker.tools.registry import unknown_tool_result

            # Même texte que le registre de l'enfant pour un outil qu'il ne montre pas (« outil inconnu ») : aucun texte nouveau.
            return [Verdict(gate=Gate.ACTION, decision=Decision.DENY, layer=1, rule=DENIED_RULE,
                            reason=unknown_tool_result(str(call.name)).content, subject=call.id)]
        return self._inner.action(call, spec, turn)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class _ReadonlyGates:
    """Portes d'un enfant en lecture seule : tout appel non READ est refusé (DENY, jamais de carte), avant même le
    registre. Couvre la boucle, `script_tool_call` (execute_code) et l'appel direct ; le reste passe aux portes du parent."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def action(self, call: Any, spec: Any, turn: Any) -> list[Any]:
        if not read_only_ok(spec, call.arguments):
            from nokker.core.turn import Decision, Gate, Verdict

            return [Verdict(gate=Gate.ACTION, decision=Decision.DENY, layer=1, rule=READONLY_RULE,
                            reason=mt.pick(mt.DELEGATE_READONLY).format(name=call.name), subject=call.id)]
        from nokker.core.turn import Decision

        # Aucune carte depuis un enfant en lecture seule : toute décision HITL des portes (règles de l'utilisateur,
        # invariants, autre) devient un DENY de la même règle, avec son motif.
        return [dataclasses.replace(v, decision=Decision.DENY, strength=None) if v.decision is Decision.HITL else v
                for v in self._inner.action(call, spec, turn)]

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)
TIER_INVALID = mt.DELEGATE_TIER_INVALID["fr"]
TIER_NOT_SERVED = mt.DELEGATE_TIER_NOT_SERVED["fr"]
TIER_NO_DEEP = mt.DELEGATE_TIER_NO_DEEP["fr"]
FORK_NOTE = mt.DELEGATE_FORK_NOTE["fr"]  # figé ; langue du tour : `model_texts`
FORK_UNAVAILABLE = mt.DELEGATE_FORK_UNAVAILABLE["fr"]
_STATUS_PARAMS: dict[str, Any] = {"type": "object", "properties": {
    "ids": {"type": "array", "items": {"type": "string"}, "description": "child_id à lire (défaut : tous)"},
    "wait_s": {"type": "number", "minimum": 0, "maximum": MAX_STATUS_WAIT_S,
               "description": "attendre au plus N s que ces enfants aient fini (défaut 0)"}}}
_CANCEL_PARAMS: dict[str, Any] = {"type": "object", "properties": {
    "ids": {"type": "array", "items": {"type": "string"}, "description": "child_id à arrêter (défaut : tous)"}}}


# ─────────────────────────────── schéma de sortie ───────────────────────────────


def _schema_module() -> Any | None:
    try:
        from tools import delegation_output_schema as m  # brique amont, si présente
        return m
    except Exception:  # noqa: BLE001 — absente (CI unitaire) : repli maison
        return None


def coerce_schema(raw: Any) -> tuple[dict[str, Any] | None, str | None]:
    if raw in (None, "", {}):
        return None, None
    m = _schema_module()
    if m is not None:
        try:
            schema, err = m.coerce_output_schema(raw)
        except Exception:  # noqa: BLE001
            pass
        else:  # la validation est celle de la brique ; ses messages anglais sont remplacés par nos textes
            return schema, (_local_schema_error(raw, err) if err else None)
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return None, mt.pick(mt.DELEGATE_SCHEMA_NOT_JSON)
    if not isinstance(raw, dict):
        return None, mt.pick(mt.DELEGATE_SCHEMA_NOT_OBJECT)
    return raw, None


def _local_schema_error(raw: Any, err: str) -> str:
    """Message de la brique amont (anglais) → notre texte dans la langue du tour, même sens."""
    if "non-JSON string" in err:
        return mt.pick(mt.DELEGATE_SCHEMA_NOT_JSON)
    if err.startswith("output_schema must be a JSON Schema object"):
        return mt.pick(mt.DELEGATE_SCHEMA_NOT_OBJECT)
    path = "$"
    try:  # chemin du champ fautif, relu par la bibliothèque de validation elle-même
        from jsonschema.validators import validator_for  # type: ignore[import-untyped]
        schema = json.loads(raw) if isinstance(raw, str) else raw
        validator_for(schema).check_schema(schema)
    except Exception as exc:  # noqa: BLE001
        parts = list(getattr(exc, "absolute_path", None) or [])
        path += "".join(f"[{p}]" if isinstance(p, int) else f".{p}" for p in parts)
    return mt.pick(mt.DELEGATE_SCHEMA_INVALID).format(path=path)


def append_contract(context: str, schema: dict[str, Any]) -> str:
    """Toujours NOTRE bloc, dans la langue du tour (la brique amont écrit le sien en anglais)."""
    block = mt.pick(mt.DELEGATE_OUTPUT_CONTRACT) + json.dumps(schema, ensure_ascii=False)
    return f"{context}\n\n{block}" if context else block


def _json_candidate(text: str) -> str:
    t = (text or "").strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", t, re.DOTALL)
    if fence:
        t = fence.group(1).strip()
    if not t.startswith(("{", "[")):
        i, j = t.find("{"), t.rfind("}")
        if i != -1 and j > i:
            t = t[i:j + 1]
    return t


_TYPES = {"string": str, "number": (int, float), "integer": int, "boolean": bool, "array": list, "object": dict}


def _check(value: Any, schema: dict[str, Any], path: str, errors: list[str]) -> None:
    typ = schema.get("type")
    if isinstance(typ, str) and typ in _TYPES:
        ok = isinstance(value, _TYPES[typ]) and not (typ in ("number", "integer") and isinstance(value, bool))
        if not ok:
            errors.append(f"{path or '$'} : type {typ} attendu")
            return
    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path or '$'} : valeur hors de {schema['enum']}")
    if isinstance(value, dict):
        for key in schema.get("required") or []:
            if key not in value:
                errors.append(f"{path or '$'} : champ requis « {key} » absent")
        for key, sub in (schema.get("properties") or {}).items():
            if key in value and isinstance(sub, dict):
                _check(value[key], sub, f"{path}.{key}", errors)
    if isinstance(value, list) and isinstance(schema.get("items"), dict):
        for i, item in enumerate(value):
            _check(item, schema["items"], f"{path}[{i}]", errors)


def _local_reply_errors(errors: list[Any], lang: str | None) -> list[str]:
    """Erreurs de validation de la brique (anglais) → nos textes ; le chemin du champ fautif est gardé entre guillemets."""
    out = []
    for e in errors:
        e = str(e)
        if e.startswith("Response was empty"):
            out.append(mt.pick(mt.DELEGATE_REPLY_EMPTY, lang))
        elif e.startswith("Response is not valid JSON"):
            out.append(mt.pick(mt.DELEGATE_REPLY_NOT_JSON, lang))
        else:
            m = re.match(r"(\$[^:]*): ", e)
            out.append(mt.pick(mt.DELEGATE_REPLY_FIELD_INVALID, lang).format(path=m.group(1) if m else "$"))
    return out


def validate_reply(text: str, schema: dict[str, Any], lang: str | None = None) -> tuple[bool, list[str]]:
    m = _schema_module()
    if m is not None:
        try:
            ok, errors = m.validate_output(text, schema)
            return bool(ok), _local_reply_errors(list(errors), lang)
        except Exception:  # noqa: BLE001
            pass
    try:
        value = json.loads(_json_candidate(text))
    except ValueError:
        return False, [mt.pick(mt.DELEGATE_REPLY_NOT_JSON, lang)]
    errors: list[str] = []
    _check(value, schema, "", errors)
    return not errors, errors


def retry_message(errors: list[str], lang: str | None = None) -> str:
    return mt.pick(mt.DELEGATE_RETRY, lang).format(errors=" ; ".join(errors[:10]))


# ─────────────────────────────── git dans le bac à sable ───────────────────────────────


def _git(cwd: str, *args: str) -> str:
    """Commande git, hooks du dépôt désactivés, sans invite."""
    return f"GIT_TERMINAL_PROMPT=0 git {NO_HOOKS} -C {shlex.quote(cwd)} " + " ".join(shlex.quote(a) for a in args)


def resolve_repo_root(run: Run, cwd: str) -> str | None:
    rc, out = run(_git(cwd, "rev-parse", "--show-toplevel"))
    top = out.strip().splitlines()[-1].strip() if rc == 0 and out.strip() else ""
    return top or None


def supports_relative_paths(run: Run) -> bool:
    """git >= 2.48 sait `worktree add --relative-paths`."""
    rc, out = run("git --version")
    m = re.search(r"(\d+)\.(\d+)", out or "")
    return rc == 0 and bool(m) and (int(m.group(1)), int(m.group(2))) >= (2, 48)


def _no_links(*paths: str) -> str:
    """Test shell « aucun de ces chemins n'est un lien symbolique » (chaque composant nommé, pas ses parents)."""
    return " && ".join(f"[ ! -L {shlex.quote(p)} ]" for p in paths)


def _inside(path: str, top: str) -> bool:
    """`path` est-il `top` ou en dessous (chemins absolus normalisés, sans `..`) ?"""
    if not posixpath.isabs(path) or not posixpath.isabs(top) or ".." in path.split("/") or ".." in top.split("/"):
        return False
    path, top = posixpath.normpath(path), posixpath.normpath(top)
    return path == top or path.startswith(top.rstrip("/") + "/")


def ensure_excluded(run: Run, repo: str, gdir: str | None = None) -> bool:
    """Ajoute `.nokker/` à `info/exclude` du dossier git commun du dépôt (jamais au `.gitignore` versionné), une seule
    fois, en UNE commande qui ne suit aucun lien symbolique (dossier git, `info`, `exclude` : contrôlés avant et après le
    `mkdir`, `exclude` doit être un fichier ordinaire s'il existe). `gdir` : dossier git commun déjà résolu et vérifié."""
    gdir = gdir or _common_dir(run, repo)
    if not gdir:
        return False
    info = posixpath.join(gdir, "info")
    f = posixpath.join(info, "exclude")
    qf = shlex.quote(f)
    rc, _ = run(f"{_no_links(gdir, info, f)} && mkdir -p -- {shlex.quote(info)} && {_no_links(info, f)} && "
                f"{{ [ ! -e {qf} ] || [ -f {qf} ]; }} && "
                f"{{ grep -qxF '.nokker/' {qf} 2>/dev/null || printf '.nokker/\\n' >> {qf}; }}")
    return rc == 0


def _drop_dirs(git: Run, cwd: str) -> None:
    """Échec de création : retire `.nokker/worktrees` puis `.nokker` s'ils sont VIDES (`rmdir` ne suit pas de lien et
    ne retire rien qui contient quelque chose)."""
    wts = posixpath.join(cwd, WORKTREES_DIR)
    git(f"rmdir -- {shlex.quote(wts)} {shlex.quote(posixpath.dirname(wts))} 2>/dev/null; true")


def _refuse(refused: list[str] | None) -> None:
    """Refus de création pour une cause de SÛRETÉ (garde-fou, échec de préparation) : noté pour choisir le texte du refus."""
    if refused is not None:
        refused.append("unsafe")
    return None


def create_worktree(run: Run, cwd: str, child_id: str, relative_paths: bool | None = None,
                    refused: list[str] | None = None) -> dict[str, Any] | None:
    """Worktree d'un enfant sous `<cwd>/.nokker/worktrees/<id>` (chemins tels que le bac à sable les voit).
    None = pas d'isolation possible (pas de dépôt, pas de commit, échec de git, garde-fou).

    Toutes les commandes (`rev-parse`, ajout à `info/exclude`, `mkdir`, `worktree add`, réécriture relative, retrait en
    cas d'échec) passent par `run.fresh` quand `_sandbox_run` l'a posée (processus NEUF, environnement fixé, jamais le
    shell persistant du bac, où un `cd`, une fonction ou un alias `git`, un `GIT_DIR`/`GIT_WORK_TREE` exportés par une
    commande approuvée redirigeraient ces écritures). Un `run` sans `fresh` (appel direct, git de l'hôte) sert tel quel.
    `cwd` est le dossier de la session (connu du noyau). Garde-fous AVANT toute écriture : chemin exactement
    `<cwd>/.nokker/worktrees/<nom>` (`_removable`) ; dépôt (`--show-toplevel`, lu par le processus neuf) = `cwd` ou un
    de ses parents ; dossier git commun DANS ce dépôt, aucun lien symbolique entre le dépôt et lui ; aucun lien sur
    `.nokker`, `worktrees`, le worktree. Échec d'une étape : rien n'est gardé (worktree et branche retirés, dossiers vides
    retirés). `refused` (optionnel) reçoit « unsafe » quand le refus vient d'un garde-fou ou d'un échec de préparation (et non
    de l'absence de dépôt ou de commit) : le modèle reçoit alors un texte qui ne l'envoie pas vers le chemin sans isolation."""
    fresh = getattr(run, "fresh", None)
    git: Run = fresh if callable(fresh) else run
    name = re.sub(r"[^A-Za-z0-9_.-]", "-", child_id)
    path = posixpath.join(cwd, WORKTREES_DIR, name)
    branch = BRANCH_PREFIX + name
    if not _removable({"path": path, "branch": branch}, cwd):
        logger.warning("sous-agent : chemin de worktree refusé %r", path)
        return _refuse(refused)
    rc, out = git(f"cd -- {shlex.quote(cwd)} && pwd -P")
    real = out.strip().splitlines()[-1].strip() if rc == 0 and out.strip() else ""
    repo = resolve_repo_root(git, cwd)
    if not repo:
        return None
    if not real or not _inside(real, repo):
        logger.warning("sous-agent : dépôt %r qui ne contient pas le dossier de la session %r", repo, cwd)
        return _refuse(refused)
    rc, out = git(_git(repo, "rev-parse", "HEAD"))
    base = out.strip().splitlines()[-1].strip() if rc == 0 and out.strip() else ""
    if not base:
        return None
    common = _common_dir(git, repo)
    if not common or common == posixpath.normpath(repo) or not _inside(common, repo):
        logger.warning("sous-agent : dossier git commun %r hors du dépôt %r", common, repo)
        return _refuse(refused)
    parts = posixpath.relpath(common, posixpath.normpath(repo)).split("/")
    if git(_no_links(*(posixpath.join(repo, *parts[:i + 1]) for i in range(len(parts)))))[0] != 0:
        logger.warning("sous-agent : lien symbolique vers le dossier git du dépôt %r", repo)
        return _refuse(refused)
    wts = posixpath.dirname(path)
    nokker = posixpath.dirname(wts)
    free = f"{_no_links(nokker, wts, path)} && [ ! -e {shlex.quote(path)} ]"
    if git(free)[0] != 0:  # avant toute écriture (exclude compris)
        logger.warning("sous-agent : lien symbolique ou chemin occupé sous %r", wts)
        return _refuse(refused)
    if not ensure_excluded(git, repo, common):
        logger.warning("sous-agent : .git/info/exclude non mis à jour")
        return _refuse(refused)
    if git(f"{_no_links(nokker, wts)} && mkdir -p -- {shlex.quote(wts)} && {free}")[0] != 0:
        logger.warning("sous-agent : lien symbolique ou chemin occupé sous %r", wts)
        _drop_dirs(git, cwd)
        return _refuse(refused)
    rel = supports_relative_paths(git) if relative_paths is None else relative_paths
    args = ["worktree", "add"] + (["--relative-paths"] if rel else []) + ["-b", branch, path, base]
    rc, out = git(_git(repo, *args))
    if rc != 0:
        logger.warning("sous-agent : git worktree add a échoué : %s", out.strip()[:300])
        _drop_dirs(git, cwd)
        return _refuse(refused)
    if not rel and not _relativize(git, repo, path, common):
        # Un worktree aux chemins absolus serait cassé de l'autre côté du montage : on n'en garde pas.
        git(_git(repo, "worktree", "remove", "--force", path))
        git(_git(repo, "branch", "-D", branch))
        _drop_dirs(git, cwd)
        return _refuse(refused)
    return {"path": path, "branch": branch, "repo_root": repo, "base_commit": base, "relative_paths": True,
            "subdir": posixpath.relpath(path, cwd)}


def _relativize(run: Run, repo: str, wt: str, common: str | None = None) -> bool:
    """Repli pour git < 2.48 : réécrit `<wt>/.git` (« gitdir: … ») et `<admin>/gitdir` en chemins relatifs. `common` :
    le dossier d'administration doit être sous `<common>/worktrees/`."""
    rc, out = run(_git(wt, "rev-parse", "--absolute-git-dir"))
    admin = out.strip().splitlines()[-1].strip() if rc == 0 and out.strip() else ""
    if not admin:
        return False
    if common and (not _inside(admin, posixpath.join(common, "worktrees"))
                   or posixpath.normpath(admin) == posixpath.join(common, "worktrees")):
        return False
    dotgit = posixpath.join(wt, ".git")
    to_admin = posixpath.relpath(admin, wt)
    back = posixpath.relpath(dotgit, admin)
    rc, _ = run(f"printf 'gitdir: %s\\n' {shlex.quote(to_admin)} > {shlex.quote(dotgit)} && "
                f"printf '%s\\n' {shlex.quote(back)} > {shlex.quote(posixpath.join(admin, 'gitdir'))}")
    if rc != 0:
        return False
    rc, _ = run(_git(wt, "rev-parse", "--git-dir"))  # le worktree doit rester lisible
    return rc == 0


_WT_NAME = re.compile(r"[A-Za-z0-9_.-]+")


def _removable(info: dict[str, Any], root: str | None) -> bool:
    """Le worktree peut-il être SUPPRIMÉ ? Seulement `<racine>/.nokker/worktrees/<nom>` (forme exacte de
    `create_worktree`) : chemin absolu sans `..`, nom sûr, branche `nokker/sa-<nom>`, et, racine de la session connue
    (`run.root`), son dossier des worktrees. Rien qui viendrait d'ailleurs (état relu, valeur forgée) n'est effacé."""
    path, branch = str(info.get("path") or ""), str(info.get("branch") or "")
    parent, name = posixpath.split(path)
    if not posixpath.isabs(path) or ".." in path.split("/") or name in ("", ".") or not _WT_NAME.fullmatch(name):
        return False
    if branch != BRANCH_PREFIX + name:
        return False
    parent = posixpath.normpath(parent)
    if root:
        return parent == posixpath.normpath(posixpath.join(root, WORKTREES_DIR))
    return parent.endswith("/" + WORKTREES_DIR)


def _common_dir(git: Run, cwd: str) -> str:
    rc, out = git(_git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    last = out.strip().splitlines()[-1].strip() if rc == 0 and out.strip() else ""
    return posixpath.normpath(last) if last else ""


def finalize_worktree(run: Run, info: dict[str, Any], prune: bool = True) -> dict[str, Any]:
    """Inspecte le worktree d'un enfant et ne le supprime qu'avec la PREUVE de 0 commit et d'un arbre propre.

    Toutes les commandes (inspection, retrait, élagage, existence) passent par `run.fresh` quand `_sandbox_run` l'a posée
    (`fresh_command` de la source : processus NEUF, environnement fixé, jamais le shell persistant du bac, où un `cd`, une
    fonction ou un alias `git`/`rm`/`test` posés par une commande approuvée pourraient répondre « 0 commit, propre » sur
    un worktree qui a du travail). Un `run` sans sonde (appel direct, git par un sous-processus de l'hôte) sert tel quel.
    Une suppression ne suit jamais un chemin résolu par ce shell : le chemin est celui calculé par le noyau, vérifié
    (`_removable`, aucun lien symbolique sur le chemin) ; le dépôt (`repo_root`, noté à la création) doit être
    celui du worktree (même dossier git commun), sinon rien n'est supprimé."""
    fresh = getattr(run, "fresh", None)
    git: Run = fresh if callable(fresh) else run
    path, branch, repo, base = info["path"], info["branch"], info["repo_root"], info.get("base_commit", "")
    payload: dict[str, Any] = {"path": path, "branch": branch, "commits": 0, "dirty": False, "kept": True}
    failed: list[str] = []
    rc, out = git(_git(path, "rev-list", "--count", f"{base}..HEAD")) if base else (1, "base inconnue")
    try:
        payload["commits"] = int(out.strip().splitlines()[-1]) if rc == 0 else 0
        if rc != 0:
            failed.append("commits")
    except (ValueError, IndexError):
        failed.append("commits")
    rc, out = git(_git(path, "status", "--porcelain"))
    if rc == 0:
        payload["dirty"] = bool(out.strip())
    else:
        failed.append("dirty")
    if failed:
        payload["inspection_failed"] = True
        payload["note"] = mt.pick(mt.DELEGATE_INSPECTION_FAILED).format(failed=", ".join(failed))
        return payload
    if prune and payload["commits"] == 0 and not payload["dirty"]:
        if not _removable(info, getattr(run, "root", None)):
            logger.warning("sous-agent : worktree %r hors de la racine des worktrees, conservé", path)
            return payload
        parent = posixpath.dirname(path)
        links = " && ".join(f"[ ! -L {shlex.quote(p)} ]" for p in (posixpath.dirname(parent), parent, path))
        if git(links)[0] != 0:
            logger.warning("sous-agent : lien symbolique sur le chemin du worktree %r, conservé", path)
            return payload
        common = _common_dir(git, path)
        if not common or common != _common_dir(git, repo):
            logger.warning("sous-agent : le dépôt %r n'est pas celui du worktree %r, conservé", repo, path)
            return payload
        rc, _ = git(_git(repo, "worktree", "remove", "--force", path))
        if rc != 0:  # preuve acquise : repli par suppression directe puis élagage
            git(f"{links} && rm -rf -- {shlex.quote(path)}")
            git(_git(repo, "worktree", "prune"))
        git(_git(repo, "branch", "-D", branch))
        # Le worktree reste-t-il ? La sonde de `run` (`_sandbox_run` : `path_exists` de la source, lecture de l'hôte en
        # local, processus neuf en docker/kubernetes) ; sinon `test -e` par `git` (processus neuf si `run.fresh`).
        exists = getattr(run, "exists", None)
        if callable(exists):
            payload["kept"] = bool(exists(path))
        else:
            rc, _ = git(f"test -e {shlex.quote(path)}")
            payload["kept"] = rc == 0
    return payload


def worktree_context_note(info: dict[str, Any]) -> str:
    return mt.pick(mt.DELEGATE_WORKTREE_NOTE).format(path=info["path"], branch=info["branch"])


# ─────────────────────────────── enfants ───────────────────────────────


@dataclass
class _Child:
    index: int
    id: str
    thread_id: str
    task: dict[str, Any]
    schema: dict[str, Any] | None
    info: dict[str, Any] | None = None
    note: str = ""
    last_activity: float = 0.0
    started: bool = False
    parent_thread_id: str = ""
    code: Any = None  # source de code du fil parent (résolue par for_thread)
    cancelled: bool = False
    lang: str | None = field(default_factory=lambda: norm_lang(current_lang()))  # langue du tour du parent
    done: threading.Event = field(default_factory=threading.Event)
    result: dict[str, Any] = field(default_factory=dict)
    tokens: int = 0
    cost: float | None = None
    background: bool = False
    kernel: Any = None  # le noyau de l'enfant (son `cancel` vise SON fil)
    last_tool: str | None = None
    created: float = field(default_factory=time.monotonic)
    # Durée figée à la finalisation (e2e du 1.11) : un enfant fini ne « vieillit » plus dans `delegate_status`.
    elapsed_final: float | None = None
    final: dict[str, Any] | None = None  # résultat finalisé (worktree inspecté) ; None tant qu'il tourne
    finalized: threading.Event = field(default_factory=threading.Event)
    denied_tools: list[str] = field(default_factory=list)  # outils interdits à l'enfant qu'il a tenté d'appeler (noms bruts, sans doublon)
    parked: bool = False  # arrêté sur une carte : noyau, registre et source gardés pour l'exécution différée
    scoped: Any = None  # source de code ouverte sur son worktree (fermée à la reprise ou à l'abandon)
    run: Any = None  # git dans le bac à sable du parent (finalisation du worktree à la reprise)
    created_at: float = field(default_factory=time.time)  # heure murale (gardée dans l'état local)
    restored: bool = False  # relu de l'état local après un redémarrage : fini, jamais repris
    registry: Any = None  # registre du parent résolu à l'appel (`bind` d'une fonction : multi-locataire)
    tier: str = ""  # palier imposé par `delegate(tier=…)` ; vide = politique habituelle
    readonly: bool = False  # `delegate(readonly=true)` : le noyau ne laisse passer que les outils READ
    router: bool = False  # enfant « routeur » (`delegate_router`) : lecture + delegate (tier, readonly) seulement
    # Enfant d'un routeur : le fil de la VOIX (racine), où sa reprise après une carte est notée — le tour du routeur
    # est fini, il n'est jamais relancé. Vide : la note va au parent, comme avant.
    voice_thread: str = ""
    rule: str = ""  # enfant d'un routeur : règle du noyau qui a fixé son palier et sa lecture seule (traces)
    model: str = ""  # modèle réel du dernier appel (traces du routeur)
    fork_base: Any = None  # fork : contexte du dernier appel du parent (`Kernel.fork_base`), None = fenêtre neuve

    def touch(self) -> None:
        self.last_activity = time.monotonic()

    def elapsed(self) -> float:
        """Durée depuis le lancement (heure murale pour un enfant relu après un redémarrage)."""
        e = time.time() - self.created_at if self.restored else time.monotonic() - self.created
        return round(max(0.0, e), 1)

    def freeze(self) -> None:
        """Fige la durée à la finalisation (une fois)."""
        if self.elapsed_final is None:
            self.elapsed_final = self.elapsed()

    def cancel(self, reason: str = "cancelled", summary: str = "") -> bool:
        """Arrête l'enfant (une fois) : résultat `interrupted`, outils muets, noyau prévenu. False s'il avait fini."""
        summary = summary or mt.pick(mt.DELEGATE_CANCELLED)
        if self.parked and not self.cancelled:  # en attente d'une carte : il ne la reprendra pas
            self.cancelled = True
            self.result = {"status": "interrupted", "exit_reason": reason,
                           "summary": summary + mt.pick(mt.DELEGATE_CANCELLED_PARKED)}
            if self.final is not None:
                self.final = {**self.final, **self.result}
            self.freeze()
            return True
        if self.done.is_set() or self.cancelled or self.final is not None:
            return False
        self.cancelled = True
        self.result = {"status": "interrupted", "exit_reason": reason, "summary": summary}
        self.stop_kernel()
        return True

    def stop_kernel(self) -> None:
        k = self.kernel
        if k is not None and callable(getattr(k, "cancel", None)):
            try:
                k.cancel(self.thread_id)
            except Exception:  # noqa: BLE001 — l'annulation du noyau est un plus : les outils sont déjà muets
                logger.debug("cancel du noyau enfant %s a levé", self.id, exc_info=True)


class _ChildObserver:
    """`TurnObserver` du Kernel enfant : relaie la progression et nourrit l'observateur du parent (BubbleHub) sans le
    remplacer. Toute exception est avalée ici et par la boucle."""

    def __init__(self, child: _Child, emit: Callable[[str, dict[str, Any]], None], parent: Any | None,
                 on_resumed: Callable[[_Child, Any], None] | None = None) -> None:
        self._child, self._emit, self._parent, self._on_resumed = child, emit, parent, on_resumed

    def _fwd(self, method: str, *args: Any) -> Any:
        if self._parent is None:
            return None
        try:
            return getattr(self._parent, method)(*args)
        except Exception:  # noqa: BLE001
            logger.debug("observateur parent %s a levé", method, exc_info=True)
            return None

    def context_for(self, thread_id: str) -> list[str]:
        return self._fwd("context_for", thread_id) or []

    def turn_started(self, turn: Any) -> None:
        self._child.touch()
        self._fwd("turn_started", turn)

    def tool_call(self, turn: Any, call: Any) -> None:
        self._child.touch()
        self._child.last_tool = getattr(call, "name", None)
        if self._child.cancelled:  # annulé avant que son tour ne démarre (qui efface les annulations d'avant)
            self._child.stop_kernel()
        self._fwd("tool_call", turn, call)

    def tool_result(self, turn: Any, call: Any, result: Any, ms: int) -> None:
        self._child.touch()
        self._emit("subagent.progress", {"parent_thread_id": self._child.parent_thread_id,
                                         "child_id": self._child.id, "tool": getattr(call, "name", ""), "ms": ms})
        self._fwd("tool_result", turn, call, result, ms)

    def tool_executed(self, turn: Any, call: Any, spec: Any, result: Any) -> str | None:
        return self._fwd("tool_executed", turn, call, spec, result)

    def turn_done(self, turn: Any) -> None:
        self._fwd("turn_done", turn)
        if self._child.parked and self._on_resumed is not None:  # tour de suite d'une carte (exécuteur)
            try:
                self._on_resumed(self._child, turn)
            except Exception:  # noqa: BLE001
                logger.exception("reprise du sous-agent %s", self._child.id)


class _ChildSource:
    """Source du parent vue par l'enfant : sans les outils interdits, et muette une fois l'enfant interrompu.
    Pas de `close` : les ressources appartiennent au parent."""

    def __init__(self, inner: Any, child: _Child, denied: tuple[str, ...]) -> None:
        self._inner, self._child, self._denied = inner, child, denied

    @property
    def inner(self) -> Any:
        """La source du parent, sous l'enveloppe (comme les autres enveloppes de source) : le registre de l'enfant reconnaît ainsi
        ses serveurs MCP (`mcp_required` : sondage du fils, serveur écarté pour le tour) même quand leurs outils sont retirés."""
        return self._inner

    def _is_denied(self, name: str) -> bool:
        return any(fnmatch.fnmatchcase(name, p) for p in self._denied)

    def specs(self) -> list[ToolSpec]:
        ro = self._child.readonly or self._child.router  # le routeur lit ; il fait faire par delegate
        return [s for s in self._inner.specs() if not self._is_denied(s.name) and (not ro or read_only_ok(s))]

    def call(self, name: str, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult:
        if self._child.cancelled:
            why = (mt.pick(mt.DELEGATE_CANCELLED) if self._child.result.get("exit_reason") == "cancelled"
                   else mt.pick(mt.DELEGATE_IDLE))
            return ToolResult(call_id="", name=name, content=mt.pick(mt.DELEGATE_INTERRUPTED).format(why=why),
                              is_error=True)
        if self._is_denied(name):
            return ToolResult(call_id="", name=name, content=f"outil interdit à un sous-agent : {name}", is_error=True)
        if self._child.readonly or self._child.router:  # le noyau, pas le prompt : tout chemin passe ici
            spec = next((s for s in self._inner.specs() if s.name == name), None)
            if not read_only_ok(spec, arguments or {}):
                return ToolResult(call_id="", name=name, content=readonly_refusal(name), is_error=True)
        self._child.touch()
        return self._inner.call(name, arguments, ctx)

    def turn_done(self, thread_id: str) -> None:
        hook = getattr(self._inner, "turn_done", None)
        if callable(hook):
            hook(thread_id)


class DelegateToolSource:
    """`ToolSource` de l'outil `delegate`.

    `kernel_factory(registry, thread_id, observer) -> Kernel` est fourni par le noyau : il construit un Kernel enfant
    (mêmes portes, approbations, juge, fournisseurs que le parent) autour du `registry` filtré et de l'`observer`.
    L'enfant DOIT recopier du parent `max_tokens` (plafond de sortie : 16384 en session de code, avec reprise sur
    `finish_reason` « length ») et `max_calls`, sinon il retombe sur les défauts du Kernel et ses réponses sont coupées :

        def child(registry, thread_id, observer):
            return dataclasses.replace(parent_kernel, tools=registry, observer=observer)
            # replace() garde max_tokens, max_calls, approvals, gates, judge… du parent

    `code_source` est le `CodeToolSource` du parent, ou une source par fil (`SessionCodeTools`) dont `for_thread(tid)`
    donne celle du fil (un fil `<fil>/sa-<id>` a celle de son parent) ; None : pas de dossier de travail, pas de worktree.
    `bind(registry)` donne le registre du parent, dont les sources sont filtrées pour l'enfant.
    `parent_observer` : le BubbleHub du parent, à envelopper (pas remplacer) si l'enfant doit le nourrir."""

    core = False

    def __init__(self, kernel_factory: Callable[..., Any], code_source: Any | None, max_children: int = 3,
                 max_depth: int = 1, idle_timeout_s: float = 600, emit: Callable[[str, dict[str, Any]], None] | None
                 = None, parent_observer: Any | None = None, poll_s: float = 0.05, background: bool = False,
                 max_background: int = MAX_TASKS, note: Callable[[str, str], None] | None = None,
                 state_path: str | os.PathLike[str] | None = None, max_live: int | None = None,
                 require_isolation: bool = False, fork: bool = False, tier: bool = False,
                 tenants: frozenset[str] | None = None, routable: bool = True,
                 tier_choices: list[str] | None = None, tier_provider: Callable[[str], Any] | None = None,
                 tier_descriptions: dict[str, str] | None = None, sandboxed: bool = False) -> None:
        self.kernel_factory, self.code_source = kernel_factory, code_source
        # Session de code du CLOUD : le dossier de travail est celui d'un bac à sable (pod, volume du compte, sortie par le proxy),
        # jamais le dossier réel de l'utilisateur. Sans dépôt git, l'effet de `delegate` y est WRITE tracé et non DESTRUCTIVE.
        self.sandboxed = sandboxed
        self.max_children, self.max_depth, self.idle_timeout_s = max(1, max_children), max_depth, idle_timeout_s
        self._emit_fn, self.parent_observer, self.poll_s = emit, parent_observer, poll_s
        self.background, self.max_background, self.note = background, max(1, max_background), note
        # Sessions de code multi-utilisateur (docs/LOKKAL.md §7.28) : au plus `max_live` enfants VIVANTS (premier plan,
        # fond, en attente d'une carte) pour cette source, refus au-delà ; `require_isolation` : `isolate=true` sans
        # worktree possible est REFUSÉ (jamais de repli sur le dossier de travail : l'effet annoncé était WRITE).
        self.max_live, self.require_isolation = max_live, require_isolation
        # Mode fork (drapeau `delegate_fork`, défaut éteint) : paramètre `fork` au schéma, enfant sur le contexte du
        # parent. Éteint : schéma et comportement d'avant, un `fork` envoyé quand même est ignoré.
        self.fork = fork
        # Palier imposé (drapeau `delegate_tier`, défaut éteint) : paramètre `tier` au schéma. Éteint : schéma et
        # comportement d'avant, un `tier` envoyé quand même est ignoré.
        self.tier = tier
        # `delegate_tiers` : noms de `tiers` choisis par l'hôte, enum du paramètre `tier` ; `tier_provider(nom)` rend le
        # fournisseur de ce palier. None (défaut) : `ship` et `deep`, comme avant.
        self.tier_choices, self.tier_provider = (list(tier_choices) if tier_choices else None), tier_provider
        self.tier_descriptions = dict(tier_descriptions or {})
        # Outils retirés d'un fil (`deny_tools` de la session) : `(thread_id) -> noms`, aussi retirés à ses enfants ;
        # None (défaut) : rien de plus que DENIED_FOR_CHILD.
        self.thread_hidden: Callable[[str], Any] | None = None
        # `tenants` (config `delegate_tenants`) : locataires à qui la source est offerte ; None = tous (inchangé).
        self.tenants = tenants
        self._registry: Any = None
        # `delegate_router` : fils des enfants routeurs de cette source, et traces de leurs enfants (palier, modèle, durée).
        # `routable` faux : jamais de schéma ni de chemin du routeur (prototypes de schéma calculés à l'import).
        self.routable = routable
        self._routers: set[str] = set()
        self._routed: dict[str, list[dict[str, Any]]] = {}
        # Signaux du noyau par fil de routeur (`router_rules`), lus du message de la personne et des tâches de la voix.
        self._signals: dict[str, dict[str, list[str]]] = {}
        self._slots = threading.BoundedSemaphore(self.max_children)
        # Enfants par fil parent : ceux de fond (lus par delegate_status) et ceux de premier plan en cours (pour
        # l'annulation du fil). Un enfant de premier plan sort de la table à la fin de son `delegate`.
        self._by_parent: dict[str, dict[str, _Child]] = {}
        self._parked: dict[str, _Child] = {}  # fil enfant -> enfant en attente d'une carte (ordre d'arrivée)
        self._table_lock = threading.Lock()
        # État local (§7.22.9) : enfants de fond, et enfants en cours ou en attente d'une carte, relus au démarrage.
        self.state_path = state_path
        self._state_lock = threading.Lock()
        self._restore()

    def bind(self, registry: Any) -> None:
        """Le registre du parent ; ou une fonction sans argument qui le rend AU MOMENT de l'appel (noyau multi-locataire :
        le jeu d'outils du locataire courant)."""
        self._registry = registry

    def _parent_registry(self) -> Any:
        reg = self._registry
        if reg is not None and not hasattr(reg, "sources") and callable(reg):
            reg = reg()
        return reg if reg is not None and hasattr(reg, "sources") else None

    def available_for(self, tenant_id: str) -> bool:
        return self.tenants is None or tenant_id in self.tenants

    def _live_locked(self) -> int:
        kids = [c for table in self._by_parent.values() for c in table.values()]
        kids += [c for c in self._parked.values() if c not in kids]
        return sum(1 for c in kids if not c.restored and (c.parked or not c.done.is_set()
                                                          or (c.background and c.final is None)))

    def live_count(self) -> int:
        """Enfants vivants de cette source : en cours, en file, en attente d'une carte, ou de fond pas finalisés."""
        with self._table_lock:
            return self._live_locked()

    # ── ToolSource ──
    def _params(self, background: bool) -> dict[str, Any]:
        extra = {"background": _BACKGROUND_PARAM} if background else {}
        if self.fork:
            extra["fork"] = _FORK_PARAM
        if self.tier:
            extra["tier"] = _TIER_PARAM if self.tier_choices is None else tier_param(self.tier_choices, self.tier_descriptions)
            extra["readonly"] = _READONLY_PARAM
        return {**_SPECS_PARAMS, "properties": {**_SPECS_PARAMS["properties"], **extra}} if extra else _SPECS_PARAMS

    def _router_role(self) -> str:
        """`voice` (profondeur 0 ou hors tour), `router` (fil d'un enfant routeur de cette source) ou `` (sans routeur,
        ou un autre fil)."""
        if not router_on() or not self.routable:
            return ""
        from nokker.tools.scope import current_thread

        thread = current_thread() or ""
        if thread in self._routers:
            return "router"
        return "voice" if self.depth_of(thread) == 0 else ""

    def specs(self) -> list[ToolSpec]:
        role = self._router_role()
        if role == "voice":  # la voix confie et attend : ni tier, ni fork, ni readonly, ni fond
            return [voice_delegate_spec(self._effect_of)]
        if role == "router":
            return [self._router_spec()]
        if not self.background and self.code_source is None and self.tier:
            # Conversation (`delegate_tenants`, sans dossier de travail) avec paliers : ni git ni worktree, donc ni ce
            # texte ni `isolate`. Texte vu par le modèle, validé mot pour mot en relecture (Run6, 03.11.2026).
            params = self._params(False)
            params = {**params, "properties": {k: v for k, v in params["properties"].items() if k != "isolate"}}
            return [ToolSpec(
                name="delegate", core=False, source=SOURCE, effect=Effect.WRITE, effect_of=self._effect_of,
                description=CONV_DESCRIPTION if self.tier_choices is None else CONV_DESCRIPTION_NAMED,
                parameters=params)]
        if not self.background:
            return [ToolSpec(
                name="delegate", core=False, source=SOURCE, effect=Effect.WRITE, effect_of=self._effect_of,
                description="Confie des sous-tâches à des sous-agents qui travaillent en parallèle, chacun dans son "
                            "worktree git (branche nokker/sa-<id>) ; rend un résumé par enfant. Bloque jusqu'à leur "
                            "retour.",
                parameters=self._params(False))]
        params = self._params(True)
        return [
            ToolSpec(name="delegate", core=False, source=SOURCE, effect=Effect.WRITE, effect_of=self._effect_of,
                     description="Confie des sous-tâches à des sous-agents qui travaillent en parallèle, chacun dans "
                                 "son worktree git (branche nokker/sa-<id>) ; rend un résumé par enfant. Bloque jusqu'à "
                                 "leur retour, sauf background=true (ids tout de suite).",
                     parameters=params),
            ToolSpec(name="delegate_status", core=False, source=SOURCE, effect=Effect.READ, fresh=True,
                     description="État ou résultat des sous-agents en arrière-plan de ce fil (attente bornée wait_s).",
                     parameters=_STATUS_PARAMS),
            ToolSpec(name="delegate_cancel", core=False, source=SOURCE, effect=Effect.READ, fresh=True,
                     description="Arrête des sous-agents en arrière-plan de ce fil (worktree conservé).",
                     parameters=_CANCEL_PARAMS)]

    def _router_spec(self) -> ToolSpec:
        """Le `delegate` du routeur : tâches (but, contexte ; ni rôle ni output_schema) et palier OBLIGATOIRE, raison
        courte. Ni fork ni fond. `readonly` seulement en session de code : en conversation, le noyau le tranche d'après
        le message (`router_rules.actions`) ; `isolate` seulement en session (worktree)."""
        props: dict[str, Any] = {"tasks": {**_SPECS_PARAMS["properties"]["tasks"], "items": _ROUTER_TASK_ITEM},
                                 "tier": _ROUTER_TIER_PARAM, "reason": _ROUTER_REASON_PARAM}
        if self.code_source is not None:
            props["readonly"] = _READONLY_PARAM
            props["isolate"] = _SPECS_PARAMS["properties"]["isolate"]
        return ToolSpec(name="delegate", core=False, source=SOURCE, effect=Effect.WRITE, effect_of=self._effect_of,
                        description=CONV_DESCRIPTION,
                        parameters={"type": "object", "required": ["tasks", "tier"], "properties": props})

    def _code_for(self, thread_id: str) -> Any | None:
        """La source de code du fil : `for_thread` si la source est par fil (None = pas de session de code)."""
        if self.code_source is None:
            return None
        for_thread = getattr(self.code_source, "for_thread", None)
        return for_thread(thread_id) if callable(for_thread) else self.code_source

    def _roots(self) -> list[str]:
        cs = self.code_source
        if cs is None:
            return []
        if hasattr(cs, "root"):
            return [cs.root]
        sessions = getattr(cs, "sessions", None)  # source par fil : les racines de toutes les sessions ouvertes
        return list(sessions().values()) if callable(sessions) else []

    def _effect_of(self, args: dict[str, Any]) -> Effect:
        """WRITE seulement si l'enfant est confiné à un worktree jetable ; DESTRUCTIVE sinon (voir le docstring).
        `readonly=true` (drapeau `delegate_tier`) : READ, car le noyau filtre ses outils aux READ et refuse tout autre
        appel (`_ChildSource`)."""
        role = self._router_role()
        if role == "voice":
            # `delegate_router` : la voix confie, sans choisir ni outils ni palier. La porte n'est PAS sur cet appel : le
            # routeur ne fait que confier, et chaque enfant passe par les portes outil par outil (mail_move,
            # calendar_delete… ; jamais *_send, DENIED_FOR_CHILD : l'envoi reste à la voix).
            # WRITE (tracé, sans carte), en conversation comme en session (worktree).
            return Effect.WRITE
        if role == "router" and self.code_source is None:
            # Même règle pour le delegate du routeur en conversation (porte : l'outil réel). Sa lecture seule est
            # tranchée par le noyau après coup (`_router_decision`), un `readonly` envoyé quand même est ignoré.
            return Effect.WRITE
        if (self.tier or role == "router") and args.get("readonly") is True:
            return Effect.READ
        if self.tier and self.code_source is None and not self.background:
            # Conversation avec paliers (`delegate_tenants`) : pas de dossier de travail, donc ni `terminal` ni outil de code
            # chez l'enfant ; chacun de ses appels d'outil repasse par les MÊMES portes que ceux du parent (effets,
            # approbations, juge) et c'est LÀ que la carte apparaît au premier effet réel. WRITE (tracé, sans carte) : une
            # carte forte (passkey) pour une simple délégation, même de lecture, n'avait pas de raison de sûreté (06.12).
            return Effect.WRITE
        if self.sandboxed and self.code_source is not None:
            # Bac à sable de la session (cloud) : l'unité d'isolation est le bac à sable, pas le worktree. Chaque appel d'outil de
            # l'enfant repasse par les portes du parent (mode de la session, juge, cartes) : la carte vient au premier effet réel,
            # pas à la délégation. Avant (06.12) : « destructive » sans dépôt, donc carte forte impossible à approuver en bêta.
            return Effect.WRITE
        if args.get("isolate", True) is False or self.code_source is None:
            return Effect.DESTRUCTIVE
        roots = self._roots()  # l'effet ne voit pas le fil : avec une source par fil, TOUTES les racines doivent être git
        return (Effect.WRITE if roots and all(os.path.exists(os.path.join(r, ".git")) for r in roots)
                else Effect.DESTRUCTIVE)

    def emit(self, name: str, payload: dict[str, Any]) -> None:
        if self._emit_fn is None:
            return
        try:
            self._emit_fn(name, payload)
        except Exception:  # noqa: BLE001 — un abonné en panne ne casse jamais un tour
            logger.debug("emit %s a levé", name, exc_info=True)

    @staticmethod
    def depth_of(thread_id: str) -> int:
        return thread_id.count("/sa-")

    def call(self, name: str, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult:
        def out(payload: Any, error: bool = False) -> ToolResult:
            text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
            return ToolResult(call_id="", name=name, content=text, is_error=error)

        if name in ("delegate_status", "delegate_cancel"):
            if not self.background:
                return out(mt.pick(mt.UNKNOWN_TOOL_BARE).format(name=name), True)
            if self.depth_of(ctx.thread_id) >= self.max_depth:
                return out(mt.pick(mt.DELEGATE_NO_NESTED_STATUS), True)
            return self._status_call(arguments or {}, ctx) if name == "delegate_status" \
                else self._cancel_call(arguments or {}, ctx)
        if name != "delegate":
            return out(mt.pick(mt.UNKNOWN_TOOL_BARE).format(name=name), True)
        routing = router_on() and self.routable
        is_router = routing and ctx.thread_id in self._routers
        voice = routing and not is_router and self.depth_of(ctx.thread_id) == 0
        if voice or is_router:  # routeur : jamais en fond, jamais de fork (le noyau attend le compte rendu)
            arguments = {k: v for k, v in (arguments or {}).items() if k not in ("background", "fork")}
        if voice:  # la voix ne choisit ni palier ni lecture seule
            arguments = {k: v for k, v in arguments.items() if k not in ("tier", "readonly")}
            # Ni rôle : `_VOICE_PARAMS` n'a que goal, context, output_schema ; un `role` inventé (« advisor »,
            # « tier-1 »…) faisait échouer tout l'appel (banc B P3, 04.11 : 5 appels perdus sur 21). Ignoré, pas refusé.
            if isinstance(arguments.get("tasks"), list):
                arguments = {**arguments, "tasks": [{k: v for k, v in t.items() if k != "role"}
                                                    if isinstance(t, dict) else t for t in arguments["tasks"]]}
        background = arguments.get("background", False) is True
        if background and not self.background:
            return out(mt.pick(mt.DELEGATE_NO_BACKGROUND), True)
        registry = self._parent_registry()
        if registry is None:
            return out(mt.pick(mt.DELEGATE_NO_REGISTRY), True)
        depth_cap = ROUTER_DEPTH if is_router else self.max_depth  # relevée pour le chemin du routeur seulement
        if self.depth_of(ctx.thread_id) >= depth_cap:
            return out(mt.pick(mt.DELEGATE_DEPTH).format(cap=depth_cap), True)
        tasks = arguments.get("tasks")
        if not isinstance(tasks, list) or not tasks or len(tasks) > MAX_TASKS:
            return out(f"tasks : 1 à {MAX_TASKS} tâches requises", True)
        tier = ""
        rule = ""
        if is_router:  # règles du noyau d'abord (router_rules) : plancher deep, palier par défaut, lecture seule
            tier, readonly, rule = self._router_decision(arguments, ctx)
            if tier.startswith("REFUS:"):
                return out(tier[len("REFUS:"):], True)
            arguments = {**arguments, "tasks": [{k: v for k, v in t.items() if k not in ("output_schema", "role")}
                                                if isinstance(t, dict) else t for t in tasks]}
            tasks = arguments["tasks"]  # le compte rendu de chaque enfant est libre : le routeur les fusionne
        else:
            if self.tier and arguments.get("tier") is not None:
                tier, refusal = self._check_tier(arguments.get("tier"), ctx, self.tier_choices)
                if refusal:
                    return out(refusal, True)
            readonly = self.tier and arguments.get("readonly") is True
        base = None
        if self.fork and arguments.get("fork", False) is True:
            # Le contexte EXACT du dernier appel du parent dans CE tour (et pour CE locataire) ; sinon, refus clair :
            # un but écrit pour un fork est trop court pour une fenêtre neuve.
            getter = getattr(ctx.kernel, "fork_base", None)
            base = getter(ctx.thread_id, ctx.turn_index) if callable(getter) else None
            if base is None:
                return out(mt.pick(mt.DELEGATE_FORK_UNAVAILABLE), True)
        children: list[_Child] = []
        code = self._code_for(ctx.thread_id)
        for i, t in enumerate(tasks):
            if not isinstance(t, dict) or not str(t.get("goal") or "").strip():
                return out(f"tasks[{i}] : goal requis", True)
            if t.get("role", "worker") not in ("worker", "reviewer"):
                return out(mt.pick(mt.DELEGATE_BAD_ROLE).format(i=i), True)
            schema, err = coerce_schema(t.get("output_schema"))
            if err:
                return out(f"tasks[{i}] : {err}", True)
            cid = uuid.uuid4().hex[:8]
            children.append(_Child(index=i, id=cid, thread_id=f"{ctx.thread_id}/sa-{cid}", task=t, schema=schema,
                                   parent_thread_id=ctx.thread_id, code=code, background=background,
                                   registry=registry, fork_base=base, tier=tier, readonly=readonly,
                                   voice_thread=ctx.thread_id.split("/sa-", 1)[0] if is_router else "", rule=rule))
        if voice:  # UN enfant routeur reçoit toutes les tâches ; il choisit qui travaille
            rid = uuid.uuid4().hex[:8]
            request = person_request(ctx)
            texts = [request] + [str(c.task.get(k) or "") for c in children for k in ("goal", "context")]
            router = _Child(index=0, id=rid, thread_id=f"{ctx.thread_id}/sa-{rid}",
                            task={"goal": self._router_goal(children, request), "role": "worker"}, schema=None,
                            parent_thread_id=ctx.thread_id, code=code, background=False, registry=registry,
                            router=True)
            children = [router]
            with self._table_lock:
                self._routers.add(router.thread_id)
                self._routed[router.thread_id] = []
                self._signals[router.thread_id] = {"actions": router_rules.actions(*texts),
                                                   "deep": router_rules.deep_markers(*texts)}
        with self._table_lock:
            if self.max_live is not None:
                live = self._live_locked()
                if live + len(children) > self.max_live:
                    return out(mt.pick(mt.DELEGATE_TOO_MANY).format(live=live, max=self.max_live), True)
            if background:
                live = sum(1 for kids in self._by_parent.values() for c in kids.values()
                           if c.background and c.final is None)
                if live + len(children) > self.max_background:
                    return out(mt.pick(mt.DELEGATE_TOO_MANY_BG).format(live=live, max=self.max_background), True)
            table = self._by_parent.setdefault(ctx.thread_id, {})
            for ch in children:
                table[ch.id] = ch

        run, cwd = self._sandbox_run(ctx.thread_id, code)
        isolate = arguments.get("isolate", True) is not False and not voice  # le routeur ne touche à aucun fichier
        unsafe: list[str] = []  # refus de création pour une cause de SÛRETÉ (garde-fou) : texte dédié, pas « commite d'abord »
        for ch in children:  # worktrees créés l'un après l'autre : un seul git à la fois sur le dépôt
            if ch.router:
                continue  # ses enfants ship/deep auront chacun leur worktree
            if not isolate:
                ch.note = mt.pick(mt.DELEGATE_NOTE_NO_ISOLATE)
            elif run is None:
                ch.note = mt.pick(mt.DELEGATE_NOTE_NO_WORKDIR)
            else:
                try:
                    ch.info = create_worktree(run, cwd, ch.id, refused=unsafe)
                except Exception as e:  # noqa: BLE001
                    logger.warning("worktree de %s : %s", ch.id, e)
                if ch.info is None:
                    ch.note = mt.pick(mt.DELEGATE_NOTE_NO_GIT)
        if isolate and self.require_isolation and not self.sandboxed \
                and any(ch.info is None and not ch.router for ch in children):
            for ch in children:  # rien ne part : les worktrees déjà créés (vides) sont retirés avec la preuve habituelle
                if ch.info is not None and run is not None:
                    try:
                        finalize_worktree(run, ch.info)
                    except Exception:  # noqa: BLE001 — retrait au mieux, le refus reste
                        logger.warning("worktree de %s non retiré", ch.id, exc_info=True)
            with self._table_lock:
                table = self._by_parent.get(ctx.thread_id, {})
                for ch in children:
                    table.pop(ch.id, None)
                if not table:
                    self._by_parent.pop(ctx.thread_id, None)
            return out(mt.pick(mt.DELEGATE_ISOLATION_REFUSED if unsafe else mt.DELEGATE_NO_ISOLATION), True)
        self._persist()  # avant le départ : un redémarrage pendant le travail retrouve enfants et worktrees
        for ch in children:
            started = {"thread_id": ctx.thread_id, "parent_thread_id": ctx.thread_id, "parent_turn": ctx.turn_index,
                       "child_id": ch.id, "child_thread_id": ch.thread_id, "goal": str(ch.task["goal"])[:300]}
            self.emit("subagent.started", {**started, "background": True} if background else started)
            ch.touch()
            cx = contextvars.copy_context()
            threading.Thread(target=cx.run, args=(self._worker, ch, ctx), daemon=True,
                             name=f"nokker-sa-{ch.id}").start()

        if background:
            cx = contextvars.copy_context()  # locataire courant, pour les événements de fin
            threading.Thread(target=cx.run, args=(self._watch, children, run), daemon=True,
                             name=f"nokker-sa-watch-{children[0].id}").start()
            return out({"background": True, "children": [self._view(ch) for ch in children],
                        "note": mt.pick(mt.DELEGATE_BACKGROUND_NOTE)})
        try:
            self._wait(children)
            results = [self._finish(ch, run) for ch in children]
            if voice:  # la voix sait QUI a répondu (role), pas quel modèle : le nom reste aux traces (journal, routeur)
                results = [{k: v for k, v in r.items() if k != "model"} | (
                    {"routed": [{k: v for k, v in t.items() if k not in TRACE_ONLY} for t in r["routed"]]}
                    if "routed" in r else {}) for r in results]
                for r in results:  # la carte d'un enfant (mail_move…) : la voix le sait, comme sans routeur
                    if any(t.get("exit_reason") == "approval_pending" for t in r.get("routed", [])):
                        r["status"], r["exit_reason"] = "interrupted", "approval_pending"
        finally:
            if voice:
                with self._table_lock:
                    for ch in children:
                        self._routers.discard(ch.thread_id)
                        self._routed.pop(ch.thread_id, None)
                        self._signals.pop(ch.thread_id, None)
            with self._table_lock:
                table = self._by_parent.get(ctx.thread_id, {})
                for ch in children:
                    table.pop(ch.id, None)
                if not table:
                    self._by_parent.pop(ctx.thread_id, None)
            self._persist()  # premier plan rendu : seuls ses enfants en attente d'une carte restent dans l'état
        return out(results)

    def _router_decision(self, arguments: dict[str, Any], ctx: ToolContext) -> tuple[str, bool, str]:
        """(palier, lecture seule, règle) d'un appel du routeur ; palier « REFUS:<texte> » si l'appel est refusé.

        - palier : `deep` dès que la demande porte un marqueur de jugement (`router_rules.deep_markers`) — plancher que
          le routeur ne peut pas descendre ; sinon celui du routeur ; absent ou invalide : ship. Deep refusé au compte
          (plafond, non servi) : repli sur ship plutôt qu'un refus, sauf si le routeur l'avait demandé lui-même.
        - lecture seule : en conversation, AUCUNE action demandée (`router_rules.actions`), le routeur ne la choisit
          pas ; en session de code, celle du routeur (`readonly`, défaut faux)."""
        sig = self._signals.get(ctx.thread_id) or {"actions": [], "deep": []}
        asked = arguments.get("tier")
        asked = asked if asked in TIERS else None
        if sig["deep"] and asked != "deep":
            tier, refusal = self._check_tier("deep", ctx)
            rule = "plancher deep (" + ", ".join(sig["deep"][:3]) + ")"
            if refusal:
                tier, rule = "ship", "deep indisponible, repli ship"
        elif asked is None:
            tier, rule = "ship", "palier absent : ship"
        else:
            tier, refusal = self._check_tier(asked, ctx)
            if refusal:
                return "REFUS:" + refusal, False, ""
            rule = f"palier du routeur ({asked})"
        if self.code_source is None:
            readonly = not sig["actions"]
            rule += "; lecture seule (aucune action demandée)" if readonly else \
                "; écriture (action : " + ", ".join(sig["actions"][:3]) + ")"
        else:
            readonly = arguments.get("readonly") is True
            rule += "; lecture seule du routeur" if readonly else "; écriture (session de code)"
        return tier, readonly, rule

    @staticmethod
    def _check_tier(value: Any, ctx: ToolContext, choices: list[str] | None = None) -> tuple[str, str]:
        """(palier, refus). Un enfant ne dépasse pas les droits du parent : palier servi, et pour deep le plafond du
        compte (`deep_per_day`) du locataire courant. `choices` (`delegate_tiers`) : les noms que l'hôte a choisis ; un nom
        qui n'est pas un palier du noyau (`Tier`) est servi par son fournisseur de config, sans autre contrôle ici."""
        from nokker.core.turn import Tier

        if value not in (choices or TIERS):
            return "", mt.pick(mt.DELEGATE_TIER_INVALID) if choices is None else mt.pick(
                mt.DELEGATE_TIER_INVALID_NAMED).format(names=", ".join(choices))
        kernel = ctx.kernel
        providers = getattr(kernel, "providers", None)
        core_tier = next((t for t in Tier if t.value == value), None)
        if providers is not None and core_tier is not None and core_tier not in providers:
            return "", mt.pick(mt.DELEGATE_TIER_NOT_SERVED).format(tier=value)
        limits = getattr(kernel, "limits", None)
        if value == "deep" and limits is not None and hasattr(limits, "deep_available") \
                and not limits.deep_available(ctx.sender):
            return "", mt.pick(mt.DELEGATE_TIER_NO_DEEP)
        return value, ""

    # ── arrière-plan ──
    def _watch(self, children: list[_Child], run: Run | None) -> None:
        """Fil de garde d'un lot de fond : attente (délai d'inactivité), finalisation, avis au parent."""
        try:
            self._wait(children)
        except Exception:  # noqa: BLE001 — la finalisation a lieu quand même
            logger.exception("sous-agents de fond : attente")
        for ch in children:
            ch.freeze()  # la durée s'arrête quand l'enfant a fini, pas quand on le lit
            try:
                ch.final = self._finish(ch, run)
            except Exception as e:  # noqa: BLE001
                logger.exception("sous-agent de fond %s : finalisation", ch.id)
                ch.final = {"task_index": ch.index, "child_id": ch.id, "thread_id": ch.thread_id, "status": "failed",
                            "exit_reason": "exception", "summary": f"{type(e).__name__}: {e}"}
        self._prune(children[0].parent_thread_id)
        self._persist()  # avant de dire « fini » : un résultat lu est un résultat gardé
        for ch in children:
            ch.finalized.set()
        if self.note is not None:
            done = ", ".join(f"{c.id} ({(c.final or {}).get('status')}, {(c.final or {}).get('exit_reason')})"
                             for c in children)
            try:
                self.note(children[0].parent_thread_id, mt.pick(mt.DELEGATE_DONE_NOTE).format(done=done))
            except Exception:  # noqa: BLE001 — l'avis est un plus ; le résultat reste lisible
                logger.debug("note au parent a levé", exc_info=True)

    def _prune(self, parent: str) -> None:
        with self._table_lock:
            table = self._by_parent.get(parent)
            if not table:
                return
            done = [cid for cid, c in table.items() if c.final is not None]
            for cid in done[:max(0, len(done) - KEEP_FINISHED)]:
                table.pop(cid, None)

    def _view(self, ch: _Child, client: bool = False) -> dict[str, Any]:
        """Vue d'un enfant. Fini : durée FIGÉE à la finalisation (avant : recalculée à chaque lecture, elle grimpait).
        `client` (appel direct du propriétaire, hors tour) : `last_tool` gardé aussi dans la vue finale — jamais dans
        celle que lit le modèle, dont le texte ne change pas."""
        elapsed = ch.elapsed_final if ch.final is not None and ch.elapsed_final is not None else ch.elapsed()
        base = {"child_id": ch.id, "thread_id": ch.thread_id, "task_index": ch.index,
                "goal": str(ch.task.get("goal") or "")[:300], "elapsed_s": elapsed}
        if ch.final is not None:
            view = {**ch.final, **base}
            if client and ch.last_tool:
                view["last_tool"] = ch.last_tool
            return view
        view = {**base, "status": "running" if ch.started else "queued"}
        if ch.cancelled:
            view["status"] = "stopping"
        if ch.last_tool:
            view["last_tool"] = ch.last_tool
        if ch.info is not None:
            view["worktree"] = {"path": ch.info["path"], "branch": ch.info["branch"]}
        elif ch.note:
            view["isolated"] = False
        return view

    def _mine(self, thread_id: str, ids: Any) -> tuple[list[_Child], list[str]]:
        with self._table_lock:
            kids = [c for c in self._by_parent.get(thread_id, {}).values() if c.background or c.restored]
        if ids in (None, []):
            return kids, []
        if not isinstance(ids, list):
            raise ValueError("ids : liste de child_id attendue")
        wanted = [str(i) for i in ids]
        by_id = {c.id: c for c in kids}
        return [by_id[i] for i in wanted if i in by_id], [i for i in wanted if i not in by_id]

    def _status_call(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        def out(payload: Any, error: bool = False) -> ToolResult:
            text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
            return ToolResult(call_id="", name="delegate_status", content=text, is_error=error)

        try:
            wait = float(args.get("wait_s") or 0)
            kids, unknown = self._mine(ctx.thread_id, args.get("ids"))
        except (TypeError, ValueError) as e:
            return out(f"arguments invalides : {e}", True)
        deadline = time.monotonic() + max(0.0, min(wait, MAX_STATUS_WAIT_S))
        for ch in kids:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            ch.finalized.wait(left)
        from nokker.core.loop import DIRECT_CHANNEL

        client = getattr(ctx, "channel", None) == DIRECT_CHANNEL  # appel du propriétaire hors tour : pas le modèle
        views = [self._view(ch, client=client) for ch in kids]
        payload: dict[str, Any] = {"children": views,
                                   "running": sum(1 for v in views if v["status"] in ("queued", "running",
                                                                                      "stopping")),
                                   "finished": sum(1 for v in views if v["status"] not in ("queued", "running",
                                                                                           "stopping"))}
        if unknown:
            payload["unknown"] = unknown
        return out(payload)

    def _cancel_call(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        try:
            kids, unknown = self._mine(ctx.thread_id, args.get("ids"))
        except ValueError as e:
            return ToolResult(call_id="", name="delegate_cancel", content=f"arguments invalides : {e}", is_error=True)
        cancelled = [ch.id for ch in kids if ch.cancel()]
        for ch in kids:
            if ch.parked:
                self._unpark(ch)
        self._persist()
        payload: dict[str, Any] = {"cancelled": cancelled}
        if unknown:
            payload["unknown"] = unknown
        return ToolResult(call_id="", name="delegate_cancel", content=json.dumps(payload, ensure_ascii=False))

    def cancel_children(self, thread_id: str) -> int:
        """Annulation d'un fil (`POST /v1/threads/{id}/cancel`) : ses enfants en cours, de fond et de premier plan ; un
        fil `<parent>/sa-<id>` : cet enfant seulement. Rend le nombre d'enfants arrêtés."""
        with self._table_lock:
            if "/sa-" in thread_id:
                parent = thread_id.rsplit("/sa-", 1)[0]
                kids = [c for c in self._by_parent.get(parent, {}).values() if c.thread_id == thread_id]
                parked = [c for c in self._parked.values() if c.thread_id == thread_id]
            else:
                kids = list(self._by_parent.get(thread_id, {}).values())
                parked = [c for c in self._parked.values() if c.parent_thread_id == thread_id]
        kids += [c for c in parked if c not in kids]
        n = sum(1 for ch in kids if ch.cancel())
        for ch in parked:
            self._unpark(ch)
        self._persist()
        return n

    def cancel_all(self) -> int:
        """Tous les enfants de cette source (arrêt du noyau, fermeture de toutes les sessions)."""
        with self._table_lock:
            parents = {*self._by_parent, *(c.parent_thread_id for c in self._parked.values())}
        return sum(self.cancel_children(p) for p in parents)

    # ── état local (redémarrage, §7.22.9) ──
    def _records(self) -> list[dict[str, Any]]:
        """Ce qui survit à un redémarrage : enfants de fond (résultats compris, `KEEP_FINISHED` par fil), enfants de
        premier plan encore en cours, et tout enfant en attente d'une carte. Jamais de noyau, de source ni de secret :
        la tâche, l'état, le résultat et le worktree."""
        with self._table_lock:
            kids = [c for table in self._by_parent.values() for c in table.values()]
            kids += [c for c in self._parked.values() if c not in kids]
        out = []
        for ch in kids:
            finished = ch.final is not None or (not ch.background and ch.done.is_set() and not ch.parked)
            if ch.restored or ch.background or ch.parked or not finished:
                rec: dict[str, Any] = {
                    "child_id": ch.id, "thread_id": ch.thread_id, "parent_thread_id": ch.parent_thread_id,
                    "task_index": ch.index, "goal": str(ch.task.get("goal") or "")[:300],
                    "role": ch.task.get("role", "worker"), "background": ch.background, "parked": ch.parked,
                    "created_at": ch.created_at}
                if ch.voice_thread:
                    rec["voice_thread"] = ch.voice_thread
                if ch.info is not None:
                    rec["worktree"] = {"path": ch.info["path"], "branch": ch.info["branch"]}
                if ch.final is not None and not ch.parked:
                    rec["final"] = ch.final
                    if ch.elapsed_final is not None:
                        rec["elapsed_s"] = ch.elapsed_final
                if ch.last_tool:
                    rec["last_tool"] = ch.last_tool
                out.append(rec)
        return out

    def _persist(self) -> None:
        if not self.state_path:
            return
        from pathlib import Path

        path = Path(self.state_path)
        try:
            with self._state_lock:
                data = json.dumps({"v": 1, "children": self._records()}, ensure_ascii=False, default=str)
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_suffix(".tmp")
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(data)
                os.replace(tmp, path)
        except Exception:  # noqa: BLE001 — l'état local est un plus : un enfant ne tombe jamais pour lui
            logger.warning("état des sous-agents non écrit (%s)", path, exc_info=True)

    def _restore(self) -> None:
        """Démarrage : relit l'état local. Un enfant non fini (en cours, en file, en attente d'une carte) devient
        `interrupted / restart`, worktree conservé (jamais supprimé ici : rien n'est prouvé) ; il n'entre JAMAIS dans
        la table des enfants en attente, donc sa carte reste refusée (`kernel_for_card` → None, jamais le noyau du
        parent). Reprendre un enfant n'est pas fait."""
        if not self.state_path:
            return
        from pathlib import Path

        try:
            raw = json.loads(Path(self.state_path).read_text(encoding="utf-8"))
            records = raw.get("children") if isinstance(raw, dict) else None
        except (OSError, ValueError):
            records = None
        changed = False
        for rec in records if isinstance(records, list) else []:
            try:
                ch = _Child(index=int(rec.get("task_index") or 0), id=str(rec["child_id"]),
                            thread_id=str(rec["thread_id"]), task={"goal": str(rec.get("goal") or ""),
                                                                   "role": rec.get("role", "worker")},
                            schema=None, parent_thread_id=str(rec["parent_thread_id"]),
                            background=bool(rec.get("background")), restored=True,
                            created_at=float(rec.get("created_at") or time.time()),
                            voice_thread=str(rec.get("voice_thread") or ""))
            except (KeyError, TypeError, ValueError):
                continue
            wt = rec.get("worktree") if isinstance(rec.get("worktree"), dict) else None
            final = rec.get("final") if isinstance(rec.get("final"), dict) else None
            if final is None:
                changed = True
                why = mt.pick(mt.DELEGATE_RESTART_INTERRUPTED)
                if rec.get("parked"):
                    why += mt.pick(mt.DELEGATE_RESTART_PARKED)
                final = {"task_index": ch.index, "child_id": ch.id, "thread_id": ch.thread_id,
                         "status": "interrupted", "exit_reason": "restart",
                         "summary": why + (mt.pick(mt.DELEGATE_RESTART_KEPT) if wt else "")}
                if wt:
                    final["worktree"] = {"path": wt.get("path"), "branch": wt.get("branch"), "kept": True,
                                         "note": mt.pick(mt.DELEGATE_RESTART_WORKTREE_NOTE)}
            ch.final, ch.result, ch.cancelled = final, dict(final), True
            ch.last_tool = rec.get("last_tool") if isinstance(rec.get("last_tool"), str) else None
            try:  # durée figée gardée ; un état d'avant ce champ : figée au redémarrage (borne haute)
                ch.elapsed_final = float(rec["elapsed_s"])
            except (KeyError, TypeError, ValueError):
                ch.freeze()
            ch.done.set()
            ch.finalized.set()
            with self._table_lock:
                self._by_parent.setdefault(ch.parent_thread_id, {})[ch.id] = ch
        for parent in list(self._by_parent):
            self._prune(parent)
        if changed:
            self._persist()

    # ── cartes décidées après la fin d'un enfant ──
    def kernel_for_card(self, thread_id: str) -> Any | None:
        """Noyau de l'enfant en attente sur `thread_id` (exécuteur d'approbation), ou None : il n'existe plus."""
        with self._table_lock:
            ch = self._parked.get(thread_id)
        return ch.kernel if ch is not None and not ch.cancelled and ch.kernel is not None else None

    def _park(self, ch: _Child, scoped: Any | None) -> None:
        ch.parked, ch.scoped = True, scoped
        with self._table_lock:
            self._parked[ch.thread_id] = ch
            evicted = list(self._parked.values())[:max(0, len(self._parked) - MAX_PARKED)]
        for old in evicted:
            old.cancelled = True
            self._unpark(old)
        self._persist()

    def _unpark(self, ch: _Child) -> bool:
        with self._table_lock:
            was = self._parked.pop(ch.thread_id, None) is not None
        ch.parked = False
        scoped, ch.scoped = ch.scoped, None
        if scoped is not None:
            try:
                scoped.close()
            except Exception:  # noqa: BLE001 — fermeture au mieux
                logger.debug("fermeture de la source du sous-agent %s", ch.id, exc_info=True)
        return was

    def _resumed(self, ch: _Child, turn: Any) -> None:
        """Fin du tour de suite d'une carte, avec le noyau de l'enfant : encore une carte → toujours en attente ; sinon
        l'enfant est repris et son résultat publié."""
        self._account(ch, turn)
        if turn.pending_approvals and not ch.cancelled:
            ch.result = self._status(ch, turn)
            if ch.background:
                ch.final = {**(ch.final or {}), **ch.result}
            self._persist()
            return
        self._unpark(ch)
        ch.result = self._status(ch, turn) if not ch.cancelled else ch.result
        ch.freeze()
        res = self._finish(ch, ch.run, resumed=True)
        if ch.background:
            ch.final = res
        self._persist()
        if self.note is not None:
            summary = str(res.get("summary") or "")
            try:
                # enfant d'un routeur : la VOIX (le routeur a fini son tour, il n'est jamais relancé), avec son rôle
                if ch.voice_thread and ch.tier in ROUTER_ROLES:
                    line = ROUTER_RESUMED_NOTE.format(id=ch.id, role=ROUTER_ROLES[ch.tier], status=res.get("status"),
                                                      exit_reason=res.get("exit_reason"), summary=summary[:1500])
                else:
                    line = (f"[sous-agent {ch.id}] repris après la carte : {res.get('status')}, "
                            f"{res.get('exit_reason')} — {summary[:1500]}")
                self.note(ch.voice_thread or ch.parent_thread_id, line)
            except Exception:  # noqa: BLE001
                logger.debug("note au parent a levé", exc_info=True)

    # ── attente (délai d'inactivité) ──
    def _wait(self, children: list[_Child]) -> None:
        pending = list(children)
        while pending:
            now = time.monotonic()
            for ch in list(pending):
                if ch.done.is_set() or ch.cancelled:  # annulé (outil ou fil) : on n'attend plus son retour
                    pending.remove(ch)
                elif ch.started and now - ch.last_activity > self.idle_timeout_s:
                    ch.cancel("idle_timeout", f"interrompu : aucune activité depuis {self.idle_timeout_s:g} s")
                    pending.remove(ch)
            if pending:
                pending[0].done.wait(self.poll_s)

    # ── un enfant ──
    def _worker(self, ch: _Child, ctx: ToolContext) -> None:
        self._slots.acquire()
        try:
            if ch.cancelled:
                return
            ch.started = True
            ch.touch()
            res = self._run_child(ch, ctx)
            if not ch.cancelled:
                ch.result = res
        except Exception as e:  # noqa: BLE001
            logger.exception("sous-agent %s", ch.id)
            if not ch.cancelled:
                ch.result = {"status": "failed", "exit_reason": "exception", "summary": f"{type(e).__name__}: {e}"}
        finally:
            self._slots.release()
            ch.done.set()

    def _denied_for(self, ch: _Child) -> tuple[str, ...]:
        denied = DENIED_FOR_CHILD + (REVIEWER_DENIED if ch.task.get("role") == "reviewer" else ())
        if self.thread_hidden is not None:  # outils retirés du fil parent (`deny_tools` de la session) : aussi aux enfants
            denied += tuple(self.thread_hidden(ch.parent_thread_id or ch.thread_id))
        return denied

    def _child_registry(self, ch: _Child, scoped: Any | None, parent_depth: int) -> Any:
        from nokker.tools.registry import Registry

        denied = self._denied_for(ch)
        sources: list[Any] = []
        base = ch.registry if ch.registry is not None else self._registry
        # `voice_read_only` : le registre de la voix porte `child_sources`, le jeu COMPLET (les enfants écrivent).
        for src in getattr(base, "child_sources", None) or base.sources:
            if src is self or getattr(src, "is_delegate_source", False):
                if ch.router and src is self:  # le routeur fait faire (sa profondeur est relevée : ROUTER_DEPTH)
                    sources.append(src)
                elif parent_depth + 1 < self.max_depth and not ch.readonly and not ch.router:
                    sources.append(src)  # sous la profondeur max, jamais en lecture seule
                continue
            if ch.router:
                continue  # le routeur ne fait que confier (04.11 : avec la lecture, il répondait parfois lui-même)
            if self.code_source is not None and (src is self.code_source
                                                 or getattr(src, "inner", None) is self.code_source):
                continue  # remplacé par la source ouverte sur le worktree
            sources.append(_ChildSource(src, ch, denied))
        if self.code_source is not None and not ch.router:
            sources.append(_ChildSource(scoped if scoped is not None else self.code_source, ch, denied))
        return Registry(sources=sources)

    def _router_goal(self, children: list[_Child], request: str = "") -> str:
        """Message du routeur : sa consigne (ROUTER_PROMPT), le message de la personne (s'il y en a un), puis les tâches
        de la voix, telles quelles."""
        tasks = []
        for ch in children:
            item = {"goal": str(ch.task.get("goal") or "")}
            if ch.task.get("context"):
                item["context"] = str(ch.task["context"])
            if ch.task.get("output_schema") is not None:
                item["output_schema"] = ch.task["output_schema"]
            tasks.append(item)
        head = ROUTER_PROMPT
        if request.strip():
            head += f"\n\n{ROUTER_REQUEST_HEADER}\n{request.strip()[:ROUTER_REQUEST_MAX]}"
        return head + f"\n\n{ROUTER_TASKS_HEADER}\n" + json.dumps(tasks, ensure_ascii=False, indent=1)

    def _prompt(self, ch: _Child) -> str:
        t = ch.task
        text = str(t["goal"]).strip()
        if ch.fork_base is not None:
            text = mt.pick(mt.DELEGATE_FORK_NOTE) + text
        ctx = str(t.get("context") or "").strip()
        if ctx:
            text += mt.pick(mt.DELEGATE_CONTEXT_LABEL) + ctx
        if t.get("role") == "reviewer":
            text += mt.pick(mt.DELEGATE_REVIEWER_ROLE)
        if ch.schema is not None:
            text = append_contract(text, ch.schema)
        if ch.info is not None:
            text += worktree_context_note(ch.info)
        return text

    def _run_child(self, ch: _Child, ctx: ToolContext) -> dict[str, Any]:
        scoped = None
        if ch.info is not None and ch.code is not None:
            scoped = ch.code.scoped(ch.info["subdir"])
        park = False
        try:
            registry = self._child_registry(ch, scoped, self.depth_of(ctx.thread_id))
            observer = _ChildObserver(ch, self.emit, self.parent_observer, on_resumed=self._resumed)
            kernel = self.kernel_factory(registry, ch.thread_id, observer)
            if ch.fork_base is not None:
                # Fork : même contexte que le dernier appel du parent, même affinité de cache (fil parent).
                kernel = kernel.forked(ch.fork_base, session_key=ch.parent_thread_id, child_thread=ch.thread_id)
            if ch.router:  # son propre modèle (`delegate_router_settings.model`), en palier ship forcé
                from nokker.core.turn import Tier
                from nokker.route.forced import force_tier

                kernel = dataclasses.replace(kernel, providers={**kernel.providers, Tier.SHIP: ROUTER["provider"]},
                                             policy=force_tier(kernel.policy, Tier.SHIP))
            elif ch.tier:
                from nokker.core.turn import Tier
                from nokker.route.forced import force_tier

                served = next((t for t in Tier if t.value == ch.tier and t in kernel.providers), None)
                if served is None and self.tier_choices and ch.tier in self.tier_choices and self.tier_provider is not None:
                    # Nom choisi par l'hôte qui n'est pas un palier servi du noyau : son fournisseur de config prend la
                    # place du palier `ship` pour CET enfant, forcé dessus (même mécanisme que l'enfant routeur).
                    kernel = dataclasses.replace(
                        kernel, providers={**kernel.providers, Tier.SHIP: self.tier_provider(ch.tier)},
                        policy=force_tier(kernel.policy, Tier.SHIP))
                else:
                    kernel = dataclasses.replace(kernel, policy=force_tier(kernel.policy, served or Tier(ch.tier)))
            if hasattr(kernel, "gates"):  # un outil interdit à l'enfant est refusé avant toute carte
                kernel = dataclasses.replace(kernel, gates=_DeniedGates(kernel.gates, self._denied_for(ch), ch))
            if ch.readonly and hasattr(kernel, "gates"):  # le noyau de l'enfant refuse tout appel non READ
                kernel = dataclasses.replace(kernel, gates=_ReadonlyGates(kernel.gates))
                if getattr(kernel, "provenance", None) is not None:
                    kernel = dataclasses.replace(kernel, provenance=_ReadonlyProvenance(kernel.provenance))
            ch.kernel = kernel
            if ch.cancelled:  # annulé pendant la construction : rien ne part
                return dict(ch.result)
            turn = kernel.run_turn(TurnInput(relayed=origin.inherit(ctx), thread_id=ch.thread_id, user_text=self._prompt(ch),
                                             channel=CHILD_CHANNEL, sender=ctx.sender, lang=ch.lang))
            self._account(ch, turn)
            if getattr(turn, "calls", None):
                ch.model = str(getattr(turn.calls[-1], "model", "") or "")
            if ch.schema is not None and not turn.error and not turn.pending_approvals:
                ok, errors = validate_reply(turn.reply, ch.schema, ch.lang)
                if not ok:
                    turn = kernel.run_turn(TurnInput(relayed=origin.inherit(ctx), thread_id=ch.thread_id, user_text=retry_message(errors, ch.lang),
                                                     channel=CHILD_CHANNEL, sender=ctx.sender, lang=ch.lang))
                    self._account(ch, turn)
                    ok, errors = validate_reply(turn.reply, ch.schema, ch.lang)
                    if not ok and not turn.error and not turn.pending_approvals:
                        return {"status": "failed", "exit_reason": "output_schema_invalid",
                                "summary": turn.reply, "errors": errors[:10]}
            res = self._status(ch, turn)
            if ch.denied_tools:  # un outil interdit à l'enfant : le parent le lit EN TÊTE, et la personne ne croit jamais que c'est fait
                lines = "\n".join(mt.pick(mt.DELEGATE_TOOL_DENIED).format(tool=t) for t in ch.denied_tools)
                res = {**res, "summary": lines + "\n" + str(res.get("summary") or ""), "denied_tools": list(ch.denied_tools)}
            park = res["exit_reason"] == "approval_pending" and not ch.cancelled
            return res
        finally:
            if park:  # carte posée : noyau, registre et worktree gardés pour son exécution différée
                self._park(ch, scoped)
            elif scoped is not None:
                scoped.close()

    @staticmethod
    def _status(ch: _Child, turn: Any) -> dict[str, Any]:
        failure = getattr(turn, "failure", None)
        if turn.error == "mcp_required_unavailable" and isinstance(failure, dict):
            # Serveur MCP indispensable à la session injoignable : le fils n'a pas démarré (aucun appel modèle). Le parent reçoit
            # une erreur d'outil claire, sans adresse ni jeton, et continue son tour (jamais un 503 du tour parent).
            return {"status": "failed", "exit_reason": "mcp_required_unavailable", "error": "mcp_required_unavailable",
                    "summary": mt.pick(mt.DELEGATE_NOT_LAUNCHED).format(message=failure.get("message", "")),
                    "servers": [dict(x) for x in failure.get("servers") or []]}
        if turn.error:
            return {"status": "failed", "exit_reason": "error", "summary": turn.reply or str(turn.error),
                    "error": str(turn.error)}
        if turn.pending_approvals:
            names = ", ".join(c.name for c in turn.pending_approvals)
            return {"status": "interrupted", "exit_reason": "approval_pending",
                    "summary": (turn.reply or "") + mt.pick(mt.DELEGATE_CARD_PENDING).format(thread=ch.thread_id, names=names)}
        if getattr(turn, "escalated", False):
            return {"status": "interrupted", "exit_reason": "escalated", "summary": turn.reply}
        return {"status": "completed", "exit_reason": "completed", "summary": turn.reply}

    @staticmethod
    def _account(ch: _Child, turn: Any) -> None:
        for call in getattr(turn, "calls", None) or []:
            u = getattr(call, "usage", None)
            if u is not None:
                ch.tokens += int(getattr(u, "prompt", 0) or 0) + int(getattr(u, "completion", 0) or 0)
            chf = getattr(call, "chf", None)
            if chf is not None:
                ch.cost = (ch.cost or 0.0) + float(chf)

    # ── résultat ──
    def _finish(self, ch: _Child, run: Run | None, resumed: bool = False) -> dict[str, Any]:
        res = {"task_index": ch.index, **(ch.result or {"status": "failed", "exit_reason": "no_result",
                                           "summary": ""})}
        res["child_id"] = ch.id
        res["thread_id"] = ch.thread_id
        if ch.tier:
            res["tier"] = ch.tier
        if router_on():  # traces de chaque niveau (modèle réel, palier, durée) : drapeau `delegate_router` seulement
            trace = {"level": "router" if ch.router else (ch.tier or "default"), "model": ch.model,
                     "duration_s": round(time.monotonic() - ch.created, 2)}
            if ch.tier in ROUTER_ROLES:
                trace["role"] = ROUTER_ROLES[ch.tier]
            if ch.rule:  # enfant d'un routeur : lecture seule et règle du noyau (traces seulement, jamais à la voix)
                trace.update(readonly=ch.readonly, rule=ch.rule)
            if res.get("exit_reason") in ("approval_pending", "escalated"):
                trace["exit_reason"] = res["exit_reason"]  # une carte d'un enfant remonte jusqu'à la voix
            res.update({"model": trace["model"], "duration_s": trace["duration_s"]})
            logger.info("delegate %s %s : modèle %s, %.2f s%s", trace["level"], ch.thread_id, trace["model"] or "?",
                        trace["duration_s"], f", readonly={ch.readonly}, règle {ch.rule}" if ch.rule else "")
            with self._table_lock:
                routed = self._routed.get(ch.parent_thread_id)
                if routed is not None:  # enfant d'un routeur : sa trace remonte avec le compte rendu du routeur
                    routed.append(trace)
                if ch.router:
                    res["routed"] = list(self._routed.get(ch.thread_id, []))
        commits, dirty, kept = 0, False, False
        ch.run = run
        if ch.info is not None and run is not None:
            try:
                # Un enfant interrompu peut encore écrire, un enfant en attente reprendra sur sa carte : on inspecte,
                # on ne supprime pas.
                wt = finalize_worktree(run, ch.info, prune=not ch.cancelled and not ch.parked)
            except Exception as e:  # noqa: BLE001
                wt = {"path": ch.info["path"], "branch": ch.info["branch"], "commits": 0, "dirty": False,
                      "kept": True, "inspection_failed": True, "note": f"inspection en échec : {e}"}
            res["worktree"] = wt
            commits, dirty, kept = wt["commits"], wt["dirty"], wt["kept"]
        elif ch.note:
            res["isolated"] = False
            res["note"] = ch.note
        if ch.tokens:
            res["tokens"] = ch.tokens
        if ch.cost is not None:
            res["cost"] = ch.cost
        finished = {"parent_thread_id": ch.parent_thread_id, "child_id": ch.id, "status": res["status"],
                    "commits": commits, "dirty": dirty, "kept": kept}
        if ch.background:
            finished.update(background=True, exit_reason=res.get("exit_reason"))
        if resumed:
            finished.update(resumed=True, exit_reason=res.get("exit_reason"))
        self.emit("subagent.finished", finished)
        return res

    def _sandbox_run(self, thread_id: str, code: Any | None) -> tuple[Run | None, str]:
        """`run(cmd) -> (rc, sortie)` dans l'environnement du fil parent (bac à sable en docker)."""
        if code is None:
            return None, ""
        ws = code.workspace(thread_id)

        def run(cmd: str) -> tuple[int, str]:
            r = ws.env.execute(cmd, timeout=60)
            rc = r.get("returncode")
            return (1 if rc is None else int(rc)), str(r.get("output") or "")

        run.root = ws.cwd  # type: ignore[attr-defined]  # racine des worktrees de la session (`_removable`)
        command = getattr(code, "fresh_command", None)
        if callable(command):
            def fresh(cmd: str) -> tuple[int, str]:
                """Commande dans un processus NEUF (`create_worktree`, `finalize_worktree`), jamais le shell
                persistant ; sans réponse : 1."""
                try:
                    rc, out = command(thread_id, cmd, 60)
                    return int(rc), str(out or "")
                except Exception:  # noqa: BLE001
                    return 1, ""

            run.fresh = fresh  # type: ignore[attr-defined]
        probe = getattr(code, "path_exists", None)
        if callable(probe):
            def exists(path: str) -> bool:
                """Le chemin existe-t-il ? Hors du shell persistant (`finalize_worktree`) ; sans réponse : oui (conservé)."""
                try:
                    return bool(probe(thread_id, path))
                except Exception:  # noqa: BLE001
                    return True

            run.exists = exists  # type: ignore[attr-defined]
        return run, ws.cwd


__all__ = ["DENIED_FOR_CHILD", "DelegateToolSource", "MAX_STATUS_WAIT_S", "WORKTREES_DIR", "create_worktree", "ensure_excluded",
           "finalize_worktree", "resolve_repo_root", "supports_relative_paths", "worktree_context_note"]
