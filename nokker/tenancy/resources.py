"""Ressources du noyau par locataire (docs/TENANCY.md §5) : outils et mémoire longue.

Le noyau est construit une fois (`api/server.py::build_kernel`) et sert tous les locataires : le choix se fait donc à
CHAQUE appel, d'après `current_tenant()`, jamais à la construction. Hors d'un `tenant_scope`, tout appel lève `NoTenant`.

- Interne (`tn_ninabot`) : le registre et la mémoire d'avant le multi-locataire, inchangés.
- Testeur : cœurs + `recall_context` (mémoire de session de SON fil) + web + bulles + SES connecteurs
  (`ConnectorProvider`). Jamais les MCP partagés (`mcp_tool_servers` : workspace, navigateur partagé de l'opérateur) ni sokkan-memory
  (`memory_search`/`memory_get`, rappel automatique) : un nom absent du jeu répond « outil inconnu », sans exécution.
"""
from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from typing import Any

from nokker.core import model_texts as mt
from nokker.core.ports import MemoryPort, Recall, ToolContext, ToolSource, ToolSpec
from nokker.core.turn import ToolResult
from nokker.tenancy.connectors import ConnectorProvider, NoConnectors
from nokker.tenancy.context import INTERNAL_TENANT, current_tenant
from nokker.tools.registry import Registry

logger = logging.getLogger("nokker.tenancy.resources")


# Drapeau `voice_read_only` : outils de session de code retirés à la voix (profondeur 0) — elle ne modifie RIEN.
# Restent read_file et search_files (lire), checkpoint_create/list/diff (aucun fichier touché), skill_list et skill_view
# (les seules skills de session, en lecture) et le delegate à worktree (faire construire). Un retour à un point passe
# par la personne (rollback de la carte) : un enfant de delegate n'a jamais checkpoint_* (DENIED_FOR_CHILD).
VOICE_HIDDEN = frozenset({"write_file", "patch", "terminal", "todo", "execute_code", "checkpoint_restore",
                          "forge_push"})  # pousse vers la forge : un enfant /sa- d'un fil de session, jamais la voix


class HiddenNames:
    """Source vue sans certains noms : ni schéma (`specs`), ni appel (outil inconnu). Le reste est relayé."""

    def __init__(self, inner: Any, hidden: frozenset[str]) -> None:
        self._inner, self._hidden = inner, hidden

    def specs(self) -> list[ToolSpec]:
        return [s for s in self._inner.specs() if s.name not in self._hidden]

    def call(self, name: str, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult:
        if name in self._hidden:
            from nokker.tools.registry import unknown_tool_result

            return unknown_tool_result(name)
        return self._inner.call(name, arguments, ctx)

    def __getattr__(self, name: str) -> Any:  # turn_done, refresh, close, available_for… : ceux de la source
        return getattr(self._inner, name)


class TenantRegistry:
    """`core.ports.ToolRegistry` qui délègue au jeu du locataire courant. Partagé tel quel avec le ContextEngine
    (`self.tools`) et l'exécuteur d'approbations : chacun voit le jeu du locataire du tour en cours.

    Un `Registry` par testeur, en cache (son cache de specs est donc stable d'un tour à l'autre, comme le hash du
    préfixe) ; `forget(tid)` le reconstruit au prochain appel (connecteur ajouté ou retiré, machine Lokkal liée ou
    révoquée), `refresh()` les oublie tous et rafraîchit le registre interne, qui contient toutes les sources
    partagées. Une source qui déclare `available_for(tid)` n'est offerte qu'aux locataires pour qui elle rend vrai."""

    def __init__(self, internal: Registry, tester_sources: list[ToolSource],
                 connectors: ConnectorProvider | None = None) -> None:
        self.internal = internal
        self.tester_sources = list(tester_sources)
        self.connectors: ConnectorProvider = connectors or NoConnectors()
        # Profil mineur d'un foyer (lot X23, `nokker/household/guard.py::minor_tool_filter`) : locataire → prédicat des
        # outils offerts (liste blanche des connecteurs et agents), ou None. None (défaut) : rien ne change.
        self.restrict: Any = None
        # Fil à session de code VIVANTE (`has_session(fil)` : `CodeSessions.is_code_thread`, sous-agents `/sa-` compris) :
        # les sources marquées `conversation_only` (le delegate de conversation, `delegate_tenants`) n'y sont pas offertes,
        # pour que `delegate` y soit celui des sessions (worktree, fond, status/cancel). None : un jeu par locataire.
        self.has_session: Any = None
        # Fil « Premiers pas » (`first_steps_thread(fil)` : vrai pour le fil épinglé d'un compte, docs/GUIDE.md §10) : ses outils
        # (`first_steps_only`) ne sont offerts QUE dans ce fil, schéma absent ailleurs. None : drapeau `first_steps` éteint.
        self.first_steps_thread: Any = None
        # Drapeau `code_tools_session_only` : hors d'un fil à session vivante, les sources marquées `code_session_only`
        # (outils des sessions de code) sont absentes du jeu. Faux (défaut) : rien ne change.
        self.session_only: bool = False
        # Drapeau `voice_read_only` : la VOIX (fil de profondeur 0, hors sous-agents `/sa-`) ne reçoit des sources de
        # session de code que `read_file`/`search_files` (+ skills, checkpoints, delegate à worktree) ; les noms de
        # `VOICE_HIDDEN` sont absents de son jeu. Ses enfants (`child_sources` du registre) gardent tout le jeu.
        self.voice_read_only: bool = False
        self._tenants: dict[Any, Registry] = {}
        self._lock = threading.Lock()
        # Outils retirés PAR FIL (`deny_tools` d'une session de l'hôte, nokker/local/api.py) : fil → noms. Absents du
        # catalogue montré au modèle (cœur, index, `tool_find`, schémas) ET refusés à l'appel (« outil inconnu »). Un
        # sous-agent `<fil>/sa-<id>` a ceux de son parent. Vide (défaut) : rien ne change.
        self._thread_hidden: dict[str, frozenset[str]] = {}

    def hide_for_thread(self, thread_id: str, names: Any) -> None:
        """Pose (remplace) la liste des outils retirés d'un fil ; liste vide = aucune."""
        hidden = frozenset(str(n) for n in names)
        with self._lock:
            if hidden:
                self._thread_hidden[thread_id] = hidden
                while len(self._thread_hidden) > 5000:  # borne mémoire : on oublie les plus anciens fils
                    self._thread_hidden.pop(next(iter(self._thread_hidden)), None)
            else:
                self._thread_hidden.pop(thread_id, None)

    def hidden_for(self, thread_id: str | None) -> frozenset[str]:
        tid = thread_id or ""
        if not self._thread_hidden:
            return frozenset()
        while tid not in self._thread_hidden and "/sa-" in tid:
            tid = tid.rsplit("/sa-", 1)[0]
        return self._thread_hidden.get(tid, frozenset())

    def _hidden_now(self) -> frozenset[str]:
        from nokker.tools.scope import current_thread

        return self.hidden_for(current_thread()) if self._thread_hidden else frozenset()

    def scope_key(self) -> str:
        """Périmètre du fil courant (`tools/scope.py`) : `session` (fil à session de code vivante) ; sinon `plain`
        (drapeau `code_tools_session_only`) ou `all` (jeu du locataire, comme avant)."""
        from nokker.tools.scope import current_thread

        other = "plain" if self.session_only else "all"
        thread = current_thread()
        if thread and self.first_steps_thread is not None:
            try:
                if self.first_steps_thread(thread):
                    return "first_steps"
            except Exception:  # noqa: BLE001 — fil illisible : un fil ordinaire
                logger.warning("fil Premiers pas illisible", exc_info=True)
        if not thread or self.has_session is None:
            return other
        try:
            return "session" if self.has_session(thread) else other
        except Exception:  # noqa: BLE001 — état des sessions illisible : pas de session
            logger.warning("session de code du fil illisible", exc_info=True)
            return other

    def _voice(self) -> bool:
        """La boucle principale (la voix) : fil sans `/sa-` (ou hors tour), drapeau `voice_read_only` allumé."""
        if not self.voice_read_only:
            return False
        from nokker.tools.scope import current_thread

        return "/sa-" not in (current_thread() or "")

    def cache_key(self) -> str:
        """Clé du jeu offert (empreinte du préfixe, `context/engine.py`) : périmètre du fil, et la voix."""
        hidden = self._hidden_now()
        return self.scope_key() + ("|voice" if self._voice() else "") + (
            "|deny:" + ",".join(sorted(hidden)) if hidden else "")

    def current(self) -> Registry:
        tid = current_tenant()
        if tid == INTERNAL_TENANT:
            return self.internal
        scope = self.scope_key()
        voice = self._voice()
        key = tid if scope == "all" and not voice else (tid, scope, voice)
        with self._lock:
            reg = self._tenants.get(key)
        if reg is not None:
            return reg
        sources, sure = self._available(tid)
        if scope != "first_steps":  # schéma ABSENT hors du fil Premiers pas
            sources = [s for s in sources if not getattr(s, "first_steps_only", False)]
        elif self.session_only:
            sources = [s for s in sources if not getattr(s, "code_session_only", False)]
        if scope == "session":  # le delegate des sessions (worktree), pas celui de conversation (régression cf497c9)
            sources = [s for s in sources if not getattr(s, "conversation_only", False)]
        elif scope == "plain":  # schéma ABSENT hors d'un fil de session, pas seulement refusé à l'appel
            sources = [s for s in sources if not getattr(s, "code_session_only", False)]
        sources = [*sources, *self.connectors.sources_for(tid)]
        keep = self.restrict(tid) if self.restrict is not None else None
        if keep is not None:
            from nokker.household.guard import FilteredSource

            sources = [FilteredSource(src, keep) for src in sources]
        full = sources
        if voice:  # la voix lit ; écrire et exécuter passent par ses enfants (delegate)
            sources = [HiddenNames(src, VOICE_HIDDEN) if getattr(src, "code_session_only", False) else src
                       for src in sources]
        reg = Registry(sources=sources, overlay=self.internal.overlay)  # variante approuvée : la même pour tous
        if voice:
            reg.child_sources = full  # `delegate` : les enfants reçoivent le jeu COMPLET de la session
        if not sure:
            return reg  # disponibilité illisible : rien en cache, on relira au prochain appel
        with self._lock:
            return self._tenants.setdefault(key, reg)

    def _available(self, tid: str) -> tuple[list[ToolSource], bool]:
        """Sources du testeur offertes à CE locataire : une source qui déclare `available_for(tid)` n'y est que si elle
        rend vrai (outils Lokkal : machine liée et non révoquée). Une vérification en échec écarte la source, sans
        mettre le résultat en cache (`sure` faux)."""
        out: list[ToolSource] = []
        sure = True
        for src in self.tester_sources:
            check = getattr(src, "available_for", None)
            if check is None:
                out.append(src)
                continue
            try:
                if check(tid):
                    out.append(src)
            except Exception:  # noqa: BLE001 — base injoignable : l'outil manque à ce tour, il reviendra
                logger.warning("disponibilité de %s illisible pour %s", type(src).__name__, tid, exc_info=True)
                sure = False
        return out, sure

    def forget(self, tenant_id: str) -> None:
        with self._lock:
            for k in [k for k in self._tenants if k == tenant_id or (isinstance(k, tuple) and k[0] == tenant_id)]:
                self._tenants.pop(k, None)

    # ───────── core.ports.ToolRegistry ─────────

    def core(self) -> list[ToolSpec]:
        hidden = self._hidden_now()
        return [s for s in self.current().core() if s.name not in hidden] if hidden else self.current().core()

    def spec(self, name: str) -> ToolSpec | None:
        return None if name in self._hidden_now() else self.current().spec(name)

    def find(self, query: str, limit: int = 5) -> list[ToolSpec]:
        hidden = self._hidden_now()
        if not hidden:
            return self.current().find(query, limit)
        return [s for s in self.current().find(query, limit + len(hidden)) if s.name not in hidden][:limit]

    def index(self) -> list[tuple[str, str]]:
        hidden = self._hidden_now()
        return [(n, d) for n, d in self.current().index() if n not in hidden] if hidden else self.current().index()

    def call(self, name: str, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult:
        if name in self.hidden_for(ctx.thread_id or None):
            from nokker.tools.registry import unknown_tool_result

            return unknown_tool_result(name)
        return self.current().call(name, arguments, ctx)

    # ───────── crochets de Registry ─────────

    def refresh(self) -> None:
        self.internal.refresh()
        with self._lock:
            self._tenants.clear()

    def turn_done(self, thread_id: str) -> None:
        self.current().turn_done(thread_id)

    def unavailable(self) -> list[tuple[str, str]]:
        return self.current().unavailable()

    def mcp_servers(self) -> list[str]:
        return self.current().mcp_servers()

    def required_unavailable(self, names: Any, retry_s: float = 0.0, cache_s: float = 0.0) -> list[tuple[str, str]]:
        return self.current().required_unavailable(names, retry_s, cache_s)

    def close(self) -> None:
        # Les sources partagées sont toutes dans le registre interne ; celles des connecteurs appartiennent au
        # fournisseur (ConnectorProvider).
        self.internal.close()


class NullMemory:
    """Aucune mémoire longue : pas de rappel, rien de proposé, aucun outil. Celle d'un testeur, et celle de tout le
    monde quand `memory_mcp_url` est vide (bêta OVH : aucune connexion à la mémoire de l'instance interne)."""

    def recall(self, query: str, k: int = 5) -> list[Recall]:
        return []

    def propose(self, thread_id: str, facts: list[str], provenance: str | None = None) -> None:
        return None

    def specs(self) -> list[ToolSpec]:
        return []

    def call(self, name: str, arguments: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return ToolResult(call_id="", name=name, content=mt.pick(mt.UNKNOWN_TOOL_BARE).format(name=name), is_error=True)


class TenantMemory:
    """`core.ports.MemoryPort` du noyau : la mémoire de l'interne pour `tn_ninabot`, `NullMemory` pour tout autre.

    `recall` est résolu à l'ACCÈS (`kernel.memory.recall`), dans le fil de l'appelant, où le locataire est fixé : le
    rappel part ensuite dans un pool de threads (`core/loop.py`) avec la bonne mémoire déjà choisie, que le pool emporte
    le contexte (`submit_in_context`) ou non. Hors scope, l'accès lève `NoTenant`."""

    def __init__(self, internal: MemoryPort,
                 tenant_memory: Callable[[str], MemoryPort | None] | None = None) -> None:
        self.internal = internal
        self.null = NullMemory()
        # Mémoire d'un locataire testeur quand il en a une : la mémoire commune de son foyer (lot X23,
        # nokker/household/memory.py) ; None (défaut, drapeau éteint) ou rien pour ce locataire : NullMemory.
        self.tenant_memory = tenant_memory

    def for_tenant(self) -> MemoryPort:
        tid = current_tenant()
        if tid == INTERNAL_TENANT:
            return self.internal
        if self.tenant_memory is not None:
            try:
                mem = self.tenant_memory(tid)
            except Exception:  # noqa: BLE001 — une mémoire illisible ne casse jamais le tour : rien de rappelé
                logger.warning("mémoire du locataire %s illisible", tid, exc_info=True)
                mem = None
            if mem is not None:
                return mem
        return self.null

    @property
    def recall(self) -> Callable[..., list[Recall]]:
        return self.for_tenant().recall

    @property
    def recall_for(self) -> Callable[..., list[Recall]]:
        """Rappel qui connaît le fil (mémoire de projet, X1) ; une mémoire qui ne le porte pas : `recall` tel quel."""
        mem = self.for_tenant()
        fn = getattr(mem, "recall_for", None)
        return fn if fn is not None else (lambda thread_id, query, k=5: mem.recall(query, k))

    def propose(self, thread_id: str, facts: list[str], provenance: str | None = None) -> None:
        from nokker.memory.provenance import propose_facts

        propose_facts(self.for_tenant(), thread_id, facts, provenance or "")


class TenantEscalator:
    """`core.ports.Escalator` : celui de l'interne (« Je transmets à l'équipe ») pour `tn_ninabot` ; chez un testeur, aucun
    destinataire interne nommé — la décision revient à l'utilisateur."""

    def __init__(self, internal: Any) -> None:
        self.internal = internal

    def escalate(self, turn: Any, reason: str) -> str:
        if current_tenant() == INTERNAL_TENANT:
            return self.internal.escalate(turn, reason)
        logger.info("escalade (testeur) : fil=%s tour=%d motif=%s", turn.thread_id, turn.index, reason)
        from nokker.core import person_texts as ptx

        lang = getattr(turn, "lang", None) or None
        return ptx.pick(ptx.TENANT_STOP, lang).format(reason=reason) if reason else ptx.pick(ptx.TENANT_STOP_BARE, lang)

    def cannot_continue(self, turn: Any, why: str) -> str:
        """Panne qui se règle seule : la même phrase pour tous les locataires (personne à qui transmettre)."""
        from nokker.qa.escalate import cannot_continue_text

        logger.info("arrêt : fil=%s tour=%d motif=%s", turn.thread_id, turn.index, why)
        return cannot_continue_text(why, getattr(turn, "lang", None) or None)


__all__ = ["NullMemory", "TenantEscalator", "TenantMemory", "TenantRegistry"]
