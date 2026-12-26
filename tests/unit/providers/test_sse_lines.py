"""Lecture SSE en octets (providers/sse.py) : un delta qui porte U+2028, U+2029 ou U+0085 BRUT n'est plus perdu (22.12.2026,
« mots collés » : httpx.iter_lines coupait la ligne comme str.splitlines, les deux moitiés n'étaient plus du JSON, le delta
entier était jeté sans trace)."""
from __future__ import annotations

import json
import logging

import httpx
import pytest

from nokker.providers.anthropic import AnthropicProvider
from nokker.providers.sokkan import SokkanProvider
from nokker.providers.sse import sse_lines


def _chunk(content, **extra):
    return "data: " + json.dumps({"choices": [{"index": 0, "delta": {"content": content}, **extra}]}, ensure_ascii=False)


def _body(contents, tail=()):
    lines = []
    for c in contents:
        lines += [_chunk(c), ""]
    lines += list(tail) + ["data: " + json.dumps({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}), "data: [DONE]", ""]
    return "\n".join(lines).encode("utf-8")


def _provider(body: bytes) -> SokkanProvider:
    p = SokkanProvider(base_url="http://stub/v1", api_key="x", model="stub")
    p._client = httpx.Client(transport=httpx.MockTransport(
        lambda req: httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})))
    return p


def _run(body: bytes):
    p = _provider(body)
    pieces: list[str] = []
    data = p._stream_once({"model": "stub", "stream": True}, {}, pieces.append)
    return p, data["choices"][0]["message"]["content"], pieces


@pytest.mark.parametrize("sep", [" ", " ", "\u0085"])
def test_a_delta_with_a_unicode_line_separator_is_kept_whole(sep):
    p, text, pieces = _run(_body(["avant", sep, "après", f" milieu{sep}fin"]))
    assert text == f"avant{sep}après milieu{sep}fin" and "".join(pieces) == text


def test_a_delta_that_is_only_a_separator_is_not_lost():
    _p, text, _ = _run(_body(["a", " ", "b"]))
    assert text == "a b"


def test_control_characters_escaped_by_json_are_unaffected():
    _p, text, _ = _run(_body(["x\x0b", "y\x0c", "z\x1c"]))
    assert text == "x\x0by\x0cz\x1c"


def test_crlf_and_lf_streams_give_the_same_text():
    lf = _body(["un", " deux", " trois"])
    crlf = lf.replace(b"\n", b"\r\n")
    assert _run(lf)[1] == _run(crlf)[1] == "un deux trois"


def test_multibyte_text_is_never_cut_whatever_the_network_chunking():
    body = _body(["é à ü 日本語 🙂 ", "suite"])

    class Slow(httpx.SyncByteStream):
        def __iter__(self):
            for i in range(len(body)):  # un octet à la fois : coupe au milieu des caractères multi-octets
                yield body[i:i + 1]

    p = SokkanProvider(base_url="http://stub/v1", api_key="x", model="stub")
    p._client = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, stream=Slow())))
    data = p._stream_once({"model": "stub", "stream": True}, {}, lambda s: None)
    assert data["choices"][0]["message"]["content"] == "é à ü 日本語 🙂 suite"


def test_a_truncated_json_chunk_is_counted_and_logged_never_silent(caplog):
    broken = 'data: {"choices": [{"index": 0, "delta": {"content": " perdu'
    with caplog.at_level(logging.WARNING, logger="nokker.providers.sse"):
        p, text, _ = _run(_body(["un", " deux"], tail=[broken, broken]))
    assert text == "un deux" and p.dropped_chunks == 2
    msg = " ".join(r.getMessage() for r in caplog.records)
    assert "2 chunk(s) SSE illisible(s)" in msg and "perdu" not in msg  # le nombre et les octets, jamais le contenu


def test_a_clean_stream_logs_nothing_and_counts_zero(caplog):
    with caplog.at_level(logging.WARNING, logger="nokker.providers.sse"):
        p, text, _ = _run(_body(["a", "b"]))
    assert text == "ab" and p.dropped_chunks == 0 and not caplog.records


def test_sse_lines_splits_only_on_lf_and_strips_the_final_cr():
    class R:
        def iter_bytes(self):
            yield b"a\r\nb\xe2\x80"
            yield b"\xa8c\nd"

    assert list(sse_lines(R())) == ["a", "b c", "d"]


def test_the_anthropic_stream_keeps_a_delta_with_a_separator_too():
    def ev(**e):
        return "data: " + json.dumps(e, ensure_ascii=False)

    body = "\n".join([
        ev(type="message_start", message={"id": "m", "model": "claude", "usage": {"input_tokens": 1, "output_tokens": 0}}), "",
        ev(type="content_block_start", index=0, content_block={"type": "text", "text": ""}), "",
        ev(type="content_block_delta", index=0, delta={"type": "text_delta", "text": "avant après"}), "",
        ev(type="content_block_stop", index=0), "",
        ev(type="message_delta", delta={"stop_reason": "end_turn"}, usage={"output_tokens": 2}), "",
        ev(type="message_stop"), ""]).encode("utf-8")
    p = AnthropicProvider(base_url="http://stub", api_key="x", model="claude")
    p._client = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, content=body)))
    pieces: list[str] = []
    data = p._stream_messages({"model": "claude", "stream": True}, {}, pieces.append, None, httpx.Timeout(5))
    assert "avant après" in json.dumps(data, ensure_ascii=False)
