"""Re-caviardage d'un fil DÉJÀ stocké (outil d'opérateur, qa 07.12) : `nokker redact-thread --thread <tn_…:th_…> [--apply]`.

Un secret (mot de passe d'application collé dans le chat, avant que la règle le voie) peut dormir en clair dans les tours d'un fil. Cette commande
relit chaque texte du fil et lui applique le caviardage de la RÉPONSE de l'assistant (`scrub_output` : coffre, motifs forts, mot de passe d'application ;
jamais le repli « mot mot-clé : mot » qui mangeait des phrases) sous le locataire du fil (poignées salées par locataire).

Seuls les textes (chaînes qui contiennent une espace : messages, en-têtes, réponses, arguments) sont relus : jamais un identifiant, un hachage ni une
clé de structure. `turns` est append-only : la ligne changée est supprimée puis réécrite DANS LA MÊME TRANSACTION qui pose `nokker.erasing_tenant`
(même mécanisme que l'effacement, migration 013), avec son indice et sa date d'origine. À BLANC par défaut (transaction annulée) ; `--apply` valide.
Titre et dernier extrait du fil suivent. Ne couvre PAS : les bulles, la mémoire du compte (notes, valeurs), les sauvegardes (rétention 30 jours),
l'index sémantique : le compte rendu les rappelle.
"""
from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from nokker.tenancy.context import INTERNAL_TENANT, tenant_of_thread, tenant_scope


class ReredactError(Exception):
    pass


@dataclass
class Report:
    thread_id: str
    applied: bool
    turns: int = 0
    turns_changed: int = 0
    strings_changed: int = 0
    title_changed: bool = False
    snippet_changed: bool = False
    not_covered: tuple[str, ...] = field(default=("bulles du fil", "mémoire du compte (notes, valeurs)", "sauvegardes (rétention 30 jours)",
                                                  "index sémantique de session"))

    def render(self) -> str:
        mode = "APPLIQUÉ" if self.applied else "À BLANC (rien n'est écrit : --apply pour valider)"
        return (f"re-caviardage du fil {self.thread_id} — {mode}\n  tours lus : {self.turns}, tours réécrits : {self.turns_changed}, "
                f"textes changés : {self.strings_changed}, titre : {'oui' if self.title_changed else 'non'}, "
                f"extrait : {'oui' if self.snippet_changed else 'non'}\n  non couvert, à traiter à part : {', '.join(self.not_covered)}")


def _prose(s: str) -> bool:
    return len(s) >= 12 and any(c.isspace() for c in s)


def reredact_value(obj: Any, scrub: Callable[[str], str]) -> tuple[Any, int]:
    """Copie de `obj` (JSON) dont chaque texte est repassé dans `scrub` ; rend (copie, nombre de textes changés)."""
    if isinstance(obj, str):
        if not _prose(obj):
            return obj, 0
        new = scrub(obj)
        return new, int(new != obj)
    if isinstance(obj, list):
        out, n = [], 0
        for x in obj:
            y, k = reredact_value(x, scrub)
            out.append(y)
            n += k
        return out, n
    if isinstance(obj, dict):
        out_d: dict[str, Any] = {}
        n = 0
        for k, v in obj.items():
            y, c = reredact_value(v, scrub)
            out_d[k] = y
            n += c
        return out_d, n
    return obj, 0


def default_scrub() -> Callable[[str], str]:
    from nokker.qa.invariants import DeterministicInvariants

    return DeterministicInvariants().scrub_output


def reredact_thread(dsn: str, thread_id: str, *, apply: bool = False, scrub: Callable[[str], str] | None = None) -> Report:
    """Relit et réécrit les tours du fil. Le locataire est celui du fil (`tn_…:`) ; un fil interne est refusé."""
    tenant = tenant_of_thread(thread_id)
    if tenant == INTERNAL_TENANT:
        raise ReredactError("identifiant de fil sans locataire (tn_…:th_…) : refusé")
    fn = scrub or default_scrub()
    report = Report(thread_id=thread_id, applied=apply)
    with psycopg.connect(dsn) as conn, tenant_scope(tenant):  # sel de poignée = ce locataire
        conn.execute("SELECT set_config('app.tenant_id', %s, true), set_config('nokker.erasing_tenant', %s, true)", (tenant, tenant))
        rows = conn.execute("SELECT turn_index, turn, created_at FROM turns WHERE thread_id = %s ORDER BY turn_index", (thread_id,)).fetchall()
        if not rows:
            raise ReredactError(f"aucun tour pour {thread_id} (fil inconnu ou autre locataire)")
        report.turns = len(rows)
        for index, turn, created_at in rows:
            data = turn if isinstance(turn, dict) else json.loads(turn)
            new, n = reredact_value(data, fn)
            if not n:
                continue
            report.turns_changed += 1
            report.strings_changed += n
            conn.execute("DELETE FROM turns WHERE thread_id = %s AND turn_index = %s", (thread_id, index))
            conn.execute("INSERT INTO turns (thread_id, turn_index, turn, created_at) VALUES (%s, %s, %s, %s)",
                         (thread_id, index, Jsonb(new), created_at))
        if conn.execute("SELECT to_regclass('nokker_threads')").fetchone()[0]:
            row = conn.execute("SELECT title, last_snippet FROM nokker_threads WHERE id = %s", (thread_id,)).fetchone()
            if row is not None:
                title, snippet = fn(row[0]) if _prose(row[0] or "") else row[0], fn(row[1]) if _prose(row[1] or "") else row[1]
                report.title_changed, report.snippet_changed = title != row[0], snippet != row[1]
                if report.title_changed or report.snippet_changed:
                    conn.execute("UPDATE nokker_threads SET title = %s, last_snippet = %s WHERE id = %s", (title, snippet, thread_id))
        if apply:
            conn.commit()
        else:
            conn.rollback()
    return report


__all__ = ["ReredactError", "Report", "default_scrub", "reredact_thread", "reredact_value"]
