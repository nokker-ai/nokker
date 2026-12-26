"""P-DEL-1 (docs/PROMISES.md) sur un vrai Postgres : la file des suppressions confirmées est traitée EN ENTIER à chaque passage de
`nokker erase --pending`, quel que soit l'âge de la demande (le CronJob `nokker-account-erase` « 17 * * * * » tient le délai de 24 h : une
demande plus vieille ne reste jamais en attente). Ignoré sans `NOKKER_TEST_PG_DSN`."""
from __future__ import annotations

import psycopg
import pytest

from tests.integration.test_rls import A, B, pg, requires_pg  # noqa: F401  (pg : fixture)

pytestmark = pytest.mark.integration


@requires_pg
def test_pending_deletions_returns_every_confirmed_request_whatever_its_age_in_request_order(pg):  # noqa: F811
    from nokker.admin.erase import pending_deletions

    with psycopg.connect(pg["su"], autocommit=True) as conn:
        conn.execute("INSERT INTO account_deletions (account_id, tenant_id, approval_id, requested_at) VALUES "
                     "('us_vieux', %s, 'ap_1', now() - interval '400 days'), "
                     "('us_hier', %s, 'ap_2', now() - interval '30 hours'), "
                     "('us_recent', %s, 'ap_3', now() - interval '1 minute')", (A, B, A))
    assert pending_deletions(pg["owner"]) == ["us_vieux", "us_hier", "us_recent"]  # tout, du plus ancien au plus récent
