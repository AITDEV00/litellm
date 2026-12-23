"""Stream tracer hardening tests: gap-only chunk recording, bounded gap history."""

import json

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
    monkeypatch.setattr(stream_tracer, "_RECORD_GAPS_EV", 500)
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


def test_zero_gap_threshold_never_records_every_chunk(monkeypatch):
    events = _enable(monkeypatch)
    monkeypatch.setattr(stream_tracer, "_RECORD_GAPS_EV", 0)
    now = _fake_clock(monkeypatch)

    tracer = stream_tracer.begin_trace(request_id="req", model="model", provider="provider", api_base="base")
    assert tracer is not None
    for _ in range(10):
        now[0] += 0.01
        tracer.record_chunk(chars=1)
    tracer.record_end("success")

    records = tuple(json.loads(event) for event in events)
    assert tuple(record["event"] for record in records) == ("start", "first_chunk", "end")
    assert records[2]["gap_histogram_ms"] == []


def test_large_gaps_are_recorded_and_bounded(monkeypatch):
    events = _enable(monkeypatch)
    monkeypatch.setattr(stream_tracer, "_RECORD_GAPS_EV", 500)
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
