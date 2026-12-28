"""Streaming load harness for the gateway admission and model-concurrency caps.

Drives the real proxy with concurrent SSE requests and reports client-visible
latency/error behavior plus sampled liveliness latency and admission metrics.
Supports multiple targets (per-pod URLs), per-target metrics scrapes, repeated
(cache-hit via warmup) or unique (cache-miss) prompts, explicit six-pod topology,
a required virtual key, complete SSE validation, and nonzero exit on thresholds.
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
TEN_K_TARGET: Final = 10_000
CACHE_HIT_METRIC: Final = "litellm_cache_hits_metric_total"
CACHE_MISS_METRIC: Final = "litellm_cache_misses_metric_total"
DONE_MARKER: Final = b"[" + b"DONE" + b"]"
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
    sse_events: int
    sse_complete: bool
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
    truncated_200: int
    http_errors: int
    error_responses: int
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
    topology: str
    pod_count: int
    cache_mode: str
    cache_hits: float | None
    cache_misses: float | None
    requests: int
    statuses: dict[str, int]
    errors: dict[str, int]
    truncated_200: int
    http_errors: int
    error_responses: int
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


@dataclass(slots=True)
class _SseParser:
    pending: bytes = b""
    payload_events: int = 0
    done: bool = False
    error: str | None = None

    def feed(self, chunk: bytes) -> None:
        combined = self.pending + chunk
        lines = combined.split(b"\n")
        self.pending = lines.pop()
        for raw in lines:
            self._handle_line(raw.removesuffix(b"\r"))

    def finish(self) -> None:
        if self.pending:
            self._handle_line(self.pending.removesuffix(b"\r"))
            self.pending = b""

    @property
    def complete(self) -> bool:
        return self.error is None and self.done and self.payload_events > 0

    def _handle_line(self, line: bytes) -> None:
        if self.error is not None or not line or line.startswith(b":"):
            return
        if not line.startswith(b"data:"):
            return
        payload = line[5:]
        if payload.startswith(b" "):
            payload = payload[1:]
        stripped = payload.strip()
        if not stripped:
            return
        if stripped == DONE_MARKER:
            self.done = True
            return
        self.payload_events += 1
        try:
            payload_json = json.loads(stripped.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self.error = f"malformed_sse: {type(exc).__name__}"
            return
        if isinstance(payload_json, dict) and payload_json.get("error"):
            self.error = "sse_error_event"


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
    parser = _SseParser()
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
                if status == 200:
                    parser.feed(chunk)
                elif len(error_body) < 8:
                    error_body.append(chunk)
            if status != 200:
                error = b"".join(error_body).decode("utf-8", errors="replace")[:400] or f"HTTP {status}"
    except (httpx.HTTPError, TimeoutError) as exc:
        error = f"{type(exc).__name__}: {exc}"
    if status == 200:
        parser.finish()
        if error is None:
            if parser.error is not None:
                error = parser.error
            elif not parser.done:
                error = "truncated_sse_stream"
            elif parser.payload_events == 0:
                error = "empty_sse_stream"
    ended = time.perf_counter()
    return StreamOutcome(
        target=target,
        status=status,
        started=started,
        first_chunk=first_chunk,
        ended=ended,
        chunks=chunks,
        bytes_read=bytes_read,
        sse_events=parser.payload_events,
        sse_complete=status == 200 and parser.complete and error is None,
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

    successful = [
        outcome for outcome in selected if outcome.status == 200 and outcome.sse_complete and outcome.error is None
    ]
    ttfbs = [(outcome.first_chunk - outcome.started) * 1000.0 for outcome in successful if outcome.first_chunk]
    durations = [(outcome.ended - outcome.started) * 1000.0 for outcome in successful]
    return TargetSummary(
        base_url="" if target is None else target,
        requests=len(selected),
        statuses=statuses,
        errors=errors,
        truncated_200=sum(1 for outcome in selected if outcome.status == 200 and not outcome.sse_complete),
        http_errors=sum(1 for outcome in selected if outcome.status != 200),
        error_responses=sum(1 for outcome in selected if outcome.error is not None),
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


def _metrics_delta(before: dict[str, float], after: dict[str, float]) -> dict[str, float]:
    return {key: after.get(key, 0.0) - before.get(key, 0.0) for key in sorted(set(after) | set(before))}


def _metric_delta(before: dict[str, float], after: dict[str, float], name: str) -> float | None:
    if name not in before and name not in after:
        return None
    return after.get(name, 0.0) - before.get(name, 0.0)


def _resolve_cache_mode(args: argparse.Namespace) -> str:
    if args.cache_mode == "hit":
        if args.prompt_mode != "repeated":
            raise SystemExit("--cache-mode hit requires --prompt-mode repeated")
        return "hit"
    if args.cache_mode == "miss":
        if args.prompt_mode != "unique":
            raise SystemExit("--cache-mode miss requires --prompt-mode unique")
        if args.warm_cache:
            raise SystemExit("--cache-mode miss cannot be combined with --warm-cache")
        return "miss"
    if args.prompt_mode == "unique":
        return "miss"
    if args.warm_cache:
        return "hit"
    return "repeated"


def _warm_cache_enabled(args: argparse.Namespace) -> bool:
    return bool(args.warm_cache) or args.cache_mode == "hit"


def _resolve_topology(args: argparse.Namespace, targets: tuple[str, ...]) -> tuple[str, int]:
    count = len(targets)
    if args.topology == "six-pod":
        if count != 6:
            raise SystemExit(f"--topology six-pod requires --base-urls with exactly 6 targets, got {count}")
        if len(set(targets)) != count:
            raise SystemExit("--topology six-pod requires 6 distinct pod URLs")
        topology = "six-pod"
    elif args.topology == "single-pod":
        if count != 1:
            raise SystemExit(f"--topology single-pod requires 1 target, got {count}")
        topology = "single-pod"
    else:
        topology = "six-pod" if count == 6 else "single-pod" if count == 1 else f"{count}-pod"
        if count == 6 and len(set(targets)) != count:
            raise SystemExit("six targets must be 6 distinct pod URLs")
    if max(args.requests, args.concurrency) >= TEN_K_TARGET and topology != "six-pod":
        raise SystemExit(
            "a 10,000-request/concurrency proof requires --topology six-pod with 6 distinct pod URLs; "
            "single-pod results cannot satisfy the 10k target"
        )
    return topology, count


def _require_virtual_key(args: argparse.Namespace) -> str:
    api_key: Final = args.api_key
    if not api_key or not api_key.strip():
        raise SystemExit("set --api-key or LITELLM_API_KEY to a virtual key")
    for env_name in ("LITELLM_MASTER_KEY", "MASTER_KEY"):
        master: Final = os.getenv(env_name)
        if master and api_key == master:
            raise SystemExit(f"refusing {env_name} as the benchmark key; pass a virtual key")
    return api_key


def _evaluate_thresholds(
    summary: Summary,
    *,
    max_http_error_rate: float,
    max_truncated_200: int,
    max_error_rate: float,
    max_liveness_failures: int,
) -> tuple[str, ...]:
    if summary.requests == 0:
        return ("no requests completed",)
    total: Final = summary.requests
    http_rate: Final = summary.http_errors / total
    error_rate: Final = summary.error_responses / total
    checks: Final = (
        (
            http_rate > max_http_error_rate,
            f"http error rate {http_rate:.4f} ({summary.http_errors}/{total}) exceeds {max_http_error_rate:.4f}",
        ),
        (
            summary.truncated_200 > max_truncated_200,
            f"truncated 200 responses {summary.truncated_200} exceeds {max_truncated_200}",
        ),
        (
            error_rate > max_error_rate,
            f"error response rate {error_rate:.4f} ({summary.error_responses}/{total}) exceeds {max_error_rate:.4f}",
        ),
        (
            summary.liveness_failures > max_liveness_failures,
            f"liveness failures {summary.liveness_failures} exceeds {max_liveness_failures}",
        ),
    )
    return tuple(message for failed, message in checks if failed)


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


async def _run(args: argparse.Namespace, api_key: str) -> Summary:
    targets = _resolve_targets(args)
    topology, pod_count = _resolve_topology(args, targets)
    cache_mode = _resolve_cache_mode(args)
    chat_urls = {target: target + "/v1/chat/completions" for target in targets}
    metrics_urls = _resolve_metrics_urls(args, targets)
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"}
    limits = httpx.Limits(
        max_connections=args.http_max_connections or max(1000, args.concurrency * 2),
        max_keepalive_connections=200,
    )
    samples: list[LivenessSample] = []
    metrics_before: dict[str, dict[str, float]] = {}
    metrics_after: dict[str, dict[str, float]] = {}

    async with httpx.AsyncClient(limits=limits) as client:
        if _warm_cache_enabled(args):
            warm_body = _request_body(args, 0)
            warmup: Final = await _stream_once(
                client, chat_urls[targets[0]], targets[0], headers, warm_body, args.timeout
            )
            if not warmup.sse_complete:
                raise SystemExit(f"cache warmup failed: status={warmup.status} error={warmup.error}")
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
    cache_hits: Final = _metric_delta(aggregate.metrics_before, aggregate.metrics_after, CACHE_HIT_METRIC)
    cache_misses: Final = _metric_delta(aggregate.metrics_before, aggregate.metrics_after, CACHE_MISS_METRIC)
    return Summary(
        targets=targets,
        topology=topology,
        pod_count=pod_count,
        cache_mode=cache_mode,
        cache_hits=cache_hits,
        cache_misses=cache_misses,
        requests=aggregate.requests,
        statuses=aggregate.statuses,
        errors=aggregate.errors,
        truncated_200=aggregate.truncated_200,
        http_errors=aggregate.http_errors,
        error_responses=aggregate.error_responses,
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
    parser.add_argument(
        "--api-key",
        default=os.getenv("LITELLM_API_KEY"),
        help="virtual key from --api-key or LITELLM_API_KEY; master keys are rejected",
    )
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--prompt", default=DEFAULT_PROMPT)
    parser.add_argument("--prompt-mode", choices=("repeated", "unique"), default="repeated")
    parser.add_argument(
        "--cache-mode",
        choices=("auto", "hit", "miss"),
        default="auto",
        help="cache-hit uses a repeated prompt plus warmup; cache-miss uses unique prompts",
    )
    parser.add_argument(
        "--topology",
        choices=("auto", "single-pod", "six-pod"),
        default="auto",
        help="six-pod requires 6 distinct --base-urls targets; 10k runs must be six-pod",
    )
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
        "--max-http-error-rate",
        type=float,
        default=0.0,
        help="fail when the non-200 response fraction exceeds this value",
    )
    parser.add_argument(
        "--max-truncated-200",
        type=int,
        default=0,
        help="fail when more than this many 200 responses lack a complete SSE stream",
    )
    parser.add_argument(
        "--max-error-rate",
        type=float,
        default=0.0,
        help="fail when the fraction of responses with any error exceeds this value",
    )
    parser.add_argument(
        "--max-liveness-failures",
        type=int,
        default=0,
        help="fail when more than this many liveness probes fail",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the resolved plan and payload size without sending traffic",
    )
    args = parser.parse_args()
    if args.warm_cache and args.prompt_mode != "repeated":
        parser.error("--warm-cache requires --prompt-mode repeated")
    if args.cache_mode == "hit" and args.prompt_mode != "repeated":
        parser.error("--cache-mode hit requires --prompt-mode repeated")
    if args.cache_mode == "miss":
        if args.prompt_mode != "unique":
            parser.error("--cache-mode miss requires --prompt-mode unique")
        if args.warm_cache:
            parser.error("--cache-mode miss cannot be combined with --warm-cache")
    if args.large_body_bytes < 0:
        parser.error("--large-body-bytes must be >= 0")
    if args.concurrency < 1 or args.requests < 1:
        parser.error("--concurrency and --requests must be >= 1")
    for name in ("max_http_error_rate", "max_error_rate"):
        value = getattr(args, name)
        if not 0.0 <= value <= 1.0:
            parser.error(f"--{name.replace('_', '-')} must be between 0 and 1")
    if args.max_truncated_200 < 0 or args.max_liveness_failures < 0:
        parser.error("threshold counts must be >= 0")
    return args


def _print_plan(args: argparse.Namespace) -> None:
    targets = _resolve_targets(args)
    topology, pod_count = _resolve_topology(args, targets)
    cache_mode = _resolve_cache_mode(args)
    metrics_urls = _resolve_metrics_urls(args, targets)
    body_bytes = len(_request_body(args, 0))
    plan = {
        "targets": targets,
        "topology": topology,
        "pod_count": pod_count,
        "metrics_urls": metrics_urls,
        "concurrency": args.concurrency,
        "requests": args.requests,
        "prompt_mode": args.prompt_mode,
        "cache_mode": cache_mode,
        "warm_cache": _warm_cache_enabled(args),
        "large_body_bytes": args.large_body_bytes,
        "request_body_bytes": body_bytes,
        "http_max_connections": args.http_max_connections or max(1000, args.concurrency * 2),
        "liveness_path": args.liveness_path,
        "max_http_error_rate": args.max_http_error_rate,
        "max_truncated_200": args.max_truncated_200,
        "max_error_rate": args.max_error_rate,
        "max_liveness_failures": args.max_liveness_failures,
        "dry_run": True,
    }
    print(json.dumps(plan, indent=2, sort_keys=True))  # noqa: T201  # CLI output


def main() -> None:
    args = _parse_args()
    if args.dry_run:
        _print_plan(args)
        return
    api_key = _require_virtual_key(args)
    summary = asyncio.run(_run(args, api_key))
    print(json.dumps(asdict(summary), indent=2, sort_keys=True))  # noqa: T201  # CLI output
    metrics_delta = _metrics_delta(summary.metrics_before, summary.metrics_after)
    print("metrics_delta:", json.dumps(metrics_delta, sort_keys=True))  # noqa: T201  # CLI output
    violations = _evaluate_thresholds(
        summary,
        max_http_error_rate=args.max_http_error_rate,
        max_truncated_200=args.max_truncated_200,
        max_error_rate=args.max_error_rate,
        max_liveness_failures=args.max_liveness_failures,
    )
    if violations:
        print("threshold_failures:", json.dumps(violations))  # noqa: T201  # CLI output
        raise SystemExit(1)


if __name__ == "__main__":
    main()
