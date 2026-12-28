"""Focused tests for the hardened streaming load harness."""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import sys
from pathlib import Path
from typing import Final

import httpx
import pytest

_LAYER_ROOT: Final = Path(__file__).resolve().parents[2]
_BENCH_PATH: Final = _LAYER_ROOT / "benchmarks" / "bench_streaming_load.py"
_SPEC: Final = importlib.util.spec_from_file_location("bench_streaming_load", _BENCH_PATH)
assert _SPEC is not None and _SPEC.loader is not None
bench = importlib.util.module_from_spec(_SPEC)
sys.modules["bench_streaming_load"] = bench
_SPEC.loader.exec_module(bench)

_DONE: Final = b"[" + b"DONE" + b"]"


def _sse_body(*events: bytes, done: bool = True) -> bytes:
    body = b"".join(b"data: " + event + b"\n\n" for event in events)
    if done:
        body += b"data: " + _DONE + b"\n\n"
    return body


def _outcome(*, status: int, sse_complete: bool, error: str | None, started: float = 0.0) -> object:
    return bench.StreamOutcome(
        target="http://pod",
        status=status,
        started=started,
        first_chunk=started + 0.01 if sse_complete else None,
        ended=started + 0.02,
        chunks=1,
        bytes_read=10,
        sse_events=1 if sse_complete else 0,
        sse_complete=sse_complete,
        error=error,
    )


def _summary(*, requests: int, http_errors: int, truncated_200: int, error_responses: int, liveness_failures: int = 0):
    return bench.Summary(
        targets=("http://pod",),
        topology="single-pod",
        pod_count=1,
        cache_mode="miss",
        cache_hits=None,
        cache_misses=None,
        requests=requests,
        statuses={},
        errors={},
        truncated_200=truncated_200,
        http_errors=http_errors,
        error_responses=error_responses,
        ttfb_ms_p50=None,
        ttfb_ms_p95=None,
        duration_ms_p50=None,
        duration_ms_p95=None,
        chunks_p50=None,
        bytes_p50=None,
        wall_seconds=0.1,
        liveness_samples=0,
        liveness_max_ms=None,
        liveness_failures=liveness_failures,
        metrics_before={},
        metrics_after={},
        per_target=(),
    )


def test_sse_parser_accepts_split_complete_stream():
    parser: Final = bench._SseParser()
    body: Final = _sse_body(b'{"choices":[{"delta":{"content":"hi"}}]}', b'{"choices":[]}')
    for index in range(0, len(body), 7):
        parser.feed(body[index : index + 7])
    parser.finish()

    assert parser.complete is True
    assert parser.payload_events == 2
    assert parser.error is None


def test_sse_parser_rejects_truncated_and_malformed_streams():
    truncated: Final = bench._SseParser()
    truncated.feed(_sse_body(b'{"choices":[]}', done=False))
    truncated.finish()
    assert truncated.complete is False
    assert truncated.done is False

    malformed: Final = bench._SseParser()
    malformed.feed(b"data: {not-json\n\n")
    malformed.finish()
    assert malformed.complete is False
    assert malformed.error is not None and malformed.error.startswith("malformed_sse")

    error_event: Final = bench._SseParser()
    error_event.feed(_sse_body(b'{"error":{"message":"upstream failed"}}'))
    error_event.finish()
    assert error_event.complete is False
    assert error_event.error == "sse_error_event"


class _ChunkStream(httpx.AsyncByteStream):
    def __init__(self, content: bytes, chunk_size: int = 8) -> None:
        self._content = content
        self._chunk_size = chunk_size

    async def __aiter__(self):
        for index in range(0, len(self._content), self._chunk_size):
            yield self._content[index : index + self._chunk_size]


def test_stream_once_requires_complete_200_sse_and_counts_non_200():
    async def run(content: bytes, status: int = 200) -> object:
        transport: Final = httpx.MockTransport(
            lambda _request: httpx.Response(status, stream=_ChunkStream(content))
        )
        async with httpx.AsyncClient(transport=transport) as client:
            return await bench._stream_once(client, "http://pod/v1/chat/completions", "http://pod", {}, b"{}", 5.0)

    complete: Final = asyncio.run(run(_sse_body(b'{"choices":[]}')))
    assert complete.status == 200
    assert complete.sse_complete is True
    assert complete.sse_events == 1
    assert complete.error is None

    truncated: Final = asyncio.run(run(_sse_body(b'{"choices":[]}', done=False)))
    assert truncated.status == 200
    assert truncated.sse_complete is False
    assert truncated.error == "truncated_sse_stream"

    http_error: Final = asyncio.run(run(b'{"error":"overloaded"}', status=503))
    assert http_error.status == 503
    assert http_error.sse_complete is False
    assert http_error.error is not None and "overloaded" in http_error.error


def test_summary_counts_truncated_200_and_http_errors():
    outcomes: Final = [
        _outcome(status=200, sse_complete=True, error=None, started=0.0),
        _outcome(status=200, sse_complete=False, error="truncated_sse_stream", started=1.0),
        _outcome(status=503, sse_complete=False, error="HTTP 503", started=2.0),
    ]
    summary: Final = bench._summarize_outcomes(
        outcomes, target=None, metrics_before={}, metrics_after={}
    )

    assert summary.requests == 3
    assert summary.statuses == {"200": 2, "503": 1}
    assert summary.truncated_200 == 1
    assert summary.http_errors == 1
    assert summary.error_responses == 2
    assert summary.chunks_p50 == 1.0


def test_thresholds_fail_on_http_truncated_error_and_liveness():
    clean: Final = _summary(requests=10, http_errors=0, truncated_200=0, error_responses=0)
    assert bench._evaluate_thresholds(
        clean, max_http_error_rate=0.0, max_truncated_200=0, max_error_rate=0.0, max_liveness_failures=0
    ) == ()

    broken: Final = _summary(
        requests=10, http_errors=2, truncated_200=3, error_responses=4, liveness_failures=1
    )
    violations: Final = bench._evaluate_thresholds(
        broken, max_http_error_rate=0.0, max_truncated_200=0, max_error_rate=0.0, max_liveness_failures=0
    )
    assert len(violations) == 4
    assert any("http error rate" in violation for violation in violations)
    assert any("truncated 200" in violation for violation in violations)
    assert any("error response rate" in violation for violation in violations)
    assert any("liveness failures" in violation for violation in violations)

    assert bench._evaluate_thresholds(
        broken, max_http_error_rate=0.2, max_truncated_200=3, max_error_rate=0.4, max_liveness_failures=1
    ) == ()


def test_metric_delta_reports_cache_hit_and_miss_deltas():
    before: Final = {
        bench.CACHE_HIT_METRIC: 2.0,
        bench.CACHE_MISS_METRIC: 5.0,
        "litellm_admission_queued_requests": 1.0,
    }
    after: Final = {
        bench.CACHE_HIT_METRIC: 12.0,
        bench.CACHE_MISS_METRIC: 5.0,
        "litellm_admission_queued_requests": 3.0,
    }
    assert bench._metric_delta(before, after, bench.CACHE_HIT_METRIC) == 10.0
    assert bench._metric_delta(before, after, bench.CACHE_MISS_METRIC) == 0.0
    assert bench._metric_delta(before, after, "litellm_absent_metric") is None
    assert bench._metrics_delta(before, after) == {
        bench.CACHE_HIT_METRIC: 10.0,
        bench.CACHE_MISS_METRIC: 0.0,
        "litellm_admission_queued_requests": 2.0,
    }


def test_require_virtual_key_rejects_missing_and_master(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("LITELLM_MASTER_KEY", "sk-master")
    with pytest.raises(SystemExit):
        bench._require_virtual_key(argparse.Namespace(api_key=None))
    with pytest.raises(SystemExit):
        bench._require_virtual_key(argparse.Namespace(api_key="sk-master"))
    assert bench._require_virtual_key(argparse.Namespace(api_key="sk-virtual")) == "sk-virtual"


def test_topology_requires_six_distinct_targets_and_blocks_single_pod_10k():
    six_urls: Final = tuple(f"http://127.0.0.1:{14000 + index}" for index in range(6))
    six_args: Final = argparse.Namespace(topology="six-pod", requests=32, concurrency=32)
    assert bench._resolve_topology(six_args, six_urls) == ("six-pod", 6)

    with pytest.raises(SystemExit):
        bench._resolve_topology(six_args, six_urls[:5])
    with pytest.raises(SystemExit):
        bench._resolve_topology(six_args, (six_urls[0],) * 6)

    single_args: Final = argparse.Namespace(topology="single-pod", requests=10_000, concurrency=10_000)
    with pytest.raises(SystemExit):
        bench._resolve_topology(single_args, (six_urls[0],))
    assert bench._resolve_topology(argparse.Namespace(topology="auto", requests=1, concurrency=1), six_urls) == (
        "six-pod",
        6,
    )


def test_cache_modes_select_hit_and_miss_behavior():
    hit: Final = argparse.Namespace(cache_mode="hit", prompt_mode="repeated", warm_cache=False)
    assert bench._resolve_cache_mode(hit) == "hit"
    assert bench._warm_cache_enabled(hit) is True

    miss: Final = argparse.Namespace(cache_mode="miss", prompt_mode="unique", warm_cache=False)
    assert bench._resolve_cache_mode(miss) == "miss"
    assert bench._warm_cache_enabled(miss) is False

    derived_miss: Final = argparse.Namespace(cache_mode="auto", prompt_mode="unique", warm_cache=False)
    assert bench._resolve_cache_mode(derived_miss) == "miss"

    with pytest.raises(SystemExit):
        bench._resolve_cache_mode(argparse.Namespace(cache_mode="hit", prompt_mode="unique", warm_cache=False))


def test_main_exits_nonzero_on_threshold_violations(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
):
    monkeypatch.setattr(
        sys,
        "argv",
        ["bench_streaming_load.py", "--api-key", "sk-virtual", "--no-metrics"],
    )
    broken: Final = _summary(
        requests=10, http_errors=1, truncated_200=1, error_responses=2
    )

    async def fake_run(_args: argparse.Namespace, _api_key: str):
        return broken

    monkeypatch.setattr(bench, "_run", fake_run)
    with pytest.raises(SystemExit) as exc_info:
        bench.main()
    assert exc_info.value.code == 1
    assert "threshold_failures" in capsys.readouterr().out


def test_dry_run_plan_reports_six_pod_hit_topology(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
):
    urls: Final = ",".join(f"http://127.0.0.1:{14000 + index}" for index in range(6))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "bench_streaming_load.py",
            "--base-urls",
            urls,
            "--topology",
            "six-pod",
            "--cache-mode",
            "hit",
            "--dry-run",
        ],
    )
    args: Final = bench._parse_args()
    bench._print_plan(args)
    plan: Final = json.loads(capsys.readouterr().out)

    assert plan["topology"] == "six-pod"
    assert plan["pod_count"] == 6
    assert plan["cache_mode"] == "hit"
    assert plan["warm_cache"] is True
