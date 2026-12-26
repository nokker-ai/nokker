"""Négociation des `kind` de bulles (décision dev 06.12, docs/FILE-OFFER.md §3) : un client annonce les kinds qu'il sait AFFICHER par l'en-tête
`X-Nokker-Kinds: file,…` (sur `/v1/events` et sur les listes de bulles). Le noyau n'émet un kind « à annoncer » (aujourd'hui `file`) qu'aux clients qui l'annoncent ;
aux autres il rend un message texte de repli (une bulle `notify` ordinaire, que toute version sait afficher). Un client sans en-tête ne reçoit JAMAIS `file`
(une CLI rc.5 plantait sur un kind inconnu)."""
from __future__ import annotations

from typing import Any

# Kinds nouveaux qu'un client doit annoncer ; les anciens (search, notify, …) sont connus de toute version.
NEGOTIATED = frozenset({"file", "browser_control", "task"})
HEADER = "X-Nokker-Kinds"


def announced(headers: Any) -> frozenset[str]:
    raw = (headers.get(HEADER) if headers is not None else None) or ""
    return frozenset(k.strip().lower() for k in str(raw).split(",") if k.strip())


def _size(n: Any) -> str:
    try:
        n = int(n)
    except (TypeError, ValueError):
        return ""
    return f"{n} o" if n < 1024 else f"{n / 1024:.0f} Ko" if n < 1024 * 1024 else f"{n / (1024 * 1024):.1f} Mo"


def fallback(bubble: dict[str, Any]) -> dict[str, Any]:
    """Bulle `file` → bulle `notify` de repli : « Fichier prêt : <nom> (<taille>) : ouvre Nokker sur le web pour le télécharger. » (ni lien, ni contenu)."""
    st = bubble.get("state") or {}
    if bubble.get("kind") == "task":  # flux d'étapes du Bureau/Atelier : une ligne qui suit la même bulle (même id, pas de rafale)
        steps = st.get("steps") if isinstance(st.get("steps"), list) else []
        last = str((steps[-1] or {}).get("label") or "") if steps and isinstance(steps[-1], dict) else ""
        word = {"done": "terminé", "stopped": "arrêté", "failed": "interrompu"}.get(str(st.get("status")), "")
        text = f"{st.get('title') or 'Nokker'} : {word or last or 'en cours'}. Ouvre Nokker sur le web pour suivre les étapes."
        return {**bubble, "kind": "notify", "title": text[:200],
                "state": {"from_thread": bubble.get("thread_id"), "from_title": "Nokker", "to_thread": bubble.get("thread_id"),
                          "text": text[:280], "actions": []}, "actions": []}
    if bubble.get("kind") == "browser_control":  # « Prendre la main » : ni lien ni identifiant dans le repli (le lien reste sur Telegram et dans le web à jour)
        host = st.get("url_host")
        text = (f"Nina est bloquée sur {host} : ouvre Nokker sur le web ou Telegram pour prendre la main." if host
                else "Nina est bloquée sur un site : ouvre Nokker sur le web ou Telegram pour prendre la main.")
        return {**bubble, "kind": "notify", "title": text[:200],
                "state": {"from_thread": bubble.get("thread_id"), "from_title": "Nokker", "to_thread": bubble.get("thread_id"),
                          "text": text[:280], "actions": []}, "actions": []}
    text = f"Fichier prêt : {st.get('name') or bubble.get('title') or '?'} ({_size(st.get('size'))}) : ouvre Nokker sur le web pour le télécharger."
    return {**bubble, "kind": "notify", "title": text[:200],
            "state": {"from_thread": bubble.get("thread_id"), "from_title": "Nokker", "to_thread": bubble.get("thread_id"), "text": text[:280],
                      "actions": []}, "actions": []}


def adapt(obj: Any, kinds: frozenset[str]) -> Any:
    """Parcourt une réponse JSON : toute bulle d'un kind négocié que le client n'annonce pas est remplacée par son repli."""
    if isinstance(obj, list):
        return [adapt(x, kinds) for x in obj]
    if isinstance(obj, dict):
        if obj.get("kind") in NEGOTIATED and obj.get("kind") not in kinds and "state" in obj and "thread_id" in obj:
            return fallback(obj)
        return {k: adapt(v, kinds) if isinstance(v, (dict, list)) else v for k, v in obj.items()}
    return obj


__all__ = ["HEADER", "NEGOTIATED", "adapt", "announced", "fallback"]
