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

import httpx
import pytest

import litellm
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


async def _send(
    *, extra_headers: dict[str, str], api_key: str | None = None
) -> list[httpx.Request]:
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
