"""Streaming load harness for the gateway admission and model-concurrency caps.

Drives the real proxy with concurrent SSE requests and reports client-visible
latency/error behavior plus sampled liveliness latency and admission metrics.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
from dataclasses import asdict, dataclass
from typing import Final

import httpx

DEFAULT_BASE_URL: Final = "http://127.0.0.1:14001"
DEFAULT_MODEL: Final = "deepseek-ai/DeepSeek-V4.1-Flash"
DEFAULT_PROMPT: Final = "Count from 1 to 200, one number per line."
METRIC_PREFIXES: Final = (
    "litellm_admission_admitted_requests",
    "litellm_admission_queued_requests",
    "litellm_admission_rejected_requests_total",
    "litellm_in_flight_requests",
    "litellm_cache_writes_skipped_total",
)


@dataclass(frozen=True, slots=True)
class StreamOutcome:
    status: int
    started: float
    first_chunk: float | None
    ended: float
    chunks: int
    bytes_read: int
    error: str | None


@dataclass(frozen=True, slots=True)
class LivenessSample:
    status: int
    duration_ms: float
    error: str | None


@dataclass(frozen=True, slots=True)
class Summary:
    requests: int
    statuses: dict[str, int]
    errors: dict[str, int]
    ttfb_ms_p50: float | None
    ttfb_ms_p95: float | None
    duration_ms_p50: float | None
    duration_ms_p95: float | None
    chunks_p50: float | None
    bytes_p50: float | None
    wall_seconds: float
    liveness_samples: int
    liveness_max_ms: float | None
    liveness_failures: int
    metrics_before: dict[str, float]
    metrics_after: dict[str, float]


def _percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, int(len(ordered) * fraction))
    return ordered[index]


def _parse_metric_totals(body: str) -> dict[str, float]:
    totals: dict[str, float] = {}
    for line in body.splitlines():
        if not line or line.startswith("#"):
            continue
        name = line.split("{", 1)[0].split(" ", 1)[0]
        if not any(name.startswith(prefix) for prefix in METRIC_PREFIXES):
            continue
        try:
            value = float(line.rsplit(" ", 1)[1])
        except (IndexError, ValueError):
            continue
        totals[name] = totals.get(name, 0.0) + value
    return totals


async def _scrape_metrics(client: httpx.AsyncClient, url: str | None, headers: dict[str, str]) -> dict[str, float]:
    if url is None:
        return {}
    try:
        response = await client.get(url, headers=headers, timeout=15.0)
        if response.status_code != 200:
            return {"scrape_error": float(response.status_code)}
        return _parse_metric_totals(response.text)
    except httpx.HTTPError:
        return {"scrape_error": 1.0}


async def _stream_once(
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
    payload: dict[str, object],
    timeout: float,
) -> StreamOutcome:
    started = time.perf_counter()
    first_chunk: float | None = None
    chunks = 0
    bytes_read = 0
    status = 0
    error: str | None = None
    error_body: list[bytes] = []
    try:
        async with client.stream("POST", url, headers=headers, json=payload, timeout=timeout) as response:
            status = response.status_code
            async for chunk in response.aiter_raw():
                if not chunk:
                    continue
                if first_chunk is None:
                    first_chunk = time.perf_counter()
                chunks += 1
                bytes_read += len(chunk)
                if status != 200 and len(error_body) < 8:
                    error_body.append(chunk)
            if status != 200:
                error = b"".join(error_body).decode("utf-8", errors="replace")[:400] or f"HTTP {status}"
    except (httpx.HTTPError, TimeoutError) as exc:
        error = f"{type(exc).__name__}: {exc}"
    ended = time.perf_counter()
    return StreamOutcome(
        status=status,
        started=started,
        first_chunk=first_chunk,
        ended=ended,
        chunks=chunks,
        bytes_read=bytes_read,
        error=error,
    )


async def _sample_liveness(
    client: httpx.AsyncClient,
    base_url: str,
    stop: asyncio.Event,
    interval: float,
    samples: list[LivenessSample],
) -> None:
    url = base_url.rstrip("/") + "/health/liveliness"
    while not stop.is_set():
        started = time.perf_counter()
        try:
            response = await client.get(url, timeout=5.0)
            samples.append(
                LivenessSample(
                    status=response.status_code,
                    duration_ms=(time.perf_counter() - started) * 1000.0,
                    error=None,
                )
            )
        except httpx.HTTPError as exc:
            samples.append(
                LivenessSample(
                    status=0,
                    duration_ms=(time.perf_counter() - started) * 1000.0,
                    error=f"{type(exc).__name__}: {exc}",
                )
            )
        await asyncio.sleep(interval)


async def _run(args: argparse.Namespace) -> Summary:
    base_url = args.base_url.rstrip("/")
    chat_url = base_url + "/v1/chat/completions"
    metrics_url = args.metrics_url or (base_url + "/metrics/")
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {args.api_key}"}
    payload: dict[str, object] = {
        "model": args.model,
        "messages": [{"role": "user", "content": args.prompt}],
        "max_tokens": args.max_tokens,
        "temperature": args.temperature,
        "stream": True,
    }
    limits = httpx.Limits(max_connections=max(1000, args.concurrency * 2), max_keepalive_connections=200)
    samples: list[LivenessSample] = []
    metrics_before: dict[str, float] = {}
    metrics_after: dict[str, float] = {}

    async with httpx.AsyncClient(limits=limits) as client:
        metrics_before = await _scrape_metrics(client, metrics_url, headers)
        stop = asyncio.Event()
        liveness_task = asyncio.create_task(_sample_liveness(client, base_url, stop, args.liveness_interval, samples))
        wall_start = time.perf_counter()
        semaphore = asyncio.Semaphore(args.concurrency)
        outcomes: list[StreamOutcome] = []

        async def _bounded_request() -> None:
            async with semaphore:
                outcomes.append(await _stream_once(client, chat_url, headers, payload, args.timeout))

        await asyncio.gather(*(_bounded_request() for _ in range(args.requests)))
        wall_seconds = time.perf_counter() - wall_start
        stop.set()
        await liveness_task
        metrics_after = await _scrape_metrics(client, metrics_url, headers)

    statuses: dict[str, int] = {}
    errors: dict[str, int] = {}
    for outcome in outcomes:
        key = str(outcome.status)
        statuses[key] = statuses.get(key, 0) + 1
        if outcome.error:
            error_key = outcome.error.split(":", 1)[0]
            errors[error_key] = errors.get(error_key, 0) + 1

    successful = [outcome for outcome in outcomes if outcome.status == 200]
    ttfbs = [(outcome.first_chunk - outcome.started) * 1000.0 for outcome in successful if outcome.first_chunk]
    durations = [(outcome.ended - outcome.started) * 1000.0 for outcome in successful]
    liveness_durations = [sample.duration_ms for sample in samples]
    return Summary(
        requests=len(outcomes),
        statuses=statuses,
        errors=errors,
        ttfb_ms_p50=_percentile(ttfbs, 0.50),
        ttfb_ms_p95=_percentile(ttfbs, 0.95),
        duration_ms_p50=_percentile(durations, 0.50),
        duration_ms_p95=_percentile(durations, 0.95),
        chunks_p50=_percentile([float(o.chunks) for o in successful], 0.50),
        bytes_p50=_percentile([float(o.bytes_read) for o in successful], 0.50),
        wall_seconds=wall_seconds,
        liveness_samples=len(samples),
        liveness_max_ms=max(liveness_durations) if liveness_durations else None,
        liveness_failures=sum(1 for sample in samples if sample.status != 200),
        metrics_before=metrics_before,
        metrics_after=metrics_after,
    )


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--api-key", default=os.getenv("LITELLM_API_KEY") or os.getenv("LITELLM_MASTER_KEY"))
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--prompt", default=DEFAULT_PROMPT)
    parser.add_argument("--max-tokens", type=int, default=128)
    parser.add_argument("--temperature", type=float, default=0.0)
    parser.add_argument("--concurrency", type=int, default=32)
    parser.add_argument("--requests", type=int, default=32)
    parser.add_argument("--timeout", type=float, default=120.0)
    parser.add_argument("--liveness-interval", type=float, default=0.5)
    parser.add_argument("--metrics-url", default=None)
    return parser.parse_args()


def main() -> None:
    args = _parse_args()
    if not args.api_key:
        raise SystemExit("set --api-key or LITELLM_API_KEY/LITELLM_MASTER_KEY")
    summary = asyncio.run(_run(args))
    print(json.dumps(asdict(summary), indent=2, sort_keys=True))  # noqa: T201  # CLI output
    metrics_delta = {
        key: summary.metrics_after.get(key, 0.0) - summary.metrics_before.get(key, 0.0)
        for key in sorted(set(summary.metrics_after) | set(summary.metrics_before))
    }
    print("metrics_delta:", json.dumps(metrics_delta, sort_keys=True))  # noqa: T201  # CLI output


if __name__ == "__main__":
    main()
