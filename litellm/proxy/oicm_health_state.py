from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Final

from pydantic import TypeAdapter

from litellm._logging import verbose_proxy_logger
from litellm.proxy.common_utils.healthy_model_filter import is_healthy_only_listing_default
from litellm.proxy.health_check import build_deployment_health_states  # pyright: ignore[reportUnknownVariableType]  # untyped builder
from litellm.router_utils.cooldown_handlers import async_set_cooldown_deployments
from litellm.router_utils.health_state_cache import DeploymentHealthStateValue
from litellm.router_utils.router_callbacks.track_deployment_metrics import (
    increment_deployment_failures_for_current_minute,
)

if TYPE_CHECKING:
    from litellm.router import Router

_HEALTH_STATES_ADAPTER: Final = TypeAdapter(Mapping[str, DeploymentHealthStateValue])
_TRANSIENT_HEALTH_STATUSES: Final = (429, 408)


async def async_write_health_state_to_router_cache(
    *,
    llm_router: Router | None,
    general_settings: Mapping[str, object],
    healthy_endpoints: Sequence[Mapping[str, object]],
    unhealthy_endpoints: Sequence[Mapping[str, object]],
    exceptions_by_model_id: Mapping[str, Exception] | None,
    status_of: Callable[[Mapping[str, object], Mapping[str, object]], int],
) -> None:
    exceptions: Final[Mapping[str, Exception]] = exceptions_by_model_id or {}
    try:
        if llm_router is None:
            return
        routing_enabled: Final = llm_router.enable_health_check_routing
        if not routing_enabled and not is_healthy_only_listing_default(general_settings):
            return

        effective_unhealthy: Final = (
            [
                endpoint
                for endpoint in unhealthy_endpoints
                if status_of(endpoint, exceptions) not in _TRANSIENT_HEALTH_STATUSES
            ]
            if llm_router.health_check_ignore_transient_errors
            else unhealthy_endpoints
        )
        states: Final[Mapping[str, DeploymentHealthStateValue]] = _HEALTH_STATES_ADAPTER.validate_python(
            build_deployment_health_states(  # pyright: ignore[reportUnknownMemberType]  # untyped builder
                healthy_endpoints=list(healthy_endpoints),
                unhealthy_endpoints=list(effective_unhealthy),
            )
        )
        if states:
            await llm_router.health_state_cache.async_set_deployment_health_states(states)
            verbose_proxy_logger.debug(
                "health_check_routing_state_updated healthy=%d unhealthy=%d",
                sum(1 for state in states.values() if state.get("is_healthy")),
                sum(1 for state in states.values() if not state.get("is_healthy")),
            )

        if not routing_enabled:
            return

        for endpoint in unhealthy_endpoints:
            model_id = endpoint.get("model_id")
            if not isinstance(model_id, str) or not model_id:
                continue
            original_exception = exceptions.get(model_id)
            if original_exception is None:
                continue
            exception_status = status_of(endpoint, exceptions)
            if llm_router.health_check_ignore_transient_errors and exception_status in _TRANSIENT_HEALTH_STATUSES:
                continue
            increment_deployment_failures_for_current_minute(
                litellm_router_instance=llm_router,
                deployment_id=model_id,
            )
            await async_set_cooldown_deployments(
                litellm_router_instance=llm_router,
                original_exception=original_exception,
                exception_status=exception_status,
                deployment=model_id,
                time_to_cooldown=llm_router.cooldown_time,
            )
    except Exception as e:  # noqa: BLE001  # keep the background health loop alive
        verbose_proxy_logger.warning("Failed to write health state to router cache: %s", str(e))
