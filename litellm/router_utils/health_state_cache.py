"""
Wrapper around router cache for health-check-driven routing.

Stores per-deployment health state from background health checks
and exposes it for router candidate filtering.
"""

import time
from collections.abc import Mapping
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final

from typing_extensions import TypedDict

from litellm import verbose_logger
from litellm._internal_context import with_service_target
from litellm.caching.caching import DualCache
from litellm.caching.redis_cache import RedisCircuitBreakerOpenError

HEALTH_CHECKS_TARGET: Final = "health_checks"

if TYPE_CHECKING:
    from opentelemetry.trace import Span as _Span

    Span = _Span
else:
    Span = Any


class DeploymentHealthStateValue(TypedDict):
    is_healthy: bool
    timestamp: float
    reason: str


@with_service_target(HEALTH_CHECKS_TARGET)
def _read_shared_health_snapshot(cache: DualCache, key: str) -> object:
    redis_cache: Final = cache.redis_cache
    if redis_cache is None:
        return None
    try:
        return redis_cache.get_cache(key)
    except RedisCircuitBreakerOpenError:
        return None


@with_service_target(HEALTH_CHECKS_TARGET)
async def _async_read_shared_health_snapshot(cache: DualCache, key: str) -> object:
    redis_cache: Final = cache.redis_cache
    if redis_cache is None:
        return None
    try:
        return await redis_cache.async_get_cache(key)  # pyright: ignore[reportUnknownMemberType]  # untyped
    except RedisCircuitBreakerOpenError:
        return None


def _as_object_mapping(value: object) -> Mapping[str, object] | None:
    if isinstance(value, Mapping):
        return value  # pyright: ignore[reportUnknownVariableType]  # isinstance narrows to an unparameterized Mapping
    return None


async def _async_write_double_cache(
    cache: DualCache, key: str, value: Mapping[str, object], ttl: int
) -> None:
    await cache.async_set_cache(  # pyright: ignore[reportUnknownMemberType]  # untyped
        key=key, value=value, ttl=ttl
    )


def _is_fresh_health_state(state: object, now: float, expiry_seconds: float) -> bool:
    state_mapping: Final = _as_object_mapping(state)
    if state_mapping is None:
        return False
    timestamp: Final = state_mapping.get("timestamp", 0)
    return isinstance(timestamp, (int, float)) and (now - timestamp) < expiry_seconds


def _merge_health_state_snapshot(
    existing: object,
    states: Mapping[str, DeploymentHealthStateValue],
    expiry_seconds: float,
) -> Mapping[str, object]:
    existing_mapping: Final = _as_object_mapping(existing) or MappingProxyType({})
    now: Final = time.time()
    combined: Final[Mapping[str, object]] = {**existing_mapping, **states}
    return {
        model_id: state
        for model_id, state in combined.items()
        if _is_fresh_health_state(state, now, expiry_seconds)
    }


class DeploymentHealthCache:
    """
    Cache for deployment health states produced by background health checks.

    Stores a single dict mapping deployment_id -> DeploymentHealthStateValue.
    Staleness is enforced at read time: entries older than staleness_threshold
    are treated as healthy (unknown).
    """

    CACHE_KEY = "litellm:health_check:deployment_health_state"

    def __init__(self, cache: DualCache, staleness_threshold: float):
        self.cache = cache
        self.staleness_threshold = staleness_threshold

    @with_service_target(HEALTH_CHECKS_TARGET)
    def set_deployment_health_states(self, states: dict[str, DeploymentHealthStateValue]) -> None:
        """Merge the given states into the shared cache entry, pruning expired ones.

        Merging instead of replacing lets writers probing different deployment
        scopes (e.g. pods with different background health check allowlists)
        coexist on the one shared entry without erasing each other's results.
        The snapshot is read from Redis when available, since a pod-local read
        would only ever see this writer's own previous merge. When the Redis
        read comes back empty (a miss, a swallowed connection error, or a read
        refused by the open circuit breaker), the pod-local copy of the last
        merge is used so peers are not erased.
        """
        try:
            redis_raw: Final = _read_shared_health_snapshot(self.cache, self.CACHE_KEY)
            raw: Final = redis_raw if isinstance(redis_raw, dict) else self.cache.get_cache(key=self.CACHE_KEY)
            expiry_seconds: Final = self.staleness_threshold * 1.5
            merged: Final = _merge_health_state_snapshot(
                raw,  # pyright: ignore[reportUnknownArgumentType]  # untyped cache read
                states,
                expiry_seconds,
            )
            self.cache.set_cache(
                key=self.CACHE_KEY,
                value=merged,
                ttl=int(expiry_seconds),
            )
        except Exception as e:
            verbose_logger.error(
                "DeploymentHealthCache::set_deployment_health_states - Exception: %s",
                str(e),
            )

    @with_service_target(HEALTH_CHECKS_TARGET)
    async def async_set_deployment_health_states(
        self, states: Mapping[str, DeploymentHealthStateValue]
    ) -> None:
        try:
            redis_raw: Final = await _async_read_shared_health_snapshot(self.cache, self.CACHE_KEY)
            cache_raw: Final[object] = (  # pyright: ignore[reportUnknownVariableType]  # untyped
                redis_raw
                if _as_object_mapping(redis_raw) is not None
                else await self.cache.async_get_cache(  # pyright: ignore[reportUnknownMemberType]  # untyped
                    key=self.CACHE_KEY
                )
            )
            expiry_seconds: Final = self.staleness_threshold * 1.5
            merged: Final = _merge_health_state_snapshot(
                cache_raw,  # pyright: ignore[reportUnknownArgumentType]  # untyped
                states,
                expiry_seconds,
            )
            await _async_write_double_cache(self.cache, self.CACHE_KEY, merged, int(expiry_seconds))
        except Exception as e:  # noqa: BLE001  # mirror sync path: never fail the background health loop
            verbose_logger.error(
                "DeploymentHealthCache::async_set_deployment_health_states - Exception: %s",
                str(e),
            )

    def _extract_unhealthy_ids(self, raw: Any) -> set[str]:
        """Given raw cache value, return set of non-stale unhealthy deployment IDs."""
        if not raw or not isinstance(raw, dict):
            return set()
        now: Final = time.time()
        return {
            model_id
            for model_id, state in raw.items()
            if isinstance(state, dict)
            and not state.get("is_healthy", True)
            and (now - state.get("timestamp", 0)) < self.staleness_threshold
        }

    @with_service_target(HEALTH_CHECKS_TARGET)
    async def async_get_unhealthy_deployment_ids(self, parent_otel_span: Span | None = None) -> set[str]:
        """Return set of deployment IDs currently marked unhealthy and not stale."""
        try:
            raw: Final = await self.cache.async_get_cache(key=self.CACHE_KEY)
            return self._extract_unhealthy_ids(raw)
        except Exception as e:
            verbose_logger.debug(
                "DeploymentHealthCache::async_get_unhealthy_deployment_ids - Exception: %s",
                str(e),
            )
            return set()

    @with_service_target(HEALTH_CHECKS_TARGET)
    def get_unhealthy_deployment_ids(self, parent_otel_span: Span | None = None) -> set[str]:
        """Sync version: return set of deployment IDs currently marked unhealthy and not stale."""
        try:
            raw: Final = self.cache.get_cache(key=self.CACHE_KEY)
            return self._extract_unhealthy_ids(raw)
        except Exception as e:
            verbose_logger.debug(
                "DeploymentHealthCache::get_unhealthy_deployment_ids - Exception: %s",
                str(e),
            )
            return set()
