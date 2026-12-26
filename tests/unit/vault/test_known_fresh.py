"""Le coffre distant (OpenBao) ne se sert jamais périmé à un tour (9.48.1).

Une valeur ajoutée au coffre par un autre processus est connue dès le tour suivant. Règle : à l'échéance la relecture est
SYNCHRONE et bornée ;
si elle échoue, le tour s'arrête avec la phrase gelée, avant tout appel au modèle, le message de la personne gardé."""
from __future__ import annotations

import hashlib
import json
import time
import types

import pytest

from nokker.core import person_texts as ptx
from nokker.qa import secrets as sec
from nokker.secrets import vault as vault_mod
from nokker.secrets.base import SecretsError
from nokker.secrets.vault import VaultKnownSecrets, VaultNotFresh

FROZEN = "cd2adb32456d7a0a7acbb01c969bcaeb63c45c7ebe3b75ff3ed6e249d4deaf06"


class FakeBao:
    """Coffre distant : `kind == "openbao"`, aucun tampon (`stamp`), valeurs modifiables par « un autre processus »."""

    scope = "user"
    kind = "openbao"

    def __init__(self) -> None:
        self.data: dict[str, str] = {"BASE": "base-secret-0000AAAA"}
        self.down = False
        self.latency = 0.0
        self.reads = 0

    def values(self):
        self.reads += 1
        if self.latency:
            time.sleep(self.latency)
        if self.down:
            raise SecretsError("OpenBao injoignable (test)")
        return list(self.data.items())


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def monotonic(self) -> float:
        return self.t


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(vault_mod, "time", types.SimpleNamespace(monotonic=c.monotonic))
    return c


def _mask(known, text):
    return sec.redact(text, known).text


def test_frozen_text_hash():
    assert hashlib.sha256(json.dumps(dict(ptx.VAULT_UNAVAILABLE), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest() == FROZEN
    assert set(ptx.VAULT_UNAVAILABLE) == {"fr", "en", "de", "it"}


@pytest.mark.parametrize("calm", [35 + 5 * i for i in range(20)])  # 20 rejeux, calme de 35 à 130 s
def test_value_written_by_another_process_is_masked_at_the_next_turn_after_calm(clock, calm):
    bao = FakeBao()
    known = VaultKnownSecrets([bao], ttl_s=30.0)
    assert "base-secret" not in _mask(known, "base-secret-0000AAAA")  # le noyau a chargé
    bao.data["PAR_CLI"] = "externe-secret-9876ZZZZ"  # `secret set` dans un autre processus
    clock.t += calm  # le noyau est calme
    text = "poignée externe-secret-9876ZZZZ et séparée e x t e r n e - s e c r e t - 9 8 7 6 Z Z Z Z"
    out = _mask(known, text)  # le PREMIER tour qui suit
    assert "externe-secret" not in out and "9876ZZZZ" not in out
    assert "e x t e r n e" not in out


def test_rotation_masks_the_old_and_the_new_value(clock):
    bao = FakeBao()
    known = VaultKnownSecrets([bao], ttl_s=30.0)
    _mask(known, "x")
    bao.data["BASE"] = "rotated-secret-1111BBBB"  # la valeur de BASE change
    clock.t += 60
    out = _mask(known, "base-secret-0000AAAA / rotated-secret-1111BBBB / r o t a t e d - s e c r e t - 1 1 1 1 B B B B")
    assert "base-secret" not in out and "rotated-secret" not in out and "r o t a t e d" not in out


def test_slow_vault_is_waited_for_not_skipped(clock):
    bao = FakeBao()
    known = VaultKnownSecrets([bao], ttl_s=30.0)
    _mask(known, "x")
    bao.data["LENT"] = "lent-secret-5555CCCC"
    bao.latency = 0.3  # latence injectée
    clock.t += 90
    t0 = time.perf_counter()
    out = _mask(known, "lent-secret-5555CCCC")
    assert time.perf_counter() - t0 >= 0.3  # le tour a attendu
    assert "lent-secret" not in out


def test_cut_vault_raises_and_never_serves_the_old_set(clock):
    bao = FakeBao()
    known = VaultKnownSecrets([bao], ttl_s=30.0)
    _mask(known, "x")
    bao.down = True
    clock.t += 90
    with pytest.raises(VaultNotFresh):
        sec.redact("quoi que ce soit", known)
    with pytest.raises(VaultNotFresh):  # le tour suivant réessaie tout de suite : pas d'échéance neuve sur un échec
        sec.redact("quoi que ce soit", known)
    bao.down = False
    assert "base-secret" not in _mask(known, "base-secret-0000AAAA")  # revenu : tout repart


def test_remote_vault_down_at_first_load_raises(clock):
    bao = FakeBao()
    bao.down = True
    with pytest.raises(VaultNotFresh):
        VaultKnownSecrets([bao], ttl_s=30.0).refresh()


def test_file_vault_never_stops_the_turn(clock):
    """Le coffre FICHIER (local, surveillé) garde son comportement : scellé ou sans clé = un avis, jamais un arrêt."""
    class Sealed:
        scope = "user"
        kind = "file"

        def stamp(self):
            return 1

        def values(self):
            raise SecretsError("coffre scellé", "sealed")

    known = VaultKnownSecrets([Sealed()], ttl_s=30.0)
    known.refresh()
    clock.t += 90
    known.refresh()


def test_a_single_waiting_turn_does_not_let_a_second_one_go_on_the_old_set(clock):
    import threading

    bao = FakeBao()
    known = VaultKnownSecrets([bao], ttl_s=30.0)
    _mask(known, "x")
    bao.data["DEUX"] = "deux-secret-7777DDDD"
    bao.latency = 0.3
    clock.t += 90
    outs = []
    ths = [threading.Thread(target=lambda: outs.append(_mask(known, "deux-secret-7777DDDD"))) for _ in range(2)]
    for t in ths:
        t.start()
    for t in ths:
        t.join(10)
    assert len(outs) == 2 and all("deux-secret" not in o for o in outs)


# ── le tour : arrêt avant tout appel au modèle ──

def _kernel(vault):
    from nokker.core.loop import Kernel
    from nokker.core.turn import Message, Tier
    from tests.unit.test_loop_contract import Ctx, Esc, GatesFake, Inv, LedgerFake, Mem, Pol, ScriptedProvider, StoreFake, Tools

    class WireInv(Inv):
        def redact_context(self, messages):
            known = vault
            known.items_by_length_desc()  # lève VaultNotFresh si le coffre n'a pas été relu
            return [{**m, "content": sec.redact(m["content"], known).text} if isinstance(m.get("content"), str) else m for m in messages]

    inv = WireInv()
    ship = ScriptedProvider([Message("assistant", "ok")])
    store = StoreFake()
    k = Kernel(store=store, context=Ctx(), memory=Mem(), invariants=inv, gates=GatesFake(inv), escalator=Esc(), policy=Pol(),
               providers={Tier.SHIP: ship, Tier.DEEP: ScriptedProvider([])}, tools=Tools(), ledger=LedgerFake())
    return k, ship, store


def test_turn_stops_before_any_model_call_and_keeps_the_message(clock):
    from nokker.core.turn import TurnInput

    bao = FakeBao()
    known = VaultKnownSecrets([bao], ttl_s=30.0)
    known.refresh()
    k, ship, store = _kernel(known)
    bao.down = True
    clock.t += 90
    turn = k.run_turn(TurnInput("t1", "mon message important"))
    assert ship.seen == []  # ZÉRO requête vers le fournisseur
    assert turn.failure and turn.failure["code"] == "vault_not_fresh"
    assert turn.failure["person_message"] == ptx.VAULT_UNAVAILABLE["fr"]
    assert turn.reply == ptx.VAULT_UNAVAILABLE["fr"]
    hist = store.history("t1")
    assert len(hist) == 1 and hist[0].input.text == "mon message important"  # gardé, une seule fois
    bao.down = False
    again = k.run_turn(TurnInput("t1", "mon message important"))  # rejouable
    assert ship.seen and again.reply == "ok" and again.failure is None


def test_vault_not_fresh_rule_label_is_frozen():
    from nokker.approvals.rule_labels import LANGS, rule_label, rule_labels

    labels = rule_labels("vault:not_fresh")
    assert set(labels) == set(LANGS)
    got = hashlib.sha256(json.dumps(dict(labels), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
    assert got == "e438f9a8ccd2f7ecaca836b74293f878b9593342eb4a74fd22dea29935424def"
    assert rule_label("vault:not_fresh", "fr") == "Coffre pas relu à temps : rien envoyé"
