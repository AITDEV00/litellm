"""Restore the caller's own gateway credential onto Switchyard-bound requests.

`adeo/auto` is a normal LiteLLM deployment pointing at an in-cluster Switchyard.
Switchyard's routes answer by calling back into this same gateway for a
concrete child model, and its `llm_client` sets `forward_auth = true`, so it
replays whatever credential arrived on the request it was given. That is what
keeps the child call billed to the originating caller instead of a router
service identity.

LiteLLM does not put the caller's raw bearer on the outbound request. It
authenticates the caller and then substitutes nothing: the outbound headers come
from the deployment's `extra_headers`, and the deployment deliberately has no
`api_key` and no static `Authorization`, so it cannot substitute a service key.
This hook is the one place that supplies the credential, and it copies the header
the caller actually sent.

Scope is an exact allowlist, not a prefix. A prefix match on `adeo/auto` would
silently also cover future groups such as `adeo/auto-expensive`, forwarding a
caller credential to a model nobody vetted for that behaviour. Literal set
membership means a new route has to be added here deliberately and reviewed.
Every other model group passes through untouched, so no other provider ever
receives a forwarded header it did not ask for.

The hook never writes a token into metadata, the request body, tags, cache keys,
or model selection. It only rewrites the outbound header map, which LiteLLM
already treats as secret and redacts in logs.

Session identity: Switchyard's stage_cascade keys tier holds and per-session
state on `x-switchyard-session-id`, so a caller that never gets one there is
stateless to the router and pays a judge consult on every turn. Callers that
send `x-litellm-session-id` are mapped as before. Callers that only send a
vendor-less `x-session-id` (opencode) fall back to that header; it is also
forwarded verbatim so the child gateway call re-adopts the same id and the
parent and child spend rows share one session. When LiteLLM resolved a
session id without an inbound header, the hook falls back to the request
metadata and forwards the agent lineage and turn id alongside it.

The hook also publishes a per-tier capacity snapshot header built from the
gateway router's in-flight and cooldown state. Switchyard uses that snapshot
to avoid optional escalation into a saturated higher tier.
"""

import json
import os
import time
from collections.abc import Callable
from typing import Final

from litellm.integrations.custom_logger import CustomLogger

_ROUTE_MODEL_GROUPS: Final = frozenset(
    {
        "adeo/auto",
    }
)

_AUTHORIZATION: Final = "authorization"
_CONTENT_TYPE: Final = "content-type"
_JSON_CONTENT_TYPE: Final = "application/json"
_STREAM_SESSION: Final = "x-litellm-session-id"
_CALLER_SESSION: Final = "x-session-id"
_LITELLM_TRACE: Final = "x-litellm-trace-id"
_SWITCHYARD_SESSION: Final = "x-switchyard-session-id"
_SWITCHYARD_TURN: Final = "x-switchyard-turn-id"
_SWITCHYARD_REQUEST: Final = "x-switchyard-request-id"
_SWITCHYARD_AGENT: Final = "x-switchyard-agent-id"
_LITELLM_AGENT: Final = "x-litellm-agent-id"
_SWITCHYARD_SESSION_FINAL: Final = "x-switchyard-session-final"
_DYNAMO_SESSION_FINAL: Final = "x-dynamo-session-final"
_TIER_CAPACITY: Final = "x-switchyard-tier-capacity"
_TIER_MODEL_DEFAULTS: Final = (
    ("efficient", "SWITCHYARD_TIER_EFFICIENT_MODEL", "deepseek-ai/DeepSeek-V4.1-Flash"),
    ("capable", "SWITCHYARD_TIER_CAPABLE_MODEL", "zai-org/GLM-5.3"),
    ("reasoner", "SWITCHYARD_TIER_REASONER_MODEL", "moonshotai/Kimi-K3.1-Pro"),
)
_DEFAULT_MAX_PARALLEL_REQUESTS: Final = 8

_CORRELATION: Final = frozenset(
    {
        "traceparent",
        "tracestate",
        "baggage",
        "x-request-id",
        "user-agent",
        _STREAM_SESSION,
        _CALLER_SESSION,
        _LITELLM_TRACE,
        _SWITCHYARD_SESSION,
        _SWITCHYARD_TURN,
        _SWITCHYARD_REQUEST,
        _SWITCHYARD_AGENT,
        _LITELLM_AGENT,
        _SWITCHYARD_SESSION_FINAL,
        _DYNAMO_SESSION_FINAL,
        "x-switchyard-parent-agent-id",
        "x-switchyard-is-subagent",
        "x-switchyard-agent-kind",
        "x-switchyard-agent-role",
        "x-switchyard-task-id",
        "x-switchyard-task-kind",
        "x-claude-code-session-id",
        "x-claude-code-agent-id",
        "x-claude-code-parent-agent-id",
        "x-codex-turn-metadata",
        "x-codex-parent-thread-id",
        "x-openai-subagent",
        "x-dynamo-session-id",
        "x-dynamo-parent-session-id",
        "x-nemo-relay-session-id",
        "x-nemo-relay-subagent-id",
        "session-id",
        "thread-id",
        "x-task-id",
    }
)

_HOP_BY_HOP: Final = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)

_GATEWAY_OWNED: Final = frozenset(
    {
        "host",
        "content-length",
        "cookie",
        "x-litellm-api-key",
        "x-litellm-api-key-header",
        "proxy-authorization",
    }
)

_BEARER_PREFIX: Final = "bearer "


def _default_router() -> object | None:
    try:
        from litellm.proxy.proxy_server import llm_router

        return llm_router
    except Exception:  # noqa: BLE001  # router state is optional; routing still works without it
        return None


def _tier_models() -> tuple[tuple[str, str], ...]:
    return tuple(
        (tier, os.environ.get(env_name) or default_model) for tier, env_name, default_model in _TIER_MODEL_DEFAULTS
    )


def _deployment_id(deployment: object) -> str | None:
    if not isinstance(deployment, dict):
        return None
    model_info = deployment.get("model_info")
    if isinstance(model_info, dict):
        value = model_info.get("id")
        if isinstance(value, str) and value:
            return value
    litellm_params = deployment.get("litellm_params")
    if isinstance(litellm_params, dict):
        nested = litellm_params.get("model_info")
        if isinstance(nested, dict):
            value = nested.get("id")
            if isinstance(value, str) and value:
                return value
    return None


def _max_parallel_requests(deployment: object) -> int:
    if not isinstance(deployment, dict):
        return _DEFAULT_MAX_PARALLEL_REQUESTS
    for container in (deployment.get("litellm_params"), deployment.get("model_info")):
        if isinstance(container, dict):
            value = container.get("max_parallel_requests")
            if isinstance(value, int) and value > 0:
                return value
    return _DEFAULT_MAX_PARALLEL_REQUESTS


async def _cooldown_ids(router: object) -> frozenset[str] | None:
    try:
        from litellm.router_utils.cooldown_handlers import async_get_cooldown_deployments

        result = await async_get_cooldown_deployments(litellm_router_instance=router, parent_otel_span=None)
    except Exception:  # noqa: BLE001  # missing or unreadable cooldown state is not fatal
        return None
    if not isinstance(result, (list, tuple, set, frozenset)):
        return None
    return frozenset(str(item) for item in result)


async def _cache_value(router: object, key: str) -> object:
    cache = getattr(router, "cache", None)
    if cache is None:
        return None
    try:
        getter = getattr(cache, "async_get_cache")
        return await getter(key=key)
    except Exception:  # noqa: BLE001  # capacity telemetry must never block the request
        return None


class SwitchyardForwardAuth(CustomLogger):
    """Copies the caller bearer onto the Switchyard route groups and nothing else."""

    def __init__(
        self,
        router: Callable[[], object | None] | None = None,
    ) -> None:
        super().__init__()
        self._router = router or _default_router

    async def _capacity_snapshot(self) -> dict[str, object] | None:
        router = self._router()
        if router is None:
            return None
        try:
            cooldowns = await _cooldown_ids(router)
            now_ms = int(time.time() * 1000)
            tiers: dict[str, object] = {}
            for tier, model_group in _tier_models():
                raw_deployments = getattr(router, "get_model_list")(model_name=model_group)
                deployments = raw_deployments if isinstance(raw_deployments, list) else []
                healthy_deployments = [
                    deployment
                    for deployment in deployments
                    if _deployment_id(deployment) is not None
                    and (cooldowns is None or _deployment_id(deployment) not in cooldowns)
                ]
                if not healthy_deployments:
                    tiers[tier] = {
                        "healthy": False,
                        "rho": 1.0,
                        "headroom": 0.0,
                        "updated_at_ms": now_ms,
                    }
                    continue
                in_flight = 0
                latency_samples: list[float] = []
                capacity = 0
                latency_map = await _cache_value(router, f"{model_group}_map")
                for deployment in healthy_deployments:
                    deployment_id = _deployment_id(deployment)
                    if deployment_id is None:
                        continue
                    capacity += _max_parallel_requests(deployment)
                    count = await _cache_value(router, f"{model_group}_request_count:{deployment_id}")
                    if isinstance(count, (int, float)):
                        in_flight += max(0, int(count))
                    if isinstance(latency_map, dict):
                        per_deployment = latency_map.get(deployment_id)
                        if isinstance(per_deployment, dict):
                            for key in ("time_to_first_token_seconds", "latency"):
                                values = per_deployment.get(key)
                                if isinstance(values, list):
                                    latency_samples.extend(
                                        float(value) for value in values if isinstance(value, (int, float))
                                    )
                rho = min(1.0, in_flight / max(1, capacity))
                entry: dict[str, object] = {
                    "healthy": True,
                    "rho": rho,
                    "headroom": max(0.0, 1.0 - rho),
                    "updated_at_ms": now_ms,
                }
                if latency_samples:
                    entry["latency_ms"] = max(latency_samples) * 1000.0
                tiers[tier] = entry
            return {"tiers": tiers}
        except Exception:  # noqa: BLE001  # capacity telemetry must never block the request
            return None

    async def async_pre_call_deployment_hook(
        self, kwargs: dict[str, object], call_type: object
    ) -> dict[str, object] | None:
        model_group = _model_group(kwargs)
        if model_group not in _ROUTE_MODEL_GROUPS:
            return None

        inbound = _inbound_headers(kwargs)
        credential = _bearer(inbound)
        if credential is None:
            raise ValueError(
                f"{model_group} requires an authenticated caller: no bearer "
                "credential was available to forward to the router"
            )

        forwarded = {name: value for name, value in inbound.items() if name in _CORRELATION}
        session = forwarded.get(_STREAM_SESSION) or forwarded.get(_CALLER_SESSION)
        if session and _SWITCHYARD_SESSION not in forwarded:
            forwarded[_SWITCHYARD_SESSION] = session
        if _SWITCHYARD_SESSION not in forwarded:
            metadata_session = _metadata_session_id(kwargs, model_group)
            if metadata_session is not None:
                forwarded[_SWITCHYARD_SESSION] = metadata_session
                forwarded[_STREAM_SESSION] = forwarded.get(_STREAM_SESSION) or metadata_session
        trace = forwarded.get(_LITELLM_TRACE)
        if trace and _SWITCHYARD_REQUEST not in forwarded:
            forwarded[_SWITCHYARD_REQUEST] = trace
        if trace and _SWITCHYARD_TURN not in forwarded:
            forwarded[_SWITCHYARD_TURN] = trace
        agent = _metadata_agent_id(kwargs) or forwarded.get(_LITELLM_AGENT)
        if agent and _SWITCHYARD_AGENT not in forwarded:
            forwarded[_SWITCHYARD_AGENT] = agent
        capacity = await self._capacity_snapshot()
        if capacity is not None:
            forwarded[_TIER_CAPACITY] = json.dumps(capacity, separators=(",", ":"))

        keep = {
            name: value
            for name, value in _without_credentials(_outbound_extra_headers(kwargs)).items()
            if name not in _HOP_BY_HOP and name not in _GATEWAY_OWNED
        }
        # The outbound header map is replaced wholesale, so the body's content
        # type has to be restated or the upstream rejects the request as not JSON.
        outbound = {
            _CONTENT_TYPE: _JSON_CONTENT_TYPE,
            **keep,
            **forwarded,
            _AUTHORIZATION: credential,
        }

        return {key: value for key, value in kwargs.items() if key != "secret_fields"} | {"extra_headers": outbound}


def _model_group(kwargs: dict[str, object]) -> str | None:
    for metadata_key in ("metadata", "litellm_metadata"):
        metadata = kwargs.get(metadata_key)
        if not isinstance(metadata, dict):
            continue
        model_group = metadata.get("model_group")
        if isinstance(model_group, str) and model_group:
            return model_group
    return None


def _metadata_value(kwargs: dict[str, object], key: str) -> object | None:
    for metadata_key in ("metadata", "litellm_metadata"):
        metadata = kwargs.get(metadata_key)
        if isinstance(metadata, dict) and metadata.get(key) is not None:
            return metadata.get(key)
    return None


def _caller_scope(kwargs: dict[str, object]) -> str:
    auth = _metadata_value(kwargs, "user_api_key_auth")
    for obj in (auth,):
        if obj is None:
            continue
        if isinstance(obj, dict):
            api_key = obj.get("api_key")
            user_id = obj.get("user_id")
        else:
            api_key = getattr(obj, "api_key", None)
            user_id = getattr(obj, "user_id", None)
        if isinstance(api_key, str) and api_key:
            return f"key:{api_key}"
        if isinstance(user_id, str) and user_id:
            return f"user:{user_id}"
    api_key_hash = _metadata_value(kwargs, "user_api_key_hash") or _metadata_value(kwargs, "user_api_key")
    if isinstance(api_key_hash, str) and api_key_hash:
        return f"key:{api_key_hash}"
    user_id = _metadata_value(kwargs, "user_api_key_user_id")
    if isinstance(user_id, str) and user_id:
        return f"user:{user_id}"
    return "anonymous"


def _metadata_session_id(kwargs: dict[str, object], model_group: str) -> str | None:
    for metadata_key in ("metadata", "litellm_metadata"):
        metadata = kwargs.get(metadata_key)
        if not isinstance(metadata, dict):
            continue
        session_id = metadata.get("session_id")
        if not isinstance(session_id, str) or not session_id.strip():
            continue
        if metadata.get("litellm_session_id_generated") is True:
            continue
        if metadata.get("litellm_session_id_inferred") is True:
            if metadata.get("_session_identity_model_group") != model_group:
                continue
            expected_scope = metadata.get("_session_identity_scope")
            if isinstance(expected_scope, str) and expected_scope != _caller_scope(kwargs):
                continue
        return session_id
    return None


def _metadata_agent_id(kwargs: dict[str, object]) -> str | None:
    for metadata_key in ("metadata", "litellm_metadata"):
        metadata = kwargs.get(metadata_key)
        if not isinstance(metadata, dict):
            continue
        agent_id = metadata.get("agent_id")
        if isinstance(agent_id, str) and agent_id.strip():
            return agent_id
    return None


def _inbound_headers(kwargs: dict[str, object]) -> dict[str, str]:
    """Lower-cased caller headers, so lookups and comparisons are case-insensitive."""
    secret_fields = kwargs.get("secret_fields")
    if not isinstance(secret_fields, dict):
        return {}
    raw = secret_fields.get("raw_headers")
    if not isinstance(raw, dict):
        return {}
    return {str(name).lower(): value for name, value in raw.items() if isinstance(value, str) and value}


def _outbound_extra_headers(kwargs: dict[str, object]) -> dict[str, str]:
    extra_headers = kwargs.get("extra_headers")
    if not isinstance(extra_headers, dict):
        return {}
    return {str(name): str(value) for name, value in extra_headers.items() if isinstance(value, str)}


def _without_credentials(headers: dict[str, str]) -> dict[str, str]:
    """Drop any static Authorization the deployment may carry.

    `extra_headers` is deployment config, so a stale `Authorization` or gateway
    key there would compete with the caller's own credential. Neither may
    survive into the merged map.
    """
    return {
        name.lower(): value
        for name, value in headers.items()
        if name.lower() not in {_AUTHORIZATION, "x-litellm-api-key", "x-litellm-api-key-header"}
    }


def _bearer(inbound: dict[str, str]) -> str | None:
    """Extract the token from a well-formed `Bearer <token>` header.

    Only `Bearer` followed by a single non-whitespace token is accepted. Every
    other shape is malformed rather than authenticated, so it returns None and
    the caller fails closed with no service-key fallback:

    - no header, or an empty/whitespace-only one
    - a bare token with no scheme (`sk-abc`), whose scheme we would be guessing
    - `Bearer` with nothing after it, or with only whitespace
    - any other scheme (`Basic ...`, `Token ...`)
    - a token that itself contains whitespace, which no bearer token may
    """
    credential = inbound.get(_AUTHORIZATION, "").strip()
    if not credential:
        return None
    scheme, separator, token = credential.partition(" ")
    if not separator or scheme.lower() != _BEARER_PREFIX.strip():
        return None
    token = token.strip()
    if not token or any(character.isspace() for character in token):
        return None
    return f"Bearer {token}"


switchyard_forward_auth = SwitchyardForwardAuth()
