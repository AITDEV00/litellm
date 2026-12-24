import json
import sys
from dataclasses import fields

import pytest

from litellm.litellm_core_utils import stream_tracer


def _enable(monkeypatch):
    monkeypatch.setattr(stream_tracer, "_ENABLED", True)
    events = []
    monkeypatch.setattr(stream_tracer, "_emit_fn", events.append)
    return events


def _fake_clock(monkeypatch, start=100.0):
    now = [start]

    def monotonic():
        return now[0]

    monkeypatch.setattr(stream_tracer.time, "monotonic", monotonic)
    return now


def test_disabled_stream_tracer_is_inert(monkeypatch):
    monkeypatch.setattr(stream_tracer, "_ENABLED", False)
    events = _enable(monkeypatch)
    monkeypatch.setattr(stream_tracer, "_ENABLED", False)
    assert stream_tracer.begin_trace(request_id="r", model="m", provider="p", api_base="b") is None
    assert stream_tracer.is_enabled() is False
    assert events == []


def test_healthy_multi_chunk_stream_only_emits_first_chunk_and_end(monkeypatch):
    events = _enable(monkeypatch)
    monkeypatch.setattr(stream_tracer, "_GAP_THRESHOLD_MS", 500)
    now = _fake_clock(monkeypatch)

    tracer = stream_tracer.begin_trace(request_id="req", model="model", provider="provider", api_base="base")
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
def test_zero_or_negative_gap_threshold_sentinel_disables_gap_events(monkeypatch, threshold):
    events = _enable(monkeypatch)
    monkeypatch.setattr(stream_tracer, "_GAP_THRESHOLD_MS", threshold)
    now = _fake_clock(monkeypatch)

    tracer = stream_tracer.begin_trace(request_id="req", model="model", provider="provider", api_base="base")
    assert tracer is not None
    for _ in range(10):
        now[0] += 1.0
        tracer.record_chunk(chars=1)
    tracer.record_end("success")

    records = tuple(json.loads(event) for event in events)
    assert tuple(record["event"] for record in records) == ("start", "first_chunk", "end")
    assert records[2]["gap_histogram_ms"] == []


def test_gap_below_threshold_is_not_recorded(monkeypatch):
    events = _enable(monkeypatch)
    monkeypatch.setattr(stream_tracer, "_GAP_THRESHOLD_MS", 500)
    now = _fake_clock(monkeypatch)

    tracer = stream_tracer.begin_trace(request_id="req", model="model", provider="provider", api_base="base")
    assert tracer is not None
    now[0] = 100.0
    tracer.record_chunk(chars=1)
    now[0] = 100.4
    tracer.record_chunk(chars=1)
    now[0] = 100.8
    tracer.record_chunk(chars=1)
    tracer.record_end("success")

    records = tuple(json.loads(event) for event in events)
    assert tuple(record["event"] for record in records) == ("start", "first_chunk", "end")
    assert records[2]["gap_histogram_ms"] == []


def test_gap_at_threshold_is_recorded_and_emitted(monkeypatch):
    events = _enable(monkeypatch)
    monkeypatch.setattr(stream_tracer, "_GAP_THRESHOLD_MS", 500)
    now = _fake_clock(monkeypatch)

    tracer = stream_tracer.begin_trace(request_id="req", model="model", provider="provider", api_base="base")
    assert tracer is not None
    now[0] = 100.5
    tracer.record_chunk(chars=1)
    now[0] = 101.0
    tracer.record_chunk(chars=1)
    tracer.record_end("success")

    records = tuple(json.loads(event) for event in events)
    assert tuple(record["event"] for record in records) == ("start", "first_chunk", "chunk", "end")
    gap_event = records[2]
    assert gap_event["since_prev_chunk_ms"] >= 500
    assert records[3]["gap_histogram_ms"] == [500]


def test_large_gaps_are_recorded_and_bounded(monkeypatch):
    events = _enable(monkeypatch)
    monkeypatch.setattr(stream_tracer, "_GAP_THRESHOLD_MS", 500)
    now = _fake_clock(monkeypatch)

    tracer = stream_tracer.begin_trace(request_id="req", model="model", provider="provider", api_base="base")
    assert tracer is not None
    for _ in range(100):
        now[0] += 0.6
        tracer.record_chunk(chars=1)
    tracer.record_end("success")

    records = tuple(json.loads(event) for event in events)
    gap_events = [record for record in records if record["event"] == "chunk"]
    assert gap_events
    assert all(record["since_prev_chunk_ms"] >= 500 for record in gap_events)
    histogram = records[-1]["gap_histogram_ms"]
    assert len(histogram) == stream_tracer._MAX_LARGE_GAPS
    assert histogram == sorted(histogram)
    assert all(gap >= 500 for gap in histogram)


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


def test_serialization_error_does_not_escape_into_stream(monkeypatch):
    events = _enable(monkeypatch)

    def _broken_record(_event):
        raise TypeError("cannot serialize")

    monkeypatch.setattr(stream_tracer, "_event_record", _broken_record)
    tracer = stream_tracer.begin_trace(request_id="req", model="model", provider="provider", api_base="base")
    assert tracer is not None
    tracer.record_chunk(chars=3)
    tracer.record_end("success")
    assert events == []


def test_emit_error_does_not_escape_into_stream(monkeypatch):
    monkeypatch.setattr(stream_tracer, "_ENABLED", True)

    def _broken_emit(_msg):
        raise RuntimeError("sink unavailable")

    monkeypatch.setattr(stream_tracer, "_emit_fn", _broken_emit)
    tracer = stream_tracer.begin_trace(request_id="req", model="model", provider="provider", api_base="base")
    assert tracer is not None
    tracer.record_chunk(chars=3)
    tracer.record_end("success")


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


def test_build_emit_fn_installs_sink_only_when_enabled():
    installed = []

    def _install(path, max_bytes):
        installed.append((path, max_bytes))
        return 7

    disabled_emitter = stream_tracer._build_emit_fn(False, "trace.jsonl", 1024, install_sink=_install)
    assert disabled_emitter is stream_tracer._noop_emit
    assert installed == []

    enabled_emitter = stream_tracer._build_emit_fn(True, "trace.jsonl", 1024, install_sink=_install)
    assert installed == [("trace.jsonl", 1024)]
    assert callable(enabled_emitter)


def test_owned_sink_preserves_unrelated_handlers_and_filters_messages(tmp_path):
    from loguru import logger

    had_default_handler = True
    try:
        logger.remove(0)
    except ValueError:
        had_default_handler = False
    received = []
    sentinel_id = logger.add(lambda message: received.append(message.record["message"]))
    trace_path = tmp_path / "trace.jsonl"
    owned_id = stream_tracer._install_owned_sink(str(trace_path), 1024 * 1024)
    try:
        logger.info("unrelated message")
        logger.bind(**{stream_tracer._STREAM_TRACE_SINK_KEY: True}).info("trace-only message")
        logger.complete()
        assert "unrelated message" in received
        contents = trace_path.read_text()
        assert "trace-only message" in contents
        assert "unrelated message" not in contents
    finally:
        logger.remove(owned_id)
        logger.remove(sentinel_id)
        if had_default_handler:
            logger.add(sys.stderr)
