"""`nokker redact-thread` (nokker/admin/reredact.py) sur un vrai Postgres sous RLS : à blanc par défaut, `--apply` réécrit les tours (append-only : suppression + écriture
dans la transaction qui pose `nokker.erasing_tenant`), garde l'indice et la date, ne touche qu'un fil de CE locataire, laisse les autres textes à l'identique."""
from __future__ import annotations

import psycopg
import pytest

from nokker.admin.reredact import ReredactError, reredact_thread
from nokker.core.turn import InputCheck, Turn
from nokker.store.pg import PgStore
from nokker.tenancy.context import scoped_thread_id, tenant_scope
from tests.integration.test_rls import A, B, pg, requires_pg  # noqa: F401  (pg : fixture)

pytestmark = pytest.mark.integration
LEAK = "Voici mon mot de passe d'application pour ma boîte : abcd efgh ijkl mnop"
FINE = "Je ne saisis jamais ton mot de passe : c'est toi qui le tapes."


def _turn(th, i, text, reply="ok"):
    return Turn(thread_id=th, index=i, input=InputCheck(text=text), channel="api", reply=reply)


def _raw(pg, tenant, th):  # noqa: F811
    with psycopg.connect(pg["owner"]) as c:
        c.execute("SELECT set_config('app.tenant_id', %s, true)", (tenant,))
        return c.execute("SELECT turn_index, turn::text, created_at FROM turns WHERE thread_id = %s ORDER BY turn_index", (th,)).fetchall()


@requires_pg
def test_dry_run_changes_nothing_apply_rewrites_the_leaking_turn_only_and_keeps_index_and_date(pg):  # noqa: F811
    store = PgStore(pg["app"])
    th, other = scoped_thread_id(A, "s-leak"), scoped_thread_id(B, "s-leak")
    with tenant_scope(A):
        store.append(_turn(th, 0, "bonjour tout le monde"))
        store.append(_turn(th, 1, LEAK, reply=FINE))
    with tenant_scope(B):
        store.append(_turn(other, 0, LEAK))
    before = _raw(pg, A, th)
    assert "abcd efgh" in before[1][1]

    blank = reredact_thread(pg["owner"], th)
    assert blank.applied is False and blank.turns == 2 and blank.turns_changed == 1 and blank.strings_changed >= 1
    assert _raw(pg, A, th) == before  # à blanc : rien n'est écrit

    done = reredact_thread(pg["owner"], th, apply=True)
    assert done.applied and done.turns_changed == 1
    after = _raw(pg, A, th)
    assert [r[0] for r in after] == [0, 1] and [r[2] for r in after] == [r[2] for r in before]  # indices et dates gardés
    assert after[0] == before[0]  # le tour sans secret est identique à l'octet
    assert "abcd efgh" not in after[1][1] and "[secret:password-" in after[1][1]
    assert "c'est toi qui le tapes" in after[1][1]  # la phrase d'explication de la réponse n'a pas bougé
    assert "abcd efgh" in _raw(pg, B, other)[0][1]  # un autre locataire n'est jamais touché

    again = reredact_thread(pg["owner"], th, apply=True)
    assert again.turns_changed == 0  # idempotent
    with tenant_scope(A):
        assert [t.input.text for t in store.history(th)][1].startswith("Voici mon mot de passe d'application pour ma boîte : [secret:")


@requires_pg
def test_refuses_an_internal_or_unknown_thread(pg):  # noqa: F811
    with pytest.raises(ReredactError):
        reredact_thread(pg["owner"], "th_sans_locataire")
    with pytest.raises(ReredactError):
        reredact_thread(pg["owner"], scoped_thread_id(A, "inconnu"))
