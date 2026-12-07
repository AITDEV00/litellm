import pytest
from litellm_hooks.switchyard_forward_auth import SwitchyardForwardAuth

_ROUTE_GROUP = "adeo/auto"


def _kwargs(
    *,
    model_group: str = _ROUTE_GROUP,
    headers: dict[str, str] | None = None,
    extra_headers: dict[str, str] | None = None,
) -> dict[str, object]:
    return {
        "model": model_group,
        "messages": [{"role": "user", "content": "hi"}],
        "metadata": {"model_group": model_group},
        "secret_fields": {"raw_headers": headers if headers is not None else {}},
        "extra_headers": extra_headers if extra_headers is not None else {},
    }


def _authorization(headers: dict[str, object]) -> list[str]:
    return [str(value) for name, value in headers.items() if name.lower() == "authorization"]


@pytest.fixture
def hook() -> SwitchyardForwardAuth:
    return SwitchyardForwardAuth()


@pytest.mark.asyncio
async def test_two_callers_keep_their_own_credential(hook: SwitchyardForwardAuth):
    first = await hook.async_pre_call_deployment_hook(
        _kwargs(headers={"Authorization": "Bearer key-alice"}), "acompletion"
    )
    second = await hook.async_pre_call_deployment_hook(
        _kwargs(headers={"Authorization": "Bearer key-bob"}), "acompletion"
    )

    assert _authorization(first["extra_headers"]) == ["Bearer key-alice"]
    assert _authorization(second["extra_headers"]) == ["Bearer key-bob"]


@pytest.mark.asyncio
async def test_the_route_group_receives_the_caller_bearer(hook: SwitchyardForwardAuth):
    """The Switchyard route group forwards the caller credential.

    Membership is exact: the group forwards on its own literal name rather
    than inheriting a prefix of another group's name.
    """
    out = await hook.async_pre_call_deployment_hook(
        _kwargs(model_group=_ROUTE_GROUP, headers={"authorization": "Bearer caller-key"}),
        "acompletion",
    )

    assert _authorization(out["extra_headers"]) == ["Bearer caller-key"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model_group",
    [
        "adeo/auto-kimi-review",
        "adeo/auto-kimi-review-v2",
        "adeo/auto-kimi",
        "adeo/autofix",
        "adeo/auto/",
        "ado/auto",
        "deepseek-ai/DeepSeek-V4.1-Flash",
        "moonshotai/Kimi-K3.1-Pro",
        "zai-org/GLM-5.3",
    ],
)
async def test_groups_that_merely_resemble_a_route_are_untouched(
    hook: SwitchyardForwardAuth, model_group: str
):
    """A near-miss must never receive a forwarded credential.

    Prefix or substring matching would leak the caller bearer to a future
    model nobody vetted for this behaviour. The retired canary name now
    behaves like any other non-member: the public surface is one name.
    """
    kwargs = _kwargs(model_group=model_group, headers={"authorization": "Bearer caller-key"})

    assert await hook.async_pre_call_deployment_hook(kwargs, "acompletion") is None


@pytest.mark.asyncio
async def test_lowercase_inbound_becomes_canonical_outbound(hook: SwitchyardForwardAuth):
    out = await hook.async_pre_call_deployment_hook(
        _kwargs(headers={"authorization": "Bearer caller-token"}), "acompletion"
    )

    assert out["extra_headers"]["authorization"] == "Bearer caller-token"


@pytest.mark.asyncio
async def test_static_authorization_in_extra_headers_does_not_create_a_second_value(
    hook: SwitchyardForwardAuth,
):
    out = await hook.async_pre_call_deployment_hook(
        _kwargs(
            headers={"authorization": "Bearer caller-token"},
            extra_headers={"Authorization": "Bearer service-token"},
        ),
        "acompletion",
    )

    assert _authorization(out["extra_headers"]) == ["Bearer caller-token"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("headers", "why"),
    [
        ({}, "no Authorization header at all"),
        ({"authorization": ""}, "empty header value"),
        ({"authorization": "   "}, "whitespace-only header value"),
        ({"authorization": "Bearer "}, "scheme with no token"),
        ({"authorization": "Bearer    "}, "scheme with whitespace only"),
        ({"authorization": "caller-token"}, "bare token, scheme unknown"),
        ({"authorization": "sk-abc.more-token"}, "bare token that looks like a key"),
        ({"authorization": "Basic dXNlcjpwYXNz"}, "wrong scheme"),
        ({"authorization": "Token abc123"}, "Token scheme, not Bearer"),
        ({"authorization": "Bearer two tokens"}, "token containing whitespace"),
        ({"authorization": "Bearer\tkey-with-tab"}, "tab separator rather than space"),
        ({"x-litellm-api-key": "sk-should-not-be-used"}, "gateway key header, not a bearer"),
    ],
)
async def test_missing_or_malformed_caller_credential_fails_closed(
    hook: SwitchyardForwardAuth, headers: dict[str, str], why: str
):
    """A malformed credential must never be promoted to a synthesized Bearer.

    The gateway already authenticated the caller, so a badly shaped header means
    the deployment hook cannot prove identity. Guessing a scheme or tokens would
    forward a value the caller never sent; the only safe outcome is refusal.
    """
    with pytest.raises(ValueError, match="authenticated caller"):
        await hook.async_pre_call_deployment_hook(_kwargs(headers=headers), "acompletion")


@pytest.mark.asyncio
async def test_the_route_fails_closed_on_missing_or_malformed_credential(
    hook: SwitchyardForwardAuth,
):
    """The route must not fall back to a service key when the caller is unproven."""
    for headers in ({}, {"authorization": "Basic dXNlcjpwYXNz"}, {"authorization": "Bearer "}):
        with pytest.raises(ValueError, match="authenticated caller"):
            await hook.async_pre_call_deployment_hook(_kwargs(headers=headers), "acompletion")


@pytest.mark.asyncio
async def test_the_route_gets_the_session_and_correlation_mapping(
    hook: SwitchyardForwardAuth,
):
    """Per-turn selection needs session identity, so headers must map identically."""
    out = await hook.async_pre_call_deployment_hook(
        _kwargs(
            model_group=_ROUTE_GROUP,
            headers={
                "authorization": "Bearer caller-token",
                "x-litellm-session-id": "session-cascade",
                "x-litellm-trace-id": "trace-cascade",
            },
        ),
        "acompletion",
    )

    headers = out["extra_headers"]
    assert headers["x-switchyard-session-id"] == "session-cascade"
    assert headers["x-switchyard-request-id"] == "trace-cascade"
    assert headers["x-litellm-session-id"] == "session-cascade"


@pytest.mark.asyncio
async def test_valid_bearer_passes_through_unchanged(hook: SwitchyardForwardAuth):
    out = await hook.async_pre_call_deployment_hook(
        _kwargs(headers={"authorization": "Bearer sk-valid.token-value_123"}),
        "acompletion",
    )

    assert _authorization(out["extra_headers"]) == ["Bearer sk-valid.token-value_123"]


@pytest.mark.asyncio
async def test_other_model_groups_are_untouched(hook: SwitchyardForwardAuth):
    kwargs = _kwargs(
        model_group="deepseek-ai/DeepSeek-V4.1-Flash",
        headers={"authorization": "Bearer caller-token"},
    )

    assert await hook.async_pre_call_deployment_hook(kwargs, "acompletion") is None


@pytest.mark.asyncio
async def test_token_is_not_written_into_metadata_or_body(hook: SwitchyardForwardAuth):
    out = await hook.async_pre_call_deployment_hook(
        _kwargs(headers={"authorization": "Bearer caller-token"}), "acompletion"
    )

    assert "secret_fields" not in out
    assert "caller-token" not in repr(out["metadata"])
    assert "caller-token" not in repr(out["messages"])


@pytest.mark.asyncio
async def test_transport_and_gateway_owned_headers_do_not_leak_upstream(
    hook: SwitchyardForwardAuth,
):
    out = await hook.async_pre_call_deployment_hook(
        _kwargs(
            headers={
                "authorization": "Bearer caller-token",
                "host": "localhost:14001",
                "content-length": "42",
                "x-litellm-api-key": "sk-gateway-key",
                "connection": "keep-alive",
            }
        ),
        "acompletion",
    )

    names = {name.lower() for name in out["extra_headers"]}
    assert not names & {"host", "content-length", "x-litellm-api-key", "connection"}


@pytest.mark.asyncio
async def test_correlation_headers_survive_and_session_is_mapped(hook: SwitchyardForwardAuth):
    out = await hook.async_pre_call_deployment_hook(
        _kwargs(
            headers={
                "authorization": "Bearer caller-token",
                "x-litellm-session-id": "session-abc",
                "traceparent": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
                "x-request-id": "req-1",
            }
        ),
        "acompletion",
    )

    headers = out["extra_headers"]
    assert headers["x-litellm-session-id"] == "session-abc"
    assert headers["x-switchyard-session-id"] == "session-abc"
    assert headers["traceparent"] == "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
    assert headers["x-request-id"] == "req-1"


@pytest.mark.asyncio
async def test_bare_session_header_maps_for_callers_without_the_litellm_header(
    hook: SwitchyardForwardAuth,
):
    """opencode sends only `x-session-id`, so the router would otherwise be stateless.

    Without the fallback every turn of such a session takes the stateless routing
    path: no tier hold can engage and no judge consult is skipped, so each turn
    pays the full classifier cost again.
    """
    out = await hook.async_pre_call_deployment_hook(
        _kwargs(
            headers={
                "authorization": "Bearer caller-token",
                "x-session-id": "ses_5f9f2f4e-opencode",
            }
        ),
        "acompletion",
    )

    headers = out["extra_headers"]
    assert headers["x-switchyard-session-id"] == "ses_5f9f2f4e-opencode"
    assert headers["x-session-id"] == "ses_5f9f2f4e-opencode"


@pytest.mark.asyncio
async def test_litellm_session_header_wins_over_the_bare_header(hook: SwitchyardForwardAuth):
    out = await hook.async_pre_call_deployment_hook(
        _kwargs(
            headers={
                "authorization": "Bearer caller-token",
                "x-litellm-session-id": "session-explicit",
                "x-session-id": "session-bare",
            }
        ),
        "acompletion",
    )

    headers = out["extra_headers"]
    assert headers["x-switchyard-session-id"] == "session-explicit"
    assert headers["x-litellm-session-id"] == "session-explicit"
    assert headers["x-session-id"] == "session-bare"


@pytest.mark.asyncio
async def test_explicit_switchyard_session_header_is_not_overridden(hook: SwitchyardForwardAuth):
    out = await hook.async_pre_call_deployment_hook(
        _kwargs(
            headers={
                "authorization": "Bearer caller-token",
                "x-switchyard-session-id": "session-router-owned",
                "x-session-id": "session-bare",
            }
        ),
        "acompletion",
    )

    assert out["extra_headers"]["x-switchyard-session-id"] == "session-router-owned"


@pytest.mark.asyncio
async def test_explicit_switchyard_turn_header_is_preserved(hook: SwitchyardForwardAuth):
    out = await hook.async_pre_call_deployment_hook(
        _kwargs(
            headers={
                "authorization": "Bearer caller-token",
                "x-litellm-session-id": "session-abc",
                "x-switchyard-turn-id": "turn-9",
            }
        ),
        "acompletion",
    )

    assert out["extra_headers"]["x-switchyard-turn-id"] == "turn-9"
    assert out["extra_headers"]["x-switchyard-session-id"] == "session-abc"


@pytest.mark.asyncio
async def test_json_content_type_is_restated_after_rebuilding_the_header_map(
    hook: SwitchyardForwardAuth,
):
    """The outbound map replaces the caller's headers, so the body type must survive.

    Without this the upstream reads the request as non-JSON and answers 415 before
    any model call happens.
    """
    out = await hook.async_pre_call_deployment_hook(
        _kwargs(headers={"authorization": "Bearer caller-token"}), "acompletion"
    )

    content_types = [
        value for name, value in out["extra_headers"].items() if name.lower() == "content-type"
    ]
    assert content_types == ["application/json"]


@pytest.mark.asyncio
async def test_a_caller_content_type_cannot_override_the_body_type(
    hook: SwitchyardForwardAuth,
):
    out = await hook.async_pre_call_deployment_hook(
        _kwargs(
            headers={
                "authorization": "Bearer caller-token",
                "content-type": "text/plain",
            }
        ),
        "acompletion",
    )

    assert out["extra_headers"]["content-type"] == "application/json"
