# Granian SO_REUSEPORT worker isolation and concurrency overhead fixes

**Trust labels:** the code and test sections are **Current reference** for source commit `4943789f59d` on `jya0-v1.108.34`. The proof, rollout, and monitoring sections are **Dated deployment observation** and **Point-in-time evidence** for 2026-12-29

## What this fixes

Under concurrency the gateway added far more gateway overhead than the request work should cost, and traffic did not spread across the eight Granian workers of a pod. The cause was Granian multi-worker mode, which starts several worker processes that share one listening socket. All workers block on accept for that one socket, and the Linux accept wakeup can hand a run of new connections to the same worker. One worker therefore carried most of a pod's new ingress connections while the others sat mostly idle, and its event loop and admission queue became the bottleneck

The fix starts one independent Granian process per configured worker. Each process binds its own `SO_REUSEPORT` listening socket on the same port. The kernel hashes a new connection to one of the sockets, so new connections spread across all workers. Three smaller overhead sources were removed in the same release: unbounded thread offload for large input-token counting, full response serialization during spend-event compaction, and an unconditional debug cache dump in the model budget limiter

## Code changes

Source commits: `29cc8eb2fa1` (fix and overhead reductions), `8c709d66c42` (review findings). Four production files change. No production file is added, no dependency is added, and no unrelated code is touched

| File | Symbol | Change |
|---|---|---|
| `litellm/proxy/proxy_cli.py` | `_granian_forwarded_options` (line 93) | Single mapping from `GranianOptions` and SSL file paths to the Python kwarg name and the Granian CLI flag, used by both the in-process and isolated-worker paths |
| `litellm/proxy/proxy_cli.py` | `_granian_shutdown_grace_seconds` (117), `_await_isolated_granian_workers` (124), `_stop_isolated_granian_workers` (138), `_spawn_isolated_granian_workers` (161) | Spawn one process per worker, fail closed and stop already spawned processes on a partial spawn failure, terminate all children against one shared deadline, escalate survivors to SIGKILL with a bounded wait |
| `litellm/proxy/proxy_cli.py` | `init_granian_server` (627) | Computes `worker_count`, starts `start_query_engine_reaper()` before the branch so both paths reap orphan query engines, routes `num_workers > 1` to the isolated supervisor, keeps the single-worker `Granian(...)` path built from the shared forwarded options |
| `litellm/proxy/proxy_cli.py` | `granian_isolated_worker_command` (697), `serve_isolated_granian_workers` (734) | Builds `sys.executable -m granian --interface asgi --host ... --port ... --workers 1 --ws ... litellm.proxy.proxy_server:app`, installs SIGTERM/SIGINT handlers, polls children, stops all children and restores the previous handlers on exit or on an unexpected child exit |
| `litellm/proxy/spend_tracking/input_tokens.py` | `_approximate_input_size` (37), `_count_group` (77) | Sizes the input with `len(raw_body)` when the raw body exists, and counts large inputs through the shared `offload_token_count` limiter instead of `asyncio.to_thread` |
| `litellm/proxy/spend_tracking/spend_event.py` | `_COMPACT_RESPONSE_SCALAR_KEYS` (307), `_compact_response_scalars` (310), `_compact_response` (317) | Derives the scalar keys from `CompactResponse` and dumps only those keys, so response `choices` are never serialized during spend-event compaction, while `exclude_unset` semantics stay as before |
| `litellm/proxy/hooks/model_max_budget_limiter.py` | `async_log_success_event` (738) | Guards the `json.dumps` of the in-memory cache behind `isEnabledFor(logging.DEBUG)`, so the work only runs when DEBUG logging is on |

Commits after the release commit `8c709d66c42` touch only `oicm-litellm-layer/` and `tests/`, which are outside the installed runtime wheel, so the running bytes on the deployed digest match the validated source

## Quality review

Three read-only audits covered code cleanliness, DRY, and upstream conflict surface

- DRY: the option and SSL mapping appears once in `_granian_forwarded_options` and is shared by both paths. The compact-response key list is derived from the model instead of being copied. The overlay reductions have no duplicated format detection
- Minimalism: four production files, no new production files, no new dependencies, no unrelated refactors. The code follows the repository conventions: `Final` on new declarations, frozen `GranianOptions`, immutable tuples, no `typing.cast`, no suppression comments, and no `Any` added
- Known small duplication: `init_granian_server` computes `forwarded_options` and `granian_isolated_worker_command` computes it again. Both are pure and cheap, and sharing it would add a parameter to the command builder
- Recursion: `_spawn_isolated_granian_workers` and `_await_isolated_granian_workers` recurse once per worker. That is fine at the configured 8 workers, and a loop would only matter for very large worker counts
- Test oracles that patch the module's own helpers follow the existing precedent in `test_proxy_cli.py`. The supervisor tests patch the stdlib boundary (`subprocess.Popen`, `signal.signal`) except where they shorten the shutdown grace period

### Upstream conflict surface

The fork merge base is `43be1c2ae7f` and upstream has diverged heavily on these files. A future merge must reconcile the following points explicitly

- `litellm/proxy/proxy_cli.py`: upstream `0e3d9dae1f1` (#60418) added `litellm/proxy/granian_respawn.py` with `serve_replacing_dead_workers`, and its `init_granian_server` has a different signature (`granian_runtime_threads`, not `GranianOptions`). The fork's isolated supervisor bypasses `granian_respawn` and stops the proxy on the first unexpected child exit. A merge must choose how worker replacement maps onto the isolated supervisor and keep the fork-only options
- `litellm/proxy/db/query_engine_reaper.py`: upstream added `reap_adopted_zombies` to `start_query_engine_reaper`. The fork call at `proxy_cli.py:669` takes no arguments in this fork
- `litellm/proxy/spend_tracking/input_tokens.py`: upstream added `served_models` and raw-body compaction handling next to the changed lines. A merge must combine those with the `raw_body` sizing and the bounded offloader
- `litellm/proxy/spend_tracking/spend_event.py`: upstream still dumps the full model. Resolution must keep the filtered dump
- `litellm/proxy/hooks/model_max_budget_limiter.py`: upstream still has the eager dump. Resolution must keep the DEBUG guard
- Tests: upstream rewrote `tests/unit/proxy/test_proxy_cli.py` around `Granian(**kwargs)` with `workers=2` and added `test_granian_respawn.py`. Those expectations conflict with the fork's multi-worker path and need to be re-expressed for the isolated supervisor

The conflict surface is limited to the four changed files and their four mapped test files. No new file in `litellm/` means no new path can conflict at merge time

## Tests

Tests are committed with the fix and placed in the mapped unit test files, following `tests/unit/AGENTS.md`

| Test file | Tests | What they pin |
|---|---|---|
| `tests/unit/proxy/test_proxy_cli.py` | `test_init_granian_server` (421), `test_init_granian_server_single_worker_uses_granian` (452) | Multi-worker init uses the isolated supervisor with `--workers 1`, single-worker still uses in-process `Granian(workers=1)`, the reaper starts on both paths |
| `tests/unit/proxy/test_proxy_cli.py` | `test_granian_isolated_worker_command_forwards_options_and_ssl` (480), `test_granian_isolated_worker_command_omits_unset_options` (508) | The built CLI command carries host, port, `--ws`, runtime threads, lifetime, backlog, backpressure, SSL paths, target, and omits unset options |
| `tests/unit/proxy/test_proxy_cli.py` | `test_isolated_granian_workers_spawns_one_process_per_worker_and_stops_them` (527), `test_isolated_granian_workers_clean_up_on_partial_spawn_failure` (571), `test_isolated_granian_workers_escalate_to_sigkill_when_shutdown_hangs` (592), `test_isolated_granian_workers_propagates_unexpected_child_exit_and_stops_siblings` (628) | One process per worker, both signal handlers restored, partial spawn cleanup, SIGKILL escalation, and fail-closed behavior on an unexpected child exit |
| `tests/unit/proxy/spend_tracking/test_input_tokens.py` | `test_large_input_concurrency_is_bounded_by_token_offload_limiter` (37), `test_raw_body_size_determines_whether_counting_is_offloaded` (77), `test_large_raw_body_offloads_counting_even_when_the_parsed_body_is_small` (104) | Peak concurrency stays above 1 and within the limiter, a small raw body counts inline, and a large raw body offloads even when the parsed body is small |
| `tests/unit/proxy/spend_tracking/test_spend_event.py` | `test_compact_response_does_not_dump_the_whole_response` (254) | A `choices` field serializer that raises proves compaction never serializes choices |
| `tests/unit/proxy/hooks/test_model_max_budget_limiter.py` | `test_cache_state_is_not_serialized_when_debug_logging_is_off` (533) | With DEBUG off, a cache value whose `__str__` marks itself is never serialized by the debug dump |

Test placement is correct: each test file mirrors the `litellm/` path of the module it covers, and the changes extend existing mapped files instead of creating new ones. New tests fail when the guarded behavior is reverted: removing the filtered dump calls the raising `choices` serializer, removing the raw-body size branch counts inline instead of offloading, and removing the DEBUG guard serializes the marked cache value

Known remaining gaps, all accepted for this release: no automated integration test runs the real `python -m granian` binary or asserts connection distribution across workers, so that evidence rests on the dev and prod checks below. SIGINT, exit code 0 mapping, and the post-SIGKILL timeout print branch are also not covered by unit tests. The CLI help text for `--num_workers`, `--granian_backlog`, and `--granian_backpressure` still describes the pre-fix single shared Granian process: in isolated mode each process passes `--workers 1`, keeps its own backlog, and an omitted backpressure defaults to `backlog // 1` per process. That help text was left unchanged so the branch runtime source stays byte-identical to the deployed digest, and it should be corrected in the next gateway image build

## Dev and prod proof

Dev proof used image digest `sha256:a3debd4863925ea1a4898617ee3802c22689fd864e879212158eb04aa3cad17c` built from commit `8c709d66c42`, tested through `kubectl -n adeo-litellm port-forward svc/litellm-proxy-dev 14001:4000`

- `/health/liveliness`, `/health/readiness`, and `/v1/models` returned 200
- `make smoke-fast` with a temporary scoped key: 35 passed
- 44 sequential fresh connections distributed 8/7/7/6/6/5/3/2 across all 8 worker PIDs
- Real non-streaming and streaming chat requests returned 200, and a rollout restart completed cleanly
- Dev was scaled back to 0 and its canonical 8-CPU request restored

Production rollout history and the live state are in [deployment](../deployment.md) and [the 2026-12-29 release note](../reports/jya0-v1.108.34-so-reuseport-release.md). Rollout result: 6/6 ready pods on the same digest with zero restarts, public `/health/liveness` 200, authorized `/v1/models` 200 with 33 models. Each pod ran one litellm supervisor, one PgBouncer, eight Granian masters and eight Granian worker children, and showed eight listening sockets on port 4000, one per Granian master. 44 fresh connections on a prod pod spread 9/6/6/6/6/5/5/1 across all eight workers

Canonical rollback package: `deploy/rollback/prod-live-20261229b/`, which restores the prior `sha256:d2fd30c3187539a9c0ea805e06fd582bbb8e2c5c2304923a7aa88d4a1d818451` baseline. Both the rollout and rollback commands were validated end to end through a non-mutating `kubectl` shim before the rollout

## Monitoring after rollout

Four read-only watchers and three audit agents observed production after the rollout. Periods are UTC on 2026-12-29

- Worker spread check: all six pods showed eight listening sockets each, and 48-connection tests per pod put the largest worker share at 18.8 to 22.9 percent
- Tens of milliseconds of gateway overhead stayed flat while in-flight requests rose about five times above the pre-fix baseline. End-to-end latency rose with backend LLM latency, not with gateway overhead
- First surge wave (07:34 to 07:45): in-flight peaked near 1,680, about 2.5 times baseline. Admission queued and rejected counters stayed at 0. Overhead p50 was mostly 22 to 99 ms, and tail queue p95 rose to 414 ms at the end of the wave. Zero throttling, zero pod restarts, balanced workers, healthy datastores
- Second wave (08:08 to 08:19): in-flight declined from about 1,638 to 915-980, with 14 to 26 in-flight per worker against the 320 per-worker admission cap
- CPU throttling stayed effectively zero: about 0.0175 percent of periods, with the busiest pod at 1.81 of 16 cores
- The 4x in-flight target (about 2,700 to 3,600) had not arrived in the observed windows

## Superseded approaches and removed follow-ups

These earlier ideas were not used, were removed, or no longer apply

- Ingress keepalive tuning as the fix for connection skew: not pursued. The kernel-side connection hash across `SO_REUSEPORT` sockets solved the skew without touching ingress
- `--granian_workers_lifetime` recycling: removed in Wave 4 (`0e1003fb36f`) because a recycle bypasses `/health/drain` and can cut active streams. The isolated supervisor forwards the flag if it is ever set, but base, dev, and prod omit it. The 12-hour recycle census and the option 1 and option 2 recycle follow-ups are historical and no longer pending
- The 2026-12-27 draft configuration (4 workers per pod, 32 in-flight with no queue, 64-entry `model_max_parallel_requests` cap): superseded by the 2026-12-28 configuration and then by this rollout
- A model-level concurrency cap: removed from base, dev, and prod; limiter support remains in code but is unset
- `asyncio.to_thread` for large input-token counting: replaced by the shared `offload_token_count` limiter so concurrency is bounded

## Related docs

- [Deployment](../deployment.md)
- [Rollback runbook](../runbooks/rollback.md)
- [After optimization](after-optimization.md)
- [Gateway 503 outage incident report](../incidents/2026-12-23-gateway-503-probe-restart-loop/incident-report.md)
- [Granian worker recycle census (historical)](granian-worker-recycle-engine-census.md)
- `deploy/README.md` for the manifest inventory and capacity table
</file_text>
