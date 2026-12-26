"""Drapeau `house_room` : éteint (défaut), rien ne change — ni route, ni outil, ni texte vu par le modèle (scène
rejouée octet pour octet) ; allumé sans foyer : éteint ; allumé avec foyer : routes, `ask_house` pour les membres."""
from __future__ import annotations

from types import SimpleNamespace

from nokker.api import server
from nokker.config import NokkerConfig
from nokker.core.turn import TurnInput
from nokker.house import http as house_http
from nokker.house.room import AskHouseSource, HouseRoom
from nokker.household import http as household_http
from nokker.tenancy.context import scoped_thread_id, tenant_scope
from tests.unit.house.conftest import make_world


def _scene(tmp_path, *, configure: bool) -> list:
    w = make_world(tmp_path)
    w.brain.plan["web"] = [("tool", "mail_perso", {}), ("text", "Voilà ton courrier.")]
    if configure:
        household_http.configure(w.hh)
        try:
            assert server.configure_house_room(NokkerConfig(), w.kernel, None) is None
        finally:
            household_http.configure(None)
    with tenant_scope(w.adult.tenant_id):
        w.kernel.run_turn(TurnInput(thread_id=scoped_thread_id(w.adult.tenant_id, "th"), user_text="mon courrier ?",
                                    channel="web", sender=w.adult.account_id))
    return w.brain.seen


def test_flag_off_by_default_and_model_sees_the_same_bytes(tmp_path):
    assert NokkerConfig().house_room is False and NokkerConfig().house_room_settings is None
    assert _scene(tmp_path, configure=False) == _scene(tmp_path, configure=True)
    assert not house_http.enabled()


def test_flag_on_without_household_stays_off():
    kernel = SimpleNamespace(tools=SimpleNamespace(tester_sources=[], refresh=lambda: None))
    household_http.configure(None)
    assert server.configure_house_room(NokkerConfig(house_room=True), kernel, None) is None
    assert kernel.tools.tester_sources == [] and not house_http.enabled()


def test_flag_on_with_household_adds_routes_and_ask_house(tmp_path):
    w = make_world(tmp_path)
    kernel = SimpleNamespace(tools=SimpleNamespace(tester_sources=[], refresh=lambda: None), invariants=w.kernel.invariants)
    household_http.configure(w.hh)
    try:
        room = server.configure_house_room(NokkerConfig(house_room=True), kernel, None)
        assert isinstance(room, HouseRoom) and house_http.enabled()
        (src,) = kernel.tools.tester_sources
        assert isinstance(src, AskHouseSource)
        assert src.available_for(w.adult.tenant_id) and not src.available_for(w.lone.tenant_id)
        assert room.providers == {}  # aucun chantier de la maison branché : agents indisponibles, sauf intendant
        with tenant_scope(w.adult.tenant_id):
            view = room.view(w.adult.account_id)
        assert {a["slug"]: a["available"] for a in view["agents"]} == {
            "intendant": True, "maison": False, "courrier": False, "veille": False, "agenda": False, "memoire": True}
        # « indisponible » sans raison n'est pas acceptable : chaque agent éteint dit POURQUOI et quoi faire (06.12)
        reasons = {a["slug"]: a.get("unavailable_reason") for a in view["agents"]}
        assert reasons == {"intendant": None, "memoire": None, "maison": "needs_machine", "veille": "needs_machine",
                           "courrier": "not_yet", "agenda": "needs_family_calendar"}
        hints = {a["slug"]: a.get("unavailable_hint") for a in view["agents"]}
        assert hints["intendant"] is None and hints["memoire"] is None
        assert hints["maison"]["fr"] == "relie une machine Lokkal avec Home Assistant"
        assert hints["courrier"]["fr"] == "le courrier du foyer arrive, partage d'abord des papiers"  # sans date promise
        assert all(h["fr"] and h["en"] for h in hints.values() if h)
    finally:
        household_http.configure(None)
        house_http.configure(None)


def test_train_registers_the_merged_house_providers_only():
    """Intégration (train 0311) : une ligne par chantier de la maison fusionné — maison (home-assistant), veille
    (home-watch) ; courrier, mémoire et agenda sans fournisseur. Rien sans source construite."""
    from types import SimpleNamespace

    from nokker.api.server import house_room_on, register_house_providers
    from nokker.house import providers

    home, watch, agenda = object(), object(), object()
    try:
        register_house_providers(home=home, home_watch=watch)
        assert providers.providers_for(None, None) == {"maison": home, "veille": watch}
        # Agenda = le calendrier familial (family_calendar) : fournisseur seulement quand sa source existe
        register_house_providers(home=home, home_watch=watch, family_calendar=agenda)
        assert providers.providers_for(None, None) == {"maison": home, "veille": watch, "agenda": agenda}
        # Courrier = les papiers partagés au foyer (lecture seule) : fournisseur seulement quand les papiers sont allumés
        courrier = object()
        register_house_providers(home=home, home_watch=watch, family_calendar=agenda, paper_room=courrier)
        assert providers.providers_for(None, None) == {"maison": home, "veille": watch, "agenda": agenda, "courrier": courrier}
        register_house_providers()
        assert providers.providers_for(None, None) == {}
    finally:
        providers.clear()
    assert not house_room_on(SimpleNamespace(house_room=True, household=False))
    assert not house_room_on(SimpleNamespace(house_room=False, household=True))
    assert house_room_on(SimpleNamespace(house_room=True, household=True))


def test_agenda_becomes_available_when_the_family_calendar_source_exists(tmp_path):
    from nokker.api.server import register_house_providers
    from nokker.house import providers

    w = make_world(tmp_path)
    kernel = SimpleNamespace(tools=SimpleNamespace(tester_sources=[], refresh=lambda: None), invariants=w.kernel.invariants)
    household_http.configure(w.hh)
    try:
        register_house_providers(family_calendar=lambda: object())  # la source existe (family_calendar allumé)
        room = server.configure_house_room(NokkerConfig(house_room=True), kernel, None)
        with tenant_scope(w.adult.tenant_id):
            view = room.view(w.adult.account_id)
        agenda = next(a for a in view["agents"] if a["slug"] == "agenda")
        assert agenda["available"] is True and agenda["unavailable_reason"] is None and agenda["unavailable_hint"] is None
        register_house_providers(family_calendar=lambda: None)  # drapeau éteint : la source est absente
        room = server.configure_house_room(NokkerConfig(house_room=True), kernel, None)
        with tenant_scope(w.adult.tenant_id):
            agenda = next(a for a in room.view(w.adult.account_id)["agents"] if a["slug"] == "agenda")
        assert agenda["available"] is False and agenda["unavailable_reason"] == "needs_family_calendar"
    finally:
        providers.clear()
        household_http.configure(None)
        house_http.configure(None)
