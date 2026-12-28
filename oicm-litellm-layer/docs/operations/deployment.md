# Deployment & Cluster

How the OICM layer is deployed to the Kubernetes cluster and how to apply /
rollout changes safely.

## Manifests (`deploy/`)

The gateway is built with Kustomize from one base, so dev and prod are the same
structure with different values. Everything else is grouped by environment.

```
deploy/
  base/
    shared/    litellm-hooks ConfigMap + litellm-redis-password Secret content;
               prod applies them unsuffixed, dev renders isolated -dev copies
    gateway/   the gateway objects with production names and values: the three
               Secrets, litellm-config, Deployment, Service, PDB
    rustfs-bootstrap/  bucket bootstrap Job, separate approval-gated overlay
  overlays/
    prod/      applies base/shared, base/gateway, base/rustfs and mcp-source-broker
               with prod gateway patches; renders exactly what prod runs
    dev/       applies isolated -dev shared copies, base/gateway with
               nameSuffix: -dev plus two patches (gateway/deployment.yaml,
               gateway/config.yaml) that hold the complete dev/prod delta,
               dev rustfs and the dev source broker
  prod/, dev/, rollback/   non-gateway resources (controller, redis cache /
               coordination / legacy, ingress, postgres, janitor, servicemonitor,
               rollback sets)
```

Postgres recovery is a runbook, not a manifest, because a
`spec.bootstrap.recovery` cluster spec rebuilds the live database from a snapshot
and CNPG has no retention for snapshots. See
`docs/operations/runbooks/postgres-backup-and-recovery.md`.

The dev overlay's two patch files are the single place the dev/prod difference
lives. `tests/deploy/test_dev_prod_parity.py` renders both overlays and fails if
they diverge in any way those patches do not declare.

| Manifest | Resources | Applies to |
|----------|-----------|-----------|
| `deploy/overlays/prod/` | Deployments `litellm-proxy` / `litellm-mcp-broker`, Secrets `litellm-master-key` / `litellm-salt-key` / `litellm-db-credentials` / `litellm-drain-token` / `litellm-mcp-source-broker` / `litellm-redis-password` / `litellm-rustfs-credentials`, ConfigMaps `litellm-config` / `litellm-hooks` / `litellm-rustfs-bootstrap`, Services `litellm-proxy` / `litellm-mcp-broker` / `rustfs`, StatefulSet `rustfs`, NetworkPolicies, PDB | `adeo-litellm` |
| `deploy/overlays/dev/` | The same objects with `-dev` names, including isolated `litellm-hooks-dev` and `litellm-redis-password-dev` copies | `adeo-litellm` |
| `deploy/prod/discovery-controller.yaml` | Deployment `oicm-discovery-controller` + RBAC + ServiceAccount | `adeo-litellm` (+ ClusterRole bindings reaching `adeo`) |
| `deploy/prod/litellm-redis.yaml` | Legacy Redis ConfigMap `litellm-redis-config` + StatefulSet/Service `litellm-redis` (pre-split endpoint and rollback target) | `redis` |
| `deploy/prod/litellm-redis-cache.yaml` | Dedicated cache Redis ConfigMap `litellm-redis-cache-config` + StatefulSet/Service `litellm-redis-cache` | `redis` |
| `deploy/prod/litellm-redis-coordination.yaml` | Dedicated coordination Redis ConfigMap `litellm-redis-coordination-config` + StatefulSet/Service `litellm-redis-coordination` | `redis` |
| `deploy/prod/litellm-ingress.yaml` | Ingress | `adeo-litellm` |
| `deploy/prod/litellm-servicemonitor.yaml` | Prometheus ServiceMonitor | `adeo-litellm` |
| `deploy/prod/litellm-network-policy-to-adeo.yaml` | NetworkPolicy (controller -> `adeo` namespace) | `adeo` |
| `deploy/prod/litellm-postgres-cluster.yaml` | CNPG Postgres cluster | `adeo-litellm` |
| `deploy/prod/spend-logs-janitor/` | Spend-logs janitor CronJob + PVC + scripts | `adeo-litellm` |
| `deploy/oicm/sources.yaml` | `oicm-sources` ConfigMap (OICM status sources the controller polls) | `adeo-litellm` |
| `deploy/oicm/exclusions.yaml` | `oicm-exclusions` ConfigMap (prod excluded models, empty) | `adeo-litellm` |
| `deploy/dev/oicm-exclusions-dev.yaml` | `oicm-exclusions-dev` ConfigMap (dev excluded models) | `adeo-litellm` |
| `deploy/oicm/provision-*.yaml` | OICM service-account provisioning Jobs | `adeo-litellm` |
| `deploy/oicm/service-account-secret.yaml` | TEMPLATE for the four OICM Secrets (passwords are `REPLACE_ME`); written by `scripts/make_service_account_secrets.sh`, never applied | `adeo-litellm` |
| `deploy/dev/discovery-controller-dev.yaml` | Dev variant of the controller | `adeo-litellm` |
| `deploy/dev/litellm-postgres-dev-cluster.yaml` | Dev Postgres cluster | `adeo-litellm` |
| `deploy/dev/litellm-servicemonitor-dev.yaml` | Dev ServiceMonitor | `adeo-litellm` |
| `deploy/dev/spend-logs-janitor/` | Dev janitor (adds README) | `adeo-litellm` |
| `deploy/rollback/` | Dated production rollback packages. Canonical is `prod-live-20261228/` (live jya0-v1.108.33-prod baseline plus sanitized CNPG `Cluster` and Redis ConfigMap); older snapshots are immutable history | `adeo-litellm`, `adeo`, `redis` |

## Configuration rollback

**Canonical: `deploy/rollback/prod-live-20261228/`**, captured read-only from
live production at 2026-12-27T22:36:57Z UTC (2026-12-28 +04) by
`scripts/generate_rollback_package.py`. It pins the live jya0-v1.108.33-prod
baseline gateway, controller, broker and sidecar at their exact running digests,
plus every supporting object a gateway release can change, including the Redis
`litellm-redis-config` ConfigMap and the sanitized CNPG
`Cluster adeo-litellm-postgres` spec. This is a configuration restore, not a data
or fresh-cluster restoration. The prod overlay pins
`litellm-src:jya0-v1.108.34-prod@sha256:9bc49a13c1071e51647ab9e5dc096975204d6d1e1d5ff2964ba39beafb9ef341`,
which live prod runs after the approved 2026-12-28 rollout. The rollback package
restores the captured `jya0-v1.108.33-prod` baseline if needed.

The apply set is `apply-inputs.txt`: 30 non-Secret objects. `manifest.json`,
`README.md`, `SHA256SUMS`, `rollback.sh`, `release-created.txt` and the other
package files are never kubectl inputs, because a directory apply feeds
`manifest.json` to kubectl and fails on it. Credential Secrets are preserve-only
in both `adeo-litellm` and `redis`: they are not applied, never created and
never rotated, and the script aborts if a required key is missing rather than
fabricating one.

```bash
export KUBECONFIG="$HOME/.kube/oicm-alain.conf"
export ROLLBACK_API_KEY="<authorized key for /v1/models>"
bash deploy/rollback/prod-live-20261228/rollback.sh
```

The restore script requires the captured production context, checks every
credential key is present, verifies every file hash, runs a server-side dry-run
and a diff over the exact input list, then applies without pruning, waits on the
workload rollouts and CNPG cluster readiness, checks container images, PgBouncer
and health, and reports any remaining release-created Redis objects. It fails
closed on any drift, any unexpected diff status, any incorrect container image
and any wrong readiness or health result, and prints `rollback complete` only
when every assertion holds.

Stateful rollback caveats:

- PVC expansion and StatefulSet `volumeClaimTemplates` mutation are not
  rollback-safe, so the release adds dedicated cache and coordination Redis
  StatefulSets/Services with their own PVCs. The existing `litellm-redis`
  config and endpoint are restored; the release-created
  `litellm-redis-cache-*` and `litellm-redis-coordination-*` ConfigMaps,
  StatefulSets and Services in namespace `redis` are listed in
  `release-created.txt` and left for optional explicit cleanup. Nothing is
  deleted or pruned automatically.
- The CNPG `Cluster` capture restores config/spec only, never data. Applying it
  makes CNPG reconcile the cluster, and a postmaster-context or static parameter
  change such as `max_connections` can restart the Postgres primary. The package
  captures the pre-rollout `max_connections: "200"` baseline; the 2026-12-28
  rollout applied the committed `"500"` value and the live cluster now reports
  `max_connections=500`. Rollback restores the captured 200 baseline (which is
  insufficient for the six-pod connection budget) and restarts the primary, so
  schedule rollback accordingly. PVC expansion cannot
  be shrunk by a later apply; use the Postgres recovery runbook for data rebuilds.
- Restoring configuration does not undo Prisma migrations. Compare the newest
  `_prisma_migrations` row with the package capture timestamp and verify the
  restored gateway starts cleanly on the migrated schema before restoring.

Database records, persistent volumes, object-store contents, schema changes and
completed Jobs are not restored. Later-created resources surface in the diff or
`release-created.txt` and need explicit review; nothing is deleted automatically,
and a manifest-only diff cannot discover resources outside its input list. The
full [rollback runbook](runbooks/rollback.md) has the inventory, limitations,
deliberate exclusions and the migration-compatibility rule. No prod rollout
happens without explicit user approval.

The older flat 2026-11-12 snapshot (v1.106.6), the 2026-11-19 dated package
(whose script deletes the broker), the 2026-12-01 v1.108.5 package and the
2026-12-21 v1.108.21 package are immutable history, never the rollback.

## Apply

The Makefile composes deployments from per-object-group primitives, so you never
have to apply a whole environment when only one piece changed. The authoritative
object-by-object apply inventory, with an explicit lifecycle rule per object
(applier / operator / excluded / historical), is
`scripts/release_apply_inventory.py`; run `python3 scripts/release_apply_inventory.py`
to print it or `--validate` to check its invariants. Its tests live in
`tests/deploy/test_release_apply_inventory.py`.

Each Makefile target takes the usual variables (`TAG`, `BUILD`, `NAMESPACE`,
`ROLLOUT_TIMEOUT`), see [Makefile reference](Makefile-reference.md).

```bash
python3 scripts/guarded_apply.py dev --target gateway
LITELLM_PROD_APPLY_APPROVAL=approved \
  LITELLM_PROD_APPROVAL_REFERENCE=<approval-or-change-ref> \
  python3 scripts/guarded_apply.py prod --target gateway
```

`scripts/guarded_apply.py` is the documented single prod apply path: it checks
the inventory approval guard before invoking kubectl, rejects renders with
apply-excluded objects, and for prod also applies the ServiceMonitor. The
Makefile prod apply targets depend on `prod-apply-guard` and invoke the wrapper
before any cluster call.

For a read-only prod preflight, run
`python3 scripts/guarded_apply.py prod --check-only` (it fails closed without
approval), then `kubectl kustomize deploy/overlays/prod | kubectl apply
--dry-run=server -f -` and `kubectl diff -k deploy/overlays/prod` (exit 1 means
a diff was found). Also check live Postgres `max_connections`: it must be at
least 500 for the six-pod rollout, because 200 is insufficient for the
199-connection base budget. The 2026-12-28 rollout brought live prod to 500:

```bash
kubectl -n adeo-litellm get cluster adeo-litellm-postgres \
  -o jsonpath='{.spec.postgresql.parameters.max_connections}{"\n"}'
```

See [deploy/README.md](../../deploy/README.md) for the full approval flow.

The rustfs bootstrap Job is never part of the main overlays. Apply the main
overlay first (it creates the referenced ConfigMap and credentials Secret),
then apply `deploy/overlays/<env>/rustfs-bootstrap` through
`python3 scripts/guarded_apply.py <env> --target bootstrap`. Prod fails closed
without approval.

The Makefile remains the path for image build/push/pin and controller/gateway
build compositions. Note that the legacy `prod-gateway`/`dev-gateway` targets
only apply the overlay and do not restart the gateway, so an unchanged image
keeps its running container. Both environments set
`SESSION_IDENTITY_LEGACY_DUAL_READ=true` for the rollout window until every
gateway pod runs the chunked session-identity store.
To apply an already-validated controller tag without rebuilding, pass `BUILD=0`
and the tag:

```bash
make controller-deploy-prod BUILD=0 TAG=0.1.0-20261221-2cfe99e
```

For source changes, build the controller first. Do not take a successful
`make dev-controller` / `make prod-controller` as an image deployment: those
primitives apply the manifest's existing pin and the environment's exclusions,
but do not build, push, or repoint the image. Build and validate dev, promote the
same bytes without rebuilding, then wait through a later full reconciliation:

```bash
make controller-build-push TAG=<version>
make controller-deploy-dev TAG=<version>
kubectl -n adeo-litellm logs deploy/oicm-discovery-controller-dev
make controller-deploy-prod BUILD=0 TAG=<the-dev-validated-tag>
kubectl -n adeo-litellm logs deploy/oicm-discovery-controller
```

For aliases, expect `/model/info` to show the canonical and short names with
the same deployment ID as the controller learns them. Exercise real inference
for both names. A subsequent full sync must retain that deployment rather than
logging its deletion or registration; replica readiness and a successful startup
sync alone do not establish long-term behavior.

Gateway and controller roll out independently. Restarting one does not restart
the other.

To see what an overlay would produce without applying it:

```bash
kubectl kustomize deploy/overlays/prod
kubectl kustomize deploy/overlays/dev
```

## Rollout restart

Env vars from `secretKeyRef` are snapshotted when a pod is created. If you
change a Secret value, **you must restart the Deployment** for running pods to
pick up the new value. Kubernetes does not auto-restart on secret change.

```bash
kubectl -n adeo-litellm rollout restart deployment/litellm-proxy
kubectl -n adeo-litellm rollout restart deployment/oicm-discovery-controller
kubectl -n adeo-litellm rollout status deployment/litellm-proxy
kubectl -n adeo-litellm rollout status deployment/oicm-discovery-controller
```

!!! danger "Rotating the master key breaks both"
    `litellm-master-key` is read by **both** the proxy and the controller. If you
    only restart the proxy, the controller keeps sending the old key and model
    discovery breaks. See [Credentials](credentials.md) for the full runbook.

## Cluster access

The cluster API is reached through an SSH tunnel to the bastion, which is the
only host that can reach the API server. Corporate DNS resolves
`api.adeoaiengine.ecouncil.ae` to `127.0.0.1` on purpose: the name works only
while the tunnel is up. When kubectl fails with
`dial tcp 127.0.0.1:6443: connection refused`, the tunnel has died; re-open it
with the command in
[Datasource Local Validation](runbooks/DATASOURCE-LOCAL-VALIDATION.md#step-1-open-the-ssh-tunnel).

The kubeconfig on this machine is `~/.kube/oicm-alain.conf`, which is also the
Makefile default for `ALAIN_KUBECONFIG`.

## Monitoring

- Prometheus metrics are scraped from container and Service port `4001` at
  `/metrics/` (`PROMETHEUS_METRICS_PORT=4001`); the main port `4000` keeps
  `require_auth_for_metrics_endpoint: true`.
- The controller exposes `/health` on `HEALTH_PORT` (default 8090), served
  inline from `controller/controller.py` (liveness/readiness probes).