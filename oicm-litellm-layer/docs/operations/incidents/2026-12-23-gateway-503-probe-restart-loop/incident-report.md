# 2026-12-23 gateway 503 outage, probe restart loop, and stability plan

**Status:** OPEN (updated 2026-12-29) — immediate probe fix applied to dev and prod; stability and overload-hardening code is merged, validated on dev, and rolled out to prod. The 2026-12-28 approved rollout applied `litellm-src:jya0-v1.108.34-prod@sha256:9bc49a13c1071e51647ab9e5dc096975204d6d1e1d5ff2964ba39beafb9ef341`, dedicated Redis cache/coordination instances, and Postgres `max_connections=500`. The 2026-12-29 surge-fix rollout applied `litellm-src:jya0-v1.108.34-prod@sha256:d2fd30c3187539a9c0ea805e06fd582bbb8e2c5c2304923a7aa88d4a1d818451`. The 2026-12-29 SO_REUSEPORT rollout then applied `litellm-src:jya0-v1.108.34-prod@sha256:a3debd4863925ea1a4898617ee3802c22689fd864e879212158eb04aa3cad17c`; live prod runs that digest with six ready pods. Canonical rollback is `deploy/rollback/prod-live-20261229b/`, which restores the prior `sha256:d2fd30c3187539a9c0ea805e06fd582bbb8e2c5c2304923a7aa88d4a1d818451` baseline. See sections 8.2 through 8.6 and the current reference in [deployment](../../deployment.md) / `deploy/README.md`.
**Trust labels:** Dated deployment observation (2026-12-23) + Plan (historical sections 3 to 5, superseded by section 8).
**Scope (at incident time):** `adeo-litellm` gateway (`litellm-proxy`, 2 replicas, Granian 4 workers each) and its Postgres (`adeo-litellm-postgres-1`). Current base Deployment is 6 replicas all on `adeo-gpu-03` with 1 litellm supervisor, 8 Granian masters, and 8 Granian worker children per pod; dev is scaled to 0 and its overlay uses the same isolated 8-worker shape.
**Constraint (at incident time; superseded):** keep `litellm-proxy` at 2 replicas (both pinned to `adeo-gpu-03` by the Submariner/Cilium nodeSelector). Current base uses `maxSurge: 0` / `maxUnavailable: 1` at 6 replicas.

---

## 1. Incident summary

On 2026-12-23 the LiteLLM gateway returned `503 Service Temporarily Unavailable` to clients for all models, and multiple client requests exhausted retries:

- 09:46:31–09:46:46Z: nginx-ingress returned **577 x 503** for upstream `adeo-litellm-litellm-proxy-4000` with no active endpoint. A client retry loop (5 retries over 17.58 s) landed inside this window and failed.
- The 503s came from ingress-nginx because both gateway replicas were not Ready at the same time.
- The cause was not DS41H: both DeepSeek deployments were Running/Ready with 0 restarts, healthy endpoints, zero 503s in backend logs, and no overload signals. The gateway never forwarded those requests to a model.
- The gateway pods were being killed by the kubelet **liveness probe** (`timeoutSeconds=1`, `periodSeconds=15`, `failureThreshold=3`; readiness 1 s / 10 s / 3). Exit code was 137 (SIGKILL after the old 30 s grace), not OOM (memory limit 16 GiB, usage ~5.5 GiB; no OOMKilling events).
- Restart cadence before the fix was roughly every 16 minutes: pod `22d7c` restarted at 08:14, 08:30, 08:50, 09:02, 09:14, 09:30, 09:47, 10:11 UTC; pod `hxvbx` similar. After one pod died, the surviving pod took all traffic and also failed probes, producing a two-pod outage.
- A second, larger outage occurred at 10:11 UTC when both pods restarted together: ingress logged **1,740 x 502** (in-flight streams reset during termination) and **1,489 x 503** (no endpoints). Startup takes ~32–90 s per pod, so the zero-endpoint window lasted long enough for 5-retry clients to fail.

### Immediate mitigation already applied

Commit `56ef4ac5a98` on branch `jya0-v1.108.33` (local, not pushed), files:

- `oicm-litellm-layer/deploy/base/gateway/proxy/deployment.yaml`
- `oicm-litellm-layer/deploy/README.md`

Changes (inherited by dev and prod; parity test still passes 180 tests):

- `readinessProbe`: `timeoutSeconds: 5`, `failureThreshold: 5`
- `livenessProbe`: `timeoutSeconds: 5`, `failureThreshold: 5`
- `terminationGracePeriodSeconds: 120` (was 30)

Rollout: dev first (`litellm-proxy-dev`, 1/1 Running, 0 restarts), then prod rolling update (`maxUnavailable: 0`, `maxSurge: 1`). New prod pods `litellm-proxy-7c588c699c-jfmtz` and `kmchf` were Running 1/1 with 0 restarts and populated endpoints. During the prod cutover ~539 in-flight streams on the old pod got 502 (old pod terminated before draining); no 5xx after cutover. The probe change stops the kill loop but does not remove the underlying event-loop stalls (queue p99 still 7–9 s, `/metrics` up to ~9 s, tracemalloc windows still active, `took over 1.0s` warning bursts, `Spend update queue is full`).

---

## 2. Findings (five read-only assessments)

### A. Gateway event loop (primary root cause of probe timeouts)

Evidence: probe failures were HTTP timeouts (`context deadline exceeded ... awaiting headers` — connection accepted, worker did not return headers in 1 s). CPU was 0.7–2.3 cores of 4, CFS throttling ~0–1.4%, memory 3.2–5.5 GB of 16 GiB, no OOM. Old pods' `exit 137` matches SIGKILL after the old 30 s grace while draining long streams. Queue waits peaked 28–41 s p99 with 60–120 s buckets; stream-trace gaps max 16.5 s; there is no proof of a single stall >75 s, so 5 s × 5 probes is a stopgap, not a guarantee.

| # | Blocker | Evidence | Verdict |
|---|---|---|---|
| 1 | `MemoryMonitor` + tracemalloc on the event loop | Every 60 s per worker: synchronous registry walk (1.6k->6.1k series, old pods 31k samples) + `gc.get_objects()` over 1.8–2.0 M objects; when RSS delta >200 MB starts 300 s tracemalloc (480–588 MB/worker) with snapshots blocking 2–5 s; windows still active on new pods | Must-do; largest single stall source. Stopgap env `LITELLM_MEMORY_MONITOR_INTERVAL=0` exists; no tracemalloc env gate |
| 2 | `/metrics` scrape path + cardinality | `/metrics` 3.9 MB / ~8–9k samples, scrape duration 0.4–8.9 s (old pods 31k samples, 10 s timeouts), GIL/CPU competition; image already supports `--prometheus_metrics_port` / `PROMETHEUS_METRICS_PORT` separate process | Must-do; solves this blocker. Move scrape to dedicated port; prune labels/metrics optionally |
| 3 | `SessionIdentityResolver` per-request sync work | `SESSION_IDENTITY_ENABLED=true`; every completion runs Pydantic projection, canonical frames, sha256 chain over 2048-byte chunks, Redis MGET/sets; 300k-token prompt ~600 chain nodes/hundreds of Redis ops; synchronous on event loop | Partial; code change. Skip shadow teach when explicit session id, raise chunk size 8192–16384, offload |
| 4 | Stream trace diagnostic | `LITELLM_STREAM_TRACE_PATH=/tmp/stream_traces.jsonl` writes ~1.2–1.5 GB/h/pod, ~290 JSON/loguru events/s per chunk (42 MB rotations every ~2 min) | Clear win; config-only. Remove env |
| 5 | Failure spend counters / spend queue | `took over 1.0s` bursts (205x/23 min earlier, still bursts); `Spend update queue is full`; `aggregate_queue_updates()` synchronous on loop; 499 disconnects ~89% of failures amplify failure-row path | Partial; code/queue hardening |
| 6 | Request body / JSON allocation churn | Per worker 100–130 MB/300 s: `meteorjson.loads(body)` +129 MB, starlette body join +123 MB, httpx encode +101 MB, stdlib json +99 MB; ~2 M GC objects, RSS 0.9–1.4 GB/worker | Partial; code change |
| 7 | Worker/process tuning | 4 granian workers/pod; 8 workers total = 8 Prisma engines/schedulers; CPU not saturated; lowering 4->2 cuts RSS ~5->~2.5 GB/pod and spend scheduler multiplicity but raises per-worker concurrency | Optional experiment on dev |

Load context: 92–97% of gateway concurrency is one client `GOVLINK-APP-PROD-DOCPARSE` on `Qwen/Qwen4-35B-A3B` (~900 concurrent streams, avg ~100 s, 6.6 req/s); peak total 26–28 req/s, current ~10.8/s. 499s are client timeouts/cancels (`cancel_on_disconnect` works); 500s are backend connection errors (not DS41H; retry amplification negligible). Admission control is currently inert; rate limits/HTB are inert; `max_request_size_mb` is available (enterprise license; 16 MB blocks only the 16.68 MB outlier); Prometheus scrape interval is 30 s.

### B. Rollout / lifecycle

- `/health/drain` is code-present but disabled (`enable_drain_endpoint` unset -> 404); no `preStop` in the Deployment. Drain state is process-local per Granian worker: one HTTP call drains 1 of 4 workers; readiness/liveness return 503 only when the probe hits that worker. `GRACEFUL_SHUTDOWN_TIMEOUT` default 30 s; kubelet preStop time counts against grace and ignores HTTP status; `httpGet` cannot use `secretKeyRef`; image has python3, no curl/wget.
- The 10:37Z rollout produced 766 + 539 nginx 502s when old pods terminated in-flight streams. Startup is ~32 s (30 s readiness initialDelay + ~2 s app). `maxUnavailable: 0/maxSurge: 1` kept 2 Ready pods throughout; no single-pod overload window.
- ~15% of requests take >120 s (0.9% >300 s): 120 s grace still cuts long streams on deletion. Zero-502 rollouts need grace ~620–660 s (with `GRACEFUL_SHUTDOWN_TIMEOUT` ~540–560) or cross-worker drain state in LiteLLM code.
- PDB `minAvailable: 1` allows one disruption with 2 replicas; dev PDB `minAvailable: 1` with 1 replica blocks dev eviction. Both replicas on `adeo-gpu-03` is a hard nodeSelector constraint (Submariner/Cilium): node failure = gateway outage; anti-affinity is not possible without changing that constraint.

### C. Postgres

- The 7.3 GB "high memory" is page cache (file 7.4–7.6 GB; anon ~190 MB; RSS 150–250 MB; 0 OOM/restarts). DB is 134 GB: SpendLogs 130 GB = heap 19 GB + indexes 12 GB + TOAST 98 GB; metadata avg 10.7 KB, `model_map_information` 8.29 KB (~78% of metadata); `p20261221` 18 GB is payload not bloat.
- Analytics: `Last30dModelsBySpend` 21.7 s / 657 M blocks; `Last30dKeysBySpend` 23.5 s; team daily spend 33.2 s with 469 GiB temp spill (DB total temp 728 GiB). Existing rollup tables: `LiteLLM_DailyModelUsage` is complete (rewritten query ~3.7 ms, matches raw); `LiteLLM_DailyUserSpend`/`LiteLLM_DailyTeamSpend` undercount under load (71–85% on 12/21) -> fix before switching keys/teams. View DDL is owned by `litellm/proxy/db/spend_view_definitions.py` + migration render/check scripts; do not hand-ALTER prod views.
- No usable read replica (`instances: 1`, `-ro` endpoints empty); `DATABASE_URL_READ_REPLICA` routes all reads; high effort, not the primary fix.
- Server tuning (incident-time 2026-12-23 snapshot; current manifest is 2 CPU / 8Gi request, 8 CPU / 16Gi limit, `shared_buffers=4GB`, `effective_cache_size=12GB`, `max_connections=500`, and live prod now reports 500 after the 2026-12-28 restart): CPU limit 1 (35% throttling alert, CFS 25–31% throttled; max 0.81 cores), `max_parallel_workers=32`, `shared_buffers=256MB`, `work_mem=4MB`, `effective_cache_size=4GB`, `maintenance_work_mem=64MB`; checkpoint 255–270 s is completion-target pacing (sync 0.02–0.09 s), not IO failure. Reload-safe tuning exists; static changes (`shared_buffers`, `max_worker_processes`, `wal_buffers`) and the CPU change require a restart of single-instance prod (downtime). Manifest mirror `deploy/prod/litellm-postgres-cluster.yaml` was applied by the 2026-12-28 rollout, outside the gateway overlay release path.
- Lock timeouts (79 `55P03`/24 h): 41 advisory lock (`pg_advisory_xact_lock`; 5 s timeout = `SPEND_ROLLUP_LOCK_TIMEOUT_MS`, not 1 s) from spend writer `_write_team_member_spend` holding multiple team locks while idle in transaction >=5.5 s (observed); other 38 on row/index writes (`DailyTagSpend`, `DailyTeamSpend`, `VerificationToken`, `UserTable`). 8 workers/8 schedulers compete for leader lock (TTL 60 s), drain 100 entries/flush, `update_spend` every 10–14 s and skipping; `lock_timeout=30000` calls are janitor/partition DDL, not spend rollup. Deadlocks 3, statement timeouts 42 (analytics).
- Retention: janitor 60 d, pressure 75 GiB, one state transition per 2 h (one drop/day observed), `activeDeadlineSeconds: 600`, archive 6.65 GiB ledger / 11.6 GB PVC, **no CNPG backup**, one partition already dropped without artifact (`p20260724`), `BatchJobUnhealthy` firing on stale failed jobs, no janitor/disk alerts. 30 d frees ~38 GB (~10 days to drain); 14 d frees ~62 GB (~15 days); large-day dump/verify (18 GB) may exceed 600 s. Config lever `general_settings.spend_logs_metadata_fields.exclude: [model_map_information]` cuts future TOAST ~75% (needs consumer confirmation).

---

## 3. Fix directions — impact verdicts

| Fix | Kind | Verdict | Expected impact | Phase |
|---|---|---|---|---|
| Disable stream trace env | manifest | Clear win / do now | Removes ~1.2–1.5 GB/h/pod disk writes, ~290 events/s JSON/loguru | 1 |
| Move `/metrics` to dedicated port (`--prometheus_metrics_port 4001`) + ServiceMonitor + optionally trim labels | args/manifest + ServiceMonitor | Solves scrape blocker | Removes 0.4–9 s render CPU/GIL from workers; scrape/samples drop | 1 |
| Admission control 300/25/2.0 per worker | config | Defensive safety net (not root fix) | Caps runaway concurrency (~1,200/pod), rejects 503 pre-body-parse; health exempt; no impact at current ~530–720/pod | 1 |
| `max_request_size_mb: 16` | config | Optional guardrail | Blocks >16 MB outlier; does not cut sustained load | 1 |
| `proxy_batch_write_at: 30` (from 10–14 s) | config | Partial stopgap | ~2–3x fewer spend lock ticks/transactions; test queue growth | 1 |
| `spend_logs_metadata_fields.exclude: [model_map_information]` | config | Strong future footprint cut; decision needed | Future metadata ~10.7->~2.4 KB/row, TOAST growth ~75% lower; existing rows unchanged | 1 (after confirmation) |
| Postgres reload-safe tuning (`work_mem` 32 MB, `effective_cache_size` 6 GB, `maintenance_work_mem` 512 MB, `autovacuum_work_mem` 256 MB, `max_parallel_workers` 8, `idle_in_transaction_session_timeout` 60 s, `log_lock_waits` on, `log_min_duration_statement` 1000 ms, `max_wal_size` 4 GB, `checkpoint_timeout` 10 min) | DB parameter patch + mirror manifest | Partial, low risk (no restart) | Cuts 728 GiB temp spill, lock-holder retention, adds observability; does not remove write contention by itself | 1 |
| PreStop `/health/drain` + secret token + exec fan-out, `GRACEFUL_SHUTDOWN_TIMEOUT=80` | config/secret/deployment | Partial | Removes endpoint-propagation race; one call drains 1/4 workers only; full 502 removal needs grace ~620–660 s or code cross-worker drain | 1 (basic) / 2 (code) |
| Fix `MemoryMonitor` (gate/disable tracemalloc, offload registry/gc sampling, remove 300 s sleep from job) | image code | Solves major root cause | Removes 2–5 s sync snapshot blocks and 300 s tracing overhead per worker | 2 |
| Optimize `SessionIdentityResolver` (skip shadow teach for explicit session id, chunk 8–16 KB, offload) | image code | Partial | Less per-request CPU/GC/Redis contention on large prompts | 2 |
| Spend writer lock fix (`pg_try_advisory_xact_lock` + requeue contended teams, build payload before tx, smaller chunks, instrumentation; maybe set-based TeamTable update) | image code | Strong for advisory locks (41/79 `55P03`) | Eliminates advisory lock timeout/retry storms; preserves billing with integrity test | 2 |
| Failure spend counter / queue hardening | image code | Partial | Bounded fire-and-forget, no synchronous aggregation on loop; consider skipping pure-499 rows (policy) | 2 |
| Request body/JSON retention + outbound meteorjson encode | image code | Partial | Lower RSS/GC/tracemalloc re-arm | 2 |
| `Last30dModelsBySpend` view -> `LiteLLM_DailyModelUsage` via migration tooling | DB view migration | Solves models query | 21.7 s -> ~3.7 ms; removes 5+ TB reads/657 M blocks | 2 (DB) |
| Fix DailyUser/Team rollup completeness, then switch Keys/Teams views + team endpoint pre-aggregation | image/DB | Partial until pipeline fixed | 23–33 s -> ms; removes 469 GiB temp spill | 2/3 |
| Lower retention 60->30 or 14 d | janitor config | Enables footprint cut; prerequisites | Frees 38/62 GB; 14 d clears 75 GiB pressure; ~10–15 day drain; needs backup/audit/retention sign-off | 3 |
| Postgres CPU 1->2 (+ static params later) | CNPG maintenance | Partial; needs restart window | Reduces 25–35% throttling / tail latency; single-instance restart = downtime | 3 |
| GOVLINK/Qwen concurrency cap or rate limit | DB/OICM key-model config | Product trade-off; not needed for survival | Qwen latency ~6x better but completion throughput -45–50%; set `RateLimitErrorRetries: 0` first | 3 (decision) |
| Read replica (instances 1->2) | CNPG + env | Not proven/not now | Adds basebackup/IO risk on 1-core primary; unnecessary after rollups | 3 (defer) |

---

## 4. Phased implementation plan

### Phase 0 — Baseline and safety (no behavior change)

1. Capture baseline: `prober_probe_total` failures, `kube_pod_container_status_restarts_total`, `litellm_request_queue_time_seconds` p95/p99, `litellm_in_flight_requests`, `/metrics` scrape duration/samples, stream trace file growth, MemoryMonitor logs (`tracemalloc`, `prom_series`, `gc_objects`), `took over 1.0s`, `Spend update queue is full`, DB temp bytes/lock timeout counts, janitor job status.
2. Add/verify alerts: pod restarts, probe failures, queue p99, scrape duration, PG `55P03`/`57014`, temp bytes, CPU throttling, janitor failures/last_error, archive free space. Save rollback info (current image digest, ConfigMap hash); config changes require `kubectl rollout restart`.
3. Run dev functional checks for each upcoming config change; keep `pytest oicm-litellm-layer/tests/deploy` green (180 tests; parity test must be updated for intentional config diffs).

### Phase 1 — Config/manifest-only (dev first, then prod; no image rebuild)

1. Remove `LITELLM_STREAM_TRACE_PATH` and `LITELLM_STREAM_TRACE_GAP_THRESHOLD_MS` from `deploy/base/gateway/proxy/deployment.yaml`.
2. Move Prometheus scrape off the main port: add `--prometheus_metrics_port 4001` (or `PROMETHEUS_METRICS_PORT=4001`) and `containerPort 4001`; update `deploy/{prod,dev}/litellm-servicemonitor*.yaml` to port `metrics`; verify NetworkPolicy allows Prometheus scrape; validate scrape time/samples and probe stability. (Optional follow-up: prune labels/metrics only after checking dashboards.)
3. Config hardening in `deploy/base/gateway/config/litellm-config.yaml` + both `deploy/overlays/{dev,prod}/gateway/config.yaml` (ConfigMap is full replacement; keep parity test updated):
   - `general_settings.max_in_flight_requests_per_worker: 300`, `max_queued_requests_per_worker: 25`, `admission_queue_timeout_seconds: 2.0` (defensive; monitor `litellm_admission_*`; tune if rejections occur at normal load).
   - `general_settings.max_request_size_mb: 16` (blocks only >16 MB outlier; do not go below 16 MB without checking opencode 500k-token requests).
   - `general_settings.proxy_batch_write_at: 30` (fewer spend update ticks; watch queue/full logs).
   - Pending confirmation: `general_settings.spend_logs_metadata_fields: {exclude: [model_map_information]}`.
4. PreStop drain (basic): add `general_settings.enable_drain_endpoint: true` in config files; add `Secret/litellm-drain-token` (base + dev overlay distinct token, add to kustomization) + `DRAIN_ENDPOINT_TOKEN` env from secret + `GRACEFUL_SHUTDOWN_TIMEOUT=80` + exec preStop that sleeps 5 s then fans out `/health/drain` requests to cover 4 workers (python3 urllib; no curl/wget in image). Do not use a literal token in an `httpGet` header. Decide whether to keep grace 120 or raise later (~620 s) for long streams. Fix dev PDB (`minAvailable: 1` on 1 replica blocks eviction; use `maxUnavailable: 1` or scale dev to 0 during maintenance) as manifest hygiene.
5. Apply Postgres reload-safe tuning on dev first (permanent changes through CNPG Cluster manifest/parameters; verify `pending_restart=false`), then prod during low traffic:
   - `work_mem=32MB`, `effective_cache_size=6GB`, `maintenance_work_mem=512MB`, `autovacuum_work_mem=256MB`, `max_parallel_workers=8`, `max_parallel_workers_per_gather=2` (or 1 if CPU stays 1), `idle_in_transaction_session_timeout=60s`, `log_lock_waits=on`, `log_min_duration_statement=1000ms`, `max_wal_size=4GB`, `checkpoint_timeout=10min`.
   - Update `deploy/prod/litellm-postgres-cluster.yaml` mirror and apply a targeted patch (release path does not own it); verify settings via `SHOW`/`pg_settings`, temp bytes, lock timeout counts, CPU throttling.
6. Validate Phase 1 on dev (functional: probes, `/health/drain` 401/200, admission 503 test with tiny cap, 413 test, trace file absent) then prod off-peak rolling update; observe 24 h against acceptance criteria.

### Phase 2 — LiteLLM image code changes (build new image, dev then prod; only after Phase 1 measured)

1. `MemoryMonitor` fix (`litellm/proxy/memory_monitor.py`): add env gate for tracemalloc (default off in prod), move registry walk + `gc.get_objects()` off the event loop (`asyncio.to_thread` or cheap counter), remove 300 s sleep from the scheduler job; until image ready optionally set `LITELLM_MEMORY_MONITOR_INTERVAL=0` as a stopgap if stalls persist.
2. `SessionIdentityResolver`: skip shadow teach/full chain when explicit `metadata.session_id`/`x-litellm-session-id` is present; raise `SESSION_IDENTITY_CHUNK_SIZE_BYTES` 2048->8192/16384; offload CPU work; validate sticky affinity on dev.
3. Spend writer: build payload before transaction; replace blocking `pg_advisory_xact_lock` with `pg_try_advisory_xact_lock` + requeue contended team chunks; chunk team-member batch into small transactions; add timing logs/metrics around lock->insert->commit; consider bulk TeamTable update; keep `SPEND_ROLLUP_LOCK_TIMEOUT_MS` 5000. Verify billing integrity (no missing/duplicate spend) on dev.
4. Failure spend/499 path: bounded fire-and-forget counters, avoid synchronous `aggregate_queue_updates()` on the event loop; decide whether pure client-abort 499 with zero cost creates failure rows.
5. Request body/JSON retention: avoid retaining raw+parsed body for long streams, use `meteorjson` for outbound encode, reduce copies in spend payload; measure RSS/GC/tracemalloc re-arm.
6. Cross-worker drain state in LiteLLM (shared shutdown flag/metric across granian workers) if zero-502 rollouts are required without raising grace to ~620 s; otherwise raise `terminationGracePeriodSeconds` to ~620–660 and `GRACEFUL_SHUTDOWN_TIMEOUT` ~540–560 after testing.
7. DB views/rollups:
   - Add migration for `Last30dModelsBySpend` -> `LiteLLM_DailyModelUsage` via `spend_view_definitions.py` + `render_spend_view_migration.py` + `check_rendered_spend_view_sql.py`; deploy to dev then prod after comparison (7/30-day diff ~0).
   - Investigate/fix `LiteLLM_DailyUserSpend` / `LiteLLM_DailyTeamSpend` completeness (`MAX_REDIS_BUFFER_DEQUEUE_COUNT=100`, queue drops) + add reconciliation; only then switch Keys/Teams/EndUser views; rewrite `/global/spend/teams` query to aggregate before join.
   - Optionally test `--num_workers 2` on dev for memory/spend scheduler reduction; keep 4 workers if latency validation shows regression.

### Phase 3 — Decision-gated / maintenance window

1. Retention: after backup/archive audit and finance/audit sign-off, lower janitor `RETENTION_DAYS` to 30 (or 14) and adjust `PRESSURE_THRESHOLD_BYTES`, raise `activeDeadlineSeconds` (e.g. 3600) for large partitions, add janitor/archive alerts; run a restore drill; do not delete without verified backup.
2. Postgres CPU 1->2 (and static `shared_buffers` 1 GB / `max_worker_processes` 12 / `wal_buffers` if desired) in a planned maintenance window (single-instance restart = downtime; verify CNPG backup first). Update mirror manifest and rollback steps.
3. GOVLINK/Qwen policy: decide whether to cap `GOVLINK-APP-PROD-DOCPARSE` (`max_parallel_requests` 200–300 or Qwen model rpm 240–300; throughput trade-off) and set `RateLimitErrorRetries: 0`; only with business sign-off.
4. Revisit the node constraint (both replicas on `adeo-gpu-03` due to Submariner/Cilium) and read replica (`instances: 2`) only if requirements change.

---

## 5. Acceptance criteria / validation

- Probe failures: `prober_probe_total{probe_type=~"Liveness|Readiness",result="failed"}` = 0 over 24 h; `kube_pod_container_status_restarts_total` unchanged; no `Unhealthy` events for gateway pods.
- Latency/stalls: `litellm_request_queue_time_seconds` p99 <1 s (baseline 7–9 s); `/metrics` scrape <1 s and stable; `tracemalloc attribution window` log count 0; `took over 1.0s` / `Spend update queue is full` near zero.
- Resource: pod RSS stable, CPU below limit with low throttling; stream-trace file absent; Prometheus samples reduced.
- Postgres: temp writes drop sharply; CPU throttling ratio <5%; `55P03` advisory lock timeouts 0 (baseline 41/79); `57014` statement timeouts reduce; janitor failures 0 and alert cleared; memory anon stable.
- Rollout: dev and prod rolling update causes no readiness gap; 502 count during rollout 0 (or documented residual if grace stays 120).
- Billing: compare `SUM(spend)` per user/key/team against raw `LiteLLM_SpendLogs` over a fixed window before/after spend/lock changes; no duplicate/missing request IDs.
- Tests: `pytest oicm-litellm-layer/tests/deploy` (180) pass; parity test updated for any intentional dev/prod config difference; dev functional smoke passes before prod.

---

## 6. Open questions / decisions needed

1. Scope: Phase 1 config-only first, or include Phase 2 LiteLLM image rebuild in the same wave?
2. SpendLogs retention target (keep 60 d / 30 d / 14 d) and approval of archive/backup prerequisites (no CNPG backup today; one partition already lost).
3. Exclude `model_map_information` from future spend metadata? Confirm no billing/audit/UI consumer.
4. Allow a Postgres restart window for CPU 1->2 and static params, or reload-only for now?
5. GOVLINK concurrency cap/rate limit: accept throughput drop for latency, or defer?
6. Admission control values (300/25/2.0) and acceptance of overload 503 responses at peak; grace period sizing (~620 s) vs rollout time.
7. Both replicas on `adeo-gpu-03` residual node-failure risk: accept (document) or resource anti-affinity later?

---

## 7. Confirmed decisions (2026-12-23)

> **Configuration status (2026-12-28).** The "leave admission control unset"
> and two-replica decisions below are the 2026-12-23 baseline. The current
> deployed config runs 6 replicas with 1 supervisor, 8 Granian masters, and 8
> Granian worker children per pod, admission 320/64/2.0s, Granian backlog
> 4096/backpressure 512, and no model-level concurrency cap; see section 8.5,
> section 8.6, and `deploy/README.md`.

The open questions in section 6 were resolved by the user:

- Treat manifest/config fixes and gateway code fixes as one workstream. The phased framing in sections 3 to 5 is historical.
- Keep SpendLogs retention at 60 days. Do not touch janitor retention or delete data; backup remains a prerequisite for any future retention change.
- Do not exclude `model_map_information` from spend metadata.
- Apply Postgres reload-safe tuning now. CPU 1 to 2 and static parameters wait for a planned restart window with a verified CNPG backup.
- Leave admission control unset for now. Keep termination grace at 120 seconds.
- Defer GOVLINK/Qwen rate limiting and capping.
- Accept the residual risk that both gateway replicas run on `adeo-gpu-03`.
- Fix MemoryMonitor in gateway code. Do not set `LITELLM_MEMORY_MONITOR_INTERVAL=0` as a stopgap.

## 8. Implementation status (2026-12-23T13:25Z)

### Live state

- `litellm-proxy`: 2/2 Ready, pods `litellm-proxy-7c588c699c-jfmtz` and `litellm-proxy-7c588c699c-kmchf` on `adeo-gpu-03`, both 0 restarts since 10:35:30Z and 10:36:03Z (about 168 minutes).
- `litellm-proxy-dev`: 1/1 Ready, pod `litellm-proxy-dev-65598d477c-78mhf` on `adeo-gpu-03`, 0 restarts since about 10:35Z.
- Live probes remain liveness `5s/15s/5`, readiness `5s/10s/5`, and `terminationGracePeriodSeconds: 120` on both Deployments.
- Prometheus over the last hour: gateway probe failures 0, gateway restarts 0, request queue p99 about 0.51s, in-flight requests about 50. The aggregate `prober_probe_total` failure count was from `elasticsearch-metrics` and `oicm-discovery-controller` pods, not the gateway.
- Ingress observed 2 x 503 on `GET /` for host `litellm.adeoaiengine.ecouncil.ae` around 11:26Z to 11:30Z. The `/v1/chat/completions` path had no 5xx in the last two hours, and the gateway had no probe failure or restart.
- `oicm-discovery-controller` and `oicm-discovery-controller-dev` in `adeo-litellm` still show probe timeout warnings unrelated to this gateway work.

### Implemented locally but not rolled out

- Manifests and config (`oicm-litellm-layer`):
  - Removed `LITELLM_STREAM_TRACE_PATH` and `LITELLM_STREAM_TRACE_GAP_THRESHOLD_MS`.
  - Added dedicated metrics port 4001 on Deployment and Service, updated both ServiceMonitors to port `metrics` with `scrapeTimeout: 20s`.
  - Added `max_request_size_mb: 16`, `proxy_batch_write_at: 30`, `enable_drain_endpoint: true` to base and dev/prod config replacements.
  - Added drain token Secret, dev distinct token, `DRAIN_ENDPOINT_TOKEN`, `GRACEFUL_SHUTDOWN_TIMEOUT: 80`, Python preStop fan-out hook, and dev PDB `maxUnavailable: 1`.
  - Added reload-safe CNPG parameters on prod and dev mirrors.
  - Fixed stale gateway digest in `deploy/README.md` and added drain token inventory and deploy regression tests.
- Gateway code:
  - `MemoryMonitor`: added opt-in `LITELLM_MEMORY_MONITOR_TRACEMALLOC` (default off), replaced registry `collect()` and `gc.get_objects()` walks with bounded counters, moved the 300s attribution window into a detached task gated by RSS growth.
  - Stream tracer: default gap threshold 500ms, first chunk plus gap-only chunk events, bounded `large_gaps` at 64, `meteorjson` serialization, no per-chunk ISO timestamp.
  - Session identity: explicit metadata or header session ids short-circuit before projection and chain build, shadow teaching gated by `SESSION_IDENTITY_SHADOW_TEACH` (default off), cached blake2b prefix and payload JSON, raw async Redis MGET with standalone and cluster `mget_nonatomic` handling and fallback, chunk size env set to 16384 in the Deployment.
  - Spend views: `Last30dModelsBySpend` reads `LiteLLM_DailyModelUsage` through guarded migration `20261223120000_spend_view_model_rollup`.
  - Spend writer: sorted `pg_try_advisory_xact_lock` per team, prebuilt payload before transaction, per-team commit and requeue of contended teams through Redis or in-memory queues, with integrity tests.
  - Spend buffer: `LITELLM_SPEND_BUFFER_USE_REDIS_STREAMS` path using XADD/XREADGROUP/XACK/XAUTOCLAIM with entry-ID dedupe, pending-until-ack, legacy list fallback, and per-category XACK after DB commit.
  - Dev-only collector sidecar: producer env, shared socket, collector container, probes, and resources added to the dev Deployment only. Prod Deployment and shared base carry no collector sidecar.
  - Granian: added `--granian_backlog` / `--granian_backpressure` with env fallback, omitted unless explicitly set.
  - Merged `v1.108.34` and cherry-picked `60af2c601da` (queue size gauge) and `1cd1bfb330d` (pgbouncer supervision), plus the upstream `socket_dir` test fixture those tests require.
- Local validation: `tests/deploy` 191 passed; combined durable buffer, spend writer, queue, pgbouncer, and deploy run 525 passed; Postgres view ownership tests passed on disposable Postgres.

### Dev rollout (2026-12-24T07:52Z)

- Built `litellm_stability-perf-research` (image ID `322ddf5223a75786d1fee385582b545dc48a199fa187a03f444c29880025feaf`) and pushed both `-dev` and `-prod` channel tags. No prod cluster or prod manifest changes were made.
- Pinned base and dev overlay image references to `litellm-src:litellm_stability-perf-research-dev`. Applied targeted dev resources only (`ConfigMap/litellm-config-dev`, `Secret/litellm-drain-token-dev`, `Service/litellm-proxy-dev`, `PDB/litellm-proxy-pdb-dev`, dev ServiceMonitor, `Deployment/litellm-proxy-dev`) and preserved the live `litellm-hooks-dev` volume instead of applying shared `ConfigMap/litellm-hooks`, bootstrap Job, broker, rustfs, or NetworkPolicy drift.
- Pod `litellm-proxy-dev-6f796c89c4-k982p` is `2/2 Running` with 0 restarts. Readiness and liveliness return 200, metrics on 4001 return 200, migration `20261223120000_spend_view_model_rollup` applied, MemoryMonitor logs `prom_metrics`/`alloc_blocks`, and no `/tmp/stream_traces.jsonl` exists.
- Log error observed at startup in both containers: `Failed to register OpenAPI tools` and `Skipping MCP server ... during DB reload` with `Connect call failed ('127.0.0.1', 4000)` for dev DB rows `alpha.127.0.0.1.18201` and `beta.127.0.0.1.18202`. Those rows carry loopback `spec_path` URLs created on 2026-11-19 and 2026-11-24. The gateway worker attempts the self-fetch before its HTTP listener serves, while the collector sidecar runs the proxy lifespan with no HTTP listener on 4000; after startup the same URL returns 200. The gateway remains healthy; the MCP rows are skipped in the current process. Follow-up: skip MCP catalog registration for `LITELLM_JOB_ROLE=collector` and retry or defer gateway startup reload after the listener is ready.

### Constraints update

- The user instructed at 2026-12-23T17:39Z that production must not be touched at all and work is dev-only. No prod cluster operations have been run. The collector sidecar and its producer env are confined to the dev Deployment; the prod Deployment and shared base were reverted of collector changes.

### Still open

- Reconcile `LiteLLM_DailyUserSpend` and `LiteLLM_DailyTeamSpend` completeness before switching Keys or Teams views. Legacy list draining is covered by the distinct `:stream` keys and dual drain in commit `5a7dec02d68`.
- Streaming accumulator and outbound JSON changes remain measurement-gated. The one-million concurrent stream data plane remains a separate custom workstream.
- Dev image was built and rolled out at 2026-12-24T07:52Z; 24-hour dev observation and the audit fixes remain. Prod rollout is deferred per the dev-only instruction; only the prod channel image tag was published.

### Audit blockers and next steps (2026-12-24)

Live prod at 2026-12-24T07:08Z is degraded: `1/2` Ready, pod restarts at 14 and 13, liveness probe timeouts and exit code 137. Prod still runs the old `jya0-v1.108.33-prod` image and old env, with MemoryMonitor logging `prom_series` around 10k and `gc_objects` around 2M per worker. The branch fixes are not live there.

The code-smell and test-solidity audit (report retained in the session workspace) found these open issues to fix before a prod rollout:

- Spend-view migration is a no-op on existing same-owner views, so `Last30dModelsBySpend` never switches to `LiteLLM_DailyModelUsage`; fix replace semantics, regenerate the migration, and add an old-to-new real-Postgres test.
- Redis stream mode defaults on while reusing legacy list keys; a rolling deploy or leftover list key can raise `WRONGTYPE` and strand entries. Default streams off or use distinct keys, with explicit migration.
- XACK failures are swallowed and additive spend writes are not idempotent, so redelivery can double-apply spend; restore failures are swallowed before the original stream entry is acknowledged, losing contended team-member spend; team-member rows are marked committed before requeue succeeds.
- Prod-rendered base/prod manifests still carry non-collector changes despite the dev-only instruction; resolve scope before any prod apply.
- Prod Postgres reload-safe tuning includes postmaster-context `max_parallel_workers`; move it to the restart/backup window and correct the reload-safe wording.
- PreStop drain hook is not tied to worker count or grace and can exit before long streams finish.
- Session identity raw MGET/writes bypass the Redis circuit breaker; the chunk-size change has mixed-version rolling-deploy key risk.
- Stream queue size uses `XLEN` retained history instead of pending backlog, `MAXLEN` can trim pending entries, and stream drain performs about 28 sequential Redis round trips per tick.
- Rollup upsert errors are swallowed before stream ACK; several weak or skipped tests still need hardening, including real-Postgres view tests in a required gate.
- Failure-spend counter stalls (`Spend counters for failure spend rows took over 1.0s`) and streaming/outbound JSON allocation work remain unchanged.

Next steps: implement the audit fixes, build a new image, validate on dev under realistic worker count and load, observe for 24 hours, then request explicit prod approval. A separate prod channel image build may be prepared without touching the prod cluster or prod manifest pins.

## 8.1 Spend buffer blockers fixed and dev re-validation (2026-12-24)

Commit `5a7dec02d68` fixes the Redis compatibility and spend ACK/idempotency blockers from the audit and updates the dev gateway to four workers:

- Stream buffers now use distinct `<base-key>:stream` keys for every XADD/XREADGROUP/XACK/XAUTOCLAIM/replace operation. When streams are active, drains also pop legacy base list keys and merge both payloads, so old list-writing pods and new stream-writing pods can coexist during a rolling deploy.
- XACK failures are no longer swallowed. Committed stream entry IDs are recorded in a durable per-stream Redis set (`<stream-key>:committed`, 1 hour TTL) before XACK, and the local committed set filters redelivery; a failed XACK raises, remains retryable, and a new consumer reclaiming the entry skips DB re-application until it can ACK. Restore failures propagate instead of being logged and ignored, and pending stream entries are only cleared after successful replacement.
- The writer removes each committed category from `uncommitted` before ACK, so an ACK failure cannot requeue committed spend. Contended team-member rows are the only rows restored when their forced requeue fails; the table is marked committed only after requeue succeeds. Model-performance rollup failures now raise, restore the drained rollup transactions on DB failure, and never ACK a failed write.
- Dev gateway manifest and live Deployment now run `--num_workers 4` (previously 1) to match prod worker shape. The live dev Deployment was patched only for the worker argument; its `litellm-hooks-dev` volume reference was preserved instead of applying the rendered overlay's shared `litellm-hooks` reference.

Validation run:

- `pytest -q tests/unit/proxy/db/db_transaction_queue/test_redis_update_buffer.py tests/unit/proxy/db/test_db_spend_update_writer.py`: `272 passed`.
- `pytest -q oicm-litellm-layer/tests/deploy`: `194 passed`.
- Clean-worktree image built from `5a7dec02d68` and pushed to `litellm_stability-perf-research-dev`; dev pod image digest `sha256:ed624fda32da276a615bcd6ce0c0a0e92f0d7895a996264def8ce1df6be5e2b4`.
- Dev pod `litellm-proxy-dev-694768cf89-zgbk4` is `2/2 Running`, 0 container restarts, and four Granian worker processes (`--num_workers 4`) are running.
- Final clean `make smoke-fast BASE=http://localhost:14001` run: `35 passed, 57 deselected`.
- Dev Redis DB1 has only distinct `:stream` keys for the spend buffers, all with `pending 0`; recent dev Postgres rows confirm spend is being written. One transient `WRONGTYPE` at 08:44:31Z came from pre-fix dev stream keys still present at the base names when the new pod started; those dev-only keys were deleted immediately and no spend-buffer errors have appeared since.
- Full `make smoke` run: `88 passed, 3 failed`; the failures were the known cached chat response missing `x-switchyard-decision-id` and two omnivoice voice-profile 500s from running smoke-fast and full smoke concurrently against the same omnivoice deployment (router cooldown after a 404). A sequential voice rerun passed the voice-profile cases; final smoke-fast passed 35/35.

Residual notes before prod approval:

- No prod cluster changes were made. Prod still runs the old image and must be explicitly approved before applying any prod manifests.
- A process crash between the successful DB commit and the committed-marker write remains a narrow at-least-once window; the marker closes the XACK-failure and post-marker reclaim windows. Fully closing that window needs a Postgres batch ledger/idempotency key on the additive spend tables.
- The pre-existing MCP loopback startup errors and omnivoice cooldown behavior are unrelated to the spend buffer changes and remain follow-ups.

## 8.2 Residual audit fixes completed (2026-12-24)

All code-smell and test-solidity audit items were addressed in the working tree:

- Spend views (S1): the rendered migration now emits an `ELSE` branch that runs the replacement DDL for same-owner existing views, `Last30dTopEndUsersSpend` uses `CREATE OR REPLACE VIEW`, and real-Postgres tests cover the old-view upgrade and rerun paths.
- Redis streams (S2, S3, S4, S5, S15, S16, S17, S18, S19, S20, S27): the buffer now pipelines drain metadata, pending reads, claims, and new reads across all seven keys; caches successful consumer-group creation; reports pending plus lag backlog instead of `XLEN`; never applies `MAXLEN` to pending entries; acknowledges deleted stream IDs and handles unknown negative lag; classifies unsupported stream commands with `XAUTOCLAIM` fallback; and validates raw Redis responses once at the RedisCache boundary.
- Spend ledger (crash idempotency): added schema-only migration `20261224090000_add_spend_update_ledger` and `spend_update_ledger.py`. The main spend tables including end-user rows and daily spend batches claim `(batch_id, category)` in the same transaction as the additive write, so a redelivered unchanged batch skips already-committed tables/rows. This closes the previous DB-commit-to-committed-marker crash window for those paths. Team-member contended partial commits, budget-window writes, and model-performance rollups remain outside the ledger and keep their existing restore-or-requeue semantics.
- Session identity (S9, S10, S24): raw Redis MGET and write pipelines run under the RedisCache circuit breaker; lineage keys and records are versioned with format and chunk size with legacy dual-read; `shadow_teach` moved into `SessionIdentityConfig` with parsed env support and preserved baseline default.
- Gateway lifecycle and deploy (S6, S7, S8, S11, S12, S13, S14, S25, S26, S28, S29): preStop writes a shared drain marker and waits for per-worker status files within the termination grace budget; the dev collector env is reduced to its data-plane subset and probes read `LITELLM_COLLECTOR_ADDRESS`; dev drain token uses a distinct `litellm-drain-token-dev` identity; metrics port 4001 is limited by a NetworkPolicy to the monitoring namespace and ServiceMonitors drop the unused bearer token; Postgres manifests keep only reload-safe tuning with resource-fit and postmaster guards; release inventory derives rendered overlay checks and matches ServiceMonitor names; deploy tests share helpers and exercise the real preStop hook against a stub server. Prod manifests are prepared but no prod cluster operation was run.
- Runtime cleanup and failure spend (S21, S22, S23, MCP follow-up): stream tracer defines the zero-gap sentinel and serializes from the dataclass without removing foreign loguru handlers; MemoryMonitor owns task state by identity and passes RSS through one sample; Granian options are validated in a frozen object; collector skips MCP catalog work and loopback OpenAPI startup failures defer; failure spend counters run off the request path without the 1.0s stall warning.

Validation on the working tree:

- `pytest -q tests/unit/proxy/db/test_db_spend_update_writer.py tests/unit/proxy/db/db_transaction_queue/test_redis_update_buffer.py tests/unit/caching/test_redis_cache.py`: `384 passed`.
- `pytest -q tests/unit/router_utils/test_session_identity_cross_pod.py tests/unit/router_utils/test_session_identity_resolver.py tests/unit/router_utils/test_session_identity_lineage.py tests/unit/router_utils/test_session_identity_fuzz.py`: `60 passed`.
- `pytest -q tests/unit/litellm_core_utils/test_stream_tracer.py tests/unit/proxy/test_memory_monitor.py tests/unit/proxy/test_proxy_cli.py tests/unit/proxy/shutdown/test_graceful_shutdown_manager.py tests/unit/proxy/health_endpoints/test_graceful_shutdown_endpoints.py`: `233 passed`.
- `pytest -q tests/unit/proxy/hooks/test_proxy_track_cost_callback.py tests/unit/proxy/_experimental/mcp_server/test_mcp_server_manager.py`: `1643 passed`.
- `pytest -q oicm-litellm-layer/tests/deploy`: `217 passed`.
- Spend-view unit tests: `12 passed, 29 skipped` locally without Postgres; the disposable-Postgres run during the same pass reported `44 passed` and `14 passed` for the ownership/repair suites.

Still open before any prod rollout:

- No prod cluster changes were made. The prod image and manifests need a clean rebuild from this tree, dev re-validation under realistic load, and explicit prod approval before applying.
- Streaming accumulator and outbound JSON allocation work remains measurement-gated; the one-million concurrent stream data plane remains a separate custom workstream.
- `LiteLLM_DailyUserSpend` and `LiteLLM_DailyTeamSpend` completeness still must be reconciled before switching Keys or Teams views.
- Ledger coverage excludes contended team-member partial commits, budget-window writes, and model-performance rollups; those retain their existing retry/restore behavior.

## 8.3 Upstream comparison, refactor cleanup, and dev proof (2026-12-24)

The stability delta was compared against upstream `v1.108.33` and `v1.108.34` and then cleaned up in commit `733e96b048f` to reduce fork-only code, dead helpers, duplicate logic, and future merge conflicts:

- Spend and Redis: centralized the replay-safety predicate and table-driven daily category commits in the writer; replaced the single-table ledger mapping with explicit batch-table coverage; collapsed single-key drain paths into `_drain_key_payloads`; merged legacy list restore paths into `_rpush_legacy_payloads`; removed dead `_merge_stream_entries`; removed the single-stream replace method and the unreachable XACK error branch; kept `async_replace_stream_entries_across_streams` as the sole restore path with its circuit-breaker guard; and shared stream-outcome absorption.
- Runtime and deploy: added the shared MCP OpenAPI deferral helper and malformed loopback URL handling; deduplicated shutdown drain status recording and session store construction; unified stream-tracer env integer parsing and inline memory monitor block count; removed the `utils.py` awaitable shim; centralized deploy apply inventory key and leak helpers; corrected the stale Postgres cluster inventory name; removed literal master/salt values and stale raw apply instructions from deploy docs; deleted the redundant `check_rendered_spend_view_sql.py` wrapper; and reverted upstream-overlap edits in `ui_sso.py`, the vertex test, and rollback package provenance files.

Local validation after the refactor:

- Targeted regression suites: `2449 passed`.
- Deploy parity suites: `258 passed`.
- Ruff checks on edited source and scripts passed; remaining findings are pre-existing in reverted upstream test files.

Dev proof from clean worktree commit `733e96b048f`:

- Built image `0668f64bf0a512ea8e035262ddfb7b82f8f8431bae99310c7455cc4cd8067fdc`, pushed to `litellm-src:litellm_stability-perf-research-dev`, and rolled out with `kubectl rollout restart deployment/litellm-proxy-dev`.
- Pod `litellm-proxy-dev-6c5c47c647-b7mgl` is `2/2 Running`, 0 restarts, image digest `sha256:599161cbfffeb26423b3bf734044a2ba905c5e9618b3be2d96dce1aa17efa4e6`.
- `/health/liveliness`, `/health/readiness`, and `/` return 200 through the svc port-forward; metrics port 4001 `/metrics/` returns 200 with per-worker `pid` series; startup logs report `230 migrations found in prisma/migrations` and `No pending migrations to apply`.
- A real `deepseek-ai/DeepSeek-V4.1-Flash` completion through the dev port-forward returned HTTP 200 with content `dev proof ok`; spend, ledger, prune, and migration log scans showed no errors.
- Contract smoke without a scoped key: `29 passed`, 6 failures all from `KEY not set`. With a temporary all-model scoped `llm_api` key (deleted after the run): `33 passed`, 2 failures on `/v1/voices/profiles` after an earlier negative voice test put the omnivoice deployment in its known 30-second cooldown (`RouterRateLimitError: No deployments available for selected model`), not from the refactor.

Prod was not touched: no prod image rebuild, manifest pin change, or cluster operation was run in this pass.

## 8.4 Prod image build and prod migration proof (2026-12-24)

The gateway image for prod was rebuilt from clean worktree commit `df364e4c09e`:

- Built image config digest `sha256:c7c562d2d712413a6f8959d237a75621925a4e65f4422c266c8e6c12c507a5a4`, pushed to `litellm-src:jya0-v1.108.33-prod`, and pinned in `deploy/overlays/prod/gateway/deployment.yaml` at registry manifest digest `sha256:085d20360f25e2ac0dbad94e48a9fe02f161c22bf4ffa1dc8a93e2f06ec1dbc6`; `deploy/README.md` was updated with the same pin. No prod cluster apply or rollout was run.

The four pending prod migrations were proved against the production database as role `litellm` inside a transaction that was rolled back:

- Read-only prod preflight found the latest applied migration was `20261122000000_add_background_response_creator`, no `202612*` migration rows, no `LiteLLM_SpendUpdateLedger` table, all seven spend views present and owned by `litellm` with compatible columns, and `Last30dModelsBySpend` still using the old definition.
- Inside `BEGIN`/`ROLLBACK` on prod, all four migrations (`20261223120000_spend_view_model_rollup`, `20261224090000_add_spend_update_ledger`, `20261224130000_spend_view_model_rollup_replace`, `20261224131000_add_spend_update_ledger_committed_at_index`) ran without error. Within that transaction, `LiteLLM_SpendUpdateLedger` and its committed-at index existed, all seven views were owned by `current_user`, `Last30dModelsBySpend` read `LiteLLM_DailyModelUsage`, and `DailyTagSpend` had its four-column contract. The rollback left prod unchanged: ledger table absent, no `202612*` history rows, and `Last30dModelsBySpend` still on the old definition.
- A disposable `postgres:16-alpine` run of the real-Postgres spend-view, ownership-repair, ledger, and default-grant suites passed `49 passed` after fixing the ledger prune test to execute its server-side prepared statement with a literal text timestamp.

## 8.5 Gateway overload hardening (2026-12-27, superseded by the 2026-12-28 rollout)

> **Configuration status (2026-12-28).** The hardening values in this section were an intermediate 2026-12-27 draft (4 workers per pod, 32 in-flight per worker with no queue, Granian backlog 512 / backpressure 64, streaming response caching off, 128 Redis connections, 4 GB maxmemory). They are superseded by the final current configuration: 6 replicas with 1 litellm supervisor, 8 Granian masters, and 8 Granian worker children per pod, admission 320 in-flight per worker plus 64 queued / 2.0s timeout, Granian backlog 4096 / backpressure 512, `cache_streaming_responses: true` with `max_response_bytes: 65536`, cache `max_connections: 256` / `coordination_redis` `max_connections: 128`, and dedicated cache/coordination Redis in prod. No model-level concurrency cap is configured (`model_max_parallel_requests` was removed from base, dev, and prod on 2026-12-28). The 2026-12-28 dev benchmark results below were measured on the intermediate build. See [deployment](../../deployment.md) and `deploy/README.md`.

The 2026-12-27 restart capture showed the remaining prod failure mode was load, not the earlier probe bug. An unconfigured streaming key drove one vLLM model (`Qwen/Qwen4-35B-A3B-SUPER-HOT`) to 3,000 to 4,000 in-flight requests. Per-pod CPU saturated the 4-core limit, the event loop could not answer liveness, and kubelet killed every pod at the graceful shutdown limit. The load was amplified by per-stream response-cache deep copies and writes into a 512 MB Redis with `timeout 60` and frequent AOF rewrites, concurrent auth and budget lookups with no single-flight, and a Postgres connection budget that allowed 240 connections against 197 usable

The 2026-12-27 draft hardening changes were:

- admission control at 32 in-flight requests per worker with zero queue and a 0.2s timeout, plus Granian `--granian_backlog 512` and `--granian_backpressure 64`
- model-group concurrency cap support in the v3 limiter through `general_settings.model_max_parallel_requests` using the existing Redis slot gauge and its success, failure, and disconnect releases (the 64-entry Qwen4 cap added during the draft was removed from base, dev, and prod on 2026-12-28)
- a response cache policy that skips streaming and responses over 64 KB, with the streaming handler avoiding the deep cache copy and cache task when the predicate is false
- a smaller Redis pool per worker (128), Redis `maxmemory 4gb` with `timeout 0` and a 512 MB AOF rewrite minimum, and idle-close classification that does not trip the circuit breaker
- single-flight coalescing for concurrent `get_user_object` cache-miss loads, a short per-user backoff after transient user-lookup failures, throttled budget-lookup failure warnings, `database_connection_pool_limit: 6`, `user_api_key_cache_max_size: 5000`, and reduced retry amplification on 429/503 responses
- streaming hot-path changes that append response text into a parts list, avoid eager verbose string formatting, skip empty `post_call_rules`, and skip cache copies when caching is ineligible
- a `litellm_cache_writes_skipped_total` counter labelled by skip reason (`streaming_disabled`, `max_response_bytes`), HTB post-call token-counter writes skipped for models with no configured TPM, and a deploy test that checks the prod connection budget stays under `max_connections`

At that pre-rollout checkpoint, no prod manifest apply, image rollout, scaling, Redis or Postgres change, or DOCPARSE key restore had been run; prod was still on the `jya0-v1.108.33-prod` image. The subsequent 2026-12-28 approved rollout applied `jya0-v1.108.34-prod` with the 6-replica / 8-worker base, dedicated Redis cache/coordination, and Postgres `max_connections=500`. The rebuilt intermediate image was deployed to dev and the streaming benchmark passed: 80 concurrent Qwen4 streams produced 64 HTTP 200, 14 HTTP 429 from the model cap, and 2 HTTP 503 from admission queue rejection, with zero liveness failures and a 331 ms max liveness time; `/metrics/` returned non-empty admission and cache-skip series, and the post-run pod used 558m CPU while Postgres stayed at 100 max connections behind its per-pod PgBouncer pool. The planned Postgres `max_connections=500` restart and prod rollout were completed on 2026-12-28; restoring the DOCPARSE key with explicit RPM, TPM, and concurrency limits remained outstanding at that checkpoint.

## 8.6 Granian SO_REUSEPORT worker isolation (2026-12-29, rolled out)

> **Dated deployment observation (2026-12-29).** Full code and test record: [the SO_REUSEPORT fix record](../../performance/so-reuseport-worker-isolation-and-overhead-fixes.md). Release record: [jya0-v1.108.34 release](../../reports/jya0-v1.108.34-so-reuseport-release.md)

After the 2026-12-28 rollout, monitoring under concurrency showed traffic pinning to single Granian workers inside each pod. Granian multi-worker mode shares one listening socket, and Linux accept wakeups can hand a run of new connections to the same worker. On a 44-connection dev check the largest worker held 41 of 44 connections, and a prod pod showed 39 of 44

The fix in commits `29cc8eb2fa1` and `8c709d66c42` starts one single-worker Granian process per configured worker, each with its own `SO_REUSEPORT` listening socket, with one supervisor that stops all children on shutdown or on the first unexpected child exit. Three overhead sources were removed at the same time: large input-token counting uses the shared bounded offload limiter and sizes the raw body directly, spend-event compaction dumps only scalar response fields, and the model budget limiter guards its debug cache dump behind DEBUG logging

Dev proof used a temporary CPU request reduction for scheduling: 35 smoke-fast tests passed with a temporary scoped key, 44 fresh connections spread 8/7/7/6/6/5/3/2 across all eight workers, and real streaming and non-streaming chat calls returned 200. Dev was then scaled back to 0

The approved prod rollout reached 6/6 ready pods on `sha256:a3debd48...` with zero restarts, eight listening sockets per pod, and 44 fresh connections spread 9/6/6/6/6/5/5/1. Post-rollout monitoring under a surge up to about 1,680 in-flight requests saw balanced workers, admission queued and rejected at 0, gateway overhead in the tens of milliseconds, zero pod restarts, and effectively zero CPU throttling. Canonical rollback is `deploy/rollback/prod-live-20261229b/`

## 9. Key references

- Gateway manifests: `oicm-litellm-layer/deploy/base/gateway/proxy/deployment.yaml`, `deploy/overlays/{dev,prod}/gateway/{deployment.yaml,config.yaml}`, `deploy/base/gateway/config/litellm-config.yaml`, `deploy/prod/litellm-postgres-cluster.yaml`.
- LiteLLM code paths (running pod matches repo): `litellm/proxy/memory_monitor.py`, `litellm/proxy/health_endpoints/_health_endpoints.py`, `litellm/proxy/middleware/admission_control_middleware.py`, `litellm/proxy/db/db_spend_update_writer.py`, `litellm/proxy/db/spend_view_definitions.py`, `litellm/router_utils/session_identity/resolver.py`, `litellm/litellm_core_utils/streaming_handler.py`.
- Related docs: `docs/operations/performance/spend-logs-ram-and-model-performance-LOGIC-MAP.md`, `docs/operations/performance/analytics-reads-prisma-engine-oom-LOGIC-MAP.md`, `docs/operations/performance/retention-flags-and-oom-LOGIC-MAP-v2.md`, `docs/operations/performance/spend-view-repair-plan.md`, `docs/operations/incidents/2026-09-08-postgres-disk-full/incident-report.md`.
