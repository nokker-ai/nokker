"""Garde « image illisible » : trop petite (les DEUX côtés < 32 px) ou en-tête cassé → jamais envoyée, note gelée au modèle, un
événement `attachment.skipped` PAR raison (tour mixte compris)."""
from __future__ import annotations

import hashlib
import json

import pytest

from nokker.core.turn import TurnInput
from nokker.images import ImageStore, RawImage, materialize
from nokker.images.render import (
    REASON_NO_VISION, REASON_TOO_SMALL, REASON_UNREADABLE, TOO_SMALL_NOTE, UNREADABLE_NOTE,
)
from tests.unit.images.test_images import Notices, _kernel, png


def _fp(head_tail) -> str:
    return hashlib.sha256(json.dumps({"fr": list(head_tail)}, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def test_frozen_notes():
    assert _fp(TOO_SMALL_NOTE) == "886b3984dc19a7d8ccd9f23683f24d98e8461b035bdb276f71b6e573a2ff5380"
    assert _fp(UNREADABLE_NOTE) == "4871d01502ddb76c2e0ba0caf44c1d11cd90ce99282e6cffa240f7c06cac3694"


def _msgs(store, *images):
    parts = [{"type": "text", "text": "que vois-tu ?"}]
    for data, name in images:
        ref = store.put("th", RawImage(data, "image/png", name))
        parts.append({"type": "nokker_image", "sha256": ref.sha256, "media_type": "image/png", "name": name})
    return [{"role": "user", "content": parts}]


@pytest.mark.parametrize("w,h,sent", [(8, 8, False), (31, 31, False), (31, 1, False), (32, 32, True), (600, 24, True),
                                      (24, 600, True), (64, 64, True)])
def test_only_images_with_both_sides_under_32_are_held_back(tmp_path, w, h, sent):
    store = ImageStore(tmp_path)
    unread: dict[str, int] = {}
    out, skipped = materialize(_msgs(store, (png(w=w, h=h), "c.png")), vision=True, blobs=store, thread_id="th", unread=unread)
    assert skipped == 0  # `skipped` reste le compte « sans vision » d'avant
    part = out[0]["content"][1] if isinstance(out[0]["content"], list) else None
    if sent:
        assert part["type"] == "image_url" and unread == {}
    else:
        assert unread == {REASON_TOO_SMALL: 1} and "base64" not in json.dumps(out)
        head, tail = TOO_SMALL_NOTE
        assert out[0]["content"] == "que vois-tu ?\n\n" + head + " — c.png" + tail


def test_a_broken_header_is_unreadable_and_names_the_file(tmp_path):
    store = ImageStore(tmp_path)
    broken = png(w=64, h=64)[:20]  # coupé avant IHDR complet : octets magiques corrects, en-tête illisible
    unread: dict[str, int] = {}
    out, _ = materialize(_msgs(store, (broken, "x.png")), vision=True, blobs=store, thread_id="th", unread=unread)
    head, tail = UNREADABLE_NOTE
    assert unread == {REASON_UNREADABLE: 1} and out[0]["content"].endswith(head + " — x.png" + tail)


def test_no_vision_is_still_counted_and_listed(tmp_path):
    store = ImageStore(tmp_path)
    unread: dict[str, int] = {}
    _, skipped = materialize(_msgs(store, (png(), "a.png")), vision=False, blobs=store, thread_id="th", unread=unread)
    assert skipped == 1 and unread == {REASON_NO_VISION: 1}


def test_a_mixed_turn_emits_one_event_per_reason_with_its_own_count(tmp_path):
    obs = Notices()
    k, prov, store = _kernel(tmp_path, vision=True, observer=obs)
    refs = [store.put("th", RawImage(png(w=8, h=8), "image/png", "a.png")),
            store.put("th", RawImage(png(w=9, h=9, rgb=(0, 0, 255)), "image/png", "b.png")),
            store.put("th", RawImage(png(w=64, h=64)[:20], "image/png", "c.png")),
            store.put("th", RawImage(png(w=600, h=24), "image/png", "d.png"))]
    turn = k.run_turn(TurnInput(thread_id="th", user_text="regarde", images=refs))
    assert sorted(obs.got) == [("th", 1, "unreadable"), ("th", 2, "too_small")]
    sent = json.dumps(prov.seen[0], ensure_ascii=False)
    assert sent.count("data:image") == 1 and "trop petite" in sent and "illisible ou abîmé" in sent  # seule la 600 × 24 part
    assert {v.rule for v in turn.verdicts if v.rule.startswith("images:")} == {"images:too_small", "images:unreadable"}


def test_a_turn_with_no_vision_images_and_small_ones_keeps_their_reasons_apart(tmp_path):
    obs = Notices()
    k, _, store = _kernel(tmp_path, vision=False, observer=obs)
    ref = store.put("th", RawImage(png(w=8, h=8), "image/png", "a.png"))
    k.run_turn(TurnInput(thread_id="th", user_text="regarde", images=[ref]))
    assert obs.got == [("th", 1, "no_vision")]  # sans vision : la raison est « sans vision », jamais « trop petite »
