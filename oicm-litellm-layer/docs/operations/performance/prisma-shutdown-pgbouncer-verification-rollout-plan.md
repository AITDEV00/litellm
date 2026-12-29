# Prisma shutdown and PgBouncer verification rollout

**Status:** Proposed verification and release plan, dated 2026-11-29. No environment write, image publication, pooler enablement, or production rollout has been approved by this document. A Dated deployment observation of the source data for the two workstreams is recorded below. Stop and recompute, not assume

**Superseded state note (2026-12-29):** this plan reflects the 2026-11-28/29 deployment observation (prod 2 replicas with 4 workers each, `maxSurge: 1` / `maxUnavailable: 0`). Both workstreams were later rolled out and the recycle gate this plan exists for is closed: `--granian_workers_lifetime` was removed in Wave 4 (`0e1003fb36f`), and since the 2026-12-29 SO_REUSEPORT rollout multi-worker Granian runs as isolated single-worker processes (see [the SO_REUSEPORT fix record](so-reuseport-worker-isolation-and-overhead-fixes.md)). Current base deployment is 6 replicas with 1 supervisor, 8 Granian masters, and 8 Granian worker children per pod, admission 320 in-flight + 64 queued / 2.0s, `maxSurge: 0` / `maxUnavailable: 1`, and 8 CPU / 24Gi request and 16 CPU / 64Gi limit. Before executing any step, re-read live state and [deployment](../deployment.md) / `deploy/README.md` rather than depending on the values recorded here

## Objective

Prove that the current bounded Prisma shutdown change keeps one engine per live worker through Granian worker recycling, and use that evidence to gate rollout of existing commits. Optionally measure the existing in-container PgBouncer in dev, only after the lifecycle verification passes. No new engine ownership, reaper, cache, pooling, or observability implementation is authorized here

This plan corrects two earlier wrong estimates. Prisma's actual pool fallback is 10 per engine; the initial 100 value in the CLI is overwritten. At the plan-time two pods and four workers, the maximum writer pool was 80, not 800; the current fleet is 6 replicas x 8 workers with `database_connection_pool_limit: 6`. A healthy client cannot exceed its own pool limit, so allocation leakage must be tested by process ownership and database provenance, not inferred from a total backend count. Without that census proof, no claim of a single root cause or complete incident resolution is justified

The second correction is important for verification: **uvicorn/gunicorn run a supervisor orphan reaper but the Granian server path does not call it**. Clean handler shutdown can retire an engine correctly while a worker's parent-docked orphan can still survive. Healthy HTTP requests and green unit tests do not prove orphan prevention

## Existing verified work, out of scope for reimplementation

The current branch contains `f61dbcae559` and `84ea7d20eed`. In `PrismaWrapper.disconnect()` in the repository's `litellm/proxy/db/prisma_client.py`, raw engine identity is preserved, the real close runs off the event loop, and only a failed or timed-out close retires that captured engine. No new variant or retry of this method should be created by the worker

The two commits were dev-proven earlier by a real disposable engine that stalled shutdown: bounded timeout around 10.5 seconds rather than roughly 58, zero residual probe database sessions, ordinary close unaffected. The focused lifecycle suite passed at commit time. This plan must retest that exact behavior on the current image and prove the missing prod-shaped process lifecycle. See the preexisting untracked working-tree paths; never rewrite or discard them

The other bug of a database registry outage exposed as `Invalid model name` remains a separate contract fix. It is not conflated with engine housekeeping and its proof is not a pass criterion here

## Decision table

| Option | Cost, risk and merge region | Decision |
|--------|------------------------------|----------|
| Existing shutdown change already merged | Already written, narrow production and test edits | Verify and promote only after Granian recycling acceptance passes |
| Start existing bundled PgBouncer | Dormant first-class support in `proxy/db/pgbouncer.py`; image includes pinned PgBouncer 1.26.0; small deployment-only delta | Optional dev A/B experiment, not the first cause-fixing action and not automatic production rollout |
| Change `database_connection_pool_limit` from 10 | Only render-compatible config; does raise or lower actual concurrent server connection budget | Use only as a measured rollback/diagnostic experiment, not an arbitrary permanent number |
| Add PgBouncer defaults explicitly while enabling it | Two additional environment values in the same declarative manifest | Prefer leave default 20 for first proof; cap 10 is optional because four Prisma workers can otherwise expose 40 clients to one pool |
| Change PostgreSQL `max_connections` 200 | Restart and resource consequences; current manifest is 2 CPU / 8Gi request and 8 CPU / 16Gi limit, `shared_buffers 4GB`, `effective_cache_size 12GB`, `max_connections 500`, and live prod reports 500 after the 2026-12-28 restart | Do not change without actual database concurrency and memory evidence |
| New cache, registry cache, metrics endpoint, an alternate pooler or an automatic budget enforcer | New request/degrade or lifecycle semantics, extra code ownership, merge surface | Exclude from this work. Reuse existing startup `postgres_connection_budget_message`, CNPG exporter and pgbouncer `SHOW POOLS` measurements |

## Dated evidence, not present-day guarantees

On 2026-11-28T20:47:53Z the dev gateway `litellm-proxy-dev` had one worker and a digest ending `4e38b36c090503d...`. Prod `litellm-proxy` then had two pods and four workers (plan-time observation; current prepared shape is 6 replicas x 8 workers), with image ID `litellm-src:jya0-v1.108.5-prod@sha256:754159cc12a773d1ce253c701d20bf6315ccd8a3a155c31505bf4b8acc8c500b`. Those observations are a prior example, not a rollback target

The two prod pods carried 17 and 15 query-engine processes. Thirteen and eleven were adopted by PID 1 respectively, alongside the four live workers. This must be re-measured with a sanitized census. Every baseline measurement used in the release decision must include its collection time, Deployment revision and immutable image ID

An approximate total of 90 non-superuser database backends was observed in prod versus 200 configured `max_connections`, including non-gateway sessions. Historical 197 sessions did not mean 200 was too small, and quiet samples are not a capacity conclusion either. `READ_REPLICA` reader engines multiply connections separately and need their own count when present

## Hard safety and trust rules

- Pull before working and inspect branch/status, but never stash/pop for other agents' files. Documentation is shared work, so never `git reset --hard`, `git checkout --`, or delete a directory as a shortcut
- Secrets may only be read in process memory by an existing authenticated mechanism. No `print(os.environ)`, `DATABASE_URL` values, Secret base64 blobs, argument-echoed credentials or summaries containing them
- Do not change the salt key, controller credentials, secrets, schema or SQL data. Preprod/prod database checks are aggregate SELECTs only
- No shared public service stop, downgrade, forced failover, or background kill "to test". In a production preflight record the before object and do not run experimental SQL migrations
- Dev requests use `kubectl port-forward` only; the public hostname targets prod except its documented separate broker tunnel path. Do not call a public-host dev check a dev proof
- Production changes require an explicit acceptance of exact immutable image digest, manifest delta, window and rollback point. An old revision integer recorded in evidence is not a guarantee that revision survived

## Phase 1: read-only baseline and protected evidence

Follow the cluster tunnel procedure in [deployment access](../deployment.md). Verify the selected context includes `adeoaiengine` and cluster identity as documented, but do not hard-code a hostname copied from another environment

```bash
export KUBECONFIG="$HOME/.kube/alain-oicm.conf"
kubectl config current-context
kubectl cluster-info
kubectl -n adeo-litellm get deployments litellm-proxy-dev litellm-proxy
kubectl -n adeo-litellm get pods -o wide
```

Create a protected workspace outside the repository (mode 0700). Store per-environment deployment YAML/status, image IDs, ReplicaSets and aggregate private results. Save the **actual current pre-change image manifest digest and Deployment revision** immediately before writing. A mutable branch tag alone cannot be the rollback contract

Resolve the off-deployment source image reference via authenticated existing registry tooling. Never scrap that proof into a permission-error request repeatedly: the worker should fail with an actionable credential mechanism resolution

For each gateway pod, obtain process metadata without command arguments or environment values:

```bash
kubectl -n adeo-litellm exec "$POD" -c litellm -- ps -eo pid,ppid,comm,etimes
```

Record the number of Prisma engines matching PPID 1 versus live-worker children. Reconcile each live child with its owning worker, via sanitized parentage, and only log aggregate counts in the plan. Do not kill an engine to simulate or fix a measurement

For aggregate database observations, follow [credential and DB access guidance](../credentials.md). A privileged console may query per-database, `state`, `application_name` and gateway-source-IP counts without query text. Match source IP privately with the pod address; no literal application key/user list belongs in team evidence

```sql
SELECT state, count(*) FROM pg_stat_activity
WHERE datname=current_database() AND backend_type='client backend'
GROUP BY state;
SHOW max_connections;
SHOW superuser_reserved_connections;
```

Segment repeated samples by gateway source address from other tenants including broker, controller and scheduled jobs. Repeat over both idle and controlled bounded traffic; never issue hundreds of user requests without permission

## Phase 2: preflight code verification, current dev proof

The request authorizes local tests and docs changes but not an image push or rollout. Re-run existing unit modules for lifecycle and pooler only, then the four current gates scoped to actual branch base. Reconcile failures with the pre-existing source instead of editing coincidental environment files. The registry span-name and broad MCP test failure observed before may be pre-existing: reproduce at base before attributing

Documentation build is:

```bash
cd oicm-litellm-layer
.venv-docs/bin/mkdocs build
```

For read-only preview of reproducible publishing, use:

```bash
cd oicm-litellm-layer
make litellm-src-channel-tags
make -n litellm-src-release-dev
```

Inspect these existing lifecycle tests in the repository's `tests/unit/proxy/db/test_prisma_client.py` and the in-image proven call chain. Do not run mutation trials by modifying a shared upstream gateway; mutation tests belong only in local unit source run

**Approval gate 1. Request dev build/push/restart permission.** Only with approval, execute `make litellm-src-release-dev`. The target applies only the dev channel and waits for the rollout; `make deploy-dev` is broader and forbidden unless separately approved

Inspect each new pod's resolved `imageID` against what the Makefile published, ensure dev Service reaches dev pods, and prove the actual source commit is in the new running image. Do not derive proof only from the image tag name

Restart the explicit dev foreground terminal:

```bash
kubectl -n adeo-litellm port-forward svc/litellm-proxy-dev 14001:4000
```

Check liveness and authenticated filtered readiness with in-memory key; then follow `tests/smoke/AGENTS.md` for smoke-fast. For a scoped API key live model call, either obtain permission for a dev key and delete it afterward, or use a temporary key-restricted lab fixture that does not leak real consumers' authorization claims

## Phase 3: prod-shaped Granian recycle acceptance test

Worker reaper startup differs by ASGI server. During current source startup, `start_query_engine_reaper()` appears only on uvicorn multi-worker and gunicorn branches; `init_granian_server` does not call it. This makes the following process test mandatory even though single-worker dev already passed

**Approval gate 2. Request temporary dev manifest change for four workers and short recycle lifetime.** Use existing declared dev overlay; preserve current settings and render before apply. Four workers mirrored prod concurrency at plan time (current prod shape is 8 workers); choose an explicitly approved short bounded `granian_workers_lifetime` (400 to 600 seconds is adequate for at least two generations if health permits). Keep PgBouncer disabled for the entire lifecycle acceptance phase

Record process parentage and density before, through, and after at least two genuine worker lifetime generations, including retirement draining. Wait after each recycle until ordinary work has drained and the 90-second retirement window has elapsed plus modest scheduling allowance. At steady state expect one active engine per live worker and **no PPID 1 query-engine**. A failed close inside the budget must show an informative bounded failure and correct retirement record, not a misleading success

If a worker holds two unrelated engines or any orphan remains, stop; this proves the existing shutdown scope is insufficient for prod. The worker must describe exact process generations and lifecycle behavior, then request a separate narrowly scoped design to cover the Granian supervisor, not improvise a blanket-PID reap or broadly edit server code

Before continuing, restore the approved dev standard one-worker/no-short-recycle shape unless a subsequent pooler A/B gate explicitly keeps the test shape

## Phase 4: optional existing-PgBouncer A/B only

**Approval gate 3. Request dev temporary PgBouncer enablement.** Do not rebuild code or make registry/cache changes. Use `LITELLM_PGBOUNCER_ENABLED=true` in rendered deployment, retaining all other process settings. Start with default `max_db_connections=20`, because no unbacked arbitrary permanent cap is allowed; a cap-10 comparison can be a bounded second dev experiment where review needs tighter server pooling

The current supported code boots migrations before installing the pooled URL. It maps Prisma upstream TLS settings to pgbouncer `server_tls_*`, starts transaction pooling at loopback, adds `pgbouncer=true`, preserves Prisma-side `connection_limit` and uses its random local pool credential. Token refresh has its own pgbouncer test suite and updates its auth file in place. Read `proxy/db/pgbouncer.py` before enabling, especially if a read replica URL is set

The pool configuration can be viewed without disclosing secrets using the original URL parser on values kept in process memory, printing only hostname `127.0.0.1`, port `6432` and that query parameter `pgbouncer=true`. A new `kubectl exec ... printenv DATABASE_URL` may not reflect the supervisor's runtime rewrite, so do not use the shell value as proof

Using psycopg credentials parsed from the actual application pool route in memory, connect to database `pgbouncer` and run `SHOW POOLS; SHOW STATS;`. Store only aggregated nonsecret pool metrics. For true read concurrency, sum active, idle, used, tested, login server connections per pool. Should wait/eviction totals compare, not just maximum connections

A/B samples off/on with equivalent workload, window, and worker shape. Pause enough for connection recycling between them. Capture:

- HTTP errors, response shapes and actual model requests where authorized
- Prisma transactional behavior, not just ordinary reads
- pool wait events/timeouts and acquisition errors
- DB backends segmented by application and address
- request latency and pod resident memory distributions
- orphan census through at least two races of recycling boundaries

A passing health check is necessary, **not a proof**. If transaction errors appear or memory/reconnect behavior regresses, report and roll out of the opt-in while the good shutdown result remains independently retained. Keep the pool cap as evidence-dependent, and observe the full 12-hour prod recycle lifecycle after promotion rather than force-recycle prod for proof

## Phase 5: production review approval and promotion

Stop before this phase. Present dev image ID, exact implementation digest compare, test results in all gates, process-family proof, PgBouncer measurements (or a reason for not running them), final rendered manifest diff outside protected secrets, and how `schema.prisma` migration compatibility was reviewed for the entire source-image jump

**Approval gate 4. Explicit prod maintenance authorization, exact immutable digest and window.** The standard promotion route only after acceptance is:

```bash
cd oicm-litellm-layer
make litellm-src-release-prod-image
make -n litellm-src-deploy-prod
# Verify proposed rendered delta and saved revision/manual immutable rollback are correct.
make litellm-src-deploy-prod
```

Do not use whole-layer `make deploy`. Actual live target, context, image, source revision and manifest diff need fresh verification at execution; do not trust stale images pinned in this document

Preserve the prod replica, rollout strategy, PDB and worker-lifetime shape as verified at execution time (the plan-time shape was `replicas:2`, `maxSurge:1`, `maxUnavailable:0`; verify against the current base Deployment in `deploy/README.md` first). Do not scale/stop unrelated workloads, change controller or broker configuration, nor roll both images at once unless reviewed as a combined action

After rollout require both new pod `imageID`s match the approved digest, 2/2 Ready, zero unintended restarts, correct ingress health and filtered authenticated DB readiness, controlled real-API smoke, memory and backend declines consistent with the A/B forecast, and no extra query-engine process per live worker. Watch at least one routine natural 12-hour worker generation before calling it production-proven

## Post-acceptance observations and ongoing guardrails

Use existing CNPG metrics, existing model/gateway metrics and local pgbouncer `SHOW STATS` when needed. Do not add a polling collector solely to justify this change. A periodic low-volume engine census (expected versus actual worker children) may be considered in a separate operational runbook if leak detection savings justify it

Sample daily at first, then over normal worker recycling, testing no temp test keys or old issued API keys remain. Preserve evidence outside the public repo if it has sensitive topology or identifiers

## Exact rollback and verification after rollback

Scope rollback to gateway image/manifest changes, not broad `deploy/rollback/` bundles; controller, DB, Redis, certificates and domain routing are out of scope. Confirm the entire chosen source-image range does not include a one-way schema change before taking action; if it does, obtain separate DB rollback and proof planning

For dev, restore the captured prior immutable `imageID` image reference (not merely an older mutable tag), wait, recreate the dev port-forward, and re-run liveness/readiness/smoke and process census

For prod, if fully verified saved Deployment and revision are available, `kubectl rollout undo deployment/litellm-proxy --to-revision="$CAPTURED_PROD_REVISION"` scoped to `adeo-litellm` is the normally preferred one-target rollback; otherwise apply the captured template in protected evidence. Ensure restored pod image digests equal the saved pre-change reference and both Ready conditions hold

Always remove temporary PgBouncer opt-in independently and verify the corrected route. Do not alter salt keys or persistent credentials as a rollback. A pool-timeout regression is a stop trigger as much as a failed liveness; so are unexplained newly adopted engine children and any breach of confidential fields into logs/evidence

## Final reporting contract

Finish with the tested matrix: environment, worker count, ASGI server, actual image ID and source commit, PgBouncer off/on cap, generations observed, engine PPID summary, DB-side attribution counts at baseline and over time, timeouts/cancellations, API correctness, RAM and pgbouncer waiting. Clearly distinguish accepted, blocked, optional not-run experiments, and any remaining customer-visible outcome not covered

Commit only the executed work and document that no production claim exists without its measured proof. Record all user approvals that authorized dev/prod writes in chronological order outside the public text if they contain environment-specific secrets

## Worker prompt

The prompt supplied in the handoff with this document is the short contract for executing this plan. The plan text wins if a test case, no-unrelated-fixes rule or approval gate is abbreviated there
