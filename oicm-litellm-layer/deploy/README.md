# Deploy folder: what is here, and the state it describes

State described by these manifests: the 2026-12-21 baseline (broker, sidecar,
controller) plus the jya0-v1.108.34 gateway, rolled out to prod on 2026-12-28
and updated on 2026-12-29 with the SO_REUSEPORT worker isolation fix.
Live prod runs the pinned jya0-v1.108.34-prod digest
`sha256:a3debd4863925ea1a4898617ee3802c22689fd864e879212158eb04aa3cad17c` on
six ready pods, and dev is scaled to 0 after serving as the pre-rollout proof
environment. This file records what the manifests say,
how they are applied, and the parts that are not obvious from reading them.
When live and these files disagree, live wins and one of them is wrong; find out
which before changing anything.

## Layout

```
deploy/
├── base/          shared by both environments
│   ├── gateway/   proxy Deployment, config, secrets, kustomization
│   ├── rustfs/    rustfs StatefulSet, Service, ConfigMap, NetworkPolicy
│   ├── rustfs-bootstrap/  bucket bootstrap Job, separate kustomization
│   └── shared/    hooks ConfigMap and Redis password Secret content
├── overlays/
│   ├── prod/      prod patches + separate rustfs-bootstrap overlay
│   └── dev/       dev patches, nameSuffix: -dev, isolated shared copies
├── prod/          objects applied OUTSIDE the overlay (discovery controller, postgres
│                  cluster, legacy/cache/coordination Redis, ingress, janitor, servicemonitor)
├── dev/           objects applied OUTSIDE the overlay (dev equivalents)
├── oicm/          OICM tenant provisioning (not part of the gateway rollout)
└── rollback/      point-in-time snapshots with a restore script
```

## How to apply

The overlay is the single entry point for the gateway stack. Neither overlay
renders the rustfs bootstrap Job. Prod applies go through the guarded wrapper,
which renders the overlay, rejects excluded objects, and only then calls kubectl:

```bash
python3 scripts/guarded_apply.py dev --target gateway
LITELLM_PROD_APPLY_APPROVAL=approved \
  LITELLM_PROD_APPROVAL_REFERENCE=<approval-or-change-ref> \
  python3 scripts/guarded_apply.py prod --target gateway
```

The wrapper is the documented single prod apply path. The Makefile prod apply
targets (`prod-gateway`, `prod-gateway-scoped`, `prod-controller`, `deploy`,
`litellm-src-deploy-prod`) all run `prod-apply-guard` and invoke the wrapper
before touching the cluster.

`kubectl apply -f <path>` takes exactly one path (a directory or a file), and
`--exclude` does not exist. `kubectl apply -f <dir>` silently skips non-YAML
files. Use `-k` on the overlay.

### Prod apply approval gate

Every prod apply requires explicit approval. Both environment variables must be
set for the guard to pass: `LITELLM_PROD_APPLY_APPROVAL=approved` and
`LITELLM_PROD_APPROVAL_REFERENCE=<approval-or-change-ref>` with a non-empty
reference. If either is missing, the guard exits 1 before any kubectl call.
`scripts/release_apply_inventory.py` marks every prod-owned or shared applier row
with `approval: explicit prod rollout approval` using its explicit `environment`
field, and `scripts/guarded_apply.py` enforces that guard for both
`--target gateway` and `--target bootstrap`:

```bash
python3 scripts/release_apply_inventory.py --check-apply-guard prod   # exits 1 without approval
LITELLM_PROD_APPLY_APPROVAL=approved \
  LITELLM_PROD_APPROVAL_REFERENCE=<approval-or-change-ref> \
  python3 scripts/guarded_apply.py prod --target gateway   # exits 0
```

Before any prod apply, run the read-only preflight checks:

```bash
python3 scripts/guarded_apply.py prod --check-only   # fails closed without approval
kubectl kustomize deploy/overlays/prod | kubectl apply --dry-run=server -f -
kubectl diff -k deploy/overlays/prod   # exit 1 means a diff was found
LIVE_MAX=$(kubectl -n adeo-litellm get cluster adeo-litellm-postgres \
  -o jsonpath='{.spec.postgresql.parameters.max_connections}')
test "$LIVE_MAX" -ge 500 || {
  echo "blocked: live Postgres max_connections=$LIVE_MAX; the six-pod budget requires at least 500"
  exit 1
}
```

A `max_connections: 200` cluster is insufficient for the production connection
budget: the six-pod base demand is 199 upstream connections against 197 usable
(200 minus 3 superuser reserve). Live prod reports 500 after the 2026-12-28
restart; keep this preflight guard so the overlay cannot be applied on an
underprovisioned cluster, including after a rollback restores the 200 baseline.

The dev guard allows dev applies without the prod approval variables
(`--check-apply-guard dev` exits 0).

### RustFS bootstrap apply order

The bootstrap Job lives in `deploy/overlays/<env>/rustfs-bootstrap` and is never
rendered by the main overlays. Required order:

1. Apply the main overlay for the environment (`--target gateway`), which
   creates the `litellm-rustfs-bootstrap` ConfigMap and
   `litellm-rustfs-credentials` Secret the Job references.
2. Apply the bootstrap overlay through the same wrapper with
   `--target bootstrap`:
   `python3 scripts/guarded_apply.py dev --target bootstrap`, or for prod only
   after approval:
   `LITELLM_PROD_APPLY_APPROVAL=approved LITELLM_PROD_APPROVAL_REFERENCE=<ref> python3 scripts/guarded_apply.py prod --target bootstrap`.
   The wrapper fails closed if the Job's references are absent from the main
   overlay render, and prod fails closed without approval.

Both environments set `SESSION_IDENTITY_LEGACY_DUAL_READ=true` for the rollout
window so pods keep reading the legacy session-identity path until every
gateway pod runs the chunked store.

The base Deployment sets probe `timeoutSeconds: 5` and `failureThreshold: 5`
on both readiness and liveness, plus `terminationGracePeriodSeconds: 120`.
The Kubernetes defaults (1s timeout, 3 failures) killed the gateway pods when
the Python event loop stalled >1s under streaming load (2026-12-23), causing
503 outages; the 120s grace lets granian drain in-flight streams before
SIGKILL.

The base Deployment also runs a `preStop` python3 hook with no fixed sleep. It
writes `drain-requested` in the mounted `emptyDir` state directory, fans out
`max(1, workers * 4)` concurrent GETs to `http://127.0.0.1:4000/health/drain`
with the `X-Drain-Token` header from `DRAIN_ENDPOINT_TOKEN`, and waits until
every worker's `worker-<pid>.done` status file exists or its budget expires. The
script derives its budget from `GRACEFUL_SHUTDOWN_TIMEOUT=80` and
`LITELLM_TERMINATION_GRACE_PERIOD_SECONDS=120`:
`min(graceful + 5, grace - max(1, min(grace * 0.2, 15)))`, which is 85s here and
leaves headroom below SIGKILL. A worker that never signals times out at the
budget rather than hanging. The token comes from `Secret/litellm-drain-token`
(dev gets a different token in `Secret/litellm-drain-token-dev` from the dev
overlay patch). `general_settings.enable_drain_endpoint: true` enables the
endpoint in every environment.

Prometheus scrapes the dedicated metrics listener on container and Service port
`4001` (`name: metrics`), configured by `PROMETHEUS_METRICS_PORT=4001`; both
ServiceMonitors use `port: metrics`, `path: /metrics/` and `scrapeTimeout: 20s`.
The main-port `/metrics` keeps `require_auth_for_metrics_endpoint: true` and is
not the scrape target. Port 4001 is cluster-internal and unauthenticated. It must
stay off ingress; do not add it to any Ingress backend or expose it outside the
cluster.

### Gateway overload controls and cache policy

Under overload the gateway admits at most `max_in_flight_requests_per_worker: 320`
per worker and queues 64 requests (`max_queued_requests_per_worker: 64`,
`admission_queue_timeout_seconds: 2.0`), so excess requests get a bounded wait or
503 with `Retry-After` instead of an unbounded backlog. Granian's own queue is
bounded by `--granian_backlog 4096` and `--granian_backpressure 512`. Health and
metrics paths stay exempt. The six-pod deployment runs `maxSurge: 0` and
`maxUnavailable: 1`, leaving five pods and 12,800 admission slots during rollout.
The PodDisruptionBudget uses `maxUnavailable: 1`, so a node drain evicts one pod
at a time and keeps five healthy; there is no `--granian_workers_lifetime`
recycle because a worker recycle bypasses `/health/drain` and can cut active
streams. The flag is still forwarded to each isolated Granian process if set, and
the top-level supervisor treats any isolated Granian process exit as fatal.
`SESSION_IDENTITY_SHADOW_TEACH=false` disables shadow teaching in both
environments.

`/health/backlog` reports counters for the single worker process that served the
request (`scope: "worker"`, `worker_pid`), not a pod or fleet aggregate; use the
multiprocess Prometheus series (`litellm_in_flight_requests`,
`litellm_admission_*`) to aggregate across workers and pods. The collector
producer exports `litellm_collector_queue_depth` and the
`litellm_collector_events_{queued,sent,fallback,dropped}_total` counters, and logs
availability transitions once per change instead of on every retry.

`general_settings.model_max_parallel_requests` can cap a model group across
every worker and replica. The v3 limiter turns an entry into a `model` descriptor
backed by the existing Redis concurrency gauge, resolves the requested name and
its canonical model group, and releases the slot on success, failure, and client
disconnect. It is unset in base, dev, and prod so the gateway imposes no
model-level concurrency cap; if a deliberate cap is needed later, key it by the
canonical model group name. Per-key, team, and org limits and admission control
still apply. Set a model's RPM/TPM row when HTB priority sharing is required.

Response caching keeps small deterministic streaming and non-streaming responses:
`cache_streaming_responses: true`, `max_response_bytes: 65536`, and
`max_connections: 256` per worker. Streaming responses are assembled
incrementally without retaining every chunk, and cache payloads are serialized
once; writes above 65536 bytes are skipped and counted as
`litellm_cache_writes_skipped_total{reason}` (`max_response_bytes`).

Auth user lookups coalesce concurrent misses and back off per user for one second
after a transient DB failure; budget-lookup failure warnings are throttled to one
per entity every 30 seconds. HTB skips its post-call token-counter Redis writes
when the model has no TPM configured.

The release adds dedicated cache and coordination Redis StatefulSets/Services in
namespace `redis` and leaves the existing `litellm-redis` StatefulSet untouched as
the rollback target. The cache instance uses 32gb maxmemory, `volatile-lru`, a
128Gi PVC, requests 2 CPU / 8Gi and limits 8 CPU / 48Gi, `maxclients 65536`, and
`tcp-backlog 4096`. The coordination instance uses 16gb maxmemory, `noeviction`, a
32Gi PVC, requests 2 CPU / 4Gi and limits 4 CPU / 24Gi, and `maxclients 32768`;
limiter and gauge keys cannot be evicted there. The prod gateway config points
`cache_params` at
`litellm-redis-cache.redis.svc.cluster.local` and `coordination_redis` at
`litellm-redis-coordination.redis.svc.cluster.local`, reusing the existing Redis
password secret. The Postgres manifest requests 2 CPU / 8Gi memory and limits
8 CPU / 16Gi with `shared_buffers 4GB`, `effective_cache_size 12GB`, and
`max_connections 500`. That static parameter took effect at the 2026-12-28
Postgres restart and live prod reports 500; only the canonical rollback package
pins the earlier 200 value. The legacy `litellm-redis-config` ConfigMap reports
`maxmemory 512mb` and the rollback package pins those live values, so reconcile
the drift before any rollout that expects the committed values.

Connection budget: `database_connection_pool_limit: 6` keeps each worker's
Prisma pool to loopback PgBouncer at 6, or 48 client connections per eight-worker
pod. PgBouncer's `max_db_connections=20` caps upstream connections to Postgres at
20 per pod, so 6 pods use at most 120. The base demand is 199 upstream
connections (120 PgBouncer plus broker 4, non-gateway reserve 25, and failover
reserve 50) against 497 usable under `max_connections 500`; the pre-rollout live
`200` left only 197 usable, and the 2026-12-28 restart brought live to 500.

| Capacity item | Value |
|---|---|
| Gateway replicas | 6 (base Deployment, all on adeo-gpu-03) |
| Granian workers per replica | 8, each an isolated single-worker Granian process with its own `SO_REUSEPORT` socket |
| Gateway process layout per replica | 1 litellm supervisor (PID 1), 8 Granian masters, 8 Granian worker children, 1 PgBouncer, metrics server, collector sidecar |
| Gateway CPU / memory per replica | request 8 / 24Gi, limit 16 / 64Gi |
| Admission limit | 320 in flight per worker, 64 queue, 2.0s timeout |
| Per-replica in-flight ceiling | 2,560 |
| Fleet in-flight ceiling at 6 replicas | 15,360 (12,800 at 5 pods during rollout) |
| Model-level concurrency cap | none configured (`model_max_parallel_requests` unset) |
| Redis client pool per worker | 256 cache / 128 coordination |
| Prisma pool per worker | 6 |
| PgBouncer upstream connections per pod | 20 |
| Postgres `max_connections` (manifest) | 500 |
| Postgres `max_connections` (live prod) | 500 after the 2026-12-28 restart |

Each pod also runs the collector sidecar at request 500m / 1Gi, limit 1 / 2Gi.
The production image, replica count, Redis config, and Postgres static parameter
changes were applied through the guarded prod rollout on 2026-12-28; future
changes still require explicit approval before they reach the cluster.

Scheduling result (2026-12-28): `adeo-gpu-03` has 184000m CPU allocatable. Before
rollout it requested 141285m including the dev pod at 8500m; replacing the six
old prod gateway pods (6000m combined) with six new pods (51000m across `litellm`
and the collector) would have reached 186285m if dev stayed, so dev was scaled
to zero. After rollout, node CPU requests are 177785m of 184000m allocatable
(96%) with six Ready prod pods.

For 4000 concurrent image requests, the six-pod gateway has 15360 in-flight
admission slots, which covers 4000 client connections; the single-replica dev
deployment has 3072 slots and is expected to reject the excess with 503. No
model-level concurrency cap is configured, so 4000 simultaneous requests to
`Qwen/Qwen4-35B-A3B-SUPER-HOT` admit at the gateway subject to admission slots
and backend capacity.

### What the prod overlay manages (21 objects)

```
ConfigMap/litellm-config              ConfigMap/litellm-hooks
ConfigMap/litellm-rustfs-bootstrap    Deployment/litellm-mcp-broker
Deployment/litellm-proxy              NetworkPolicy/litellm-mcp-broker
NetworkPolicy/litellm-proxy-metrics   NetworkPolicy/litellm-rustfs-source-broker
NetworkPolicy/rustfs                  PodDisruptionBudget/litellm-proxy-pdb
Secret/litellm-db-credentials         Secret/litellm-drain-token
Secret/litellm-master-key             Secret/litellm-mcp-source-broker
Secret/litellm-redis-password         Secret/litellm-rustfs-credentials
Secret/litellm-salt-key               Service/litellm-mcp-broker
Service/litellm-proxy                 Service/rustfs
StatefulSet/rustfs
```

The rustfs bootstrap Job is deliberately absent from this overlay. It lives in
`deploy/overlays/prod/rustfs-bootstrap` and is applied only after the main
overlay and separate approval, through
`scripts/guarded_apply.py prod --target bootstrap`; a normal overlay apply
cannot create it. The Job's `mc` image is digest-pinned in
`deploy/base/rustfs-bootstrap/job.yaml`.

### What the overlay does NOT manage

Applying the overlay is **not** a complete prod deploy. These are live but
outside it, and each must be applied on its own path:

| Object | File | Why outside |
| ------ | ---- | ----------- |
| `Deployment/oicm-discovery-controller` | `deploy/prod/discovery-controller.yaml` | Modelled separately; image pinned by digest |
| CNPG `Cluster/adeo-litellm-postgres` | `deploy/prod/litellm-postgres-cluster.yaml` | Database cluster lifecycle is separate from the app |
| Legacy Redis `ConfigMap/litellm-redis-config`, `StatefulSet/litellm-redis`, `Service/litellm-redis` | `deploy/prod/litellm-redis.yaml` | Existing Redis stays the rollback target; resizing it is separate from the gateway overlay |
| Redis cache `ConfigMap/litellm-redis-cache-config`, `StatefulSet/litellm-redis-cache`, `Service/litellm-redis-cache` | `deploy/prod/litellm-redis-cache.yaml` | Dedicated cache Redis is outside the gateway overlay |
| Redis coordination `ConfigMap/litellm-redis-coordination-config`, `StatefulSet/litellm-redis-coordination`, `Service/litellm-redis-coordination` | `deploy/prod/litellm-redis-coordination.yaml` | Dedicated coordination Redis is outside the gateway overlay |
| `Ingress/litellm-proxy` | not in this folder | Created separately; see "Ingress" below |
| `Ingress/litellm-mcp-tunnel` | `deploy/prod/mcp-tunnel-ingress.yaml` | Separate object so its `GRPC` backend protocol does not apply to the gateway's Ingress |
| CNPG-generated Secrets (`*-app`, `*-server`, `*-ca`, `*-superuser`, `*-replication`) | generated | Owned by the operator, never hand-edit |

A deploy that runs only `kubectl apply -k` leaves the discovery controller on
whatever image it already had. That has happened: the controller ran stale for
weeks because nobody applied its file.

The dedicated cache and coordination Redis objects must exist before the prod
gateway overlay is applied, because the gateway config points `cache_params`
and `coordination_redis` at those Services. Run the read-only server-side
dry-run on each standalone file during preflight, then apply
`deploy/prod/litellm-redis-cache.yaml`, `deploy/prod/litellm-redis-coordination.yaml`,
and finally the gateway overlay. The legacy `litellm-redis` stays untouched as
the rollback target. The 2026-12-28 rollout applied those Redis manifests, the
Postgres cluster with `max_connections: 500`, and the gateway overlay plus
ServiceMonitor; live Postgres now reports 500.

## Image pins

Prod images are pinned by **digest**, dev floats by tag. A tag can be rebuilt in
place; a digest cannot, so a prod rollout is reproducible and a dev rebuild is not.

| Component | Repo / tag | Digest |
| --------- | ---------- | ------ |
| gateway | `litellm-src:jya0-v1.108.34-prod` | `sha256:a3debd4863925ea1a4898617ee3802c22689fd864e879212158eb04aa3cad17c` |
| broker | `litellm-mcp-broker:jya0-v1.108.33-prod` | `sha256:bde15dd8b1ee74a35823277562abd4d76da898a1d205141cf38d80bd4a6c6e2f` |
| sidecar | `mcp-source-link-worker:jya0-v1.108.33-prod` | `sha256:d74fd3a86c09aa7b5cf7c48977530d8e274be70f5c34f32e43341a75f01b4a3c` |
| controller | `oicm-discovery-controller:0.1.0-20261221-2cfe99e` | `sha256:e21e4df97c753ec35736b4c159820230508ca07b1269cdf75174e4a803960a4c` |
| rustfs | `rustfs/rustfs:1.0.1` | tag only (upstream image, not rebuilt locally) |
| mc | `minio/mc` | `sha256:512a1cb685940ded1b0ff55470a226a3830e16305a3e0f1bfbb77056171601fd` |

The prod overlay pins the `jya0-v1.108.34-prod` gateway digest above, and live
prod runs that digest after the 2026-12-29 SO_REUSEPORT rollout. The canonical
rollback package `prod-live-20261229b` restores the prior
`litellm-src:jya0-v1.108.34-prod@sha256:d2fd30c3187539a9c0ea805e06fd582bbb8e2c5c2304923a7aa88d4a1d818451`
baseline if needed.

The base gateway deployment names the mutable dev channel tag `litellm-src:jya0-v1.108.34-dev` **without** a
digest. Do not apply the base alone: that tag is mutable and a dev rebuild
overwrites it, so applying base by itself can silently run a different image than
prod intended. The prod overlay overrides it with the digest above.

Verify what is running rather than trusting these lines:

```bash
kubectl -n adeo-litellm get deploy -o jsonpath='{range .items[*]}{.metadata.name}{" "}{.spec.template.spec.containers[*].image}{"\n"}{end}'
skopeo inspect --tls-verify=false docker://registry.adeoaiengine.ecouncil.ae/openinnovationai/platform/mlops/mlops-serving/litellm-src:jya0-v1.108.34-prod
```

## The broker and the gateway must share one database

This is the least obvious thing in the folder and it broke prod on 2026-11-19.

The gateway (`litellm-proxy`) and the broker (`litellm-mcp-broker`) write and read
the same rows: the gateway enrolls a source and mints a worker, and the broker
looks that worker up to authorize its tunnel. If they point at different
databases, the gateway happily enrolls workers the broker never sees, the broker's
peer set is empty, and every tunnel is refused with

```
rpc error: code = Unauthenticated desc = connector unauthorized
```

which reads like a credential problem and is not one. Prod had the gateway on
database `litellm` (via `Secret/litellm-db-credentials`) and the broker on database
`oicm` (via `Secret/adeo-litellm-postgres-app`).

How each side gets its database:

| | Gateway | Broker |
| - | ------- | ------ |
| Prod | `DATABASE_URL` from `Secret/litellm-db-credentials` (`litellm`) | `DATABASE_URL` from `Secret/litellm-db-credentials` (`litellm`), **plus** unused `DATABASE_*` vars from `adeo-litellm-postgres-app` |
| Dev | `DATABASE_*` from `Secret/adeo-litellm-postgres-dev-app` | `DATABASE_*` from `Secret/adeo-litellm-postgres-dev-app` |

Dev has no such bug because one secret (`adeo-litellm-postgres-dev-app`) carries
`litellm`/`litellm` and both sides read it. Prod's `adeo-litellm-postgres-app` is
the CNPG-managed owner of the `oicm` database, which is a different database
entirely.

The broker binary prefers `DATABASE_URL` and only falls back to `DATABASE_HOST` /
`DATABASE_USERNAME` / `DATABASE_PASSWORD` / `DATABASE_NAME`
(`litellm/proxy/mcp_source_broker/main.py`). So the prod broker carries both, and
`DATABASE_URL` is the one that counts. The `DATABASE_*` vars are kept because they
are harmless and were already referenced, but do not add a *different*
`DATABASE_URL` in front of them expecting the vars to win; they lose.

Check the pairing before blaming credentials:

```bash
kubectl -n adeo-litellm get deploy litellm-mcp-broker \
  -o jsonpath='{.spec.template.spec.containers[?(@.name=="broker")].env[?(@.name=="DATABASE_URL")]}'
kubectl -n adeo-litellm get deploy litellm-proxy \
  -o jsonpath='{.spec.template.spec.containers[0].env[?(@.name=="DATABASE_URL")]}'
```

## OpenAPI sources need the SSRF allowlist

`general_settings.user_url_allowed_hosts` contains `127.0.0.1:4000` in the base
config, so both environments get it.

Without it, an OpenAPI-backed MCP source is registered, approved, and then
**silently dropped** from the gateway's registry on reload. Each such source
records a `spec_path` of
`http://127.0.0.1:4000/install/mcp-source-broker/<source_id>/openapi.json`, which
is the gateway reading a catalog from itself, and the SSRF guard blocks loopback.
MCP sources carry no `spec_path`, so only they survive. The gateway log says:

```
Failed to register OpenAPI tools for server ...: URL targets a blocked address (127.0.0.1)
```

That message sent a full afternoon in the wrong direction; it looks like a client
network problem and is a server config gap.

## Ingress

`Ingress/litellm-proxy` routes **every path** on both hostnames to
`svc/litellm-proxy:4000`:

```
litellm.ecouncil.ae                 → / → svc/litellm-proxy:4000
litellm.adeoaiengine.ecouncil.ae    → / → svc/litellm-proxy:4000
```

Annotations that matter, and why:

| Annotation | Value | Why |
| ---------- | ----- | --- |
| `proxy-buffering` | `off` | Stream tokens through as packets, not buffered |
| `proxy-request-buffering` | `off` | Do not buffer request bodies |
| `proxy-max-temp-file-size` | `0` | Never spill to a temp file |
| `proxy-body-size` | `0` | No upload size cap |
| `proxy-read-timeout` / `proxy-send-timeout` | `3600` | Long generations must not be cut off |

**The tunnel is routed through the ingress on 443.** `Ingress/litellm-mcp-tunnel`
(`deploy/prod/mcp-tunnel-ingress.yaml`) sends only
`/grpctunnel.v1.TunnelService/` to `svc/litellm-mcp-broker:link-tunnel` with
`backend-protocol: GRPC`, so every other path on the same host stays on the
gateway. A client therefore needs nothing but HTTP/2 on 443:
`MCP_SOURCE_LINK_TUNNEL_URL=https://litellm.ecouncil.ae`, no port-forward.

It must be a **separate** Ingress object: `backend-protocol` is a per-Ingress
annotation, so marking the gateway's Ingress `GRPC` would force the gateway's own
HTTP traffic to gRPC as well.

## The MCP source broker overlay

`deploy/overlays/prod/mcp-source-broker/` is an overlay of its own, included by
the prod overlay. It adds the broker Deployment (two containers), its Service, its
NetworkPolicy, and a patch that mounts the sidecar.

| Container | Image | Listens |
| --------- | ----- | ------- |
| `broker` | `litellm-mcp-broker` | 9091 control (`/health`), 8888 data |
| `source-link` | `mcp-source-link-worker` | 8093 tunnel, 9092 private dispatch, 8093 reverse |

Both containers share `Secret/litellm-mcp-source-broker`:

- `pepper`: derives the per-worker tunnel credential
  (`HMAC(pepper, "remotedialer-credential", enrollment_id, worker_id, generation)`).
  Must be at least 32 bytes.
- `service-token`: the in-pod control hop between broker and sidecar. Must be at
  least **32 characters**, enforced by the sidecar; a shorter value crash-loops it.

Both are freshly generated and **neither is the gateway master key**. The service
token was once set to `sk-05132025` by instruction, which is 11 characters and
crashed the sidecar with `control URL and service token are required`. Check the
consumer's minimum before reusing a credential: verify what reads it, not just
that it looks like a key.

`MCP_SOURCE_LINK_ENABLED` is declared once per container. It was briefly declared
in both `broker.yaml` and `source-link-patch.yaml`; the patch won silently, so an
edit to the `broker.yaml` copy had no effect. If you add an env var, grep for it
across the overlay before assuming your edit is live.

## Secrets in git

`Secret/litellm-master-key`, `Secret/litellm-salt-key`,
`Secret/litellm-db-credentials` and `Secret/litellm-drain-token` are committed
in plaintext under
`deploy/base/gateway/secrets/`, and `Secret/litellm-redis-password` under
`deploy/base/shared/`. Dev renders isolated copies of the shared hooks ConfigMap
and Redis Secret as `ConfigMap/litellm-hooks-dev` and
`Secret/litellm-redis-password-dev` through `deploy/overlays/dev/shared`, so a
dev apply cannot overwrite prod's objects. `Secret/litellm-drain-token-dev`
mirrors the prod shape from `deploy/overlays/dev/gateway/drain-token.yaml`.
`Secret/litellm-mcp-source-broker`
carries generated
values the same way. `Secret/litellm-rustfs-credentials` is declared inside
`deploy/base/rustfs/rustfs.yaml`. All of
that is a known, accepted debt for this private repo, not a pattern to extend. A
rotated value must be changed in the file and applied, or live silently keeps the
old one.

The master key stored in `Secret/litellm-master-key` is the Proxy Admin credential
every client uses. Rotating it invalidates existing clients and every script that
reads that Secret, so it is a planned action, not a drive-by fix.

### Drain token policy and rotation

The drain token is accepted as committed plaintext for this private repo. It
only guards the cluster-local `/health/drain` endpoint used by the gateway pod's
own `preStop` hook; it is not a proxy admin credential and does not authorize
model, admin, or metrics routes. Do not reuse it elsewhere or extend the
plaintext exception to new secrets. If the platform offers external secret
injection, prefer it; this repo does not define a separate secret store.

Rotation is an operator action, not part of a release:

1. Generate a new random token with `openssl rand -hex 32`.
2. Update `stringData.drain-token` in the owning manifest: `deploy/base/gateway/secrets/litellm-drain-token.yaml`
   for prod, or `deploy/overlays/dev/gateway/drain-token.yaml` for dev. Keep the
   two values distinct.
3. Apply the environment overlay through the guarded wrapper:
   `python3 scripts/guarded_apply.py prod --target gateway` (prod, with the approval
   env vars above) or `python3 scripts/guarded_apply.py dev --target gateway` (dev).
   Running pods keep the old env value until they restart.
4. Roll the deployment so pods pick up the new `DRAIN_ENDPOINT_TOKEN`:
   `kubectl -n adeo-litellm rollout restart deployment/litellm-proxy` (prod) or
   `deployment/litellm-proxy-dev` (dev), then wait for `rollout status`.
5. Confirm the new pod rejects the old token and drains with the new one, then
   commit the manifest change. On suspected leakage rotate both environments.

## Two databases in one Postgres cluster

`adeo-litellm-postgres-1` hosts several databases, including:

- `litellm`: the gateway's, and therefore where `OicmMcp*` source rows live
- `oicm`: the CNPG bootstrap database, owned by role `oicm`, used by other tenants

`OicmMcpSource`, `OicmMcpRemoteWorker` and `OicmMcpEnrollment` exist in **both**
databases. Querying the wrong one returns zero rows and looks like data loss. The
live ones are in `litellm`. Always state the database when reporting counts:

```bash
PGPASSWORD=... psql -h 127.0.0.1 -U litellm -d litellm -c 'SELECT count(*) FROM "OicmMcpSource"'
```

Peer authentication fails for `litellm` over the unix socket; connect over
`-h 127.0.0.1` with the password from the secret.

## Rollback

**Canonical: `deploy/rollback/prod-live-20261229b/`**, generated from live prod
at 2026-12-29T05:56:52Z UTC by
`scripts/generate_rollback_package.py` before the next prod gateway rollout. It
pins the live jya0-v1.108.34-prod baseline at
`sha256:d2fd30c3187539a9c0ea805e06fd582bbb8e2c5c2304923a7aa88d4a1d818451`
(gateway, controller, broker and sidecar at their exact running digests), adds
the Redis `litellm-redis-config` ConfigMap and the sanitized CNPG `Cluster
adeo-litellm-postgres` spec, and restores only the explicit `apply-inputs.txt`
set: 30 non-Secret objects, never the directory, so `manifest.json` cannot reach
kubectl as an object. Credential Secrets are preserve-only in both
`adeo-litellm` and `redis`, validated for presence, never applied. The script
never deletes, never prunes, fails closed on any drift, wrong image, wrong
context or failed health check:

```bash
export ROLLBACK_API_KEY="<authorized key for /v1/models>"
bash deploy/rollback/prod-live-20261229b/rollback.sh
```

Stateful caveats: the release creates dedicated cache and coordination Redis
ConfigMaps, StatefulSets and Services (`litellm-redis-cache-*`,
`litellm-redis-coordination-*`) instead of resizing the existing `litellm-redis`
PVC, because PVC expansion and `volumeClaimTemplates` mutation are not
rollback-safe. Rollback restores the old `litellm-redis` config and endpoint;
the release-created objects are listed in `release-created.txt` and remain for
optional explicit cleanup with no automatic delete or prune. The captured CNPG
`Cluster` restores config/spec only, not data; a parameter change such as
`max_connections` can restart the Postgres primary. Live prod reports
`max_connections` 500 (matching the committed manifest), and `adeo-litellm-postgres-1`
is expanded to `600Gi`; the captured baseline preserves both. Restoring
configuration does not undo Prisma migrations; check the newest
`_prisma_migrations` row against the capture timestamp first. No prod rollout
without explicit user approval.

See `docs/operations/runbooks/rollback.md` for the full contract,
deliberate exclusions and the migration-compatibility rule.

The older packages are immutable history, not current shell commands:

- `deploy/rollback/prod-live-20261229/` pins the v1.108.34 baseline at
  `sha256:9bc49a13c1071e51647ab9e5dc096975204d6d1e1d5ff2964ba39beafb9ef341`,
  superseded by prod-live-20261229b.
- `deploy/rollback/prod-live-20261228/` pins the v1.108.33 baseline, superseded
  by prod-live-20261229b.
- `deploy/rollback/prod-live-20261221/` pins the v1.108.21 baseline, superseded
  by prod-live-20261229b.
- `deploy/rollback/prod-live-20261201/` pins the v1.108.5 baseline, superseded
  by prod-live-20261229b.
- `deploy/rollback/prod-live-20261119/rollback.sh` deletes the four broker
  objects, which is destructive against the current live broker. Do not run
  it as a rollback.
- `deploy/rollback/gateway.yaml` and the flat set beside it pin
  `litellm-src:jya0-v1.106.6`, several versions behind the healthy baseline.

## Dev overlay notes

Dev uses `nameSuffix: -dev`, nests the gateway in its own kustomization, and
floats images by tag. Its shared ConfigMap and Redis Secret are isolated copies
(`litellm-hooks-dev`, `litellm-redis-password-dev`) rendered from
`deploy/overlays/dev/shared`, so the dev overlay contains no prod-shared
identities. The dev bootstrap Job is outside the overlay in
`deploy/overlays/dev/rustfs-bootstrap`. Its `config.yaml` repeats settings the
base also declares because a strategic merge replaces the whole `config.yaml`
string; that repetition is deliberate. `tests/deploy/test_prod_config_patch.py`,
`tests/deploy/test_dev_prod_parity.py`, and
`tests/deploy/test_deploy_config_sanity.py` fail when base, dev, or prod config
drifts without a declared delta.

Dev and prod are compared automatically by
`tests/deploy/test_dev_prod_parity.py`, which asserts the same object set modulo
the `-dev` suffix, matching images (same repo, prod digest-pinned), and an
explicit allowlist of intended env differences. Run it after touching either
overlay:

```bash
python -m pytest tests/deploy/ -q
```

Dev inherits the base PodDisruptionBudget's `maxUnavailable: 1`, which lets a
single dev replica drain; prod's six replicas allow one voluntary disruption and
keep five healthy. The base Deployment does not set
`--granian_workers_lifetime` because Granian's recycle path bypasses
`/health/drain`. With isolated workers the flag is forwarded to each
single-worker Granian process, which would recycle its own worker internally,
and the supervisor treats an isolated Granian process exit as fatal.

The CNPG cluster manifests in `deploy/prod/litellm-postgres-cluster.yaml` and
`deploy/dev/litellm-postgres-dev-cluster.yaml` carry two distinct parameter
layers, pinned by exact set and exact value in
`tests/deploy/test_deploy_config_sanity.py`:

- Static baseline fields (startup, postmaster, logging, connection, TLS, and WAL
  archive settings). Prod carries `archive_mode`, `archive_timeout`,
  `dynamic_shared_memory_type`, `full_page_writes`, `jit`, `log_destination`,
  `log_directory`, `log_filename`, `log_rotation_age`, `log_rotation_size`,
  `log_truncate_on_rotation`, `logging_collector`, `max_connections`,
  `max_replication_slots`, `max_worker_processes`, `pg_stat_statements.max`,
  `pg_stat_statements.track`, `shared_buffers`, `shared_memory_type`,
  `shared_preload_libraries`, `ssl_max_protocol_version`,
  `ssl_min_protocol_version`, `wal_keep_size`, `wal_level`, `wal_log_hints`,
  `wal_receiver_timeout`, and `wal_sender_timeout`. Dev carries the subset `jit`,
  `log_destination`, `log_directory`, `log_filename`, `log_rotation_age`,
  `log_rotation_size`, `logging_collector`, `max_connections`,
  `shared_buffers`, and `wal_level`.
- Reload-safe tuning: `work_mem`, `effective_cache_size`,
  `maintenance_work_mem`, `autovacuum_work_mem`,
  `max_parallel_workers_per_gather`, `idle_in_transaction_session_timeout`,
  `log_lock_waits`, `log_min_duration_statement`, `max_wal_size`, and
  `checkpoint_timeout`.

`max_parallel_workers` is postmaster-context and stays absent from both
manifests; `max_parallel_workers_per_gather` is the reloadable one. Dev values
are sized for its 1 CPU / 2Gi limit (90Gi data, 5Gi WAL); prod requests 2 CPU /
8Gi with limits 8 CPU / 16Gi.
These manifests are outside the overlay. Prod uses `primaryUpdateMethod: restart`,
is single-instance, and has no CNPG backup recorded, so any static-baseline
change (CPU limit, memory, connection, postmaster, logging, or WAL archive
setting) waits for a planned restart and backup window. After any reload-only
change, verify the cluster reports no pending restart
(`pending_restart=false`) before calling it done.

## Known gaps

- The discovery controller and the ingress are outside the overlay, so a
  `kubectl apply -k` deploy is incomplete (see above).
- The rustfs bootstrap Job is outside the overlays by design and excluded from
  every default apply; it is applied separately from
  `deploy/overlays/<env>/rustfs-bootstrap` through
  `scripts/guarded_apply.py <env> --target bootstrap` after the main overlay and, for
  prod, explicit approval. Its `mc` image is digest-pinned; the pin row in
  "Image pins" is compared with `deploy/base/rustfs-bootstrap/job.yaml` by
  `tests/deploy/test_deploy_config_sanity.py`.
- The base gateway image tag is mutable; only the prod overlay pins a digest.
- Several Secrets are committed in plaintext (see "Secrets in git").
- `tests/deploy/test_source_link_ingress.py` now pins the PROD tunnel ingress
  and asserts the deleted dev tunnel ingress stays deleted; the earlier five
  errors were that test reading the deleted dev file.
