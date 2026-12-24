import json
import logging
from dataclasses import fields
from typing import cast

import pytest

from litellm.litellm_core_utils import stream_tracer


def _config(*, enabled=True, path="", max_bytes=stream_tracer._DEFAULT_MAX_BYTES, gap_threshold_ms=500):
    return stream_tracer._TracerConfig(
        enabled=enabled,
        path=path,
        max_bytes=max_bytes,
        gap_threshold_ms=gap_threshold_ms,
    )


def _begin(events, *, gap_threshold_ms=500, clock=None):
    return stream_tracer.begin_trace(
        request_id="req",
        model="model",
        provider="provider",
        api_base="base",
        config=_config(gap_threshold_ms=gap_threshold_ms),
        emit_fn=events.append,
        clock=clock,
    )


def _fake_clock(start=100.0):
    now = [start]

    def read():
        return now[0]

    return now, read


def _capture_failure_messages():
    messages = []

    class _Handler(logging.Handler):
        def emit(self, record):
            messages.append(record.getMessage())

    handler = _Handler()
    stream_tracer._stream_tracer_failure_logger.addHandler(handler)
    return handler, messages


def test_disabled_stream_tracer_is_inert():
    events = []
    tracer = stream_tracer.begin_trace(
        request_id="r",
        model="m",
        provider="p",
        api_base="b",
        config=_config(enabled=False),
        emit_fn=events.append,
    )
    assert tracer is None
    assert events == []


def test_healthy_multi_chunk_stream_only_emits_first_chunk_and_end():
    events = []
    now, clock = _fake_clock()

    tracer = _begin(events, clock=clock)
    assert tracer is not None
    for _ in range(20):
        now[0] += 0.01
        tracer.record_chunk(chars=1)
    tracer.record_end("success")

    records = tuple(json.loads(event) for event in events)
    assert tuple(record["event"] for record in records) == ("start", "first_chunk", "end")
    assert records[1]["chunk_seq"] == 1
    assert records[2]["chunk_seq"] == 20
    assert records[2]["gap_histogram_ms"] == []


@pytest.mark.parametrize("threshold", [0, -1])
def test_zero_or_negative_gap_threshold_sentinel_disables_gap_events(threshold):
    events = []
    now, clock = _fake_clock()

    tracer = _begin(events, gap_threshold_ms=threshold, clock=clock)
    assert tracer is not None
    for _ in range(10):
        now[0] += 1.0
        tracer.record_chunk(chars=1)
    tracer.record_end("success")

    records = tuple(json.loads(event) for event in events)
    assert tuple(record["event"] for record in records) == ("start", "first_chunk", "end")
    assert records[2]["gap_histogram_ms"] == []


def test_gap_below_threshold_is_not_recorded():
    events = []
    now, clock = _fake_clock()

    tracer = _begin(events, clock=clock)
    assert tracer is not None
    tracer.record_chunk(chars=1)
    now[0] += 0.2
    tracer.record_chunk(chars=1)
    now[0] += 0.4
    tracer.record_chunk(chars=1)
    tracer.record_end("success")

    records = tuple(json.loads(event) for event in events)
    assert tuple(record["event"] for record in records) == ("start", "first_chunk", "end")
    assert records[2]["gap_histogram_ms"] == []


def test_gap_at_threshold_is_recorded_and_emitted():
    events = []
    now, clock = _fake_clock()

    tracer = _begin(events, clock=clock)
    assert tracer is not None
    tracer.record_chunk(chars=1)
    now[0] += 0.5
    tracer.record_chunk(chars=1)
    tracer.record_end("success")

    records = tuple(json.loads(event) for event in events)
    assert tuple(record["event"] for record in records) == ("start", "first_chunk", "chunk", "end")
    gap_event = records[2]
    assert gap_event["since_prev_chunk_ms"] == 500.0
    assert records[3]["gap_histogram_ms"] == [500]


def test_gap_histogram_is_sorted_across_out_of_order_gaps():
    events = []
    now, clock = _fake_clock()

    tracer = _begin(events, clock=clock)
    assert tracer is not None
    tracer.record_chunk(chars=1)
    gap_increments_seconds = (0.75, 0.25, 1.5, 0.5, 1.75, 1.25)
    for increment in gap_increments_seconds:
        now[0] += increment
        tracer.record_chunk(chars=1)
    tracer.record_end("success")

    records = tuple(json.loads(event) for event in events)
    chunk_events = [record for record in records if record["event"] == "chunk"]
    assert [int(record["since_prev_chunk_ms"]) for record in chunk_events] == [750, 1500, 500, 1750, 1250]
    assert records[-1]["gap_histogram_ms"] == [500, 750, 1250, 1500, 1750]


def test_large_gaps_ring_retains_the_most_recent_gaps():
    events = []
    now, clock = _fake_clock()

    tracer = _begin(events, clock=clock)
    assert tracer is not None
    tracer.record_chunk(chars=1)
    gap_increments_ms = [750, 500, 1250, 500, 1750, 500] * 14
    assert len(gap_increments_ms) > stream_tracer._MAX_LARGE_GAPS
    for gap_ms in gap_increments_ms:
        now[0] += gap_ms / 1000.0
        tracer.record_chunk(chars=1)
    tracer.record_end("success")

    records = tuple(json.loads(event) for event in events)
    histogram = records[-1]["gap_histogram_ms"]
    expected = sorted(gap_increments_ms[-stream_tracer._MAX_LARGE_GAPS :])
    first_window = sorted(gap_increments_ms[: stream_tracer._MAX_LARGE_GAPS])
    assert histogram == expected
    assert histogram != first_window
    assert len(histogram) == stream_tracer._MAX_LARGE_GAPS


@pytest.mark.parametrize("kind", ["client_abort", "upstream_timeout", "provider_error", "stream_error"])
def test_non_success_end_kind_emits_error_record(kind):
    events = []
    _, clock = _fake_clock()

    tracer = _begin(events, clock=clock)
    assert tracer is not None
    tracer.record_end(kind, error_type="UpstreamError", error_msg="upstream closed")

    record = json.loads(events[-1])
    assert record["event"] == "error"
    assert record["end_kind"] == kind
    assert record["error_type"] == "UpstreamError"
    assert record["error_msg"] == "upstream closed"


def test_event_record_serializes_every_dataclass_field():
    event = stream_tracer.StreamEvent(
        event="end",
        request_id="req",
        ts="2026-01-01T00:00:00+00:00",
        model="model",
        provider="provider",
        api_base="base",
        end_kind="success",
    )
    record = json.loads(stream_tracer._event_record(event))
    assert set(record) == {dataclass_field.name for dataclass_field in fields(stream_tracer.StreamEvent)}
    assert record["end_kind"] == "success"


def test_serialization_error_is_logged_to_failure_logger_and_does_not_escape():
    events = []
    _, clock = _fake_clock()
    tracer = _begin(events, clock=clock)
    assert tracer is not None
    assert len(events) == 1
    handler, messages = _capture_failure_messages()
    try:
        tracer.record_end("provider_error", error_type="Err", error_msg=cast(str, {1, 2}))
    finally:
        stream_tracer._stream_tracer_failure_logger.removeHandler(handler)

    assert len(events) == 1
    assert any("stream trace emit failed" in message and "TypeError" in message for message in messages)


def test_emit_error_is_logged_and_does_not_escape():
    calls = []

    def _broken_emit(message):
        calls.append(message)
        raise RuntimeError("sink unavailable")

    handler, messages = _capture_failure_messages()
    try:
        tracer = stream_tracer.begin_trace(
            request_id="req",
            model="model",
            provider="provider",
            api_base="base",
            config=_config(),
            emit_fn=_broken_emit,
        )
        assert tracer is not None
        tracer.record_chunk(chars=3)
        tracer.record_end("success")
    finally:
        stream_tracer._stream_tracer_failure_logger.removeHandler(handler)

    assert len(calls) == 3
    failures = [message for message in messages if "stream trace emit failed" in message]
    assert len(failures) == 3
    assert all("sink unavailable" in message for message in failures)


def test_load_config_reads_env_and_applies_defaults():
    configured = stream_tracer._load_config(
        {
            "LITELLM_STREAM_TRACE_PATH": "/var/log/trace.jsonl",
            "LITELLM_STREAM_TRACE_MAX_BYTES": "2048",
            "LITELLM_STREAM_TRACE_GAP_THRESHOLD_MS": "250",
        }
    )
    assert configured == stream_tracer._TracerConfig(
        enabled=True,
        path="/var/log/trace.jsonl",
        max_bytes=2048,
        gap_threshold_ms=250,
    )
    assert stream_tracer._load_config({}) == stream_tracer._TracerConfig(
        enabled=False,
        path="",
        max_bytes=stream_tracer._DEFAULT_MAX_BYTES,
        gap_threshold_ms=stream_tracer._DEFAULT_GAP_THRESHOLD_MS,
    )
    assert stream_tracer._load_config({"LITELLM_STREAM_TRACE_PATH": ""}).enabled is False
    invalid = stream_tracer._load_config(
        {
            "LITELLM_STREAM_TRACE_PATH": "trace.jsonl",
            "LITELLM_STREAM_TRACE_MAX_BYTES": "not-a-number",
            "LITELLM_STREAM_TRACE_GAP_THRESHOLD_MS": "not-a-number",
        }
    )
    assert invalid.max_bytes == stream_tracer._DEFAULT_MAX_BYTES
    assert invalid.gap_threshold_ms == stream_tracer._DEFAULT_GAP_THRESHOLD_MS
    for invalid_threshold in ("0", "-5"):
        configured_threshold = stream_tracer._load_config(
            {
                "LITELLM_STREAM_TRACE_PATH": "trace.jsonl",
                "LITELLM_STREAM_TRACE_GAP_THRESHOLD_MS": invalid_threshold,
            }
        )
        assert configured_threshold.gap_threshold_ms == 0
    for invalid_max_bytes in ("0", "-10"):
        configured_max = stream_tracer._load_config(
            {
                "LITELLM_STREAM_TRACE_PATH": "trace.jsonl",
                "LITELLM_STREAM_TRACE_MAX_BYTES": invalid_max_bytes,
            }
        )
        assert configured_max.max_bytes == stream_tracer._DEFAULT_MAX_BYTES


def test_build_emit_fn_uses_returned_emitter_and_requires_enabled_path():
    installed = []
    emitted = []

    def _install(path, max_bytes):
        installed.append((path, max_bytes))
        return emitted.append

    disabled_emitter = stream_tracer._build_emit_fn(False, "trace.jsonl", 1024, install_sink=_install)
    assert disabled_emitter is stream_tracer._noop_emit
    assert installed == []

    missing_path_emitter = stream_tracer._build_emit_fn(True, "", 1024, install_sink=_install)
    assert missing_path_emitter is stream_tracer._noop_emit
    assert installed == []

    enabled_emitter = stream_tracer._build_emit_fn(True, "trace.jsonl", 1024, install_sink=_install)
    assert installed == [("trace.jsonl", 1024)]
    enabled_emitter("record")
    assert emitted == ["record"]

    unavailable_sink_emitter = stream_tracer._build_emit_fn(
        True, "trace.jsonl", 1024, install_sink=lambda _path, _max_bytes: None
    )
    assert unavailable_sink_emitter is stream_tracer._noop_emit


def test_build_emit_fn_logs_sink_install_failure_and_returns_noop():
    def _broken_install(_path, _max_bytes):
        raise OSError("disk full")

    handler, messages = _capture_failure_messages()
    try:
        emitter = stream_tracer._build_emit_fn(True, "trace.jsonl", 1024, install_sink=_broken_install)
    finally:
        stream_tracer._stream_tracer_failure_logger.removeHandler(handler)

    assert emitter is stream_tracer._noop_emit
    assert any("sink install failed" in message and "OSError" in message for message in messages)


def test_config_path_writes_jsonl_and_emit_failure_stays_out_of_trace_file(tmp_path):
    trace_path = tmp_path / "trace.jsonl"
    now, clock = _fake_clock()
    handler, messages = _capture_failure_messages()
    try:
        tracer = stream_tracer.begin_trace(
            request_id="req",
            model="model",
            provider="provider",
            api_base="base",
            config=_config(path=str(trace_path), max_bytes=1024 * 1024),
            clock=clock,
        )
        assert tracer is not None
        now[0] += 0.001
        tracer.record_chunk(chars=2)
        tracer.record_end("provider_error", error_type="Err", error_msg=cast(str, {1, 2}))
    finally:
        stream_tracer._remove_owned_sink(str(trace_path))
        stream_tracer._stream_tracer_failure_logger.removeHandler(handler)

    lines = trace_path.read_text().splitlines()
    assert lines
    records = [json.loads(line) for line in lines]
    assert tuple(record["event"] for record in records) == ("start", "first_chunk")
    assert all("stream trace emit failed" not in line for line in lines)
    assert any("stream trace emit failed" in message and "TypeError" in message for message in messages)


def test_config_path_and_max_bytes_rotate_trace_file(tmp_path):
    trace_path = tmp_path / "trace.jsonl"
    now, clock = _fake_clock()
    try:
        tracer = stream_tracer.begin_trace(
            request_id="req",
            model="model",
            provider="provider",
            api_base="base",
            config=_config(path=str(trace_path), max_bytes=64),
            clock=clock,
        )
        assert tracer is not None
        for _ in range(5):
            now[0] += 1.0
            tracer.record_chunk(chars=1)
        tracer.record_end("success")
    finally:
        stream_tracer._remove_owned_sink(str(trace_path))

    rotated_path = tmp_path / "trace.jsonl.1"
    assert trace_path.exists()
    assert rotated_path.exists()
    for path in (trace_path, rotated_path):
        for line in path.read_text().splitlines():
            assert json.loads(line)["request_id"] == "req"


def test_repeated_build_emit_fn_reuses_single_owned_sink(tmp_path):
    trace_path = tmp_path / "trace.jsonl"
    sink_logger = logging.getLogger(stream_tracer._sink_logger_name(str(trace_path)))
    first_emitter = stream_tracer._build_emit_fn(True, str(trace_path), 1024)
    second_emitter = stream_tracer._build_emit_fn(True, str(trace_path), 1024)
    try:
        assert first_emitter is second_emitter
        assert len(sink_logger.handlers) == 1
        first_emitter("one")
        second_emitter("two")
    finally:
        stream_tracer._remove_owned_sink(str(trace_path))

    assert trace_path.read_text().splitlines() == ["one", "two"]


def test_rebuild_with_changed_max_bytes_replaces_sink_handler(tmp_path):
    trace_path = tmp_path / "trace.jsonl"
    sink_logger = logging.getLogger(stream_tracer._sink_logger_name(str(trace_path)))
    first_emitter = stream_tracer._build_emit_fn(True, str(trace_path), 1024)
    first_emitter("one")
    second_emitter = stream_tracer._build_emit_fn(True, str(trace_path), 2048)
    try:
        assert first_emitter is not second_emitter
        assert len(sink_logger.handlers) == 1
        second_emitter("two")
    finally:
        stream_tracer._remove_owned_sink(str(trace_path))

    assert trace_path.read_text().splitlines() == ["one", "two"]


def test_owned_sink_is_isolated_from_root_and_loguru_handlers(tmp_path):
    from loguru import logger as loguru_logger

    root_messages = []

    class _RootHandler(logging.Handler):
        def emit(self, record):
            root_messages.append(record.getMessage())

    root_handler = _RootHandler()
    root_logger = logging.getLogger()
    root_logger.addHandler(root_handler)
    loguru_messages = []
    loguru_sentinel_id = loguru_logger.add(lambda message: loguru_messages.append(message.record["message"]))
    trace_path = tmp_path / "trace.jsonl"
    try:
        emitter = stream_tracer._build_emit_fn(True, str(trace_path), 1024 * 1024)
        emitter("trace-only message")
        loguru_logger.info("unrelated loguru message")
        loguru_logger.complete()
    finally:
        stream_tracer._remove_owned_sink(str(trace_path))
        root_logger.removeHandler(root_handler)
        loguru_logger.remove(loguru_sentinel_id)

    assert trace_path.read_text().strip() == "trace-only message"
    assert root_messages == []
    assert "trace-only message" not in loguru_messages
    assert "unrelated loguru message" in loguru_messages
