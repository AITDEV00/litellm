# Option 2 production rollout: PgBouncer enablement (2026-11-30)

**Status:** enabled in production on 2026-11-30 on top of the frozen option 1
lifecycle image, and verified through a live-traffic window with zero pool
waits. The option 1 natural-recycle observation remains separately pending;
this page makes no recycle-proof claim

**Historical note (2026-12-29):** the recycle under study was removed in Wave 4
(`0e1003fb36f`), so recycle-through-pooler is no longer pending. This page is a
dated execution record; current deployment shape is in [deployment](../deployment.md)
and [the SO_REUSEPORT fix record](so-reuseport-worker-isolation-and-overhead-fixes.md)

Companion to `prod-rollout-option1-lifecycle-result.md`. The pooler is the
existing first-class support in `litellm/proxy/db/pgbouncer.py`; nothing was
rebuilt

## What changed

| Item | Value |
|---|---|
| Manifest change | one env add on the gateway container: `LITELLM_PGBOUNCER_ENABLED=true` |
| Image | `sha256:92fe45b8dee7…` — byte-identical to option 1, NOT rebuilt |
| Deployment revision | 59 -> 60 (apply) -> 60 (restart), RS `686799f8f5` |
| Defaults kept | `max_db_connections=20`, `max_client_conn=1000`, transaction mode (verified live via `SHOW CONFIG`) |
| Prisma pool | `database_connection_pool_limit` untouched |
| Rollback point | revision 59 / the same image digest: remove the env var or `rollout undo --to-revision=59`; the option 1 image stays in service either way |

Approval: Gate B package presented 2026-11-30T04:15Z with the pre-change
census, the single-env diff, and the independent rollback point; user approved.
Pre-change Deployment YAML (revision 59) is captured in the protected evidence
directory

The scoped apply was the same shape as option 1: `kubectl diff -k` confirmed
the only spec-level change was the env add, but the full kustomize apply would
also create an unapplied rustfs bootstrap Job and bump the broker
NetworkPolicy, so only the rendered `litellm-proxy` Deployment object was
applied, followed by the deploy target's own restart command. No other object
changed

## Pre-change census (04:11Z)

Both option 1 pods (revision 59): 4 supervisors, 4 engines (one per worker),
0 PPID-1 orphans, 0 pgbouncer processes. DB backends by source: 35 + 32 idle +
1 active + 1 idle-in-transaction = 69 from the gateway, broker 8, zero
`Unexpected exit` lines across both pods' full lifetime. Pod RSS 4045/3975 Mi

## Verification (04:41-05:05Z)

Both new pods run the unchanged option 1 digest, 2/2 Ready, 0 restarts. Each
pod has exactly one `pgbouncer` process listening on `127.0.0.1:6432` (hex
`1920` in `/proc/net/tcp`), no orphan pooler processes. All four worker
processes per pod carry a runtime `DATABASE_URL` of `127.0.0.1:6432` with
`pgbouncer=true` (read from process memory; never printed)

`SHOW CONFIG`: `default_pool_size=20`, `max_db_connections=20`,
`max_client_conn=1000`, `pool_mode=transaction`. `SHOW POOLS`: the `litellm`
pool with `cl_waiting=0` and `maxwait=0` on both pods, 6-7 server connections
each, well under the cap of 20 per pod under real concurrent traffic.
`SHOW STATS`: thousands of transactions routing through each pooler within the
first minutes (3021 and 3343 xact counts at capture)

DB backends by source dropped from 69 to 13 (6 + 7 idle), broker unchanged at
8. The count sits above dev's 2-per-pod because prod carries real concurrent
traffic; the invariant is the cap and the zero wait time, both held. Pod RSS
fell to 2767/2849 Mi from 4045/3975 Mi

Health: public `/health/liveness` 200, authenticated readiness
`healthy | db connected`. Authorized inference: a real chat completion on
`deepseek-ai/DeepSeek-V4.1-Flash` returned 200 with usage in 0.47s; ~4617 spend
rows were written in the preceding hour of real traffic, proving the write
path. A multi-statement transaction (BEGIN, two statements, COMMIT) through
port 6432 committed. Latency probes: readiness ~0.22s and `/v1/models` ~0.23s
(3 samples each), within the option 1 band

Error scan: zero pool-timeout / maxwaiting / no-more-connections lines and
zero `Unexpected exit` lines on both pods. The only tracebacks present are the
same classes as the option 1 baseline (auth 401/403s, smoke key-cleanup 404s,
one upstream drama-3 404, pyannote unmapped provider), none pool-related. The
KEY-free smoke contract tier passed 25/25, the same tier that passed on option
1

## Not proven

The option 1 natural-recycle observation (~2026-11-30T05:56Z first
generation) had not arrived at execution time and remains a pending scheduled
observation in the option 1 page. No worker recycled during this session's
window, so "orphans stay zero through a recycle while the pooler is enabled"
is still unproven on prod. The pool cap's backpressure behavior under a
connection storm is also unexercised; only normal traffic has been observed

## Rollback

Independent of option 1: remove the env var from the prod overlay (or
`kubectl -n adeo-litellm rollout undo deployment/litellm-proxy
--to-revision=59`). The option 1 image digest `92fe45b8…` stays in service
either way. After rollback verify: zero `pgbouncer` processes, direct DATABASE_URL
routing restored, health 200, and the option 1 engine census still holds. If a
rollback is kept in service, reconcile the overlay pin with a reviewed commit
