"""Nom de passerelle choisi par le compte (docs/GATEWAY.md §4.1, 06.12) : nom par défaut LISIBLE (prénom du compte + 4 caractères,
jamais un hex ni un mot réservé), renommage validé (forme du relais, réservés APPLIQUÉS, unicité sans tenir compte de la casse,
5 par jour et par compte), l'ancien nom cesse de répondre, la liste porte l'état (`online`, `url`, `name_is_default`)."""
from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from nokker.api.server import make_handler
from nokker.cloud import http as cloud_http
from nokker.cloud.gateway_auth import GatewayAuth
from nokker.cloud.http import CloudLink
from nokker.cloud.link import (RESERVED_NAMES, GatewayNameError, LinkService, Signer, check_gateway_name,
                               default_gateway_name)
from tests.unit.api.test_server import make_kernel

DAY = 86400.0


def link(svc, account, tenant, machine="atelier", first_name=""):
    d = svc.device(machine)
    out = svc.approve(d["user_code"], account, tenant, first_name=first_name)
    return svc.machine_of(account, out["machine_id"])


def test_default_name_is_readable_from_the_first_name_not_a_reserved_word_or_a_hex():
    svc = LinkService()
    m = link(svc, "us_n", "tn_n", machine="1e53b57a6f31", first_name="Alex")
    assert m.name.startswith("alex-") and len(m.name) == len("alex-") + 4 and m.host == f"{m.name}.nokker.app"
    assert m.name == m.name.lower() and check_gateway_name(m.name) == m.name
    # sans prénom : le nom déclaré s'il est lisible (comportement d'avant), un nom neutre si c'est un hex de conteneur
    assert link(svc, "us_a", "tn_a", machine="atelier").name == "atelier"
    hexed = link(svc, "us_b", "tn_b", machine="a1b2c3d4e5f6")
    assert hexed.name.startswith("machine-") and len(hexed.name) == len("machine-") + 4
    # un prénom qui est un mot réservé ne donne jamais un nom réservé
    assert default_gateway_name("Admin", lambda n: False).startswith("admin-")
    assert default_gateway_name("Admin", lambda n: False) not in RESERVED_NAMES


@pytest.mark.parametrize("bad, code", [
    ("ab", "name_invalid"), ("x" * 31, "name_invalid"), ("-alex", "name_invalid"), ("alex-", "name_invalid"),
    ("ni--ck", "name_invalid"), ("Alex Martin", "name_invalid"), ("né-pierre", "name_invalid"), ("alex_1", "name_invalid"),
    ("www", "name_reserved"), ("relay", "name_reserved"), ("API", "name_reserved"), ("nokker-test", "name_reserved"),
    ("nokker", "name_reserved"), ("login", "name_reserved"), ("support", "name_reserved"), ("app", "name_reserved"),
])
def test_names_outside_the_relay_form_or_reserved_are_refused_never_silently_corrected(bad, code):
    with pytest.raises(GatewayNameError) as e:
        check_gateway_name(bad)
    assert e.value.code == code


def test_rename_changes_the_host_frees_the_old_one_and_the_old_name_answers_nothing():
    svc = LinkService()
    m = link(svc, "us_n", "tn_n", first_name="Alex")
    old_host = m.host
    out = svc.rename_machine("us_n", m.id, "  Alex-Pro  ", ip="198.51.100.4")
    assert out["name"] == "alex-pro" and out["host"] == "alex-pro.nokker.app" and out["previous_host"] == old_host
    assert svc.store.by_host(old_host) is None  # l'ancien nom ne résout plus
    assert svc.store.by_host("alex-pro.nokker.app").id == m.id
    assert svc.machine_of("us_n", m.id).name == "alex-pro"
    other = link(svc, "us_o", "tn_o", machine="bureau")
    assert svc.rename_machine("us_o", other.id, "alex-pro-2")["host"] == "alex-pro-2.nokker.app"


def test_rename_is_unique_across_accounts_ignoring_case_and_never_says_to_whom():
    svc = LinkService()
    a, b = link(svc, "us_a", "tn_a", machine="atelier"), link(svc, "us_b", "tn_b", machine="bureau")
    with pytest.raises(GatewayNameError) as e:
        svc.rename_machine("us_b", b.id, "ATELIER")
    assert e.value.code == "name_taken" and "us_a" not in str(e.value) and "tn_a" not in str(e.value)
    svc.revoke_machine("us_a", a.id)
    with pytest.raises(GatewayNameError) as e2:  # décision dev 06.12 : un nom révoqué n'est JAMAIS réattribué (anciens liens partagés)
        svc.rename_machine("us_b", b.id, "atelier")
    assert e2.value.code == "name_taken"


def test_rename_refuses_another_accounts_machine_and_phones():
    svc = LinkService()
    m = link(svc, "us_n", "tn_n")
    assert svc.rename_machine("us_autre", m.id, "mon-nom") is None  # 404 côté route
    phone, _tok = svc.add_phone("us_n", "tn_n", "Pixel")
    assert svc.rename_machine("us_n", phone.id, "mon-pixel") is None  # un nœud téléphone n'a pas de nom de passerelle


def test_five_renames_a_day_per_account_then_a_rate_error_and_the_day_after_it_resets():
    t = [1_800_000_000.0]
    svc = LinkService(clock=lambda: t[0])
    m = link(svc, "us_n", "tn_n")
    for i in range(5):
        svc.rename_machine("us_n", m.id, f"nom-{i}x")
    with pytest.raises(GatewayNameError) as e:
        svc.rename_machine("us_n", m.id, "sixieme")
    assert e.value.code == "rate"
    t[0] += DAY + 1
    assert svc.rename_machine("us_n", m.id, "sixieme")["name"] == "sixieme"
    assert len(svc.machine_of("us_n", m.id).renames) == 6  # journal : ancien, nouveau, IP, heure


def test_name_is_default_until_the_account_chooses_one():
    svc = LinkService()
    m = link(svc, "us_n", "tn_n", first_name="Alex")
    assert svc.machine_of("us_n", m.id).name_is_default is True
    svc.rename_machine("us_n", m.id, "mon-atelier")
    assert svc.machine_of("us_n", m.id).name_is_default is False


# ═════════════════════════════ routes ═════════════════════════════

SESS = {"Bearer sess-alex": "us_n", "Bearer sess-eve": "us_e"}
TENANTS = {"us_n": "tn_n", "us_e": "tn_e"}


@pytest.fixture
def cloud():
    links = LinkService()
    signer = Signer.generate()
    c = CloudLink(links=links, signer=signer, identity=lambda h: SESS.get(h.headers.get("Authorization", "")),
                  tenant_of=TENANTS.get, router_base="http://127.0.0.1:9/v1", router_key=lambda: "x",
                  gateway_auth=GatewayAuth(links=links, signer=signer))
    cloud_http.configure(c)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(make_kernel(), {}))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd.server_address[1], links
    cloud_http.configure(None)
    httpd.shutdown()


def call(port, method, path, body=None, sess="alex"):
    headers = {"Content-Type": "application/json", "CF-Connecting-IP": "198.51.100.1"}
    if sess:
        headers["Authorization"] = f"Bearer sess-{sess}"
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers=headers, method=method,
                                 data=json.dumps(body).encode() if body is not None else None)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def test_list_carries_online_url_and_name_is_default_and_rename_route_answers_the_contract(cloud):
    port, links = cloud
    m = link(links, "us_n", "tn_n", first_name="Alex")
    st, body = call(port, "GET", "/v1/link/machines")
    row = body["machines"][0]
    assert st == 200 and row["url"] == f"https://{m.name}.nokker.app" and row["name_is_default"] is True and row["online"] is False
    links.touch(m, 1_800_000_000.0) if hasattr(links, "touch") else None
    st, out = call(port, "POST", f"/v1/link/machines/{m.id}/rename", {"name": "Mon-Atelier"})
    assert st == 200 and out["name"] == "mon-atelier" and out["url"] == "https://mon-atelier.nokker.app" and out["previous_host"].startswith("alex-")
    assert call(port, "POST", f"/v1/link/machines/{m.id}/rename", {"name": "www"})[1]["error"]["code"] == "name_reserved"
    st, err = call(port, "POST", f"/v1/link/machines/{m.id}/rename", {"name": "no tiret"})
    assert st == 400 and err["error"]["code"] == "name_invalid"
    other = link(links, "us_e", "tn_e", machine="bureau")
    st, err = call(port, "POST", f"/v1/link/machines/{other.id}/rename", {"name": "mon-atelier"}, sess="eve")
    assert st == 409 and err["error"]["code"] == "name_taken"
    assert call(port, "POST", f"/v1/link/machines/{m.id}/rename", {"name": "autre"}, sess="eve")[0] == 404  # machine d'un autre compte
    assert call(port, "POST", f"/v1/link/machines/{m.id}/rename", {"name": "autre"}, sess=None)[0] == 401
    row = call(port, "GET", "/v1/link/machines")[1]["machines"][0]
    assert row["name_is_default"] is False and row["host"] == "mon-atelier.nokker.app"
