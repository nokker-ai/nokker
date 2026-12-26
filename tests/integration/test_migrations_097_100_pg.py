"""Migrations 097 à 100 sur un vrai Postgres (dette de la porte PG du 06.12) : le schéma attendu, les contraintes qui protègent, la RLS
(ou son absence VOULUE), le rejeu. Ignoré sans `NOKKER_TEST_PG_DSN` ; à rejouer à chaque déploiement par `pg-gate.sh`.

097 invitation (mail_*) · 098 appareils (device_events, device_recoveries : hors RLS comme `devices`) · 099 passerelle (renames,
unicité de l'hôte) · 100 papiers partagés au foyer (audience, household_id, lecture par locataire d'auteur)."""
from __future__ import annotations

import time

import psycopg
import pytest

from tests.integration.test_rls import A, B, _dummy_row, pg, requires_pg  # noqa: F401  (pg : fixture)

pytestmark = pytest.mark.integration


def _cols(dsn: str, table: str) -> dict[str, tuple[str, str, str | None]]:
    with psycopg.connect(dsn) as conn:
        rows = conn.execute("SELECT column_name, data_type, is_nullable, column_default FROM information_schema.columns "
                            "WHERE table_schema = current_schema() AND table_name = %s", (table,)).fetchall()
    return {r[0]: (r[1], r[2], r[3]) for r in rows}


def _indexdef(dsn: str, name: str) -> str | None:
    with psycopg.connect(dsn) as conn:
        r = conn.execute("SELECT indexdef FROM pg_indexes WHERE indexname = %s", (name,)).fetchone()
    return r[0] if r else None


# ── 097 : mail d'invitation ──

@requires_pg
def test_097_invite_mail_columns_have_their_defaults(pg):  # noqa: F811
    cols = _cols(pg["owner"], "team_invites")
    assert cols["mail_state"][1] == "NO" and "''" in (cols["mail_state"][2] or "")
    assert cols["mail_error"][1] == "NO" and "''" in (cols["mail_error"][2] or "")
    assert cols["mail_count"][1] == "NO" and (cols["mail_count"][2] or "").startswith("0")
    assert cols["mail_at"][1] == "YES" and cols["mail_at"][0] == "double precision"


@requires_pg
def test_097_a_new_invite_starts_without_any_mail_attempt(pg):  # noqa: F811
    with psycopg.connect(pg["su"], autocommit=True) as conn:
        cols, vals = _dummy_row(conn, "team_invites")
        row = dict(zip(cols, vals, strict=True))
        row["tenant_id"] = A
        names = ", ".join(f'"{c}"' for c in row)
        conn.execute(f"INSERT INTO team_invites ({names}) VALUES ({', '.join(['%s'] * len(row))})", list(row.values()))
        got = conn.execute("SELECT mail_state, mail_count, mail_error, mail_at FROM team_invites WHERE tenant_id = %s", (A,)).fetchone()
    assert got == ("", 0, "", None)


# ── 098 : appareils (hors RLS voulue) ──

@requires_pg
def test_098_device_tables_are_outside_rls_by_design_and_usable_by_the_app_role(pg):  # noqa: F811
    with psycopg.connect(pg["su"]) as conn:
        for t in ("device_events", "device_recoveries"):
            assert conn.execute("SELECT relrowsecurity FROM pg_class WHERE relname = %s", (t,)).fetchone() == (False,), t
    now = time.time()
    with psycopg.connect(pg["app"], autocommit=True) as conn:  # le pod applicatif lit et écrit sans locataire (comme `devices`)
        conn.execute('INSERT INTO device_recoveries (id, device_id, "user", created_at, effective_at, state, ip, cancel_sha256) '
                     "VALUES ('rec_t1', 'dev_t1', 'us_t1', %s, %s, 'pending', '203.0.113.9', 'abc')", (now, now + 86400))
        conn.execute('INSERT INTO device_events ("user", device_id, event, ip, detail, at) VALUES '
                     "('us_t1', 'dev_t1', 'recovery_requested', '203.0.113.9', '', %s)", (now,))
        assert conn.execute("SELECT state FROM device_recoveries WHERE id = 'rec_t1'").fetchone() == ("pending",)
        assert conn.execute('SELECT count(*) FROM device_events WHERE "user" = %s', ("us_t1",)).fetchone() == (1,)
        # isolé par `user` côté requête : un autre compte ne voit pas les lignes de us_t1
        assert conn.execute('SELECT count(*) FROM device_recoveries WHERE "user" = %s', ("us_other",)).fetchone() == (0,)


@requires_pg
def test_098_the_pg_store_round_trips_a_recovery_and_lists_only_that_account(pg):  # noqa: F811
    from nokker.approvals.pg import PgApprovals

    store = PgApprovals(dsn=pg["app"])
    now = time.time()
    rec = {"id": "rec_t2", "device_id": "dev_t2", "user": "us_t2", "created_at": now, "effective_at": now + 86400,
           "state": "pending", "ip": "203.0.113.7", "cancel_sha256": "def"}
    store._store_recovery(rec)
    assert store._load_recovery("rec_t2")["state"] == "pending"
    assert [r["id"] for r in store._recoveries_of("us_t2")] == ["rec_t2"] and store._recoveries_of("us_nobody") == []
    # `_recoveries_due` est GLOBAL par conception (le balayeur applique toutes les récupérations échues, tous comptes) : on filtre sur le nôtre
    mine = lambda rows: [r["id"] for r in rows if r["user"] == "us_t2"]  # noqa: E731
    assert mine(store._recoveries_due(now)) == [] and mine(store._recoveries_due(now + 90000)) == ["rec_t2"]
    assert all(r["user"] != "us_t2" for r in store._recoveries_of("us_t1"))  # l'isolation tient : us_t1 ne voit jamais rec_t2
    rec["state"] = "cancelled"
    store._store_recovery(rec)  # ON CONFLICT : l'état change, rien d'autre
    assert store._load_recovery("rec_t2")["state"] == "cancelled" and mine(store._recoveries_due(now + 90000)) == []


# ── 099 : nom de passerelle ──

def _machine(su: str, tenant: str, host: str, revoked: float | None = None) -> None:
    with psycopg.connect(su, autocommit=True) as conn:
        cols, vals = _dummy_row(conn, "lokkal_machines")
        row = dict(zip(cols, vals, strict=True))
        row.update(tenant_id=tenant, host=host, revoked_at=revoked)
        names = ", ".join(f'"{c}"' for c in row)
        conn.execute(f"INSERT INTO lokkal_machines ({names}) VALUES ({', '.join(['%s'] * len(row))})", list(row.values()))


@requires_pg
def test_099_renames_defaults_to_an_empty_journal(pg):  # noqa: F811
    cols = _cols(pg["owner"], "lokkal_machines")
    assert cols["renames"][0] == "jsonb" and cols["renames"][1] == "NO"
    _machine(pg["su"], A, "marc7k2q.nokker.app")
    with psycopg.connect(pg["su"]) as conn:
        assert conn.execute("SELECT renames FROM lokkal_machines WHERE host = 'marc7k2q.nokker.app'").fetchone() == ([],)


@requires_pg
def test_099_two_live_machines_can_never_share_a_host(pg):  # noqa: F811
    _machine(pg["su"], A, "alice9x3z.nokker.app")
    with pytest.raises(psycopg.errors.UniqueViolation):
        _machine(pg["su"], B, "alice9x3z.nokker.app")  # un renommage concurrent ne prend pas un nom déjà pris, même d'un autre locataire


@requires_pg
def test_099_the_live_host_index_exists_and_is_partial_on_revoked_at(pg):  # noqa: F811
    d = _indexdef(pg["owner"], "lokkal_machines_host_live")
    assert d is not None and "UNIQUE" in d.upper() and "revoked_at IS NULL" in d


@requires_pg
def test_099_a_revoked_machine_keeps_its_host_reserved_today(pg):  # noqa: F811
    """CONSTAT (à relire par dev) : `014` déclare `host text NOT NULL UNIQUE` (contrainte pleine) et 099 n'y touche pas : l'hôte d'une
    machine RÉVOQUÉE reste donc réservé pour toujours, l'index partiel de 099 est redondant. Ce test fige le comportement RÉEL ; si l'on
    veut qu'un nom libéré par une révocation soit réutilisable, il faut supprimer la contrainte pleine (nouvelle migration) puis inverser."""
    _machine(pg["su"], A, "ancien5m1d.nokker.app", revoked=time.time())
    with pytest.raises(psycopg.errors.UniqueViolation):
        _machine(pg["su"], B, "ancien5m1d.nokker.app")


# ── 100 : papiers partagés au foyer ──

@requires_pg
def test_100_paper_audience_defaults_to_private_and_the_partial_index_exists(pg):  # noqa: F811
    cols = _cols(pg["owner"], "paper_documents")
    assert cols["audience"][1] == "NO" and "private" in (cols["audience"][2] or "")
    assert cols["household_id"][1] == "YES"
    d = _indexdef(pg["owner"], "paper_documents_household_idx")
    assert d is not None and "household" in d and "tenant_id" in d


@requires_pg
def test_100_a_shared_paper_is_read_under_its_authors_rls_never_across_tenants(pg):  # noqa: F811
    """Un papier partagé reste dans le locataire de son auteur : le magasin sous la RLS de B ne le voit pas ; le service le lit
    locataire par locataire (`household_documents`), la sortie du foyer et le retrait du partage le rendent illisible."""
    from nokker.household.paper.pdftext import make_pdf
    from nokker.household.paper.service import Paper
    from nokker.household.paper.store import PgPaperStore
    from nokker.tenancy.context import tenant_scope

    acc = {A: "us_aaaaaaaaaaaa", B: "us_bbbbbbbbbbbb"}
    members = [A, B]

    def hm(account):
        return [(acc[t], f"{t[:4]}@example.ch", t) for t in members] if any(acc[t] == account for t in members) else None

    svc = Paper(store=PgPaperStore(pg["app"]), account_of=acc.get, household_members=hm,
                household_of=lambda account: "hh_maison" if any(acc[t] == account for t in members) else None)
    with tenant_scope(A):
        doc, _ = svc.import_document("lettre.pdf", "application/pdf", make_pdf(["Courrier du foyer", "Alice"]))
        svc.share_household(doc.doc_id)
        assert svc.document(doc.doc_id).audience == "household"
    with tenant_scope(B):
        assert svc.documents() == []  # la RLS de B ne lit jamais la ligne de A
    assert [d.doc_id for d in svc.household_documents(acc[B])] == [doc.doc_id]  # lecture par la salle, locataire d'auteur
    members.remove(B)  # B quitte le foyer : plus rien au tour suivant
    assert svc.household_documents(acc[B]) == []
    members.append(B)
    with tenant_scope(A):
        svc.unshare_household(doc.doc_id)  # retirer le partage : immédiat, sans carte
    assert svc.household_documents(acc[B]) == []


@requires_pg
def test_098_last_session_of_a_device_is_its_latest_session_or_none(pg):  # noqa: F811
    """Plafond des appareils de connexion : l'inactivité se mesure à la dernière session de l'appareil (sessions.created_at)."""
    from nokker.approvals.pg import PgApprovals

    store = PgApprovals(dsn=pg["app"])
    now = time.time()
    with psycopg.connect(pg["app"], autocommit=True) as conn:
        for tok, dev, at in (("t1", "dev_ls1", now - 500), ("t2", "dev_ls1", now - 5), ("t3", "dev_ls2", now - 900)):
            conn.execute('INSERT INTO sessions (token, "user", device_id, created_at, expires_at) VALUES (%s, %s, %s, %s, %s)',
                         (tok, "us_ls", dev, at, at + 43200))
    assert abs(store._last_session_at("dev_ls1") - (now - 5)) < 1 and abs(store._last_session_at("dev_ls2") - (now - 900)) < 1
    assert store._last_session_at("dev_jamais") is None


@requires_pg
def test_101_the_recovery_code_is_stored_per_account_and_purpose_without_touching_the_login_code(pg):  # noqa: F811
    """Prod 06.12 : la clé « recovery:<compte> » allait dans auth_email_codes (clé étrangère vers accounts) : ForeignKeyViolation, le mail de
    récupération ne partait pas. Table dédiée (compte, usage) ; le code de connexion du même compte reste intact."""
    from datetime import UTC, datetime, timedelta

    from nokker.onboarding.emailcode import PgCodes

    with psycopg.connect(pg["su"], autocommit=True) as conn:
        conn.execute("INSERT INTO accounts (id, tenant_id, email) VALUES ('us_rec1', %s, 'r@example.org') ON CONFLICT DO NOTHING", (A,))
    store = PgCodes(pg["app"])
    later = datetime.now(UTC) + timedelta(minutes=10)
    store.put("us_rec1", "sha_login", later)  # connexion
    store.put("recovery:us_rec1", "sha_rec", later)  # récupération : plus de violation
    assert store.attempt("recovery:us_rec1")[0] == "sha_rec" and store.attempt("us_rec1")[0] == "sha_login"
    store.burn("recovery:us_rec1")
    assert store.attempt("recovery:us_rec1") is None and store.attempt("us_rec1") is not None  # brûler l'un ne brûle pas l'autre


@requires_pg
def test_102_offered_files_are_isolated_by_tenant_expire_and_are_covered_by_the_account_erase(pg):  # noqa: F811
    """docs/FILE-OFFER.md §2 : table sous RLS forcée, tenant_id par défaut, effacée avec le compte (colonne tenant_id, découverte par information_schema)."""
    from nokker.files.service import FileError, Files, PgFileStore
    from nokker.tenancy.context import tenant_scope

    svc = Files(store=PgFileStore(pg["app"]))
    with tenant_scope(A):
        row = svc.offer("us_aaaaaaaaaaaa", "th_1", "poeme.md", "md", "# Poème\n")
        assert svc.get("us_aaaaaaaaaaaa", row.id)[1] == "# Poème\n".encode()
    with tenant_scope(B):  # un autre locataire : la ligne n'existe pas (RLS), même en connaissant l'identifiant
        with pytest.raises(FileError) as e:
            svc.get("us_aaaaaaaaaaaa", row.id)
        assert e.value.status == 404 and svc.listing("us_aaaaaaaaaaaa") == []
    with psycopg.connect(pg["su"]) as conn:
        flags = conn.execute("SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = 'nokker_offered_files'").fetchone()
        cols = {r[0] for r in conn.execute("SELECT column_name FROM information_schema.columns WHERE table_name = 'nokker_offered_files'")}
    assert flags == (True, True) and "tenant_id" in cols  # l'effacement du compte la couvre par tenant_id
    from nokker.admin import erase as erase_mod

    with psycopg.connect(pg["su"]) as conn:
        assert "tenant_id" in erase_mod._columns(conn)["nokker_offered_files"]
    with tenant_scope(A):
        svc.clock = lambda: time.time() + 31 * 86400
        assert svc.sweep() == 1  # échue à 30 jours : supprimée
