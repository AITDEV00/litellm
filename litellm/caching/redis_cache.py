"""
Redis Cache implementation

Has 4 primary methods:
    - set_cache
    - get_cache
    - async_set_cache
    - async_get_cache

Integration note: the session-identity lineage store currently reaches Redis through this
module's private circuit-breaker and raw-client helpers; add public breaker-guarded raw
batch read/write methods here before moving that store onto them.
"""

import ast
import asyncio
import functools
import hashlib
import inspect
import itertools
import json
import logging
import re
import threading
import time
import weakref
from collections import Counter
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import timedelta
from enum import Enum
from types import FrameType, MappingProxyType
from typing import TYPE_CHECKING, Any, Final, Generic, Protocol, TypeVar, cast

from pydantic import TypeAdapter, ValidationError

import litellm
from litellm._internal_context import current_service_caller
from litellm._logging import print_verbose, verbose_logger
from litellm.constants import (
    DEFAULT_REDIS_MAJOR_VERSION,
    REDIS_CIRCUIT_BREAKER_ENABLED,
    REDIS_CIRCUIT_BREAKER_FAILURE_THRESHOLD,
    REDIS_CIRCUIT_BREAKER_RECOVERY_TIMEOUT,
    REDIS_CIRCUIT_BREAKER_TIMEOUT_MIN_DURATION,
    REDIS_TIMEOUT_LOG_INTERVAL,
)
from litellm.litellm_core_utils.core_helpers import get_parent_otel_span_from_kwargs
from litellm.litellm_core_utils.coroutine_checker import coroutine_checker
from litellm.types.caching import (
    RedisPipelineIncrementOperation,
    RedisPipelineLpopOperation,
    RedisPipelineRpushOperation,
    RedisStreamAddOperation,
    RedisStreamEntry,
)
from litellm.types.services import ServiceTypes

from .base_cache import BaseCache

if TYPE_CHECKING:
    from opentelemetry.trace import Span as _Span
    from redis.asyncio import Redis, RedisCluster
    from redis.asyncio.client import Pipeline
    from redis.asyncio.cluster import ClusterPipeline

    from litellm._service_logger import ServiceLogging

    pipeline = Pipeline
    cluster_pipeline = ClusterPipeline
    async_redis_client = Redis
    async_redis_cluster_client = RedisCluster
    Span = _Span
else:
    pipeline = Any
    cluster_pipeline = Any
    async_redis_client = Any
    async_redis_cluster_client = Any
    Span = Any


class _AsyncRedisCommands(Protocol):
    """Async redis commands this cache issues.

    redis-py's type stubs omit these methods on RedisCluster, so the union returned by
    init_async_client() is untyped at every call site without this protocol.
    """

    def ping(self) -> Awaitable[bool]: ...

    def delete(self, *names: str) -> Awaitable[int]: ...

    def ttl(self, name: str) -> Awaitable[int]: ...

    def expire(self, name: str, time: int) -> Awaitable[bool]: ...

    def rpush(self, name: str, *values: str | bytes | float) -> Awaitable[int]: ...

    def lpop(self, name: str, count: int | None = None) -> Awaitable[object]: ...

    def xadd(
        self,
        name: str,
        fields: Mapping[str, str],
        maxlen: int | None = None,
        approximate: bool = True,
    ) -> Awaitable[object]: ...

    def xlen(self, name: str) -> Awaitable[int]: ...

    def xdel(self, name: str, *ids: str) -> Awaitable[int]: ...

    def xinfo_groups(self, name: str) -> Awaitable[object]: ...

    def xgroup_create(self, name: str, groupname: str, id: str = "0", mkstream: bool = True) -> Awaitable[object]: ...

    def xreadgroup(
        self,
        groupname: str,
        consumername: str,
        streams: Mapping[str, str],
        count: int | None = None,
    ) -> Awaitable[object]: ...

    def xack(self, name: str, groupname: str, *ids: str) -> Awaitable[int]: ...

    def sadd(self, name: str, *values: str) -> Awaitable[int]: ...

    def smembers(self, name: str) -> Awaitable[object]: ...

    def srem(self, name: str, *values: str) -> Awaitable[int]: ...

    def xautoclaim(
        self,
        name: str,
        groupname: str,
        consumername: str,
        min_idle_time: int | None,
        start_id: str = "0-0",
        count: int | None = None,
    ) -> Awaitable[object]: ...

    def xpending(self, name: str, groupname: str) -> Awaitable[object]: ...

    def xpending_range(
        self,
        name: str,
        groupname: str,
        min: str,
        max: str,
        count: int,
    ) -> Awaitable[object]: ...

    def xclaim(
        self,
        name: str,
        groupname: str,
        consumername: str,
        min_idle_time: int,
        message_ids: Sequence[str],
    ) -> Awaitable[object]: ...

    def pipeline(self, transaction: bool = True) -> "Pipeline[bytes]": ...

    def eval(self, script: str, numkeys: int, *keys_and_args: str | bytes | float) -> Awaitable[object]: ...


_GENERIC_CALLER_MODULES: Final = frozenset(
    {
        __name__,
        "litellm.caching.redis_batch",
        "litellm.caching.dual_cache",
        "litellm.caching.caching",
        "litellm.rust_bridge.execution",
        "contextlib",
    }
)
_GENERIC_CALLER_FRAME_NAMES: Final = frozenset(
    {
        "<lambda>",
        "wrapper",
        "_run_under_circuit_breaker",
        "_run_under_circuit_breaker_sync",
        "run_alone",
        "_settle_alone",
        "get_cache",
        "set_cache",
        "async_get_cache",
        "async_set_cache",
        "async_batch_get_cache",
        "async_batch_get_cache_shared",
        "async_set_cache_pipeline",
        "async_increment_cache",
        "async_delete_cache",
    }
)
_CALL_STACK_END_MODULES: Final = ("asyncio", "concurrent", "threading")

_INCREMENT_WITH_FLOOR_LUA: Final = (
    "local count = redis.call('INCRBY', KEYS[1], ARGV[1]) "
    "if count < 0 then count = redis.call('INCRBY', KEYS[1], -count) end "
    "if redis.call('TTL', KEYS[1]) < 0 then redis.call('EXPIRE', KEYS[1], ARGV[2]) end "
    "return count"
)

_INCREMENT_IF_PRESENT_LUA: Final = (
    "if redis.call('EXISTS', KEYS[1]) == 0 then return false end return redis.call('INCRBYFLOAT', KEYS[1], ARGV[1])"
)

_LUA_COUNT: Final = TypeAdapter(int)
_LUA_OPTIONAL_TOTAL: Final[TypeAdapter[float | None]] = TypeAdapter(float | None)
_OPTIONAL_COUNTS: Final = TypeAdapter(tuple[int | None, ...])


def _decoded_counts(values: Sequence[bytes | str | None]) -> tuple[int | None, ...]:
    return _OPTIONAL_COUNTS.validate_python(
        tuple(value.decode("utf-8") if isinstance(value, bytes) else value for value in values)
    )


def _is_generic_caller_frame(frame: FrameType) -> bool:
    module: Final = frame.f_globals.get("__name__")
    return module in _GENERIC_CALLER_MODULES or frame.f_code.co_name in _GENERIC_CALLER_FRAME_NAMES


def _ends_call_stack(frame: FrameType) -> bool:
    module: Final = frame.f_globals.get("__name__")
    return isinstance(module, str) and module.startswith(_CALL_STACK_END_MODULES)


def _caller_frames(first: FrameType) -> Iterator[FrameType]:
    frame: FrameType | None = first
    while frame is not None and not _ends_call_stack(frame):
        yield frame
        frame = frame.f_back


def _get_call_stack_info(num_frames: int = 2) -> str:
    """
    Get the function names of the nearest meaningful callers of the cache method.

    Frames that merely forward the call (this module's circuit-breaker guards, the
    cache facades, the batch pipeline's retry path, generic cache verbs) are
    skipped, and the walk stops at the event loop, so the chain names the litellm
    code that wanted the call. When nothing but forwarding frames is found (the call
    runs in a task of its own, like a batch op retried on the flush) the chain the
    declaring code threaded through ``service_caller`` is reported, else ``unknown``.

    Args:
        num_frames: Number of previous frames to include (default: 2)

    Returns:
        A string with format "caller_function [<- grandparent_function]"
    """
    try:
        current_frame: Final = inspect.currentframe()
        if current_frame is None:
            return "unknown"

        # Skip this function and the immediate caller (which sets call_type)
        f_back: Final = current_frame.f_back
        if f_back is None:
            return "unknown"
        first: Final = f_back.f_back
        if first is None:
            return "unknown"
        frames: Final = _caller_frames(first)
        leading: Final = tuple(itertools.islice(frames, num_frames))
        leading_names: Final = tuple(frame.f_code.co_name for frame in leading if not _is_generic_caller_frame(frame))
        further_names: Final = tuple(
            itertools.islice(
                (frame.f_code.co_name for frame in frames if not _is_generic_caller_frame(frame)),
                num_frames - len(leading_names),
            )
        )
        function_names: Final = leading_names + further_names

        if function_names:
            return " <- ".join(function_names)
        return current_service_caller() or "unknown"
    except Exception:
        return "unknown"


class RedisCircuitBreaker:
    """
    Tracks Redis health for a RedisCache instance.

    States:
      CLOSED    - normal, Redis is called
      OPEN      - Redis is down, raise immediately (no network call)
      HALF_OPEN - recovery probe: allow one request through

    Transitions:
      CLOSED    -> OPEN      after failure_threshold consecutive hard connectivity
                             failures, or after an unbroken run of timeout failures
                             (no success or hard failure in between) that reaches
                             failure_threshold and spans timeout_min_duration seconds
      OPEN      -> HALF_OPEN after recovery_timeout seconds
      HALF_OPEN -> CLOSED    on success
      HALF_OPEN -> OPEN      on failure (resets timer)

    Timeouts are accounted separately from hard connectivity failures because the async
    Redis timeout includes time waiting for the worker event loop to resume: one loop
    stall makes every in-flight operation time out together, which satisfies a purely
    consecutive threshold instantly even though Redis is healthy. Requiring a
    timeout-only streak to also span timeout_min_duration filters such bursts while a
    real outage that surfaces as timeouts still opens the breaker after that duration.
    """

    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"

    def __init__(
        self,
        failure_threshold: int,
        recovery_timeout: int,
        enabled: bool = True,
        timeout_min_duration: float = REDIS_CIRCUIT_BREAKER_TIMEOUT_MIN_DURATION,
        service_logger: "ServiceLogging | None" = None,
    ) -> None:
        self._service_logger = service_logger
        self.failure_threshold = failure_threshold
        self.recovery_timeout = recovery_timeout
        self.enabled = enabled
        self.timeout_min_duration = timeout_min_duration
        self._failure_count = 0
        self._hard_failure_count = 0
        self._timeout_count = 0
        self._timeout_streak_started_at: float | None = None
        self._opened_at: float | None = None
        self._state = self.CLOSED
        self._generation = 0
        _LIVE_BREAKERS.add(self)
        self._report(transitions_to=None, failure_class=None)

    @property
    def state(self) -> str:
        return self._state

    @property
    def generation(self) -> int:
        """Counts state transitions, so a call can tell whether the breaker moved while it ran."""
        return self._generation

    def is_open(self) -> bool:
        """Returns True if Redis calls should be skipped."""
        if not self.enabled:
            return False
        if self._state == self.HALF_OPEN:
            # Probe already in flight — fast-fail all concurrent requests.
            # Only the one call that caused the OPEN→HALF_OPEN transition
            # (which returned False) is the designated probe.
            return True
        if self._state == self.OPEN:
            if time.time() - (self._opened_at or 0) > self.recovery_timeout:
                self._set_state(self.HALF_OPEN)
                return False  # this caller is the designated probe
            return True
        return False

    def _should_open(self, now: float) -> bool:
        if self._state == self.HALF_OPEN:
            return True
        if self._hard_failure_count >= self.failure_threshold:
            return True
        if self._timeout_count < self.failure_threshold:
            return False
        return now - (self._timeout_streak_started_at or now) >= self.timeout_min_duration

    def record_failure(self, is_timeout: bool = False, *, admitted_generation: int | None = None) -> None:
        if not self.enabled:
            return
        if admitted_generation is not None and admitted_generation != self._generation:
            # The failure belongs to an older breaker state (a straggler admitted before the
            # current outage or probe); it cannot speak for the current state or extend recovery.
            return
        now: Final = time.time()
        self._failure_count += 1
        if is_timeout:
            self._timeout_count += 1
            if self._timeout_streak_started_at is None:
                self._timeout_streak_started_at = now
        else:
            self._hard_failure_count += 1
            self._timeout_count = 0
            self._timeout_streak_started_at = None
        self._report(transitions_to=None, failure_class="timeout" if is_timeout else "connectivity")
        if self._state == self.OPEN:
            # Already open: further failures must not push the recovery window out.
            return
        self._opened_at = now
        if self._should_open(now):
            verbose_logger.warning(
                "Redis circuit breaker OPENED after %d consecutive failures"
                " (%d hard connectivity) — fast-failing Redis calls for %ds",
                self._failure_count,
                self._hard_failure_count,
                self.recovery_timeout,
            )
            self._set_state(self.OPEN)

    def release_probe(self, admission: "_BreakerAdmission") -> None:
        """Resolve a half-open probe that exited without a health outcome.

        Cancellation, a non-health exception, and any other exit that did not record a success
        or failure would otherwise leave the breaker stuck in HALF_OPEN, fast-failing every
        caller forever. Reopen instead so the next caller probes after another recovery window.
        """
        if admission.generation != self._generation or self._state != self.HALF_OPEN:
            return
        self._opened_at = time.time()
        self._set_state(self.OPEN)

    def record_success(self) -> None:
        if not self.enabled or self._state == self.OPEN:
            return
        if self._state == self.HALF_OPEN:
            verbose_logger.info("Redis circuit breaker CLOSED — Redis recovered")
        self._failure_count = 0
        self._hard_failure_count = 0
        self._timeout_count = 0
        self._timeout_streak_started_at = None
        self._set_state(self.CLOSED)

    def _set_state(self, state: str) -> None:
        if state == self._state:
            return
        self._state = state
        self._generation += 1
        self._report(transitions_to=state, failure_class=None)

    def _report(self, transitions_to: str | None, failure_class: str | None) -> None:
        if self._service_logger is not None:
            self._service_logger.redis_breaker_hook(transitions_to=transitions_to, failure_class=failure_class)


_RedisCallResult = TypeVar("_RedisCallResult")


_swallowed_redis_failures: Final[ContextVar[int]] = ContextVar("litellm_swallowed_redis_failures", default=0)
_admitted_breaker_generation: Final[ContextVar[int | None]] = ContextVar(
    "litellm_admitted_breaker_generation", default=None
)


def _opaque_kwarg_key(value: object) -> str:
    return f"{type(value).__name__}-{id(value)}"


_CLUSTER_ONLY_CONNECTION_KWARGS: Final[frozenset[str]] = frozenset({"response_callbacks"})


def _cluster_node_pubsub_client(  # pyright: ignore[reportUnknownParameterType]  # redis generics
    cluster: async_redis_cluster_client,  # pyright: ignore[reportUnknownParameterType]  # redis generics
) -> async_redis_client:
    """Plain async client on one cluster node; classic PUBLISH/SUBSCRIBE is broadcast cluster-wide."""
    from redis.asyncio import ConnectionPool, Redis

    node: Final = cluster.get_default_node() or next(iter(cluster.nodes_manager.startup_nodes.values()), None)
    if node is None:  # pyright: ignore[reportUnnecessaryComparison]  # get_default_node is None before cluster init
        raise ValueError("cannot derive a pub/sub client: redis cluster has no default node and no startup nodes")
    node_kwargs: Final = MappingProxyType(
        {
            key: value  # pyright: ignore[reportAny]  # connection_kwargs values are Any in redis stubs
            for key, value in cluster.connection_kwargs.items()  # pyright: ignore[reportAny]  # connection_kwargs values are Any in redis stubs
            if key not in _CLUSTER_ONLY_CONNECTION_KWARGS
        }
    )
    pool: Final = ConnectionPool(host=node.host, port=node.port, **node_kwargs)  # pyright: ignore[reportCallIssue, reportArgumentType]  # cluster kwargs validated by redis-py at runtime
    return Redis.from_pool(pool)  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]  # redis generics


@functools.lru_cache(maxsize=1)
def _redis_health_error_types() -> tuple[type, ...]:
    """Exception types that mean the Redis backend itself is unhealthy.

    Command and data errors say nothing about connectivity: an INCR against a non-numeric
    value or an undecodable cached entry is a request problem, and counting those would let
    a caller trip the shared breaker on demand, dropping rate limiting to per-process
    counters that spreading traffic across replicas can outrun.

    Imported lazily because this module is reachable from a base ``import litellm`` while
    redis is not a base dependency.
    """
    from redis.exceptions import BusyLoadingError, ClusterDownError
    from redis.exceptions import ConnectionError as RedisConnectionError
    from redis.exceptions import TimeoutError as RedisTimeoutError

    return (RedisConnectionError, RedisTimeoutError, BusyLoadingError, ClusterDownError, OSError, asyncio.TimeoutError)


def _is_redis_health_failure(exc: BaseException) -> bool:
    """True when ``exc`` indicates Redis is unreachable rather than the request being bad."""
    try:
        return isinstance(exc, _redis_health_error_types())
    except ImportError:
        return True


@functools.lru_cache(maxsize=1)
def _redis_timeout_error_types() -> tuple[type, ...]:
    """Health failures that are timeouts rather than unambiguous connectivity errors.

    ``builtins.TimeoutError`` covers ``socket.timeout`` (an alias since py3.10) and, from
    py3.11, ``asyncio.TimeoutError``; on py3.10 ``asyncio.TimeoutError`` is still its own
    class, so it is listed explicitly. ``redis.exceptions.TimeoutError`` subclasses neither.
    ``MaxConnectionsError`` is the async cluster client's pool-exhausted signal (its nodes have
    no blocking pool, so it is raised instantly instead of after a wait): a busy pool, not a
    dead Redis, like the standalone pool's chained wait timeout.
    """
    try:
        from redis import exceptions as redis_exceptions
    except ImportError:
        return (TimeoutError, asyncio.TimeoutError)
    max_connections_error: Final = cast(  # cast-ok: types-redis 4.6 stubs predate MaxConnectionsError
        "type[Exception]",
        redis_exceptions.MaxConnectionsError,  # pyright: ignore[reportAttributeAccessIssue]  # types-redis 4.6 stubs predate it
    )
    return (redis_exceptions.TimeoutError, TimeoutError, asyncio.TimeoutError, max_connections_error)


_MAX_EXCEPTION_CAUSE_DEPTH: Final = 20


def _explicit_causes(exc: BaseException) -> Iterator[BaseException]:
    current = exc  # rebind-ok: advances one link per iteration of the bounded walk
    for _ in range(_MAX_EXCEPTION_CAUSE_DEPTH):
        yield current
        if current.__cause__ is None:
            return
        current = current.__cause__


def is_redis_timeout_failure(exc: BaseException) -> bool:
    """True when ``exc`` or any exception it was explicitly raised ``from`` is a timeout.

    redis-py's blocking pool reports a pool wait timeout as ``ConnectionError`` chained from
    ``asyncio.TimeoutError``, which is a busy pool rather than an unreachable Redis.
    """
    timeout_types: Final = _redis_timeout_error_types()
    return any(isinstance(link, timeout_types) for link in _explicit_causes(exc))


def _record_swallowed_redis_failure(
    breaker: RedisCircuitBreaker,
    exc: BaseException,
    *,
    admitted_generation: int | None = None,
) -> None:
    """Record a Redis failure that the calling method is about to swallow.

    The marker is a ContextVar rather than a counter on the breaker because breakers are
    shared by every concurrent caller. A plain shared counter cannot tell "my call failed"
    from "some other in-flight call failed", so a success overlapping someone else's
    failure would be discarded and a Redis that is answering would still be evicted.
    asyncio gives each task its own copy of the context, so this is per-call.
    """
    if not _is_redis_health_failure(exc):
        return
    generation: Final = admitted_generation if admitted_generation is not None else _admitted_breaker_generation.get()
    breaker.record_failure(is_timeout=is_redis_timeout_failure(exc), admitted_generation=generation)
    _swallowed_redis_failures.set(_swallowed_redis_failures.get() + 1)


_LIVE_BREAKERS: Final[weakref.WeakSet[RedisCircuitBreaker]] = weakref.WeakSet()


def redis_breaker_state_counts() -> Mapping[str, int]:
    """How many live Redis circuit breakers sit in each state, for the Prometheus services logger."""
    return MappingProxyType(dict(Counter(breaker.state for breaker in _LIVE_BREAKERS)))


class RedisCircuitBreakerOpenError(Exception):
    pass


class RedisStreamDecodeError(ValueError):
    """Raised when a raw Redis stream response cannot be decoded without dropping or guessing data."""


class RedisStreamErrorKind(str, Enum):
    UNSUPPORTED_COMMAND = "unsupported_command"
    WRONG_TYPE = "wrong_type"
    MISSING_GROUP = "missing_group"
    OTHER = "other"


_UNSUPPORTED_STREAM_COMMAND_PATTERNS: Final = (
    re.compile(r"^\s*(?:err\s+)?unknown (?:command|subcommand)\b", re.IGNORECASE),
    re.compile(r"^\s*(?:err\s+)?(?:unsupported|not supported) (?:command|subcommand)\b", re.IGNORECASE),
    re.compile(r"^\s*(?:err\s+)?command not supported\b", re.IGNORECASE),
)
_WRONG_TYPE_PATTERN: Final = re.compile(r"^\s*(?:err\s+)?wrongtype\b", re.IGNORECASE)
_MISSING_GROUP_PATTERN: Final = re.compile(r"^\s*(?:err\s+)?nogroup\b", re.IGNORECASE)


def classify_redis_stream_error(error: BaseException) -> RedisStreamErrorKind:
    try:
        from redis.exceptions import ResponseError
    except ImportError:
        return RedisStreamErrorKind.OTHER
    if not isinstance(error, ResponseError):
        return RedisStreamErrorKind.OTHER
    message: Final = str(error)
    if _WRONG_TYPE_PATTERN.match(message):
        return RedisStreamErrorKind.WRONG_TYPE
    if _MISSING_GROUP_PATTERN.match(message):
        return RedisStreamErrorKind.MISSING_GROUP
    if any(pattern.match(message) for pattern in _UNSUPPORTED_STREAM_COMMAND_PATTERNS):
        return RedisStreamErrorKind.UNSUPPORTED_COMMAND
    return RedisStreamErrorKind.OTHER


@dataclass(frozen=True, slots=True)
class RedisStreamReadResult:
    entries: tuple[RedisStreamEntry, ...] = ()
    deleted_entry_ids: tuple[str, ...] = ()
    malformed_entry_ids: tuple[str, ...] = ()
    next_claim_cursor: str | None = None


@dataclass(frozen=True, slots=True)
class RedisStreamDrainMetadata:
    committed_entry_ids: frozenset[str] = frozenset()
    pending_count: int = 0


@dataclass(frozen=True, slots=True)
class RedisStreamReadRequest:
    key: str
    group: str
    consumer: str
    start_id: str
    count: int


@dataclass(frozen=True, slots=True)
class RedisStreamClaimRequest:
    key: str
    group: str
    consumer: str
    min_idle_ms: int
    count: int
    start_id: str = "0-0"


_PipelineValueT = TypeVar("_PipelineValueT")


@dataclass(frozen=True, slots=True)
class RedisPipelineCommandOutcome(Generic[_PipelineValueT]):
    value: _PipelineValueT | None = None
    error: BaseException | None = None

    @property
    def succeeded(self) -> bool:
        return self.error is None


@dataclass(frozen=True, slots=True)
class _DecodedStreamMessage:
    entry: RedisStreamEntry | None = None
    deleted_entry_id: str | None = None
    unidentifiable_deleted: bool = False


_REDIS_OBJECT_SEQUENCE: Final = TypeAdapter(tuple[object, ...])
_REDIS_OBJECT_MAPPING: Final = TypeAdapter(dict[object, object])


class _RedisTimeoutLogThrottle:
    """Admits one Redis timeout log line per interval and counts the timeouts it suppressed in between."""

    def __init__(self, interval: float, clock: Callable[[], float] = time.monotonic) -> None:
        self.interval = interval
        self._clock = clock
        self._lock = threading.Lock()
        self._last_logged_at: float | None = None
        self._suppressed = 0

    def admit(self) -> int | None:
        """Return the number of timeouts suppressed since the last admitted line, or None to suppress this one."""
        with self._lock:
            now: Final = self._clock()
            if self._last_logged_at is not None and now - self._last_logged_at < self.interval:
                self._suppressed += 1
                return None
            suppressed: Final = self._suppressed
            self._suppressed = 0
            self._last_logged_at = now
            return suppressed


_redis_timeout_log_throttle: Final = _RedisTimeoutLogThrottle(REDIS_TIMEOUT_LOG_INTERVAL)


def log_redis_failure(
    logger: logging.Logger, level: int, message: str, exc: BaseException, with_traceback: bool = False
) -> None:
    if isinstance(exc, RedisCircuitBreakerOpenError):
        logger.debug("%s: %s", message, exc, stacklevel=2)
        return
    exc_info: Final = exc if with_traceback else None
    if not is_redis_timeout_failure(exc):
        logger.log(level, "%s: %s", message, exc, exc_info=exc_info, stacklevel=2)
        return
    suppressed: Final = _redis_timeout_log_throttle.admit()
    if suppressed is None:
        logger.debug("%s: %s", message, exc, stacklevel=2)
        return
    if suppressed == 0:
        logger.log(level, "%s: %s", message, exc, exc_info=exc_info, stacklevel=2)
        return
    logger.log(
        level,
        "%s: %s (%d more Redis timeouts since the previous Redis timeout line were logged at DEBUG)",
        message,
        exc,
        suppressed,
        exc_info=exc_info,
        stacklevel=2,
    )


@dataclass(frozen=True, slots=True)
class _BreakerAdmission:
    swallowed_before: int
    generation: int


def _enter_circuit_breaker(breaker: RedisCircuitBreaker, name: str) -> _BreakerAdmission:
    """Reject the call if the breaker is open, else record what its success may later prove."""
    if breaker.is_open():
        raise RedisCircuitBreakerOpenError(f"Redis circuit breaker is open — skipping {name}")
    return _BreakerAdmission(swallowed_before=_swallowed_redis_failures.get(), generation=breaker.generation)


def _exit_circuit_breaker(breaker: RedisCircuitBreaker, admission: _BreakerAdmission) -> None:
    """Record success only when nothing failed while the call ran and the breaker has not moved since.

    Several Redis methods catch their own connection errors and return a default, so a
    method that returned is not on its own proof of a healthy Redis. A success also vouches
    only for the breaker state that admitted the call: a call admitted before the breaker
    opened, or a probe admitted before a later failure reopened it, finishes knowing nothing
    about whether Redis has recovered since, so only the current probe may close the breaker.
    """
    if _swallowed_redis_failures.get() != admission.swallowed_before:
        return
    if breaker.generation != admission.generation:
        return
    breaker.record_success()


async def _run_under_circuit_breaker(
    breaker: RedisCircuitBreaker,
    name: str,
    call: Callable[[], Awaitable[_RedisCallResult]],
) -> _RedisCallResult:
    """Run one Redis coroutine under a circuit breaker.

    Shared by the method decorator and the Lua script executor so both feed the same
    health signal.
    """
    admission: Final = _enter_circuit_breaker(breaker, name)
    generation_token: Final = _admitted_breaker_generation.set(admission.generation)
    try:
        try:
            result: Final = await call()
        except Exception as e:
            if _is_redis_health_failure(e):
                breaker.record_failure(is_timeout=is_redis_timeout_failure(e), admitted_generation=admission.generation)
            raise
        _exit_circuit_breaker(breaker, admission)
        return result
    finally:
        _admitted_breaker_generation.reset(generation_token)
        breaker.release_probe(admission)


def _run_under_circuit_breaker_sync(
    breaker: RedisCircuitBreaker,
    name: str,
    call: Callable[[], _RedisCallResult],
) -> _RedisCallResult:
    """Run one blocking Redis call under a circuit breaker, feeding the same health signal as the async path."""
    admission: Final = _enter_circuit_breaker(breaker, name)
    generation_token: Final = _admitted_breaker_generation.set(admission.generation)
    try:
        try:
            result: Final = call()
        except Exception as e:
            if _is_redis_health_failure(e):
                breaker.record_failure(is_timeout=is_redis_timeout_failure(e), admitted_generation=admission.generation)
            raise
        _exit_circuit_breaker(breaker, admission)
        return result
    finally:
        _admitted_breaker_generation.reset(generation_token)
        breaker.release_probe(admission)


def _redis_circuit_breaker_guard(method):
    """
    Decorator for RedisCache async methods.
    Checks the circuit breaker before each call; records success/failure after.
    Does not apply to ping/disconnect/test_connection (health/teardown must always run).

    A returning method is not proof of a healthy Redis: several methods catch their own
    connection errors and return a default so callers degrade rather than fail. Counting
    those as successes reset the failure streak on every request, so the breaker could
    never open and Redis was never taken out of the pool. Success is therefore recorded
    only when no failure was registered while the method ran.
    """

    @functools.wraps(method)
    async def wrapper(self: "RedisCache", *args, **kwargs):
        async def guarded() -> object:
            return await method(self, *args, **kwargs)

        return await _run_under_circuit_breaker(
            self._circuit_breaker,  # pyright: ignore[reportPrivateUsage]  # the guard is RedisCache's own decorator
            wrapper.__name__,
            lambda: self._admit_async_call(guarded),  # pyright: ignore[reportPrivateUsage]  # same decorator
        )

    return wrapper


def _redis_circuit_breaker_guard_sync(method: Callable[..., _RedisCallResult]) -> Callable[..., _RedisCallResult]:
    return functools.wraps(method)(
        lambda self, *args, **kwargs: _run_under_circuit_breaker_sync(
            self._circuit_breaker, method.__name__, lambda: method(self, *args, **kwargs)
        )
    )


class RedisCache(BaseCache):
    # if users don't provider one, use the default litellm cache

    def __init__(
        self,
        host=None,
        port=None,
        password=None,
        redis_flush_size: int | None = 100,
        namespace: str | None = None,
        startup_nodes: list | None = None,  # for redis-cluster
        socket_timeout: float | None = 5.0,  # default 5 second timeout
        **kwargs,
    ):
        from litellm._service_logger import ServiceLogging

        from .._redis import get_redis_client, get_redis_connection_pool

        redis_kwargs: Final = {}
        if host is not None:
            redis_kwargs["host"] = host
        if port is not None:
            redis_kwargs["port"] = port
        if password is not None:
            redis_kwargs["password"] = password
        if startup_nodes is not None:
            redis_kwargs["startup_nodes"] = startup_nodes
        if socket_timeout is not None:
            redis_kwargs["socket_timeout"] = socket_timeout

        ### HEALTH MONITORING OBJECT ###
        self.service_logger_obj: ServiceLogging = ServiceLogging()
        if isinstance(kwargs.get("service_logger_obj"), ServiceLogging):
            self.service_logger_obj = kwargs.pop("service_logger_obj")

        redis_kwargs.update(kwargs)
        self.redis_client = get_redis_client(**redis_kwargs)
        self.redis_async_client: async_redis_client | async_redis_cluster_client | None = None
        self.redis_kwargs = redis_kwargs
        self.async_redis_conn_pool = get_redis_connection_pool(**redis_kwargs)

        # redis namespaces
        self.namespace = namespace
        # for high traffic, we store the redis results in memory and then batch write to redis
        self.redis_batch_writing_buffer: list[tuple[str, object]] = []
        if redis_flush_size is None:
            self.redis_flush_size: int = 100
        else:
            self.redis_flush_size = redis_flush_size
        self.redis_version: str = "Unknown"
        try:
            if not coroutine_checker.is_async_callable(self.redis_client):
                self.redis_version = self.redis_client.info()["redis_version"]
        except Exception:
            pass

        self._circuit_breaker = RedisCircuitBreaker(
            failure_threshold=REDIS_CIRCUIT_BREAKER_FAILURE_THRESHOLD,
            recovery_timeout=REDIS_CIRCUIT_BREAKER_RECOVERY_TIMEOUT,
            enabled=REDIS_CIRCUIT_BREAKER_ENABLED,
            service_logger=self.service_logger_obj,
        )

        self._setup_health_pings()

        if litellm.default_redis_ttl is not None:
            super().__init__(default_ttl=int(litellm.default_redis_ttl))
        else:
            super().__init__()  # defaults to 60s

    def _admit_async_call(self, call: Callable[[], Awaitable[_RedisCallResult]]) -> Awaitable[_RedisCallResult]:
        return call()

    def _setup_health_pings(self):
        """Setup async and sync health pings for Redis."""
        # ASYNC HEALTH PING
        try:
            _ = asyncio.get_running_loop().create_task(self.ping())
        except Exception as e:
            if "no running event loop" in str(e):
                verbose_logger.debug("Ignoring async redis ping. No running event loop.")
            else:
                verbose_logger.error(
                    "Error connecting to Async Redis client - %s",
                    e,
                    extra={"error": str(e)},
                )
                self._handle_async_ping_error(e)

        # SYNC HEALTH PING
        try:
            if hasattr(self.redis_client, "ping"):
                self.redis_client.ping()
        except Exception as e:
            verbose_logger.error("Error connecting to Sync Redis client", extra={"error": str(e)})
            self._handle_sync_ping_error(e)

    def _handle_async_ping_error(self, e: Exception):
        """Handle async ping error with service failure hook."""
        try:
            loop: Final = asyncio.get_running_loop()
            start_time: Final = time.time()
            end_time: Final = start_time
            loop.create_task(
                self.service_logger_obj.async_service_failure_hook(
                    service=ServiceTypes.REDIS,
                    duration=end_time - start_time,
                    error=e,
                    call_type="redis_async_ping",
                )
            )
        except Exception:
            pass

    def _handle_sync_ping_error(self, e: Exception):
        """Handle sync ping error with service failure hook."""
        try:
            loop: Final = asyncio.get_running_loop()
            start_time: Final = time.time()
            end_time: Final = start_time
            loop.create_task(
                self.service_logger_obj.async_service_failure_hook(
                    service=ServiceTypes.REDIS,
                    duration=end_time - start_time,
                    error=e,
                    call_type="redis_sync_ping",
                )
            )
        except Exception:
            pass

    def _get_async_client_cache_key(self) -> str:
        """
        Generate a cache key for the async Redis client based on connection parameters.
        This ensures different Redis configurations use different cached clients.
        """
        # Sort keys to ensure consistent hash regardless of parameter order
        sorted_kwargs: Final = sorted(self.redis_kwargs.items())
        kwargs_str: Final = json.dumps(sorted_kwargs, sort_keys=True, default=_opaque_kwarg_key)
        kwargs_hash: Final = hashlib.sha256(kwargs_str.encode()).hexdigest()[:16]
        return f"async-redis-client-{kwargs_hash}"

    def init_async_client(
        self,
    ) -> async_redis_client | async_redis_cluster_client:
        from redis.asyncio import RedisCluster

        from litellm import in_memory_llm_clients_cache

        from .._redis import get_redis_async_client, get_redis_connection_pool

        cache_key: Final = self._get_async_client_cache_key()
        cached_client: Final = in_memory_llm_clients_cache.get_cache(key=cache_key)
        if cached_client is not None:
            redis_async_client = cast(async_redis_client | async_redis_cluster_client, cached_client)
        else:
            # Create new connection pool and client for current event loop
            self.async_redis_conn_pool = get_redis_connection_pool(**self.redis_kwargs)
            redis_async_client = get_redis_async_client(connection_pool=self.async_redis_conn_pool, **self.redis_kwargs)
            in_memory_llm_clients_cache.set_cache(
                key=cache_key,
                value=redis_async_client,
                litellm_owned_client=isinstance(redis_async_client, RedisCluster),
            )

        self.redis_async_client = redis_async_client
        return redis_async_client

    def init_pubsub_client(self) -> async_redis_client:  # pyright: ignore[reportUnknownParameterType]  # redis generics
        from redis.asyncio import RedisCluster

        from litellm import in_memory_llm_clients_cache

        client: Final = self.init_async_client()  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]  # redis generics
        if not isinstance(client, RedisCluster):
            return client  # pyright: ignore[reportUnknownVariableType]  # redis generics
        cache_key: Final = f"{self._get_async_client_cache_key()}-pubsub"
        cached_client: Final = in_memory_llm_clients_cache.get_cache(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]  # untyped in-memory client cache
            key=cache_key
        )
        if cached_client is not None:
            return cast(  # cast-ok: per-loop pub/sub client stored by this method  # pyright: ignore[reportUnknownVariableType]  # redis generics
                async_redis_client, cached_client
            )
        pubsub_client: Final = _cluster_node_pubsub_client(  # pyright: ignore[reportUnknownVariableType]  # redis generics
            cluster=client
        )
        in_memory_llm_clients_cache.set_cache(key=cache_key, value=pubsub_client, litellm_owned_client=True)  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]  # untyped in-memory client cache
        return pubsub_client  # pyright: ignore[reportUnknownVariableType]  # redis generics

    def _async_commands(self) -> _AsyncRedisCommands:
        return self.init_async_client()

    def check_and_fix_namespace(self, key: str) -> str:
        """
        Make sure each key starts with the given namespace
        """
        if key is None:
            return key
        if self.namespace and not key.startswith(self.namespace + ":"):
            key = self.namespace + ":" + key

        return key

    def _parse_redis_major_version(self) -> int:
        """
        Parse Redis version to extract the major version number.

        Handles multiple version formats:
        - Strings: "7.0.0", "6", "7.0.0-rc1", " 7.0.0 "
        - Floats: 7.0 (e.g., from AWS ElastiCache Valkey)
        - Integers: 7
        - Malformed: "latest", "", "Unknown" (defaults to DEFAULT_REDIS_MAJOR_VERSION)

        Returns:
            int: The major version number (defaults to DEFAULT_REDIS_MAJOR_VERSION if unparseable)
        """
        if self.redis_version == "Unknown":
            return DEFAULT_REDIS_MAJOR_VERSION

        try:
            version_str: Final = str(self.redis_version).strip()
            # Handle cases where there's no dot (e.g., "7" or 7)
            if "." in version_str:
                major_version = int(version_str.split(".")[0])
            else:
                # Direct integer or single-digit string
                major_version = int(float(version_str))
            return major_version
        except (ValueError, AttributeError):
            # Fallback for unparseable versions (e.g., "v7.0.0", "latest")
            return DEFAULT_REDIS_MAJOR_VERSION

    def set_cache(self, key: str, value: object, **kwargs):
        ttl: Final = self.get_ttl(**kwargs)
        print_verbose(
            "Set Redis Cache: key: %s\nValue %s\nttl=%s, redis_version=%s",
            key,
            value,
            ttl,
            self.redis_version,
        )
        key = self.check_and_fix_namespace(key=key)
        try:
            start_time: Final = time.time()
            self.redis_client.set(name=key, value=str(value), ex=ttl)
            end_time: Final = time.time()
            _duration: Final = end_time - start_time
            self.service_logger_obj.service_success_hook(
                service=ServiceTypes.REDIS,
                duration=_duration,
                call_type="set_cache",
                caller=_get_call_stack_info(),
                start_time=start_time,
                end_time=end_time,
            )
        except Exception as e:
            # NON blocking - notify users Redis is throwing an exception
            print_verbose(f"litellm.caching.caching: set() - Got exception from REDIS : {e}")

    def increment_cache(self, key, value: int, ttl: float | None = None, **kwargs) -> int:
        _redis_client: Final = self.redis_client
        start_time = time.time()
        set_ttl: Final = self.get_ttl(ttl=ttl)
        key = self.check_and_fix_namespace(key=key)
        try:
            start_time = time.time()
            result: Final[int] = _redis_client.incr(name=key, amount=value)
            end_time = time.time()
            _duration = end_time - start_time
            self.service_logger_obj.service_success_hook(
                service=ServiceTypes.REDIS,
                duration=_duration,
                call_type="increment_cache",
                caller=_get_call_stack_info(),
                start_time=start_time,
                end_time=end_time,
            )

            if set_ttl is not None:
                # check if key already has ttl, if not -> set ttl
                start_time = time.time()
                current_ttl: Final = _redis_client.ttl(key)
                end_time = time.time()
                _duration = end_time - start_time
                self.service_logger_obj.service_success_hook(
                    service=ServiceTypes.REDIS,
                    duration=_duration,
                    call_type="increment_cache_ttl",
                    caller=_get_call_stack_info(),
                    start_time=start_time,
                    end_time=end_time,
                )
                if current_ttl == -1:
                    # Key has no expiration
                    start_time = time.time()
                    _redis_client.expire(key, set_ttl)
                    end_time = time.time()
                    _duration = end_time - start_time
                    self.service_logger_obj.service_success_hook(
                        service=ServiceTypes.REDIS,
                        duration=_duration,
                        call_type="increment_cache_expire",
                        caller=_get_call_stack_info(),
                        start_time=start_time,
                        end_time=end_time,
                    )
            return result
        except Exception as e:
            ## LOGGING ##
            end_time = time.time()
            _duration = end_time - start_time
            log_redis_failure(
                verbose_logger, logging.ERROR, "LiteLLM Redis Caching: increment_cache() - Got exception from REDIS", e
            )
            raise e

    @_redis_circuit_breaker_guard_sync
    def increment_with_floor(self, key: str, value: int, ttl: int) -> int:
        """Add ``value`` to ``key``, clamp the result at zero, and give a new key ``ttl``, in one Lua call.

        A counter whose key expired while a request was still in flight would otherwise be
        recreated negative by that request's decrement. Clamping inside the same call is what
        keeps it safe: a separate corrective write could land after another pod's increment and
        erase it.

        The TTL is set only on a key that has none, so a counter expires ``ttl`` after it was
        created rather than ``ttl`` after it was last touched. Refreshing it on every touch
        would keep a count a dead worker never decremented alive for as long as the group
        takes traffic. Returns the resulting count.
        """
        namespaced_key: Final = self.check_and_fix_namespace(key=key)
        count: Final[object] = self.redis_client.eval(  # pyright: ignore[reportAttributeAccessIssue]  # stubs omit eval
            _INCREMENT_WITH_FLOOR_LUA, 1, namespaced_key, value, ttl
        )
        return _LUA_COUNT.validate_python(count)

    @_redis_circuit_breaker_guard_sync
    def batch_get_counts(self, key_list: list[str]) -> tuple[int | None, ...]:
        """Read integer counters for ``key_list``, in order, raising when Redis cannot answer.

        ``batch_get_cache`` swallows every failure and returns an empty dict, which the caller
        cannot tell apart from "every counter is unset". A caller that has to fall back to its
        own numbers when Redis is unreachable needs the failure, not a dict of zeros.
        """
        namespaced_keys: Final = [self.check_and_fix_namespace(key=key) for key in key_list]
        return _decoded_counts(self._run_redis_mget_operation(keys=namespaced_keys))

    @_redis_circuit_breaker_guard
    async def async_batch_get_counts(self, key_list: list[str]) -> tuple[int | None, ...]:
        """Async twin of ``batch_get_counts``, raising on failure the same way."""
        namespaced_keys: Final = [self.check_and_fix_namespace(key=key) for key in key_list]
        return _decoded_counts(await self._async_run_redis_mget_operation(keys=namespaced_keys))

    @_redis_circuit_breaker_guard
    async def async_scan_iter(self, pattern: str, count: int = 100) -> list:
        start_time: Final = time.time()
        try:
            keys: Final = []
            _redis_client: Final = self.init_async_client()
            if not hasattr(_redis_client, "scan_iter"):
                verbose_logger.debug(
                    "Redis client does not support scan_iter, potentially using Redis Cluster. Returning empty list."
                )
                return []

            pattern = self.check_and_fix_namespace(key=pattern)
            async for key in _redis_client.scan_iter(match=pattern + "*", count=count):
                keys.append(key)
                if len(keys) >= count:
                    break

            ## LOGGING ##
            end_time = time.time()
            _duration = end_time - start_time
            asyncio.create_task(
                self.service_logger_obj.async_service_success_hook(
                    service=ServiceTypes.REDIS,
                    duration=_duration,
                    call_type="async_scan_iter",
                    caller=_get_call_stack_info(),
                    start_time=start_time,
                    end_time=end_time,
                )
            )  # DO NOT SLOW DOWN CALL B/C OF THIS
            return keys
        except Exception as e:
            # NON blocking - notify users Redis is throwing an exception
            ## LOGGING ##
            end_time = time.time()
            _duration = end_time - start_time
            asyncio.create_task(
                self.service_logger_obj.async_service_failure_hook(
                    service=ServiceTypes.REDIS,
                    duration=_duration,
                    error=e,
                    call_type="async_scan_iter",
                    caller=_get_call_stack_info(),
                    start_time=start_time,
                    end_time=end_time,
                )
            )
            raise e

    def async_register_script(self, script: str) -> Callable[..., Awaitable[Any]]:
        """
        Register a Lua script with Redis asynchronously.
        Works with both standalone Redis and Redis Cluster.

        The returned callable namespaces every key it is invoked with, so Lua
        scripts hit the same prefixed keys as get/set/increment. Without this,
        scripts would operate on raw keys while the rest of the cache uses the
        namespace, leaving rate-limit and lock keys outside the configured prefix.

        Registration is deferred to call time and cached per running event loop
        (via in_memory_llm_clients_cache, which keys its entries on the loop). A
        registered script is bound to the connection of the loop it was created
        on; awaiting it from another loop raises "got Future attached to a
        different loop". Binding lazily on the calling loop gives the script the
        same per-loop scoping init_async_client already gives the clients, so a
        script registered once at startup is never reused across loops.

        Args:
            script (str): The Lua script to register

        Returns:
            A callable ``(keys, args, client=None)`` that runs the script
            against the calling loop's Redis client.
        """
        # Keyed by connection params and namespace as well as the script, so
        # two RedisCache instances pointing at different servers or using
        # different key prefixes never share an executor; in_memory_llm_clients_cache
        # then adds the running loop, completing the per-(client, namespace, loop)
        # scoping.
        script_cache_key: Final = (
            f"redis-registered-script-{self._get_async_client_cache_key()}-"
            f"{self.namespace}-{hashlib.sha256(script.encode()).hexdigest()[:16]}"
        )

        async def run_script(
            keys: Sequence[str],
            args: Sequence[str | bytes | int | float],
            client: object = None,
        ) -> object:
            async def execute() -> object:
                executor: Callable[..., Awaitable[object]] | None = litellm.in_memory_llm_clients_cache.get_cache(
                    key=script_cache_key
                )
                if executor is None:
                    executor = self._register_script_for_current_loop(script)
                    litellm.in_memory_llm_clients_cache.set_cache(key=script_cache_key, value=executor)
                return await executor(keys=keys, args=args, client=client)

            return await _run_under_circuit_breaker(
                self._circuit_breaker, "run_script", lambda: self._admit_async_call(execute)
            )

        return run_script

    def _register_script_for_current_loop(self, script: str) -> Callable[..., Awaitable[object]]:
        """
        Register the script against the current event loop's Redis client.

        Kept separate from async_register_script so each loop caches its own
        executor; see that method for why the binding must be per loop.
        """
        _redis_client: Final[Any] = self.init_async_client()
        if hasattr(_redis_client, "register_script"):
            registered_script: Final = _redis_client.register_script(script)

            async def standalone_executor(
                keys: Sequence[str],
                args: Sequence[str | bytes | int | float],
                client: object = None,
            ) -> object:
                namespaced_keys: Final = tuple(self.check_and_fix_namespace(key=key) for key in keys)
                return await registered_script(keys=namespaced_keys, args=args, client=client)

            return standalone_executor

        if hasattr(_redis_client, "script_load"):
            script_sha: Final = _redis_client.script_load(script)

            async def cluster_executor(
                keys: Sequence[str],
                args: Sequence[str | bytes | int | float],
                client: object = None,
            ) -> object:
                namespaced_keys: Final = tuple(self.check_and_fix_namespace(key=key) for key in keys)
                return await _redis_client.evalsha(script_sha, len(namespaced_keys), *namespaced_keys, *args)

            return cluster_executor

        raise ValueError("Redis client does not support Lua script registration")

    @_redis_circuit_breaker_guard
    async def async_set_cache(self, key: str | None, value: object, **kwargs):
        from redis.asyncio import Redis

        if key is None:
            verbose_logger.debug(
                "LiteLLM Redis Caching: async set() skipped — key is None, value=%r",
                value,
            )
            return None

        start_time: Final = time.time()
        try:
            _redis_client: Final[Redis] = self.init_async_client()
        except Exception as e:
            end_time = time.time()
            _duration = end_time - start_time
            asyncio.create_task(
                self.service_logger_obj.async_service_failure_hook(
                    service=ServiceTypes.REDIS,
                    duration=_duration,
                    error=e,
                    start_time=start_time,
                    end_time=end_time,
                    parent_otel_span=get_parent_otel_span_from_kwargs(kwargs),
                    call_type="async_set_cache",
                    caller=_get_call_stack_info(),
                )
            )
            log_redis_failure(
                verbose_logger, logging.ERROR, "LiteLLM Redis Caching: async set() - Got exception from REDIS", e
            )
            raise e

        key = self.check_and_fix_namespace(key=key)
        ttl: Final = self.get_ttl(**kwargs)
        nx: Final = kwargs.get("nx", False)
        print_verbose("Set ASYNC Redis Cache: key: %s\nValue %s\nttl=%s", key, value, ttl)

        try:
            if not hasattr(_redis_client, "set"):
                raise Exception("Redis client cannot set cache. Attribute not found.")
            result: Final = await _redis_client.set(
                name=key,
                value=json.dumps(value),
                nx=nx,
                ex=ttl,
            )
            print_verbose("Successfully Set ASYNC Redis Cache: key: %s\nValue %s\nttl=%s", key, value, ttl)
            end_time = time.time()
            _duration = end_time - start_time
            asyncio.create_task(
                self.service_logger_obj.async_service_success_hook(
                    service=ServiceTypes.REDIS,
                    duration=_duration,
                    call_type="async_set_cache",
                    caller=_get_call_stack_info(),
                    start_time=start_time,
                    end_time=end_time,
                    parent_otel_span=get_parent_otel_span_from_kwargs(kwargs),
                )
            )
            return result
        except Exception as e:
            end_time = time.time()
            _duration = end_time - start_time
            asyncio.create_task(
                self.service_logger_obj.async_service_failure_hook(
                    service=ServiceTypes.REDIS,
                    duration=_duration,
                    error=e,
                    call_type="async_set_cache",
                    caller=_get_call_stack_info(),
                    start_time=start_time,
                    end_time=end_time,
                    parent_otel_span=get_parent_otel_span_from_kwargs(kwargs),
                )
            )
            log_redis_failure(
                verbose_logger, logging.ERROR, "LiteLLM Redis Caching: async set() - Got exception from REDIS", e
            )
            _record_swallowed_redis_failure(self._circuit_breaker, e)

    async def _pipeline_helper(
        self,
        pipe: pipeline | cluster_pipeline,
        cache_list: Sequence[tuple[str, object]],
        ttl: float | None,
    ) -> list:
        """
        Helper function for executing a pipeline of set operations on Redis
        """
        ttl = self.get_ttl(ttl=ttl)
        # Iterate through each key-value pair in the cache_list and set them in the pipeline.
        for cache_key, cache_value in cache_list:
            cache_key = self.check_and_fix_namespace(key=cache_key)
            print_verbose("Set ASYNC Redis Cache PIPELINE: key: %s\nValue %s\nttl=%s", cache_key, cache_value, ttl)
            json_cache_value = json.dumps(cache_value)
            # Set the value with a TTL if it's provided.
            _td: timedelta | None = None
            if ttl is not None:
                _td = timedelta(seconds=ttl)
            pipe.set(
                name=cache_key,
                value=json_cache_value,
                ex=_td,
            )
        # Execute the pipeline and return the results.
        results: Final = await pipe.execute()
        return results

    @_redis_circuit_breaker_guard
    async def async_set_cache_pipeline(
        self, cache_list: Sequence[tuple[str, object]], ttl: float | None = None, **kwargs
    ):
        """
        Use Redis Pipelines for bulk write operations
        """
        # don't waste a network request if there's nothing to set
        if len(cache_list) == 0:
            return

        _redis_client: Final = self.init_async_client()
        start_time: Final = time.time()

        print_verbose(
            "Set Async Redis Cache: key list: %s\nttl=%s, redis_version=%s",
            cache_list,
            ttl,
            self.redis_version,
        )
        try:
            async with _redis_client.pipeline(transaction=False) as pipe:
                results: Final = await self._pipeline_helper(pipe, cache_list, ttl)

            print_verbose(f"pipeline results: {results}")
            # Optionally, you could process 'results' to make sure that all set operations were successful.
            ## LOGGING ##
            end_time = time.time()
            _duration = end_time - start_time
            asyncio.create_task(
                self.service_logger_obj.async_service_success_hook(
                    service=ServiceTypes.REDIS,
                    duration=_duration,
                    call_type="async_set_cache_pipeline",
                    caller=_get_call_stack_info(),
                    start_time=start_time,
                    end_time=end_time,
                    parent_otel_span=get_parent_otel_span_from_kwargs(kwargs),
                )
            )
            return
        except Exception as e:
            ## LOGGING ##
            end_time = time.time()
            _duration = end_time - start_time
            asyncio.create_task(
                self.service_logger_obj.async_service_failure_hook(
                    service=ServiceTypes.REDIS,
                    duration=_duration,
                    error=e,
                    call_type="async_set_cache_pipeline",
                    caller=_get_call_stack_info(),
                    start_time=start_time,
                    end_time=end_time,
                    parent_otel_span=get_parent_otel_span_from_kwargs(kwargs),
                )
            )

            log_redis_failure(
                verbose_logger,
                logging.ERROR,
                "LiteLLM Redis Caching: async set_cache_pipeline() - Got exception from REDIS",
                e,
            )
            _record_swallowed_redis_failure(self._circuit_breaker, e)

    @_redis_circuit_breaker_guard
    async def async_set_cache_pipeline_with_ttls(self, cache_list: Sequence[tuple[str, object, float | None]]) -> None:
        """One round trip for writes whose TTLs differ; a ``None`` TTL falls back to the default TTL."""
        if len(cache_list) == 0:
            return
        commands: Final = tuple(
            (self.check_and_fix_namespace(key=cache_key), json.dumps(cache_value), self.get_ttl(ttl=ttl))
            for cache_key, cache_value, ttl in cache_list
        )
        start_time: Final = time.time()
        try:
            async with self.init_async_client().pipeline(transaction=False) as pipe:
                for cache_key, json_cache_value, ttl in commands:
                    pipe.set(name=cache_key, value=json_cache_value, ex=None if ttl is None else timedelta(seconds=ttl))
                await pipe.execute()
            asyncio.create_task(
                self.service_logger_obj.async_service_success_hook(
                    service=ServiceTypes.REDIS,
                    duration=time.time() - start_time,
                    call_type="async_set_cache_pipeline_with_ttls",
                    caller=_get_call_stack_info(),
                    start_time=start_time,
                    end_time=time.time(),
                )
            )
        except Exception as e:
            asyncio.create_task(
                self.service_logger_obj.async_service_failure_hook(
                    service=ServiceTypes.REDIS,
                    duration=time.time() - start_time,
                    error=e,
                    call_type="async_set_cache_pipeline_with_ttls",
                    caller=_get_call_stack_info(),
                    start_time=start_time,
                    end_time=time.time(),
                )
            )
            log_redis_failure(
                verbose_logger,
                logging.ERROR,
                "LiteLLM Redis Caching: async_set_cache_pipeline_with_ttls() - Got exception from REDIS",
                e,
            )
            _record_swallowed_redis_failure(self._circuit_breaker, e)

    @_redis_circuit_breaker_guard
    async def async_raw_mget(self, keys: Sequence[str]) -> Sequence[object] | None:
        """MGET raw values under the circuit breaker, namespacing keys and supporting clusters.

        Backend failures and an open circuit breaker raise; misses are returned as None values.
        """
        if len(keys) == 0:
            return ()
        client: Final = self.init_async_client()
        namespaced_keys: Final = tuple(self.check_and_fix_namespace(key=key) for key in keys)
        cluster_mget: Final = getattr(client, "mget_nonatomic", None)
        if callable(cluster_mget):
            return await cast(  # cast-ok: cluster client mget_nonatomic is looked up dynamically
                "Callable[..., Awaitable[Sequence[object] | None]]", cluster_mget
            )(keys=namespaced_keys)
        return await client.mget(keys=namespaced_keys)

    @_redis_circuit_breaker_guard
    async def async_raw_set_pipeline(self, entries: Sequence[tuple[str, str, int]]) -> None:
        """SET raw (key, value, ttl_seconds) entries in one pipeline under the circuit breaker.

        Per-command failures and backend failures raise so callers can tell a write did not persist.
        """
        if len(entries) == 0:
            return
        client: Final = self.init_async_client()
        commands: Final = tuple(
            (self.check_and_fix_namespace(key=key), value, ttl_seconds) for key, value, ttl_seconds in entries
        )
        async with client.pipeline(transaction=False) as pipe:
            for key, value, ttl_seconds in commands:
                pipe.set(name=key, value=value, ex=ttl_seconds)
            raw_results: Final = await pipe.execute(raise_on_error=False)
        validated: Final = self._validate_stream_sequence(raw_results, "raw SET pipeline")
        if len(validated) != len(commands):
            raise RedisStreamDecodeError(
                f"raw SET pipeline returned {len(validated)} results for {len(commands)} commands"
            )
        error_result: Final = next((result for result in validated if isinstance(result, BaseException)), None)
        if error_result is not None:
            raise error_result

    async def _set_cache_sadd_helper(
        self,
        redis_client: async_redis_client,
        key: str,
        value: list,
        ttl: float | None,
    ) -> None:
        """Helper function for async_set_cache_sadd. Separated for testing."""
        ttl = self.get_ttl(ttl=ttl)
        try:
            await redis_client.sadd(key, *value)
            if ttl is not None:
                _td: Final = timedelta(seconds=ttl)
                await redis_client.expire(key, _td)
        except Exception:
            raise

    @_redis_circuit_breaker_guard
    async def async_set_cache_sadd(self, key, value: list, ttl: float | None, **kwargs):
        from redis.asyncio import Redis

        start_time: Final = time.time()
        try:
            _redis_client: Final[Redis] = self.init_async_client()
        except Exception as e:
            end_time = time.time()
            _duration = end_time - start_time
            asyncio.create_task(
                self.service_logger_obj.async_service_failure_hook(
                    service=ServiceTypes.REDIS,
                    duration=_duration,
                    error=e,
                    start_time=start_time,
                    end_time=end_time,
                    parent_otel_span=get_parent_otel_span_from_kwargs(kwargs),
                    call_type="async_set_cache_sadd",
                    caller=_get_call_stack_info(),
                )
            )
            # NON blocking - notify users Redis is throwing an exception
            log_redis_failure(
                verbose_logger, logging.ERROR, "LiteLLM Redis Caching: async set() - Got exception from REDIS", e
            )
            raise e

        key = self.check_and_fix_namespace(key=key)
        print_verbose("Set ASYNC Redis Cache: key: %s\nValue %s\nttl=%s", key, value, ttl)
        try:
            await self._set_cache_sadd_helper(redis_client=_redis_client, key=key, value=value, ttl=ttl)
            print_verbose("Successfully Set ASYNC Redis Cache SADD: key: %s\nValue %s\nttl=%s", key, value, ttl)
            end_time = time.time()
            _duration = end_time - start_time
            asyncio.create_task(
                self.service_logger_obj.async_service_success_hook(
                    service=ServiceTypes.REDIS,
                    duration=_duration,
                    call_type="async_set_cache_sadd",
                    caller=_get_call_stack_info(),
                    start_time=start_time,
                    end_time=end_time,
                    parent_otel_span=get_parent_otel_span_from_kwargs(kwargs),
                )
            )
        except Exception as e:
            end_time = time.time()
            _duration = end_time - start_time
            asyncio.create_task(
                self.service_logger_obj.async_service_failure_hook(
                    service=ServiceTypes.REDIS,
                    duration=_duration,
                    error=e,
                    call_type="async_set_cache_sadd",
                    caller=_get_call_stack_info(),
                    start_time=start_time,
                    end_time=end_time,
                    parent_otel_span=get_parent_otel_span_from_kwargs(kwargs),
                )
            )
            # NON blocking - notify users Redis is throwing an exception
            log_redis_failure(
                verbose_logger,
                logging.ERROR,
                "LiteLLM Redis Caching: async set_cache_sadd() - Got exception from REDIS",
                e,
            )
            _record_swallowed_redis_failure(self._circuit_breaker, e)

    @_redis_circuit_breaker_guard
    async def batch_cache_write(self, key, value, **kwargs):
        print_verbose(
            f"in batch cache writing for redis buffer size={len(self.redis_batch_writing_buffer)}",
        )
        key = self.check_and_fix_namespace(key=key)
        self.redis_batch_writing_buffer.append((key, value))
        if len(self.redis_batch_writing_buffer) >= self.redis_flush_size:
            await self.flush_cache_buffer()  # logging done in here

    @staticmethod
    async def _incrbyfloat_with_ttl(
        _redis_client: "Redis", key: str, value: float, ttl: int | None, refresh_ttl: bool
    ) -> float:
        """INCRBYFLOAT plus its TTL command in one round trip; a third only when an unexpiring key needs an EXPIRE."""
        if ttl is None:
            return await _redis_client.incrbyfloat(name=key, amount=value)
        async with _redis_client.pipeline(transaction=False) as pipe:
            pipe.incrbyfloat(name=key, amount=value)
            if refresh_ttl:
                pipe.expire(key, ttl)
            else:
                pipe.ttl(key)
            result, ttl_or_expire = await pipe.execute()
        if not refresh_ttl and ttl_or_expire == -1:
            await _redis_client.expire(key, ttl)
        return float(result)

    @_redis_circuit_breaker_guard
    async def async_increment(
        self,
        key,
        value: float,
        ttl: int | None = None,
        parent_otel_span: Span | None = None,
        refresh_ttl: bool = False,
    ) -> float:
        from redis.asyncio import Redis

        _redis_client: Final[Redis] = self.init_async_client()
        start_time: Final = time.time()
        _used_ttl: Final = self.get_ttl(ttl=ttl)
        key = self.check_and_fix_namespace(key=key)
        try:
            result: Final = await self._incrbyfloat_with_ttl(
                _redis_client, key=key, value=value, ttl=_used_ttl, refresh_ttl=refresh_ttl
            )

            ## LOGGING ##
            end_time = time.time()
            _duration = end_time - start_time

            asyncio.create_task(
                self.service_logger_obj.async_service_success_hook(
                    service=ServiceTypes.REDIS,
                    duration=_duration,
                    call_type="async_increment",
                    caller=_get_call_stack_info(),
                    start_time=start_time,
                    end_time=end_time,
                    parent_otel_span=parent_otel_span,
                )
            )
            return result
        except Exception as e:
            ## LOGGING ##
            end_time = time.time()
            _duration = end_time - start_time
            asyncio.create_task(
                self.service_logger_obj.async_service_failure_hook(
                    service=ServiceTypes.REDIS,
                    duration=_duration,
                    error=e,
                    call_type="async_increment",
                    caller=_get_call_stack_info(),
                    start_time=start_time,
                    end_time=end_time,
                    parent_otel_span=parent_otel_span,
                )
            )
            log_redis_failure(
                verbose_logger,
                logging.ERROR,
                "LiteLLM Redis Caching: async async_increment() - Got exception from REDIS",
                e,
            )
            raise e

    @_redis_circuit_breaker_guard
    async def async_set_max(
        self,
        key: str,
        value: float,
        ttl: int | None = None,
    ) -> float | None:
        """Atomically set ``key`` to ``value`` only when ``value`` is greater
        than the stored value (or the key is unset), refreshing the TTL.

        Monotonic by construction: it never lowers the stored value, so a repair
        that writes an authoritative-but-slightly-stale total cannot clobber a
        concurrent increment that has already pushed the counter higher. The
        GET/compare/SET runs in a single Lua call, so it is also atomic across
        racing callers and pods. Returns the resulting value.
        """
        _redis_client: Final = self.init_async_client()
        _used_ttl: Final = self.get_ttl(ttl=ttl)
        key = self.check_and_fix_namespace(key=key)
        lua: Final = (
            "local cur = redis.call('GET', KEYS[1]) "
            "if cur == false or tonumber(cur) < tonumber(ARGV[1]) then "
            "if tonumber(ARGV[2]) > 0 then "
            "redis.call('SET', KEYS[1], ARGV[1], 'EX', ARGV[2]) "
            "else redis.call('SET', KEYS[1], ARGV[1]) end "
            "return ARGV[1] end "
            "return cur"
        )
        result = cast(
            "str | bytes | int | float | None",
            await _redis_client.eval(lua, 1, key, str(value), str(int(_used_ttl or 0))),
        )
        if result is None:
            return None
        if isinstance(result, bytes):
            result = result.decode()
        return float(result)

    @_redis_circuit_breaker_guard
    async def async_increment_with_floor(self, key: str, value: int, ttl: int) -> int:
        """Async twin of ``increment_with_floor``, sharing its Lua script and its guarantees."""
        _redis_client: Final = self._async_commands()
        namespaced_key: Final = self.check_and_fix_namespace(key=key)
        count: Final = await _redis_client.eval(_INCREMENT_WITH_FLOOR_LUA, 1, namespaced_key, value, ttl)
        return _LUA_COUNT.validate_python(count)

    @_redis_circuit_breaker_guard
    async def async_increment_if_present(
        self, key: str, value: float, parent_otel_span: Span | None = None
    ) -> float | None:
        _redis_client: Final = self._async_commands()
        namespaced_key: Final = self.check_and_fix_namespace(key=key)
        start_time: Final = time.time()
        try:
            total: Final = _LUA_OPTIONAL_TOTAL.validate_python(
                await _redis_client.eval(_INCREMENT_IF_PRESENT_LUA, 1, namespaced_key, value)
            )
        except Exception as e:
            failed_at: Final = time.time()
            asyncio.create_task(
                self.service_logger_obj.async_service_failure_hook(
                    service=ServiceTypes.REDIS,
                    duration=failed_at - start_time,
                    error=e,
                    call_type="async_increment_if_present",
                    caller=_get_call_stack_info(),
                    start_time=start_time,
                    end_time=failed_at,
                    parent_otel_span=parent_otel_span,
                )
            )
            raise
        end_time: Final = time.time()
        asyncio.create_task(
            self.service_logger_obj.async_service_success_hook(
                service=ServiceTypes.REDIS,
                duration=end_time - start_time,
                call_type="async_increment_if_present",
                caller=_get_call_stack_info(),
                start_time=start_time,
                end_time=end_time,
                parent_otel_span=parent_otel_span,
            )
        )
        return total

    async def flush_cache_buffer(self):
        print_verbose(f"flushing to redis....reached size of buffer {len(self.redis_batch_writing_buffer)}")
        await self.async_set_cache_pipeline(self.redis_batch_writing_buffer)
        self.redis_batch_writing_buffer = []

    def _get_cache_logic(self, cached_response: bytes | str | None):
        """
        Common 'get_cache_logic' across sync + async redis client implementations
        """
        if cached_response is None:
            return None
        decoded: Final = cached_response.decode("utf-8") if isinstance(cached_response, bytes) else cached_response
        try:
            return json.loads(decoded)
        except Exception:
            return ast.literal_eval(decoded)

    @_redis_circuit_breaker_guard_sync
    def get_cache(self, key, parent_otel_span: Span | None = None, **kwargs):
        try:
            key = self.check_and_fix_namespace(key=key)
            print_verbose(f"Get Redis Cache: key: {key}")
            start_time: Final = time.time()
            cached_response: Final = self.redis_client.get(key)
            end_time: Final = time.time()
            _duration: Final = end_time - start_time
            self.service_logger_obj.service_success_hook(
                service=ServiceTypes.REDIS,
                duration=_duration,
                call_type="get_cache",
                caller=_get_call_stack_info(),
                start_time=start_time,
                end_time=end_time,
                parent_otel_span=parent_otel_span,
            )
            print_verbose("Got Redis Cache: key: %s, cached_response %s", key, cached_response)
            return self._get_cache_logic(cached_response=cached_response)
        except Exception as e:
            log_redis_failure(
                verbose_logger, logging.ERROR, "litellm.caching.caching: get() - Got exception from REDIS", e
            )
            _record_swallowed_redis_failure(self._circuit_breaker, e)

    def _run_redis_mget_operation(self, keys: list[str]) -> Sequence[bytes | str | None]:
        """
        Wrapper to call `mget` on the redis client

        We use a wrapper so RedisCluster can override this method
        """
        return self.redis_client.mget(keys=keys)

    async def _async_run_redis_mget_operation(self, keys: list[str]) -> Sequence[bytes | str | None]:
        """
        Wrapper to call `mget` on the redis client

        We use a wrapper so RedisCluster can override this method
        """
        async_redis_client: Final = self.init_async_client()
        return await async_redis_client.mget(keys=keys)

    def batch_get_cache(
        self,
        key_list: list[str] | list[str | None],
        parent_otel_span: Span | None = None,
    ) -> dict:
        """
        Use Redis for bulk read operations

        Args:
            key_list: List of keys to get from Redis
            parent_otel_span: Optional parent OpenTelemetry span

        Returns:
            dict: A dictionary mapping keys to their cached values
        """
        key_value_dict = {}
        _key_list: Final = [key for key in key_list if key is not None]
        start_time: Final = time.time()
        admission: Final = _enter_circuit_breaker(self._circuit_breaker, "batch_get_cache")

        try:
            _keys: Final = [self.check_and_fix_namespace(key=cache_key or "") for cache_key in _key_list]
            results: Final = self._run_redis_mget_operation(keys=_keys)
            _exit_circuit_breaker(self._circuit_breaker, admission)
            end_time: Final = time.time()
            _duration: Final = end_time - start_time
            self.service_logger_obj.service_success_hook(
                service=ServiceTypes.REDIS,
                duration=_duration,
                call_type="batch_get_cache",
                caller=_get_call_stack_info(),
                start_time=start_time,
                end_time=end_time,
                parent_otel_span=parent_otel_span,
            )

            # Associate the results back with their keys.
            # 'results' is a list of values corresponding to the order of keys in '_key_list'.
            key_value_dict = dict(zip(_key_list, results))

            decoded_results: Final = {}
            for k, v in key_value_dict.items():
                if isinstance(k, bytes):
                    k = k.decode("utf-8")
                v = self._get_cache_logic(v)
                decoded_results[k] = v

            return decoded_results
        except Exception as e:
            failed_at: Final = time.time()
            self.service_logger_obj.service_failure_hook(
                service=ServiceTypes.REDIS,
                duration=failed_at - start_time,
                error=e,
                call_type="batch_get_cache",
                caller=_get_call_stack_info(),
                start_time=start_time,
                end_time=failed_at,
                parent_otel_span=parent_otel_span,
            )
            log_redis_failure(verbose_logger, logging.ERROR, "Error occurred in batch get cache", e)
            _record_swallowed_redis_failure(
                self._circuit_breaker,
                e,
                admitted_generation=admission.generation,
            )
            return key_value_dict
        finally:
            self._circuit_breaker.release_probe(admission)

    @_redis_circuit_breaker_guard
    async def async_get_cache(self, key, parent_otel_span: Span | None = None, **kwargs):
        from redis.asyncio import Redis

        _redis_client: Final[Redis] = self.init_async_client()
        key = self.check_and_fix_namespace(key=key)
        start_time: Final = time.time()

        try:
            print_verbose(f"Get Async Redis Cache: key: {key}")
            cached_response: Final = await _redis_client.get(key)
            print_verbose("Got Async Redis Cache: key: %s, cached_response %s", key, cached_response)
            response: Final = self._get_cache_logic(cached_response=cached_response)

            end_time = time.time()
            _duration = end_time - start_time
            asyncio.create_task(
                self.service_logger_obj.async_service_success_hook(
                    service=ServiceTypes.REDIS,
                    duration=_duration,
                    call_type="async_get_cache",
                    caller=_get_call_stack_info(),
                    start_time=start_time,
                    end_time=end_time,
                    parent_otel_span=parent_otel_span,
                )
            )
            return response
        except Exception as e:
            end_time = time.time()
            _duration = end_time - start_time
            asyncio.create_task(
                self.service_logger_obj.async_service_failure_hook(
                    service=ServiceTypes.REDIS,
                    duration=_duration,
                    error=e,
                    call_type="async_get_cache",
                    caller=_get_call_stack_info(),
                    start_time=start_time,
                    end_time=end_time,
                    parent_otel_span=parent_otel_span,
                )
            )
            print_verbose(f"litellm.caching.caching: async get() - Got exception from REDIS: {e}")
            _record_swallowed_redis_failure(self._circuit_breaker, e)

    @_redis_circuit_breaker_guard
    async def async_batch_get_cache(
        self,
        key_list: list[str] | list[str | None],
        parent_otel_span: Span | None = None,
    ) -> dict:
        """
        Use Redis for bulk read operations

        Args:
            key_list: List of keys to get from Redis
            parent_otel_span: Optional parent OpenTelemetry span

        Returns:
            dict: A dictionary mapping keys to their cached values

        `.mget` does not support None keys. This will filter out None keys.
        """
        # typed as Any, redis python lib has incomplete type stubs for RedisCluster and does not include `mget`
        key_value_dict = {}
        start_time: Final = time.time()
        _key_list: Final = [key for key in key_list if key is not None]
        try:
            _keys: Final = []
            for cache_key in _key_list:
                cache_key = self.check_and_fix_namespace(key=cache_key)
                _keys.append(cache_key)
            results: Final = await self._async_run_redis_mget_operation(keys=_keys)
            ## LOGGING ##
            end_time = time.time()
            _duration = end_time - start_time
            asyncio.create_task(
                self.service_logger_obj.async_service_success_hook(
                    service=ServiceTypes.REDIS,
                    duration=_duration,
                    call_type="async_batch_get_cache",
                    caller=_get_call_stack_info(),
                    start_time=start_time,
                    end_time=end_time,
                    parent_otel_span=parent_otel_span,
                )
            )

            # Associate the results back with their keys.
            # 'results' is a list of values corresponding to the order of keys in 'key_list'.
            key_value_dict = dict(zip(_key_list, results))

            decoded_results: Final = {}
            for k, v in key_value_dict.items():
                if isinstance(k, bytes):
                    k = k.decode("utf-8")
                v = self._get_cache_logic(v)
                decoded_results[k] = v

            return decoded_results
        except Exception as e:
            ## LOGGING ##
            end_time = time.time()
            _duration = end_time - start_time
            asyncio.create_task(
                self.service_logger_obj.async_service_failure_hook(
                    service=ServiceTypes.REDIS,
                    duration=_duration,
                    error=e,
                    call_type="async_batch_get_cache",
                    caller=_get_call_stack_info(),
                    start_time=start_time,
                    end_time=end_time,
                    parent_otel_span=parent_otel_span,
                )
            )
            log_redis_failure(verbose_logger, logging.ERROR, "Error occurred in async batch get cache", e)
            _record_swallowed_redis_failure(self._circuit_breaker, e)
            return key_value_dict

    def sync_ping(self) -> bool:
        """
        Tests if the sync redis client is correctly setup.
        """
        print_verbose("Pinging Sync Redis Cache")
        start_time: Final = time.time()
        try:
            response: Final[bool] = self.redis_client.ping()
            print_verbose(f"Redis Cache PING: {response}")
            ## LOGGING ##
            end_time = time.time()
            _duration = end_time - start_time
            self.service_logger_obj.service_success_hook(
                service=ServiceTypes.REDIS,
                duration=_duration,
                call_type="sync_ping",
                caller=_get_call_stack_info(),
                start_time=start_time,
                end_time=end_time,
            )
            return response
        except Exception as e:
            # NON blocking - notify users Redis is throwing an exception
            ## LOGGING ##
            end_time = time.time()
            _duration = end_time - start_time
            self.service_logger_obj.service_failure_hook(
                service=ServiceTypes.REDIS,
                duration=_duration,
                error=e,
                call_type="sync_ping",
                caller=_get_call_stack_info(),
            )
            verbose_logger.error("LiteLLM Redis Cache PING: - Got exception from REDIS : %s", e)
            raise e

    async def ping(self) -> bool:
        _redis_client: Final = self._async_commands()
        start_time: Final = time.time()
        print_verbose("Pinging Async Redis Cache")
        try:
            response: Final = await _redis_client.ping()
            ## LOGGING ##
            end_time = time.time()
            _duration = end_time - start_time
            asyncio.create_task(
                self.service_logger_obj.async_service_success_hook(
                    service=ServiceTypes.REDIS,
                    duration=_duration,
                    call_type="async_ping",
                    caller=_get_call_stack_info(),
                )
            )
            return response
        except Exception as e:
            # NON blocking - notify users Redis is throwing an exception
            ## LOGGING ##
            end_time = time.time()
            _duration = end_time - start_time
            asyncio.create_task(
                self.service_logger_obj.async_service_failure_hook(
                    service=ServiceTypes.REDIS,
                    duration=_duration,
                    error=e,
                    call_type="async_ping",
                    caller=_get_call_stack_info(),
                )
            )
            verbose_logger.error("LiteLLM Redis Cache PING: - Got exception from REDIS : %s", e)
            raise e

    @_redis_circuit_breaker_guard
    async def delete_cache_keys(self, keys):
        _redis_client: Final = self._async_commands()
        keys = [self.check_and_fix_namespace(key=key) for key in keys]
        # keys is a list, unpack it so it gets passed as individual elements to delete
        await _redis_client.delete(*keys)

    def client_list(self) -> list:
        client_list: Final[list] = self.redis_client.client_list()
        return client_list

    def info(self):
        info: Final = self.redis_client.info()
        return info

    def flush_cache(self):
        self.redis_client.flushall()

    def flushall(self):
        self.redis_client.flushall()

    async def disconnect(self):
        from litellm import in_memory_llm_clients_cache

        if self.async_redis_conn_pool is not None:
            await self.async_redis_conn_pool.disconnect(inuse_connections=True)
        cached_pubsub_client: Final = cast(  # cast-ok: only this module stores clients under this key  # pyright: ignore[reportUnknownVariableType]  # redis generics
            async_redis_client | None,
            in_memory_llm_clients_cache.get_cache(  # pyright: ignore[reportUnknownMemberType]  # untyped in-memory client cache
                key=f"{self._get_async_client_cache_key()}-pubsub"
            ),
        )
        if cached_pubsub_client is not None:
            try:
                await cached_pubsub_client.aclose()  # pyright: ignore[reportUnknownMemberType, reportAttributeAccessIssue]  # redis stubs leave aclose unknown
            except Exception as e:  # noqa: BLE001  # best-effort close of a possibly-broken connection
                verbose_logger.debug("Error closing cached pub/sub Redis client: %s", e)
        try:
            self.redis_client.close()
        except Exception as e:
            verbose_logger.debug("Error closing sync Redis client: %s", e)

    async def test_connection(self) -> dict:
        """
        Test the Redis connection by creating a new client and pinging it.

        This creates a fresh connection without using cached clients or connection pools
        to ensure the credentials are actually valid.

        Returns:
            dict: {"status": "success" | "failed", "message": str, "error": Optional[str]}
        """
        try:
            from .._redis import get_redis_async_client

            # Create a fresh Redis client with current settings
            redis_client: Final = get_redis_async_client(**self.redis_kwargs)

            # Test the connection
            ping_result: Final = await redis_client.ping()

            # Close the connection
            await redis_client.aclose()

            if ping_result:
                return {
                    "status": "success",
                    "message": "Redis connection test successful",
                }
            else:
                return {"status": "failed", "message": "Redis ping returned False"}
        except Exception as e:
            verbose_logger.error("Redis connection test failed: %s", e)
            return {
                "status": "failed",
                "message": f"Redis connection failed: {e}",
                "error": str(e),
            }

    @_redis_circuit_breaker_guard
    async def async_delete_cache(self, key: str):
        _redis_client: Final = self._async_commands()
        key = self.check_and_fix_namespace(key=key)
        # keys is str
        return await _redis_client.delete(key)

    def delete_cache(self, key):
        key = self.check_and_fix_namespace(key=key)
        self.redis_client.delete(key)

    async def _pipeline_increment_helper(
        self,
        pipe: pipeline,
        increment_list: list[RedisPipelineIncrementOperation],
    ) -> list[float] | None:
        """Helper function for pipeline increment operations"""
        # Iterate through each increment operation and add commands to pipeline
        for increment_op in increment_list:
            cache_key = self.check_and_fix_namespace(key=increment_op["key"])
            print_verbose(
                f"Increment ASYNC Redis Cache PIPELINE: key: {cache_key}\nValue {increment_op['increment_value']}\nttl={increment_op['ttl']}"
            )
            pipe.incrbyfloat(cache_key, increment_op["increment_value"])
            if increment_op["ttl"] is not None:
                _td = timedelta(seconds=increment_op["ttl"])
                pipe.expire(cache_key, _td)
        # Execute the pipeline and return results
        results: Final = await pipe.execute()
        # only return float values
        verbose_logger.debug("Increment ASYNC Redis Cache PIPELINE: results: %s", results)
        return [r for r in results if isinstance(r, float)]

    @_redis_circuit_breaker_guard
    async def async_increment_pipeline(
        self, increment_list: list[RedisPipelineIncrementOperation], **kwargs
    ) -> list[float] | None:
        """
        Use Redis Pipelines for bulk increment operations
        Args:
            increment_list: List of RedisPipelineIncrementOperation dicts containing:
                - key: str
                - increment_value: float
                - ttl_seconds: int
        """
        # don't waste a network request if there's nothing to increment
        if len(increment_list) == 0:
            return None

        from redis.asyncio import Redis

        _redis_client: Final[Redis] = self.init_async_client()
        start_time: Final = time.time()

        print_verbose("Increment Async Redis Cache Pipeline: increment list: %s", increment_list)

        try:
            async with _redis_client.pipeline(transaction=False) as pipe:
                results: Final = await self._pipeline_increment_helper(pipe, increment_list)

            ## LOGGING ##
            end_time = time.time()
            _duration = end_time - start_time
            asyncio.create_task(
                self.service_logger_obj.async_service_success_hook(
                    service=ServiceTypes.REDIS,
                    duration=_duration,
                    call_type="async_increment_pipeline",
                    caller=_get_call_stack_info(),
                    start_time=start_time,
                    end_time=end_time,
                    parent_otel_span=get_parent_otel_span_from_kwargs(kwargs),
                )
            )
            return results
        except Exception as e:
            ## LOGGING ##
            end_time = time.time()
            _duration = end_time - start_time
            asyncio.create_task(
                self.service_logger_obj.async_service_failure_hook(
                    service=ServiceTypes.REDIS,
                    duration=_duration,
                    error=e,
                    call_type="async_increment_pipeline",
                    caller=_get_call_stack_info(),
                    start_time=start_time,
                    end_time=end_time,
                    parent_otel_span=get_parent_otel_span_from_kwargs(kwargs),
                )
            )
            log_redis_failure(
                verbose_logger,
                logging.ERROR,
                "LiteLLM Redis Caching: async increment_pipeline() - Got exception from REDIS",
                e,
            )
            raise e

    @_redis_circuit_breaker_guard
    async def async_get_ttl(self, key: str) -> int | None:
        """
        Get the remaining TTL of a key in Redis

        Args:
            key (str): The key to get TTL for

        Returns:
            Optional[int]: The remaining TTL in seconds, or None if key doesn't exist

        Redis ref: https://redis.io/docs/latest/commands/ttl/
        """
        try:
            _redis_client: Final = self._async_commands()
            key = self.check_and_fix_namespace(key=key)
            ttl: Final = await _redis_client.ttl(key)
            if ttl <= -1:  # -1 means the key does not exist, -2 key does not exist
                return None
            return ttl
        except Exception as e:
            verbose_logger.debug("Redis TTL Error: %s", e)
            _record_swallowed_redis_failure(self._circuit_breaker, e)
            return None

    @_redis_circuit_breaker_guard
    async def async_refresh_ttl(self, key: str, ttl: int | None = None) -> bool:
        """EXPIRE an existing key without touching its value. False when the key is absent."""
        _used_ttl: Final = self.get_ttl(ttl=ttl)
        if _used_ttl is None:
            return False
        return await self._async_commands().expire(self.check_and_fix_namespace(key=key), _used_ttl)

    @_redis_circuit_breaker_guard
    async def async_rpush(
        self,
        key: str,
        values: Sequence[str | bytes | int | float],
        parent_otel_span: Span | None = None,
        **kwargs,
    ) -> int:
        """
        Append one or multiple values to a list stored at key

        Args:
            key: The Redis key of the list
            values: One or more values to append to the list
            parent_otel_span: Optional parent OpenTelemetry span

        Returns:
            int: The length of the list after the push operation
        """
        _redis_client: Final = self._async_commands()
        key = self.check_and_fix_namespace(key=key)
        start_time: Final = time.time()
        try:
            response: Final = await _redis_client.rpush(key, *values)
            ## LOGGING ##
            end_time = time.time()
            _duration = end_time - start_time
            asyncio.create_task(
                self.service_logger_obj.async_service_success_hook(
                    service=ServiceTypes.REDIS,
                    duration=_duration,
                    call_type="async_rpush",
                    caller=_get_call_stack_info(),
                )
            )
            return response
        except Exception as e:
            # NON blocking - notify users Redis is throwing an exception
            ## LOGGING ##
            end_time = time.time()
            _duration = end_time - start_time
            asyncio.create_task(
                self.service_logger_obj.async_service_failure_hook(
                    service=ServiceTypes.REDIS,
                    duration=_duration,
                    error=e,
                    call_type="async_rpush",
                    caller=_get_call_stack_info(),
                )
            )
            log_redis_failure(verbose_logger, logging.ERROR, "LiteLLM Redis Cache RPUSH: - Got exception from REDIS", e)
            raise e

    @_redis_circuit_breaker_guard
    async def async_rpush_and_trim(
        self,
        key: str,
        values: Sequence[str | bytes | int | float],
        max_len: int,
    ) -> int:
        """Append values and keep only the newest ``max_len`` entries in one MULTI/EXEC.

        Returns the list length right after the push, so callers can tell how many
        of the oldest entries the trim dropped.
        """
        _redis_client: Final = self._async_commands()
        namespaced_key: Final = self.check_and_fix_namespace(key=key)
        start_time: Final = time.time()
        try:
            async with _redis_client.pipeline(transaction=True) as pipe:
                pipe.rpush(namespaced_key, *values)
                pipe.ltrim(namespaced_key, -max_len, -1)
                results: Final = await pipe.execute()
            for r in results:
                if isinstance(r, Exception):
                    raise r
            asyncio.create_task(
                self.service_logger_obj.async_service_success_hook(
                    service=ServiceTypes.REDIS,
                    duration=time.time() - start_time,
                    call_type="async_rpush_and_trim",
                    caller=_get_call_stack_info(),
                )
            )
            return int(results[0])
        except Exception as e:
            asyncio.create_task(
                self.service_logger_obj.async_service_failure_hook(
                    service=ServiceTypes.REDIS,
                    duration=time.time() - start_time,
                    error=e,
                    call_type="async_rpush_and_trim",
                    caller=_get_call_stack_info(),
                )
            )
            log_redis_failure(
                verbose_logger, logging.ERROR, "LiteLLM Redis Cache RPUSH+LTRIM: - Got exception from REDIS", e
            )
            raise e

    @staticmethod
    def _rpush_outcome(raw: object) -> RedisPipelineCommandOutcome[int]:
        if isinstance(raw, BaseException):
            return RedisPipelineCommandOutcome(error=raw)
        try:
            return RedisPipelineCommandOutcome(value=RedisCache._decode_stream_int(raw, "RPUSH result"))
        except RedisStreamDecodeError as e:
            return RedisPipelineCommandOutcome(error=e)

    async def _pipeline_rpush_helper(
        self,
        pipe: pipeline,
        rpush_list: Sequence[RedisPipelineRpushOperation],
    ) -> tuple[RedisPipelineCommandOutcome[int], ...]:
        """Helper function for pipeline rpush operations; one outcome per command."""
        for rpush_op in rpush_list:
            key = self.check_and_fix_namespace(key=rpush_op["key"])
            pipe.rpush(key, *rpush_op["values"])
        raw_results: Final = await pipe.execute(raise_on_error=False)
        validated: Final = self._validate_stream_sequence(raw_results, "RPUSH pipeline")
        if len(validated) != len(rpush_list):
            raise RedisStreamDecodeError(
                f"RPUSH pipeline returned {len(validated)} results for {len(rpush_list)} commands"
            )
        return tuple(self._rpush_outcome(result) for result in validated)

    @_redis_circuit_breaker_guard
    async def async_rpush_pipeline(
        self,
        rpush_list: Sequence[RedisPipelineRpushOperation],
    ) -> tuple[RedisPipelineCommandOutcome[int], ...]:
        """Use Redis pipelines for bulk RPUSH operations, reporting one outcome per command."""
        if len(rpush_list) == 0:
            return ()

        _redis_client: Final = self._async_commands()
        start_time: Final = time.time()

        try:
            async with _redis_client.pipeline(transaction=False) as pipe:
                results: Final = await self._pipeline_rpush_helper(pipe, rpush_list)

            ## LOGGING ##
            end_time = time.time()
            _duration = end_time - start_time
            asyncio.create_task(
                self.service_logger_obj.async_service_success_hook(
                    service=ServiceTypes.REDIS,
                    duration=_duration,
                    call_type="async_rpush_pipeline",
                    caller=_get_call_stack_info(),
                )
            )
            return results
        except Exception as e:
            ## LOGGING ##
            end_time = time.time()
            _duration = end_time - start_time
            asyncio.create_task(
                self.service_logger_obj.async_service_failure_hook(
                    service=ServiceTypes.REDIS,
                    duration=_duration,
                    error=e,
                    call_type="async_rpush_pipeline",
                    caller=_get_call_stack_info(),
                )
            )
            log_redis_failure(
                verbose_logger,
                logging.ERROR,
                "LiteLLM Redis Caching: async_rpush_pipeline() - Got exception from REDIS",
                e,
            )
            raise e

    async def handle_lpop_count_for_older_redis_versions(self, pipe: pipeline, key: str, count: int) -> list[bytes]:
        result: Final[list[bytes]] = []
        for _ in range(count):
            pipe.lpop(key)
            results = await pipe.execute()

            # Filter out None values and decode bytes
            for r in results:
                if r is not None:
                    result.append(r)

        return result

    @_redis_circuit_breaker_guard
    async def async_lpop(
        self,
        key: str,
        count: int | None = None,
        parent_otel_span: Span | None = None,
        **kwargs,
    ) -> Any | list[Any]:
        _redis_client: Final = self._async_commands()
        key = self.check_and_fix_namespace(key=key)
        start_time: Final = time.time()
        print_verbose(f"LPOP from Redis list: key: {key}, count: {count}")
        try:
            major_version: Final = self._parse_redis_major_version()

            if count is not None and major_version < 7:
                # For Redis < 7.0, use pipeline to execute multiple LPOP commands
                async with _redis_client.pipeline(transaction=False) as pipe:
                    result = await self.handle_lpop_count_for_older_redis_versions(pipe, key, count)
            else:
                # For Redis >= 7.0 or when count is None, use native LPOP with count
                result = await _redis_client.lpop(key, count)

            ## LOGGING ##
            end_time = time.time()
            _duration = end_time - start_time
            asyncio.create_task(
                self.service_logger_obj.async_service_success_hook(
                    service=ServiceTypes.REDIS,
                    duration=_duration,
                    call_type="async_lpop",
                    caller=_get_call_stack_info(),
                )
            )

            # Handle result parsing if needed
            if isinstance(result, bytes):
                try:
                    return result.decode("utf-8")
                except Exception:
                    return result
            elif isinstance(result, list) and all(isinstance(item, bytes) for item in result):
                try:
                    return [item.decode("utf-8") for item in result]
                except Exception:
                    return result
            return result
        except Exception as e:
            # NON blocking - notify users Redis is throwing an exception
            ## LOGGING ##
            end_time = time.time()
            _duration = end_time - start_time
            asyncio.create_task(
                self.service_logger_obj.async_service_failure_hook(
                    service=ServiceTypes.REDIS,
                    duration=_duration,
                    error=e,
                    call_type="async_lpop",
                    caller=_get_call_stack_info(),
                )
            )
            log_redis_failure(verbose_logger, logging.ERROR, "LiteLLM Redis Cache LPOP: - Got exception from REDIS", e)
            raise e

    @staticmethod
    def _decode_lpop_value(raw: object) -> list[str] | None:
        if raw is None:
            return None
        if isinstance(raw, (bytes, str)):
            items: tuple[object, ...] = (raw,)
        elif isinstance(raw, list):
            items = tuple(raw)
        else:
            raise RedisStreamDecodeError(f"LPOP result must be a list, got {type(raw).__name__}")
        decoded: list[str] = []  # mutable-ok: preserves the pop order returned by Redis
        for item in items:
            if item is None:
                continue
            if isinstance(item, bytes):
                try:
                    decoded.append(item.decode("utf-8"))
                except UnicodeDecodeError as e:
                    raise RedisStreamDecodeError("LPOP result is not valid UTF-8") from e
            elif isinstance(item, str):
                decoded.append(item)
            else:
                raise RedisStreamDecodeError(f"LPOP item must be text, got {type(item).__name__}")
        return decoded or None

    @classmethod
    def _lpop_outcome(cls, raw: object) -> RedisPipelineCommandOutcome[list[str] | None]:
        if isinstance(raw, BaseException):
            return RedisPipelineCommandOutcome(error=raw)
        try:
            return RedisPipelineCommandOutcome(value=cls._decode_lpop_value(raw))
        except RedisStreamDecodeError as e:
            return RedisPipelineCommandOutcome(error=e)

    async def _pipeline_lpop_helper(
        self,
        pipe: pipeline,
        lpop_list: list[RedisPipelineLpopOperation],
    ) -> tuple[RedisPipelineCommandOutcome[list[str] | None], ...]:
        """Helper for pipeline lpop operations; one outcome per key."""
        major_version: Final = self._parse_redis_major_version()

        if major_version >= 7:
            for lpop_op in lpop_list:
                key = self.check_and_fix_namespace(key=lpop_op["key"])
                pipe.lpop(key, lpop_op["count"])
            raw_results: Final = await pipe.execute(raise_on_error=False)
            validated: Final = self._validate_stream_sequence(raw_results, "LPOP pipeline")
            if len(validated) != len(lpop_list):
                raise RedisStreamDecodeError(
                    f"LPOP pipeline returned {len(validated)} results for {len(lpop_list)} commands"
                )
            return tuple(self._lpop_outcome(result) for result in validated)

        counts: Final[list[int]] = []
        for lpop_op in lpop_list:
            key = self.check_and_fix_namespace(key=lpop_op["key"])
            count = lpop_op["count"] or 1
            counts.append(count)
            for _ in range(count):
                pipe.lpop(key)
        flat_raw: Final = await pipe.execute(raise_on_error=False)
        flat_results: Final = self._validate_stream_sequence(flat_raw, "LPOP pipeline")
        expected_count: Final = sum(counts)
        if len(flat_results) != expected_count:
            raise RedisStreamDecodeError(
                f"LPOP pipeline returned {len(flat_results)} results for {expected_count} commands"
            )
        outcomes: list[RedisPipelineCommandOutcome[list[str] | None]] = []  # mutable-ok: built per key slice
        offset = 0
        for count in counts:
            slice_results: Final = flat_results[offset : offset + count]
            offset += count
            error: Final = next((item for item in slice_results if isinstance(item, BaseException)), None)
            if error is not None:
                outcomes.append(RedisPipelineCommandOutcome(error=error))
                continue
            key_items: Final = tuple(item for item in slice_results if item is not None)
            outcomes.append(self._lpop_outcome(list(key_items) if key_items else None))
        return tuple(outcomes)

    @_redis_circuit_breaker_guard
    async def async_lpop_pipeline(
        self,
        lpop_list: list[RedisPipelineLpopOperation],
    ) -> tuple[RedisPipelineCommandOutcome[list[str] | None], ...]:
        """Use Redis pipelines for bulk LPOP operations, reporting one outcome per key."""
        if len(lpop_list) == 0:
            return ()

        _redis_client: Final = self._async_commands()
        start_time: Final = time.time()

        try:
            async with _redis_client.pipeline(transaction=False) as pipe:
                results: Final = await self._pipeline_lpop_helper(pipe, lpop_list)

            ## LOGGING ##
            end_time = time.time()
            _duration = end_time - start_time
            asyncio.create_task(
                self.service_logger_obj.async_service_success_hook(
                    service=ServiceTypes.REDIS,
                    duration=_duration,
                    call_type="async_lpop_pipeline",
                    caller=_get_call_stack_info(),
                )
            )
            return results
        except Exception as e:
            ## LOGGING ##
            end_time = time.time()
            _duration = end_time - start_time
            asyncio.create_task(
                self.service_logger_obj.async_service_failure_hook(
                    service=ServiceTypes.REDIS,
                    duration=_duration,
                    error=e,
                    call_type="async_lpop_pipeline",
                    caller=_get_call_stack_info(),
                )
            )
            log_redis_failure(
                verbose_logger,
                logging.ERROR,
                "LiteLLM Redis Caching: async_lpop_pipeline() - Got exception from REDIS",
                e,
            )
            raise e

    @staticmethod
    def _validate_stream_sequence(value: object, context: str) -> tuple[object, ...]:
        if value is None:
            return ()
        try:
            validated: Final = _REDIS_OBJECT_SEQUENCE.validate_python(value)
        except ValidationError as e:
            raise RedisStreamDecodeError(f"{context}: expected a sequence, got {type(value).__name__}") from e
        return validated

    @staticmethod
    def _validate_stream_mapping(value: object, context: str) -> Mapping[object, object]:
        try:
            validated: Final = _REDIS_OBJECT_MAPPING.validate_python(value)
        except ValidationError as e:
            raise RedisStreamDecodeError(f"{context}: expected a mapping, got {type(value).__name__}") from e
        return MappingProxyType(validated)

    @staticmethod
    def _mapping_lookup(
        mapping: Mapping[object, object],
        field_name: str,
        context: str,
    ) -> tuple[bool, object]:
        field_bytes: Final = field_name.encode()
        matches: Final = tuple(value for key, value in mapping.items() if key == field_name or key == field_bytes)
        if len(matches) > 1:
            raise RedisStreamDecodeError(f"{context}: duplicate {field_name} fields")
        if len(matches) == 0:
            return False, None
        return True, matches[0]

    @staticmethod
    def _decode_stream_id(raw_id: object, context: str) -> str:
        if isinstance(raw_id, bytes):
            try:
                return raw_id.decode("utf-8")
            except UnicodeDecodeError as e:
                raise RedisStreamDecodeError(f"{context}: stream id is not valid UTF-8") from e
        if isinstance(raw_id, str):
            return raw_id
        raise RedisStreamDecodeError(f"{context}: expected a stream id, got {type(raw_id).__name__}")

    @staticmethod
    def _decode_stream_int(value: object, context: str) -> int:
        if isinstance(value, bool):
            raise RedisStreamDecodeError(f"{context}: expected an integer, got bool")
        if isinstance(value, int):
            return value
        if isinstance(value, bytes):
            try:
                return int(value.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as e:
                raise RedisStreamDecodeError(f"{context}: expected an integer, got bytes") from e
        if isinstance(value, str):
            try:
                return int(value)
            except ValueError as e:
                raise RedisStreamDecodeError(f"{context}: expected an integer, got string") from e
        raise RedisStreamDecodeError(f"{context}: expected an integer, got {type(value).__name__}")

    @staticmethod
    def _decode_stream_payload(entry_id: str, fields: Mapping[object, object]) -> str:
        found: Final
        raw_payload: object
        found, raw_payload = RedisCache._mapping_lookup(fields, "payload", f"stream entry {entry_id}")
        if not found:
            raise RedisStreamDecodeError(f"stream entry {entry_id} is missing its payload field")
        if isinstance(raw_payload, bytes):
            try:
                return raw_payload.decode("utf-8")
            except UnicodeDecodeError as e:
                raise RedisStreamDecodeError(f"stream entry {entry_id} payload is not valid UTF-8") from e
        if isinstance(raw_payload, str):
            return raw_payload
        raise RedisStreamDecodeError(f"stream entry {entry_id} payload must be text, got {type(raw_payload).__name__}")

    @staticmethod
    def _decode_stream_message(message: object) -> _DecodedStreamMessage:
        parts: Final = RedisCache._validate_stream_sequence(message, "stream message")
        if len(parts) < 2:
            raise RedisStreamDecodeError(f"malformed stream message with {len(parts)} fields")
        raw_id: Final = parts[0]
        raw_fields: Final = parts[1]
        if raw_fields is None:
            if raw_id is None:
                return _DecodedStreamMessage(unidentifiable_deleted=True)
            return _DecodedStreamMessage(deleted_entry_id=RedisCache._decode_stream_id(raw_id, "deleted stream entry"))
        try:
            fields: Final = RedisCache._validate_stream_mapping(raw_fields, "stream message fields")
        except RedisStreamDecodeError as mapping_error:
            try:
                raw_sequence: Final = RedisCache._validate_stream_sequence(raw_fields, "stream message fields")
            except RedisStreamDecodeError:
                raise mapping_error
            if len(raw_sequence) == 0:
                if raw_id is None:
                    return _DecodedStreamMessage(unidentifiable_deleted=True)
                return _DecodedStreamMessage(
                    deleted_entry_id=RedisCache._decode_stream_id(raw_id, "deleted stream entry")
                )
            raise mapping_error
        if len(fields) == 0:
            if raw_id is None:
                return _DecodedStreamMessage(unidentifiable_deleted=True)
            return _DecodedStreamMessage(deleted_entry_id=RedisCache._decode_stream_id(raw_id, "deleted stream entry"))
        entry_id: Final = RedisCache._decode_stream_id(raw_id, "stream message")
        payload: Final = RedisCache._decode_stream_payload(entry_id, fields)
        return _DecodedStreamMessage(entry=RedisStreamEntry(entry_id=entry_id, payload=payload))

    @staticmethod
    def _malformed_stream_message_id(message: object, context: str) -> str | None:
        try:
            parts: Final = RedisCache._validate_stream_sequence(message, context)
        except RedisStreamDecodeError:
            return None
        if len(parts) == 0:
            return None
        raw_id: Final = parts[0]
        if isinstance(raw_id, bytes):
            try:
                return raw_id.decode("utf-8")
            except UnicodeDecodeError:
                return raw_id.decode("utf-8", errors="replace")
        if isinstance(raw_id, str):
            return raw_id
        return None

    @staticmethod
    def _decode_stream_messages(messages: object, context: str) -> RedisStreamReadResult:
        raw_messages: Final = RedisCache._validate_stream_sequence(messages, context)
        decoded_messages: list[_DecodedStreamMessage] = []  # mutable-ok: accumulates while decoding each entry
        malformed_ids: list[str] = []  # mutable-ok: accumulates ids that must be quarantined
        for message in raw_messages:
            try:
                decoded_messages.append(RedisCache._decode_stream_message(message))
            except RedisStreamDecodeError as e:
                malformed_id: Final = RedisCache._malformed_stream_message_id(message, context)
                verbose_logger.error(
                    "LiteLLM Redis Cache: malformed %s stream entry %s will be quarantined: %s",
                    context,
                    malformed_id if malformed_id is not None else "<unidentifiable>",
                    e,
                )
                if malformed_id is not None and malformed_id not in malformed_ids:
                    malformed_ids.append(malformed_id)
        entries: Final = tuple(
            decoded_message.entry for decoded_message in decoded_messages if decoded_message.entry is not None
        )
        deleted: Final = tuple(
            dict.fromkeys(
                decoded_message.deleted_entry_id
                for decoded_message in decoded_messages
                if decoded_message.deleted_entry_id is not None
            )
        )
        unidentifiable: Final = sum(1 for decoded_message in decoded_messages if decoded_message.unidentifiable_deleted)
        if unidentifiable:
            verbose_logger.warning(
                "LiteLLM Redis Cache: ignored %d deleted %s entries that carried no entry id",
                unidentifiable,
                context,
            )
        return RedisStreamReadResult(
            entries=entries,
            deleted_entry_ids=deleted,
            malformed_entry_ids=tuple(malformed_ids),
        )

    @staticmethod
    def _decode_xreadgroup_stream_result(stream_result: object) -> RedisStreamReadResult:
        parts: Final = RedisCache._validate_stream_sequence(stream_result, "XREADGROUP stream result")
        if len(parts) < 2:
            raise RedisStreamDecodeError("XREADGROUP stream result must contain a key and entries")
        return RedisCache._decode_stream_messages(parts[1], "XREADGROUP")

    @staticmethod
    def _decode_xreadgroup_response(response: object) -> RedisStreamReadResult:
        raw_results: Final = RedisCache._validate_stream_sequence(response, "XREADGROUP")
        outcomes: Final = tuple(
            RedisCache._decode_xreadgroup_stream_result(stream_result) for stream_result in raw_results
        )
        entries: Final = tuple(itertools.chain.from_iterable(outcome.entries for outcome in outcomes))
        deleted: Final = tuple(
            dict.fromkeys(itertools.chain.from_iterable(outcome.deleted_entry_ids for outcome in outcomes))
        )
        malformed: Final = tuple(
            dict.fromkeys(itertools.chain.from_iterable(outcome.malformed_entry_ids for outcome in outcomes))
        )
        return RedisStreamReadResult(entries=entries, deleted_entry_ids=deleted, malformed_entry_ids=malformed)

    @staticmethod
    def _decode_xautoclaim_response(response: object) -> RedisStreamReadResult:
        parts: Final = RedisCache._validate_stream_sequence(response, "XAUTOCLAIM")
        if len(parts) < 2:
            raise RedisStreamDecodeError("XAUTOCLAIM response must contain a next id and entries")
        next_cursor: Final = RedisCache._decode_stream_id(parts[0], "XAUTOCLAIM next id")
        decoded: Final = RedisCache._decode_stream_messages(parts[1], "XAUTOCLAIM")
        raw_deleted: Final = parts[2] if len(parts) >= 3 else None
        deleted_from_server: Final = tuple(
            RedisCache._decode_stream_id(raw_id, "XAUTOCLAIM deleted entry")
            for raw_id in RedisCache._validate_stream_sequence(raw_deleted, "XAUTOCLAIM deleted entries")
        )
        deleted: Final = tuple(dict.fromkeys((*decoded.deleted_entry_ids, *deleted_from_server)))
        return RedisStreamReadResult(
            entries=decoded.entries,
            deleted_entry_ids=deleted,
            malformed_entry_ids=decoded.malformed_entry_ids,
            next_claim_cursor=next_cursor,
        )

    @staticmethod
    def _decode_xclaim_response(response: object) -> RedisStreamReadResult:
        return RedisCache._decode_stream_messages(response, "XCLAIM")

    @staticmethod
    def _decode_xpending_range_ids(pending: object) -> tuple[str, ...]:
        raw_items: Final = RedisCache._validate_stream_sequence(pending, "XPENDING")
        decoded: Final = tuple(RedisCache._decode_xpending_range_item(item) for item in raw_items)
        return tuple(dict.fromkeys(decoded))

    @staticmethod
    def _decode_xpending_range_item(item: object) -> str:
        mapping: Final = RedisCache._validate_stream_mapping(item, "XPENDING entry")
        found: Final
        raw_id: object
        found, raw_id = RedisCache._mapping_lookup(mapping, "message_id", "XPENDING entry")
        if not found or raw_id is None:
            raise RedisStreamDecodeError("XPENDING entry is missing message_id")
        return RedisCache._decode_stream_id(raw_id, "XPENDING entry")

    @staticmethod
    def _decode_committed_members(members: object) -> frozenset[str]:
        raw_members: Final = RedisCache._validate_stream_sequence(members, "stream committed markers")
        return frozenset(RedisCache._decode_stream_id(member, "stream committed marker") for member in raw_members)

    @staticmethod
    def _decode_xpending_count(raw: object) -> int:
        try:
            mapping: Final = RedisCache._validate_stream_mapping(raw, "XPENDING summary")
        except RedisStreamDecodeError:
            sequence: Final = RedisCache._validate_stream_sequence(raw, "XPENDING summary")
            if len(sequence) < 1:
                raise RedisStreamDecodeError("XPENDING summary is empty")
            return RedisCache._decode_stream_int(sequence[0], "XPENDING pending count")
        found: Final
        raw_pending: object
        found, raw_pending = RedisCache._mapping_lookup(mapping, "pending", "XPENDING summary")
        if not found:
            raise RedisStreamDecodeError("XPENDING summary is missing pending count")
        return RedisCache._decode_stream_int(raw_pending, "XPENDING pending count")

    @staticmethod
    def _decode_stream_group_name(mapping: Mapping[object, object], context: str) -> str:
        found: Final
        raw_name: object
        found, raw_name = RedisCache._mapping_lookup(mapping, "name", context)
        if not found:
            raise RedisStreamDecodeError(f"{context}: group entry is missing name")
        return RedisCache._decode_stream_id(raw_name, context)

    @staticmethod
    def _decode_stream_group_backlog(
        groups_raw: object,
        group: str | None,
        fallback_length: int,
        key: str,
    ) -> int:
        if group is None:
            return fallback_length
        raw_groups: Final = RedisCache._validate_stream_sequence(groups_raw, f"XINFO GROUPS {key}")
        group_mappings: Final = tuple(
            RedisCache._validate_stream_mapping(raw_group, f"XINFO GROUPS {key} entry") for raw_group in raw_groups
        )
        matching: Final = tuple(
            mapping
            for mapping in group_mappings
            if RedisCache._decode_stream_group_name(mapping, f"XINFO GROUPS {key} entry") == group
        )
        if not matching:
            return fallback_length
        matching_group: Final = matching[0]
        found_pending: Final
        raw_pending: object
        found_pending, raw_pending = RedisCache._mapping_lookup(matching_group, "pending", f"XINFO GROUPS {key} entry")
        if not found_pending:
            raise RedisStreamDecodeError(f"XINFO GROUPS {key} entry is missing pending count")
        pending: Final = RedisCache._decode_stream_int(raw_pending, f"XINFO GROUPS {key} pending count")
        found_lag: Final
        raw_lag: object
        found_lag, raw_lag = RedisCache._mapping_lookup(matching_group, "lag", f"XINFO GROUPS {key} entry")
        if not found_lag or raw_lag is None:
            return pending
        lag: Final = RedisCache._decode_stream_int(raw_lag, f"XINFO GROUPS {key} lag")
        if lag < 0:
            return fallback_length
        return pending + lag

    @staticmethod
    def _decode_stream_backlog_best_effort(
        groups_raw: object,
        length_raw: object,
        group: str | None,
        key: str,
    ) -> int | None:
        try:
            fallback_length: Final = RedisCache._decode_stream_int(length_raw, f"XLEN {key}")
        except RedisStreamDecodeError as e:
            verbose_logger.warning(
                "LiteLLM Redis Cache: could not decode XLEN for %s; backlog gauge unknown: %s", key, e
            )
            return None
        try:
            return RedisCache._decode_stream_group_backlog(groups_raw, group, fallback_length, key)
        except RedisStreamDecodeError as e:
            verbose_logger.warning(
                "LiteLLM Redis Cache: could not decode XINFO GROUPS for %s; using XLEN %d: %s",
                key,
                fallback_length,
                e,
            )
            return fallback_length

    @staticmethod
    def _first_pipeline_command_error(
        raw_results: object,
        context: str,
        *,
        expected_count: int | None = None,
    ) -> BaseException | None:
        validated: Final = RedisCache._validate_stream_sequence(raw_results, context)
        if expected_count is not None and len(validated) != expected_count:
            raise RedisStreamDecodeError(f"{context} returned {len(validated)} results for {expected_count} commands")
        return next((result for result in validated if isinstance(result, BaseException)), None)

    async def _read_stream_backlogs_best_effort(
        self,
        redis_client: _AsyncRedisCommands,
        keys: tuple[str, ...],
        group: str | None,
    ) -> tuple[int | None, ...]:
        count: Final = len(keys)
        try:
            async with redis_client.pipeline(transaction=False) as pipe:
                if group is not None:
                    for key in keys:
                        pipe.xinfo_groups(key)
                for key in keys:
                    pipe.xlen(key)
                raw_results: Final = await pipe.execute(raise_on_error=False)
            validated: Final = self._validate_stream_sequence(raw_results, "stream backlog pipeline")
        except Exception as e:  # noqa: BLE001  # gauge reporting is best-effort after the writes succeeded
            if _is_redis_health_failure(e):
                _record_swallowed_redis_failure(self._circuit_breaker, e)
            log_redis_failure(verbose_logger, logging.WARNING, "LiteLLM Redis Cache stream backlog read failed", e)
            return (None,) * count
        expected: Final = count * (2 if group is not None else 1)
        if len(validated) != expected:
            verbose_logger.warning(
                "LiteLLM Redis Cache: stream backlog pipeline returned %d results for %d keys; backlog gauge unknown",
                len(validated),
                count,
            )
            return (None,) * count
        if group is None:
            return tuple(
                self._decode_stream_backlog_best_effort(None, validated[index], None, keys[index])
                for index in range(count)
            )
        return tuple(
            self._decode_stream_backlog_best_effort(validated[index], validated[count + index], group, keys[index])
            for index in range(count)
        )

    @_redis_circuit_breaker_guard
    async def async_get_stream_drain_metadata(
        self,
        keys: Sequence[str],
        group: str,
    ) -> tuple[RedisStreamDrainMetadata | BaseException, ...]:
        if len(keys) == 0:
            return ()
        _redis_client: Final = self._async_commands()
        namespaced_keys: Final = tuple(self.check_and_fix_namespace(key=key) for key in keys)
        try:
            async with _redis_client.pipeline(transaction=False) as pipe:
                for key in keys:
                    pipe.smembers(self.check_and_fix_namespace(key=f"{key}:committed"))
                    pipe.xpending(self.check_and_fix_namespace(key=key), group)
                raw_results: Final = await pipe.execute(raise_on_error=False)
        except Exception as e:  # noqa: BLE001  # log and re-raise like the existing cache methods
            log_redis_failure(verbose_logger, logging.ERROR, "LiteLLM Redis Cache drain metadata pipeline failed", e)
            raise
        validated: Final = self._validate_stream_sequence(raw_results, "stream drain metadata pipeline")
        if len(validated) != len(namespaced_keys) * 2:
            raise RedisStreamDecodeError(
                f"stream drain metadata pipeline returned {len(validated)} results for {len(namespaced_keys)} keys"
            )

        def _outcome(committed_raw: object, pending_raw: object) -> RedisStreamDrainMetadata | BaseException:
            if isinstance(committed_raw, BaseException):
                return committed_raw
            if isinstance(pending_raw, BaseException):
                return pending_raw
            try:
                return RedisStreamDrainMetadata(
                    committed_entry_ids=self._decode_committed_members(committed_raw),
                    pending_count=self._decode_xpending_count(pending_raw),
                )
            except RedisStreamDecodeError as e:
                return e

        return tuple(_outcome(validated[2 * index], validated[2 * index + 1]) for index in range(len(namespaced_keys)))

    @_redis_circuit_breaker_guard
    async def async_xreadgroup_pipeline(
        self,
        requests: Sequence[RedisStreamReadRequest],
    ) -> tuple[RedisStreamReadResult | BaseException, ...]:
        if len(requests) == 0:
            return ()
        _redis_client: Final = self._async_commands()
        try:
            async with _redis_client.pipeline(transaction=False) as pipe:
                for request in requests:
                    pipe.xreadgroup(
                        request.group,
                        request.consumer,
                        {self.check_and_fix_namespace(key=request.key): request.start_id},
                        count=request.count,
                    )
                raw_results: Final = await pipe.execute(raise_on_error=False)
        except Exception as e:  # noqa: BLE001  # log and re-raise like the existing cache methods
            log_redis_failure(verbose_logger, logging.ERROR, "LiteLLM Redis Cache XREADGROUP pipeline failed", e)
            raise
        validated: Final = self._validate_stream_sequence(raw_results, "XREADGROUP pipeline")
        if len(validated) != len(requests):
            raise RedisStreamDecodeError(
                f"XREADGROUP pipeline returned {len(validated)} results for {len(requests)} requests"
            )

        def _outcome(raw: object) -> RedisStreamReadResult | BaseException:
            if isinstance(raw, BaseException):
                return raw
            try:
                return self._decode_xreadgroup_response(raw)
            except RedisStreamDecodeError as e:
                return e

        return tuple(_outcome(raw) for raw in validated)

    @_redis_circuit_breaker_guard
    async def async_xautoclaim_pipeline(
        self,
        requests: Sequence[RedisStreamClaimRequest],
    ) -> tuple[RedisStreamReadResult | BaseException, ...]:
        if len(requests) == 0:
            return ()
        _redis_client: Final = self._async_commands()
        try:
            async with _redis_client.pipeline(transaction=False) as pipe:
                for request in requests:
                    pipe.xautoclaim(
                        self.check_and_fix_namespace(key=request.key),
                        request.group,
                        request.consumer,
                        min_idle_time=request.min_idle_ms,
                        start_id=request.start_id,
                        count=request.count,
                    )
                raw_results: Final = await pipe.execute(raise_on_error=False)
        except Exception as e:  # noqa: BLE001  # log and re-raise like the existing cache methods
            log_redis_failure(verbose_logger, logging.ERROR, "LiteLLM Redis Cache XAUTOCLAIM pipeline failed", e)
            raise
        validated: Final = self._validate_stream_sequence(raw_results, "XAUTOCLAIM pipeline")
        if len(validated) != len(requests):
            raise RedisStreamDecodeError(
                f"XAUTOCLAIM pipeline returned {len(validated)} results for {len(requests)} requests"
            )

        def _outcome(raw: object) -> RedisStreamReadResult | BaseException:
            if isinstance(raw, BaseException):
                return raw
            try:
                return self._decode_xautoclaim_response(raw)
            except RedisStreamDecodeError as e:
                return e

        return tuple(_outcome(raw) for raw in validated)

    @staticmethod
    def _xadd_write_outcome(raw: object) -> RedisPipelineCommandOutcome[int]:
        if isinstance(raw, BaseException):
            return RedisPipelineCommandOutcome(error=raw)
        try:
            _ = RedisCache._decode_stream_id(raw, "XADD result")
        except RedisStreamDecodeError as e:
            return RedisPipelineCommandOutcome(error=e)
        return RedisPipelineCommandOutcome(value=None)

    @_redis_circuit_breaker_guard
    async def async_xadd_pipeline(
        self,
        xadd_list: Sequence[RedisStreamAddOperation],
        group: str | None = None,
    ) -> tuple[RedisPipelineCommandOutcome[int], ...]:
        """Append stream entries and report one outcome per command, with backlog when known.

        Streams are bounded by XACK+XDEL once entries are processed, not by a server-side
        trim, so a pending entry can never be trimmed away before it is acknowledged.
        Gauge reads happen after the writes and are best-effort: a write that reached Redis
        must not be retried as duplicates because the follow-up backlog read misbehaved.
        An unknown backlog is None rather than a synthetic zero.
        """
        if len(xadd_list) == 0:
            return ()

        _redis_client: Final = self._async_commands()
        start_time: Final = time.time()
        try:
            keys: Final = tuple(self.check_and_fix_namespace(key=xadd_op["key"]) for xadd_op in xadd_list)
            async with _redis_client.pipeline(transaction=False) as pipe:
                for xadd_op, key in zip(xadd_list, keys):
                    pipe.xadd(key, xadd_op["fields"])
                raw_results: Final = await pipe.execute(raise_on_error=False)
            validated: Final = self._validate_stream_sequence(raw_results, "XADD pipeline")
            if len(validated) != len(xadd_list):
                raise RedisStreamDecodeError(
                    f"XADD pipeline returned {len(validated)} results for {len(xadd_list)} commands"
                )
        except Exception as e:  # noqa: BLE001  # log and re-raise like the existing cache methods
            asyncio.create_task(
                self.service_logger_obj.async_service_failure_hook(
                    service=ServiceTypes.REDIS,
                    duration=time.time() - start_time,
                    error=e,
                    call_type="async_xadd_pipeline",
                    caller=_get_call_stack_info(),
                )
            )
            log_redis_failure(verbose_logger, logging.ERROR, "LiteLLM Redis Cache XADD pipeline failed", e)
            raise
        write_outcomes: Final = tuple(self._xadd_write_outcome(result) for result in validated)
        successful_indices: Final = tuple(index for index, outcome in enumerate(write_outcomes) if outcome.succeeded)
        backlogs: Final = (
            await self._read_stream_backlogs_best_effort(
                _redis_client,
                tuple(keys[index] for index in successful_indices),
                group,
            )
            if successful_indices
            else ()
        )
        backlogs_by_index: Final = MappingProxyType(dict(zip(successful_indices, backlogs)))
        asyncio.create_task(
            self.service_logger_obj.async_service_success_hook(
                service=ServiceTypes.REDIS,
                duration=time.time() - start_time,
                call_type="async_xadd_pipeline",
                caller=_get_call_stack_info(),
            )
        )
        return tuple(
            RedisPipelineCommandOutcome(error=outcome.error)
            if not outcome.succeeded
            else RedisPipelineCommandOutcome(value=backlogs_by_index.get(index))
            for index, outcome in enumerate(write_outcomes)
        )

    @_redis_circuit_breaker_guard
    async def async_ensure_stream_consumer_group(self, key: str, group: str) -> bool:
        from redis.exceptions import ResponseError

        _redis_client: Final = self._async_commands()
        namespaced_key: Final = self.check_and_fix_namespace(key=key)
        try:
            await _redis_client.xgroup_create(namespaced_key, group, id="0", mkstream=True)
            return True  # noqa: TRY300  # success return kept alongside the logging block
        except ResponseError as e:
            if "BUSYGROUP" in str(e):
                return True
            log_redis_failure(verbose_logger, logging.ERROR, "LiteLLM Redis Cache XGROUP CREATE failed", e)
            raise
        except Exception as e:  # noqa: BLE001  # log and re-raise like the existing cache methods
            log_redis_failure(verbose_logger, logging.ERROR, "LiteLLM Redis Cache XGROUP CREATE failed", e)
            raise

    @_redis_circuit_breaker_guard
    async def async_xreadgroup(
        self,
        key: str,
        group: str,
        consumer: str,
        count: int,
        start_id: str = ">",
    ) -> RedisStreamReadResult:
        _redis_client: Final = self._async_commands()
        namespaced_key: Final = self.check_and_fix_namespace(key=key)
        try:
            response: Final = await _redis_client.xreadgroup(
                group,
                consumer,
                {namespaced_key: start_id},
                count=count,
            )
            return self._decode_xreadgroup_response(response)
        except Exception as e:  # noqa: BLE001  # log and re-raise like the existing cache methods
            log_redis_failure(verbose_logger, logging.ERROR, "LiteLLM Redis Cache XREADGROUP failed", e)
            raise

    @_redis_circuit_breaker_guard
    async def async_xack(self, key: str, group: str, entry_ids: Sequence[str]) -> int:
        if len(entry_ids) == 0:
            return 0
        _redis_client: Final = self._async_commands()
        namespaced_key: Final = self.check_and_fix_namespace(key=key)
        try:
            async with _redis_client.pipeline(transaction=False) as pipe:
                pipe.xack(namespaced_key, group, *entry_ids)
                pipe.xdel(namespaced_key, *entry_ids)
                raw_results: Final = await pipe.execute()
            validated: Final = self._validate_stream_sequence(raw_results, "XACK pipeline")
            if len(validated) < 1:
                raise RedisStreamDecodeError("XACK pipeline returned no results")
            error_or_count: Final = validated[0]
            if isinstance(error_or_count, BaseException):
                raise error_or_count
            return self._decode_stream_int(error_or_count or 0, "XACK acknowledged count")
        except Exception as e:  # noqa: BLE001  # log and re-raise like the existing cache methods
            log_redis_failure(verbose_logger, logging.ERROR, "LiteLLM Redis Cache XACK failed", e)
            raise

    @_redis_circuit_breaker_guard
    async def async_mark_stream_entries_committed(
        self,
        key: str,
        entry_ids: Sequence[str],
        ttl_seconds: int,
    ) -> None:
        if len(entry_ids) == 0:
            return
        _redis_client: Final = self._async_commands()
        committed_key: Final = self.check_and_fix_namespace(key=f"{key}:committed")
        try:
            async with _redis_client.pipeline(transaction=False) as pipe:
                pipe.sadd(committed_key, *entry_ids)
                pipe.expire(committed_key, ttl_seconds)
                raw_results: Final = await pipe.execute()
            validated: Final = self._validate_stream_sequence(raw_results, "stream committed marker pipeline")
            error_result: Final = next(
                (result for result in validated if isinstance(result, BaseException)),
                None,
            )
            if error_result is not None:
                raise error_result
        except Exception as e:  # noqa: BLE001  # log and re-raise like the existing cache methods
            log_redis_failure(
                verbose_logger,
                logging.ERROR,
                "LiteLLM Redis Cache SADD committed stream entries failed",
                e,
            )
            raise

    @_redis_circuit_breaker_guard
    async def async_clear_stream_committed_entries(
        self,
        key: str,
        entry_ids: Sequence[str],
    ) -> None:
        if len(entry_ids) == 0:
            return
        _redis_client: Final = self._async_commands()
        committed_key: Final = self.check_and_fix_namespace(key=f"{key}:committed")
        try:
            await _redis_client.srem(committed_key, *entry_ids)
        except Exception as e:  # noqa: BLE001  # log and re-raise like the existing cache methods
            log_redis_failure(
                verbose_logger,
                logging.ERROR,
                "LiteLLM Redis Cache SREM committed stream entries failed",
                e,
            )
            raise

    @_redis_circuit_breaker_guard
    async def async_xpending_ids(
        self,
        key: str,
        group: str,
        count: int,
        start_id: str = "-",
    ) -> tuple[str, ...]:
        _redis_client: Final = self._async_commands()
        namespaced_key: Final = self.check_and_fix_namespace(key=key)
        try:
            pending: Final = await _redis_client.xpending_range(
                namespaced_key,
                group,
                min=start_id,
                max="+",
                count=count,
            )
            return self._decode_xpending_range_ids(pending)
        except Exception as e:  # noqa: BLE001  # log and re-raise like the existing cache methods
            log_redis_failure(verbose_logger, logging.ERROR, "LiteLLM Redis Cache XPENDING failed", e)
            raise

    @_redis_circuit_breaker_guard
    async def async_xclaim(
        self,
        key: str,
        group: str,
        consumer: str,
        min_idle_ms: int,
        entry_ids: Sequence[str],
    ) -> RedisStreamReadResult:
        if len(entry_ids) == 0:
            return RedisStreamReadResult()
        _redis_client: Final = self._async_commands()
        namespaced_key: Final = self.check_and_fix_namespace(key=key)
        try:
            response: Final = await _redis_client.xclaim(
                namespaced_key,
                group,
                consumer,
                min_idle_time=min_idle_ms,
                message_ids=tuple(entry_ids),
            )
            return self._decode_xclaim_response(response)
        except Exception as e:  # noqa: BLE001  # log and re-raise like the existing cache methods
            log_redis_failure(verbose_logger, logging.ERROR, "LiteLLM Redis Cache XCLAIM failed", e)
            raise

    @_redis_circuit_breaker_guard
    async def async_replace_stream_entries(
        self,
        key: str,
        group: str,
        entry_ids: Sequence[str],
        payload: str,
    ) -> None:
        """Append ``payload`` and acknowledge/delete the replaced pending entries in one MULTI/EXEC.

        Stream retention is XACK+XDEL, so the replaced entries leave the stream only after
        the new payload is appended.
        """
        _redis_client: Final = self._async_commands()
        namespaced_key: Final = self.check_and_fix_namespace(key=key)
        try:
            async with _redis_client.pipeline(transaction=True) as pipe:
                pipe.xadd(namespaced_key, {"payload": payload})
                if entry_ids:
                    pipe.xack(namespaced_key, group, *entry_ids)
                    pipe.xdel(namespaced_key, *entry_ids)
                raw_results: Final = await pipe.execute(raise_on_error=False)
            error_result: Final = self._first_pipeline_command_error(
                raw_results,
                "replace stream entries pipeline",
                expected_count=3 if entry_ids else 1,
            )
            if error_result is not None:
                raise error_result
            validated_results: Final = self._validate_stream_sequence(raw_results, "replace stream entries pipeline")
            _ = self._decode_stream_id(validated_results[0], "replace stream entries XADD result")
            if entry_ids:
                _ = self._decode_stream_int(validated_results[1], "replace stream entries XACK result")
                _ = self._decode_stream_int(validated_results[2], "replace stream entries XDEL result")
        except Exception as e:  # noqa: BLE001  # log and re-raise like the existing cache methods
            log_redis_failure(verbose_logger, logging.ERROR, "LiteLLM Redis Cache replace stream entries failed", e)
            raise

    async def async_replace_stream_entries_across_streams(
        self,
        payload_key: str,
        group: str,
        payload: str,
        entry_ids_by_key: Sequence[tuple[str, Sequence[str]]],
    ) -> None:
        """Append ``payload`` and acknowledge/delete pending entries on every stream in one MULTI/EXEC.

        Replacing pending entries split across streams cannot be completed with independent
        commands: a failure between the XADD and a later stream's XACK leaves the replacement
        appended while the surviving entries trigger a second append on retry.
        """
        if len(entry_ids_by_key) == 0:
            raise ValueError("entry_ids_by_key must not be empty")
        _redis_client: Final = self._async_commands()
        namespaced_payload_key: Final = self.check_and_fix_namespace(key=payload_key)
        keyed_entries: Final = tuple(
            (self.check_and_fix_namespace(key=key), tuple(entry_ids))
            for key, entry_ids in entry_ids_by_key
            if entry_ids
        )
        expected_count: Final = 1 + 2 * len(keyed_entries)
        try:
            async with _redis_client.pipeline(transaction=True) as pipe:
                pipe.xadd(namespaced_payload_key, {"payload": payload})
                for namespaced_key, entry_ids in keyed_entries:
                    pipe.xack(namespaced_key, group, *entry_ids)
                    pipe.xdel(namespaced_key, *entry_ids)
                raw_results: Final = await pipe.execute(raise_on_error=False)
            error_result: Final = self._first_pipeline_command_error(
                raw_results,
                "replace stream entries across streams pipeline",
                expected_count=expected_count,
            )
            if error_result is not None:
                raise error_result
            validated_results: Final = self._validate_stream_sequence(
                raw_results, "replace stream entries across streams pipeline"
            )
            _ = self._decode_stream_id(validated_results[0], "replace stream entries across streams XADD result")
            for index in range(len(keyed_entries)):
                _ = self._decode_stream_int(
                    validated_results[1 + 2 * index], "replace stream entries across streams XACK result"
                )
                _ = self._decode_stream_int(
                    validated_results[2 + 2 * index], "replace stream entries across streams XDEL result"
                )
        except Exception as e:  # noqa: BLE001  # log and re-raise like the existing cache methods
            log_redis_failure(
                verbose_logger,
                logging.ERROR,
                "LiteLLM Redis Cache replace stream entries across streams failed",
                e,
            )
            raise
