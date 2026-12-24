"""
Per-request stream lifecycle tracer.

Enabled via `LITELLM_STREAM_TRACE_PATH` (opt-in; off when unset). Writes
JSON Lines — one record per event — to a per-pod file. Route that file to
PVC/Loki/CloudWatch to answer:

  * Did the client disconnect mid-stream, or did the server stop sending?
  * TTFC (time to first chunk) per request.
  * Per-chunk gap times — the exact distribution before a timeout fired.
  * Terminal state: success / client_abort / upstream_timeout / provider_error.

Chunk events are emitted for the first chunk and only for gaps at or above
`LITELLM_STREAM_TRACE_GAP_THRESHOLD_MS` (default 500ms), plus one bounded end
summary; healthy streams do not serialize every chunk. A positive threshold
enables gap recording and chunk events for gaps >= the threshold. Zero is the
sentinel that disables gap recording and chunk events entirely (negative values
are normalized to the same sentinel), leaving only first_chunk and the terminal
record. Trace records are handed to a dedicated per-path stdlib logger
(propagate=False) whose QueueHandler enqueues them for a QueueListener thread
that owns the rotating file handler capped at LITELLM_STREAM_TRACE_MAX_BYTES
(default 42MB). Event-loop code never performs disk I/O, and records never
reach unrelated loguru or root handlers. Emit and serialization failures are
reported on a separate stderr logger so the JSONL trace file stays valid JSONL.
"""

from __future__ import annotations

import atexit
import datetime
import logging
import os
import queue
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from logging.handlers import QueueHandler, QueueListener, RotatingFileHandler
from typing import Final, Literal, TypeAlias

import meteorjson

StreamEndKind: TypeAlias = Literal[
    "success", "client_abort", "upstream_timeout", "provider_error", "stream_error", "unknown"
]

_DEFAULT_MAX_BYTES: Final = 42 * 1024 * 1024
_DEFAULT_GAP_THRESHOLD_MS: Final = 500
_MAX_LARGE_GAPS: Final = 64


@dataclass(frozen=True, slots=True)
class _TracerConfig:
    enabled: bool
    path: str
    max_bytes: int
    gap_threshold_ms: int


def _parse_env_int(raw: str | None) -> int | None:
    if raw is None:
        return None
    try:
        return int(raw.strip())
    except ValueError:
        return None


def _parse_positive_int(raw: str | None, default: int) -> int:
    value: Final = _parse_env_int(raw)
    return default if value is None or value <= 0 else value


def _parse_gap_threshold_ms(raw: str | None) -> int:
    value: Final = _parse_env_int(raw)
    return _DEFAULT_GAP_THRESHOLD_MS if value is None else max(0, value)


def _load_config(env: Mapping[str, str]) -> _TracerConfig:
    path: Final = env.get("LITELLM_STREAM_TRACE_PATH", "")
    return _TracerConfig(
        enabled=bool(path),
        path=path,
        max_bytes=_parse_positive_int(env.get("LITELLM_STREAM_TRACE_MAX_BYTES"), _DEFAULT_MAX_BYTES),
        gap_threshold_ms=_parse_gap_threshold_ms(env.get("LITELLM_STREAM_TRACE_GAP_THRESHOLD_MS")),
    )


_CONFIG: Final = _load_config(os.environ)
_ENABLED: Final = _CONFIG.enabled
_PATH: Final = _CONFIG.path
_MAX_BYTES: Final = _CONFIG.max_bytes
_GAP_THRESHOLD_MS: Final = _CONFIG.gap_threshold_ms


def _noop_emit(_msg: str) -> None:
    return None


_stream_tracer_failure_logger: Final = logging.getLogger("LiteLLM StreamTracer.Errors")
_stream_tracer_failure_logger.setLevel(logging.WARNING)
_stream_tracer_failure_logger.propagate = False
if not _stream_tracer_failure_logger.handlers:
    _failure_handler: Final = logging.StreamHandler(sys.stderr)
    _failure_handler.setFormatter(logging.Formatter("%(levelname)s:%(name)s:%(message)s"))
    _stream_tracer_failure_logger.addHandler(_failure_handler)


@dataclass(frozen=True, slots=True)
class _OwnedSink:
    logger: logging.Logger
    queue_handler: QueueHandler
    listener: QueueListener
    file_handler: RotatingFileHandler
    max_bytes: int
    emit: Callable[[str], None]


# mutable-ok: module-level idempotent registry maps each trace path to its single owned sink
_installed_sinks: Final[dict[str, _OwnedSink]] = {}
_installed_sinks_lock: Final = threading.Lock()


def _sink_logger_name(path: str) -> str:
    return f"LiteLLM StreamTracer.{path}"


def _remove_owned_sink_locked(path: str) -> None:
    sink: Final = _installed_sinks.pop(path, None)
    if sink is None:
        return
    sink.listener.stop()
    sink.file_handler.close()
    sink.logger.removeHandler(sink.queue_handler)


def _remove_owned_sink(path: str) -> None:
    with _installed_sinks_lock:
        _remove_owned_sink_locked(path)


def _stop_all_owned_sinks() -> None:
    with _installed_sinks_lock:
        for path in tuple(_installed_sinks):
            _remove_owned_sink_locked(path)


atexit.register(_stop_all_owned_sinks)


def _install_owned_sink(path: str, max_bytes: int) -> Callable[[str], None]:
    with _installed_sinks_lock:
        existing: Final = _installed_sinks.get(path)
        if existing is not None:
            if existing.max_bytes == max_bytes:
                return existing.emit
            _remove_owned_sink_locked(path)

        file_handler: Final = RotatingFileHandler(path, maxBytes=max_bytes, backupCount=1, encoding="utf-8")
        file_handler.setFormatter(logging.Formatter("%(message)s"))
        log_queue: Final[queue.SimpleQueue[logging.LogRecord]] = queue.SimpleQueue()
        queue_handler: Final = QueueHandler(log_queue)
        sink_logger: Final = logging.getLogger(_sink_logger_name(path))
        sink_logger.setLevel(logging.INFO)
        sink_logger.propagate = False
        sink_logger.addHandler(queue_handler)
        listener: Final = QueueListener(log_queue, file_handler)
        listener.start()

        def _emit(msg: str) -> None:
            sink_logger.info("%s", msg)

        _installed_sinks[path] = _OwnedSink(
            logger=sink_logger,
            queue_handler=queue_handler,
            listener=listener,
            file_handler=file_handler,
            max_bytes=max_bytes,
            emit=_emit,
        )
        return _emit


def _build_emit_fn(
    enabled: bool,
    path: str,
    max_bytes: int,
    *,
    install_sink: Callable[[str, int], Callable[[str], None] | None] = _install_owned_sink,
) -> Callable[[str], None]:
    if not enabled or not path:
        return _noop_emit
    try:
        emitter: Final = install_sink(path, max_bytes)
    except Exception as error:  # noqa: BLE001 - a broken trace sink must never break proxy startup
        _stream_tracer_failure_logger.warning("stream trace sink install failed: %s: %s", type(error).__name__, error)
        return _noop_emit
    return _noop_emit if emitter is None else emitter


_emit_fn: Final[Callable[[str], None]] = _build_emit_fn(_ENABLED, _PATH, _MAX_BYTES)


def _gap_is_reportable(gap_threshold_ms: int, gap_ms: float) -> bool:
    return gap_threshold_ms > 0 and gap_ms >= gap_threshold_ms


def _log_emit_failure(error: Exception) -> None:
    _stream_tracer_failure_logger.warning("stream trace emit failed: %s: %s", type(error).__name__, error)


@dataclass(frozen=True, slots=True)
class StreamEvent:
    """One lifecycle record."""

    event: str  # "start" | "first_chunk" | "chunk" | "end" | "error"
    request_id: str
    ts: str  # ISO 8601 UTC
    model: str
    provider: str
    api_base: str

    # populated depending on event kind
    elapsed_ms: float | None = None  # ms since stream start
    since_prev_chunk_ms: float | None = None
    chunk_seq: int | None = None
    chunk_chars: int | None = None
    finish_reason: str | None = None
    error_type: str | None = None
    error_msg: str | None = None
    end_kind: StreamEndKind | None = None
    gap_histogram_ms: tuple[int, ...] = ()  # recorded gaps >= threshold, sorted


def _event_record(event: StreamEvent) -> bytes:
    return meteorjson.dumps(asdict(event))


def _utc_now_iso() -> str:
    return datetime.datetime.now(tz=datetime.timezone.utc).isoformat()


@dataclass(slots=True)
class _StreamTracer:
    """Per-request state. Lives on CustomStreamWrapper so it survives re-entry."""

    request_id: str
    model: str
    provider: str
    api_base: str
    started_monotonic: float
    started_iso: str
    gap_threshold_ms: int = _DEFAULT_GAP_THRESHOLD_MS
    emit_fn: Callable[[str], None] = _noop_emit
    clock: Callable[[], float] = time.monotonic
    chunk_seq: int = 0
    first_chunk_recorded: bool = False
    last_chunk_monotonic: float | None = None
    large_gaps: deque[int] = field(
        default_factory=lambda: deque(maxlen=_MAX_LARGE_GAPS)
    )  # mutable-ok: bounded ring buffer retains the most recent gaps

    def elapsed_ms(self) -> float:
        return (self.clock() - self.started_monotonic) * 1000.0

    def _record_gap(self, gap_ms: float) -> None:
        self.large_gaps.append(int(gap_ms))

    def record_chunk(self, *, chars: int, finish_reason: str | None = None) -> None:
        now: Final = self.clock()
        since_prev: Final = (
            (now - self.last_chunk_monotonic) * 1000.0 if self.last_chunk_monotonic is not None else None
        )
        gap_reportable: Final = since_prev is not None and _gap_is_reportable(self.gap_threshold_ms, since_prev)
        if gap_reportable and since_prev is not None:
            self._record_gap(since_prev)
        self.chunk_seq += 1
        is_first: Final = not self.first_chunk_recorded
        should_emit: Final = is_first or gap_reportable
        self.first_chunk_recorded = True
        self.last_chunk_monotonic = now
        if not should_emit:
            return

        event: Final = StreamEvent(
            event="first_chunk" if is_first else "chunk",
            request_id=self.request_id,
            ts=_utc_now_iso(),
            model=self.model,
            provider=self.provider,
            api_base=self.api_base,
            elapsed_ms=(now - self.started_monotonic) * 1000.0,
            since_prev_chunk_ms=since_prev,
            chunk_seq=self.chunk_seq,
            chunk_chars=chars,
            finish_reason=finish_reason,
        )
        self._emit(event)

    def record_end(self, kind: StreamEndKind, *, error_type: str | None = None, error_msg: str | None = None) -> None:
        event: Final = StreamEvent(
            event="end" if kind == "success" else "error",
            request_id=self.request_id,
            ts=_utc_now_iso(),
            model=self.model,
            provider=self.provider,
            api_base=self.api_base,
            elapsed_ms=self.elapsed_ms(),
            chunk_seq=self.chunk_seq,
            end_kind=kind,
            error_type=error_type,
            error_msg=error_msg,
            gap_histogram_ms=tuple(sorted(self.large_gaps)),
        )
        self._emit(event)

    def _emit(self, event: StreamEvent) -> None:
        try:
            self.emit_fn(_event_record(event).decode("utf-8"))
        except Exception as error:  # noqa: BLE001 - serialization or sink failures must never break streaming
            _log_emit_failure(error)


def _emitter_for_config(config: _TracerConfig) -> Callable[[str], None]:
    if not config.enabled or not config.path:
        return _noop_emit
    if config.path == _PATH and config.max_bytes == _MAX_BYTES:
        return _emit_fn
    return _build_emit_fn(True, config.path, config.max_bytes)


def begin_trace(
    *,
    request_id: str,
    model: str,
    provider: str,
    api_base: str,
    config: _TracerConfig | None = None,
    emit_fn: Callable[[str], None] | None = None,
    clock: Callable[[], float] | None = None,
) -> _StreamTracer | None:
    """Called when a CustomStreamWrapper is created. Returns None when disabled."""
    enabled: Final = _ENABLED if config is None else config.enabled
    if not enabled:
        return None
    gap_threshold_ms: Final = _GAP_THRESHOLD_MS if config is None else config.gap_threshold_ms
    if emit_fn is not None:
        tracer_emit: Final = emit_fn
    elif config is not None:
        tracer_emit = _emitter_for_config(config)
    else:
        tracer_emit = _emit_fn
    now_fn: Final = time.monotonic if clock is None else clock
    started_monotonic: Final = now_fn()
    tracer: Final = _StreamTracer(
        request_id=request_id,
        model=model,
        provider=provider,
        api_base=api_base,
        started_monotonic=started_monotonic,
        started_iso=_utc_now_iso(),
        gap_threshold_ms=gap_threshold_ms,
        emit_fn=tracer_emit,
        clock=now_fn,
    )
    event: Final = StreamEvent(
        event="start",
        request_id=request_id,
        model=model,
        provider=provider,
        api_base=api_base,
        ts=tracer.started_iso,
        elapsed_ms=0.0,
    )
    tracer._emit(event)
    return tracer


def is_enabled() -> bool:
    return _ENABLED
