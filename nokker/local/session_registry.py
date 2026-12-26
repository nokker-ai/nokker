"""Enregistrement des sessions locales sur disque (`<state_dir>/local-sessions.json`, docs/HOST-EMBED.md §4.1).

Les sessions du Lokkal (`POST /v1/local/sessions`) vivent en mémoire du noyau. Après un redémarrage, les outils de code
d'un fil sont refusés (plus de racine, `NO_WORKSPACE`), mais les contraintes qui RESTREIGNENT le fil (`deny_tools`,
`memory`, `escalate: false`, plafond de dépense, classe de passerelle) seraient perdues si la personne continuait le fil
sans que l'hôte rouvre la session : échec OUVERT. Ce module garde UN enregistrement par fil, avec ces contraintes seulement.

Règle : ce qui restreint survit au redémarrage, ce qui relâche ne survit pas (l'hôte le redonne à la réouverture). Les
outils ne sont JAMAIS repris tout seuls : la racine et le bac ne sont rouverts que par l'hôte.

Format versionné `{"version": 1, "threads": {fil: enregistrement}}`, fichier 0600, écriture atomique (fichier temporaire
dans le même dossier, fsync, rename), verrou du processus et verrou de fichier. Aucune valeur d'en-tête d'amont n'est
écrite : seulement leurs NOMS, et la classe quand elle appartient à la liste fermée des classes (jamais un identifiant).

Échec fermé :
- enregistrement individuel illisible (JSON valide, champ invalide) : CE fil refuse tout outil jusqu'à sa réouverture ;
- fichier illisible (JSON invalide, mauvaise version, droits) : tout fil non (ré)ouvert dans ce processus refuse tout outil.
  Le fichier est mis de côté (`local-sessions.json.corrupt-<horodatage>`, jamais supprimé) à la première écriture,
  c'est-à-dire à la prochaine ouverture d'une session.
"""
from __future__ import annotations

import json
import logging
import os
import re
import stat
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover — hors POSIX : verrou du processus seulement
    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger("nokker.local.session_registry")

FILE_NAME = "local-sessions.json"
VERSION = 1
# Classes de passerelle écrites sur disque : liste FERMÉE (docs/DATA-CLASS.md) ; toute autre valeur est un identifiant
# opaque de l'hôte et n'est jamais écrite.
GATE_CLASSES = ("standard", "confidential")
GATE_CLASS_HEADER = "X-Gate-Class"
MAX_DENY = 400
_TOOL_NAME = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_KEYS = frozenset({"thread_id", "cwd", "root", "opened_at", "deny_tools", "memory", "upstream_headers", "escalate",
                   "budget"})
_BUDGET_KEYS = ("max_cost_chf", "max_cost_usd", "max_total_tokens")

# État du fichier au chargement (`registry` de `GET /v1/local/sessions`).
OFF, ABSENT, OK, UNREADABLE = "off", "absent", "ok", "unreadable"


def root_thread(thread_id: str | None) -> str:
    """Fil de session d'un fil de sous-agent `<fil>/sa-…`."""
    return (thread_id or "").split("/sa-", 1)[0]


def upstream_record(headers: dict[str, str]) -> dict[str, Any] | None:
    """Ce qui est écrit des en-têtes d'amont d'une session : leurs NOMS, et la classe si elle est dans la liste fermée.
    Aucune autre valeur."""
    if not headers:
        return None
    cls = headers.get(GATE_CLASS_HEADER)
    return {"names": sorted(headers), "class": cls if cls in GATE_CLASSES else None}


def _budget_ok(raw: Any) -> bool:
    from nokker.ledger.session_budget import BudgetError, parse_limits

    if raw is None:
        return True
    if not isinstance(raw, dict) or set(raw) - set(_BUDGET_KEYS):
        return False
    try:
        parse_limits(raw)
    except BudgetError:
        return False
    return True


def _invalid_field(key: str, rec: Any) -> str | None:
    """Nom du premier champ invalide de l'enregistrement (jamais sa valeur) ; None : valide."""
    from nokker.memory.session_mode import MODES
    from nokker.providers.gate import FIELDS

    if not isinstance(rec, dict):
        return "enregistrement"
    unknown = sorted(set(rec) - _KEYS)
    if unknown:
        return "clé inconnue"
    if rec.get("thread_id") != key or not key:
        return "thread_id"
    for name in ("cwd", "root"):
        v = rec.get(name)
        if not isinstance(v, str) or not os.path.isabs(v):
            return name
    if not isinstance(rec.get("opened_at"), str):
        return "opened_at"
    deny = rec.get("deny_tools")
    if not isinstance(deny, list) or len(deny) > MAX_DENY \
            or not all(isinstance(n, str) and _TOOL_NAME.fullmatch(n) for n in deny):
        return "deny_tools"
    if rec.get("memory") is not None and rec.get("memory") not in MODES:
        return "memory"
    up = rec.get("upstream_headers")
    if up is not None:
        if not isinstance(up, dict) or set(up) != {"names", "class"} or not isinstance(up["names"], list) \
                or not up["names"] or not all(n in FIELDS.values() for n in up["names"]) \
                or (up["class"] is not None and up["class"] not in GATE_CLASSES):
            return "upstream_headers"
    if rec.get("escalate") not in (None, False):
        return "escalate"
    if not _budget_ok(rec.get("budget")):
        return "budget"
    return None


class SessionRegistry:
    """Enregistrements des sessions locales. `path` None : rien n'est persisté (comportement d'avant)."""

    def __init__(self, path: str | Path | None) -> None:
        self.path = Path(path) if path is not None else None
        self.state = OFF if self.path is None else ABSENT
        self._records: dict[str, dict[str, Any]] = {}  # enregistrements valides
        self._raw_broken: dict[str, Any] = {}  # enregistrements invalides, gardés tels quels sur disque
        self._broken: set[str] = set()  # fils dont l'enregistrement est invalide : tout outil refusé
        self._opened: set[str] = set()  # fils ouverts (ou rouverts) dans CE processus
        self._pending_corrupt = False  # fichier illisible à mettre de côté avant la première écriture
        self._lock = threading.RLock()

    # ── lecture (démarrage, lecture seule) ──
    def load(self) -> None:
        """Relit le fichier SANS rien écrire. Absent : comportement d'avant. Illisible : échec fermé (`state`)."""
        if self.path is None:
            return
        with self._lock:
            self._records, self._raw_broken, self._broken = {}, {}, set()
            try:
                st = os.stat(self.path)
            except FileNotFoundError:
                self.state = ABSENT
                return
            except OSError:
                self._unreadable("inaccessible")
                return
            if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH) or not stat.S_ISREG(st.st_mode):
                self._unreadable("droits")  # modifiable par un autre que le propriétaire : contenu non fiable
                return
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                self._unreadable("JSON")
                return
            if not isinstance(raw, dict) or raw.get("version") != VERSION or not isinstance(raw.get("threads"), dict):
                self._unreadable("version")
                return
            for key, rec in raw["threads"].items():
                bad = _invalid_field(str(key), rec)
                if bad is None:
                    self._records[key] = rec
                else:
                    logger.warning("session locale %.64s : enregistrement illisible (%s) ; tout outil refusé sur ce fil "
                                   "jusqu'à sa réouverture", key, bad)
                    self._raw_broken[key] = rec
                    self._broken.add(key)
            self.state = OK

    def _unreadable(self, why: str) -> None:
        logger.error("enregistrement des sessions locales illisible (%s, %s) : tout outil refusé sur tout fil non rouvert",
                     self.path, why)
        self.state = UNREADABLE
        self._pending_corrupt = True

    # ── état ──
    def blocked(self, thread_id: str | None) -> bool:
        """Tout outil refusé sur ce fil (sous-agents compris) : enregistrement invalide, ou fichier illisible, tant que
        la session n'a pas été (ré)ouverte dans ce processus."""
        tid = root_thread(thread_id)
        with self._lock:
            if tid in self._opened:
                return False
            return tid in self._broken or self.state == UNREADABLE

    def block(self, thread_id: str) -> None:
        """Une contrainte relue n'a pas pu être réappliquée : tout outil refusé sur ce fil jusqu'à sa réouverture."""
        with self._lock:
            self._broken.add(thread_id)

    def records(self) -> dict[str, dict[str, Any]]:
        """Enregistrements valides relus au démarrage, pour les fils pas encore rouverts."""
        with self._lock:
            return {t: dict(r) for t, r in self._records.items() if t not in self._opened}

    def to_reopen(self) -> list[str]:
        """Fils persistés à rouvrir (valides ou non), dans l'ordre du fichier."""
        with self._lock:
            return [t for t in [*self._records, *self._raw_broken] if t not in self._opened]

    def cwd_of(self, thread_id: str) -> str | None:
        with self._lock:
            rec = self._records.get(thread_id)
            return rec["cwd"] if rec is not None else None

    # ── écriture ──
    def put(self, record: dict[str, Any]) -> None:
        """(Re)ouverture d'une session : l'enregistrement du fil est REMPLACÉ et le fil n'est plus à rouvrir. Lève OSError
        si le fichier ne peut pas être écrit (la session n'est alors pas gardée)."""
        tid = record["thread_id"]
        if self.path is None:
            with self._lock:
                self._opened.add(tid)
            return
        bad = _invalid_field(tid, record)
        if bad is not None:
            raise ValueError(f"enregistrement de session invalide ({bad})")
        with self._lock:
            records = {**self._records, tid: dict(record)}
            broken = {k: v for k, v in self._raw_broken.items() if k != tid}
            self._write(records, broken)
            self._records, self._raw_broken = records, broken
            self._broken.discard(tid)
            self._opened.add(tid)

    def update_budget(self, thread_id: str, budget: dict[str, Any] | None) -> None:
        """Plafond changé en cours de session (`PUT …/budget`) : reporté dans l'enregistrement du fil s'il existe."""
        with self._lock:
            rec = self._records.get(thread_id)
            if self.path is None or rec is None or rec.get("budget") == budget:
                return
            self._write({**self._records, thread_id: {**rec, "budget": budget}}, self._raw_broken)
            self._records[thread_id] = {**rec, "budget": budget}

    def remove(self, thread_id: str) -> bool:
        """`DELETE /v1/local/sessions/{fil}` : retire l'enregistrement. Un fil refusé le reste jusqu'à sa réouverture."""
        with self._lock:
            if self.path is None or (thread_id not in self._records and thread_id not in self._raw_broken):
                return False
            records = {k: v for k, v in self._records.items() if k != thread_id}
            broken = {k: v for k, v in self._raw_broken.items() if k != thread_id}
            self._write(records, broken)
            self._records, self._raw_broken = records, broken
            return True

    @contextmanager
    def _file_lock(self) -> Iterator[None]:
        assert self.path is not None
        if fcntl is None:
            yield
            return
        fd = os.open(self.path.with_name(self.path.name + ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def _write(self, records: dict[str, Any], broken: dict[str, Any]) -> None:
        assert self.path is not None
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._file_lock():
            if self._pending_corrupt:
                stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + f"-{int(time.time() * 1000) % 1000:03d}"
                aside = self.path.with_name(f"{self.path.name}.corrupt-{stamp}")
                try:
                    os.replace(self.path, aside)
                    logger.error("enregistrement des sessions locales illisible mis de côté : %s", aside)
                except FileNotFoundError:
                    pass
                self._pending_corrupt = False
            body = json.dumps({"version": VERSION, "threads": {**broken, **records}}, ensure_ascii=False,
                              sort_keys=True)
            fd, tmp = tempfile.mkstemp(prefix=self.path.name + ".", suffix=".tmp", dir=self.path.parent)
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(body)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, self.path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            try:
                dfd = os.open(self.path.parent, os.O_RDONLY)
            except OSError:
                return
            try:
                os.fsync(dfd)
            except OSError:
                pass
            finally:
                os.close(dfd)

    def __repr__(self) -> str:  # jamais un enregistrement dans un journal
        return f"SessionRegistry(state={self.state}, threads={len(self._records)})"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


__all__ = ["ABSENT", "FILE_NAME", "GATE_CLASSES", "OFF", "OK", "UNREADABLE", "VERSION", "SessionRegistry", "now_iso",
           "root_thread", "upstream_record"]
