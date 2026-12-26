"""Skill « sessions Lokkal » de nokker.ai (docs/LOKKAL.md §6.4, §7.5) : une session web confie une tâche à la machine du
client, sans jamais la modifier elle-même.

Outil `lokkal_session {machine?, cwd, task}` — effet WRITE tracé côté web (il confie une tâche à la machine du client) : carte
« tâche confiée à ta machine » (`LokkalSessionGates`) : libellé vrai (lire et modifier des fichiers dans le dossier ; suppression, envoi et
dépense redemandés par la machine), plus « destructif/irréversible ».
Carte FORTE (elle autorise la lecture ET la modification de fichiers sur la machine, sans carte de plus pour une écriture dans le
dossier) ; machine hors ligne : refus tout de suite, sans carte pour rien. Il :
  1. choisit la machine liée au compte (par nom, ou la seule) ;
  2. signe un jeton de DÉLÉGATION court (5 min, portée `lokkal:session`, machine nommée) ;
  3. par la passerelle (`https://<nom>.nokker.app`) : `POST /v1/local/sessions {cwd}` puis `POST /v1/chat/completions`
     (`X-Session-Id` = le fil Lokkal) avec la tâche ;
  4. rend la réponse finale et le fil Lokkal. Les cartes de la session Lokkal suivent SES permissions locales et
     arrivent à l'utilisateur ; ce noyau n'en décide aucune.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

import httpx

from nokker.core.ports import ToolContext, ToolSpec
from nokker.core.turn import Effect, ToolResult

TOOL = "lokkal_session"
_SPEC = {"type": "object", "required": ["cwd", "task"], "properties": {
    "machine": {"type": "string", "description": "nom de la machine liée, tel que le message de l'utilisateur ou le bloc "
                                                  "[Environnement] le donne (facultatif s'il n'y en a qu'une)"},
    "cwd": {"type": "string", "description": "dossier de travail sur la machine (sous une racine déclarée)"},
    "task": {"type": "string", "description": "la tâche à faire, en entier"}}}

# Texte vu du modèle : sans ce vocabulaire il disait « un outil session, pas de détail » à « tu tournes sur Lokkal ? ».
DESCRIPTION = ("Ouvre une session de travail sur une MACHINE LIÉE et lui confie une tâche. Une machine liée est un Lokkal "
               "(Nokker installé sur l'ordinateur de l'utilisateur, avec son bac à sable) relié à son compte ; toi, tu "
               "tournes dans le cloud (nokker.ai). La tâche s'exécute sur cette machine, dans le dossier `cwd` ; l'outil "
               "rend la réponse finale et le fil de la session, que l'utilisateur retrouve dans la liste des sessions de l'application, "
               "avec le filtre de cette machine. Une carte d'approbation est présentée la première fois ; la machine doit être "
               "allumée et reliée.")


@dataclass
class LokkalSessionTools:
    links: Any  # LinkService
    signer: Any  # Signer
    timeout_s: float = 900.0
    scheme: str = "https"
    client: Any = None  # httpx.Client injectable (tests)

    def available_for(self, tenant_id: str) -> bool:
        """Outil proposé seulement à un compte qui a une machine liée et non révoquée (`TenantRegistry`)."""
        return self.links.has_machine(tenant_id)

    def specs(self) -> list[ToolSpec]:
        return [ToolSpec(name=TOOL, description=DESCRIPTION, parameters=_SPEC, effect=Effect.WRITE)]

    def call(self, name: str, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult:
        def out(text: str, error: bool = False) -> ToolResult:
            return ToolResult(call_id="", name=name, content=text, is_error=error)

        account = ctx.sender or ""
        machines = self.links.machines_of(account) if account.startswith("us_") else []
        if not machines:
            return out("aucune machine liée à ce compte : installe Nokker Lokkal et relie-le (app.nokker.ai/link)", True)
        wanted = str(arguments.get("machine") or "").strip().lower()
        pick = [m for m in machines if not wanted or wanted in (m.name.lower(), m.host.split(".")[0])]
        if len(pick) != 1:
            names = ", ".join(m.name for m in machines)
            return out(f"précise la machine : {names}", True)
        m = pick[0]
        token = self.signer.delegation_token(account, m.tenant, machine=m.id, web_session=ctx.thread_id)
        base = f"{self.scheme}://{m.host}"
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        http = self.client or httpx.Client(timeout=self.timeout_s)
        try:
            r = http.post(base + "/v1/local/sessions", headers=headers, json={"cwd": str(arguments.get("cwd") or "")})
            if r.status_code != 201:
                return out(f"la machine {m.name} refuse la session ({r.status_code}) : "
                           f"{_msg(r)}", True)
            thread = r.json()["thread_id"]
            r = http.post(base + "/v1/chat/completions", headers={**headers, "X-Session-Id": thread},
                          json={"model": "nokker", "messages": [{"role": "user", "content": str(arguments["task"])}]})
            if r.status_code != 200:
                return out(f"la session Lokkal a échoué ({r.status_code}) : {_msg(r)}", True)
            reply = r.json()["choices"][0]["message"]["content"]
        except (httpx.HTTPError, KeyError, ValueError) as e:
            return out(f"machine {m.name} injoignable ({type(e).__name__}) : est-elle allumée et reliée ?", True)
        return out(json.dumps({"machine": m.name, "thread": thread, "reply": reply}, ensure_ascii=False))


def _msg(r: Any) -> str:
    try:
        return str(r.json().get("error", {}).get("message") or r.text[:200])
    except (ValueError, AttributeError):
        return r.text[:200]


@dataclass
class LokkalSessionGates:
    """Porte posée AUTOUR de celles du noyau pour `lokkal_session` : machine hors ligne → REFUS tout de suite (« ta machine n'est pas en ligne »,
    jamais une carte pour rien) ; sinon une carte FORTE qui dit à quelle machine et dans quel dossier la tâche est confiée. Les autres outils passent."""

    inner: Any
    links: Any  # LinkService
    clock: Any = None

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    def action(self, call: Any, spec: Any, turn: Any) -> list[Any]:
        verdicts = self.inner.action(call, spec, turn)
        if call.name != TOOL:
            return verdicts
        import time

        from nokker.cloud import placement
        from nokker.core import model_texts as mt
        from nokker.core.turn import Decision, Gate, Verdict
        from nokker.tenancy.context import tenant_of_thread

        if any(v.decision in (Decision.DENY, Decision.HITL) for v in verdicts):
            return verdicts  # un refus ou une carte d'une autre porte (mode plan, relais…) prime
        account = getattr(turn, "sender", "") or ""
        try:
            machines = self.links.machines_with_load(account, tenant_of_thread(turn.thread_id)) if account.startswith("us_") else []
        except Exception:  # noqa: BLE001 — présence illisible : la carte standard, l'outil refera le contrôle
            machines = []
        wanted = str((call.arguments or {}).get("machine") or "").strip().lower()
        pick = [m for m in machines if not wanted or wanted in (m.name.lower(), m.host.split(".")[0])]
        if len(pick) != 1:
            return verdicts  # aucune ou plusieurs machines : l'outil répond (« précise la machine : … »), sans carte
        m = pick[0]
        now = float((self.clock or time.time)())
        if not placement.is_online(m, now):
            return [Verdict(gate=Gate.ACTION, decision=Decision.DENY, layer=1, rule="lokkal:offline",
                            reason=mt.pick(mt.LOKKAL_MACHINE_OFFLINE).format(machine=m.name), subject=call.id)]
        # FORTE (décision de dev, relecture du 06.12) : le mode par défaut de Lokkal est accept_edits ; une fois la carte acceptée,
        # write_file et patch dans le dossier passent SANS carte sur la machine (seuls destructif, envoi et dépense restent forts). Une
        # carte standard s'approuve depuis une session ouverte par code e-mail : un vol de session ferait modifier des fichiers.
        cwd = str((call.arguments or {}).get("cwd") or "").strip()[:200] or "?"
        return [Verdict(gate=Gate.ACTION, decision=Decision.HITL, layer=1, rule="lokkal:session",
                        reason=mt.pick(mt.LOKKAL_SESSION_CARD).format(machine=m.name, cwd=cwd), subject=call.id, strength="strong")]


OFFLINE_EXPIRE_S = 600.0  # une carte « tâche confiée à ma machine » attend au plus 10 min si la machine n'est plus en ligne


def lokkal_stale_reason(links: Any, tenancy: Any, clock: Any = None, grace_s: float = OFFLINE_EXPIRE_S):
    """`BaseApprovals.stale_reason` des cartes `lokkal_session` : « machine hors ligne » quand la machine visée n'est plus en ligne depuis plus
    de `grace_s` (charge périmée ET tunnel fermé), pour ne pas laisser une carte inapprouvable affichée des jours (QA/dev 06.12)."""
    import time

    from nokker.cloud import placement
    from nokker.tenancy.context import tenant_of_thread

    def stale(approval: Any) -> str | None:
        if approval.tool_name != TOOL:
            return None
        tenant = tenant_of_thread(approval.thread_id)
        acc = tenancy.account_for_tenant(tenant) if tenant else None
        account = getattr(acc, "account_id", None)
        if not account:
            return None
        now = float((clock or time.time)())
        machines = links.machines_with_load(account, tenant)
        wanted = str((approval.arguments or {}).get("machine") or "").strip().lower()
        pick = [m for m in machines if not wanted or wanted in (m.name.lower(), m.host.split(".")[0])]
        if len(pick) != 1:
            return None
        m = pick[0]
        if placement.is_online(m, now):
            return None
        last = getattr(m, "load_at", None)
        if last is not None and now - last <= grace_s:
            return None  # hors ligne depuis peu : la machine peut revenir
        return "machine hors ligne"

    return stale


__all__ = ["OFFLINE_EXPIRE_S", "TOOL", "LokkalSessionGates", "LokkalSessionTools", "lokkal_stale_reason"]
