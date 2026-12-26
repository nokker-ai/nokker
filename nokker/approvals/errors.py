"""Exceptions du port `Approvals` (docs/APPROVALS.md §4) — levées par `decide()` quand la preuve, le
nonce, l'expiration ou l'expéditeur ne tiennent pas. Jamais de retour « approuvé » dégradé en silence :
toute défaillance de preuve est une exception, à charge de l'appelant (route API) de la traduire en
réponse HTTP (4xx)."""
from __future__ import annotations


class ApprovalError(Exception):
    """Base commune — ne pas lever directement."""


class ApprovalNotFound(ApprovalError):
    pass


class ApprovalNotPending(ApprovalError):
    """L'approbation n'est plus `pending` (déjà décidée, ou déjà exécutée/en échec)."""


class ApprovalExpired(ApprovalError):
    pass


class NotLocalApproval(ApprovalError):
    """Carte qui ne se signe PAS avec une passkey locale (Lokkal) : seule une carte `payments:to_pay` dont le mandat est
    own_card le peut (docs/PAY-AGENT.md §11) ; toute autre carte forte se signe chez nokker.ai."""


class ProofInvalid(ApprovalError):
    """Signature, TOTP, nonce ou `initData` Telegram invalide — ou niveau de preuve insuffisant
    (ex. TOTP présenté pour une approbation `strong`)."""


class StrongDeviceRequired(ProofInvalid):
    """Preuve trop faible pour cette carte (403, code `strong_device_required`) : appareil de simple connexion (code
    e-mail, Google), qui ne décide jamais ; ou clé logicielle sur une carte « strong » (Mini App avec biométrie,
    passkey avec vérification, ou app native attestée requises)."""


class RecoveryRefused(ProofInvalid):
    """Récupération différée refusée (409) : `code` ∈ strong_device_exists, recovery_open, recovery_limit, device_not_pending,
    wrong_account, not_found (docs/APPROVALS.md §3.1ter, chemin B)."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code


class DeviceError(Exception):
    pass


class DeviceNotFound(DeviceError):
    pass


class DeviceNotApproved(DeviceError):
    def __init__(self, message: str, status: str | None = None) -> None:
        super().__init__(message)
        self.status = status  # pending (enrôlé, à confirmer), revoked… : le client dit quoi faire


class SessionError(Exception):
    pass


__all__ = [
    "ApprovalError", "ApprovalExpired", "ApprovalNotFound", "ApprovalNotPending", "DeviceError", "DeviceNotApproved",
    "DeviceNotFound", "ProofInvalid", "RecoveryRefused", "SessionError", "StrongDeviceRequired",
]
