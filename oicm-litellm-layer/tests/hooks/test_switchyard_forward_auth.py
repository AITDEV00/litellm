import hashlib
from pathlib import Path

import pytest
import tomllib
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
async def test_groups_that_merely_resemble_a_route_are_untouched(hook: SwitchyardForwardAuth, model_group: str):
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
async def test_explicit_switchyard_session_header_is_not_trusted(hook: SwitchyardForwardAuth):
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

    assert out["extra_headers"]["x-switchyard-session-id"] == "session-bare"
    assert "x-switchyard-caller-scope" in out["extra_headers"]


@pytest.mark.asyncio
async def test_explicit_switchyard_turn_header_is_not_trusted(hook: SwitchyardForwardAuth):
    out = await hook.async_pre_call_deployment_hook(
        _kwargs(
            headers={
                "authorization": "Bearer caller-token",
                "x-litellm-session-id": "session-abc",
                "x-request-id": "request-9",
                "x-switchyard-turn-id": "turn-forged",
            }
        ),
        "acompletion",
    )

    assert out["extra_headers"]["x-switchyard-turn-id"] == "request-9"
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

    content_types = [value for name, value in out["extra_headers"].items() if name.lower() == "content-type"]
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


@pytest.mark.asyncio
async def test_inferred_session_id_is_forwarded_without_an_inbound_header(
    hook: SwitchyardForwardAuth,
):
    kwargs = _kwargs(headers={"authorization": "Bearer caller-token"})
    kwargs["metadata"] = {
        "model_group": _ROUTE_GROUP,
        "session_id": "inferred-session-123",
        "litellm_session_id_inferred": True,
        "_session_identity_model_group": _ROUTE_GROUP,
        "_session_identity_scope": "key:key-hash",
        "user_api_key_hash": "key-hash",
    }
    out = await hook.async_pre_call_deployment_hook(kwargs, "acompletion")

    headers = out["extra_headers"]
    assert headers["x-switchyard-session-id"] == "inferred-session-123"
    assert headers["x-litellm-session-id"] == "inferred-session-123"


@pytest.mark.asyncio
async def test_inferred_session_id_for_another_scope_is_not_forwarded(
    hook: SwitchyardForwardAuth,
):
    kwargs = _kwargs(headers={"authorization": "Bearer caller-token"})
    kwargs["metadata"] = {
        "model_group": _ROUTE_GROUP,
        "session_id": "inferred-session-123",
        "litellm_session_id_inferred": True,
        "_session_identity_model_group": _ROUTE_GROUP,
        "_session_identity_scope": "key:someone-else",
        "user_api_key_hash": "key-hash",
    }
    out = await hook.async_pre_call_deployment_hook(kwargs, "acompletion")

    assert "x-switchyard-session-id" not in out["extra_headers"]


@pytest.mark.asyncio
async def test_inferred_session_id_for_another_model_group_is_not_forwarded(
    hook: SwitchyardForwardAuth,
):
    kwargs = _kwargs(headers={"authorization": "Bearer caller-token"})
    kwargs["metadata"] = {
        "model_group": _ROUTE_GROUP,
        "session_id": "inferred-session-123",
        "litellm_session_id_inferred": True,
        "_session_identity_model_group": "other/route",
        "user_api_key_hash": "key-hash",
    }
    out = await hook.async_pre_call_deployment_hook(kwargs, "acompletion")

    assert "x-switchyard-session-id" not in out["extra_headers"]


@pytest.mark.asyncio
async def test_policy_generated_session_id_is_not_forwarded(hook: SwitchyardForwardAuth):
    kwargs = _kwargs(headers={"authorization": "Bearer caller-token"})
    kwargs["metadata"] = {
        "model_group": _ROUTE_GROUP,
        "session_id": "generated-session",
        "litellm_session_id_generated": True,
    }
    out = await hook.async_pre_call_deployment_hook(kwargs, "acompletion")

    assert "x-switchyard-session-id" not in out["extra_headers"]


@pytest.mark.asyncio
async def test_inbound_session_header_wins_over_metadata(hook: SwitchyardForwardAuth):
    kwargs = _kwargs(
        headers={
            "authorization": "Bearer caller-token",
            "x-litellm-session-id": "header-session",
        }
    )
    kwargs["metadata"] = {"model_group": _ROUTE_GROUP, "session_id": "metadata-session"}
    out = await hook.async_pre_call_deployment_hook(kwargs, "acompletion")

    assert out["extra_headers"]["x-switchyard-session-id"] == "header-session"


@pytest.mark.asyncio
async def test_metadata_agent_lineage_and_turn_id_are_forwarded(hook: SwitchyardForwardAuth):
    kwargs = _kwargs(
        headers={
            "authorization": "Bearer caller-token",
            "x-litellm-session-id": "session-abc",
            "x-litellm-trace-id": "trace-abc",
            "x-claude-code-parent-agent-id": "parent-agent",
            "x-dynamo-session-final": "true",
            "user-agent": "claude-code/1.0",
        }
    )
    kwargs["metadata"] = {"model_group": _ROUTE_GROUP, "agent_id": "child-agent"}
    out = await hook.async_pre_call_deployment_hook(kwargs, "acompletion")

    headers = out["extra_headers"]
    assert headers["x-switchyard-agent-id"] == "child-agent"
    assert headers["x-switchyard-turn-id"] == "trace-abc"
    assert headers["x-switchyard-session-final"] == "true"
    assert headers["x-claude-code-parent-agent-id"] == "parent-agent"
    assert headers["user-agent"] == "claude-code/1.0"


@pytest.mark.asyncio
async def test_malformed_metadata_identifiers_and_control_header_values_are_dropped(
    hook: SwitchyardForwardAuth,
):
    kwargs = _kwargs(
        headers={
            "authorization": "Bearer caller-token",
            "x-litellm-session-id": "header-session",
            "user-agent": "claude\x01agent",
        }
    )
    kwargs["metadata"] = {
        "model_group": _ROUTE_GROUP,
        "session_id": "metadata-session",
        "agent_id": "child\nagent",
        "litellm_session_id_inferred": True,
        "_session_identity_model_group": _ROUTE_GROUP,
        "_session_identity_scope": "key:key-hash",
        "user_api_key_hash": "key-hash",
    }
    out = await hook.async_pre_call_deployment_hook(kwargs, "acompletion")

    headers = out["extra_headers"]
    assert headers["x-switchyard-session-id"] == "header-session"
    assert "x-switchyard-agent-id" not in headers
    assert "user-agent" not in headers


@pytest.mark.asyncio
async def test_metadata_session_identifier_control_characters_are_not_forwarded(
    hook: SwitchyardForwardAuth,
):
    kwargs = _kwargs(headers={"authorization": "Bearer caller-token"})
    kwargs["metadata"] = {
        "model_group": _ROUTE_GROUP,
        "session_id": "metadata\nsession",
        "litellm_session_id_inferred": True,
        "_session_identity_model_group": _ROUTE_GROUP,
        "_session_identity_scope": "key:key-hash",
        "user_api_key_hash": "key-hash",
    }
    out = await hook.async_pre_call_deployment_hook(kwargs, "acompletion")

    assert "x-switchyard-session-id" not in out["extra_headers"]
    assert "x-litellm-session-id" not in out["extra_headers"]


class _FakeCache:
    def __init__(self, values: dict[str, object]) -> None:
        self._values = values

    async def async_get_cache(self, key: str) -> object:
        return self._values.get(key)


class _FakeRouter:
    def __init__(self, deployments: dict[str, list[object]], values: dict[str, object]) -> None:
        self._deployments = deployments
        self.cache = _FakeCache(values)

    def get_model_list(self, model_name: str) -> list[object]:
        return self._deployments.get(model_name, [])


@pytest.mark.asyncio
async def test_tier_capacity_snapshot_is_forwarded_for_saturated_tiers(
    monkeypatch: pytest.MonkeyPatch,
):
    import litellm_hooks.switchyard_forward_auth as hook_module

    async def no_cooldowns(_router: object) -> frozenset[str]:
        return frozenset()

    monkeypatch.setattr(hook_module, "_cooldown_ids", no_cooldowns)
    monkeypatch.setenv("SWITCHYARD_TIER_EFFICIENT_MODEL", "efficient-model")
    monkeypatch.setenv("SWITCHYARD_TIER_CAPABLE_MODEL", "capable-model")
    monkeypatch.setenv("SWITCHYARD_TIER_REASONER_MODEL", "reasoner-model")
    router = _FakeRouter(
        {
            "efficient-model": [
                {
                    "model_info": {"id": "eff-1"},
                    "litellm_params": {"max_parallel_requests": 8},
                }
            ],
            "capable-model": [
                {
                    "model_info": {"id": "cap-1"},
                    "litellm_params": {"max_parallel_requests": 8},
                }
            ],
            "reasoner-model": [],
        },
        {"efficient-model_request_count:eff-1": 2, "capable-model_request_count:cap-1": 8},
    )
    hook = SwitchyardForwardAuth(router=lambda: router)
    out = await hook.async_pre_call_deployment_hook(
        _kwargs(headers={"authorization": "Bearer caller-token"}), "acompletion"
    )

    import json

    snapshot = json.loads(out["extra_headers"]["x-switchyard-tier-capacity"])
    assert snapshot["tiers"]["efficient"]["rho"] == 0.25
    assert snapshot["tiers"]["efficient"]["headroom"] == 0.75
    assert snapshot["tiers"]["capable"]["rho"] == 1.0
    assert snapshot["tiers"]["reasoner"]["healthy"] is False


@pytest.mark.asyncio
async def test_capacity_snapshot_is_omitted_when_router_is_unavailable(
    hook: SwitchyardForwardAuth,
):
    out = await hook.async_pre_call_deployment_hook(
        _kwargs(
            headers={
                "authorization": "Bearer caller-token",
                "x-switchyard-tier-capacity": '{"tiers":{"capable":{"rho":0}}}',
            }
        ),
        "acompletion",
    )

    assert "x-switchyard-tier-capacity" not in out["extra_headers"]


@pytest.mark.asyncio
async def test_forged_routing_headers_are_not_trusted(hook: SwitchyardForwardAuth):
    out = await hook.async_pre_call_deployment_hook(
        _kwargs(
            headers={
                "authorization": "Bearer caller-token",
                "x-switchyard-session-id": "forged-session",
                "x-switchyard-agent-id": "forged-agent",
                "x-switchyard-task-id": "forged-task",
                "x-switchyard-session-final": "true",
                "x-task-id": "forged-task",
            }
        ),
        "acompletion",
    )

    headers = out["extra_headers"]
    assert "x-switchyard-session-id" not in headers
    assert "x-switchyard-agent-id" not in headers
    assert "x-switchyard-task-id" not in headers
    assert "x-switchyard-session-final" not in headers
    assert "x-task-id" not in headers


@pytest.mark.asyncio
async def test_caller_scope_is_hashed_and_distinguishes_callers(hook: SwitchyardForwardAuth):
    first = _kwargs(headers={"authorization": "Bearer caller-token"})
    first["metadata"] = {"model_group": _ROUTE_GROUP, "user_api_key_hash": "key-alice"}
    second = _kwargs(headers={"authorization": "Bearer caller-token"})
    second["metadata"] = {"model_group": _ROUTE_GROUP, "user_api_key_hash": "key-bob"}
    first_out = await hook.async_pre_call_deployment_hook(first, "acompletion")
    second_out = await hook.async_pre_call_deployment_hook(second, "acompletion")

    first_scope = first_out["extra_headers"]["x-switchyard-caller-scope"]
    second_scope = second_out["extra_headers"]["x-switchyard-caller-scope"]
    assert first_scope != second_scope
    assert "key-alice" not in first_scope
    assert len(first_scope) == 32


@pytest.mark.asyncio
async def test_forwarded_credential_must_match_authenticated_identity(hook: SwitchyardForwardAuth):
    kwargs = _kwargs(headers={"authorization": "Bearer caller-token"})
    kwargs["metadata"] = {
        "model_group": _ROUTE_GROUP,
        "user_api_key_auth": {"api_key": "different-key"},
    }

    with pytest.raises(ValueError, match="authenticated identity"):
        await hook.async_pre_call_deployment_hook(kwargs, "acompletion")


@pytest.mark.asyncio
async def test_forwarded_credential_matches_hashed_authenticated_identity(hook: SwitchyardForwardAuth):
    kwargs = _kwargs(headers={"authorization": "Bearer caller-token"})
    kwargs["metadata"] = {
        "model_group": _ROUTE_GROUP,
        "user_api_key_auth": {"api_key": hashlib.sha256(b"caller-token").hexdigest()},
    }

    out = await hook.async_pre_call_deployment_hook(kwargs, "acompletion")

    assert _authorization(out["extra_headers"]) == ["Bearer caller-token"]


@pytest.mark.asyncio
async def test_oversized_session_identifier_is_dropped(hook: SwitchyardForwardAuth):
    out = await hook.async_pre_call_deployment_hook(
        _kwargs(
            headers={
                "authorization": "Bearer caller-token",
                "x-litellm-session-id": "s" * 300,
            }
        ),
        "acompletion",
    )

    assert "x-switchyard-session-id" not in out["extra_headers"]


@pytest.mark.asyncio
async def test_cooldown_lookup_failure_is_conservative(monkeypatch: pytest.MonkeyPatch):
    import litellm_hooks.switchyard_forward_auth as hook_module

    async def unavailable(_router: object) -> None:
        return None

    monkeypatch.setattr(hook_module, "_cooldown_ids", unavailable)
    router = _FakeRouter(
        {"efficient-model": [{"model_info": {"id": "eff-1"}, "litellm_params": {"max_parallel_requests": 8}}]},
        {"efficient-model_request_count:eff-1": 1},
    )
    monkeypatch.setenv("SWITCHYARD_TIER_MODELS", '{"efficient":"efficient-model"}')
    hook = SwitchyardForwardAuth(router=lambda: router)
    out = await hook.async_pre_call_deployment_hook(
        _kwargs(headers={"authorization": "Bearer caller-token"}), "acompletion"
    )

    import json

    snapshot = json.loads(out["extra_headers"]["x-switchyard-tier-capacity"])
    assert snapshot["degraded"] == "cooldown_unavailable"
    assert snapshot["tiers"]["efficient"]["healthy"] is None
    assert "rho" not in snapshot["tiers"]["efficient"]


@pytest.mark.asyncio
async def test_usage_v2_does_not_read_legacy_capacity_keys(monkeypatch: pytest.MonkeyPatch):
    import litellm_hooks.switchyard_forward_auth as hook_module

    async def no_cooldowns(_router: object) -> frozenset[str]:
        return frozenset()

    monkeypatch.setattr(hook_module, "_cooldown_ids", no_cooldowns)
    router = _FakeRouter(
        {"efficient-model": [{"model_info": {"id": "eff-1"}, "litellm_params": {"max_parallel_requests": 8}}]},
        {"efficient-model_request_count:eff-1": 4},
    )
    router.routing_strategy = "usage-based-routing-v2"
    monkeypatch.setenv("SWITCHYARD_TIER_MODELS", '{"efficient":"efficient-model"}')
    hook = SwitchyardForwardAuth(router=lambda: router)
    out = await hook.async_pre_call_deployment_hook(
        _kwargs(headers={"authorization": "Bearer caller-token"}), "acompletion"
    )

    import json

    snapshot = json.loads(out["extra_headers"]["x-switchyard-tier-capacity"])
    assert "rho" not in snapshot["tiers"]["efficient"]
    assert "in_flight" not in snapshot["tiers"]["efficient"]


@pytest.mark.asyncio
async def test_prometheus_metrics_are_merged_with_schema_and_confidence(
    monkeypatch: pytest.MonkeyPatch,
):
    import litellm_hooks.switchyard_forward_auth as hook_module

    import litellm.integrations.prometheus_helpers.prometheus_api as prom_api

    async def no_cooldowns(_router: object) -> frozenset[str]:
        return frozenset()

    async def fake_query(expression: str) -> list[dict[str, object]]:
        if "litellm_llm_api_latency_metric_bucket" in expression:
            quantile = "0.90" if "0.90" in expression else "0.50"
            value = "0.8" if quantile == "0.90" else "0.3"
            return [{"metric": {"model_group": "efficient-model"}, "value": [0, value]}]
        if "litellm_llm_api_latency_metric_count" in expression:
            return [{"metric": {"model_group": "efficient-model"}, "value": [0, "12"]}]
        if "litellm_deployment_failure_responses_total" in expression:
            return [{"metric": {"model_group": "efficient-model"}, "value": [0, "1"]}]
        if "litellm_deployment_total_requests_total" in expression:
            return [{"metric": {"model_group": "efficient-model"}, "value": [0, "20"]}]
        if "in_progress" in expression:
            return [{"metric": {"model_id": "eff-1"}, "value": [0, "3"]}]
        return []

    monkeypatch.setattr(prom_api, "query_prometheus_instant", fake_query)
    monkeypatch.setattr(hook_module, "_cooldown_ids", no_cooldowns)
    monkeypatch.setenv("SWITCHYARD_TIER_MODELS", '{"efficient":"efficient-model"}')
    router = _FakeRouter(
        {
            "efficient-model": [
                {
                    "model_info": {"id": "eff-1"},
                    "litellm_params": {"max_parallel_requests": 8},
                }
            ]
        },
        {},
    )
    hook = SwitchyardForwardAuth(router=lambda: router)
    snapshot = await hook._build_capacity_snapshot(include_prometheus=True)

    assert snapshot is not None
    assert snapshot["source"] == "prometheus+router"
    entry = snapshot["tiers"]["efficient"]
    assert entry["latency_ms_p50"] == 300
    assert entry["latency_ms_p90"] == 800
    assert entry["latency_samples"] == 12
    assert entry["failure_rate"] == 1 / 20
    assert entry["request_rate"] == 20
    assert entry["in_flight"] == 3
    assert entry["rho"] == 3 / 8
    assert entry["latency_confidence"] == "medium"


@pytest.mark.asyncio
async def test_response_headers_hook_propagates_switchyard_decision_id(hook: SwitchyardForwardAuth):
    class _Response:
        _hidden_params = {
            "additional_headers": {"llm_provider-x-switchyard-decision-id": "0195f5f5-0000-7000-8000-000000000001"}
        }

    headers = await hook.async_post_call_response_headers_hook(
        {"metadata": {"model_group": _ROUTE_GROUP}}, None, _Response()
    )

    assert headers == {"x-switchyard-decision-id": "0195f5f5-0000-7000-8000-000000000001"}


@pytest.mark.asyncio
async def test_response_headers_hook_ignores_other_groups_and_missing_id(hook: SwitchyardForwardAuth):
    class _Response:
        headers = {"x-switchyard-decision-id": "0195f5f5-0000-7000-8000-000000000001"}

    assert (
        await hook.async_post_call_response_headers_hook(
            {"metadata": {"model_group": "deepseek-ai/DeepSeek-V4.1-Flash"}}, None, _Response()
        )
        is None
    )
    assert (
        await hook.async_post_call_response_headers_hook({"metadata": {"model_group": _ROUTE_GROUP}}, None, object())
        is None
    )
    headers = await hook.async_post_call_response_headers_hook({"model": _ROUTE_GROUP}, None, _Response())
    assert headers == {"x-switchyard-decision-id": "0195f5f5-0000-7000-8000-000000000001"}


def test_default_tier_model_map_covers_the_dev_route_tiers() -> None:
    import litellm_hooks.switchyard_forward_auth as hook_module

    toml_path = Path(__file__).resolve().parents[2] / "deploy" / "dev" / "switchyard" / "switchyard.toml"
    config = tomllib.loads(toml_path.read_text())
    route = config["routes"]["adeo_auto"]
    expected = {
        tier["id"]: config["targets"][tier["target"]]["id"] for tier in route["tiers"]
    }
    defaults = {tier: model for tier, _, model in hook_module._TIER_MODEL_DEFAULTS}
    assert {tier: defaults.get(tier) for tier in expected} == expected, (
        "hook tier-to-model defaults drifted from the dev Switchyard route plan"
    )
