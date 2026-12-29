# jya0-v1.108.34 SO_REUSEPORT release record (2026-12-29)

> **Dated release record.** This page preserves the 2026-12-29 release facts for the SO_REUSEPORT worker isolation rollout. It is history once newer releases land. For code detail and design reasoning see [the SO_REUSEPORT fix record](../performance/so-reuseport-worker-isolation-and-overhead-fixes.md), and for current live state see `deploy/README.md` and [deployment](../deployment.md).

Gateway release on branch `jya0-v1.108.34` from runtime source commit `8c709d66c42`, released to dev first, then prod, per the standard two-stage flow. The release fixes Granian worker connection skew by starting one independent single-worker Granian process per configured worker, and removes three concurrency overhead sources

## Source and channels

The gateway runtime source is `8c709d66c42`, which includes the fix `29cc8eb2fa1` and the review follow-up `8c709d66c42`. Commits after it touch only `oicm-litellm-layer/` and `tests/`, both outside the installed runtime wheel, so the running bytes match the validated source

Both the dev and prod channel tags `litellm-src:jya0-v1.108.34-dev` and `litellm-src:jya0-v1.108.34-prod` resolve to digest `sha256:a3debd4863925ea1a4898617ee3802c22689fd864e879212158eb04aa3cad17c`. The prod overlay pins `deploy/overlays/prod/gateway/deployment.yaml` for both the litellm and collector images to that digest

## Code changes

- `litellm/proxy/proxy_cli.py`: isolated Granian worker supervisor (`_granian_forwarded_options`, `_granian_shutdown_grace_seconds`, `_await_isolated_granian_workers`, `_stop_isolated_granian_workers`, `_spawn_isolated_granian_workers`, `granian_isolated_worker_command`, `serve_isolated_granian_workers`) and `init_granian_server` routing `num_workers > 1` through it while starting the query-engine reaper on both paths
- `litellm/proxy/spend_tracking/input_tokens.py`: raw-body size threshold and bounded offload through `offload_token_count`
- `litellm/proxy/spend_tracking/spend_event.py`: compact response dump restricted to scalar keys so choices are not serialized
- `litellm/proxy/hooks/model_max_budget_limiter.py`: debug cache dump guarded by `isEnabledFor(logging.DEBUG)`

Tests are in `tests/unit/proxy/test_proxy_cli.py`, `tests/unit/proxy/spend_tracking/test_input_tokens.py`, `tests/unit/proxy/spend_tracking/test_spend_event.py`, and `tests/unit/proxy/hooks/test_model_max_budget_limiter.py`

## Rollback package

Canonical rollback package: `deploy/rollback/prod-live-20261229b/`, captured read-only from live production at 2026-12-29T05:56:52Z before the rollout. It restores the prior baseline `litellm-src:jya0-v1.108.34-prod@sha256:d2fd30c3187539a9c0ea805e06fd582bbb8e2c5c2304923a7aa88d4a1d818451` through 30 apply inputs, with credential Secrets preserve-only. The restore path is documented in [deployment](../deployment.md) and [the rollback runbook](../runbooks/rollback.md)

Before the rollout, both the exact rollout command and the exact rollback command were executed end to end through a temporary non-mutating `kubectl` shim that converts `apply` into `--dry-run=server` and skips `rollout restart`. Both exited 0 and prod state stayed unchanged (generation 93, same pod UIDs). The shim was removed after validation

## Dev validation before promotion

- The pod ran `sha256:a3debd48...`; `/health/liveliness`, `/health/readiness`, and `/v1/models` returned 200
- `make smoke-fast` with a temporary scoped key (deleted afterwards): 35 passed
- 44 sequential fresh connections distributed 8/7/7/6/6/5/3/2 across all 8 worker PIDs
- Real non-streaming and streaming chat requests returned 200, and a rollout restart completed cleanly
- Dev was scaled back to 0 and its canonical 8-CPU request restored

## Prod validation after rollout

The approved command applied the scoped prod overlay through `guarded_apply.py`, restarted `litellm-proxy`, and waited for the rollout. The deployment reached 6/6 ready with 0 restarts on `sha256:a3debd48...`. Public `/health/liveness` returned 200 and authorized `/v1/models` returned 200 with 33 models

Each pod ran one litellm supervisor as PID 1, eight Granian masters, eight Granian worker children, one PgBouncer, the metrics server, and the collector sidecar. Each pod showed eight listening sockets on port 4000, one per Granian master. 44 sequential fresh connections on a prod pod spread 9/6/6/6/6/5/5/1 across all eight workers

## Monitoring after rollout

- All six pods kept eight listening sockets and balanced 48-connection tests, max worker share 18.8 to 22.9 percent
- Gateway overhead stayed in the tens of milliseconds while in-flight requests rose about five times above the pre-fix baseline; end-to-end latency rose with backend LLM latency
- First surge wave 07:34 to 07:45 UTC: in-flight peaked near 1,680, admission queued and rejected at 0, overhead p50 mostly 22 to 99 ms, tail queue p95 up to 414 ms, zero throttling and zero pod restarts
- Second wave 08:08 to 08:19 UTC: in-flight declined from about 1,638 to 915-980, 14 to 26 in-flight per worker against the 320 per-worker admission cap
- CPU throttling stayed about 0.0175 percent of periods, busiest pod at 1.81 of 16 cores

## Known limitations

The release changes the worker process model, so per-pod process count and CPU and memory requests were not re-derived for the added supervisor and master processes; the busiest pod stayed well below its limit, but a future sizing pass should account for them. The CLI help for `--num_workers`, `--granian_backlog`, and `--granian_backpressure` still describes the pre-fix shared Granian process and should be corrected in the next image build. No automated integration test runs the real `python -m granian` binary and asserts connection distribution, so worker spread evidence rests on the dev and prod checks above. The supervisor tracks the Granian launcher PIDs: SIGKILL escalation can leave a launcher's own child worker orphaned holding the inherited socket, and there is no Windows fallback. Monitoring had not yet observed the full 4x in-flight target when this record was written
</file_text>
