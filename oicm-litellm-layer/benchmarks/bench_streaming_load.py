"""Streaming load harness for the gateway admission and model-concurrency caps.

Drives the real proxy with concurrent SSE requests and reports client-visible
latency/error behavior plus sampled liveliness latency and admission metrics.
Supports multiple targets (per-pod URLs), per-target metrics scrapes, repeated
(cache-enabled) or unique prompts, optional cache warmup, and large-body payloads.
The harness is read-only: it never calls admin, flush, or mutation endpoints.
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
DEFAULT_LIVENESS_PATH: Final = "/health/liveliness"
METRIC_PREFIXES: Final = (
    "litellm_admission_",
    "litellm_in_flight_requests",
    "litellm_cache_",
    "litellm_request_",
    "litellm_redis_",
    "litellm_postgres_",
    "litellm_db_",
    "litellm_collector_",
    "litellm_proxy_",
    "process_resident_memory_bytes",
    "process_cpu_seconds_total",
)


@dataclass(frozen=True, slots=True)
class StreamOutcome:
    target: str
    status: int
    started: float
    first_chunk: float | None
    ended: float
    chunks: int
    bytes_read: int
    error: str | None


@dataclass(frozen=True, slots=True)
class LivenessSample:
    target: str
    status: int
    duration_ms: float
    error: str | None


@dataclass(frozen=True, slots=True)
class TargetSummary:
    base_url: str
    requests: int
    statuses: dict[str, int]
    errors: dict[str, int]
    ttfb_ms_p50: float | None
    ttfb_ms_p95: float | None
    duration_ms_p50: float | None
    duration_ms_p95: float | None
    chunks_p50: float | None
    bytes_p50: float | None
    metrics_before: dict[str, float]
    metrics_after: dict[str, float]


@dataclass(frozen=True, slots=True)
class Summary:
    targets: tuple[str, ...]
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
    per_target: tuple[TargetSummary, ...]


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


async def _scrape_all_targets(
    client: httpx.AsyncClient,
    metrics_urls: dict[str, str | None],
    headers: dict[str, str],
) -> dict[str, dict[str, float]]:
    return {
        target: await _scrape_metrics(client, url, headers)
        for target, url in metrics_urls.items()
    }


def _next_target(targets: tuple[str, ...], index: int) -> str:
    return targets[index % len(targets)]


def _large_body_content(size: int, index: int | None) -> str:
    marker = f"load-{index if index is not None else 'shared'} "
    if size <= len(marker):
        return marker[:size]
    return marker + ("x" * (size - len(marker)))


def _request_body(args: argparse.Namespace, index: int) -> bytes:
    prompt = args.prompt
    if args.prompt_mode == "unique":
        prompt = f"{prompt} [request {index}]"
    content = prompt
    if args.large_body_bytes > 0:
        unique_index = index if args.prompt_mode == "unique" else None
        content = _large_body_content(args.large_body_bytes, unique_index)
    payload: dict[str, object] = {
        "model": args.model,
        "messages": [{"role": "user", "content": content}],
        "max_tokens": args.max_tokens,
        "temperature": args.temperature,
        "stream": True,
    }
    return json.dumps(payload, separators=(",", ":")).encode("utf-8")


async def _stream_once(
    client: httpx.AsyncClient,
    url: str,
    target: str,
    headers: dict[str, str],
    body: bytes,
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
        async with client.stream("POST", url, headers=headers, content=body, timeout=timeout) as response:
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
        target=target,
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
    targets: tuple[str, ...],
    path: str,
    timeout: float,
    stop: asyncio.Event,
    interval: float,
    samples: list[LivenessSample],
) -> None:
    sample_index = 0
    while not stop.is_set():
        target = _next_target(targets, sample_index)
        url = target.rstrip("/") + path
        started = time.perf_counter()
        try:
            response = await client.get(url, timeout=timeout)
            samples.append(
                LivenessSample(
                    target=target,
                    status=response.status_code,
                    duration_ms=(time.perf_counter() - started) * 1000.0,
                    error=None,
                )
            )
        except httpx.HTTPError as exc:
            samples.append(
                LivenessSample(
                    target=target,
                    status=0,
                    duration_ms=(time.perf_counter() - started) * 1000.0,
                    error=f"{type(exc).__name__}: {exc}",
                )
            )
        sample_index += 1
        await asyncio.sleep(interval)


def _summarize_outcomes(
    outcomes: list[StreamOutcome],
    *,
    target: str | None,
    metrics_before: dict[str, float],
    metrics_after: dict[str, float],
) -> TargetSummary:
    selected = [outcome for outcome in outcomes if target is None or outcome.target == target]
    statuses: dict[str, int] = {}
    errors: dict[str, int] = {}
    for outcome in selected:
        key = str(outcome.status)
        statuses[key] = statuses.get(key, 0) + 1
        if outcome.error:
            error_key = outcome.error.split(":", 1)[0]
            errors[error_key] = errors.get(error_key, 0) + 1

    successful = [outcome for outcome in selected if outcome.status == 200]
    ttfbs = [(outcome.first_chunk - outcome.started) * 1000.0 for outcome in successful if outcome.first_chunk]
    durations = [(outcome.ended - outcome.started) * 1000.0 for outcome in successful]
    return TargetSummary(
        base_url="" if target is None else target,
        requests=len(selected),
        statuses=statuses,
        errors=errors,
        ttfb_ms_p50=_percentile(ttfbs, 0.50),
        ttfb_ms_p95=_percentile(ttfbs, 0.95),
        duration_ms_p50=_percentile(durations, 0.50),
        duration_ms_p95=_percentile(durations, 0.95),
        chunks_p50=_percentile([float(o.chunks) for o in successful], 0.50),
        bytes_p50=_percentile([float(o.bytes_read) for o in successful], 0.50),
        metrics_before=metrics_before,
        metrics_after=metrics_after,
    )


def _merge_metrics(per_target: dict[str, dict[str, float]]) -> dict[str, float]:
    merged: dict[str, float] = {}
    for metrics in per_target.values():
        for key, value in metrics.items():
            merged[key] = merged.get(key, 0.0) + value
    return merged


def _resolve_targets(args: argparse.Namespace) -> tuple[str, ...]:
    raw = args.base_urls if args.base_urls is not None else args.base_url
    targets = tuple(part.strip().rstrip("/") for part in raw.split(",") if part.strip())
    if not targets:
        raise SystemExit("--base-url/--base-urls resolved to no targets")
    return targets


def _resolve_metrics_urls(
    args: argparse.Namespace,
    targets: tuple[str, ...],
) -> dict[str, str | None]:
    if args.no_metrics:
        return {target: None for target in targets}
    if args.metrics_urls is not None:
        urls = tuple(part.strip() for part in args.metrics_urls.split(",") if part.strip())
        if len(urls) != len(targets):
            raise SystemExit(
                f"--metrics-urls has {len(urls)} entries but there are {len(targets)} targets; "
                "provide one URL per target or omit --metrics-urls"
            )
        return {target: url for target, url in zip(targets, urls, strict=True)}
    if args.metrics_url is not None:
        return {target: args.metrics_url for target in targets}
    return {target: target + "/metrics/" for target in targets}


async def _run(args: argparse.Namespace) -> Summary:
    targets = _resolve_targets(args)
    chat_urls = {target: target + "/v1/chat/completions" for target in targets}
    metrics_urls = _resolve_metrics_urls(args, targets)
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {args.api_key}"}
    limits = httpx.Limits(
        max_connections=args.http_max_connections or max(1000, args.concurrency * 2),
        max_keepalive_connections=200,
    )
    samples: list[LivenessSample] = []
    metrics_before: dict[str, dict[str, float]] = {}
    metrics_after: dict[str, dict[str, float]] = {}

    async with httpx.AsyncClient(limits=limits) as client:
        if args.warm_cache:
            warm_body = _request_body(args, 0)
            await _stream_once(client, chat_urls[targets[0]], targets[0], headers, warm_body, args.timeout)
        metrics_before = await _scrape_all_targets(client, metrics_urls, headers)
        stop = asyncio.Event()
        liveness_task = asyncio.create_task(
            _sample_liveness(
                client,
                targets,
                args.liveness_path,
                args.liveness_timeout,
                stop,
                args.liveness_interval,
                samples,
            )
        )
        wall_start = time.perf_counter()
        semaphore = asyncio.Semaphore(args.concurrency)
        outcomes: list[StreamOutcome] = []
        shared_body = _request_body(args, 0) if args.prompt_mode == "repeated" else None

        async def _bounded_request(index: int) -> None:
            async with semaphore:
                target = _next_target(targets, index)
                body = shared_body if shared_body is not None else _request_body(args, index)
                outcomes.append(await _stream_once(client, chat_urls[target], target, headers, body, args.timeout))

        await asyncio.gather(*(_bounded_request(index) for index in range(args.requests)))
        wall_seconds = time.perf_counter() - wall_start
        stop.set()
        await liveness_task
        metrics_after = await _scrape_all_targets(client, metrics_urls, headers)

    per_target = tuple(
        _summarize_outcomes(
            outcomes,
            target=target,
            metrics_before=metrics_before.get(target, {}),
            metrics_after=metrics_after.get(target, {}),
        )
        for target in targets
    )
    aggregate = _summarize_outcomes(
        outcomes,
        target=None,
        metrics_before=_merge_metrics(metrics_before),
        metrics_after=_merge_metrics(metrics_after),
    )
    liveness_durations = [sample.duration_ms for sample in samples]
    return Summary(
        targets=targets,
        requests=aggregate.requests,
        statuses=aggregate.statuses,
        errors=aggregate.errors,
        ttfb_ms_p50=aggregate.ttfb_ms_p50,
        ttfb_ms_p95=aggregate.ttfb_ms_p95,
        duration_ms_p50=aggregate.duration_ms_p50,
        duration_ms_p95=aggregate.duration_ms_p95,
        chunks_p50=aggregate.chunks_p50,
        bytes_p50=aggregate.bytes_p50,
        wall_seconds=wall_seconds,
        liveness_samples=len(samples),
        liveness_max_ms=max(liveness_durations) if liveness_durations else None,
        liveness_failures=sum(1 for sample in samples if sample.status != 200),
        metrics_before=aggregate.metrics_before,
        metrics_after=aggregate.metrics_after,
        per_target=per_target,
    )


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL, help="single target base URL")
    parser.add_argument(
        "--base-urls",
        default=None,
        help="comma-separated target base URLs for multi-pod runs; overrides --base-url",
    )
    parser.add_argument("--api-key", default=os.getenv("LITELLM_API_KEY") or os.getenv("LITELLM_MASTER_KEY"))
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--prompt", default=DEFAULT_PROMPT)
    parser.add_argument("--prompt-mode", choices=("repeated", "unique"), default="repeated")
    parser.add_argument(
        "--warm-cache",
        action="store_true",
        help="send one warmup request with the repeated prompt before measuring (cache-hit mode)",
    )
    parser.add_argument(
        "--large-body-bytes",
        type=int,
        default=0,
        help="size of the user message content in bytes; 0 keeps the default prompt (large-body mode)",
    )
    parser.add_argument("--max-tokens", type=int, default=128)
    parser.add_argument("--temperature", type=float, default=0.0)
    parser.add_argument("--concurrency", type=int, default=32)
    parser.add_argument("--requests", type=int, default=32)
    parser.add_argument("--timeout", type=float, default=120.0)
    parser.add_argument("--http-max-connections", type=int, default=0)
    parser.add_argument("--liveness-path", default=DEFAULT_LIVENESS_PATH)
    parser.add_argument("--liveness-timeout", type=float, default=5.0)
    parser.add_argument("--liveness-interval", type=float, default=0.5)
    parser.add_argument(
        "--metrics-url",
        default=None,
        help="single metrics URL shared by every target",
    )
    parser.add_argument(
        "--metrics-urls",
        default=None,
        help="comma-separated metrics URLs, one per target (e.g. per-pod port 4001)",
    )
    parser.add_argument("--no-metrics", action="store_true", help="skip metrics scraping")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the resolved plan and payload size without sending traffic",
    )
    args = parser.parse_args()
    if args.warm_cache and args.prompt_mode != "repeated":
        parser.error("--warm-cache requires --prompt-mode repeated")
    if args.large_body_bytes < 0:
        parser.error("--large-body-bytes must be >= 0")
    if args.concurrency < 1 or args.requests < 1:
        parser.error("--concurrency and --requests must be >= 1")
    return args


def _print_plan(args: argparse.Namespace) -> None:
    targets = _resolve_targets(args)
    metrics_urls = _resolve_metrics_urls(args, targets)
    body_bytes = len(_request_body(args, 0))
    plan = {
        "targets": targets,
        "metrics_urls": metrics_urls,
        "concurrency": args.concurrency,
        "requests": args.requests,
        "prompt_mode": args.prompt_mode,
        "warm_cache": args.warm_cache,
        "large_body_bytes": args.large_body_bytes,
        "request_body_bytes": body_bytes,
        "http_max_connections": args.http_max_connections or max(1000, args.concurrency * 2),
        "liveness_path": args.liveness_path,
        "dry_run": True,
    }
    print(json.dumps(plan, indent=2, sort_keys=True))  # noqa: T201  # CLI output


def main() -> None:
    args = _parse_args()
    if args.dry_run:
        _print_plan(args)
        return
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
