# Dev PgBouncer A/B result

**Status:** measured in dev on 2026-11-29. The opt-in was removed after the measurement and dev is back on the direct route. Nothing here is a production decision

Companion to `granian-worker-recycle-engine-census.md`, covering the optional pooler experiment from `prisma-shutdown-pgbouncer-verification-rollout-plan.md`

## Setup

Both arms ran the same dev image, `litellm-src:jya0-v1.108.5-dev` manifest digest `sha256:9f8957a6c291…`, at source commit `c24dd8ccfee`, one Granian worker. The only difference between arms was the env var `LITELLM_PGBOUNCER_ENABLED=true` on the on-arm, with `max_db_connections` left at its existing default of 20. Dev Deployment revisions were 215 (off), 216 (on) and 217 (restored)

The dev pod has no `DATABASE_URL` env var: it uses the discrete `DATABASE_HOST`/`USERNAME`/`PASSWORD`/`NAME` vars from the CNPG dev secret, and `proxy_cli.py` assembles the URL before the enable branch reads it. So enabling the pooler is one env var on the existing image, no rebuild. The pooler binary in the image is PgBouncer 1.26.0

## Routing proof

The on-arm pod ran a `pgbouncer` process, and the workers' runtime `DATABASE_URL` pointed at `127.0.0.1:6432` as user `litellm_pgbouncer` with `pgbouncer=true` (the URL was read from process memory for the check and never printed). `SHOW POOLS` reported the `litellm` pool in transaction mode with `cl_active=3`, `cl_waiting=0`, `sv_idle=2` and `maxwait=0`. `SHOW STATS` reported 295 server assignments, 295 transactions and 1509 queries with a cumulative wait time of about 39ms, and a real multi-statement transaction (BEGIN, three statements, COMMIT through port 6432) succeeded

## Measurements

All via the dev port-forward, never the public ingress. The workload was a 21-request read battery plus three real chat completions through a throwaway `llm_api` key that was deleted afterward, along with six-sample latency sets per endpoint

| Metric | Pooler off | Pooler on |
|---|---|---|
| HTTP errors (21-request battery) | 0 | 0 |
| Chat completions | 3x 200, median 406ms | 3x 200, median 618ms |
| `/v1/models` median | 256ms | 327ms |
| `/key/list` median | 263ms | 346ms |
| `/health/readiness` median | 314ms | 303ms |
| `/user/list` median | 343ms | 362ms |
| `/global/spend/tags` median | 298ms | 301ms |
| DB backends from pod IP | 10 idle | 2 idle |
| Engine RSS | 147MB | 21-23MB |
| Pod total RSS | 1422MB | 1246-1320MB |
| Engine census | 1 worker, 1 engine, 0 orphans | 1 worker, 1 engine, 0 orphans |

Spend rows were written on both arms, proving the write path ran through the pooler. The on-arm key's spend totals zero because GLM-5.3-Flash cache-read pricing rounds to zero, not because writes were lost

## Reading

The pooler is functionally correct on dev: transaction pooling with no wait events, no HTTP or transaction errors, multi-statement transactions intact, and it collapses the pod's database footprint from 10 backends to 2 and engine RSS from 147MB to about 22MB. The cost is a flat tens-of-milliseconds overhead per DB-backed request, plus a first-call pool warmup. No reconnect or memory regression appeared

Sample sizes are small: six per endpoint, three chat calls per arm. This is a bounded dev A/B, not a load test, and the on-arm's concurrency ceiling was never stressed because one worker cannot produce enough parallel queries to hit the cap of 20. A production decision would need the four-worker shape and real traffic volume before the latency and ceiling numbers mean anything

## Rollback evidence

The opt-in was removed at 2026-11-29T07:04:38Z. The restored pod (revision 217) has zero `pgbouncer` processes, the direct route back, liveness/readiness/models all 200, one worker with one engine and zero PPID 1 orphans, and 3 idle backends from its IP. Both A/B workload keys were deleted and a count of `phase4%` key aliases returns zero. The pre-change deployment YAML is captured outside the repository with the other evidence
