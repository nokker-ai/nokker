"""Réacceptation des conditions sur le vrai `make_handler` : `GET /v1/terms` public, `GET /v1/account` (terms_current,
terms_outdated) et `POST /v1/account/terms` par la session du compte, dans son locataire."""
from __future__ import annotations

import hashlib
import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from nokker.approvals.memory import InMemoryApprovals
from nokker.onboarding import http as onboarding_http
from nokker.onboarding import terms
from nokker.onboarding.acceptances import MemoryAcceptances
from nokker.onboarding.front import MemoryFront
from nokker.onboarding.service import Onboarding
from nokker.tenancy.context import tenant_scope
from nokker.tenancy.store import MemoryTenancy


@pytest.fixture
def world():
    from nokker.api.server import make_handler
    from tests.unit.api.test_server import make_kernel
    from tests.unit.team.test_http import _session

    tenancy, approvals, acceptances = MemoryTenancy(), InMemoryApprovals(), MemoryAcceptances()
    onboarding_http.configure(Onboarding(MemoryFront({}), tenancy, approvals, acceptances))
    acc = tenancy.create_account("camille@example.org")
    with tenant_scope(acc.tenant_id):
        acceptances.record(acc.account_id, "inv-1", "f" * 64, "fr", "198.51.100.1")  # une version d'avant
    handler = make_handler(make_kernel(), {}, approvals=approvals, tenancy=tenancy, open_api=False,
                           internal_tenant=False)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    token = _session(approvals, acc.account_id)
    port = httpd.server_address[1]

    def call(method, path, body=None, auth=True):
        h = {"Content-Type": "application/json", **({"Authorization": f"Bearer {token}"} if auth else {})}
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method, headers=h,
                                     data=json.dumps(body).encode() if body is not None else None)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    yield call, acceptances, acc
    httpd.shutdown()
    onboarding_http.configure(None)


def test_reaccept_through_the_real_server(world):
    call, acceptances, acc = world
    st, t = call("GET", "/v1/terms?lang=fr", auth=False)
    assert st == 200 and t["version"] == hashlib.sha256(t["text"].encode()).hexdigest() == terms.load("fr").sha256
    st, me = call("GET", "/v1/account")
    assert st == 200 and me["terms_outdated"] is True and me["terms_current"]["version"] == t["version"]
    assert call("POST", "/v1/account/terms", {"version": "f" * 64}) == (409, {"error": "stale_version"})
    assert call("POST", "/v1/account/terms", {"version": t["version"]}, auth=False)[0] == 401
    st, out = call("POST", "/v1/account/terms", {"version": t["version"]})
    assert st == 200 and out["terms_outdated"] is False
    assert call("GET", "/v1/account")[1]["terms_outdated"] is False
    with tenant_scope(acc.tenant_id):
        assert [r["invitation_id"] for r in acceptances.for_account(acc.account_id)] == ["inv-1", None]


def test_the_registry_declares_the_current_version_so_a_changed_text_cannot_ship_without_its_entry():
    """Chaque changement des conditions entre dans terms/changes.json (sections, résumé fr/en) : sans cela, la bannière « Les conditions ont changé »
    n'aurait rien à dire. La dernière entrée porte les empreintes fr ET en du texte courant."""
    from nokker.onboarding import terms

    assert terms.current_declared()
    cur = terms.changes_since("0" * 64, "fr")  # version acceptée inconnue du registre : tous les changements connus
    assert cur[-1]["sections"] == ["5"] and "Suède et France" in cur[-1]["summary"] and "ElevenLabs" in cur[-1]["summary"]
    assert "Sweden and France" in terms.changes_since("0" * 64, "en")[-1]["summary"]
    assert terms.changes_since(terms.load("fr").sha256, "fr") == [] and terms.changes_since(terms.load("en").sha256, "en") == []  # déjà à jour


def test_get_account_tells_an_outdated_tester_what_changed_in_their_language_and_nothing_once_accepted():
    from nokker.onboarding import terms
    from nokker.onboarding.http import _terms_state

    acc = type("A", (), {"lang": "en"})()
    old = [{"terms_version_sha256": "1" * 64, "lang": "en"}]
    st = _terms_state(acc, old)
    assert st["terms_outdated"] is True and st["terms_current"]["version"] == terms.load("en").sha256
    assert st["terms_changes"][0]["sections"] == ["5"] and "Sweden and France" in st["terms_changes"][0]["summary"]
    fresh = [{"terms_version_sha256": terms.load("en").sha256, "lang": "en"}]
    st = _terms_state(acc, fresh)
    assert st["terms_outdated"] is False and "terms_changes" not in st
    assert "terms_changes" not in _terms_state(acc, [])  # compte sans aucune acceptation : rien à réaccepter


def test_an_editorial_correction_keeps_the_previous_acceptance_valid_but_new_acceptances_need_the_current_text():
    """07.12 : l'adresse du siège change dans § 1 (entrée `"editorial": true`). Qui avait accepté la version d'avant
    n'a rien à réaccepter (pas de bannière, voix gardée) ; une NOUVELLE acceptation ne vaut que pour le texte courant."""
    from nokker.onboarding import terms
    from nokker.onboarding.http import _terms_state

    entries = list(terms._changes())
    assert entries[-1].get("editorial") is True and entries[-1]["version"]["fr"] == terms.load("fr").sha256
    before = entries[-2]["version"]  # Version 4 du 06.12, avant la correction d'adresse
    acc = type("A", (), {"lang": "fr"})()
    for lang in ("fr", "en"):
        assert terms.still_accepted(before[lang]) and terms.lang_of_version(before[lang]) is None
        st = _terms_state(acc, [{"terms_version_sha256": before[lang], "lang": lang}])
        assert st["terms_outdated"] is False and "terms_changes" not in st
    older = entries[-3]["version"]["fr"] if len(entries) > 2 else "1" * 64  # avant un changement de FOND : à réaccepter
    assert not terms.still_accepted(older) and not terms.still_accepted("1" * 64)
    st = _terms_state(acc, [{"terms_version_sha256": "1" * 64, "lang": "fr"}])
    assert st["terms_outdated"] is True and all("adresse" not in c["summary"] for c in st["terms_changes"])
    assert "Cardinal-Journet 27" in terms.load("fr").text and "Riantbosson" not in terms.load("en").text
