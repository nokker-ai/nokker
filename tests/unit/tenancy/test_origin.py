"""Origine d'un tour : dérivée du justificatif, jamais d'un en-tête ; part réservée aux personnes ; nature d'appareil posée à l'approbation."""
from __future__ import annotations

from datetime import UTC, datetime

import pytest

from nokker.approvals.memory import InMemoryApprovals
from nokker.tenancy import origin as og
from nokker.tenancy.context import tenant_scope
from nokker.tenancy.limits import MemoryUsage, TenantLimits

T = "tn_aaaaaaaaaaaa"


def rig(share=None, cap=10):
    now = [datetime(2026, 10, 28, 9, 0, tzinfo=UTC)]
    return TenantLimits(counter=MemoryUsage(), clock=lambda: now[0], turns_per_day=100, turns_per_week=1000,
                        hard_turns_per_day=cap, non_person_share=share)


def test_norm_and_harden_only_go_stricter():
    assert og.norm("headless") == "headless" and og.norm("n'importe quoi") == "person" and og.norm(None) == "person"
    assert og.harden("person", "headless") == "headless" and og.harden("headless", "person") == "headless"
    assert og.harden("background", "headless") == "background" and og.harden("person", "") == "person"


def test_channel_and_control_decide_background():
    assert og.from_channel("forge") == "background" and og.from_channel("api", "goal_continue") == "background"
    assert og.from_channel("web") is None and og.from_channel("api") is None


def test_local_token_is_a_person_only_from_an_interactive_surface():
    assert og.for_local_token("cli") == og.for_local_token("vscode") == "person"
    assert og.for_local_token(None) == "headless" and og.for_local_token("curl") == "headless"


def test_the_share_refuses_non_person_turns_first_and_never_a_person():
    limits = rig(share=0.5, cap=10)
    with tenant_scope(T):
        results = [limits.check_turn("us_a", origin="headless") for _ in range(7)]
        assert [r is None for r in results] == [True] * 5 + [False] * 2
        assert results[5].rule == "limits:non_person_share" and limits.resets_at(results[5]) is not None
        persons = [limits.check_turn("us_a") for _ in range(5)]  # 5 tours non-personne déjà pris sur 10 : 5 restent
        assert all(p is None for p in persons)
        assert limits.check_turn("us_a").rule == "limits:hard_turns_per_day"  # la garde de coût du compte coupe tout le monde


def test_a_refused_non_person_turn_does_not_consume_the_account_day():
    limits = rig(share=0.2, cap=10)  # 2 tours non-personne
    with tenant_scope(T):
        for _ in range(5):
            limits.check_turn("us_a", origin="background")
        assert all(limits.check_turn("us_a") is None for _ in range(8))  # 10 - 2 pris = 8 pour la personne


def test_without_a_share_non_person_turns_are_counted_but_never_refused():
    limits = rig(share=None, cap=100)
    with tenant_scope(T):
        assert all(limits.check_turn("us_a", origin="headless") is None for _ in range(30))
        day = limits._keys()[0][0].date()
        assert limits.counter.read(T, "us_a#np", day, "turns") == 30


@pytest.mark.parametrize("bad", [0, -1, 1.5])
def test_share_outside_the_open_unit_interval_is_refused_at_startup(bad):
    with pytest.raises(ValueError, match="non_person_share"):
        TenantLimits.from_config({"non_person_share": bad})


def test_device_kind_is_set_at_approval_defaults_to_person_and_rejects_unknown():
    ap = InMemoryApprovals()
    a = ap.enroll_device("alice", "banc", "spki-a")
    b = ap.enroll_device("alice", "iphone", "spki-b")
    ap.confirm_device_cli(a.code, "headless")
    ap.confirm_device_cli(b.code)
    assert ap.device_kind(a.id) == "headless" and ap.device_kind(b.id) == "person" and ap.device_kind("inconnu") == "person"
    c = ap.enroll_device("alice", "autre", "spki-c")
    with pytest.raises(ValueError, match="nature d'appareil"):
        ap.confirm_device_cli(c.code, "root")


def _handler(api_keys, approvals, key_origin=None, local_api=None):
    from types import SimpleNamespace

    from nokker.api.server import make_handler

    kernel = SimpleNamespace(api_key_origin=key_origin or {})
    cls = make_handler(kernel, api_keys, approvals=approvals, local_api=local_api, open_api=False)

    def at(headers):
        h = cls.__new__(cls)
        h.headers = headers
        return h._turn_origin()

    return at


def test_origin_comes_from_the_credential_never_from_a_header():
    from types import SimpleNamespace

    ap = InMemoryApprovals()
    bench, phone = ap.enroll_device("alice", "banc", "spki-a"), ap.enroll_device("alice", "iphone", "spki-b")
    ap.confirm_device_cli(bench.code, "headless")
    ap.confirm_device_cli(phone.code)
    ap.verify_session = lambda t: {"tok-bench": SimpleNamespace(user="alice", device_id=bench.id),  # type: ignore[method-assign]
                                   "tok-phone": SimpleNamespace(user="alice", device_id=phone.id)}.get(t)
    at = _handler({"cle-banc": "banc", "cle-moi": "moi"}, ap, key_origin={"moi": "person"})
    lie = {"X-Nokker-Surface": "cli", "X-Nokker-Origin": "person"}  # l'en-tête déclaré ne change rien
    assert at({"Authorization": "Bearer tok-bench", **lie}) == "headless"
    assert at({"Authorization": "Bearer tok-phone"}) == "person"
    assert at({"Authorization": "Bearer cle-banc", **lie}) == "headless"  # clé statique non étiquetée
    assert at({"Authorization": "Bearer cle-moi"}) == "person"  # étiquetée par la config
    assert at({"Authorization": "Bearer inconnu"}) == "person" and at({}) == "person"  # jamais une personne limitée par méprise


def test_migrations_are_additive_and_replayable_by_reading():
    """Pas de Postgres ici : garde STATIQUE (le rejeu réel est à jouer sur une base, banc d'intégration)."""
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[3] / "nokker"
    m108 = (root / "store/migrations/108_usage_distinct.sql").read_text(encoding="utf-8")
    no_comments = re.sub(r"--[^\n]*", "", m108)
    grants = re.findall(r"DO \$\$.*?\$\$;", no_comments, flags=re.S)  # droits restreints : GRANT/REVOKE seulement, rien d'autre
    assert len(grants) == 1 and not re.search(r"\b(DROP|DELETE FROM|UPDATE|TRUNCATE|ALTER)\b", grants[0], re.I)
    assert "REVOKE ALL ON usage_distinct, usage_salt FROM nokker_app" in grants[0] and "GRANT SELECT ON usage_salt" in grants[0]
    assert "GRANT SELECT, INSERT, DELETE ON usage_distinct" in grants[0]  # jamais UPDATE
    stmts = [x.strip() for x in re.sub(r"DO \$\$.*?\$\$;", "", no_comments, flags=re.S).split(";")]
    assert all(s.startswith("CREATE TABLE IF NOT EXISTS") or (s.startswith("INSERT INTO usage_salt") and s.endswith("ON CONFLICT (id) DO NOTHING"))
               for s in stmts if s) and not re.search(r"\b(DROP|DELETE|UPDATE|TRUNCATE)\b", re.sub(r"DO \$\$.*?\$\$;", "", no_comments, flags=re.S), re.I)
    assert "ADD COLUMN IF NOT EXISTS kind TEXT NOT NULL DEFAULT 'person'" in (root / "approvals/migrations/0001_approvals.sql").read_text(encoding="utf-8")


def test_the_origin_classes_are_ordered_and_the_fallback_is_the_most_restrictive_non_person_class():
    from nokker.tenancy import origin

    assert origin.ORIGINS == ("person", "headless", "background")
    assert origin.harden("person", "headless") == "headless" and origin.harden("headless", "background") == "background"
    # `headless` et `background` sont comptés dans la MÊME part réservée (limits : tout ce qui n'est pas `person`) : à quota égal, `headless`
    # est le repli neutre (celui d'une clé sans étiquette) ; `person` serait la classe la plus généreuse, donc jamais un repli.
    assert origin.PERSON != origin.HEADLESS


def test_a_device_kind_failure_never_cuts_a_turn_and_falls_back_to_headless_with_one_warning_per_cause(caplog):
    """Appareil supprimé, base indisponible : une question de quota ne coupe pas le tour ; repli sur `headless`, la classe RESTRICTIVE (un échec
    n'est jamais une porte de contournement de la part réservée) ; un seul WARNING par cause et par processus."""
    import logging
    from types import SimpleNamespace

    from nokker.api import server as server_mod

    ap = InMemoryApprovals()
    dev = ap.enroll_device("alice", "banc", "spki-a")
    ap.verify_session = lambda t: SimpleNamespace(user="alice", device_id=dev.id) if t == "tok" else None  # type: ignore[method-assign]
    at = _handler({}, ap)

    def boom(_device_id):
        raise ConnectionError("base indisponible")

    ap.device_kind = boom  # type: ignore[method-assign]
    server_mod._origin_warned.discard("ConnectionError")
    caplog.set_level(logging.WARNING, logger="nokker.api.server")
    assert at({"Authorization": "Bearer tok"}) == "headless" and at({"Authorization": "Bearer tok"}) == "headless"
    assert sum("nature de l'appareil illisible (ConnectionError)" in r.getMessage() for r in caplog.records) == 1  # une fois
    ap.verify_session = lambda t: SimpleNamespace(user="alice") if t == "tok" else None  # type: ignore[method-assign]  # sans device_id
    ap.device_kind = InMemoryApprovals().device_kind  # type: ignore[method-assign]
    assert at({"Authorization": "Bearer tok"}) == "headless"  # attribut absent : repli restrictif, le tour répond (pas de plantage)
    ap2 = InMemoryApprovals()
    assert ap2.device_kind("appareil-inconnu") == "person"  # un appareil inconnu rend le défaut


def test_roles_replay_restricts_the_usage_counter_after_its_global_grant():
    """Étape 4 (roles.sql rejoué APRÈS les migrations) : son GRANT global rendrait UPDATE sur `usage_distinct` et l'écriture sur le sel ;
    le bloc qui les retire vient APRÈS lui, dans les DEUX copies (deploy/postgres et chart helm)."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[3]
    texts = [(root / "deploy/postgres/roles.sql").read_text(encoding="utf-8"),
             (root / "deploy/helm/nokker/files/roles.sql").read_text(encoding="utf-8")]
    assert texts[0] == texts[1]
    sql = texts[0]
    glob = sql.index("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO nokker_app")
    revoke = sql.index("REVOKE ALL ON usage_distinct FROM nokker_app")
    assert glob < revoke
    assert "GRANT SELECT, INSERT, DELETE ON usage_distinct TO nokker_app" in sql[revoke:]
    assert "REVOKE ALL ON usage_salt FROM nokker_app" in sql[revoke:] and "GRANT SELECT ON usage_salt TO nokker_app" in sql[revoke:]
