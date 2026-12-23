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
summary; healthy streams do not serialize every chunk. Uses loguru with
enqueue=True for async buffered writes and rotation to cap the file at
LITELLM_STREAM_TRACE_MAX_BYTES (default 42MB).
"""

from __future__ import annotations

import datetime
import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Final, Literal, TypeAlias

import meteorjson

StreamEndKind: TypeAlias = Literal[
    "success", "client_abort", "upstream_timeout", "provider_error", "stream_error", "unknown"
]

_ENABLED: Final = bool(os.getenv("LITELLM_STREAM_TRACE_PATH"))
_PATH: Final = os.getenv("LITELLM_STREAM_TRACE_PATH", "")
_MAX_BYTES: Final = int(os.getenv("LITELLM_STREAM_TRACE_MAX_BYTES", str(42 * 1024 * 1024)))
_RECORD_GAPS_EV: Final = int(os.getenv("LITELLM_STREAM_TRACE_GAP_THRESHOLD_MS", "500"))
_MAX_LARGE_GAPS: Final = 64


def _noop_emit(_msg: str) -> None:
    return None


def _build_emit_fn(enabled: bool) -> Callable[[str], None]:
    if not enabled:
        return _noop_emit
    from loguru import logger as _loguru

    _loguru.remove(0)
    _loguru.add(
        _PATH,
        rotation=_MAX_BYTES,
        retention=1,
        enqueue=True,
        format="{message}",
        level="INFO",
        filter=lambda record: record["extra"].get("_stream_trace", False),
    )

    def _loguru_emit(msg: str) -> None:
        _loguru.bind(_stream_trace=True).info(msg)

    return _loguru_emit


_emit_fn: Final[Callable[[str], None]] = _build_emit_fn(_ENABLED)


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
    gap_histogram_ms: tuple[int, ...] = ()  # recorded gaps > threshold, sorted


def _event_record(event: StreamEvent) -> bytes:
    record: Final[Mapping[str, object]] = {
        "event": event.event,
        "request_id": event.request_id,
        "ts": event.ts,
        "model": event.model,
        "provider": event.provider,
        "api_base": event.api_base,
        "elapsed_ms": event.elapsed_ms,
        "since_prev_chunk_ms": event.since_prev_chunk_ms,
        "chunk_seq": event.chunk_seq,
        "chunk_chars": event.chunk_chars,
        "finish_reason": event.finish_reason,
        "error_type": event.error_type,
        "error_msg": event.error_msg,
        "end_kind": event.end_kind,
        "gap_histogram_ms": event.gap_histogram_ms,
    }
    return meteorjson.dumps(record)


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
    chunk_seq: int = 0
    first_chunk_recorded: bool = False
    last_chunk_monotonic: float | None = None
    large_gaps: list[int] = field(default_factory=list)  # mutable-ok: capped append-only ring of gaps

    def elapsed_ms(self) -> float:
        return (time.monotonic() - self.started_monotonic) * 1000.0

    def _record_gap(self, gap_ms: float) -> None:
        if len(self.large_gaps) < _MAX_LARGE_GAPS:
            self.large_gaps.append(int(gap_ms))

    def record_chunk(self, *, chars: int, finish_reason: str | None = None) -> None:
        if not _ENABLED:
            return
        now: Final = time.monotonic()
        since_prev: Final = (
            (now - self.last_chunk_monotonic) * 1000.0 if self.last_chunk_monotonic is not None else None
        )
        if since_prev is not None and _RECORD_GAPS_EV > 0 and since_prev >= _RECORD_GAPS_EV:
            self._record_gap(since_prev)
        self.chunk_seq += 1
        is_first: Final = not self.first_chunk_recorded
        should_emit: Final = is_first or (
            _RECORD_GAPS_EV > 0 and since_prev is not None and since_prev >= _RECORD_GAPS_EV
        )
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
        if not _ENABLED:
            return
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
            _emit_fn(_event_record(event).decode("utf-8"))
        except OSError:
            pass  # disk full / rotated away — do not break streaming


def begin_trace(*, request_id: str, model: str, provider: str, api_base: str) -> _StreamTracer | None:
    """Called when a CustomStreamWrapper is created. Returns None when disabled."""
    if not _ENABLED:
        return None
    started_monotonic: Final = time.monotonic()
    tracer: Final = _StreamTracer(
        request_id=request_id,
        model=model,
        provider=provider,
        api_base=api_base,
        started_monotonic=started_monotonic,
        started_iso=_utc_now_iso(),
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
