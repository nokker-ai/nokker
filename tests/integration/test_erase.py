"""Effacement d'un compte et retrait d'un appareil (nokker/admin/erase.py) sur un vrai Postgres, avec le rôle du pod
(`nokker_app`, sous RLS). Ignoré sans `NOKKER_TEST_PG_DSN` (voir test_rls.py, dont on reprend la base jetable).

Prouve : chaque table qui porte `tenant_id`, `account_id` ou `"user"` reçoit une ligne de A et une de B ; à blanc, le
compte rendu compte les lignes de A et rien ne bouge ; validé, il ne reste rien de A et tout de B ; le locataire
interne et une confirmation fausse sont refusés ; le retrait d'un appareil ne touche que lui ; l'index sémantique de
session (`context_corthexis` : notes sous `root_dir` et base CortHeXis) part avec le compte, ou rien ne part."""
from __future__ import annotations

import json
import os
import uuid

import pytest

from tests.integration.test_rls import A, B, pg, requires_pg  # noqa: F401  (pg : fixture)

ACC = {A: "us_aaaaaaaaaaaa", B: "us_bbbbbbbbbbbb"}
CHECKED = {"data_consents": {"scope": "training", "source": "signup"}, "connector_credentials": {"kind": "mail"},
           # partages de connecteurs (068) : nature et niveau contraints ; journal : événement contraint
           "connector_grants": {"kind": "mail", "level": "read"}, "connector_grant_events": {"event": "granted"},
           "oauth_accounts": {"state": "ok"},
           # foyer (039) : une attestation est toujours attestée, pour un profil mineur
           "parental_consents": {"attested": True, "profile": "teen"}, "account_minors": {"profile": "teen"},
           # foyers autorisés aux profils mineurs (043) : l'audit n'accepte que allow | revoke
           "household_minor_grant_audit": {"action": "allow"},
           # modération des pages publiques (040) : une page désignée par son page_id ou son empreinte ; un motif
           "lokkal_public_pages": {"page_id": "pg_0123456789abcdef"},
           "lokkal_page_moderation": {"action": "unpublish", "reason": "signalement"},
           # canaux (048) : un code d'appairage est d'un canal connu
           "channel_pairing": {"channel": "slack"},
           # suggestions de règles d'approbation (047) : une marque est acceptée ou écartée
           "approval_suggestion_marks": {"state": "accepted"},
           # consolidation nocturne (053) : une nuit a un déclencheur et un statut connus, une opération un type connu
           "nokker_consolidation_runs": {"trigger": "manual", "status": "done"},
           "nokker_consolidation_ops": {"kind": "merge"},
           # écrans e-ink (054) : profondeur 1 ou 2 bits
           "ambient_displays": {"depth": 1},
           # écrans du mur (083) : un brouillon
           "wall_screens": {"status": "draft"},
           # salle Maison (057) : un message de membre a un auteur ; audience connue
           "house_room_messages": {"kind": "member", "audience": "all"},
           # papiers du foyer (055) : nature et état contraints
           "paper_exports": {"kind": "ics", "status": "ready"},
           # calendrier familial (061) : état contraint
           "family_calendar_drafts": {"status": "open"},
           # projets du foyer (084) : genre, état et visibilité contraints
           "household_project_drafts": {"kind": "create", "status": "open"},
           "household_projects": {"visibility": "household"}, "household_tasks": {"status": "todo"},
           # déclencheurs de forge (052) : fournisseur connu ; une session de PR ouverte ou fermée
           "forge_hooks": {"provider": "forgejo"}, "forge_pr_sessions": {"status": "open"},
           # pack Emploi (073) : une version retouchée est un CV ou une lettre
           "jobs_docs": {"kind": "cv"},
           # zones de l'app (075) : dernière transition et genre d'événement contraints
           "member_zones": {"state": "inside"}, "zone_events": {"event": "enter"},
           # appareils de l'app (076) : plateforme contrainte
           "member_devices": {"platform": "ios"},
           # nœud téléphone (077) : plateforme et stockage de la clé contraints
           "phone_nodes": {"platform": "ios", "key_storage": "software"},
           "phone_registrations": {"platform": "ios", "key_storage": "software", "state": "pending"},
           # « Ton Nokker » (085, V6) : nom, voix et avatar tirés de catalogues fermés
           "account_persona": {"name": "Ada", "voice_id": "nina", "avatar_id": "nina", "avatar_version": 1}}


def _dummy_row(conn, table: str) -> tuple[list[str], list]:
    """Comme test_rls._dummy_row, pour tous les types des tables rattachées (dates, octets, tableaux…)."""
    import datetime
    import secrets

    from psycopg.types.json import Jsonb

    rows = conn.execute(
        "SELECT column_name, data_type FROM information_schema.columns WHERE table_schema = current_schema() "
        "AND table_name = %s AND is_nullable = 'NO' AND column_default IS NULL ORDER BY ordinal_position",
        (table,)).fetchall()
    vals = {"text": lambda: uuid.uuid4().hex, "character varying": lambda: uuid.uuid4().hex[:12],
            "integer": lambda: secrets.randbelow(10**6), "smallint": lambda: secrets.randbelow(100),
            "bigint": lambda: secrets.randbelow(10**9), "double precision": lambda: 1.0, "real": lambda: 1.0,
            "numeric": lambda: 1, "boolean": lambda: False, "jsonb": lambda: Jsonb({}), "json": lambda: Jsonb({}),
            "uuid": lambda: uuid.uuid4(), "bytea": lambda: secrets.token_bytes(8),
            "date": lambda: datetime.date(2026, 10, 1 + secrets.randbelow(28)),
            "timestamp with time zone": lambda: datetime.datetime.now(datetime.timezone.utc),
            "timestamp without time zone": lambda: datetime.datetime.now(), "ARRAY": lambda: []}
    return [c for c, _ in rows], [vals[t]() for _, t in rows]


def _fks(conn) -> dict[str, list[tuple[str, str, str]]]:
    """table → [(colonne, table parente, colonne parente)] pour les clés étrangères à une colonne."""
    out: dict[str, list[tuple[str, str, str]]] = {}
    for child, col, parent, pcol in conn.execute(
            "SELECT c.conrelid::regclass::text, a.attname, c.confrelid::regclass::text, pa.attname FROM pg_constraint c "
            "JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1] "
            "JOIN pg_attribute pa ON pa.attrelid = c.confrelid AND pa.attnum = c.confkey[1] "
            "WHERE c.contype = 'f' AND array_length(c.conkey, 1) = 1").fetchall():
        out.setdefault(child.strip('"'), []).append((col, parent.strip('"'), pcol))
    return out


def _seed(su: str, tenants: tuple[str, ...] = (A, B)) -> list[str]:
    """Une ligne par locataire (`tenants`, A et B par défaut) dans chaque table rattachée, clés étrangères résolues ; rend les tables semées."""
    import psycopg

    from nokker.admin.erase import _children_first, _columns

    with psycopg.connect(su, autocommit=True) as conn:
        cols = _columns(conn)
        scoped = [t for t, cs in cols.items() if cs & {"tenant_id", "account_id", "user"} and t not in ("tenants",)]
        fks = _fks(conn)
        order = list(reversed(_children_first(conn, scoped)))  # parents d'abord
        if "accounts" in order:
            order.remove("accounts")
            order.insert(0, "accounts")
        seeded: dict[tuple[str, str], dict[str, object]] = {}
        for tenant in tenants:
            for t in order:
                names, vals = _dummy_row(conn, t)
                row = dict(zip(names, vals))
                for col, parent, pcol in fks.get(t, []):
                    if (parent, tenant) in seeded:
                        row[col] = seeded[(parent, tenant)][pcol]
                if "tenant_id" in cols[t]:
                    row["tenant_id"] = tenant
                if "account_id" in cols[t]:
                    row["account_id"] = ACC[tenant]
                if "user" in cols[t]:
                    row["user"] = ACC[tenant]
                row.update(CHECKED.get(t, {}))
                if t == "nokker_long_memory":  # mémoire longue (049) : une note de profil est écrite par son compte
                    row["author_account"] = ACC[tenant]
                if t == "house_room_messages":  # salle Maison (057) : le message d'un membre, à son nom
                    row["author_account"] = ACC[tenant]
                if t == "accounts":
                    row.update(id=ACC[tenant], email=f"{tenant}@recette.test")
                if t == "account_identities":
                    row.update(kind="device", value=f"dev-{tenant}")
                if t == "devices":
                    row.update(id=f"dev-{tenant}", code=tenant[-6:])
                if t == "sessions":
                    row["device_id"] = f"dev-{tenant}"
                if t == "accord_devices":  # appareils ACCORD (092) : identifiant, clé publique et empreintes contraints
                    row.update(device_id="acc_" + uuid.uuid4().hex[:12], pubkey=("A" * 42 + tenant[-1]),
                               key8="0" * 8, host_fp="f" * 64)
                q = ", ".join(f'"{c}"' for c in row)
                full = conn.execute(f'INSERT INTO "{t}" ({q}) VALUES ({", ".join(["%s"] * len(row))}) RETURNING *',
                                    list(row.values()))
                desc = [d.name for d in full.description]
                seeded[(t, tenant)] = dict(zip(desc, full.fetchone()))
            conn.execute("INSERT INTO used_nonces (nonce, scope_id, exp) VALUES (%s, %s, 0)",
                         (uuid.uuid4().hex, f"login:dev-{tenant}"))
        return order


def _count(su: str, table: str, tenant: str) -> int:
    import psycopg

    from nokker.admin.erase import _columns

    with psycopg.connect(su) as conn:
        cs = _columns(conn)[table]
        col, val = (("tenant_id", tenant) if "tenant_id" in cs else ("account_id", ACC[tenant]) if "account_id" in cs
                    else ("user", ACC[tenant]) if "user" in cs else ("id", ACC[tenant]))
        return conn.execute(f'SELECT count(*) FROM "{table}" WHERE "{col}" = %s', (val,)).fetchone()[0]


@pytest.fixture(scope="module")
def seeded(pg):  # noqa: F811
    return _seed(pg["su"])


@requires_pg
def test_dry_run_counts_and_changes_nothing(pg, seeded):  # noqa: F811
    from nokker.admin.erase import erase_account

    r = erase_account(pg["app"], email=f"{A}@recette.test")
    assert not r.applied and r.tenant_id == A and r.account_id == ACC[A]
    for t in seeded:
        assert r.deleted.get(t) == 1, (t, r.deleted.get(t))
        assert _count(pg["su"], t, A) == 1
    assert r.deleted["tenants"] == 1 and r.deleted["used_nonces"] == 1
    assert r.unscoped == []  # toute table nouvelle sans rattachement apparaîtrait ici


@requires_pg
def test_refusals(pg, seeded):  # noqa: F811
    import psycopg

    from nokker.admin.erase import EraseError, erase_account
    from nokker.tenancy.context import INTERNAL_TENANT

    with pytest.raises(EraseError, match="--confirm"):
        erase_account(pg["app"], account_id=ACC[A], apply=True, confirm=ACC[B])
    with pytest.raises(EraseError, match="aucun compte"):
        erase_account(pg["app"], email="personne@recette.test")
    with psycopg.connect(pg["su"], autocommit=True) as conn:
        conn.execute("INSERT INTO tenants (id) VALUES (%s) ON CONFLICT DO NOTHING", (INTERNAL_TENANT,))
        cols, vals = _dummy_row(conn, "accounts")
        row = {**dict(zip(cols, vals)), "id": "us_interne0000", "tenant_id": INTERNAL_TENANT, "email": "op@recette.test"}
        conn.execute(f'INSERT INTO accounts ({", ".join(row)}) VALUES ({", ".join(["%s"] * len(row))})', list(row.values()))
    with pytest.raises(EraseError, match="interne"):
        erase_account(pg["app"], account_id="us_interne0000")


@requires_pg
def test_remove_device_touches_only_it(pg, seeded):  # noqa: F811
    import psycopg

    from nokker.admin.erase import remove_device

    msg = remove_device(pg["app"], B[-6:])
    assert msg.startswith("À BLANC") and "1 session(s)" in msg
    with psycopg.connect(pg["su"]) as conn:
        assert conn.execute("SELECT count(*) FROM devices WHERE id = %s", (f"dev-{B}",)).fetchone()[0] == 1
    msg = remove_device(pg["app"], B[-6:], apply=True)
    assert msg.startswith("RETIRÉ") and "il reste 0 appareil" in msg
    with psycopg.connect(pg["su"]) as conn:
        for q in ("SELECT count(*) FROM devices WHERE id = %s", "SELECT count(*) FROM sessions WHERE device_id = %s",
                  "SELECT count(*) FROM account_identities WHERE value = %s"):
            assert conn.execute(q, (f"dev-{B}",)).fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM used_nonces WHERE scope_id = %s", (f"login:dev-{B}",)).fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM accounts WHERE id = %s", (ACC[B],)).fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM devices WHERE id = %s", (f"dev-{A}",)).fetchone()[0] == 1


@requires_pg
def test_apply_erases_a_keeps_b(pg, seeded):  # noqa: F811
    from nokker.admin.erase import erase_account

    r = erase_account(pg["app"], account_id=ACC[A], apply=True, confirm=ACC[A])
    assert r.applied and "journal des effacements (coffre de l'opérateur)" in r.render() and A in r.journal_line()
    for t in seeded:
        assert _count(pg["su"], t, A) == 0, t
        if t not in ("devices", "sessions", "account_identities"):  # celles de B : retirées par le test précédent
            assert _count(pg["su"], t, B) == 1, t
    import psycopg

    with psycopg.connect(pg["su"]) as conn:
        assert conn.execute("SELECT count(*) FROM tenants WHERE id = %s", (A,)).fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM tenants WHERE id = %s", (B,)).fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM used_nonces WHERE scope_id = %s", (f"login:dev-{A}",)).fetchone()[0] == 0


@requires_pg
def test_turns_stay_append_only_outside_erasure(pg, seeded):  # noqa: F811
    import psycopg

    with psycopg.connect(pg["app"]) as conn:
        conn.execute("SELECT set_config('app.tenant_id', %s, true)", (B,))
        with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
            conn.execute("DELETE FROM turns")
    with psycopg.connect(pg["app"]) as conn:  # le réglage d'effacement n'ouvre jamais l'UPDATE, ni un autre locataire
        conn.execute("SELECT set_config('app.tenant_id', %s, true)", (B,))
        conn.execute("SELECT set_config('nokker.erasing_tenant', %s, true)", (B,))
        with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
            conn.execute("UPDATE turns SET turn = '{}'")
    with psycopg.connect(pg["app"]) as conn:
        conn.execute("SELECT set_config('app.tenant_id', %s, true)", (B,))
        conn.execute("SELECT set_config('nokker.erasing_tenant', %s, true)", (A,))
        with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
            conn.execute("DELETE FROM turns")


@requires_pg
def test_deletion_granted_by_the_person_suspends_then_erase_pending_clears_it(pg):  # noqa: F811
    """Suppression par la personne (nokker/account/delete.py) sur Postgres : compte et locataire suspendus, ligne
    dans `account_deletions` ; `nokker erase --pending` l'efface, la ligne de la file partant avec le compte."""
    import psycopg

    from nokker.admin.erase import erase_account, pending_deletions
    from nokker.tenancy.store import PgTenancy

    tenancy = PgTenancy(pg["app"])
    acc = tenancy.create_account("supprime-moi@recette.test")
    tenancy.suspend_for_deletion(acc.account_id, "ap-1")
    tenancy.suspend_for_deletion(acc.account_id, "ap-2")  # rejouée : une seule ligne, la première demande
    assert tenancy.account(acc.account_id).status == "suspended"
    with psycopg.connect(pg["su"]) as conn:
        assert conn.execute("SELECT status FROM tenants WHERE id = %s", (acc.tenant_id,)).fetchone()[0] == "suspended"
        assert conn.execute("SELECT approval_id FROM account_deletions WHERE account_id = %s",
                            (acc.account_id,)).fetchone()[0] == "ap-1"
    assert acc.account_id in pending_deletions(pg["app"])
    r = erase_account(pg["app"], account_id=acc.account_id, apply=True, confirm=acc.account_id)
    assert r.applied and r.deleted.get("account_deletions") == 1
    assert acc.account_id not in pending_deletions(pg["app"]) and tenancy.account(acc.account_id) is None


@requires_pg
def test_active_subscription_blocks_erasure(pg, seeded):  # noqa: F811
    import psycopg

    from nokker.admin.erase import EraseError, erase_account

    with psycopg.connect(pg["su"], autocommit=True) as conn:
        conn.execute("UPDATE subscriptions SET status = 'active' WHERE tenant_id = %s", (B,))
    with pytest.raises(EraseError, match="abonnement actif"):
        erase_account(pg["app"], account_id=ACC[B])
    with psycopg.connect(pg["su"], autocommit=True) as conn:
        conn.execute("UPDATE subscriptions SET status = 'canceled' WHERE tenant_id = %s", (B,))
    assert erase_account(pg["app"], account_id=ACC[B]).deleted.get("subscriptions") == 1  # à blanc : compté


# ── index sémantique de session (never clear sur CortHeXis, `context_corthexis`) ──
# Un locataire C (son compte, deux fils, des épisodes) et un locataire D (un fil) : leurs épisodes sont écrits comme par
# le noyau (`CorthexisSemanticIndex.index_episode`) sous `root_dir` et, avec `NOKKER_TEST_CX_DSN` (Postgres avec
# l'extension `vector`) et le paquet `corthexis`, indexés par le VRAI indexeur de CortHeXis (embeddings factices).
# L'effacement de C retire ses notes des deux stockages, garde celles de D, et ne dit ni l'adresse ni le compte.
C, D = "tn_cccccccccccc", "tn_dddddddddddd"
ACC_C, MAIL_C = "us_cccccccccccc", f"{C}@recette.test"
CX_DSN = os.environ.get("NOKKER_TEST_CX_DSN", "")


class _HashEmbed:
    """Embeddings déterministes (8 dimensions) : l'indexeur de CortHeXis tourne sans serveur d'embeddings."""

    def identity(self) -> str:
        return "test-hash-8"

    def embed_docs(self, texts: list[str]) -> list[list[float]]:
        import hashlib

        return [[1.0 + b for b in hashlib.sha256(t.encode()).digest()[:8]] for t in texts]

    def embed_query(self, text: str, timeout: float = 30.0) -> list[float]:
        return self.embed_docs([text])[0]


def _cx_available() -> bool:
    if not CX_DSN:
        return False
    try:
        import corthexis.indexer  # noqa: F401
        import corthexis.service  # noqa: F401
    except ImportError:
        return False
    return True


def _cx_counts(projects: list[str]) -> dict[str, int]:
    import psycopg

    with psycopg.connect(CX_DSN) as conn:
        out = {t: conn.execute(f"SELECT count(*) FROM {t} WHERE project = ANY(%s)", (projects,)).fetchone()[0]
               for t in ("notes", "note_versions")}
        out["chunks"] = conn.execute("SELECT count(*) FROM chunks c JOIN notes n ON n.id = c.note_id "
                                     "WHERE n.project = ANY(%s)", (projects,)).fetchone()[0]
        return out


def _cx_consistent() -> None:
    """Après effacement, l'index reste cohérent : compteurs de morceaux et nombre de notes de l'IDF."""
    import psycopg

    with psycopg.connect(CX_DSN) as conn:
        for gid, count in conn.execute("SELECT id, chunk_count FROM index_generations").fetchall():
            assert conn.execute("SELECT count(*) FROM chunks WHERE generation_id = %s", (gid,)).fetchone()[0] == count
        notes = conn.execute("SELECT count(*) FROM notes").fetchone()[0]
        df = conn.execute("SELECT df FROM lex_df WHERE token = ''").fetchone()
        assert (df[0] if df else 0) == notes


@pytest.fixture
def session_index(pg, tmp_path, monkeypatch):  # noqa: F811
    import psycopg

    from nokker.context.corthexis_index import CorthexisSemanticIndex, project_of
    from nokker.context.types import Episode

    threads = {C: [f"{C}:th_{uuid.uuid4().hex[:8]}", f"{C}:tg_{uuid.uuid4().hex[:8]}"],
               D: [f"{D}:th_{uuid.uuid4().hex[:8]}"]}
    with psycopg.connect(pg["su"], autocommit=True) as conn:
        conn.execute("INSERT INTO tenants (id) VALUES (%s), (%s) ON CONFLICT DO NOTHING", (C, D))
        cols, vals = _dummy_row(conn, "accounts")
        row = {**dict(zip(cols, vals)), "id": ACC_C, "tenant_id": C, "email": MAIL_C}
        conn.execute(f'INSERT INTO accounts ({", ".join(row)}) VALUES ({", ".join(["%s"] * len(row))}) '
                     "ON CONFLICT DO NOTHING", list(row.values()))
        for tenant, ths in threads.items():
            for i, th in enumerate(ths):
                conn.execute("INSERT INTO threads (thread_id, tenant_id) VALUES (%s, %s)", (th, tenant))
                conn.execute("INSERT INTO turns (thread_id, turn_index, turn, tenant_id) VALUES (%s, 0, '{}', %s)",
                             (th, tenant))
                if i == 0:  # le second fil de C n'a plus d'épisode en base : ses notes restent à effacer
                    conn.execute("INSERT INTO nokker_episodes (id, thread_id, seq, first_turn, tenant_id) "
                                 "VALUES (%s, %s, 0, 0, %s)", (f"ep_{uuid.uuid4().hex[:12]}", th, tenant))
    root = tmp_path / "session-memory"
    cx = _cx_available()
    if cx:
        from corthexis import service as cx_service

        monkeypatch.setenv("CORTHEXIS_DATABASE_URL", CX_DSN)
        cx_service.reset()
        monkeypatch.setattr(cx_service, "embedder", lambda: _HashEmbed())
    else:
        monkeypatch.delenv("CORTHEXIS_DATABASE_URL", raising=False)
    idx = CorthexisSemanticIndex(root, database_url=CX_DSN if cx else "")
    idx._enqueue = lambda project: None  # indexation à la main, ci-dessous, sans fil de fond
    for ths in threads.values():
        for th in ths:
            for n in range(2):
                ep = Episode(id=f"ep_{uuid.uuid4().hex[:12]}", thread_id=th, seq=n, first_turn=n, last_turn=n,
                             title=f"Dossier {n}", summary=f"{MAIL_C} parle du dossier {n}", closed_at=1.0,
                             day="2026-10-25")
                idx.index_episode(ep, f"## Messages de l'utilisateur\n\n[T{n}] écris-moi à {MAIL_C}, dossier {n}")
            if cx:
                idx._index_project(project_of(th))
    yield {"root": root, "threads": threads, "cx": cx,
           "projects": {t: [project_of(th) for th in ths] for t, ths in threads.items()}}
    if cx:
        from corthexis import service as cx_service

        cx_service.reset()


@requires_pg
def test_session_index_erased_with_the_account(pg, session_index, monkeypatch):  # noqa: F811
    import psycopg

    from nokker.admin.erase import erase_account
    from nokker.context.corthexis_erase import FILES_KEY

    root, projects, cx = session_index["root"], session_index["projects"], session_index["cx"]
    settings = {"enabled": True, "root_dir": str(root)}
    if cx:
        settings["database_url_env"] = "NOKKER_TEST_CX_DSN"
        before = _cx_counts(projects[C])
        assert before["notes"] == 4 and before["chunks"] >= 4 and before["note_versions"] >= 4
        assert _cx_counts(projects[D])["notes"] == 2

    dry = erase_account(pg["app"], account_id=ACC_C, session_memory=settings)
    assert not dry.applied and dry.deleted[FILES_KEY] == 4
    assert all((root / p).is_dir() for p in projects[C])
    if cx:
        assert dry.deleted["corthexis: notes"] == 4 and _cx_counts(projects[C]) == before

    done = erase_account(pg["app"], account_id=ACC_C, apply=True, confirm=ACC_C, session_memory=settings)
    assert done.applied and done.deleted[FILES_KEY] == 4
    assert not any((root / p).exists() for p in projects[C])
    assert all(len(list((root / p).glob("ep-*.md"))) == 2 for p in projects[D])
    if cx:
        assert _cx_counts(projects[C]) == {"notes": 0, "note_versions": 0, "chunks": 0}
        assert _cx_counts(projects[D])["notes"] == 2
        _cx_consistent()
    # Ce que l'effacement écrit (compte rendu par table, journal des effacements) : ni l'adresse ni le compte.
    for out in (" ".join(done.deleted), done.journal_line()):
        assert ACC_C not in out and MAIL_C not in out
    with psycopg.connect(pg["su"]) as conn:
        assert conn.execute("SELECT count(*) FROM accounts WHERE id = %s", (ACC_C,)).fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM threads WHERE tenant_id = %s", (D,)).fetchone()[0] == 1


@requires_pg
def test_session_index_unreachable_cancels_the_whole_erasure(pg, session_index, monkeypatch):  # noqa: F811
    """Base CortHeXis injoignable : rien n'est effacé, ni la base du noyau (rejouable : les fils du locataire servent
    à retrouver ses notes), ni les fichiers ; le refus ne dit ni le DSN, ni le compte, ni l'adresse."""
    import psycopg

    from nokker.admin.erase import EraseError, erase_account

    root, projects = session_index["root"], session_index["projects"]
    monkeypatch.setenv("NOKKER_TEST_CX_DOWN", "postgresql://cx:s3cr3t@127.0.0.1:1/cx?connect_timeout=1")
    settings = {"enabled": True, "root_dir": str(root), "database_url_env": "NOKKER_TEST_CX_DOWN"}
    with pytest.raises(EraseError) as e:
        erase_account(pg["app"], account_id=ACC_C, apply=True, confirm=ACC_C, session_memory=settings)
    assert "s3cr3t" not in str(e.value) and ACC_C not in str(e.value) and MAIL_C not in str(e.value)
    assert all((root / p).is_dir() for p in projects[C])
    with psycopg.connect(pg["su"]) as conn:
        assert conn.execute("SELECT count(*) FROM accounts WHERE id = %s", (ACC_C,)).fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM turns WHERE tenant_id = %s", (C,)).fetchone()[0] == 2


@requires_pg
def test_erase_pending_clears_the_queue_with_the_full_scope_under_a_lock(pg, session_index, tmp_path):  # noqa: F811
    """La file des suppressions accordées (`nokker erase --pending`) efface le compte avec TOUT ce qui vit hors base
    (`erase_scope`) : images jointes, sessions de code, index de session. Un second passage pendant que le premier
    tient le verrou consultatif ne fait rien ; un passage de plus sur une file vide ne fait rien non plus."""
    import psycopg

    from nokker.admin.erase import PENDING_LOCK_KEY, erase_pending, pending_deletions
    from nokker.images.store import ImageStore
    from nokker.images.validate import RawImage
    from nokker.tenancy.store import PgTenancy

    root, projects, threads = session_index["root"], session_index["projects"], session_index["threads"]
    images = tmp_path / "images"
    ImageStore(images).put(threads[C][0], RawImage(data=b"\x89PNG\r\n\x1a\n" + b"0" * 16, media_type="image/png"))
    ImageStore(images).put(threads[D][0], RawImage(data=b"\x89PNG\r\n\x1a\n" + b"1" * 16, media_type="image/png"))
    workspaces = tmp_path / "workspaces"
    (workspaces / C / ACC_C / "cs_0123456789ab").mkdir(parents=True)
    scope = {"images_root": str(images), "code": {"workspace_root": str(workspaces)},
             "session_memory": {"enabled": True, "root_dir": str(root)}}
    if session_index["cx"]:
        scope["session_memory"]["database_url_env"] = "NOKKER_TEST_CX_DSN"
    queued = len(pending_deletions(pg["app"]))  # la base du module peut en porter d'autres tests
    PgTenancy(pg["app"]).suspend_for_deletion(ACC_C, "ap-pending")
    assert ACC_C in pending_deletions(pg["app"])

    with psycopg.connect(pg["app"], autocommit=True) as other:  # un passage en cours ailleurs
        other.execute("SELECT pg_advisory_lock(hashtextextended(%s, 0))", (PENDING_LOCK_KEY,))
        busy = erase_pending(pg["app"], apply=True, scope=scope)
        assert busy.locked and busy.erased == 0 and ACC_C in pending_deletions(pg["app"])
        other.execute("SELECT pg_advisory_unlock(hashtextextended(%s, 0))", (PENDING_LOCK_KEY,))

    dry = erase_pending(pg["app"], apply=False, scope=scope)
    assert not dry.locked and dry.erased == queued + 1 and ACC_C in pending_deletions(pg["app"])
    assert all((root / p).is_dir() for p in projects[C]) and (workspaces / C).is_dir()

    run = erase_pending(pg["app"], apply=True, scope=scope)
    assert (run.erased, run.refused, run.gone) == (queued + 1, 0, 0) and ACC_C not in pending_deletions(pg["app"])
    assert not any((root / p).exists() for p in projects[C]) and all((root / p).is_dir() for p in projects[D])
    assert not (images / C).exists() and (images / D).is_dir() and not (workspaces / C).exists()
    if session_index["cx"]:
        assert _cx_counts(projects[C])["notes"] == 0 and _cx_counts(projects[D])["notes"] == 2
    line = run.journal_line()
    assert ACC_C not in line and MAIL_C not in line and C not in line
    with psycopg.connect(pg["su"]) as conn:
        assert conn.execute("SELECT count(*) FROM accounts WHERE id = %s", (ACC_C,)).fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM threads WHERE tenant_id = %s", (C,)).fetchone()[0] == 0

    again = erase_pending(pg["app"], apply=True, scope=scope)  # idempotent : file vide, rien à faire
    assert (again.erased, again.refused, again.gone, again.locked) == (0, 0, 0, False)


@requires_pg
def test_erase_pending_journal_is_written_before_the_commit(pg, tmp_path):  # noqa: F811
    """`--journal` sur Postgres : la ligne `{tenant_id, erased_at}` est écrite (et fsync) AVANT la validation ; une
    écriture impossible (/dev/full : disque plein) annule l'effacement de ce compte, qui reste dans la file et en base."""
    import json
    import os
    import stat

    import psycopg

    from nokker.admin.erase import ErasureJournal, erase_pending, pending_deletions
    from nokker.tenancy.store import PgTenancy

    tenancy = PgTenancy(pg["app"])
    acc = tenancy.create_account("journal-moi@recette.test")
    tenancy.suspend_for_deletion(acc.account_id, "ap-journal")

    if os.path.exists("/dev/full"):  # fd direct : `open` refuse le dossier /dev, non inscriptible hors root (CI)
        with ErasureJournal(os.open("/dev/full", os.O_WRONLY | os.O_APPEND)) as full:
            run = erase_pending(pg["app"], apply=True, journal=full)
        assert run.refused >= 1 and acc.account_id in pending_deletions(pg["app"])
        with psycopg.connect(pg["su"]) as conn:
            assert conn.execute("SELECT count(*) FROM accounts WHERE id = %s", (acc.account_id,)).fetchone()[0] == 1

    path = tmp_path / "beta-erasures.jsonl"
    with ErasureJournal.open(str(path)) as journal:
        run = erase_pending(pg["app"], apply=True, journal=journal)
    assert acc.account_id not in pending_deletions(pg["app"]) and tenancy.account(acc.account_id) is None
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    lines = [json.loads(x) for x in path.read_text().splitlines()]
    assert {"tenant_id": acc.tenant_id} in [{"tenant_id": x["tenant_id"]} for x in lines]
    assert all(set(x) == {"tenant_id", "erased_at"} for x in lines) and len(lines) == run.erased
    assert acc.account_id not in path.read_text() and "journal-moi" not in path.read_text()


@requires_pg
def test_erase_reaches_its_glance_view_in_another_household_under_rls(pg):  # noqa: F811
    """`ambient_displays` sous RLS (058) : la vue glance d'un compte rattachée au foyer d'un AUTRE locataire part avec
    lui (la transaction d'effacement lit par la clé du compte) ; l'écran e-ink qu'il a enregistré pour ce foyer reste,
    comme les écrans des autres membres."""
    import psycopg

    from nokker.admin.erase import erase_account
    from nokker.tenancy.store import PgTenancy

    tenancy = PgTenancy(pg["app"])
    gone = tenancy.create_account("glance-efface@recette.test")
    payer = tenancy.create_account("payeur-foyer@recette.test")
    cols = ("id", "kind", "tenant_id", "household_id", "account_id", "name", "model", "width", "height", "depth",
            "refresh_s", "token_sha256", "created_at")
    rows = [("dp_" + uuid.uuid4().hex[:16], kind, payer.tenant_id, "tp_foyer", who, "x", "m", 1, 1, 1, 60,
             uuid.uuid4().hex, 1.0) for kind, who in (("glance", gone.account_id), ("eink", gone.account_id),
                                                    ("glance", payer.account_id))]
    with psycopg.connect(pg["su"], autocommit=True) as su:
        for r in rows:
            su.execute(f"INSERT INTO ambient_displays ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))})", r)
    rep = erase_account(pg["app"], account_id=gone.account_id, apply=True, confirm=gone.account_id)
    assert rep.applied and rep.deleted.get("ambient_displays") == 1
    with psycopg.connect(pg["su"]) as su:
        left = {r[0] for r in su.execute("SELECT id FROM ambient_displays WHERE tenant_id = %s",
                                         (payer.tenant_id,)).fetchall()}
    assert left == {rows[1][0], rows[2][0]}


@requires_pg
def test_erase_deletes_the_sites_registry_robot_or_nothing(pg):  # noqa: F811
    """Image privée des sites connectés (docs/CONNECTED-SITES.md §3.1.1) : le robot Harbor de lecture du compte
    (`lokkal-<compte>`) part avec lui, avant la validation ; Harbor injoignable → rien n'est effacé (tout se rejoue)."""
    import psycopg

    from nokker.admin.erase import SITES_REGISTRY_KEY, EraseError, erase_account
    from nokker.cloud.sites_registry import SitesRegistry
    from nokker.tenancy.store import PgTenancy
    from tests.unit.test_sites_registry import ISSUER_PW, FakeHarbor, _issuer

    acc = PgTenancy(pg["app"]).create_account("robot-sites@recette.test")
    harbor = FakeHarbor()
    reg = SitesRegistry(issuer=_issuer(harbor))
    reg.issuer.issue(acc.account_id)
    dry = erase_account(pg["app"], account_id=acc.account_id, sites_registry=reg)
    assert not dry.applied and dry.deleted[SITES_REGISTRY_KEY] == 1 and len(harbor.robots) == 1
    harbor.down = True
    with pytest.raises(EraseError) as e:
        erase_account(pg["app"], account_id=acc.account_id, apply=True, confirm=acc.account_id, sites_registry=reg)
    assert ISSUER_PW not in str(e.value) and acc.account_id not in str(e.value)
    with psycopg.connect(pg["su"]) as su:
        assert su.execute("SELECT count(*) FROM accounts WHERE id = %s", (acc.account_id,)).fetchone()[0] == 1
    harbor.down = False
    done = erase_account(pg["app"], account_id=acc.account_id, apply=True, confirm=acc.account_id,
                         sites_registry=reg)
    assert done.applied and done.deleted[SITES_REGISTRY_KEY] == 1 and harbor.robots == {}
    assert acc.account_id not in " ".join(done.deleted)
    with psycopg.connect(pg["su"]) as su:
        assert su.execute("SELECT count(*) FROM accounts WHERE id = %s", (acc.account_id,)).fetchone()[0] == 0


@requires_pg
def test_erase_takes_the_phones_their_queue_registrations_and_hosts_and_kills_the_tokens(pg):  # noqa: F811
    """Nœud téléphone (077, 078) et hôtes autorisés (079) : l'effacement du compte emporte ses machines `phone`, leurs
    tâches, ses inscriptions en attente et sa liste d'hôtes ; le jeton du téléphone ne répond plus. Le téléphone d'un
    autre compte reste et son jeton marche."""
    import time

    import psycopg

    from nokker.admin.erase import erase_account
    from nokker.cloud.egress import PgEgressStore
    from nokker.cloud.link import LinkService
    from nokker.cloud.pg import PgLinkStore
    from nokker.cloud.phone import PgPhoneStore, PhoneNode, PhoneTask
    from nokker.tenancy.context import tenant_scope
    from nokker.tenancy.store import PgTenancy

    tenancy = PgTenancy(pg["app"])
    links, phones, hosts = LinkService(store=PgLinkStore(pg["app"])), PgPhoneStore(pg["app"]), PgEgressStore(pg["app"])
    now = time.time()
    world = {}
    for who in ("alice-phone", "bob-phone"):
        acc = tenancy.create_account(f"{who}@example.org")
        m, token = links.add_phone(acc.account_id, acc.tenant_id, "iPhone")
        with tenant_scope(acc.tenant_id):
            phones.add_node(PhoneNode(machine_id=m.id, account=acc.account_id, platform="ios", attested=False,
                                      key_storage="secure_enclave", pubkey_spki="AAAA", key_fp="ab" * 32, created_at=now))
            phones.add_task(PhoneTask(task_id="pt_" + uuid.uuid4().hex[:16], machine_id=m.id, account=acc.account_id,
                                      op="zone.state", args={}, args_sha256="x", deadline=now + 60, created_at=now))
            phones.put_reg({"approval_id": "ap_" + uuid.uuid4().hex[:12], "account": acc.account_id, "name": "iPad",
                            "platform": "ios", "key_storage": "secure_enclave", "pubkey": "AAAA", "enc_key": "BBBB",
                            "key_fp": "cd" * 32, "state": "pending", "expires_at": now + 600, "created_at": now})
            hosts.put_hosts(acc.account_id, ["news.example.org"])
        assert links.machine_for_token(token).id == m.id
        world[who] = (acc, m, token)

    alice, m_a, tok_a = world["alice-phone"]
    rep = erase_account(pg["app"], account_id=alice.account_id, apply=True, confirm=alice.account_id)
    assert rep.applied
    for t in ("lokkal_machines", "phone_nodes", "phone_tasks", "phone_registrations", "member_egress_hosts"):
        assert rep.deleted.get(t) == 1, (t, rep.deleted.get(t))
    assert links.machine_for_token(tok_a) is None  # le jeton du téléphone ne marche plus
    assert LinkService(store=PgLinkStore(pg["app"])).machine_for_token(tok_a) is None  # ni depuis un autre réplica
    with psycopg.connect(pg["su"]) as su:
        for t in ("phone_nodes", "phone_tasks", "phone_registrations", "member_egress_hosts"):
            assert su.execute(f"SELECT count(*) FROM {t} WHERE account_id = %s", (alice.account_id,)).fetchone()[0] == 0
        assert su.execute("SELECT count(*) FROM lokkal_machines WHERE id = %s", (m_a.id,)).fetchone()[0] == 0
    bob, m_b, tok_b = world["bob-phone"]
    assert links.machine_for_token(tok_b).id == m_b.id
    with tenant_scope(bob.tenant_id):
        assert phones.node(m_b.id) is not None and len(phones.regs_of(bob.account_id)) == 1
        assert hosts.hosts(bob.account_id) == ["news.example.org"]


@requires_pg
def test_erase_scrubs_its_references_from_another_households_projects(pg):  # noqa: F811
    """Projets du foyer (084) : effacer un membre NON payeur retire ses références dans le foyer du payeur (assigné,
    relance reçue ou faite, coche, membre, auteur), comme `member_gone` ; les tâches et projets restent, rien d'autre ne
    bouge ; son propre foyer part entier. Hors effacement, la politique n'ouvre rien ; et même pendant l'effacement, le
    déclencheur refuse de toucher une autre colonne dans le locataire d'un autre."""
    import psycopg
    from psycopg.types.json import Jsonb

    from nokker.admin.erase import erase_account
    from nokker.tenancy.store import PgTenancy

    tenancy = PgTenancy(pg["app"])
    gone = tenancy.create_account("membre-efface@recette.test")
    payer = tenancy.create_account("payeur-projets@recette.test")
    g, p = gone.account_id, payer.account_id
    tcols = ("task_id", "tenant_id", "household_id", "project_id", "title", "assignee", "due", "created_at",
             "updated_at", "status", "done_by", "nudged_at", "nudged_by", "nudge_text")
    tasks = [("ht_assigned", payer.tenant_id, "pj_f", "hp_f", "Cahiers", g, "2026-11-14", 1.0, 1.0, "todo", "", 5.0,
              p, "rappel"),
             ("ht_nudger", payer.tenant_id, "pj_f", "hp_f", "Sac", p, "2026-11-12", 1.0, 1.0, "todo", "", 6.0, g,
              "pense au sac"),
             ("ht_doneby", payer.tenant_id, "pj_f", "hp_f", "Gâteau", p, "2026-11-10", 1.0, 1.0, "done", g, None, "",
              ""),
             ("ht_other", payer.tenant_id, "pj_f", "hp_f", "Ballons", p, "2026-11-11", 1.0, 1.0, "todo", "", None, "",
              ""),
             ("ht_own", gone.tenant_id, "pj_g", "hp_g", "À moi", g, "2026-11-11", 1.0, 1.0, "todo", "", None, "", "")]
    pcols = ("project_id", "tenant_id", "household_id", "created_by", "title", "deadline", "created_at", "updated_at",
             "members", "visibility")
    projects = [("hp_f", payer.tenant_id, "pj_f", g, "Rentrée", "2026-12-20", 1.0, 1.0, Jsonb([p, g]), "household"),
                ("hp_g", gone.tenant_id, "pj_g", g, "Le mien", "2026-12-20", 1.0, 1.0, Jsonb([g]), "household")]
    with psycopg.connect(pg["su"], autocommit=True) as su:
        for r in tasks:
            su.execute(f"INSERT INTO household_tasks ({', '.join(tcols)}) VALUES ({', '.join(['%s'] * len(tcols))})", r)
        for r in projects:
            su.execute(f"INSERT INTO household_projects ({', '.join(pcols)}) VALUES "
                       f"({', '.join(['%s'] * len(pcols))})", r)
    # Hors effacement : le compte ne voit ni ne modifie rien chez le payeur.
    with psycopg.connect(pg["app"]) as conn:
        conn.execute("SELECT set_config('app.tenant_id', %s, false), set_config('app.account_id', %s, false)",
                     (gone.tenant_id, g))
        assert conn.execute("SELECT count(*) FROM household_tasks WHERE tenant_id = %s",
                            (payer.tenant_id,)).fetchone()[0] == 0
    # Pendant l'effacement : seule la colonne de référence peut bouger.
    with psycopg.connect(pg["app"]) as conn:
        conn.execute("SELECT set_config('app.tenant_id', %s, false), set_config('app.account_id', %s, false), "
                     "set_config('nokker.erasing_tenant', %s, false)", (gone.tenant_id, g, gone.tenant_id))
        with pytest.raises(psycopg.errors.RaiseException):
            conn.execute("UPDATE household_tasks SET title = 'piraté', assignee = '' WHERE task_id = 'ht_assigned'")
    dry = erase_account(pg["app"], account_id=g)
    assert not dry.applied and dry.deleted["household_tasks:scrubbed"] == 3
    assert dry.deleted["household_projects:scrubbed"] == 1
    rep = erase_account(pg["app"], account_id=g, apply=True, confirm=g)
    assert rep.applied and rep.deleted["household_tasks:scrubbed"] == 3 and rep.deleted["household_tasks"] == 1
    with psycopg.connect(pg["su"]) as su:
        rows = {r[0]: r[1:] for r in su.execute(
            "SELECT task_id, title, assignee, status, done_by, nudged_at, nudged_by, nudge_text FROM household_tasks "
            "ORDER BY task_id").fetchall()}
        prj = su.execute("SELECT project_id, members, created_by, title FROM household_projects").fetchall()
    assert set(rows) == {"ht_assigned", "ht_nudger", "ht_doneby", "ht_other"}  # son foyer à lui est parti
    assert rows["ht_assigned"] == ("Cahiers", "", "todo", "", None, "", "")
    assert rows["ht_nudger"] == ("Sac", p, "todo", "", None, "", "")
    assert rows["ht_doneby"] == ("Gâteau", p, "done", "", None, "", "")
    assert rows["ht_other"] == ("Ballons", p, "todo", "", None, "", "")
    assert prj == [("hp_f", [p], "", "Rentrée")]
    assert g not in json.dumps([rows, prj])


@requires_pg
def test_erase_takes_its_beta_coupon_grants_and_nobody_elses(pg):  # noqa: F811
    """Coupon bêta par compte (088, hors RLS, sans colonne de rattachement) : l'effacement connaît la table (rien de
    « non concerné ») et supprime les attributions du compte, quel que soit leur état (consommée comprise) : celle de
    son invitation front1 (`accounts.invitation_id`) et celle posée après coup (`account:<id>`). Celles d'un autre
    compte, et celle d'une invitation pas encore rachetée, restent."""
    from datetime import datetime, timezone

    import psycopg

    from nokker.admin.erase import erase_account
    from nokker.billing.beta_coupon import PgGrants, account_key
    from nokker.tenancy.store import PgTenancy

    tenancy = PgTenancy(pg["app"])
    gone = tenancy.create_account("coupon-efface@recette.test", invitation_id="inv_efface_0001")
    other = tenancy.create_account("coupon-reste@recette.test", invitation_id="inv_reste_0001")
    grants, now = PgGrants(pg["su"]), datetime.now(timezone.utc)
    for key in ("inv_efface_0001", account_key(gone.account_id), "inv_reste_0001", account_key(other.account_id),
                "inv_pas_rachetee"):
        assert grants.grant(key, "op@recette.test", now)
    assert grants.claim("inv_efface_0001", now, now)[0]
    grants.attach("inv_efface_0001", "cs_test_efface")
    assert grants.consume("inv_efface_0001", "cs_test_efface", "evt_test_efface", now) == "consumed"

    dry = erase_account(pg["app"], account_id=gone.account_id)
    assert not dry.applied and dry.deleted["beta_coupon_grants"] == 2 and "beta_coupon_grants" not in dry.unscoped
    assert grants.get("inv_efface_0001") is not None
    rep = erase_account(pg["app"], account_id=gone.account_id, apply=True, confirm=gone.account_id)
    assert rep.applied and rep.deleted["beta_coupon_grants"] == 2 and not rep.unscoped
    assert grants.get("inv_efface_0001") is None and grants.get(account_key(gone.account_id)) is None
    for key in ("inv_reste_0001", account_key(other.account_id), "inv_pas_rachetee"):
        assert grants.get(key) is not None, key
    with psycopg.connect(pg["su"]) as su:
        assert su.execute("SELECT count(*) FROM beta_coupon_grants WHERE checkout_session = 'cs_test_efface'"
                          ).fetchone()[0] == 0


class _FakeStripe:
    """Faux Stripe de l'effacement : `expire_checkout` (et `checkout_status` si l'expiration est refusée)."""

    def __init__(self, *, expire_error=None, status="expired", status_error=None):
        self.expired, self.asked = [], []
        self.expire_error, self.status, self.status_error = expire_error, status, status_error

    def expire_checkout(self, session_id):
        if self.expire_error is not None:
            raise self.expire_error
        self.expired.append(session_id)

    def checkout_status(self, session_id):
        self.asked.append(session_id)
        if self.status_error is not None:
            raise self.status_error
        return self.status


def _reserved_account(pg, email, inv, session):  # noqa: F811
    """Un compte né de l'invitation `inv`, son attribution réservée par une session Checkout Solo (ou sans session)."""
    from datetime import datetime, timedelta, timezone

    from nokker.billing.beta_coupon import PgGrants
    from nokker.tenancy.store import PgTenancy

    acc = PgTenancy(pg["app"]).create_account(email, invitation_id=inv)
    grants, now = PgGrants(pg["su"]), datetime.now(timezone.utc)
    assert grants.grant(inv, "op@recette.test", now)
    assert grants.claim(inv, now + timedelta(minutes=30), now)[0]
    if session:
        grants.attach(inv, session)
    return acc, grants


@requires_pg
def test_erase_expires_the_open_beta_checkout_before_the_commit(pg):  # noqa: F811
    """Checkout Solo ouvert (attribution `reserved`) : à blanc, compté et Stripe n'est pas appelé ; validé, la session
    est expirée chez Stripe, puis tout part. Pas d'abonnement orphelin possible."""
    from nokker.admin.erase import BETA_CHECKOUT_KEY, erase_account

    acc, grants = _reserved_account(pg, "checkout-ouvert@recette.test", "inv_ouvert_0001", "cs_test_ouvert")
    stripe = _FakeStripe()
    dry = erase_account(pg["app"], account_id=acc.account_id, beta_stripe=stripe)
    assert dry.deleted[BETA_CHECKOUT_KEY] == 1 and stripe.expired == [] and not dry.applied
    rep = erase_account(pg["app"], account_id=acc.account_id, apply=True, confirm=acc.account_id, beta_stripe=stripe)
    assert rep.applied and stripe.expired == ["cs_test_ouvert"] and rep.deleted["beta_coupon_grants"] == 1
    assert grants.get("inv_ouvert_0001") is None


@requires_pg
@pytest.mark.parametrize("case", ["unavailable", "no_stripe", "paid", "status_unknown", "creating"])
def test_erase_refuses_cleanly_when_the_open_checkout_cannot_be_closed(pg, case):  # noqa: F811
    """Stripe injoignable, facturation absente, session déjà payée, état illisible, ou Checkout encore en création :
    `EraseError` au message clair, RIEN n'est effacé (compte et attribution restent), et l'effacement se rejoue."""
    import psycopg

    from nokker.admin.erase import EraseError, erase_account
    from nokker.billing.stripe import StripeError

    refused = StripeError("checkout_session_not_open", 400)
    stripe = {"unavailable": _FakeStripe(expire_error=StripeError("unavailable")), "no_stripe": None,
              "paid": _FakeStripe(expire_error=refused, status="complete"),
              "status_unknown": _FakeStripe(expire_error=refused, status_error=StripeError("unavailable")),
              "creating": _FakeStripe()}[case]
    inv = f"inv_refus_{case}"
    acc, grants = _reserved_account(pg, f"refus-{case}@recette.test".replace("_", "-"), inv,
                                    None if case == "creating" else f"cs_test_{case}")
    with pytest.raises(EraseError) as e:
        erase_account(pg["app"], account_id=acc.account_id, apply=True, confirm=acc.account_id, beta_stripe=stripe)
    msg = str(e.value)
    assert {"unavailable": "Stripe injoignable", "no_stripe": "facturation n'est pas configurée",
            "paid": "résilier d'abord", "status_unknown": "état de la session",
            "creating": "en cours de création"}[case] in msg
    assert case == "paid" or "rien n'est effacé" in msg
    assert f"cs_test_{case}" not in msg and acc.account_id not in msg
    with psycopg.connect(pg["su"]) as su:
        assert su.execute("SELECT count(*) FROM accounts WHERE id = %s", (acc.account_id,)).fetchone()[0] == 1
    assert grants.get(inv)["state"] == "reserved"
    if case == "unavailable":  # Stripe revenu : l'effacement rejoué passe
        stripe.expire_error = None
        rep = erase_account(pg["app"], account_id=acc.account_id, apply=True, confirm=acc.account_id,
                            beta_stripe=stripe)
        assert rep.applied and stripe.expired == [f"cs_test_{case}"] and grants.get(inv) is None


@requires_pg
def test_erase_goes_on_when_stripe_says_the_session_already_expired(pg):  # noqa: F811
    """Expiration refusée parce que la session a déjà expiré (le webhook n'est pas encore passé) : l'état lu chez
    Stripe est `expired`, rien à payer, l'effacement passe."""
    from nokker.admin.erase import erase_account
    from nokker.billing.stripe import StripeError

    acc, grants = _reserved_account(pg, "deja-expiree@recette.test", "inv_expiree_0001", "cs_test_expiree")
    stripe = _FakeStripe(expire_error=StripeError("checkout_session_not_open", 400), status="expired")
    rep = erase_account(pg["app"], account_id=acc.account_id, apply=True, confirm=acc.account_id, beta_stripe=stripe)
    assert rep.applied and stripe.asked == ["cs_test_expiree"] and grants.get("inv_expiree_0001") is None
