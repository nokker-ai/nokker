"""Décisions d'approbation locales de Nokker Lokkal (docs/LOKKAL.md §7.4.3).

Sur la machine, le **jeton local** prouve le propriétaire (seul lui le lit) : la CLI décide une carte sans signature
d'appareil. Ce n'est vrai qu'en local : une carte décidée à distance (passerelle, §7.3) exige toujours la clé
d'appareil.

Portées : `once` (cette carte) ; `session` (règle `allow` en mémoire pour CE fil, jusqu'au redémarrage) ; `always`
(règle écrite dans les réglages de l'UTILISATEUR, jamais dans le `.nokker/` du dépôt). Les règles proposées sont
calculées ICI à partir de l'appel (`suggested_rules`) : le client choisit parmi elles, il n'en écrit pas. Une carte
`strong` (destructif) n'a que `once`, comme un premier contact ssh (`ssh_trust`, lot X11). Une carte du plancher prod
(`ops:prod`, lot X11) ne se décide pas du tout au jeton local : clé d'appareil (docs/APPROVALS.md).
"""
from __future__ import annotations

import json
import os
import posixpath
from pathlib import Path
from typing import Any

UNASKED_CARD_RULE = "home:unasked"  # nokker.home.source.UNASKED_RULE (pas d'import : source.py est lourd)
FILE_TOOLS = ("write_file", "patch", "read_file", "search_files")


def suggested_rules(tool: str, arguments: dict[str, Any], strength: str | None, rule: str | None = None) -> list[str]:
    """`rule` : la règle qui a produit la carte ; un connecteur relayé (X20) n'a que `once` (nokker.ai veut une carte
    par appel, une règle durable n'y changerait rien)."""
    from nokker.qa.permissions import RELAY_CARD_RULE

    if strength == "strong" or rule == RELAY_CARD_RULE:
        return []
    if (rule or "").startswith("provenance:"):  # adresse ou valeur COMPOSÉE : « web_fetch » pour la session couvrirait toutes les adresses ; une carte par appel
        return []
    if rule == UNASKED_CARD_RULE:  # action que PERSONNE n'a demandée : une règle durable annulerait le juge
        return []
    if tool == "ssh_trust":  # premier contact (lot X11) : une carte par clé d'hôte, jamais de règle
        return []
    if tool in ("ssh_run", "ssh_copy") and rule == "permissions:ssh":  # plancher : aucune règle durable ne le lève, rien à proposer
        return []
    if tool in ("ssh_run", "ssh_copy"):  # hors prod (une carte prod est forte) : `hôte:commande`, `hôte:chemin`
        from nokker.tools.ssh import ssh_subject

        subject = ssh_subject(tool, arguments) or ""
        host, _, rest = subject.partition(":")
        if not host or not rest:
            return []
        out = [f"{tool}({subject})"]
        words = rest.split(" ")
        if tool == "ssh_run" and len(words) > 2:
            out.append(f"{tool}({host}:{' '.join(words[:2])}*)")
        return out
    if tool in ("terminal", "process_start"):  # process_start : commande en arrière-plan (lot X6)
        cmd = " ".join(str(arguments.get("command", "")).split())
        if not cmd:
            return []
        words = cmd.split(" ")
        out = [f"{tool}({cmd})"]
        if len(words) > 2:
            out.append(f"{tool}({' '.join(words[:2])}*)")
        return out
    if tool in ("desktop_act", "desktop_open", "desktop_do"):
        # Bureau (docs/DESKTOP.md §3.1) : « pour cette tâche dans <appli> » = une règle par appli, ÉCRITURES
        # seulement ; envoyer et supprimer n'ont jamais de règle (une carte par action).
        from nokker.desktop.policy import desktop_subject

        subject = desktop_subject(tool, arguments)
        return [f"{tool}({subject})"] if subject and subject.endswith(":write") else []
    if tool == "delegate":
        # Déléguer n'a ni fichier ni commande : seule une règle par outil a un sens (e2e du 1.11 : la carte proposait
        # une règle que le client affichait « toujours ce fichier »). `rule_kind` le dit au client.
        return [tool]
    if tool in FILE_TOOLS and arguments.get("path"):
        path = posixpath.normpath(str(arguments["path"]))
        parent = posixpath.dirname(path)
        out = [f"{tool}({path})"]
        if parent and parent not in (".", "/"):
            out.append(f"{tool}({parent}/**)")
        return out
    return [tool]


def rule_kind(rule: str) -> str:
    """Ce que couvre une règle proposée, pour le libellé du client : `tool` (tout appel de l'outil), `file` (ce
    fichier), `dir` (ce dossier), `prefix` (commandes qui commencent ainsi), `exact` (cette commande, cet hôte:chemin)."""
    if "(" not in rule:
        return "tool"
    tool, _, pattern = rule.partition("(")
    pattern = pattern[:-1] if pattern.endswith(")") else pattern
    if pattern.endswith("/**"):
        return "dir"
    if pattern.endswith("*"):
        return "prefix"
    return "file" if tool in FILE_TOOLS else "exact"


def append_user_rule(settings_path: str | Path, rule: str, provenance: dict[str, Any] | None = None) -> bool:
    """Ajoute `rule` aux `allow` des réglages de l'utilisateur (dédoublonné à l'identique). True si écrite.
    `provenance` (règle née d'une suggestion, docs/APPROVALS.md §7) : rangée à part, sous `rule_provenance[rule]`,
    hors de `permissions` (que seules les permissions lisent)."""
    p = Path(settings_path).expanduser()
    data: dict[str, Any] = json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}
    perms = data.setdefault("permissions", {})
    allow = perms.setdefault("allow", [])
    if rule in allow:
        return False
    allow.append(rule)
    if provenance:
        data.setdefault("rule_provenance", {})[rule] = provenance
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, p)
    return True


__all__ = ["append_user_rule", "rule_kind", "suggested_rules"]
