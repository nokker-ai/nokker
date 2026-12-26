"""Tests d'acceptation des promesses publiques sur le noyau de test (cible « core » de docs/PROMISES.md). Un test = une promesse (id dans le nom)."""
from __future__ import annotations

import re

from nokker.billing.plans import DEFAULT_PLANS
from nokker.promises import registry as R

TARIFS = R.normalize(R.read_source("main:site/content/pricing.py") or "")  # source des pages tarifs : main (site/content), pas la copie générée


def _quota_on_page(daily: int, weekly: int) -> bool:
    return f"{daily} tours par jour, {weekly} par semaine" in TARIFS


def test_P_PRC_1_solo_quota_is_the_one_the_tarifs_page_announces():
    """« Inférence incluse : 40 tours par jour, 200 par semaine » : le plan Solo du noyau vaut ces chiffres, et la page les affiche."""
    q = DEFAULT_PLANS["solo"].caps
    assert (q["turns_per_day"], q["turns_per_week"]) == (40, 200)
    assert _quota_on_page(40, 200)


def test_P_PRC_2_the_family_plans_seat_six_members_payer_included_and_quotas_match_the_page():
    """« Jusqu'à 6 membres, payeur compris » ; Famille 110/550 et Large 230/1150 comme la page."""
    for name, (d, w) in {"famille": (110, 550), "large": (230, 1150)}.items():
        q = DEFAULT_PLANS[name].caps
        assert q["household_members"] == 6 and (q["turns_per_day"], q["turns_per_week"]) == (d, w), name
        assert _quota_on_page(d, w), name
    assert "jusqu'à 6 membres, payeur compris" in TARIFS


def test_registry_checks_point_to_existing_tests():
    """Une promesse `checked` désigne un test qui EXISTE (fichier et nom) : un renommage casse ici, pas en silence."""
    for p in R.parse():
        if p.state != "checked":
            continue
        path, _, name = p.check.partition("::")
        src = (R.ROOT / path).read_text(encoding="utf-8")
        assert re.search(rf"^def {re.escape(name)}\(", src, re.M), f"{p.id} : test introuvable : {p.check}"
