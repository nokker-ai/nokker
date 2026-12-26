"""Le coffre d'une installation Lokkal : choix du fournisseur, deux portées, caviardage de toute valeur connue.

- **Choix explicite** : `NOKKER_SECRETS_PROVIDER` (posé par le compose) prime sur `local.secrets.provider` ; défaut
  `file`. Une adresse OpenBao présente sans ce choix ne bascule RIEN : elle donne un avis (`notice`, journalisé au
  démarrage, rendu par `GET /v1/local/secrets` et `nokker secret list`).
- **Portées** : `user` (les secrets de l'utilisateur, `nokker secret …`, références `secret:NOM`) et `system` (clés du
  noyau : clé du Router, jeton de machine, clés BYOK — nokker/local/setup.py). Les deux suivent le fournisseur choisi.
- **Caviardage** (`VaultKnownSecrets`) : toute valeur des deux portées entre dans le coffre de valeurs connues des
  invariants (`qa/secrets.py::KnownSecrets`), donc dans `redact_result` (chaque résultat d'outil) et `scrub_output`
  (chaque réponse) ; relu toutes les `ttl_s` secondes (une écriture par la commande, dans un autre processus, est
  vue au plus tard là) et tout de suite après une écriture par l'API. Une valeur remplacée ou effacée reste
  caviardée jusqu'au redémarrage (elle a pu entrer dans un fil avant). Valeurs de moins de 4 caractères : non
  caviardées (elles remplaceraient des mots ordinaires partout).
"""
from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from nokker.qa.secrets import KnownSecrets
from nokker.secrets.base import SecretInfo, SecretsError, SecretsProvider
from nokker.secrets.file import DEFAULT_KEY_ENV, FileSecrets
from nokker.secrets.openbao import ENV_ADDR, OpenBaoSecrets, OpenBaoSession, session_from_config
from nokker.secrets.refs import SecretResolver

logger = logging.getLogger("nokker.secrets")

ENV_PROVIDER = "NOKKER_SECRETS_PROVIDER"
PROVIDERS = ("file", "openbao")
SYSTEM_HANDLE_PREFIX = "nokker:"  # poignée d'une clé du noyau : [secret:nokker:router]
MIN_REDACT_LEN = 4


def chosen_provider(cfg: dict[str, Any] | None) -> str:
    kind = (os.environ.get(ENV_PROVIDER) or (cfg or {}).get("provider") or "file").strip().lower()
    if kind not in PROVIDERS:
        raise SecretsError(f"fournisseur de secrets inconnu : {kind!r} (file | openbao)", "config")
    return kind


def build_provider(kind: str, scope: str, cfg: dict[str, Any], state_dir: Path,
                   session: OpenBaoSession | None = None) -> SecretsProvider:
    """Un fournisseur pour une portée. `file` : `<state_dir>/vault.bin` (les deux portées dans le même fichier)."""
    if kind == "file":
        f = cfg.get("file") or {}
        return FileSecrets(path=Path(f.get("path") or state_dir / "vault.bin"), scope=scope,
                           key_env=f.get("key_env", DEFAULT_KEY_ENV),
                           key_file=Path(f.get("key_file") or state_dir / "vault.key"),
                           create_key=bool(f.get("create_key", True)))
    o = cfg.get("openbao") or {}
    return OpenBaoSecrets(session=session or session_from_config(o), scope=scope,
                          mount=o.get("mount") or "nokker", prefix=o.get("prefix") or "")


def _openbao_prepared(o: dict[str, Any]) -> bool:
    from nokker.secrets.openbao import ENV_ROLE_ID_FILE, ENV_TOKEN_FILE

    if not (os.environ.get(ENV_ADDR) or o.get("address")):
        return False
    files = [os.environ.get(ENV_ROLE_ID_FILE) or o.get("role_id_file"), os.environ.get(ENV_TOKEN_FILE) or o.get("token_file")]
    return any(f and Path(f).expanduser().is_file() for f in files)


class VaultNotFresh(SecretsError):
    """Le coffre distant (OpenBao) n'a pas pu être relu à l'échéance : l'ensemble des valeurs connues est peut-être périmé, donc RIEN ne
    part au modèle ce tour-ci (règle : jamais d'envoi avec un cache périmé). Message sans valeur ; le texte vu par la personne est
    fixé ailleurs (texte à HPC)."""

    def __init__(self, why: str = "") -> None:
        super().__init__("coffre non relu : le tour s'arrête" + (f" ({why})" if why else ""), "stale")


class VaultKnownSecrets(KnownSecrets):
    """`KnownSecrets` nourri par le coffre. Garde chaque valeur vue (valeur → nom) jusqu'au redémarrage."""

    def __init__(self, providers: list[SecretsProvider], ttl_s: float = 30.0) -> None:
        super().__init__()
        self._by_value: dict[str, str] = {}
        self._providers = providers
        self._ttl = ttl_s
        self._next = 0.0
        self._lock = threading.Lock()
        self._warned: set[str] = set()
        self._loaded = False  # une première lecture COMPLÈTE a eu lieu : avant elle, un tour attend (rien n'est connu = rien n'est masqué)
        self._last_counts: tuple[int, int] | None = None
        self._stamps: dict[int, Any] = {}  # fournisseur (par rang) → dernier tampon vu (coffre FICHIER : mtime et taille)

    def __repr__(self) -> str:  # jamais les valeurs
        return f"VaultKnownSecrets({len(self._by_value)} valeurs)"

    def add(self, name: str, value: str) -> None:
        if value and len(value) >= MIN_REDACT_LEN:
            self._by_value[value] = name

    def merge(self, other: KnownSecrets) -> VaultKnownSecrets:
        for name, value in other.items_by_length_desc():
            self.add(name, value)
        return self

    def note(self, scope: str, name: str, value: str) -> None:
        self.add(SYSTEM_HANDLE_PREFIX + name if scope == "system" else name, value)

    def refresh(self, force: bool = False) -> None:
        """Relit le coffre. `force`, première lecture ET échéance (`ttl_s`) : SYNCHRONE. Un tour ne part jamais avec un ensemble périmé :
        une valeur ajoutée par un AUTRE processus (commande `secret set`, script) à un coffre sans tampon (OpenBao) serait sinon envoyée
        en clair au modèle au premier tour qui suit une période de calme (le cache ancien servi, la relecture n'arrivant qu'après).
        Coût : une relecture par fenêtre de `ttl_s`, dans le tour qui franchit l'échéance (OpenBao se lit entrée par entrée : 0,5 à
        0,7 s pour ~500 valeurs, mesuré 23.12.2026) ; entre deux échéances, un `stat` par coffre fichier. On ajoute, on n'oublie jamais
        une valeur vue."""
        if force or not self._loaded:
            self._reload(force)
            return
        self._reread_changed_files()  # un `stat` par coffre fichier : une écriture d'un AUTRE processus est vue au tour suivant
        if time.monotonic() < self._next:
            return
        self._reload(False)  # sous verrou : un second tour attend la relecture en cours au lieu de servir l'ancien ensemble

    def _reread_changed_files(self) -> None:
        """Coffre FICHIER : si son tampon (mtime, taille) a changé depuis la dernière lecture, il est relu TOUT DE SUITE et seul (1,7 ms pour
        600 valeurs, mesuré : une lecture, pas des appels réseau) ; sinon rien d'autre qu'un `stat`. Le tampon est pris AVANT la lecture
        (une écriture concurrente est revue au tour suivant). OpenBao n'a pas de tampon : relecture de fond à l'échéance."""
        for i, p in enumerate(self._providers):
            stamp_of = getattr(p, "stamp", None)
            if not callable(stamp_of):
                continue
            try:
                stamp = stamp_of()
                if stamp == self._stamps.get(i):
                    continue
                with self._lock:
                    self._stamps[i] = stamp
                    self._read_provider(p)
                    self._log_counts()
            except Exception:  # noqa: BLE001 — un coffre illisible ne casse pas le tour : l'échéance réessaie
                logger.warning("relecture du coffre fichier en échec", exc_info=True)

    def _reload(self, force: bool) -> None:
        with self._lock:
            if self._loaded and not force and time.monotonic() < self._next:
                return
            try:
                self._read_all()
            except VaultNotFresh:
                self._next = 0.0  # le tour suivant réessaie : jamais d'échéance neuve sur un échec
                raise
            except Exception as e:  # noqa: BLE001 — toute autre panne de lecture : même règle, le tour s'arrête
                self._next = 0.0
                raise VaultNotFresh(type(e).__name__) from None
            self._next = time.monotonic() + self._ttl  # APRÈS la lecture : un second tour qui arrive pendant elle attend le verrou (il ne passe pas sur l'ancien ensemble)
            self._loaded = True

    def _read_all(self) -> None:
        for i, p in enumerate(self._providers):
            stamp_of = getattr(p, "stamp", None)
            if callable(stamp_of):
                try:
                    self._stamps[i] = stamp_of()  # avant la lecture
                except Exception:  # noqa: BLE001
                    pass
            self._read_provider(p)
        self._log_counts()

    def _read_provider(self, p: Any) -> None:
        try:
            pairs = p.values() if hasattr(p, "values") else \
                [(i.name, v) for i in p.list() if (v := p.get(i.name)) is not None]
        except SecretsError as e:
            if not callable(getattr(p, "stamp", None)) and getattr(p, "kind", "") == "openbao":
                raise VaultNotFresh(e.code) from None  # coffre distant muet, scellé ou refusé : on ne sert pas l'ancien ensemble
            if e.code not in self._warned:  # coffre scellé, clé absente : un avis, puis silence
                self._warned.add(e.code)
                logger.warning("caviardage du coffre (%s) : %s", p.scope, e)
            return
        for name, value in pairs:
            self.note(p.scope, name, value)

    def _log_counts(self) -> None:
        """`caviardage : valeurs=N motifs=M` : NOMBRES seulement (valeurs retenues après dédoublonnage et filtre de longueur ; motifs « espacés »
        en cache, remplis au fil des passages), au démarrage puis seulement quand l'un des deux change. Situe le coffre par rapport au seuil."""
        counts = (len(self._by_value), len(self._spaced))
        if counts != self._last_counts:
            self._last_counts = counts
            logger.info("caviardage : valeurs=%d motifs=%d", *counts)

    def names(self) -> list[str]:
        self.refresh()
        return sorted(set(self._by_value.values()))

    def items_by_length_desc(self) -> list[tuple[str, str]]:
        self.refresh()
        return sorted(((n, v) for v, n in list(self._by_value.items())), key=lambda kv: len(kv[1]), reverse=True)


@dataclass
class Vault:
    provider: str
    user: SecretsProvider
    system: SecretsProvider
    session: OpenBaoSession | None = None
    notice: str | None = None
    known: VaultKnownSecrets = field(init=False)

    def __post_init__(self) -> None:
        self.known = VaultKnownSecrets([self.user, self.system])

    @classmethod
    def from_config(cls, cfg: dict[str, Any] | None, state_dir: Path) -> Vault:
        cfg = dict(cfg or {})
        kind = chosen_provider(cfg)
        state_dir = Path(state_dir).expanduser()
        session = session_from_config(cfg.get("openbao") or {}) if kind == "openbao" else None
        notice = None
        # Avis seulement si un OpenBao est vraiment préparé (adresse ET fichier role_id présent) : le compose pose
        # l'adresse et monte le dossier des identifiants même sans le profil `vault` (dossier vide).
        if kind == "file" and _openbao_prepared(cfg.get("openbao") or {}):
            notice = (f"adresse OpenBao présente mais fournisseur « file » : rien n'a basculé "
                      f"({ENV_PROVIDER}=openbao ou local.secrets.provider: openbao pour le choisir)")
        return cls(provider=kind, user=build_provider(kind, "user", cfg, state_dir, session),
                   system=build_provider(kind, "system", cfg, state_dir, session), session=session, notice=notice)

    def startup_report(self) -> None:
        if self.notice:
            logger.warning("[secrets] %s", self.notice)
        if self.session is not None:
            h = self.session.health()
            if not h["reachable"]:
                logger.warning("[secrets] OpenBao injoignable (%s) : routes de secrets en 503", self.session.address)
            elif h["sealed"]:
                logger.warning("[secrets] coffre scellé : routes de secrets en 503 jusqu'au descellement")
        logger.info("[secrets] fournisseur %s", self.provider)

    def resolver(self) -> SecretResolver:
        return SecretResolver(self.user)

    def status(self) -> dict[str, Any]:
        out: dict[str, Any] = {"provider": self.provider}
        if self.notice:
            out["notice"] = self.notice
        if self.session is not None:
            out["sealed"] = self.session.health()["sealed"]
        return out

    # Écritures de la portée `user` par l'API ou la commande : la valeur entre au caviardage tout de suite.
    def set(self, name: str, value: str) -> SecretInfo:
        info = self.user.set(name, value)
        self.known.note("user", name, value)
        return info

    def delete(self, name: str) -> bool:
        return self.user.delete(name)

    def list(self) -> list[SecretInfo]:
        return self.user.list()


__all__ = ["ENV_PROVIDER", "PROVIDERS", "Vault", "VaultKnownSecrets", "build_provider", "chosen_provider"]
