"""`openai_like/<group>` must dispatch as chat and keep the caller's credential.

`adeo/auto` is registered as `openai_like/adeo/auto` with no provider `api_key`,
because the only credential that call should carry is the caller's own gateway
bearer, restored onto the outbound request by a deployment hook. `openai_like`
sits in `LITELLM_CHAT_PROVIDERS` and `ProviderConfigManager` maps it to
`OpenAILikeChatConfig`, but the chat dispatch in `litellm/main.py` had no branch
for it, so every such call raised `LiteLLMUnknownProvider` before reaching a
provider. These tests pin what that regression broke: the route resolves to the
openai_like handler, the handler keeps the supplied `Authorization`, it needs no
configured key to do so, and the model id reaching upstream is the route id
rather than a provider prefix.
"""

import json
from typing import Final

import httpx
import pytest
import respx

import litellm
from litellm.litellm_core_utils.streaming_handler import CustomStreamWrapper
from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler


def _chat_payload(model: str = "adeo/auto") -> dict[str, object]:
    return {
        "id": "chatcmpl-openai-like",
        "object": "chat.completion",
        "created": 1,
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "OK"},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
    }


async def _send(*, extra_headers: dict[str, str], api_key: str | None = None) -> list[httpx.Request]:
    """Call `adeo/auto` through the real dispatch and return what reached upstream."""
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=_chat_payload())

    client = AsyncHTTPHandler()
    await client.close()
    client.client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    try:
        await litellm.acompletion(
            model="openai_like/adeo/auto",
            messages=[{"role": "user", "content": "hi"}],
            api_base="http://switchyard.adeo-litellm.svc.cluster.local:8800/v1",
            api_key=api_key,
            extra_headers=extra_headers,
            client=client,
            timeout=30,
        )
    finally:
        await client.client.aclose()
    return requests


@pytest.mark.asyncio
async def test_openai_like_chat_group_dispatches_to_the_provider():
    requests = await _send(extra_headers={"Authorization": "Bearer caller-token"})

    assert len(requests) == 1
    assert str(requests[0].url) == "http://switchyard.adeo-litellm.svc.cluster.local:8800/v1/chat/completions"


@pytest.mark.asyncio
async def test_upstream_model_id_is_the_route_id_not_the_provider_prefix():
    requests = await _send(extra_headers={"Authorization": "Bearer caller-token"})

    assert json.loads(requests[0].content)["model"] == "adeo/auto"


@pytest.mark.asyncio
async def test_supplied_authorization_is_forwarded_unchanged():
    requests = await _send(extra_headers={"Authorization": "Bearer caller-token"})

    assert requests[0].headers["authorization"] == "Bearer caller-token"


@pytest.mark.asyncio
async def test_exactly_one_authorization_reaches_the_upstream():
    requests = await _send(extra_headers={"authorization": "Bearer caller-token"})

    values = [value for name, value in requests[0].headers.items() if name.lower() == "authorization"]
    assert values == ["Bearer caller-token"]


@pytest.mark.asyncio
async def test_no_configured_provider_key_is_required():
    """The call must not be rejected for a missing key when a caller bearer is supplied."""
    requests = await _send(extra_headers={"Authorization": "Bearer caller-token"}, api_key=None)

    assert requests[0].headers["authorization"] == "Bearer caller-token"


@pytest.mark.asyncio
async def test_upstream_response_headers_are_preserved_in_hidden_params():
    decision_id: Final = "0195f5f5-0000-7000-8000-000000000001"
    client = AsyncHTTPHandler()
    await client.close()
    client.client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200, headers={"x-switchyard-decision-id": decision_id}, json=_chat_payload()
            )
        )
    )
    try:
        response = await litellm.acompletion(
            model="openai_like/adeo/auto",
            messages=[{"role": "user", "content": "hi"}],
            api_base="http://switchyard.adeo-litellm.svc.cluster.local:8800/v1",
            api_key=None,
            extra_headers={"Authorization": "Bearer caller-token"},
            client=client,
            timeout=30,
        )
    finally:
        await client.client.aclose()

    assert response.hidden_params["additional_headers"]["llm_provider-x-switchyard-decision-id"] == decision_id
    assert response.hidden_params["headers"]["x-switchyard-decision-id"] == decision_id


@pytest.mark.asyncio
async def test_async_fake_stream_requests_a_non_stream_completion_and_replays_it():
    from litellm.llms.openai_like.chat.handler import OpenAILikeChatHandler

    class _LoggingStub:
        model_call_details: dict[str, object] = {}

        def post_call(self, **_kwargs: object) -> None:
            return None

    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=_chat_payload())

    client = AsyncHTTPHandler()
    await client.close()
    client.client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    try:
        wrapper: Final = await OpenAILikeChatHandler().acompletion_stream_function(
            model="adeo/auto",
            messages=[{"role": "user", "content": "hi"}],
            custom_llm_provider="openai_like",
            api_base="http://upstream.test/v1/chat/completions",
            custom_prompt_dict={},
            model_response=None,  # pyright: ignore[reportArgumentType]  # unused by the streaming path
            print_verbose=None,  # pyright: ignore[reportArgumentType]  # unused by the streaming path
            encoding=None,
            api_key=None,
            logging_obj=_LoggingStub(),  # pyright: ignore[reportArgumentType]  # only post_call is used
            stream=True,
            data={"model": "adeo/auto", "messages": [{"role": "user", "content": "hi"}], "stream": True},
            client=client,
            fake_stream=True,
        )
        chunk: Final = next(iter(wrapper.completion_stream))
    finally:
        await client.client.aclose()

    assert len(requests) == 1
    body: Final = json.loads(requests[0].content)
    assert body.get("stream") is not True
    assert chunk["text"] == "OK"


def _sse_event(payload: dict[str, object]) -> bytes:
    return f"data: {json.dumps(payload)}\n\n".encode()


@pytest.mark.respx(assert_all_called=True)
def test_streamed_reasoning_and_usage_survive_the_openai_like_route(respx_mock: respx.MockRouter) -> None:
    """Streamed `reasoning_content` deltas and the include_usage chunk must reach the caller.

    `adeo/auto` fronts Switchyard as openai_like and its child models stream
    `reasoning_content` deltas. A previous wiring routed these streams through
    the databricks parser, which collapsed every chunk into text-only
    GenericStreamingChunk, so thinking traces and usage vanished at the gateway
    while non-streamed calls kept them. The openai_like handler must stream
    through the standard OpenAI-compatible parser that keeps the full chunk.
    """
    chunk_header: Final[dict[str, object]] = {
        "id": "chatcmpl-stream",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "adeo/auto",
    }
    stream_body: Final = b"".join(
        (
            _sse_event({**chunk_header, "choices": [{"index": 0, "delta": {"role": "assistant"}}]}),
            _sse_event(
                {**chunk_header, "choices": [{"index": 0, "delta": {"reasoning_content": "I should compute 7*8"}}]}
            ),
            _sse_event({**chunk_header, "choices": [{"index": 0, "delta": {"content": "55"}}]}),
            _sse_event({**chunk_header, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}),
            _sse_event(
                {
                    **chunk_header,
                    "choices": [],
                    "usage": {"prompt_tokens": 9, "completion_tokens": 5, "total_tokens": 14},
                }
            ),
            b"data: [DONE]\n\n",
        )
    )
    respx_mock.post("http://upstream.test/chat/completions").mock(
        return_value=httpx.Response(
            200,
            headers={
                "content-type": "text/event-stream",
                "x-switchyard-decision-id": "0195f5f5-0000-7000-8000-000000000001",
            },
            content=stream_body,
        )
    )

    stream: Final[CustomStreamWrapper] = litellm.completion(  # pyright: ignore[reportAssignmentType]  # runtime yields CustomStreamWrapper for stream=True
        model="openai_like/adeo/auto",
        api_base="http://upstream.test",
        api_key="sk-test",
        messages=[{"role": "user", "content": "What is 7*8 minus 1?"}],
        stream=True,
        stream_options={"include_usage": True},
    )
    chunks: Final = [chunk for chunk in stream]
    reasoning: Final = [
        text for chunk in chunks if isinstance(text := getattr(chunk.choices[0].delta, "reasoning_content", None), str)
    ]
    content: Final = [
        text for chunk in chunks if isinstance(text := getattr(chunk.choices[0].delta, "content", None), str)
    ]
    usages: Final = [chunk.usage for chunk in chunks if getattr(chunk, "usage", None)]
    finishes: Final = [
        chunk.choices[0].finish_reason for chunk in chunks if chunk.choices and chunk.choices[0].finish_reason
    ]

    assert reasoning == ["I should compute 7*8"]
    assert content == ["55"]
    assert [(u.prompt_tokens, u.completion_tokens) for u in usages] == [(9, 5)]
    assert finishes == ["stop"]
    assert (
        stream.hidden_params["additional_headers"]["llm_provider-x-switchyard-decision-id"]
        == "0195f5f5-0000-7000-8000-000000000001"
    )
