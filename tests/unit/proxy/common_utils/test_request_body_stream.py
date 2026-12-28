import json
from collections.abc import Iterator
from typing import Final

import pytest

from litellm.proxy.common_utils.request_body_stream import (
    INLINE_REPLAY_THRESHOLD_BYTES,
    ReiterableJSONBody,
    ReplayableJSONBody,
    SyncReiterableJSONBody,
    ReplayBodyLimitExceeded,
    RequestBodySpool,
    aiter_json_bytes,
    bounded_json_dumps,
    iter_json_bytes,
    rewrite_top_level_string_member,
    scan_top_level_object,
)

_COMPLEX_VALUE: Final = {
    "model": "gpt-4.1-mini",
    "messages": [
        {"role": "system", "content": 'quote " and backslash \\ and unicode \u00e9\u6f22'},
        {"role": "user", "content": [{"type": "text", "text": "\U0001f600"}]},
    ],
    "nested": {"a": [{}, {"b": None}], "c": [1, 2.5, True, False]},
}


def test_iter_json_bytes_matches_json_dumps_in_bounded_chunks() -> None:
    chunks: Final = tuple(iter_json_bytes(_COMPLEX_VALUE, chunk_size=17))
    assert b"".join(chunks) == json.dumps(_COMPLEX_VALUE).encode("utf-8")
    assert all(len(chunk) <= 17 for chunk in chunks)


@pytest.mark.asyncio
async def test_aiter_json_bytes_matches_json_dumps() -> None:
    chunks: Final = [chunk async for chunk in aiter_json_bytes(_COMPLEX_VALUE, chunk_size=11)]
    assert b"".join(chunks) == json.dumps(_COMPLEX_VALUE).encode("utf-8")


def test_iter_json_bytes_matches_json_dumps_for_many_small_encoder_parts() -> None:
    value: Final = {"model": "gpt-4.1-mini", "parts": list(range(500)), "flags": [True, False, None] * 50}
    chunks: Final = tuple(iter_json_bytes(value, chunk_size=29))
    assert b"".join(chunks) == json.dumps(value).encode("utf-8")
    assert max(len(chunk) for chunk in chunks) <= 29


def test_iter_json_bytes_keeps_a_large_string_in_bounded_chunks() -> None:
    value: Final = {"model": "gpt-4.1-mini", "messages": [{"role": "user", "content": "x" * 10_000}]}
    chunks: Final = tuple(iter_json_bytes(value, chunk_size=1024))
    assert max(len(chunk) for chunk in chunks) <= 1024
    assert b"".join(chunks) == json.dumps(value).encode("utf-8")


def test_bounded_json_dumps_stops_before_serializing_values_past_its_budget() -> None:
    serialized_objects: list[object] = []  # mutable-ok: recorder for the encoder default callback

    class _NeverSerialized:
        pass

    def _default(value: object) -> object:
        serialized_objects.append(value)
        return repr(value)

    value: Final = {"big": "x" * 200_000, "later": _NeverSerialized()}

    assert bounded_json_dumps(value, max_chars=1024, default=_default) is None
    assert serialized_objects == []


def test_bounded_json_dumps_returns_the_same_text_under_the_budget() -> None:
    assert bounded_json_dumps(_COMPLEX_VALUE, max_chars=10_000) == json.dumps(_COMPLEX_VALUE)


def test_scan_top_level_object_reports_only_top_level_keys() -> None:
    body: Final = b' { "model": {"model": "inner"}, "messages": [{"model": "nested"}], "tools": [] } '
    scan: Final = scan_top_level_object(body)
    assert scan is not None
    assert tuple(member.key for member in scan.members) == ("model", "messages", "tools")
    assert body[scan.close_index : scan.close_index + 1] == b"}"


def test_scan_top_level_object_skips_escaped_quotes_and_brackets() -> None:
    body: Final = b'{"msg": "} ] { \\"", "model": "gpt-4o", "arr": [1, "]"]}'
    scan: Final = scan_top_level_object(body)
    assert scan is not None
    assert tuple(member.key for member in scan.members) == ("msg", "model", "arr")


@pytest.mark.parametrize("body", [b"[]", b"not json", b'{"model": "unterminated}', b'{"a" 1}'])
def test_scan_top_level_object_rejects_values_it_cannot_scan(body: bytes) -> None:
    assert scan_top_level_object(body) is None


def test_rewrite_top_level_string_member_replaces_an_existing_value_without_reformatting() -> None:
    body: Final = b'{ "model" : "gpt-4o", "messages": [{"role": "user", "content": "hi"}] }'
    rewritten: Final = rewrite_top_level_string_member(body, "model", "gpt-4.1-mini")
    assert rewritten == body.replace(b'"gpt-4o"', b'"gpt-4.1-mini"')
    assert json.loads(rewritten) == {
        "model": "gpt-4.1-mini",
        "messages": [{"role": "user", "content": "hi"}],
    }


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (b"{}", {"model": "gpt-4.1-mini"}),
        (b'{"messages": []}', {"messages": [], "model": "gpt-4.1-mini"}),
        (b'{"messages": []   }', {"messages": [], "model": "gpt-4.1-mini"}),
    ],
)
def test_rewrite_top_level_string_member_inserts_a_missing_value(body: bytes, expected: dict[str, object]) -> None:
    rewritten: Final = rewrite_top_level_string_member(body, "model", "gpt-4.1-mini")
    assert rewritten is not None
    assert json.loads(rewritten) == expected


@pytest.mark.parametrize("body", [b"[]", b"not json", b'{"model":"a","bad"}'])
def test_rewrite_top_level_string_member_returns_none_for_unscannable_bodies(body: bytes) -> None:
    assert rewrite_top_level_string_member(body, "model", "gpt-4.1-mini") is None


def test_rewrite_top_level_string_member_updates_the_last_duplicate_model() -> None:
    body: Final = b'{"model": "first", "model": "second"}'
    rewritten: Final = rewrite_top_level_string_member(body, "model", "gpt-4.1-mini")
    assert rewritten is not None
    assert json.loads(rewritten) == {"model": "gpt-4.1-mini"}


def test_request_body_spool_replays_the_same_bytes_and_cleans_up() -> None:
    spool: Final = RequestBodySpool()
    try:
        spool.write(b"abc")
        spool.write(b"def")
        assert spool.size == 6
        assert b"".join(spool.iter_chunks(chunk_size=2)) == b"abcdef"
        assert b"".join(spool.iter_chunks(chunk_size=4)) == b"abcdef"
    finally:
        spool.close()

    assert spool.closed is True
    with pytest.raises(ValueError):
        spool.write(b"x")
    with pytest.raises(ValueError):
        list(spool.iter_chunks())


def test_request_body_spool_replays_a_body_above_the_inline_threshold() -> None:
    body: Final = b"x" * (INLINE_REPLAY_THRESHOLD_BYTES + 1024)
    with RequestBodySpool() as spool:
        for offset in range(0, len(body), 1024):
            spool.write(body[offset : offset + 1024])
        assert spool.size == len(body)
        assert b"".join(spool.iter_chunks(chunk_size=4096)) == body


def test_request_body_spool_rejects_writes_past_its_max_bytes() -> None:
    spool: Final = RequestBodySpool(max_bytes=4)
    try:
        spool.write(b"abcd")
        with pytest.raises(ReplayBodyLimitExceeded):
            spool.write(b"e")
        assert spool.size == 4
        assert b"".join(spool.iter_chunks()) == b"abcd"
    finally:
        spool.close()


def test_replayable_json_body_streams_then_replays_the_spooled_body() -> None:
    replay: Final = ReplayableJSONBody(_COMPLEX_VALUE)
    try:
        first: Final = b"".join(replay.iter_content())
        second: Final = b"".join(replay.iter_replay())
    finally:
        replay.close()
    expected: Final = json.dumps(_COMPLEX_VALUE).encode("utf-8")
    assert first == expected
    assert second == expected


def test_replayable_json_body_closes_its_spool_when_the_stream_is_closed_early() -> None:
    spool: Final = RequestBodySpool()
    replay: Final = ReplayableJSONBody(_COMPLEX_VALUE, spool=spool)
    stream: Iterator[bytes] = replay.iter_content()
    assert next(stream)
    stream.close()
    assert spool.closed is True
    with pytest.raises(ValueError):
        spool.write(b"x")


def test_reiterable_json_body_starts_over_for_each_consumer() -> None:
    body: Final = SyncReiterableJSONBody(_COMPLEX_VALUE)
    expected: Final = json.dumps(_COMPLEX_VALUE).encode("utf-8")
    assert b"".join(body) == expected
    assert b"".join(body) == expected


@pytest.mark.asyncio
async def test_reiterable_json_body_async_starts_over_for_each_consumer() -> None:
    body: Final = ReiterableJSONBody(_COMPLEX_VALUE)
    expected: Final = json.dumps(_COMPLEX_VALUE).encode("utf-8")
    assert b"".join([chunk async for chunk in body]) == expected
    assert b"".join([chunk async for chunk in body]) == expected


@pytest.mark.asyncio
async def test_replayable_json_body_async_stream_matches_sync() -> None:
    replay: Final = ReplayableJSONBody(_COMPLEX_VALUE)
    try:
        chunks: Final = [chunk async for chunk in replay.aiter_content()]
    finally:
        replay.close()
    assert b"".join(chunks) == json.dumps(_COMPLEX_VALUE).encode("utf-8")


def test_replayable_json_body_closes_its_spool_when_write_limit_is_exceeded() -> None:
    spool: Final = RequestBodySpool(max_bytes=4)
    replay: Final = ReplayableJSONBody({"x": "x" * 100}, spool=spool)
    with pytest.raises(ReplayBodyLimitExceeded):
        list(replay.iter_content())
    assert spool.closed is True
