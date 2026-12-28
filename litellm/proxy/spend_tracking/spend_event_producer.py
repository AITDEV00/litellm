"""Fire-and-forget push of serialized spend events from an inference worker to the pod-local sidecar.

``LITELLM_COLLECTOR_ENABLED=true`` turns the push on in the gateway; the sidecar process sets
``LITELLM_JOB_ROLE=collector`` and always runs the pipeline in-process. Events queue in a bounded
in-memory buffer that a single writer task flushes over a unix socket or loopback TCP connection.
When the sidecar is unreachable, the buffer is full, or the connection breaks mid-write, each affected
event follows ``LITELLM_COLLECTOR_ON_UNAVAILABLE``: ``fallback`` runs the existing cost pipeline in
the worker, ``drop`` counts it and moves on. Transitions are logged with the counters, so a sidecar
outage is visible without scraping anything.

Delivery is at-most-once: a sidecar crash loses the events the kernel already took from its socket.
A sidecar that stops gracefully half-closes each connection first (EOF towards the producer) and
keeps reading until the producer hangs up, so the producer switches to the unavailable policy without
losing the events in flight. A write that fails part-way follows the unavailable policy without double
counting: ``drain()`` only fails while part of the line is still buffered in this process, so the
sidecar can at most have read a truncated line, which it discards. When the gateway itself stops with
the writer stuck mid-send, only an event whose bytes are still in the producer's write buffer follows
the unavailable policy; the connection is aborted first so the sidecar discards the truncated line
instead of also counting it. Events from one uvicorn worker are handled in the order it produced them;
events from different workers interleave, exactly like the in-process callbacks do today.

Each worker exports ``litellm_collector_queue_depth`` and the queued/sent/fallback/dropped event
counters, and logs availability transitions instead of repeating the same warning on every retry.
"""

from __future__ import annotations

import asyncio
import ipaddress
import os
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING, Final, Literal, Protocol, TypeAlias
from urllib.parse import urlsplit

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from litellm._logging import verbose_proxy_logger

if TYPE_CHECKING:
    from prometheus_client import CollectorRegistry

COLLECTOR_ENV_PREFIX: Final = "LITELLM_COLLECTOR_"
COLLECTOR_JOB_ROLE: Final = "collector"
DEFAULT_COLLECTOR_ADDRESS: Final = "unix:///var/run/litellm/collector.sock"
RECONNECT_BACKOFF_SECONDS: Final = 1.0
DROP_LOG_EVERY: Final = 1000
QUEUE_DEPTH_METRIC: Final = "litellm_collector_queue_depth"

UnavailablePolicy: TypeAlias = Literal["fallback", "drop"]
PublishOutcome: TypeAlias = Literal["queued", "fallback", "dropped"]
EventOutcome: TypeAlias = Literal["queued", "sent", "fallback", "dropped"]
ProducerState: TypeAlias = Literal["unknown", "connected", "unavailable", "overloaded", "closing"]


class _GaugeLike(Protocol):
    def set(self, amount: float) -> None: ...


class _CounterLike(Protocol):
    def inc(self, amount: float = 1) -> None: ...


@dataclass(frozen=True, slots=True)
class CollectorProducerMetrics:
    queue_depth: _GaugeLike
    queued_events: _CounterLike
    sent_events: _CounterLike
    fallback_events: _CounterLike
    dropped_events: _CounterLike

    def set_queue_depth(self, depth: int) -> None:
        self.queue_depth.set(float(depth))

    def record_event(self, outcome: EventOutcome) -> None:
        match outcome:
            case "queued":
                self.queued_events.inc()
            case "sent":
                self.sent_events.inc()
            case "fallback":
                self.fallback_events.inc()
            case "dropped":
                self.dropped_events.inc()


def create_collector_producer_metrics(registry: CollectorRegistry | None = None) -> CollectorProducerMetrics | None:
    """Register the producer metrics on ``registry`` (the default registry when omitted)."""
    try:
        from prometheus_client import REGISTRY, Counter, Gauge
    except ImportError:
        return None
    target: Final = registry if registry is not None else REGISTRY
    queue_depth_mode: Final = "livesum" if "PROMETHEUS_MULTIPROC_DIR" in os.environ else "all"
    try:
        return CollectorProducerMetrics(
            queue_depth=Gauge(
                QUEUE_DEPTH_METRIC,
                "Spend events buffered by this collector producer",
                multiprocess_mode=queue_depth_mode,
                registry=target,
            ),
            queued_events=Counter(
                "litellm_collector_events_queued_total",
                "Spend events queued for the collector sidecar",
                registry=target,
            ),
            sent_events=Counter(
                "litellm_collector_events_sent_total",
                "Spend events written to the collector sidecar",
                registry=target,
            ),
            fallback_events=Counter(
                "litellm_collector_events_fallback_total",
                "Spend events run in-process because the collector sidecar was unavailable",
                registry=target,
            ),
            dropped_events=Counter(
                "litellm_collector_events_dropped_total",
                "Spend events dropped because the collector sidecar was unavailable",
                registry=target,
            ),
        )
    except ValueError:
        return None


@lru_cache(maxsize=1)
def _default_collector_producer_metrics() -> CollectorProducerMetrics | None:
    return create_collector_producer_metrics()


class CollectorSettings(BaseSettings):
    """``LITELLM_COLLECTOR_*`` env vars, shared by the gateway producer and the sidecar consumer."""

    model_config = SettingsConfigDict(
        env_prefix=COLLECTOR_ENV_PREFIX, case_sensitive=False, extra="ignore", frozen=True, populate_by_name=True
    )

    enabled: bool = False
    address: str = DEFAULT_COLLECTOR_ADDRESS
    buffer_size: int = Field(default=1000, ge=1)
    on_unavailable: UnavailablePolicy = "fallback"
    drain_timeout_seconds: float = Field(default=10.0, gt=0)
    connect_timeout_seconds: float = Field(default=1.0, gt=0)
    job_role: str | None = Field(default=None, validation_alias=AliasChoices("LITELLM_JOB_ROLE"))

    @property
    def produces(self) -> bool:
        return self.enabled and self.job_role != COLLECTOR_JOB_ROLE


@dataclass(frozen=True, slots=True)
class UnixAddress:
    path: str


@dataclass(frozen=True, slots=True)
class TcpAddress:
    host: str
    port: int


@dataclass(frozen=True, slots=True)
class AddressError:
    reason: str


CollectorAddress: TypeAlias = UnixAddress | TcpAddress


def _is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


def parse_collector_address(address: str) -> CollectorAddress | AddressError:
    """``unix:///path/to.sock`` or ``tcp://127.0.0.1:port``; the socket carries unauthenticated spend events."""
    parsed: Final = urlsplit(address)
    if parsed.scheme == "unix" and parsed.path:
        return UnixAddress(path=parsed.path)
    if parsed.scheme == "tcp" and parsed.hostname and parsed.port is not None:
        if not _is_loopback(parsed.hostname):
            return AddressError(reason=f"tcp collector address must be a loopback host, got {address!r}")
        return TcpAddress(host=parsed.hostname, port=parsed.port)
    return AddressError(reason=f"expected unix:///path or tcp://127.0.0.1:port, got {address!r}")


async def open_collector_connection(
    address: CollectorAddress, timeout: float
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    match address:
        case UnixAddress(path=path):
            return await asyncio.wait_for(asyncio.open_unix_connection(path), timeout)
        case TcpAddress(host=host, port=port):
            return await asyncio.wait_for(asyncio.open_connection(host, port), timeout)


def build_spend_event_producer(
    settings: CollectorSettings, fallback: Callable[[bytes], Awaitable[None]]
) -> SpendEventProducer | None:
    """The gateway producer for these settings, or ``None`` when the pipeline stays in-process."""
    if not settings.produces:
        return None
    address: Final = parse_collector_address(settings.address)
    if isinstance(address, AddressError):
        verbose_proxy_logger.error("collector: %s; running the spend pipeline in-process", address.reason)
        return None
    verbose_proxy_logger.info(
        "collector: offloading spend tracking to %s (buffer=%d, on_unavailable=%s)",
        settings.address,
        settings.buffer_size,
        settings.on_unavailable,
    )
    return SpendEventProducer(
        address=address,
        on_unavailable=settings.on_unavailable,
        buffer_size=settings.buffer_size,
        connect_timeout=settings.connect_timeout_seconds,
        fallback=fallback,
    )


@dataclass(frozen=True, slots=True)
class _Connection:
    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter

    @property
    def alive(self) -> bool:
        return not self.writer.is_closing() and not self.reader.at_eof()


@dataclass(frozen=True, slots=True)
class SpendEventProducerStats:
    queued: int
    sent: int
    fallback: int
    dropped: int
    connected: bool
    queue_depth: int


class SpendEventProducer:
    """Bounded buffer plus one writer task per process; see the module docstring for the contract."""

    def __init__(
        self,
        address: CollectorAddress,
        on_unavailable: UnavailablePolicy,
        buffer_size: int,
        connect_timeout: float,
        fallback: Callable[[bytes], Awaitable[None]],
        clock: Callable[[], float] = time.monotonic,
        open_connection: Callable[
            [CollectorAddress, float], Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]]
        ] = open_collector_connection,
        metrics_factory: Callable[[], CollectorProducerMetrics | None] | None = None,
    ) -> None:
        self._address = address
        self._on_unavailable = on_unavailable
        self._buffer_size = buffer_size
        self._connect_timeout = connect_timeout
        self._fallback = fallback
        self._clock = clock
        self._open_connection = open_connection
        self._metrics_factory: Final = metrics_factory or _default_collector_producer_metrics
        self._metrics: CollectorProducerMetrics | None = None
        self._metrics_initialized = False
        self._state: ProducerState = "unknown"
        self._queue: asyncio.Queue[bytes] | None = None
        self._writer_task: asyncio.Task[None] | None = None
        self._connection: _Connection | None = None
        self._in_flight: bytes | None = None
        self._closing = False
        self._next_connect_at = 0.0
        self._queued = 0
        self._sent = 0
        self._fallback_count = 0
        self._dropped = 0

    def stats(self) -> SpendEventProducerStats:
        return SpendEventProducerStats(
            queued=self._queued,
            sent=self._sent,
            fallback=self._fallback_count,
            dropped=self._dropped,
            connected=self._connection is not None,
            queue_depth=self._queue.qsize() if self._queue is not None else 0,
        )

    def _get_metrics(self) -> CollectorProducerMetrics | None:
        if not self._metrics_initialized:
            self._metrics_initialized = True
            self._metrics = self._metrics_factory()
        return self._metrics

    def _record_event(self, outcome: EventOutcome) -> None:
        metrics: Final = self._get_metrics()
        if metrics is not None:
            metrics.record_event(outcome)

    def _update_queue_depth(self) -> None:
        metrics: Final = self._get_metrics()
        if metrics is not None:
            queue: Final = self._queue
            metrics.set_queue_depth(queue.qsize() if queue is not None else 0)

    def _set_state(self, state: ProducerState, reason: str) -> None:
        previous: Final = self._state
        if previous == state:
            return
        self._state = state
        if state == "connected":
            verbose_proxy_logger.info(
                "collector: state %s -> connected (%s). stats=%s", previous, reason, self.stats()
            )
            return
        verbose_proxy_logger.warning(
            "collector: state %s -> %s (%s); applying %s policy. stats=%s",
            previous,
            state,
            reason,
            self._on_unavailable,
            self.stats(),
        )

    async def publish(self, line: bytes) -> PublishOutcome:
        """Hand one serialized event to the writer task, or apply the unavailable policy right away."""
        if self._closing or self._clock() < self._next_connect_at:
            reason: Final = "shutdown" if self._closing else "sidecar unreachable"
            self._set_state("unavailable", reason)
            return await self._unavailable(line, reason)
        queue: Final = self._ensure_writer()
        try:
            queue.put_nowait(line)
        except asyncio.QueueFull:
            self._set_state("overloaded", "buffer full")
            return await self._unavailable(line, "buffer full")
        self._queued += 1
        self._record_event("queued")
        self._update_queue_depth()
        return "queued"

    async def close(self, drain_timeout: float) -> None:
        """Flush the buffer for up to ``drain_timeout`` seconds, then apply the unavailable policy to the rest."""
        self._closing = True
        queue: Final = self._queue
        task: Final = self._writer_task
        if queue is None or task is None:
            return
        try:
            await asyncio.wait_for(queue.join(), drain_timeout)
        except asyncio.TimeoutError:
            verbose_proxy_logger.warning(
                "collector: %s events still buffered after %.1fs drain timeout", queue.qsize(), drain_timeout
            )
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        unsent: Final = self._take_unsent()
        await self._disconnect()
        if unsent is not None:
            await self._unavailable(unsent, "shutdown")
        while not queue.empty():
            await self._unavailable(queue.get_nowait(), "shutdown")
        self._update_queue_depth()

    def _take_unsent(self) -> bytes | None:
        """The in-flight event if any of its bytes never left this process, aborting the half-written connection."""
        in_flight: Final = self._in_flight
        self._in_flight = None
        connection: Final = self._connection
        if in_flight is None:
            return None
        if connection is None:
            return in_flight
        if connection.writer.transport.get_write_buffer_size() == 0:
            return None
        connection.writer.transport.abort()
        return in_flight

    def _ensure_writer(self) -> asyncio.Queue[bytes]:
        if self._queue is None:
            self._queue = asyncio.Queue(maxsize=self._buffer_size)
        if self._writer_task is None or self._writer_task.done():
            self._writer_task = asyncio.get_running_loop().create_task(self._run_writer(self._queue))
        return self._queue

    async def _run_writer(self, queue: asyncio.Queue[bytes]) -> None:
        while True:
            line = await queue.get()
            self._update_queue_depth()
            try:
                await self._send(line)
            finally:
                queue.task_done()

    async def _send(self, line: bytes) -> None:
        self._in_flight = line
        connection: Final = await self._connect()
        if connection is None:
            self._in_flight = None
            await self._unavailable(line, "sidecar unreachable")
            return
        try:
            connection.writer.write(line)
            await connection.writer.drain()
        except (ConnectionError, OSError, RuntimeError) as error:  # uvloop: RuntimeError on a closed transport
            self._in_flight = None
            await self._disconnect()
            self._next_connect_at = self._clock() + RECONNECT_BACKOFF_SECONDS
            self._set_state("unavailable", f"write failed: {error}")
            await self._unavailable(line, f"write failed: {error}")
            return
        self._in_flight = None
        self._sent += 1
        self._record_event("sent")
        if self._state != "connected":
            self._set_state("connected", "event sent")

    async def _connect(self) -> _Connection | None:
        if self._connection is not None and self._connection.alive:
            return self._connection
        await self._disconnect()
        if self._clock() < self._next_connect_at:
            return None
        try:
            reader, writer = await self._open_connection(self._address, self._connect_timeout)
        except (ConnectionError, OSError, asyncio.TimeoutError) as error:
            self._next_connect_at = self._clock() + RECONNECT_BACKOFF_SECONDS
            self._set_state("unavailable", f"cannot reach {self._address}: {error}")
            return None
        self._connection = _Connection(reader=reader, writer=writer)
        self._set_state("connected", f"connected to {self._address}")
        return self._connection

    async def _disconnect(self) -> None:
        connection: Final = self._connection
        self._connection = None
        if connection is None:
            return
        connection.writer.close()
        try:
            await connection.writer.wait_closed()
        except (ConnectionError, OSError):
            pass

    async def _unavailable(self, line: bytes, reason: str) -> PublishOutcome:
        if self._on_unavailable == "fallback":
            self._fallback_count += 1
            self._record_event("fallback")
            fallback: Final = asyncio.ensure_future(self._run_fallback(line, reason))
            try:
                await asyncio.shield(fallback)
            except asyncio.CancelledError:
                await fallback
                raise
            return "fallback"
        self._dropped += 1
        self._record_event("dropped")
        if self._dropped % DROP_LOG_EVERY == 1:
            verbose_proxy_logger.warning("collector: dropping spend event (%s). stats=%s", reason, self.stats())
        return "dropped"

    async def _run_fallback(self, line: bytes, reason: str) -> None:
        try:
            await self._fallback(line)
        except Exception:  # noqa: BLE001  # one failing event must not kill the writer task
            verbose_proxy_logger.exception("collector: in-process fallback failed (%s)", reason)
