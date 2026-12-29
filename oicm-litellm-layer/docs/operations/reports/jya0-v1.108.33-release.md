# jya0-v1.108.33 prod release record (2026-12-21)

> **Historical release record.** This page preserves the 2026-12-21 release facts and its pre-release rollback package (`deploy/rollback/prod-live-20261221/`). The canonical rollback package for current live prod is `deploy/rollback/prod-live-20261229b/`, and current rollout state is in `deploy/README.md` and [deployment](../deployment.md).

Gateway release from branch `jya0-v1.108.33` (runtime source commit `2cfe99e87bf`, hosted_vllm decision image forwarding, orphaned query-engine reap, and routing-strategy sync key fix). Released to dev first, then prod, per the standard two-stage flow.

## Source and channels

The gateway runtime source is `2cfe99e87bf`. Both the dev and prod channel pins use `litellm-src:jya0-v1.108.33-*@sha256:72fb902c09e0963f7df00c18b413e2921d9eee68af437a6639be0915fd246b23`. Commits after `2cfe99e87bf` touch only `oicm-litellm-layer/`, outside the gateway image build context, so the runtime bytes match the validated source.

The controller is `oicm-discovery-controller:0.1.0-20261221-2cfe99e@sha256:e21e4df97c753ec35736b4c159820230508ca07b1269cdf75174e4a803960a4c`. The MCP broker is `litellm-mcp-broker:jya0-v1.108.33-prod@sha256:bde15dd8b1ee74a35823277562abd4d76da898a1d205141cf38d80bd4a6c6e2f`, built on the gateway digest above, and the sidecar is `mcp-source-link-worker:jya0-v1.108.33-prod@sha256:d74fd3a86c09aa7b5cf7c48977530d8e274be70f5c34f32e43341a75f01b4a3c`.

The pre-release rollback package is `deploy/rollback/prod-live-20261221/`, captured read-only from live prod at `2026-12-21T13:16:02Z` before the rollout. It pins the v1.108.21 gateway, controller `0.1.0-20261218-28a892d`, broker and sidecar v1.108.5, and the 28-object `apply-inputs.txt` restore set.

## Applied resources

- `make controller-deploy-prod BUILD=0 TAG=0.1.0-20261221-2cfe99e` applied the controller manifest and completed its rollout.
- `make litellm-src-deploy-prod LITELLM_SRC_TAG=jya0-v1.108.33` applied the scoped prod overlay, which pins the gateway, broker, and sidecar images, then restarted `litellm-proxy`. The separate `deployment/litellm-mcp-broker` rollout was waited to completion.
- The first new gateway pod applied the two additive Prisma migrations at boot: `20261029000000_add_background_response_settlement` and `20261122000000_add_background_response_creator`. Prisma reported 226 migrations found, both applied, and `All migrations have been successfully applied`. The second new pod acquired the migration lock, found 226 migrations, and reported `No pending migrations to apply.` No migration or pool-timeout errors followed. The v1.108.21 rollback image is schema-compatible, but the two extra tables remain after a rollback.

## Dev validation before promotion

- `pytest tests/deploy -q`: 178 passed.
- `python3 scripts/release_apply_inventory.py --validate`: OK.
- `make smoke` against dev with a temporary scoped key: 88 passed, 1 deselected. The temporary key was created and deleted during the run.
- Dev d3-turbo and karpo image probes through the patched gateway all returned 200 with the expected image tokens and answers.
- Dev broker `/health` 200 and sidecar `/readyz` 204.

## Prod validation after rollout

Both gateway pods run `litellm-src@sha256:72fb902c...` at 1/1 Ready with 0 restarts: `litellm-proxy-b544fbdb5-mhbwr` and `litellm-proxy-b544fbdb5-zcz6d`. The preceding ReplicaSet pod finished terminating. The controller `oicm-discovery-controller-659dd5f784-gmmg6` is 1/1 Ready with the pinned digest. The broker `litellm-mcp-broker-5bf5bb5dc9-2mbrm` is 2/2 Ready with the pinned broker and sidecar digests.

Public health probes returned 200 for `/health/liveness`, `/health/liveliness`, and `/health/readiness`. An authorized `GET /v1/models` with the supplied key returned 200 and 11 models, including `vllm-sr/d3-turbo` and `MachinePulseAI/karpo-decision-31B`. A real `/v1/chat/completions` request to `deepseek-ai/DeepSeek-V4.1-Flash` returned 200 with `prod-check-ok` (12 prompt tokens, 5 completion tokens).

Image forwarding on the production gateway, all 200:

| Request | Input tokens | Result |
| --- | ---: | --- |
| d3 `/v1/systemone`, top-level `images` with `example-panda.jpg` | 1195 | `animal: 0.944068`, `kind: panda` at 0.757129 |
| d3 `/v1/decisions`, `input_image` with `example-panda.jpg` | 1195 | `animal: 0.944068`, `kind: panda` at 0.757129 |
| karpo `/v1/systemone`, `state.image_url` two-tone image | 764 | `left_color: red` at 0.999692, `has_text: 0.000106` |
| karpo `/v1/systemone`, top-level `images` two-tone image | 759 | `left_color: red` at 0.999758, `has_text: 0.000175` |
| karpo `/v1/decisions`, `input_image` two-tone image | 759 | `left_color: red` at 0.999758, `has_text: 0.000175` |

The broker control endpoint returned 200 for `/health` and 200 for authenticated `/v1/source-link/peers`; the sidecar returned 204 for `/readyz`.

Controller reconciliation: full sync completed with 26 models registered; heartbeats returned 200 every 30 seconds through the observed window. A 15-minute controller log scan from `2026-12-21T13:25Z` to `13:41Z` found zero delete/drop/remove lines. The only recurring controller errors are the pre-existing `Status poll failed for source abudhabi ... No address associated with hostname` lines and the related submariner abudhabi model fallback. The sidecar emits recurring `origin mcp probe did not receive a matching JSON-RPC result; retaining last verified catalog for 30s` lines while origin MCP workers fail their probes; broker health, peers, and sidecar readiness remain healthy.

After the release validation, the controller full-sync interval was changed from 300 seconds to 60 seconds in both controller manifests (commit `0972332e7fb`). Dev was rolled out first and verified, then prod was applied with `make controller-apply-prod`. The prod controller `oicm-discovery-controller-56d99d46c7-2kqfj` runs with `SYNC_INTERVAL=60`; full syncs started at 13:42:04 and 13:43:22 and registered 26 models each. The new pod logs contain no delete/drop/remove lines; the only errors remain the abudhabi status-poll DNS failures.

## Rollback

The one-line rollback command is:

```bash
cd /home/jyao/ADEO/service/litellm && KUBECONFIG="$HOME/.kube/oicm-alain.conf" ROLLBACK_API_KEY="<authorized key for /v1/models>" bash oicm-litellm-layer/deploy/rollback/prod-live-20261221/rollback.sh
```

Before the rollout, the package passed `bash -n`, every `SHA256SUMS` entry verified, the 28-object inventory was validated, and `kubectl apply --dry-run=server` over the exact apply inputs exited 0 with only the harmless warning about `litellm-logo` lacking the last-applied annotation. Because the package restores the pre-release controller manifest, rolling back also returns `SYNC_INTERVAL` to 300.

## Known limitations

The release restores configuration only. A rollback does not restore SQL rows, Redis keys, RustFS objects or PVC contents, and it does not drop the two additive background-response tables created by this release. Operator-controlled credential Secrets are preserve-only and must already exist; a missing credential blocks restore by design. The abudhabi DNS status-poll errors and sidecar origin probe warnings above are not caused by this release and do not block broker readiness.
