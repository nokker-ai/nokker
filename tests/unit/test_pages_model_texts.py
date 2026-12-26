"""Textes des pages vus du modèle (gelés) : empreintes, et le filtre fait ce que les textes promettent."""
from __future__ import annotations

import hashlib
import json

import pytest

from nokker.pages.sanitize import PAGE_FILE_ERROR, PAGE_TOOL_DESCRIPTION, inert_page
from nokker.pages.store import PageError, PageStore
from nokker.pages.tools import _SPEC


def _fp(text: str) -> str:
    return hashlib.sha256(json.dumps({"fr": text}, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def test_frozen_fingerprints_and_wiring():
    assert _fp(PAGE_TOOL_DESCRIPTION) == "e6ec94b380239efd17c4f56b323f465214d674d956a47f6113235e70ab323d37"
    assert _fp(PAGE_FILE_ERROR) == "a1f8c6642360cbcc7a0e62cc369005621f192592133879646d421ce355386727"
    assert _SPEC.description == PAGE_TOOL_DESCRIPTION
    with pytest.raises(PageError, match="seul fichier"):
        PageStore.check("x.txt", b"x")
    for old in ("JS", "relatifs seulement", "autre origine"):
        assert old not in PAGE_TOOL_DESCRIPTION + PAGE_FILE_ERROR


CONFORM = (b'<!doctype html><html><head><title>t</title><style>p{color:red}</style></head><body><h1 style="color:blue">T</h1>'
           b'<p>a <a href="#s">ancre</a> <a href="https://x.example/p">web</a></p>'
           b'<img alt="i" src="data:image/png;base64,iVBORw0KGgo="><section id="s">fin</section></body></html>')


def test_a_page_that_follows_the_text_crosses_the_filter_without_loss():
    out = inert_page(CONFORM)
    for keep in (b"<style>p{color:red}</style>", b'style="color:blue"', b'href="#s"', b'src="data:image/png;base64,iVBORw0KGgo="',
                 b'id="s"', b"<h1", b"<section"):
        assert keep in out, keep
    assert b"data-nokker-notice" not in out  # aucune ligne : rien n'a été retiré


@pytest.mark.parametrize("snippet,gone", [
    (b'<a href="autre.html">rel</a>', b'href="autre.html"'),
    (b'<svg width="9"><circle r="3"/></svg>', b"<svg"),
    (b'<canvas id="c"></canvas>', b"<canvas"),
    (b'<img alt="x" src="https://x.example/i.png">', b"https://x.example/i.png"),
    (b'<video src="v.mp4"></video><audio src="a.mp3"></audio>', b"<video"),
    (b"<form><input name=q></form>", b"<form"),
])
def test_what_the_text_forbids_is_exactly_what_the_filter_removes(snippet, gone):
    page = CONFORM.replace(b"</body>", snippet + b"</body>")
    out = inert_page(page)
    assert gone not in out
    for keep in (b"<style>p{color:red}</style>", b'href="#s"', b"data:image/png;base64,iVBORw0KGgo=", b"<h1"):
        assert keep in out, (snippet, keep)  # seul ce qui est interdit disparaît


def test_a_relative_link_loses_its_href_but_the_text_stays():
    out = inert_page(CONFORM.replace(b"</body>", b'<a href="autre.html">LIEN-TXT</a></body>'))
    assert b"LIEN-TXT" in out and b"autre.html" not in out
