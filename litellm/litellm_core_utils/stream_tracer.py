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
record. Uses loguru with enqueue=True for async buffered writes and rotation to
cap the file at LITELLM_STREAM_TRACE_MAX_BYTES (default 42MB).
"""

from __future__ import annotations

import datetime
import os
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from typing import Final, Literal, TypeAlias

import meteorjson

StreamEndKind: TypeAlias = Literal[
    "success", "client_abort", "upstream_timeout", "provider_error", "stream_error", "unknown"
]

_DEFAULT_MAX_BYTES: Final = 42 * 1024 * 1024
_DEFAULT_GAP_THRESHOLD_MS: Final = 500
_MAX_LARGE_GAPS: Final = 64
_STREAM_TRACE_SINK_KEY: Final = "_stream_trace"


@dataclass(frozen=True, slots=True)
class _TracerConfig:
    enabled: bool
    path: str
    max_bytes: int
    gap_threshold_ms: int


def _parse_positive_int(raw: str | None, default: int) -> int:
    if raw is None:
        return default
    try:
        value: Final = int(raw.strip())
    except ValueError:
        return default
    return value if value > 0 else default


def _parse_gap_threshold_ms(raw: str | None) -> int:
    if raw is None:
        return _DEFAULT_GAP_THRESHOLD_MS
    try:
        value: Final = int(raw.strip())
    except ValueError:
        return _DEFAULT_GAP_THRESHOLD_MS
    return max(0, value)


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


def _install_owned_sink(path: str, max_bytes: int) -> int:
    from loguru import logger as _loguru

    return _loguru.add(
        path,
        rotation=max_bytes,
        retention=1,
        enqueue=True,
        format="{message}",
        level="INFO",
        filter=lambda record: record["extra"].get(_STREAM_TRACE_SINK_KEY, False),
    )


def _build_emit_fn(
    enabled: bool,
    path: str,
    max_bytes: int,
    *,
    install_sink: Callable[[str, int], int] = _install_owned_sink,
) -> Callable[[str], None]:
    if not enabled:
        return _noop_emit
    from loguru import logger as _loguru

    install_sink(path, max_bytes)

    def _loguru_emit(msg: str) -> None:
        _loguru.bind(**{_STREAM_TRACE_SINK_KEY: True}).info(msg)

    return _loguru_emit


_emit_fn: Final[Callable[[str], None]] = _build_emit_fn(_ENABLED, _PATH, _MAX_BYTES)


def _gap_is_reportable(gap_ms: float) -> bool:
    return _GAP_THRESHOLD_MS > 0 and gap_ms >= _GAP_THRESHOLD_MS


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
        gap_reportable: Final = since_prev is not None and _gap_is_reportable(since_prev)
        if since_prev is not None and gap_reportable:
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
        except Exception:  # noqa: BLE001 - serialization or sink failures must never break streaming
            return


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
