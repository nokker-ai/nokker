"""Atelier (docs/ATELIER.md) : le MANIFESTE d'un script que Nokker écrit, essaie en bac isolé, puis fait tourner chez la
personne sur une planification, après UNE carte d'installation. Module pur : validation, droits, empreinte.

Le manifeste est ce que la carte MONTRE (une phrase d'objet, l'horaire, les domaines réseau, les dossiers, quand et par
où il prévient, le budget) ; rien de ce qu'il porte n'est exécuté. Les DROITS (`rights`) sont ce qu'un script ne peut
pas élargir sans nouvelle carte : domaines, dossiers, horaire, budget, canal d'alerte. La carte est liée à
`approval_digest(code_sha, rights)` : un changement de code OU de droits invalide l'accord ; une réparation du code à
droits constants ne demande pas de nouvelle carte (décision du 16.12) mais passe par un essai vert, une notification, un
journal des deux empreintes et un retour à la version précédente.

Refus (jamais un repli) : sortie du bac (commande système, fichier hors dossiers déclarés), domaine non déclaré ou
trop large, horaire trop fréquent, budget absent, plus d'un millier de fichiers de code, code illisible."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any

from nokker.agents.cron import Cron, CronError, zone

MAX_PURPOSE = 200
MAX_DOMAINS = 20
MAX_MOUNTS = 5
MAX_FILES = 200
MAX_CODE_BYTES = 512 * 1024
MIN_INTERVAL_MIN = 15          # un script planifié ne passe pas plus d'une fois par quart d'heure
BUDGET_CAPS = {"runs_per_day": 96, "seconds_per_run": 300, "memory_mb": 1024, "bytes_out_mb": 50, "model_calls_per_day": 50}
NOTIFY_CHANNELS = ("app", "telegram")
NOTIFY_WHEN = ("change", "always", "error")
RUNTIMES = ("python",)
# Clés qui disent « sortir du bac » : refusées par nom, jamais ignorées en silence.
EXIT_KEYS = frozenset({"exec", "shell", "system", "commands", "command", "sudo", "outside_sandbox", "host_access",
                       "network_all", "allow_all", "privileged", "mounts_rw", "write_folders"})
_HOST = re.compile(r"^(?:\*\.)?(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}$")
# Suffixes publics trop larges pour un joker (`*.com`) : un joker doit nommer un site, pas une extension.
_WIDE = frozenset({"com", "net", "org", "io", "ch", "fr", "de", "it", "uk", "co.uk", "eu", "app", "dev", "ai", "info",
                   "biz", "me", "us", "ru", "cn", "jp", "es", "nl", "be", "at", "pl", "se", "no", "dk", "fi", "pt"})
_PRIVATE_SUFFIX = ("localhost", "local", "internal", "lan", "home", "corp", "intranet", "ts.net", "onion", "test",
                   "invalid", "example")
# Refusés eux-mêmes ET tout ce qu'ils contiennent (système) ; ces autres racines ne sont refusées que telles quelles.
_SYSTEM_MOUNT = ("/etc", "/proc", "/sys", "/dev", "/boot", "/root", "/var", "/usr", "/bin", "/sbin", "/lib", "/run")
_ROOT_ONLY_MOUNT = ("/", "/home", "/tmp", "/mnt", "/opt", "/media", "/srv")
_MOUNT_BAD_PART = (".ssh", ".gnupg", ".aws", ".config", ".kube", ".docker", ".nokker", ".mozilla", ".password-store",
                   "keyring", "wallet", "id_rsa", "id_ed25519")
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.\-]{0,59}$")


class AtelierError(ValueError):
    """Manifeste ou code refusé. `code` : identifiant stable (textes de la personne), `detail` : le champ en cause."""

    def __init__(self, code: str, message: str, detail: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class Manifest:
    name: str
    purpose: str
    schedule: dict[str, str]          # {cron, tz}
    domains: tuple[str, ...]
    mounts: tuple[str, ...]           # dossiers montés en LECTURE SEULE (en plus du dossier propre du script)
    notify: dict[str, str]            # {channel, when}
    budget: dict[str, int]
    entry: str = "main.py"
    runtime: str = "python"

    def rights(self) -> dict[str, Any]:
        """Ce qui exige une nouvelle carte quand ça change."""
        return {"domains": sorted(self.domains), "mounts": sorted(self.mounts), "schedule": dict(self.schedule),
                "budget": dict(sorted(self.budget.items())), "notify": dict(sorted(self.notify.items()))}

    def to_json(self) -> dict[str, Any]:
        return {"name": self.name, "purpose": self.purpose, "schedule": dict(self.schedule),
                "domains": list(self.domains), "mounts": list(self.mounts), "notify": dict(self.notify),
                "budget": dict(self.budget), "entry": self.entry, "runtime": self.runtime}


def _canon(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()


def rights_digest(m: Manifest) -> str:
    return hashlib.sha256(_canon(m.rights())).hexdigest()


def code_sha(files: dict[str, str | bytes]) -> str:
    """Empreinte du code : chemins triés, contenu octet par octet (le même code donne la même empreinte)."""
    h = hashlib.sha256()
    for path in sorted(files):
        data = files[path].encode() if isinstance(files[path], str) else files[path]
        h.update(len(path).to_bytes(4, "big") + path.encode() + len(data).to_bytes(8, "big") + data)
    return h.hexdigest()


def approval_digest(code: str, m: Manifest) -> str:
    """Ce que la carte d'installation approuve : CE code avec CES droits."""
    return hashlib.sha256(code.encode() + b"|" + rights_digest(m).encode()).hexdigest()


def needs_new_card(old: Manifest, new: Manifest) -> list[str]:
    """Droits qui ont changé entre deux manifestes (vide : une réparation du code à droits constants suffit)."""
    a, b = old.rights(), new.rights()
    changed = [k for k in a if a[k] != b[k]]
    # ce que la carte ANNONCE (nom, objet) et ce qui tourne (point d'entrée, langage) : s'ils changent, le script ne fait plus
    # ce que la personne a approuvé : nouvelle carte
    changed += [k for k in ("name", "purpose", "entry", "runtime") if getattr(old, k) != getattr(new, k)]
    return changed


# ── validation ──
def _text(v: Any, field_: str, limit: int, code: str) -> str:
    if not isinstance(v, str) or not v.strip():
        raise AtelierError(code, f"{field_} : texte attendu", field_)
    t = " ".join(v.split())
    if len(t) > limit:
        raise AtelierError(code, f"{field_} : {limit} caractères au plus", field_)
    return t


def norm_domain(raw: Any) -> str:
    if not isinstance(raw, str):
        raise AtelierError("domain_invalid", "domains : des noms de domaine", "domains")
    d = raw.strip().lower().rstrip(".")
    if d.startswith("["):
        raise AtelierError("domain_ip", "une adresse IP n'est pas un domaine : nomme le site", "domains")
    if d.startswith("*."):  # joker : il doit nommer un site, pas une extension (avant tout autre contrôle de forme)
        base = d[2:]
        if base in _WIDE or "." not in base:
            raise AtelierError("domain_too_wide", f"joker trop large : {d} (nomme le site)", "domains")
    if not d or "/" in d or ":" in d or "@" in d or " " in d or d.startswith("-"):
        raise AtelierError("domain_invalid", f"domaine illisible : {raw[:60]}", "domains")
    try:
        d = d.encode("idna").decode()
    except UnicodeError:
        raise AtelierError("domain_invalid", f"domaine illisible : {raw[:60]}", "domains") from None
    if re.fullmatch(r"[0-9.]+", d) or "[" in d:
        raise AtelierError("domain_ip", "une adresse IP n'est pas un domaine : nomme le site", "domains")
    if d.endswith(_PRIVATE_SUFFIX) or d in _PRIVATE_SUFFIX:
        raise AtelierError("domain_private", f"domaine interne refusé : {d}", "domains")
    if not _HOST.match(d):
        raise AtelierError("domain_invalid", f"domaine illisible : {raw[:60]}", "domains")
    return d


def norm_mount(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise AtelierError("mount_invalid", "mounts : des chemins de dossier", "mounts")
    p = re.sub(r"/+", "/", raw.strip())
    if ".." in p.split("/") or "\x00" in p or not (p.startswith("/") or p.startswith("~/")):
        raise AtelierError("mount_invalid", f"chemin refusé : {p[:80]}", "mounts")
    p = p.rstrip("/") or "/"
    low = p.lower()
    if p in _ROOT_ONLY_MOUNT or p == "~" or any(low == f or low.startswith(f + "/") for f in _SYSTEM_MOUNT):
        raise AtelierError("mount_system", f"dossier du système refusé : {p}", "mounts")
    if any(part in low for part in _MOUNT_BAD_PART):
        raise AtelierError("mount_secret", f"dossier de clés ou de réglages refusé : {p}", "mounts")
    return p


def norm_schedule(raw: Any) -> dict[str, str]:
    if not isinstance(raw, dict):
        raise AtelierError("schedule_missing", "schedule : {cron, tz} attendu", "schedule")
    cron, tz = raw.get("cron"), raw.get("tz") or "Europe/Zurich"
    if not isinstance(cron, str) or not isinstance(tz, str):
        raise AtelierError("schedule_missing", "schedule : cron et tz sont des textes", "schedule")
    try:
        c = Cron.parse(cron.strip())
        zone(tz)
    except (CronError, ValueError):
        raise AtelierError("schedule_invalid", "horaire illisible : 5 champs cron attendus, par exemple 0 8 * * *",
                           "schedule") from None
    if _interval_minutes(c) < MIN_INTERVAL_MIN:
        raise AtelierError("schedule_too_frequent", f"pas plus d'un passage toutes les {MIN_INTERVAL_MIN} minutes",
                           "schedule")
    return {"cron": " ".join(cron.split()), "tz": tz}


def _interval_minutes(cron: Cron) -> int:
    """Plus petit écart entre deux passages d'une même journée (cyclique), d'après les minutes et les heures du cron."""
    times = sorted(h * 60 + m for h in cron.hours for m in cron.minutes)
    if len(times) < 2:
        return 24 * 60
    return min([b - a for a, b in zip(times, times[1:])] + [24 * 60 - times[-1] + times[0]])


def norm_budget(raw: Any) -> dict[str, int]:
    if not isinstance(raw, dict) or not raw:
        raise AtelierError("budget_missing", "budget : un plafond par ressource est obligatoire", "budget")
    out: dict[str, int] = {}
    for k in BUDGET_CAPS:
        v = raw.get(k)
        if isinstance(v, bool) or not isinstance(v, int) or v < 0:
            raise AtelierError("budget_missing", f"budget.{k} : entier ≥ 0 attendu", f"budget.{k}")
        if v > BUDGET_CAPS[k]:
            raise AtelierError("budget_too_high", f"budget.{k} : {BUDGET_CAPS[k]} au plus", f"budget.{k}")
        out[k] = v
    if out["runs_per_day"] < 1 or out["seconds_per_run"] < 1:
        raise AtelierError("budget_missing", "budget : au moins un passage et une seconde", "budget")
    return out


def norm_notify(raw: Any) -> dict[str, str]:
    if not isinstance(raw, dict):
        raise AtelierError("notify_missing", "notify : {channel, when} attendu", "notify")
    ch, when = raw.get("channel"), raw.get("when")
    if ch not in NOTIFY_CHANNELS or when not in NOTIFY_WHEN:
        raise AtelierError("notify_missing", f"notify : canal parmi {NOTIFY_CHANNELS}, quand parmi {NOTIFY_WHEN}", "notify")
    return {"channel": ch, "when": when}


def validate_manifest(raw: Any) -> Manifest:
    if not isinstance(raw, dict):
        raise AtelierError("manifest_invalid", "manifeste : un objet attendu")
    bad = sorted(set(raw) & EXIT_KEYS)
    if bad:
        raise AtelierError("sandbox_exit", f"sortie du bac refusée ({', '.join(bad)}) : un script planifié reste dans son "
                           "bac, sur ses domaines et son dossier", bad[0])
    if _NAME.match(str(raw.get("name") or "")) is None:
        raise AtelierError("manifest_invalid", "name : 60 caractères au plus, lettres, chiffres, espaces, _ . -", "name")
    runtime = raw.get("runtime", "python")
    entry = raw.get("entry", "main.py")
    if runtime not in RUNTIMES:
        raise AtelierError("manifest_invalid", f"runtime : {RUNTIMES}", "runtime")
    if not isinstance(entry, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]{0,79}\.py", entry) or ".." in entry:
        raise AtelierError("manifest_invalid", "entry : un fichier .py du dossier du script", "entry")
    domains_raw = raw.get("domains")
    if not isinstance(domains_raw, list):
        raise AtelierError("domain_missing", "domains : la liste des domaines autorisés (vide si aucun réseau)", "domains")
    domains = tuple(dict.fromkeys(norm_domain(d) for d in domains_raw))
    if len(domains) > MAX_DOMAINS:
        raise AtelierError("domain_too_many", f"domains : {MAX_DOMAINS} au plus", "domains")
    if raw.get("mounts"):  # le choix d'un dossier de la personne ne se fait que sur SA carte, jamais dans le manifeste du modèle
        raise AtelierError("mount_not_allowed", "mounts : un dossier de la personne ne se choisit que sur sa carte, pas dans "
                           "le manifeste", "mounts")
    mounts: tuple[str, ...] = ()
    return Manifest(name=raw["name"].strip(), purpose=_text(raw.get("purpose"), "purpose", MAX_PURPOSE, "purpose_missing"),
                    schedule=norm_schedule(raw.get("schedule")), domains=domains, mounts=mounts,
                    notify=norm_notify(raw.get("notify")), budget=norm_budget(raw.get("budget")), entry=entry,
                    runtime=runtime)


def validate_files(files: Any, entry: str = "main.py") -> dict[str, str]:
    """Le code du script : {chemin relatif: texte}, ≤ 200 fichiers, 512 Kio au total, le point d'entrée présent."""
    if not isinstance(files, dict) or not files:
        raise AtelierError("code_missing", "files : le code du script {chemin: texte}", "files")
    if len(files) > MAX_FILES:
        raise AtelierError("code_too_big", f"files : {MAX_FILES} fichiers au plus", "files")
    out: dict[str, str] = {}
    total = 0
    for path, text in files.items():
        if not isinstance(path, str) or not isinstance(text, str) or path.startswith("/") or ".." in path.split("/") \
                or "\x00" in path or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./ -]{0,119}", path):
            raise AtelierError("code_invalid", f"chemin ou contenu refusé : {str(path)[:60]}", "files")
        total += len(text.encode())
        out[path] = text
    if total > MAX_CODE_BYTES:
        raise AtelierError("code_too_big", f"files : {MAX_CODE_BYTES // 1024} Kio au plus", "files")
    if entry not in out:
        raise AtelierError("code_missing", f"le point d'entrée {entry} manque", "entry")
    return out


@dataclass
class Installation:
    """Ce que la carte d'installation approuve et ce qui est installé (états : docs/ATELIER.md §5)."""
    script_id: str
    manifest: Manifest
    code_sha: str
    approved_digest: str
    version: int = 1
    history: list[dict[str, Any]] = field(default_factory=list)   # [{version, code_sha, at, kind: approved|repair}]


__all__ = ["AtelierError", "Installation", "Manifest", "approval_digest", "code_sha", "needs_new_card", "norm_domain",
           "norm_mount", "norm_schedule", "rights_digest", "validate_files", "validate_manifest"]
