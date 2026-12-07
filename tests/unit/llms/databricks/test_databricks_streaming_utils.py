"""
Regression tests for the databricks streaming chunk parser.

OpenAI-compatible servers (e.g. Vertex AI Model Garden vLLM endpoints) send a final
usage-only chunk with an empty `choices` list when `stream_options.include_usage` is
set. `chunk_parser` previously did `choices[0]` unconditionally, raising
`IndexError` -> `MidStreamFallbackError` and crashing the stream.

Choice-carrying chunks are returned as the full parsed `ModelResponseStream`
rather than a collapsed `GenericStreamingChunk`, so every delta field the
upstream sent survives: reasoning_content from reasoning-capable backends is the
live casualty of the old collapse, since openai_like routes stream through this
parser and their thinking traces vanished at the gateway.
"""

import json
from typing import Final

import httpx
import pytest
import respx

import litellm
from litellm.litellm_core_utils.streaming_handler import CustomStreamWrapper
from litellm.llms.databricks.streaming_utils import ModelResponseIterator
from litellm.types.utils import (
    ChatCompletionDeltaToolCall,
    GenericStreamingChunk,
    ModelResponseStream,
)


def test_chunk_parser_handles_empty_choices_usage_chunk():
    """A usage-only final chunk (empty choices) must not raise IndexError."""
    iterator = ModelResponseIterator(streaming_response=None, sync_stream=True)
    usage_only_chunk = {
        "id": "chatcmpl-x",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "m",
        "choices": [],
        "usage": {"prompt_tokens": 20, "completion_tokens": 8, "total_tokens": 28},
    }

    result = iterator.chunk_parser(chunk=usage_only_chunk)

    assert result["text"] == ""
    assert result["is_finished"] is False
    assert result["usage"] is not None
    assert result["usage"]["prompt_tokens"] == 20
    assert result["usage"]["completion_tokens"] == 8


def test_chunk_parser_empty_choices_without_usage():
    """An empty-choices chunk with no usage block returns usage=None, no error."""
    iterator = ModelResponseIterator(streaming_response=None, sync_stream=True)
    chunk = {
        "id": "chatcmpl-x",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "m",
        "choices": [],
    }

    result = iterator.chunk_parser(chunk=chunk)

    assert result["text"] == ""
    assert result["usage"] is None


def test_chunk_parser_normal_content_chunk_still_works():
    """A regular content chunk is returned as the full parsed stream chunk."""
    iterator = ModelResponseIterator(streaming_response=None, sync_stream=True)
    chunk = {
        "id": "chatcmpl-x",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "m",
        "choices": [{"index": 0, "delta": {"content": "hi"}, "finish_reason": None}],
    }

    result = iterator.chunk_parser(chunk=chunk)

    assert isinstance(result, ModelResponseStream)
    assert result.choices[0].delta.content == "hi"


def test_chunk_parser_preserves_reasoning_content_deltas():
    """reasoning_content on a streamed delta must reach the caller.

    openai_like routes stream through this parser; collapsing to
    GenericStreamingChunk discarded the field, so thinking traces never
    survived a streamed call.
    """
    iterator = ModelResponseIterator(streaming_response=None, sync_stream=True)
    chunk = {
        "id": "chatcmpl-x",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "m",
        "choices": [{"index": 0, "delta": {"reasoning_content": "I think"}, "finish_reason": None}],
    }

    result = iterator.chunk_parser(chunk=chunk)

    assert isinstance(result, ModelResponseStream)
    assert result.choices[0].delta.reasoning_content == "I think"


def test_chunk_parser_preserves_tool_calls_and_finish_reason():
    """The full-shape return must keep carrying the fields the old collapse kept."""
    iterator = ModelResponseIterator(streaming_response=None, sync_stream=True)
    chunk = {
        "id": "chatcmpl-x",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "m",
        "choices": [
            {
                "index": 0,
                "delta": {"tool_calls": [{"id": "call_1", "function": {"name": "f", "arguments": "{}"}}]},
                "finish_reason": "tool_calls",
            }
        ],
    }

    result = iterator.chunk_parser(chunk=chunk)

    assert isinstance(result, ModelResponseStream)
    tool_calls: Final = result.choices[0].delta.tool_calls or []
    assert isinstance(tool_calls[0], ChatCompletionDeltaToolCall)
    assert tool_calls[0].function.name == "f"
    assert result.choices[0].finish_reason == "tool_calls"


def test_chunk_parser_keeps_cached_tokens_on_usage_only_chunk():
    iterator = ModelResponseIterator(streaming_response=None, sync_stream=True)
    usage_only_chunk = {
        "id": "chatcmpl-x",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "m",
        "choices": [],
        "usage": {
            "prompt_tokens": 340,
            "completion_tokens": 1,
            "total_tokens": 341,
            "prompt_tokens_details": {"cached_tokens": 320},
        },
    }

    result = iterator.chunk_parser(chunk=usage_only_chunk)

    assert result["usage"] is not None
    assert result["usage"]["prompt_tokens_details"] is not None
    assert result["usage"]["prompt_tokens_details"]["cached_tokens"] == 320


def _sse_event(body: dict[str, object]) -> bytes:
    return f"data: {json.dumps(body)}\n\n".encode()


def _row(chunk: GenericStreamingChunk | ModelResponseStream) -> tuple[str, str, int | None]:
    """Text, finish reason, and usage prompt_tokens for either chunk shape."""
    if isinstance(chunk, ModelResponseStream):
        return (chunk.choices[0].delta.content or "", chunk.choices[0].finish_reason or "", None)
    usage: Final = chunk.get("usage") or {}
    return (chunk["text"], chunk["finish_reason"], usage.get("prompt_tokens"))


@pytest.mark.respx(assert_all_called=True)
def test_streamed_reasoning_content_survives_the_openai_like_route(respx_mock: respx.MockRouter) -> None:
    """A streamed thinking trace must reach the caller of an openai_like route.

    `adeo/auto` fronts Switchyard as openai_like, and its child models stream
    `reasoning_content` deltas. The old parser collapsed every chunk into
    GenericStreamingChunk(text=...), so streamed thinking traces vanished at
    the gateway while non-streamed calls kept them.
    """
    chunk_header: Final = {"id": "chatcmpl-x", "object": "chat.completion.chunk", "created": 1, "model": "adeo/auto"}
    stream_body: Final = b"".join(
        (
            _sse_event({**chunk_header, "choices": [{"index": 0, "delta": {"role": "assistant"}}]}),
            _sse_event(
                {**chunk_header, "choices": [{"index": 0, "delta": {"reasoning_content": "I should compute 7*8"}}]}
            ),
            _sse_event({**chunk_header, "choices": [{"index": 0, "delta": {"reasoning_content": " then subtract 1"}}]}),
            _sse_event({**chunk_header, "choices": [{"index": 0, "delta": {"content": "55"}}]}),
            _sse_event({**chunk_header, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}),
            b"data: [DONE]\n\n",
        )
    )
    respx_mock.post("http://upstream.test/chat/completions").mock(
        return_value=httpx.Response(200, headers={"content-type": "text/event-stream"}, content=stream_body)
    )

    stream: Final[CustomStreamWrapper] = litellm.completion(  # pyright: ignore[reportAssignmentType]  # runtime yields CustomStreamWrapper; the declared return union includes non-stream shapes
        model="openai_like/adeo/auto",
        api_base="http://upstream.test",
        api_key="sk-test",
        messages=[{"role": "user", "content": "What is 7*8 minus 1?"}],
        stream=True,
    )
    reasoning: Final = [
        text for chunk in stream if isinstance(text := getattr(chunk.choices[0].delta, "reasoning_content", None), str)
    ]

    assert reasoning == ["I should compute 7*8", " then subtract 1"]


@pytest.mark.respx(assert_all_called=True)
def test_stream_usage_after_finish_chunk_reaches_the_caller(respx_mock: respx.MockRouter) -> None:
    chunk_header: Final = {"id": "chatcmpl-x", "object": "chat.completion.chunk", "created": 1, "model": "sabia-3"}
    stream_body: Final = b"".join(
        (
            _sse_event({**chunk_header, "choices": [{"index": 0, "delta": {"role": "assistant", "content": "144"}}]}),
            _sse_event({**chunk_header, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}),
            _sse_event(
                {
                    **chunk_header,
                    "choices": [],
                    "usage": {
                        "prompt_tokens": 340,
                        "completion_tokens": 1,
                        "total_tokens": 341,
                        "prompt_tokens_details": {"cached_tokens": 320},
                    },
                }
            ),
            b"data: [DONE]\n\n",
        )
    )
    respx_mock.post("http://upstream.test/chat/completions").mock(
        return_value=httpx.Response(200, headers={"content-type": "text/event-stream"}, content=stream_body)
    )

    stream: Final = litellm.completion(
        model="maritalk/sabia-3",
        api_base="http://upstream.test",
        api_key="sk-test",
        messages=[{"role": "user", "content": "What is 12*12?"}],
        stream=True,
        stream_options={"include_usage": True},
    )
    usages: Final = [chunk.usage for chunk in stream if getattr(chunk, "usage", None)]

    assert [(usage.prompt_tokens, usage.prompt_tokens_details.cached_tokens) for usage in usages] == [(340, 320)]


def _stream_with_sse_fields(fields: str) -> bytes:
    chunk_header: Final = {"id": "chatcmpl-x", "object": "chat.completion.chunk", "created": 1, "model": "m"}
    events: Final = (
        {**chunk_header, "choices": [{"index": 0, "delta": {"role": "assistant", "content": "ok"}}]},
        {**chunk_header, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        {**chunk_header, "choices": [], "usage": {"prompt_tokens": 74, "completion_tokens": 52, "total_tokens": 126}},
    )
    return "".join(f"{fields.format(n=n)}data: {json.dumps(event)}\n\n" for n, event in enumerate(events, 1)).encode()


_STREAM_ARGS: Final = {
    "model": "maritalk/sabia-3",
    "api_base": "http://upstream.test",
    "api_key": "sk-test",
    "messages": [{"role": "user", "content": "Reply with the single word: ok"}],
    "stream": True,
    "stream_options": {"include_usage": True},
}

_ID_EVENT_RETRY_AND_COMMENT: Final = "id: {n}\nevent: message\nretry: 3000\n: keep-alive\n"


@pytest.mark.respx(assert_all_called=True)
@pytest.mark.parametrize(
    "fields",
    [_ID_EVENT_RETRY_AND_COMMENT, "x-trace: {n}\n", "id\n"],
    ids=["id-event-retry-comment", "unknown-field", "bare-field-name"],
)
def test_stream_usage_survives_sse_non_data_fields(respx_mock: respx.MockRouter, fields: str) -> None:
    respx_mock.post("http://upstream.test/chat/completions").mock(
        return_value=httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=_stream_with_sse_fields(fields)
        )
    )

    stream: Final = litellm.completion(**_STREAM_ARGS)
    usages: Final = [chunk.usage for chunk in stream if getattr(chunk, "usage", None)]

    assert [(usage.prompt_tokens, usage.completion_tokens) for usage in usages] == [(74, 52)]


@pytest.mark.asyncio
async def test_async_stream_skips_sse_non_data_fields_and_keeps_the_usage_chunk():
    async def lines():
        for line in _stream_with_sse_fields(_ID_EVENT_RETRY_AND_COMMENT).decode().split("\n"):
            yield line

    chunks: Final = [chunk async for chunk in ModelResponseIterator(streaming_response=lines(), sync_stream=False)]

    parsed: Final = [_row(chunk) for chunk in chunks]

    assert parsed == [("ok", "", None), ("", "stop", None), ("", "", 74)]


def test_chunk_parser_keeps_usage_on_the_finish_chunk():
    iterator: Final = ModelResponseIterator(streaming_response=None, sync_stream=True)

    result: Final = iterator.chunk_parser(
        chunk={
            "id": "chatcmpl-x",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "m",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 340, "completion_tokens": 1, "total_tokens": 341},
        }
    )

    assert isinstance(result, ModelResponseStream)
    assert result.choices[0].finish_reason == "stop"
    assert result.usage.prompt_tokens == 340


_SSE_LINES_WITH_BLANK_SEPARATORS: Final = (
    'data: {"id":"c","object":"chat.completion.chunk","created":1,"model":"m",'
    '"choices":[{"index":0,"delta":{"content":"144"},"finish_reason":null}]}',
    "",
    'data: {"id":"c","object":"chat.completion.chunk","created":1,"model":"m",'
    '"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}',
    "",
    "data: {not json",
    "",
    'data: {"id":"c","object":"chat.completion.chunk","created":1,"model":"m","choices":[],'
    '"usage":{"prompt_tokens":340,"completion_tokens":1,"total_tokens":341}}',
    "",
    "data: [DONE]",
    "",
)


@pytest.mark.asyncio
async def test_async_stream_skips_blank_sse_lines_and_keeps_the_usage_chunk():
    async def lines():
        for line in _SSE_LINES_WITH_BLANK_SEPARATORS:
            yield line

    chunks: Final = [chunk async for chunk in ModelResponseIterator(streaming_response=lines(), sync_stream=False)]

    assert [_row(chunk) for chunk in chunks] == [
        ("144", "", None),
        ("", "stop", None),
        ("", "", None),
        ("", "", 340),
    ]


class _BrokenTransport(ValueError):
    pass


def test_sync_stream_transport_error_surfaces_as_runtime_error():
    def lines():
        yield _SSE_LINES_WITH_BLANK_SEPARATORS[0]
        raise _BrokenTransport("connection reset")

    with pytest.raises(RuntimeError, match="connection reset"):
        list(ModelResponseIterator(streaming_response=lines(), sync_stream=True))


def test_sync_iteration_of_an_async_stream_fails_loudly():
    """Miswiring must raise, not silently yield an empty stream."""

    async def lines():
        for line in _SSE_LINES_WITH_BLANK_SEPARATORS:
            yield line

    with pytest.raises(TypeError, match="sync streaming_response"):
        list(ModelResponseIterator(streaming_response=lines(), sync_stream=True))


@pytest.mark.asyncio
async def test_async_stream_transport_error_surfaces_as_runtime_error():
    async def lines():
        yield _SSE_LINES_WITH_BLANK_SEPARATORS[0]
        raise _BrokenTransport("connection reset")

    with pytest.raises(RuntimeError, match="connection reset"):
        [chunk async for chunk in ModelResponseIterator(streaming_response=lines(), sync_stream=False)]


@pytest.mark.asyncio
async def test_async_iteration_of_a_sync_stream_fails_loudly():
    """Miswiring must raise, not silently yield an empty stream."""

    def lines():
        for line in _SSE_LINES_WITH_BLANK_SEPARATORS:
            yield line

    with pytest.raises(TypeError, match="async streaming_response"):
        [chunk async for chunk in ModelResponseIterator(streaming_response=lines(), sync_stream=False)]


@pytest.mark.asyncio
async def test_async_stream_without_done_marker_ends_after_the_last_chunk():
    async def lines():
        for line in _SSE_LINES_WITH_BLANK_SEPARATORS[:4]:
            yield line

    chunks: Final = [chunk async for chunk in ModelResponseIterator(streaming_response=lines(), sync_stream=False)]

    assert [_row(chunk) for chunk in chunks] == [("144", "", None), ("", "stop", None)]
