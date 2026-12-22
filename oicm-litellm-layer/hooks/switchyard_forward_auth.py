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

import asyncio
import hashlib
import hmac
import json
import math
import os
import time
from collections.abc import Callable, Mapping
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
_SWITCHYARD_CALLER_SCOPE: Final = "x-switchyard-caller-scope"
_SWITCHYARD_DECISION_ID: Final = "x-switchyard-decision-id"
_DYNAMO_SESSION_FINAL: Final = "x-dynamo-session-final"
_TIER_CAPACITY: Final = "x-switchyard-tier-capacity"
_TIER_MODELS_ENV: Final = "SWITCHYARD_TIER_MODELS"
_TIER_MODEL_DEFAULTS: Final = (
    ("efficient", "SWITCHYARD_TIER_EFFICIENT_MODEL", "deepseek-ai/DeepSeek-V4.1-Flash"),
    ("capable", "SWITCHYARD_TIER_CAPABLE_MODEL", "zai-org/GLM-5.3"),
    ("reasoner", "SWITCHYARD_TIER_REASONER_MODEL", "moonshotai/Kimi-K3.1-Pro"),
)
_MAX_IDENTIFIER_CHARS: Final = 256
_MAX_HEADER_CHARS: Final = 4096
_MAX_CAPACITY_HEADER_BYTES: Final = 8192
_SNAPSHOT_SCHEMA_VERSION: Final = 1
_SNAPSHOT_REFRESH_SECONDS: Final = 15.0
_SNAPSHOT_MAX_AGE_SECONDS: Final = 60.0
_SAFE_CORRELATION: Final = frozenset(
    {
        "traceparent",
        "tracestate",
        "baggage",
        "x-request-id",
        "user-agent",
    }
)
_SAFE_EXTRA_HEADERS: Final = _SAFE_CORRELATION
_STRIPPED_INBOUND_PREFIXES: Final = (
    "x-switchyard-",
    "x-litellm-",
    "x-dynamo-",
    "x-nemo-relay-",
    "x-claude-code-",
    "x-codex-",
)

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


def _valid_identifier(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > _MAX_IDENTIFIER_CHARS:
        return None
    if any(ord(character) < 32 or ord(character) == 127 for character in text):
        return None
    return text


def _valid_header_value(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > _MAX_HEADER_CHARS or "\r" in text or "\n" in text:
        return None
    return text


def _tier_models() -> tuple[tuple[str, str], ...]:
    raw = os.environ.get(_TIER_MODELS_ENV)
    if raw:
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            tiers = tuple(
                (tier, model)
                for tier, model in parsed.items()
                if isinstance(tier, str)
                and tier
                and isinstance(model, str)
                and model
                and _valid_identifier(tier) is not None
                and _valid_identifier(model) is not None
            )
            if tiers:
                return tiers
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


def _max_parallel_requests(deployment: object) -> int | None:
    if not isinstance(deployment, dict):
        return None
    for container in (deployment.get("litellm_params"), deployment.get("model_info")):
        if isinstance(container, dict):
            value = container.get("max_parallel_requests")
            if isinstance(value, int) and value > 0:
                return value
    return None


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
        refresh_interval_s: float = _SNAPSHOT_REFRESH_SECONDS,
        max_age_s: float = _SNAPSHOT_MAX_AGE_SECONDS,
        refresh_timeout_s: float = 12.0,
    ) -> None:
        super().__init__()
        self._router = router or _default_router
        self._refresh_interval_s = refresh_interval_s
        self._max_age_s = max_age_s
        self._refresh_timeout_s = refresh_timeout_s
        self._snapshot: dict[str, object] | None = None
        self._snapshot_captured_at = 0.0
        self._snapshot_task: asyncio.Task[None] | None = None

    async def _prometheus_metrics_by_group(
        self, model_groups: dict[str, str], router: object
    ) -> dict[str, dict[str, object]]:
        try:
            from litellm.integrations.prometheus_helpers.prometheus_api import query_prometheus_instant
        except Exception:  # noqa: BLE001  # metric helper is optional
            return {}
        queries = {
            "latency_ms_p50": "histogram_quantile(0.50, sum by (le, model_group) (rate(litellm_llm_api_latency_metric_bucket[2m])))",
            "latency_ms_p90": "histogram_quantile(0.90, sum by (le, model_group) (rate(litellm_llm_api_latency_metric_bucket[2m])))",
            "latency_ms_p50_baseline": "histogram_quantile(0.50, sum by (le, model_group) (rate(litellm_llm_api_latency_metric_bucket[10m])))",
            "latency_ms_p90_baseline": "histogram_quantile(0.90, sum by (le, model_group) (rate(litellm_llm_api_latency_metric_bucket[10m])))",
            "latency_samples": "sum by (model_group) (increase(litellm_llm_api_latency_metric_count[2m]))",
            "ttft_ms_p50": "histogram_quantile(0.50, sum by (le, model_group) (rate(litellm_llm_api_time_to_first_token_metric_bucket[2m])))",
            "failure_rate": "sum by (model_group) (rate(litellm_deployment_failure_responses_total[2m]))",
            "request_rate": "sum by (model_group) (rate(litellm_deployment_total_requests_total[2m]))",
            "in_flight_by_model": "sum by (model_id) (litellm_deployment_in_progress_requests)",
        }
        metrics: dict[str, dict[str, object]] = {}
        for key, expression in queries.items():
            try:
                raw = await asyncio.wait_for(query_prometheus_instant(expression), timeout=2.0)
            except Exception:  # noqa: BLE001  # Prometheus is optional and best-effort
                continue
            if not isinstance(raw, list):
                continue
            for entry in raw:
                if not isinstance(entry, dict):
                    continue
                labels = entry.get("metric")
                value_pair = entry.get("value")
                if not isinstance(labels, dict) or not isinstance(value_pair, list) or len(value_pair) < 2:
                    continue
                try:
                    value = float(value_pair[1])
                except (TypeError, ValueError):
                    continue
                if not math.isfinite(value):
                    continue
                if key == "in_flight_by_model":
                    model_id = labels.get("model_id")
                    if not isinstance(model_id, str) or model_id not in model_groups:
                        continue
                    tier = model_groups[model_id]
                    metrics.setdefault(tier, {})
                    metrics[tier]["in_flight"] = metrics[tier].get("in_flight", 0) + value
                    continue
                group = labels.get("model_group")
                if not isinstance(group, str) or not group:
                    continue
                tier = model_groups.get(group)
                if tier is None:
                    continue
                if key in (
                    "latency_ms_p50",
                    "latency_ms_p90",
                    "latency_ms_p50_baseline",
                    "latency_ms_p90_baseline",
                    "ttft_ms_p50",
                ):
                    value *= 1000.0
                metrics.setdefault(tier, {})[key] = value
        return metrics

    async def _build_capacity_snapshot(self, include_prometheus: bool = False) -> dict[str, object] | None:
        router = self._router()
        if router is None:
            return None
        cooldowns = await _cooldown_ids(router)
        routing_strategy = getattr(router, "routing_strategy", None)
        legacy_cache_available = routing_strategy != "usage-based-routing-v2"
        now_ms = int(time.time() * 1000)
        tiers: dict[str, object] = {}
        model_group_by_tier = dict(_tier_models())
        deployment_to_tier: dict[str, str] = {}
        for tier, model_group in _tier_models():
            try:
                raw_deployments = getattr(router, "get_model_list")(model_name=model_group)
            except Exception:  # noqa: BLE001  # one unreadable tier must not poison the snapshot
                raw_deployments = None
            deployments = raw_deployments if isinstance(raw_deployments, list) else []
            ids = [deployment_id for deployment in deployments if (deployment_id := _deployment_id(deployment))]
            for deployment_id in ids:
                deployment_to_tier[deployment_id] = tier
            if not deployments:
                tiers[tier] = {
                    "healthy": False,
                    "updated_at_ms": now_ms,
                }
                continue
            if cooldowns is None:
                healthy_deployments: list[object] = []
                healthy: bool | None = None
            else:
                healthy_deployments = [
                    deployment for deployment in deployments if _deployment_id(deployment) not in cooldowns
                ]
                healthy = bool(healthy_deployments) if ids else False
            limits = [_max_parallel_requests(deployment) for deployment in healthy_deployments]
            capacity: int | None = None
            if healthy_deployments and all(limit is not None for limit in limits):
                capacity = sum(limit for limit in limits if limit is not None)
            in_flight: int | None = 0 if healthy_deployments and legacy_cache_available else None
            latency_samples: list[float] = []
            latency_map = await _cache_value(router, f"{model_group}_map") if legacy_cache_available else None
            for deployment in healthy_deployments:
                deployment_id = _deployment_id(deployment)
                if deployment_id is None:
                    continue
                if legacy_cache_available:
                    count = await _cache_value(router, f"{model_group}_request_count:{deployment_id}")
                    if isinstance(count, (int, float)) and math.isfinite(float(count)):
                        in_flight = (in_flight or 0) + max(0, int(count))
                    elif in_flight is not None:
                        in_flight = None
                if isinstance(latency_map, dict):
                    per_deployment = latency_map.get(deployment_id)
                    if isinstance(per_deployment, dict):
                        for key in ("time_to_first_token_seconds", "latency"):
                            values = per_deployment.get(key)
                            if isinstance(values, list):
                                latency_samples.extend(
                                    float(value)
                                    for value in values
                                    if isinstance(value, (int, float)) and math.isfinite(float(value))
                                )
            entry: dict[str, object] = {
                "healthy": healthy,
                "updated_at_ms": now_ms,
            }
            if capacity is not None and capacity > 0:
                entry["capacity"] = capacity
            if in_flight is not None:
                entry["in_flight"] = in_flight
            if in_flight is not None and capacity is not None and capacity > 0:
                rho = min(1.0, max(0.0, in_flight / capacity))
                entry["rho"] = rho
                entry["headroom"] = max(0.0, 1.0 - rho)
            if latency_samples:
                entry["latency_ms"] = max(latency_samples) * 1000.0
            tiers[tier] = entry
        snapshot: dict[str, object] = {
            "schema_version": _SNAPSHOT_SCHEMA_VERSION,
            "source": "router_only",
            "captured_at_ms": now_ms,
            "tiers": tiers,
        }
        if cooldowns is None:
            snapshot["degraded"] = "cooldown_unavailable"
        if include_prometheus:
            group_to_tier = {model_group: tier for tier, model_group in model_group_by_tier.items()}
            try:
                prometheus = await self._prometheus_metrics_by_group(
                    {**group_to_tier, **deployment_to_tier},
                    router,
                )
            except Exception:  # noqa: BLE001  # Prometheus degradation must not block routing
                prometheus = {}
            if prometheus:
                snapshot["source"] = "prometheus+router"
                for tier, metrics in prometheus.items():
                    raw_entry = tiers.get(tier)
                    entry = dict(raw_entry) if isinstance(raw_entry, dict) else {}
                    for key in (
                        "latency_ms_p50",
                        "latency_ms_p90",
                        "latency_ms_p50_baseline",
                        "latency_ms_p90_baseline",
                        "latency_samples",
                        "ttft_ms_p50",
                    ):
                        if key in metrics:
                            entry[key] = metrics[key]
                    if "failure_rate" in metrics:
                        entry["failure_rate_per_second"] = metrics["failure_rate"]
                    if "request_rate" in metrics:
                        entry["request_rate"] = metrics["request_rate"]
                    if isinstance(metrics.get("failure_rate"), (int, float)) and isinstance(
                        metrics.get("request_rate"), (int, float)
                    ):
                        rate = float(metrics["request_rate"])
                        entry["failure_rate"] = (
                            min(1.0, max(0.0, float(metrics["failure_rate"]) / rate)) if rate > 0 else 0.0
                        )
                    if "in_flight" in metrics:
                        entry["in_flight"] = max(0, int(metrics["in_flight"]))
                        capacity = entry.get("capacity")
                        if isinstance(capacity, int) and capacity > 0:
                            rho = min(1.0, max(0.0, float(entry["in_flight"]) / capacity))
                            entry["rho"] = rho
                            entry["headroom"] = max(0.0, 1.0 - rho)
                    samples = metrics.get("latency_samples")
                    if isinstance(samples, (int, float)):
                        entry["latency_confidence"] = "high" if samples >= 20 else "medium" if samples >= 5 else "low"
                    tiers[tier] = entry
        return snapshot

    async def _refresh_capacity_snapshot(self, include_prometheus: bool = True) -> dict[str, object] | None:
        try:
            snapshot = await self._build_capacity_snapshot(include_prometheus=include_prometheus)
        except Exception:  # noqa: BLE001  # capacity telemetry must never block the request
            return None
        if snapshot is not None:
            self._snapshot = snapshot
            self._snapshot_captured_at = time.monotonic()
        return snapshot

    def _schedule_snapshot_refresh(self) -> None:
        if self._snapshot_task is not None and not self._snapshot_task.done():
            return

        async def refresh() -> None:
            try:
                await asyncio.wait_for(self._refresh_capacity_snapshot(), timeout=self._refresh_timeout_s)
            except TimeoutError:
                return

        self._snapshot_task = asyncio.create_task(refresh())

    async def _capacity_snapshot(self) -> dict[str, object] | None:
        now = time.monotonic()
        if self._snapshot is not None and now - self._snapshot_captured_at <= self._max_age_s:
            if now - self._snapshot_captured_at >= self._refresh_interval_s:
                self._schedule_snapshot_refresh()
            return self._snapshot
        if self._snapshot is not None:
            self._schedule_snapshot_refresh()
            return self._snapshot
        return await self._refresh_capacity_snapshot(include_prometheus=False)

    def _encode_snapshot(self, snapshot: dict[str, object]) -> str | None:
        encoded = json.dumps(snapshot, separators=(",", ":"), allow_nan=False)
        if len(encoded.encode("utf-8")) <= _MAX_CAPACITY_HEADER_BYTES:
            return encoded
        compact_tiers: dict[str, object] = {}
        raw_tiers = snapshot.get("tiers")
        if isinstance(raw_tiers, dict):
            raw_items = raw_tiers.items()
        else:
            raw_items = ()
        for tier, raw_entry in raw_items:
            if not isinstance(raw_entry, dict):
                continue
            compact_entry = {
                key: raw_entry[key]
                for key in ("healthy", "rho", "headroom", "updated_at_ms", "in_flight", "capacity")
                if key in raw_entry
            }
            compact_tiers[str(tier)] = compact_entry
        compact = {
            key: snapshot[key] for key in ("schema_version", "source", "captured_at_ms", "degraded") if key in snapshot
        }
        compact["tiers"] = compact_tiers
        compact["truncated"] = True
        encoded = json.dumps(compact, separators=(",", ":"), allow_nan=False)
        return encoded if len(encoded.encode("utf-8")) <= _MAX_CAPACITY_HEADER_BYTES else None

    async def async_post_call_response_headers_hook(
        self,
        data: dict[str, object],
        user_api_key_dict: object,
        response: object,
        request_headers: dict[str, str] | None = None,
        litellm_call_info: dict[str, object] | None = None,
    ) -> dict[str, str] | None:
        if not _route_request(data):
            return None
        decision_id = _response_header(response, _SWITCHYARD_DECISION_ID)
        if decision_id is None:
            return None
        return {_SWITCHYARD_DECISION_ID: decision_id}

    async def async_pre_call_deployment_hook(
        self, kwargs: dict[str, object], call_type: object
    ) -> dict[str, object] | None:
        model_group = _model_group(kwargs)
        if model_group not in _ROUTE_MODEL_GROUPS:
            return None

        inbound = _inbound_headers(kwargs)
        credential = _authorized_bearer(inbound, kwargs)
        if credential is None:
            raise ValueError(
                f"{model_group} requires an authenticated caller: no bearer "
                "credential was available to forward to the router"
            )

        # Rebuild the outbound header map from gateway-owned values. Caller
        # headers are inputs to validation and mapping, never trusted routing
        # headers themselves.
        forwarded: dict[str, str] = {}
        for name in _SAFE_CORRELATION:
            value = _valid_header_value(inbound.get(name))
            if value is not None:
                forwarded[name] = value

        inbound_session = _valid_identifier(inbound.get(_STREAM_SESSION))
        bare_session = _valid_identifier(inbound.get(_CALLER_SESSION))
        session = inbound_session or bare_session or _metadata_session_id(kwargs, model_group)
        if session is not None:
            forwarded[_STREAM_SESSION] = session
            forwarded[_SWITCHYARD_SESSION] = session
        if bare_session is not None:
            forwarded[_CALLER_SESSION] = bare_session

        trace = _valid_header_value(inbound.get(_LITELLM_TRACE)) or _valid_header_value(inbound.get("x-request-id"))
        if trace is not None:
            forwarded[_LITELLM_TRACE] = trace
            forwarded[_SWITCHYARD_REQUEST] = trace
        metadata_turn = _valid_identifier(_metadata_value(kwargs, "turn_id"))
        turn = metadata_turn or trace
        if turn is not None:
            forwarded[_SWITCHYARD_TURN] = turn

        agent = _metadata_agent_id(kwargs) or _valid_identifier(inbound.get(_LITELLM_AGENT))
        if agent is not None:
            forwarded[_SWITCHYARD_AGENT] = agent
            forwarded[_LITELLM_AGENT] = agent
        parent_agent = _valid_identifier(inbound.get("x-claude-code-parent-agent-id"))
        if parent_agent is not None:
            forwarded["x-claude-code-parent-agent-id"] = parent_agent

        session_final = _metadata_value(kwargs, "session_final") is True or _session_final_hint(inbound)
        if session_final:
            forwarded[_SWITCHYARD_SESSION_FINAL] = "true"

        caller_scope = _caller_scope_header(kwargs)
        if caller_scope is not None:
            forwarded[_SWITCHYARD_CALLER_SCOPE] = caller_scope

        capacity = await self._capacity_snapshot()
        if capacity is not None:
            encoded = self._encode_snapshot(capacity)
            if encoded is not None:
                forwarded[_TIER_CAPACITY] = encoded

        keep = {
            name.lower(): value
            for name, value in _outbound_extra_headers(kwargs).items()
            if name.lower() in _SAFE_EXTRA_HEADERS
            and name.lower() not in _HOP_BY_HOP
            and name.lower() not in _GATEWAY_OWNED
            and _valid_header_value(value) is not None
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


def _header_from_mapping(headers: object, name: str) -> str | None:
    if not isinstance(headers, Mapping):
        return None
    names = (name, f"llm_provider-{name}")
    for key, value in headers.items():
        if isinstance(key, str) and key.lower() in names:
            return _valid_identifier(value)
    return None


def _response_header(response: object, name: str) -> str | None:
    if isinstance(response, Mapping):
        sources = (response.get("headers"), response.get("_response_headers"), response.get("_hidden_params"))
    else:
        sources = (
            getattr(response, "headers", None),
            getattr(response, "_response_headers", None),
            getattr(response, "_hidden_params", None),
        )
    for source in sources:
        if not isinstance(source, Mapping):
            continue
        found = _header_from_mapping(source, name)
        if found is not None:
            return found
        found = _header_from_mapping(source.get("additional_headers"), name)
        if found is not None:
            return found
    return None


def _route_request(kwargs: dict[str, object]) -> bool:
    if _model_group(kwargs) in _ROUTE_MODEL_GROUPS:
        return True
    model = kwargs.get("model")
    return isinstance(model, str) and model in _ROUTE_MODEL_GROUPS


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


def _bearer_token(credential: str) -> str:
    return credential.removeprefix("Bearer ")


def _authenticated_api_key(kwargs: dict[str, object]) -> str | None:
    auth = _metadata_value(kwargs, "user_api_key_auth")
    if auth is None:
        return None
    api_key = auth.get("api_key") if isinstance(auth, dict) else getattr(auth, "api_key", None)
    if isinstance(api_key, str) and api_key:
        return api_key
    return None


def _authorized_bearer(inbound: dict[str, str], kwargs: dict[str, object]) -> str | None:
    credential = _bearer(inbound)
    if credential is None:
        return None
    authenticated = _authenticated_api_key(kwargs)
    if authenticated is not None:
        token = _bearer_token(credential)
        expected = authenticated.removeprefix("Bearer ")
        matches_raw = hmac.compare_digest(token, expected)
        matches_hashed = hmac.compare_digest(
            hashlib.sha256(token.encode("utf-8")).hexdigest(), expected
        )
        if not (matches_raw or matches_hashed):
            raise ValueError("adeo/auto caller credential does not match the authenticated identity")
    return credential


def _caller_scope_header(kwargs: dict[str, object]) -> str | None:
    scope = _caller_scope(kwargs)
    if scope == "anonymous":
        return "anonymous"
    return hashlib.sha256(scope.encode("utf-8")).hexdigest()[:32]


def _session_final_hint(inbound: dict[str, str]) -> bool:
    value = _valid_header_value(inbound.get(_DYNAMO_SESSION_FINAL))
    return value is not None and value.lower() in {"true", "1"}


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
