# Option 1 production rollout: Prisma lifecycle image (2026-11-29)

**Status:** rolled out to production on 2026-11-29 and healthy through two
observation windows. The natural 12-hour worker-recycle generation was **pending**
(it lands ~2026-11-30T05:56Z), so option 1 was deployed and verified but not yet
recycle-proven. Option 2 (PgBouncer) had not started

**Historical note (2026-12-29):** the recycle under study was removed in Wave 4
(`0e1003fb36f`), so the pending recycle observation is closed and no longer
needed. This page is a dated execution record; current deployment shape is in
[deployment](../deployment.md) and [the SO_REUSEPORT fix record](so-reuseport-worker-isolation-and-overhead-fixes.md)

Companion to `prisma-shutdown-pgbouncer-verification-rollout-plan.md`. This page
records only the option 1 execution; the pre-change baseline numbers live in the
plan and in the dev runbook `granian-worker-recycle-engine-census.md`

## What was promoted

| Item | Value |
|---|---|
| Source commit | `5b9d096acbb` (contains `f61dbcae559`, `84ea7d20eed`, `c24dd8ccfee`) |
| Image tag | `litellm-src:jya0-v1.108.5-prod` |
| Manifest digest (registry-verified) | `sha256:92fe45b8dee7c6e3cf2fe1eebed0cc0d32499451be1799d0a250f2b50cbe3789` |
| Pre-change image | same tag at `sha256:754159cc12a7…` (Nov-26 OOM-fix build) |
| Deployment revision | 57 -> 58 (apply) -> 59 (restart), RS `667c7b5c65` |
| Rollback point | revision 57 + captured Deployment YAML in the protected evidence dir |

The `make -n litellm-src-deploy-prod` review showed the kustomize apply would
also create an unapplied `base/rustfs` bootstrap Job and bump a broker
NetworkPolicy generation, both unrelated to this approval, so the rollout
applied **only the rendered `litellm-proxy` Deployment object** and then ran the
target's own restart command. No other object changed

## Migrations

Repo-minus-ledger was empty before the rollout: the two newest migrations
(`20261124120000` spend views, `20261126120000` rollup aggregate) were already
applied on prod (finished 2026-11-26T12:22Z), and `schema.prisma` is unchanged
since the Nov-26 image pin. Boot ran zero new migrations, and an image rollback
has no schema coupling

## Verification results (2026-11-29T17:56-18:17Z)

Both pods run the approved digest, 2/2 Ready, zero restarts. Public ingress
`/health/liveness` and `/health/readiness` 200; authenticated readiness reports
`status: healthy, db: connected`; `/key/list`, `/user/list`, `/model/info` 200
through the master key

Engine census, both pods: 4 supervisors, 4 live workers, **0 PPID-1 orphans**
(vs 15 + 16 on the pre-change pods), 0 defunct, one engine per worker. DB
backends from the two pods dropped from 72 + 83 = 155 to 12 + 12 = 24 right
after the rollout (the orphan engines' idle pools left with them), stabilizing
at 19 + 15 = 34 after warm traffic. Broker's 8 sessions unchanged. Pod RSS
~3.0-3.1 GB each under full traffic, well under the 16 Gi limit

Smoke: the KEY-free contract tier passed 25/25 after excluding six known
non-image failures (five require a scoped `llm_api` key that prod policy does
not mint for smoke, plus one model-metadata check on controller-managed token
budgets). `/v1/voices` flapped once during the full-suite run: the suite's own
TTS contract probes put `fishaudio/drama-3` in cooldown after the upstream TTS
provider returned a 404; it recovered to 200 and the voice tier passed 5/5
standalone. Authorized inference smoke: one real chat completion on
`deepseek-ai/DeepSeek-V4.1-Flash` returned 200 with usage; ~1096 spend rows
were written in the following 5 minutes (real customer traffic was flowing
through the rollout)

Two 5-minute log windows: zero `Unexpected exit from worker-`, zero Prisma /
disconnect / pool-timeout lines, zero lifecycle errors. The only error classes
present (upstream provider 404s, `pyannote/community-1` unmapped-provider 400,
auth 401s from unauthenticated probes) match the pre-change baseline's error
profile exactly

## Pending

The first natural Granian worker-recycle generation lands around
2026-11-30T05:56Z (pods started 17:56-17:57Z, `granian_workers_lifetime 43200`).
The dev runbook's four-generation census proved the bounded close on this exact
code, but the contract requires observing one natural recycle on prod before
calling option 1 production-proven. That observation is scheduled as a
follow-up: run the sanitized census before and after ~05:57Z and compare
engine parentage and DB backends, expecting one engine per live worker and zero
PPID-1 orphans

If the recycle observation fails (orphans, defunct engines, or `Unexpected
exit` lines), roll back with
`kubectl -n adeo-litellm rollout undo deployment/litellm-proxy --to-revision=57`
(or the captured YAML) and re-verify ingress health plus the census. No schema
or secret rollback exists

## Not done

The option 1 natural-recycle observation remains **pending**: the first
generation was scheduled for ~2026-11-30T05:56Z and had not arrived when
option 2 was executed (2026-11-30T04:40Z, see
`prod-rollout-option2-pgbouncer-result.md`). Run the sanitized census after
that boundary and compare engine parentage and DB backends, expecting one
engine per live worker and zero PPID-1 orphans, then update this page

If the recycle observation fails (orphans, defunct engines, or `Unexpected
exit` lines), roll back with
`kubectl -n adeo-litellm rollout undo deployment/litellm-proxy --to-revision=57`
(or the captured YAML) and re-verify ingress health plus the census. No schema
or secret rollback exists

Option 2 (PgBouncer opt-in) is no longer "not done": it was enabled on
2026-11-30 as a separate release on this frozen image, recorded in
`prod-rollout-option2-pgbouncer-result.md`. The option 1 recycle-pending status
is unaffected by it
