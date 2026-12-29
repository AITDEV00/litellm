# Makefile Reference

> **The dev LiteLLM gateway has no ingress. `kubectl port-forward` is how you test it.**
>
> `litellm-proxy-dev` is not exposed outside the cluster. The public host `litellm.ecouncil.ae`
> fronts prod (`litellm-proxy`) and the dev broker's gRPC tunnel path, not the dev gateway, so a
> dev gateway REST call over the public host lands on prod. That is why every dev proof runs
> through a forward: `kubectl -n adeo-litellm port-forward svc/litellm-proxy-dev 14001:4000`,
> re-run it after a dev rollout, and test against that forward, not the public host.

Every target in `oicm-litellm-layer/Makefile`, grouped by workflow. Run all
commands from `oicm-litellm-layer/`.

## Key variables (top of Makefile)

| Variable | Value / meaning |
|----------|-----------------|
| `REGISTRY` | `registry.adeoaiengine.ecouncil.ae` (internal Harbor) |
| `REPO_PATH` | `openinnovationai/platform/mlops/mlops-serving` |
| `HARBOR_USER` / `HARBOR_PASS` | Harbor credentials for `make login` |
| `DISCOVERY_IMG` | `$(REGISTRY)/$(REPO_PATH)/oicm-discovery-controller` |
| `LITELLM_HARBOR_IMG` | `$(REGISTRY)/$(REPO_PATH)/litellm` |
| `LITELLM_SRC_HARBOR_IMG` | `$(REGISTRY)/$(REPO_PATH)/litellm-src` |
| `LITELLM_SRC_TAG` | Sanitized current git branch name (slashes → `_`), e.g. `jya0-v1.108.34`. Override: `LITELLM_SRC_TAG=foo` |
| `CONTROLLER_VERSION` | Discovery controller semver release, e.g. `0.1.0`. Override: `CONTROLLER_VERSION=0.2.0` |
| `GIT_SHA` / `BUILD_DATE` | Short git SHA and UTC build date, auto-derived |
| `TAG` | `$(CONTROLLER_VERSION)-$(BUILD_DATE)-$(GIT_SHA)`, e.g. `0.1.0-20261221-2cfe99e`. Override with `TAG=<exact-tag>` |
| `BUILD` | `1` (default) builds and pushes. `BUILD=0` skips both, so a composite rolls out an already-built tag. Combine with `TAG=` |
| `NAMESPACE` | `adeo-litellm`; both controllers are Deployments in this one namespace |
| `ROLLOUT_TIMEOUT` | `300s`, the default wait for every `rollout status` |
| `KUBECTL` | `KUBECONFIG=$${KUBECONFIG:-$(ALAIN_KUBECONFIG)} kubectl`, so no recipe repeats the prefix |
| `LITELLM_LEGACY_TAG` | `latest`, used only for the vendored `litellm` image |
| `MASTER_KEY` | Derived from `deploy/base/gateway` via `scripts/get_master_key.py` (single source of truth) |

Path constants: `CONTROLLER_MANIFEST_{DEV,PROD}`, `CONTROLLER_DEPLOYMENT_{DEV,PROD}`,
`EXCLUSIONS_{DEV,PROD}`, `OVERLAY_{DEV,PROD}`, `GATEWAY_MANIFEST`,
`GATEWAY_DEPLOYMENT_{DEV,PROD}`, `SERVICEMONITOR_PROD`. Every target names these
rather than repeating a literal path, so the dev/prod split is visible at a
glance.

Run `make help` for the same list from the terminal.

## Harbor login

```bash
make login
```
Logs into `$(REGISTRY)` with `--tls-verify=false` (insecure internal registry).

## Pull base images

```bash
make pull            # podman pull python:3.12-slim + the vendored litellm image
make pull-discovery  # podman pull python:3.12-slim
make pull-litellm    # podman pull the vendored litellm image
```

## Build / push / deploy images

### Discovery controller: primitives, then compositions

The controller image is tagged `$(CONTROLLER_VERSION)-$(BUILD_DATE)-$(GIT_SHA)`,
for example `0.1.0-20261221-2cfe99e`. There is no `latest` tag. The tag is
immutable, so a node reboot or a rollout can never pull a different build than
the one pinned in the manifest, and the deployed image always identifies the
exact commit it was built from.

Four primitives, one job each. The first three never touch the cluster.

```bash
make controller-build            # podman build $(DISCOVERY_IMG):$(TAG)
make controller-push             # push that tag to Harbor (needs `make login`)
make controller-pin              # point BOTH manifests at $(TAG)
make controller-pin-dev          # point only deploy/dev/discovery-controller-dev.yaml
make controller-pin-prod         # point only deploy/prod/discovery-controller.yaml
make controller-apply-dev        # apply the dev manifest as pinned, wait for rollout
make controller-apply-prod       # apply the prod manifest as pinned, wait for rollout
```

Compositions built from them:

```bash
make controller-release          # build + push + pin both manifests (no cluster)
make controller-release-dev      # build + push + pin the dev manifest only
make controller-release-prod     # build + push + pin the prod manifest only

make controller-deploy-dev       # release-dev + roll dev out (prod untouched)
make controller-deploy-prod      # release-prod + roll prod out
```

#### Shipping an already-validated tag to prod

`BUILD=0` skips both the build and the push, so the composite rolls out an
existing tag instead of rebuilding it. Pair it with `TAG=` to name the exact
build that already passed in dev:

```bash
# prod gets the same bytes dev validated, no rebuild
make controller-deploy-prod BUILD=0 TAG=0.1.0-20261221-2cfe99e

# or just repoint the manifest without touching the cluster
make controller-pin-prod TAG=0.1.0-20261221-2cfe99e
```

This is the recommended prod path: a tag that ran in dev is the thing worth
promoting, and rebuilding it produces different bytes with the same label shape.

The proven sequence is release to dev, watch one sync cycle, then promote:

```bash
make controller-deploy-dev                          # builds, pins, rolls dev
kubectl -n adeo-litellm logs deploy/oicm-discovery-controller-dev | tail
make controller-deploy-prod BUILD=0 TAG=<the-dev-tag>
```

Current state: prod pins
`oicm-discovery-controller:0.1.0-20261221-2cfe99e@sha256:e21e4df97c753ec35736b4c159820230508ca07b1269cdf75174e4a803960a4c`
and dev runs `oicm-discovery-controller:0.1.0-20261221-2cfe99e`.

Legacy aliases kept so existing scripts keep working: `controller-build-dev`
(alias of `controller-build`) and `controller-push-dev` (alias of
`controller-push`).

Bump `CONTROLLER_VERSION` for a release; the date and SHA change on their own,
so two builds of the same version are still distinguishable.

`make push` and `make push-litellm` still push the vendored upstream `litellm`
image under the moving `$(LITELLM_LEGACY_TAG)` (`latest`).

### LiteLLM source image (from repo root Dockerfile)

```bash
make litellm-src-build            # build litellm-src:<branch> (local only)
make litellm-src-channel-tags     # list the tags a push would move
make litellm-src-push-dev         # tag + push <branch>-dev (needs `make login`)
make litellm-src-push-prod        # tag + push <branch>-prod
make litellm-src-build-push-dev   # build then push the dev channel
make litellm-src-build-push-prod  # build then push the prod channel
make litellm-src-pin-dev          # repoint base and dev gateway manifests at <branch>-dev
make litellm-src-pin-prod         # pin the prod overlay at <branch>-prod@sha256:<digest>
make litellm-src-deploy-dev       # pin-dev + apply dev overlay + restart dev gateway
make litellm-src-release-dev      # build-push-dev + deploy-dev
make litellm-src-deploy-prod      # apply prod overlay + ServiceMonitor + restart prod gateway
make litellm-src-release-prod     # build-push-prod + pin-prod + deploy-prod
make litellm-src-release-prod-image  # build, tag -prod, push, pin prod overlay
```

Dev and prod publish to and run from separate channel tags: dev floats on the
mutable `<branch>-dev` tag, prod is pinned to `<branch>-prod@sha256:<manifest
digest>`. The bare branch tag names the local build and is never pushed, so a
dev rebuild cannot overwrite bytes prod names. (`litellm-src-deploy-prod` does
not re-pin; run the pin first, or use the release composite that chains them.)

Current state: the prod overlay pins the prepared
`litellm-src:jya0-v1.108.34-prod@sha256:a3debd4863925ea1a4898617ee3802c22689fd864e879212158eb04aa3cad17c`
for the next rollout, while live prod still runs the prior
`litellm-src:jya0-v1.108.34-prod@sha256:d2fd30c3187539a9c0ea805e06fd582bbb8e2c5c2304923a7aa88d4a1d818451`
image with six ready pods. The canonical rollback package
`prod-live-20261229b` restores that live
`sha256:d2fd30c3187539a9c0ea805e06fd582bbb8e2c5c2304923a7aa88d4a1d818451`
baseline if needed.
Dev runs the mutable `litellm-src:jya0-v1.108.34-dev` tag with 8 workers and is
scaled to 0 replicas after the prod rollout prerequisite.

Historical note (2026-11-03): both gateways then ran
`litellm-src:jya0-v1.106.6` at digest `sha256:c12a86ab…`, which predated the
keyless-TTS fix (`87c91acdcc`). Prod masked that gap because its Deployment set
`HOSTED_VLLM_API_KEY`; dev did not, so a keyless `audio_speech` row (drama-3)
failed its health probe there with `AuthenticationError`.

#### Rebuild speed

`litellm-src-build` keeps three build caches warm through podman cache mounts:
the uv download cache, the cargo registry, and `litellm-rust/target`. Without
them a Python-only edit costs about 12 minutes, because `uv sync` rebuilds this
maturin project's wheel and that re-runs cargo over the whole Rust workspace
under `lto = "fat"` and `codegen-units = 1`. With them warm the same edit builds
in about 81 seconds (measured 2026-11-12, 12-core box: 743.8s before, 81.25s
after, with zero `Compiling` lines).

The cargo target cache id is the content hash of the Rust inputs, computed by
`scripts/rust_cache_key.py`. It cannot be plain mtime: `--timestamp` pins copied
files to `SOURCE_DATE_EPOCH`, which is older than any cached artifact, so cargo
would treat an edited `.rs` file as up to date and reuse a stale native module.
Keying on content means a Rust edit gets a fresh cache id and recompiles. Do not
drop the `RUST_CACHE_KEY` build arg; a build without it clears the target cache
rather than trusting stale artifacts.

### MCP source broker and sidecar images

Both images are built from the branch source and published through per-environment
channels. The broker is a thin layer over the exact gateway digest, so rebuild it
after the gateway image changes.

```bash
make mcp-sidecar-build           # build sidecar at <branch>-dev
make mcp-sidecar-push            # push the dev channel
make mcp-sidecar-pin             # pin the dev overlay tag + digest
make mcp-sidecar-release         # build + push + pin dev, delete the dev broker pod
make mcp-sidecar-push-prod       # retag + push the dev-validated image to <branch>-prod
make mcp-sidecar-pin-prod        # pin prod overlay at <branch>-prod@sha256:<digest>

make mcp-broker-build            # build broker on the running dev gateway digest
make mcp-broker-push             # push the dev channel
make mcp-broker-pin              # pin the dev overlay tag + digest
make mcp-broker-release-dev      # build + push + pin dev, roll the dev broker
make mcp-broker-push-prod        # retag + push the dev-validated image to <branch>-prod
make mcp-broker-pin-prod         # pin prod overlay at <branch>-prod@sha256:<digest>
```

### OICM service-account provisioning

```bash
make oicm-sa-secrets            # generate the two SA Secrets (rotates the password)
                                #   CLUSTER=alain (default) or CLUSTER=abudhabi
make oicm-sa-provision          # run the Al Ain provisioning Job and verify
make oicm-sa-provision-abudhabi # run the Abu Dhabi provisioning Job and verify
make oicm-sa-config             # (re)create the oicm-service-account-provisioner ConfigMap
```

### Cluster apply

One primitive per object group and environment, so a rollout touches only what
it is meant to:

```bash
make dev-controller    # dev controller manifest + dev exclusions, wait
make prod-controller   # apply prod controller manifest + prod exclusions, wait
make dev-gateway       # kubectl apply -k deploy/overlays/dev
make dev-gateway-scoped  # dev overlay render guard + apply
make prod-apply-guard  # approval check only; never touches the cluster
make prod-gateway      # guarded prod overlay apply + prod ServiceMonitor
make prod-gateway-scoped  # alias for the same guarded prod gateway apply

make deploy-dev        # dev-config + dev-controller + dev-gateway
make deploy            # prod-config + prod-controller + prod-gateway
```

The main overlays no longer render the rustfs bootstrap Job; it lives in
`deploy/overlays/<env>/rustfs-bootstrap` and references the ConfigMap and Secret
created by the main overlay, so apply the main overlay first. Every prod apply
must instead go through `scripts/guarded_apply.py prod --target gateway`
(or `--target bootstrap` after approval), which enforces
`LITELLM_PROD_APPLY_APPROVAL=approved` plus a reference before any kubectl call.
All prod Makefile targets above depend on `prod-apply-guard` and invoke
`scripts/guarded_apply.py` before any cluster call. `scripts/strip_excluded_objects.py`
remains a fail-closed render guard that rejects any apply-excluded object in a
rendered overlay rather than stripping it.

`make deploy` used to be one monolithic apply, which meant shipping a controller
change also re-applied the prod gateway overlay. It is now a composition of
`prod-controller` and `prod-gateway`. Neither restarts a gateway whose image has
not changed; use the `litellm-src-*` targets when the image should move.

```bash
make clean        # podman rmi local image
```

## Local development

```bash
make litellm-local-run         # proxy from local venv on :4000 (no DB/Redis)
make litellm-local-datasource  # proxy against port-forwarded cluster datasources
make port-forward-datasources  # port-forward Postgres/Redis/Prometheus (foreground)
make litellm-local-docker      # run built image locally via podman
make litellm-ui-dev            # Next.js UI dev server on :3000
make litellm-local-stop        # stop the local docker container
```

## Live smoke tests (post-merge, against a deployed gateway)

Behavior checks that run against a **deployed** gateway, not the source tree.
Mandatory after every upstream merge (Step 7 of the
[merge technique](../engineering/techniques/upstream_merge_technique.md)). See
`tests/smoke/AGENTS.md` for the suite conventions.

```bash
make smoke-fast          # Tier A: contract only, no inference, ~1-2 min
make smoke-models        # Tier A + B: adds real model calls (costs tokens)
make smoke-leaks         # Tier C read-only: task census + cache boundedness
make smoke-leaks-mutate  # Tier C mutating: DEV ONLY, writes routing_strategy_args
make smoke               # every read-only tier (excludes mutating tests)
```

| Variable | Default | Meaning |
|----------|---------|---------|
| `BASE` | `http://localhost:14001` | Target gateway. Use `https://litellm.ecouncil.ae` for prod. |
| `KEY` | unset | A scoped `key_type=llm_api` key. Required for Tier B and the scoped-auth tests; the master key bypasses `allowed_routes` and cannot prove a customer key works. |
| `MASTER_KEY` | manifest value | Auto-derived from `deploy/base/gateway/secrets/litellm-master-key.yaml`. |

Typical post-merge run:

```bash
KUBECONFIG=~/.kube/oicm-alain.conf \
  kubectl -n adeo-litellm port-forward svc/litellm-proxy-dev 14001:4000 &
cd oicm-litellm-layer
export KEY=sk-...
make smoke
```

> `smoke-leaks-mutate` is excluded from every other target because it writes a
> live router setting through `POST /config/update`, which persists to the DB.
> It restores what it changes, but never point it at prod.

## Docs
```bash
make docs          # build mkdocs site to ./site (gitignored)
```

## Other
```bash
make litellm-logo  # create litellm-logo ConfigMap from decor/ images
```

## Release tooling outside the Makefile

Two scripts own the audited release path; both are tested under
`tests/deploy/`:

- `scripts/release_apply_inventory.py` prints the versioned apply inventory:
  every managed object with one explicit lifecycle rule (applier / operator /
  excluded / historical). `--validate` checks its invariants. A release apply
  set is the applier objects for the touched components, never a blanket
  directory apply.
- `scripts/generate_rollback_package.py` cuts a dated production rollback
  package from live state (sanitized: no secret material, no server noise)
  with a guarded restore script that never deletes objects. The canonical
  package and its runbook are `deploy/rollback/prod-live-20261229b/` and
  `docs/operations/runbooks/rollback.md`.

## Notes
- The kubeconfig default is `~/.kube/oicm-alain.conf` via the `ALAIN_KUBECONFIG`
  variable (an exported `KUBECONFIG` still wins at run time).
- `litellm-local-*` requires the LiteLLM venv at `$(LITELLM_SRC_DIR)/.venv`
  (run `uv sync --extra proxy && uv pip install -e .` in the repo root if missing).
- The `docs` target only **builds** the site locally; there is no push-to-Harbor
  or cluster deploy for the docs site yet (see the Build & Deploy page).