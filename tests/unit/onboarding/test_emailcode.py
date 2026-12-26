"""Connexion par code e-mail (nokker/onboarding/emailcode.py) — scope §16 : réponse identique compte connu ou non,
10 minutes, usage unique, 5 essais puis code brûlé, limites, appareil de simple connexion."""
from datetime import UTC, datetime, timedelta

import pytest

from nokker.approvals.memory import InMemoryApprovals
from nokker.onboarding import emailcode as ec
from nokker.onboarding.emailcode import CodeError, EmailCodes, MemoryCodes
from nokker.onboarding.front import MemoryFront
from nokker.tenancy.store import MemoryTenancy
from tests.unit.approvals.conftest import gen_keypair


class Clock:
    def __init__(self):
        self.t = datetime(2026, 10, 22, 9, 0, tzinfo=UTC)

    def __call__(self):
        return self.t


@pytest.fixture
def rig():
    tenancy, front, clock = MemoryTenancy(), MemoryFront(), Clock()
    acc = tenancy.create_account("camille@example.org")
    codes = EmailCodes(front=front, tenancy=tenancy, approvals=InMemoryApprovals(), store=MemoryCodes(), now=clock,
                       dispatch=lambda fn: fn())
    codes.approvals.user_tenant = lambda u: acc.tenant_id if u == acc.account_id else None
    return codes, front, clock, acc


def spki():
    return gen_keypair()[1]


def test_start_answers_the_same_whether_the_account_exists_or_not(rig):
    codes, front, _, _ = rig
    assert codes.start("Camille@Example.org ", "fr", "1.1.1.1") == codes.start("inconnu@example.org", "fr", "1.1.1.2")
    assert [(e, len(c), lang) for e, c, lang in front.codes] == [("camille@example.org", 6, "fr")]


def test_verify_creates_a_login_only_device_once(rig):
    codes, front, _, acc = rig
    codes.start("camille@example.org", "en", "ip")
    code = front.codes[-1][1]
    out = codes.verify("camille@example.org", code, "portable", spki(), "ip")
    assert out["user"] == acc.account_id
    dev = codes.approvals.get_device(out["device_id"])
    assert dev.status == "approved" and dev.approved_via == "email-code"
    assert codes.tenancy.account_for_identity("device", dev.id).account_id == acc.account_id
    with pytest.raises(CodeError, match="invalid_code"):  # usage unique
        codes.verify("camille@example.org", code, "autre", spki(), "ip")


def test_every_failure_is_the_same_invalid_code(rig):
    codes, front, clock, _ = rig
    codes.start("camille@example.org", "fr", "ip")
    code = front.codes[-1][1]
    wrong = "000000" if code != "000000" else "111111"
    for email, c in (("inconnu@example.org", code), ("camille@example.org", wrong)):
        with pytest.raises(CodeError) as e:
            codes.verify(email, c, "x", spki(), "ip")
        assert (e.value.code, e.value.status) == ("invalid_code", 401)
    clock.t += ec.TTL + timedelta(seconds=1)
    with pytest.raises(CodeError, match="invalid_code"):  # expiré, même avec le bon code
        codes.verify("camille@example.org", code, "x", spki(), "ip")


def test_five_wrong_attempts_burn_the_code(rig):
    codes, front, _, _ = rig
    codes.start("camille@example.org", "fr", "ip")
    code = front.codes[-1][1]
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(ec.MAX_ATTEMPTS):
        with pytest.raises(CodeError):
            codes.verify("camille@example.org", wrong, "x", spki(), "ip")
    with pytest.raises(CodeError, match="invalid_code"):  # le bon code ne sert plus
        codes.verify("camille@example.org", code, "x", spki(), "ip")


def test_a_new_code_replaces_the_previous_one(rig):
    codes, front, _, _ = rig
    codes.start("camille@example.org", "fr", "ip")
    first = front.codes[-1][1]
    codes.start("camille@example.org", "fr", "ip")
    second = front.codes[-1][1]
    if first != second:
        with pytest.raises(CodeError):
            codes.verify("camille@example.org", first, "x", spki(), "ip")
    assert codes.verify("camille@example.org", second, "x", spki(), "ip")["device_id"]


def test_bad_key_is_refused_before_spending_an_attempt(rig):
    codes, front, _, _ = rig
    codes.start("camille@example.org", "fr", "ip")
    with pytest.raises(CodeError, match="invalid_key"):
        codes.verify("camille@example.org", front.codes[-1][1], "x", "pas-une-cle", "ip")
    assert codes.verify("camille@example.org", front.codes[-1][1], "x", spki(), "ip")


def test_rate_limits_are_identical_for_known_and_unknown_addresses(rig):
    codes, _, _, _ = rig
    for email in ("camille@example.org", "inconnu@example.org"):
        for i in range(ec.START_PER_EMAIL):
            codes.start(email, "fr", f"ip-{email}-{i}")
        with pytest.raises(CodeError) as e:
            codes.start(email, "fr", "ip-autre")
        assert (e.value.code, e.value.status) == ("rate", 429)


def test_suspended_account_gets_no_code(rig):
    codes, front, _, acc = rig
    import dataclasses

    suspended = dataclasses.replace(acc, status="suspended")
    codes.tenancy.account_by_email = lambda email: suspended
    assert codes.start("camille@example.org", "fr", "ip") == {"sent": True}
    assert front.codes == []


def test_a_failed_mail_never_leaks_to_the_caller(rig):
    codes, front, _, _ = rig
    front.fail_send = True
    assert codes.start("camille@example.org", "fr", "ip") == {"sent": True}


# ── Langue du mail du code (05.11.2026) : compte, sinon invitation, sinon langue reçue (le navigateur) ──

def test_mail_follows_the_account_language_not_the_browser(rig):
    codes, front, _, _ = rig
    en = codes.tenancy.create_account("noah@example.org", lang="en")
    assert codes.start("noah@example.org", "fr", "ip1") == {"sent": True}
    assert front.codes[-1][0] == en.email and front.codes[-1][2] == "en"
    assert codes.start("camille@example.org", "en", "ip2") == {"sent": True}  # compte en français, navigateur anglais
    assert front.codes[-1][2] == "fr"


def test_mail_language_falls_back_to_invitation_then_received(rig):
    import dataclasses

    codes, front, _, acc = rig
    asked: list[str] = []
    invites = {"camille@example.org": "en"}
    codes.invitation_lang = lambda email: asked.append(email) or invites.get(email)
    no_lang = dataclasses.replace(acc, lang="")
    real = codes.tenancy.account_by_email
    codes.tenancy.account_by_email = lambda email: no_lang if email == acc.email else real(email)
    codes.start("camille@example.org", "fr", "ip1")
    assert front.codes[-1][2] == "en"  # invitation
    invites.clear()
    codes.start("camille@example.org", "en", "ip2")
    assert front.codes[-1][2] == "en"  # langue reçue
    codes.start("camille@example.org", "xx", "ip3")
    assert front.codes[-1][2] == "fr"  # rien d'utilisable : français
    codes._limits = ec._Limiter()  # 3 envois par adresse : fenêtre neuve pour le dernier cas
    codes.invitation_lang = lambda email: (_ for _ in ()).throw(RuntimeError("front1 en panne"))
    codes.start("camille@example.org", "en", "ip4")
    assert front.codes[-1][2] == "en"  # invitation illisible : langue reçue, l'envoi part quand même


def test_language_lookup_never_reveals_an_account(rig):
    codes, front, _, _ = rig
    asked: list[str] = []
    codes.invitation_lang = lambda email: asked.append(email) or "en"
    n = len(front.codes)
    assert codes.start("inconnu@example.org", "en", "ip1") == {"sent": True}
    assert codes.start("camille@example.org", "en", "ip2") == {"sent": True}  # même corps
    assert len(front.codes) == n + 1 and front.codes[-1][0] == "camille@example.org"
    assert asked == []  # le compte a sa langue : aucune lecture de l'invitation, et rien pour une adresse inconnue


def test_the_same_browser_key_reuses_its_login_device_and_the_list_never_grows(rig):
    """QA 06.12 : chaque connexion par code créait un appareil « web-Linux » de plus (6 pour le compte QA). Même clé = même appareil."""
    codes, front, _, acc = rig
    key = spki()
    ids = []
    for _ in range(3):
        codes.start("camille@example.org", "fr", "ip")
        ids.append(codes.verify("camille@example.org", front.codes[-1][1], "web-Linux", key, "ip")["device_id"])
    assert len(set(ids)) == 1 and len(codes.approvals.list_devices(acc.account_id)) == 1


def test_login_devices_are_capped_oldest_first_and_a_deciding_device_is_never_pruned(rig):
    codes, front, clock, acc = rig
    strong = codes.approvals.enroll_device(acc.account_id, "Téléphone", spki())
    strong.status, strong.approved_via = "approved", "invitation:x"
    codes.approvals._store_device(strong)
    made = []
    for i in range(ec.MAX_LOGIN_DEVICES + 3):
        clock.t += timedelta(minutes=1)
        codes._limits = ec._Limiter()  # les limites d'envoi (fenêtre en temps réel) ne sont pas l'objet de ce test
        codes.start("camille@example.org", "fr", "ip")
        made.append(codes.verify("camille@example.org", front.codes[-1][1], f"web-{i}", spki(), "ip")["device_id"])
    left = {d.id for d in codes.approvals.list_devices(acc.account_id)}
    assert strong.id in left  # l'appareil qui décide reste
    logins = [d for d in codes.approvals.list_devices(acc.account_id) if d.approved_via == "email-code"]
    assert len(logins) <= ec.MAX_LOGIN_DEVICES and made[-1] in left


def test_the_cap_removes_the_most_inactive_login_devices_first_never_one_that_still_opens_sessions(rig):
    """Dev 06.12 : la sonde de qa (appareil email-code créé tôt, mais qui ouvre des sessions chaque jour) partait avec le plafond. Le plafond retire
    d'abord l'appareil dont la DERNIÈRE SESSION est la plus ancienne, pas le plus ancien créé."""
    from nokker.approvals.types import Session

    codes, front, clock, acc = rig
    clock.t += timedelta(minutes=1)
    codes.start("camille@example.org", "fr", "ip")
    probe = codes.verify("camille@example.org", front.codes[-1][1], "qa-sonde", spki(), "ip")["device_id"]  # le plus ancien créé
    for i in range(ec.MAX_LOGIN_DEVICES - 1):
        clock.t += timedelta(minutes=1)
        codes._limits = ec._Limiter()
        codes.start("camille@example.org", "fr", "ip")
        codes.verify("camille@example.org", front.codes[-1][1], f"web-{i}", spki(), "ip")
    now = codes.approvals.clock()
    codes.approvals._store_session(Session(token="tok_probe", user=acc.account_id, device_id=probe, created_at=now + 1000.0,
                                           expires_at=now + 2000.0))  # la sonde vient d'ouvrir une session
    clock.t += timedelta(minutes=1)
    codes._limits = ec._Limiter()
    codes.start("camille@example.org", "fr", "ip")
    codes.verify("camille@example.org", front.codes[-1][1], "nouveau", spki(), "ip")  # dépasse le plafond : un appareil part
    left = {d.id for d in codes.approvals.list_devices(acc.account_id)}
    assert probe in left and len(left) == ec.MAX_LOGIN_DEVICES


def test_a_failed_recovery_mail_is_a_502_send_failed_and_leaves_no_live_code(rig):
    """Prod 06.12 : POST /v1/devices/recovery/code répondait « sent: true » alors que rien n'était parti (clé étrangère, mail en échec). L'envoi est
    synchrone : un échec est un CodeError send_failed (502) et aucun code vivant ne reste."""
    codes, front, _, acc = rig
    front.fail_send = True
    with pytest.raises(CodeError) as e:
        codes.start_recovery(acc.account_id, "camille@example.org", "fr", "ip")
    assert e.value.code == "send_failed" and e.value.status == 502
    assert codes.check_recovery(acc.account_id, "000000") is False  # rien de stocké
    front.fail_send = False
    codes.start_recovery(acc.account_id, "camille@example.org", "fr", "ip")
    (mail,) = front.device_notices
    assert codes.check_recovery(acc.account_id, mail["code"]) is True
