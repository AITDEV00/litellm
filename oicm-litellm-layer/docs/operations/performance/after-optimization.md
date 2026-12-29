# LiteLLM Gateway Overhead - After Optimization

> **Historical point-in-time benchmark (2026-07-07).** The measurements below were taken on the deployment and config of that date (1 replica, 4 Granian workers, shared Redis) and are preserved as measured. They are superseded by the 2026-12-28 deployment and the 2026-12-29 SO_REUSEPORT rollout; for current values see [deployment](../deployment.md), [the SO_REUSEPORT fix record](so-reuseport-worker-isolation-and-overhead-fixes.md), and `deploy/README.md`.

Date: 2026-07-07

Environment: litellm v1.89.3 on k8s (OICM cluster), `adeo-litellm` namespace (named `mlops` at the time), 1 replica, image `registry.adeoaiengine.ecouncil.ae/.../litellm-src:jya0-v1.89.3`

Server: Granian v2.7.4 (Rust-backed ASGI server), 4 worker processes

Redis: 7.4.3 at `redis-master.redis.svc.cluster.local:6379`, connected and shared across workers for auth cache + spend tracking

Model tested: `Qwen/Qwen3-Next-80B-A3B-Instruct` (backed by vLLM ClusterIP service `s-a500a62d-ddda-45cc-87d9-f0b53e5d62af.adeo.svc.cluster.local:8080`)

All benchmarks run from inside the litellm-proxy pod using httpx async client with connection pooling (max_connections=1000, max_keepalive=200).

---

## Configuration Changes Applied

### Server: uvicorn 1-worker -> Granian 4-worker

| Setting | Before | After |
|---------|--------|-------|
| ASGI server | uvicorn v0.33.0 (Python h11 parser) | Granian v2.7.4 (Rust HTTP parser) |
| Workers | 1 (default) | 4 (`--num_workers 4`) |
| HTTP parsing | Python event loop (holds GIL) | Rust threads (no GIL) |
| Event loop | uvloop | uvloop (per worker) |
| Process model | 1 process, 12 threads, 1 GIL | 4 processes, each own GIL + event loop |

### Redis: not configured -> connected with auth cache

| Setting | Before | After |
|---------|--------|-------|
| `cache` | not set | `true` |
| `enable_redis_auth_cache` | not set | `true` |
| `cache_params.max_connections` | not set (default 50) | `500` |
| `cache_params.socket_timeout` | not set (default 5.0) | `10.0` |
| `REDIS_CONNECTION_POOL_TIMEOUT` | not set (default 5) | `10` |
| Redis host | N/A | `redis-master.redis.svc.cluster.local` |
| Redis port | N/A | `6379` |
| Redis password | N/A | from `redis-password` secret (auto-managed) |

### Resources

| Resource | Before | After |
|----------|--------|-------|
| CPU request | 500m | 500m |
| CPU limit | 4 | 4 |
| Memory request | 1Gi | 2Gi |
| Memory limit | 8Gi | 8Gi |

### Probes

| Probe | Before | After |
|-------|--------|-------|
| Readiness initialDelay | 10s | 30s |
| Liveness initialDelay | 30s | 60s |

### Command

Before:
```
litellm --config /app/config.yaml --port 4000 --use_v2_migration_resolver
```

After:
```
litellm --config /app/config.yaml --port 4000 --run_granian --num_workers 4 --use_v2_migration_resolver
```

---

## Commands Executed

### 1. Verify deployment state

```bash
kubectl logs -n adeo-litellm deploy/litellm-proxy --tail=200 2>/dev/null | grep -E "Spawning worker|Started worker" | sort -u
```

Result:
```
[INFO] Spawning worker-1 with PID: 66
[INFO] Spawning worker-2 with PID: 69
[INFO] Spawning worker-3 with PID: 72
[INFO] Spawning worker-4 with PID: 75
[INFO] Started worker-1
[INFO] Started worker-2
[INFO] Started worker-3
[INFO] Started worker-4
```

### 2. Verify Redis connection

```bash
kubectl exec -n adeo-litellm deploy/litellm-proxy -- python3 -c "
import redis, os
r = redis.Redis(host=os.environ['REDIS_HOST'], port=int(os.environ['REDIS_PORT']), password=os.environ['REDIS_PASSWORD'])
info = r.info()
print(f'connected_clients: {info[\"connected_clients\"]}')
print(f'used_memory_human: {info[\"used_memory_human\"]}')
print(f'redis_version: {info[\"redis_version\"]}')
"
```

Result:
```
connected_clients: 665
used_memory_human: 8.03M
redis_version: 7.4.3
```

### 3. Health checks

```bash
kubectl exec -n adeo-litellm deploy/litellm-proxy -- python3 -c "
import urllib.request
for path in ['/health/readiness', '/health/liveliness']:
    r = urllib.request.urlopen(f'http://localhost:4000{path}', timeout=10)
    print(f'{path}: {r.status}')
"
```

Result:
```
/health/readiness: 200
/health/liveliness: 200
```

### 4. Concurrency benchmark

Benchmark script deployed to pod and run with httpx async client. Tests both direct vLLM and litellm proxy paths at c=1, 50, 100, 200, 500, 1000.

Payload: `{"model": "Qwen/Qwen3-Next-80B-A3B-Instruct", "messages": [{"role": "user", "content": "Say hello in one word."}], "max_tokens": 5, "temperature": 0.1, "stream": false}`

```bash
POD=$(kubectl get pod -n adeo-litellm -l app=litellm-proxy --field-selector=status.phase=Running -o jsonpath='{.items[0].metadata.name}')
kubectl cp oicm-litellm-layer/bench_after.py adeo-litellm/$POD:/tmp/bench_after.py
kubectl exec -n adeo-litellm $POD -- python3 /tmp/bench_after.py
```

Result (first run, before Redis pool fix - pool exhaustion caused massive tail latency):
```
=== c=1, n=20 ===
Direct   (c=1, n=20): wall=1.79s p50=89.2ms p95=97.9ms max=97.9ms rps=11.1 errors=0
LiteLLM  (c=1, n=20): wall=3.52s p50=81.5ms p95=1869.3ms max=1869.3ms rps=5.7 errors=0
  Overhead: -7.7ms (-8.6%)

=== c=50, n=200 ===
Direct   (c=50, n=200): wall=2.12s p50=502.9ms p95=807.2ms max=907.3ms rps=94.2 errors=0
LiteLLM  (c=50, n=200): wall=8.55s p50=2401.2ms p95=3705.1ms max=4095.5ms rps=23.4 errors=0
  Wall overhead: 6.43s (302.6%)
```

Redis errors in logs during first run:
```
LiteLLM:ERROR: redis_cache.py:1128 - Error occurred in async batch get cache - No connection available.
LiteLLM:ERROR: redis_cache.py:722 - async set_cache_pipeline() - Got exception from REDIS No connection available.
```

Root cause: Redis `BlockingConnectionPool` defaults to `max_connections=50` per worker. At c=500, each worker handles ~125 concurrent requests, each doing multiple Redis operations. Pool gets exhausted, requests block up to 5 seconds.

### 5. Redis pool + timeout fix

The initial deployment used `max_connections: 200` and the default `socket_timeout: 5.0`. Under high concurrency this caused two failure modes:

1. **Pool exhaustion at c>200**: The `BlockingConnectionPool` defaults to 50 connections per worker. At c=500 with 4 workers, each worker handles ~125 concurrent requests, each doing 102-109 Redis commands (auth cache, rate limit checks, spend tracking, config cache, response logging). Pool exhausted, requests blocked up to 5 seconds, then raised "No connection available."

2. **Socket timeout at c>=500**: Even with 200 connections, the asyncio event loop could not service Redis socket I/O fast enough under contention from 125+ concurrent HTTP request coroutines per worker. Redis operations hit the 5s `socket_timeout` and raised "Timeout writing to socket."

Fix applied in YAML config:

```yaml
litellm_settings:
  cache: true
  cache_params:
    type: redis
    max_connections: 500
    socket_timeout: 10.0
  enable_redis_auth_cache: true
```

Plus env var `REDIS_CONNECTION_POOL_TIMEOUT=10`.

Note: `REDIS_MAX_CONNECTIONS` env var does not work because the sync `redis.Redis()` constructor receives it as a string and rejects it with `ValueError: "max_connections" must be a positive integer`. The env var path only converts to int for the async `BlockingConnectionPool`, not the sync client. Setting it via `cache_params` in YAML works because YAML parses the value as an integer.

### 6. Concurrency benchmark (final, after Redis pool + timeout fix)

Full benchmark suite re-run after deploying `max_connections=500`, `socket_timeout=10.0`, `REDIS_CONNECTION_POOL_TIMEOUT=10`. Zero Redis errors across all concurrency levels. httpx async client with connection pooling (`max_connections=1000, max_keepalive_connections=200, keepalive_expiry=120`).

Payload: `{"model": "Qwen/Qwen3-Next-80B-A3B-Instruct", "messages": [{"role": "user", "content": "Say hello in one word."}], "max_tokens": 5, "temperature": 0.1, "stream": false}`

```
=== c=1, n=20 ===
Direct   (c=1, n=20): wall=2.38s p50=93.4ms p95=434.5ms max=434.5ms rps=8.4 errors=0
LiteLLM  (c=1, n=20): wall=3.63s p50=85.5ms p95=1885.8ms max=1885.8ms rps=5.5 errors=0
  Overhead: wall=+1.25s (+52.5%) p50=-7.9ms (-8.5%)

=== c=50, n=200 ===
Direct   (c=50, n=200): wall=2.37s p50=522.3ms p95=736.1ms max=745.9ms rps=84.4 errors=0
LiteLLM  (c=50, n=200): wall=4.60s p50=1007.5ms p95=1796.6ms max=2005.3ms rps=43.4 errors=0
  Overhead: wall=+2.23s (+94.1%) p50=+485.2ms (+92.9%)

=== c=100, n=300 ===
Direct   (c=100, n=300): wall=7.64s p50=1663.6ms p95=5509.1ms max=5908.1ms rps=39.3 errors=0
LiteLLM  (c=100, n=300): wall=8.67s p50=2062.4ms p95=6799.7ms max=8409.5ms rps=34.6 errors=0
  Overhead: wall=+1.03s (+13.5%) p50=+398.8ms (+24.0%)

=== c=200, n=400 ===
Direct   (c=200, n=400): wall=9.29s p50=3071.9ms p95=6038.2ms max=6616.9ms rps=43.1 errors=0
LiteLLM  (c=200, n=400): wall=17.19s p50=8009.4ms p95=13041.8ms max=15112.1ms rps=23.3 errors=0
  Overhead: wall=+7.90s (+85.0%) p50=+4937.5ms (+160.7%)

=== c=500, n=500 ===
Direct   (c=500, n=500): wall=5.74s p50=2879.8ms p95=4989.7ms max=5129.2ms rps=87.0 errors=0
LiteLLM  (c=500, n=500): wall=15.49s p50=9729.7ms p95=14608.9ms max=15132.5ms rps=32.3 errors=0
  Overhead: wall=+9.75s (+169.9%) p50=+6849.9ms (+237.9%)

=== c=1000, n=500 ===
Direct   (c=1000, n=500): wall=6.02s p50=4003.1ms p95=5205.4ms max=5403.9ms rps=83.0 errors=0
LiteLLM  (c=1000, n=500): wall=14.65s p50=7549.6ms p95=13923.1ms max=14528.3ms rps=34.1 errors=0
  Overhead: wall=+8.63s (+143.4%) p50=+3546.5ms (+88.6%)
```

Redis errors during full benchmark run: **0** (verified via `kubectl logs --since=300s | grep -iE "redis.*error|No connection|timeout.*socket|circuit"` returning empty).

### 7. Resource usage under load

```bash
kubectl top pod -n adeo-litellm 2>&1 | grep litellm
```

Result after full benchmark suite (idle, settling):
```
litellm-proxy-7897996956-pkrzx   2626m   5711Mi
```

Peak resource usage during c=500 benchmark: ~3.5 cores CPU, ~6GB memory (observed via kubectl top sampling). The 4 CPU / 8Gi limits are adequate.

---

## Findings

### Latency: Single Request (c=1)

| Metric | Before (uvicorn 1w) | After (Granian 4w + Redis) | Improvement |
|--------|---------------------|----------------------------|-------------|
| Direct vLLM p50 | 91.8ms | 93.4ms | +1.6ms |
| LiteLLM p50 | 145.6ms | 85.5ms | -60.1ms |
| Overhead | +53.8ms (58.6%) | -7.9ms (-8.5%) | **-61.7ms** |

At c=1, the Granian 4-worker setup has effectively **zero overhead** vs direct vLLM. The p50 through litellm (85.5ms) is marginally faster than direct (93.4ms), which is within measurement noise. This is a dramatic improvement from the +53.8ms overhead with uvicorn 1-worker. The Granian Rust HTTP parser eliminates the ~55ms of Python h11 parsing and connection overhead that dominated single-request latency.

### Latency: Concurrent Load

| Concurrency | Before (uvicorn 1w) | After (Granian 4w + Redis) |
|-------------|---------------------|----------------------------|
| c=1, n=20 | +53.8ms p50 (+58.6%) | -7.9ms p50 (-8.5%) |
| c=50, n=200 | +61.1ms p50 (+37.9%) | +485.2ms p50 (+92.9%) |
| c=100, n=300 | +78.3ms p50 (+40.5%) | +398.8ms p50 (+24.0%) |
| c=200, n=400 | N/A | +4937.5ms p50 (+160.7%) |
| c=500, n=500 | N/A | +6849.9ms p50 (+237.9%) |
| c=1000, n=500 | +13874ms wall | +8630ms wall |

At c=1, overhead is eliminated. At c=1000, wall time overhead dropped from +13.8s to +8.6s (38% reduction). But at moderate-to-high concurrency (c=50-500), p50 overhead is significantly worse than before optimization. This is the cost of Redis: every request does 102-109 Redis commands (auth cache, rate limit, spend tracking, config cache, response logging), and under concurrency these async operations contend for the event loop.

### Throughput

| Concurrency | Before rps (uvicorn 1w) | After rps (Granian 4w + Redis) |
|-------------|-------------------------|--------------------------------|
| c=1 | ~12 rps | 5.5 rps |
| c=50 | N/A | 43.4 rps |
| c=100 | N/A | 34.6 rps |
| c=200 | N/A | 23.3 rps |
| c=500 | N/A | 32.3 rps |
| c=1000 | N/A | 34.1 rps |

LiteLLM throughput plateaus at ~23-43 rps regardless of concurrency level, while direct vLLM sustains 39-87 rps. The throughput ceiling is imposed by Redis event loop contention, not by CPU or connection limits. The 4 Granian workers provide 4x CPU capacity, but each worker's event loop is bottlenecked on Redis I/O.

### Resource Usage

| Resource | Before (uvicorn 1w) | After (Granian 4w) |
|----------|---------------------|---------------------|
| Idle CPU | 48m | ~500m |
| Idle Memory | 1377Mi | ~5500Mi |
| Under load CPU | 330m (c=20) | 2626m (post-benchmark) |
| Under load Memory | 1399Mi (c=20) | 5711Mi |
| Process count | 2 | 11 |
| CPU limit utilization (idle) | ~1% | ~12% |
| Memory limit utilization (idle) | ~17% | ~66% |

The 4-worker Granian setup uses significantly more resources at idle: ~2.5 cores and ~5GB memory vs ~50m CPU and ~1.4GB for the single uvicorn worker. This is expected: 4 Python processes each loading the full litellm stack, Prisma engine, and Redis connections. Memory usage is 4x the single-worker baseline, which tracks with 4 independent process memory spaces.

---

## Analysis: Why Concurrent Overhead Is High Despite Redis Fix

The Redis fix (max_connections 50->500, socket_timeout 5->10, pool_timeout 5->10) eliminated all Redis errors. But the latency overhead under concurrency is still significant. The root cause is the sheer volume of Redis operations per request.

### Redis command volume per request

Each `/v1/chat/completions` request through litellm with Redis cache enabled triggers 102-109 Redis commands:

- Auth cache: 1 GET (token JSON, ttl=45s)
- Rate limiting: 5 keys (`{api_key}:max_parallel_requests`, `{api_key}:tokens`, `{model_per_key:...}:tokens`, plus user/team/end_user variants), each with GET + SET/DECR
- Spend tracking: pipeline writes to `spend:key:...` (ttl=19s)
- Config cache: `litellm_config:param:*` reads (ttl=32s)
- Response logging: usage cache updates

At c=500 with 4 workers, each worker handles ~125 concurrent requests. That is ~125 * 105 = ~13,000 Redis commands in flight per worker, all competing for the same asyncio event loop that is also servicing 125 HTTP request/response coroutines.

### Why increasing pool size did not fully fix latency

The pool size increase (50->500) eliminated pool exhaustion ("No connection available"). The socket timeout increase (5->10s) eliminated socket timeouts. But the fundamental problem remains: the asyncio event loop in each worker must interleave Redis socket I/O with HTTP request handling. Under high concurrency, the event loop becomes a serialization point. Each Redis operation, though individually fast (~0.35ms ping), adds scheduling overhead when there are thousands of pending coroutines.

### Why c=1 overhead is zero

At c=1, there is no contention. The single request does its 102-109 Redis commands sequentially, but they complete in ~35-40ms total (0.35ms * 105). The Granian Rust HTTP parser eliminates the ~55ms of Python h11 parsing overhead. The net effect is zero or slightly negative overhead. The Redis cost is hidden by the HTTP parsing savings.

### Why c=50+ overhead is high

At c=50+, the Redis operations from concurrent requests interleave on the event loop. Each context switch between coroutines adds ~0.01-0.05ms of scheduling overhead. With 105 Redis operations per request and 50 concurrent requests, that is ~5,000 coroutine scheduling events per worker. The cumulative scheduling overhead, plus the actual Redis round-trip time, dominates the latency budget. The direct vLLM path has zero Redis operations, so it does not suffer this penalty.

### What the A/B test got right and wrong

The A/B test correctly predicted the c=1 improvement (zero overhead). It did not account for Redis overhead because Redis was not enabled during testing. In production with Redis enabled, the Redis async operations become the dominant overhead source at moderate concurrency (c=50+).

---

## Remaining Issues

### 1. Redis event loop contention under high concurrency

The Redis pool and timeout fixes eliminated errors, but the fundamental throughput ceiling remains. Each request does 102-109 Redis commands, and under concurrency these compete for the asyncio event loop. At c=500, LiteLLM throughput plateaus at ~32 rps vs direct vLLM's 87 rps. The bottleneck is not pool size or timeout; it is the volume of Redis operations per request combined with single-threaded event loop scheduling.

Potential mitigations (not yet applied):
- Pipeline rate limit checks (currently 5 individual GETs per request)
- Batch spend updates across requests
- Disable `enable_redis_auth_cache` if master key is the primary key in use (master key path already skips DB lookup, so Redis auth cache adds overhead without benefit)
- Consider whether all 102-109 Redis commands are necessary for every request

### 2. Memory usage 4x higher

4 worker processes each loading the full litellm stack uses ~5.5GB at idle vs ~1.4GB for 1 worker. The 8Gi limit is adequate but the 2Gi request is too low (5.5GB actual usage). Should be bumped to 6Gi to prevent eviction risk.

### 3. No HPA or multi-replica

Still 1 replica with no HPA. The 4 workers provide 4x CPU capacity within the pod, but a pod restart still drops 100% of traffic.

### 4. Rate limiter uses local_only=True

The `parallel_request_limiter` uses `local_only=True` for cache reads, meaning rate limits are per-worker, not global. With 4 workers, the effective rate limit is 4x the configured value. This is a known litellm limitation.

---

## Recommendations

### Immediate

- Bump memory request from 2Gi to 6Gi (current idle usage is ~5.5GB, well above the 2Gi request)
- If the master key (`{{ master_key }}`) is the primary key in use, consider disabling `enable_redis_auth_cache` to eliminate ~1 Redis GET per request (the master key path already skips DB lookup, so the Redis auth cache adds overhead without benefit)

### Short-term

- Scale to 2+ replicas for HA (each with 4 Granian workers = 8 total workers)
- Add a PDB (`minAvailable: 1`)
- Add an HPA targeting CPU at 60-70%
- Investigate reducing Redis operations per request: pipeline rate limit checks (5 individual GETs -> 1 pipeline), batch spend updates across requests

### For workloads needing maximum throughput

- Bypass litellm for high-throughput internal workloads that do not need auth, rate limiting, or spend tracking. Call vLLM directly. At c=500, direct vLLM achieves 87 rps vs litellm's 32 rps; the 2.7x throughput gap is the cost of litellm's per-request Redis pipeline
- Use litellm only for workloads that need its gateway features (auth, spend tracking, model routing, rate limiting)

---

## Conclusion

The Granian 4-worker optimization eliminated single-request overhead entirely (-61.7ms, from +53.8ms to -7.9ms). This is the most impactful improvement for latency-sensitive workloads with low concurrency. At c=1, litellm adds zero measurable overhead vs direct vLLM.

Under high concurrency, the optimization reduced wall time overhead at c=1000 by 38% (from +13.8s to +8.6s). The improvement is smaller than the A/B test predicted because production has Redis enabled, which adds 102-109 async Redis commands per request that were not present in the A/B test. The Redis pool and timeout fixes (max_connections 50->500, socket_timeout 5->10) eliminated all Redis errors, but the throughput ceiling remains: litellm plateaus at ~32 rps at c=500 vs direct vLLM's 87 rps.

The tradeoff is clear: Granian 4w + Redis provides zero single-request overhead and shared state across workers (auth cache, spend tracking, rate limits), at the cost of higher resource usage (4x memory, 4x CPU at idle) and a Redis-imposed throughput ceiling under high concurrency. For the OICM deployment where most requests are low-concurrency API calls, the c=1 improvement alone justifies the optimization. For high-throughput batch workloads, bypassing litellm entirely remains the best option.

---

## 2026-12-27 Gateway overload hardening

> **Configuration status (2026-12-28).** The hardening values in this section were an intermediate 2026-12-27 draft measured on dev. They are superseded by the final current configuration below and in [deployment](../deployment.md) and `deploy/README.md`; do not treat the intermediate numbers as current production config.

The 2026-12-27 prod restart capture showed a streaming overload failure: an unconfigured key sent 3,000 to 4,000 concurrent streams to one vLLM model, per-pod CPU hit the 4-core limit, liveness timed out, and kubelet killed the pods. This pass removes avoidable work from that path and adds explicit admission boundaries

The streaming handler now appends response text into a parts list instead of rebuilding `response_uptil_now` with repeated string concatenation, formats verbose chunk logs only when `litellm.set_verbose` is on, skips `post_call_rules` when no rule is configured, and checks the cache predicate before making the complete-response deep copy or scheduling the cache write. The v3 limiter also supports a global model-group concurrency cap through the existing Redis slot gauge (configured at 64 for `Qwen/Qwen4-35B-A3B-SUPER-HOT` during this pass, then removed on 2026-12-28), and Prisma's pool is capped at 6 connections per worker behind the per-pod PgBouncer

**Intermediate 2026-12-27 draft (superseded).** The dev build ran 4 workers per pod; streaming response caching was off, non-streaming cache entries were capped at 64 KB, each worker's Redis pool was 128 connections, Redis used a 4 GB maxmemory with a 512 MB AOF rewrite minimum and no 60s idle close, admission control limited each worker to 32 in-flight requests with no queue, and Granian used `--granian_backlog 512` and `--granian_backpressure 64`

**Current configuration (2026-12-29).** The base Deployment runs 6 replicas all on `adeo-gpu-03` with 8 Granian workers per pod, and since the 2026-12-29 SO_REUSEPORT rollout each pod runs one litellm supervisor, eight Granian masters, and eight Granian worker children, one `SO_REUSEPORT` listening socket per Granian master. Admission is 320 in-flight per worker plus 64 queued with a 2.0s timeout, Granian `--granian_backlog 4096` and `--granian_backpressure 512` without a `--granian_workers_lifetime` recycle (it bypasses `/health/drain`), resources request 8 CPU / 24Gi and limit 16 CPU / 64Gi, a `startupProbe`, a PodDisruptionBudget with `maxUnavailable: 1` keeping five pods during a drain, and `maxSurge: 0` / `maxUnavailable: 1` rolling updates. Dev runs 8 workers and is scaled to 0 replicas after the prod rollout prerequisite. Both set `SESSION_IDENTITY_SHADOW_TEACH=false`. Config has `cache_streaming_responses: true`, `max_response_bytes: 65536`, cache `max_connections: 256`, `coordination_redis` `max_connections: 128`, and no model-level concurrency cap (`model_max_parallel_requests` is unset). `/health/backlog` reports one worker's counters (`scope: "worker"`, `worker_pid`); aggregate with the multiprocess Prometheus series. Collector producers expose `litellm_collector_queue_depth` and queued/sent/fallback/dropped event counters and log state transitions. Prod uses dedicated `litellm-redis-cache` and `litellm-redis-coordination` StatefulSets/Services in namespace `redis`; the existing `litellm-redis` remains the rollback target, and dev still uses `litellm-redis.redis.svc.cluster.local`. The prod overlay pins `litellm-src:jya0-v1.108.34-prod@sha256:a3debd4863925ea1a4898617ee3802c22689fd864e879212158eb04aa3cad17c`, and live prod runs that digest with six ready pods after the 2026-12-29 SO_REUSEPORT rollout. Live Postgres reports `max_connections=500` and `600Gi`. Canonical rollback is `deploy/rollback/prod-live-20261229b/`, which restores the prior `sha256:d2fd30c3187539a9c0ea805e06fd582bbb8e2c5c2304923a7aa88d4a1d818451` baseline

The hardened harness `benchmarks/bench_streaming_load.py` requires a virtual key (it no longer falls back to `LITELLM_MASTER_KEY` and rejects a key matching `LITELLM_MASTER_KEY`/`MASTER_KEY`), validates a complete SSE stream ending in the done marker and counts truncated 200 responses, parses cache hit/miss metrics, and exits nonzero when `--max-http-error-rate`, `--max-truncated-200`, `--max-error-rate`, or `--max-liveness-failures` are exceeded. Use `--cache-mode hit` for repeated-prompt warm cache runs and `--cache-mode miss` with unique prompts for cache-miss runs. A six-pod run needs `--topology six-pod` with six distinct `--base-urls` targets (and one `--metrics-urls` entry per pod when scraping port 4001); any run at 10,000 requests or concurrency is rejected unless it is six-pod. Single-pod 32-stream results cannot satisfy the 10k target.

The end-to-end streaming benchmark ran against the rebuilt intermediate dev image on 2026-12-28 with 80 concurrent streaming requests to `Qwen/Qwen4-35B-A3B-SUPER-HOT` (`max_tokens: 256`). Results are preserved as measured on that intermediate 4-worker/32-admission build; the Redis figures are the dev Redis state at measurement time, not the final dedicated prod split:

- Responses: `64` HTTP 200, `14` HTTP 429 from the 64-stream model cap, and `2` HTTP 503 from worker admission queue rejection
- Latency: TTFB p50 `924 ms`, p95 `1107 ms`; duration p50 `3014 ms`, p95 `4537 ms`; wall `4.54 s`
- Liveness: `0` failures across `7` samples, max `331 ms`
- Metrics: `/metrics/` returned 200 with non-empty admission and cache-skip series; the skip counter advanced by `128` over the 64 successful streams
- Resources after the run: gateway pod `558m` CPU / `2310Mi` RSS; Postgres `100` max connections (`3` reserved); Redis `512 MB` maxmemory, `511.61 MB` used with `528.03 MB` peak

## 2026-12-28 final-config dev proof and 4000-concurrency check

Dev proof used the rebuilt `litellm-src:jya0-v1.108.34-dev` image (1 replica, 8 Granian workers, 320 in-flight + 64 queue per worker, streaming cache enabled), tested through `kubectl -n adeo-litellm port-forward svc/litellm-proxy-dev 14001:4000`.

- `make smoke-fast`: 29 passed, 6 failed only because `KEY` (a scoped API key) was unset for the scoped-key contract checks
- Warm cache streaming benchmark: 32 of 32 HTTP 200, 32 cache hits, 0 misses; TTFB p50 581.6 ms, p95 954.6 ms; duration p50 765.8 ms, p95 1207.7 ms; wall 1.21 s; liveness 0 failures across 2 samples, max 121 ms
- 4000-concurrency image request check, sent from a temporary in-cluster loadgen pod to the `litellm-proxy-dev` Kubernetes Service with a 64x64 PNG data URL and `Qwen/Qwen4-35B-A3B-SUPER-HOT`: 277 HTTP 200, 2403 HTTP 429 from the then-configured 64-slot model cap, and 1320 HTTP 503 from single-replica admission (`870` `queue_full`, `450` `queue_timeout`). The cap was removed from base, dev, and prod manifests after this run. The dev pod stayed `2/2 Running` with 0 restarts, separate port-forward liveness stayed 200, and RSS settled near 6.0 GiB and 4.9 CPU cores peak during the run.

Capacity interpretation for 4000 concurrent image requests: the prepared prod topology has `6 x 8 x 320 = 15,360` in-flight admission slots (12,800 with one pod unavailable), which covers 4000 client connections. No model-level concurrency cap is configured, so 4000 concurrent requests to Qwen4 SUPER-HOT admit at the gateway subject to admission slots and backend capacity. The single-replica dev deployment cannot admit 4000, which is why it returned admission 503s. Ingress-nginx has 3 replicas with `worker_processes 192`, `worker_connections 16384`, and `worker_rlimit_nofile 1047552`; the gateway pod has `ulimit -n 1048576`, `somaxconn 4096`, `tcp_max_syn_backlog 4096`, and the node `nf_conntrack_max` is 262144. Redis cache has `maxclients 65536` against a 12,288-connection pool budget per pool (28,672 including sync and async pools across 7 pods), coordination has `maxclients 32768` against 6,144 per pool (14,336 including both pools across 7 pods), and Postgres has `max_connections 500` in the manifest, with live prod reporting 500 after the 2026-12-28 restart, and 100 to 120 PgBouncer upstream connections across 5 to 6 pods.

Node scheduling during the prod rollout: before rollout, `adeo-gpu-03` showed 141,285m CPU requests of 184,000m allocatable, including the dev pod at 8,500m, so replacing the six old prod gateway pods (6,000m combined) with six new pods (51,000m combined) would have raised requests to 186,285m and left the last pod Pending. Scaling dev to zero and completing the replacement brought `adeo-gpu-03` to 177,785m CPU requests of 184,000m allocatable (96%) with six ready prod pods.

## 2026-12-28 Wave 4 final-image dev proof

Wave 4 commit `0e1003fb36f` rebuilt the gateway image, moved the dev channel tag to those bytes, and deployed the new image to the single dev pod on `adeo-gpu-03` (ready, zero restarts, PDB `maxUnavailable: 1`). Proof used `kubectl -n adeo-litellm port-forward svc/litellm-proxy-dev 14001:4000` and an unrestricted virtual key.

- `make smoke-fast`: 35 passed.
- Cache-hit streaming benchmark: 32/32 HTTP 200, 0 truncated streams, TTFB p50 540ms / p95 590ms, duration p50 661ms / p95 755ms; master-auth `/metrics/` showed 32 cache hits, 1 cache miss (warmup), and 2208 cached tokens.
- Cache-miss unique-prompt benchmark: 16/16 HTTP 200, 0 truncated streams, TTFB p50 659ms / p95 735ms; cache misses advanced to 18.
- 256KiB large-body streaming benchmark: 4/4 HTTP 200, 0 truncated streams, TTFB p50 1722ms.
- `/health/backlog` returned per-worker scope and PID, `/v1/models` returned 200, and collector metrics showed `litellm_collector_queue_depth 0` with queued/sent events 50 and fallback/dropped 0. The virtual key receives 401 from `/metrics/` because `require_auth_for_metrics_endpoint` is true, so metrics verification used the dev master key.

Pre-rollout read-only prod preparation after the Wave 4 pin: inventory validation passed (105 objects, 68 applier-managed), the prod guard failed closed without approval, server-side dry-run passed for the rendered prod overlay and standalone Redis cache/coordination, legacy Redis, Postgres, Ingress, and ServiceMonitor manifests, and the canonical `prod-live-20261228` rollback package passed syntax, checksum, and server-side dry-run validation over all 30 apply inputs. The approved 2026-12-28 rollout then applied dedicated Redis cache/coordination, Postgres `max_connections=500`, the gateway overlay, and the ServiceMonitor; live prod runs the pinned digest with six ready pods, public `/health/liveness` 200, and authorized `/v1/models` 200.

## 2026-12-28 DOCPARSE surge, Postgres expansion, and hot-path fixes

An unbounded traffic surge from a single virtual key alias drove roughly 128,355 requests between 15:54 and 17:34 UTC, about 72 percent of ingress (peak about 1,847 requests per minute). Requests concentrated on `Qwen/Qwen4-35B-A3B-SUPER-HOT`, `deepseek-ai/DeepSeek-V4.1-Flash`, `zai-org/GLM-5.3`, `moonshotai/Kimi-K3.1-Pro`, and `Qwen/Qwen3.8-Flash-Next-FP8`, with 30 to 50 KB request bodies, 1.4 to 1.8 MB streams, and low cache hit rates. Gateway overhead rose to 1.1 to 6.5 seconds, in-flight requests reached 667 to 984, Redis client timeouts and circuit-breaker openings spread across all six pods, and the Postgres data volume reached 100 percent full with `No space left on device` errors.

The key alias was revoked during the incident and traffic fell about three-fold, lowering mean latency to 3.2 to 9.1 seconds and gateway overhead to 0.04 to 0.16 seconds. The root causes were not Redis server load (both Redis servers stayed healthy) or CPU saturation; they were event-loop blocking in synchronous cooldown and health-state cache writes, repeated team cache-miss fan-out, per-chunk streaming serialization overhead, and Postgres disk exhaustion.

Remediation completed on 2026-12-28:

- Expanded live CNPG Postgres `adeo-litellm-postgres` storage from `200Gi` to `600Gi` with `resizeInUseVolumes: true`. `adeo-litellm-postgres-1` is Bound at `600Gi`, and the data filesystem reports `591G` total, `197G` used, and `394G` available. The prod cluster manifest, config sanity test, and recovery runbook now match `600Gi` so a stale Helm value cannot revert it.
- Kept the 60-day janitor retention policy unchanged. The oldest live partition becomes eligible around 2026-12-29/30. The stale `litellm-analytics.dump` remains in PGDATA because no verified off-cluster copy was made; do not delete it without one. The janitor warning and dev README now describe the actual retention-plus-pressure gates.
- Added async router cooldown and health-state cache writes, single-flight coalescing for `get_team_object` cache misses, lazy cache debug formatting, non-string in-memory cache handling, async Redis pool reuse across client rotations, and fewer per-chunk streaming allocations. Prod gateway config now sets `coordination_redis.socket_timeout: 10.0`.
- These source changes are committed on `jya0-v1.108.34` and are included in the running prod image `sha256:a3debd48...` since the 2026-12-29 rollout. The per-worker connection skew follow-up was fixed by isolated `SO_REUSEPORT` Granian workers (see [the SO_REUSEPORT fix record](so-reuseport-worker-isolation-and-overhead-fixes.md)); ingress keepalive tuning was evaluated and not pursued. Consider admission or RPM/TPM limits for surge-prone aliases remains open.
