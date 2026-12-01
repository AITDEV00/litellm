# Switchyard dev deployment — `adeo/auto`

Status: **deployed and verified on dev, 2026-12-01 (Phase 1: stage_router with
a SystemOne tier judge)**. Nothing on this page
applies to prod. This page describes what is running; the architecture
references and open future work live in
[the architecture index](README.md),
[THREE_SYSTEMS](THREE_SYSTEMS.md), and
[routing/accounting contract](DECISION_ROUTING_ACCOUNTING.md).

## What this is

NVIDIA NeMo Switchyard runs in namespace `adeo-litellm` as a dev-only model
router. The dev gateway registers one ordinary model, `adeo/auto`, whose
upstream is Switchyard. Switchyard picks between two real dev child models and
calls the child **through the same dev gateway**, so the child call is ordinary
model inference under the original caller's identity:

```
caller -> dev gateway (adeo/auto, zero-priced parent)
       -> switchyard-dev:8800 (route adeo/auto, type=stage_router)
          |\ capable: zai-org/GLM-5.3        (hard override or clef >= 0.6)
          |\ efficient: deepseek-ai/DeepSeek-V4.1-Flash (default)
          \-- on ambiguous turns only: Cloudflare/clef-flash over
              /v1/systemone as the binary tier judge (decision target `clef`)
       -> dev gateway (concrete child, normal price)
```

Phase 1 replaced the earlier `type = "auto"` preset with an explicit
`stage_router` so the tier judge could be attached: DeepSeek V4.1 Flash is the
efficient default, GLM 5.3 is the capable tier for difficult coding and
recovery, and clef-flash is consulted only on ambiguous or no-history turns.
Stage's own tool-result signals (repeated failure, critical error, compaction)
still escalate to GLM without consulting clef. This is not the future
cross-engine coordinator described in the architecture docs; vLLM Semantic
Router, Fusion, and `adeo/deepthink` are out of scope and not deployed.

## Configuration identity

| Item | Value |
| --- | --- |
| Submodule | `vendor/switchyard` |
| Upstream | `https://github.com/NVIDIA-NeMo/Switchyard.git` |
| Pinned commit | `5386e20657a9a5e43bf6e4ba1895c1db5b68ea23` (tag v0.4.0) |
| Image | `.../mlops-serving/switchyard:v0.4.0-5386e20@sha256:69533f8c76da2c1eda4fd39fdcd589034900685a9d19263d62b172c6b6b17c45` |
| Namespace | `adeo-litellm` |
| Service | `switchyard-dev` (ClusterIP, port 8800) |
| Route | id `adeo/auto`, `type = "stage_router"` |
| Efficient target | `deepseek-ai/DeepSeek-V4.1-Flash` |
| Capable target | `zai-org/GLM-5.3` |
| Tier judge | `Cloudflare/clef-flash` over `/v1/systemone`, decision target `clef` |
| Classifier credential | virtual key `switchyard-dev-systemone` in Secret `switchyard-dev-systemone-key`, env `SWITCHYARD_DEV_SYSTEMONE_KEY` |

Manifests: `deploy/dev/switchyard/` in this repository (ConfigMap, Deployment
with the Service, NetworkPolicy). The TOML source of truth is
`deploy/dev/switchyard/switchyard.toml`; the ConfigMap embeds the same file
through `scripts/sync_switchyard_dev_config.py`, and
`tests/deploy/test_switchyard_dev_config.py` fails if the two drift.

The lifecycle is scripted, not manual:

```bash
make switchyard-dev-config          # regenerate + dry-run the real binary
make switchyard-dev-secret          # create/update the classifier key Secret
make switchyard-dev-deploy           # apply manifests + restart + wait
make switchyard-dev-model-register   # (re)create the gateway model row
make switchyard-dev-rollback SWITCHYARD_DEV_ROLLBACK_TAG=<tag>
make switchyard-dev-uninstall        # delete the four objects
make switchyard-dev-model-unregister # remove just the gateway model row
```

## Authentication flow

Switchyard holds no credential. Its single `llm_client` sets
`forward_auth = true` and omits `api_key_env`, so it replays whatever
`Authorization` arrived. The gateway's deployment hook
(`litellm_hooks.switchyard_forward_auth`, in the shared hooks ConfigMap) is
what restores the caller's raw bearer onto the outbound request; LiteLLM
itself never forwards it. The hook:

- acts only when the deployment's model group is `adeo/auto`
- copies inbound `authorization` (any case) to exactly one outbound value
- fails closed with no service-key fallback when the caller credential is
  missing or malformed
- strips hop-by-hop headers, `Host`, `Content-Length`, and `x-litellm-api-key`
- keeps correlation headers (`traceparent`, `tracestate`, `baggage`,
  `x-request-id`, `x-litellm-session-id`) and maps
  `x-litellm-session-id` to `x-switchyard-session-id`, `x-litellm-trace-id`
  to `x-switchyard-request-id`, when the caller did not set the Switchyard
  form itself
- restates `Content-Type: application/json`, because the header map is rebuilt

A consequence verified live: the caller's key must be **entitled to the child
models too**, because `forward_auth` re-authenticates the child call as that
same caller. A key scoped to `adeo/auto` alone gets 403 on the child, which is
the correct behavior, not a bug to work around.

The tier judge is the one deliberate exception to "no held credential".
v0.4.0 `decision_clients` cannot forward a caller bearer at all: the
SystemOne client takes one static key read at startup (`config.rs`,
`DecisionClientConfig.api_key_env`). That key is a dedicated virtual key
scoped to `Cloudflare/clef-flash` only, with a small budget, stored in the
`switchyard-dev-systemone-key` Secret and referenced by `secretKeyRef`. It is
never the gateway master key, and it grants no model other than the judge.

## Billing contract

- parent `adeo/auto` is registered with `input_cost_per_token: 0` and
  `output_cost_per_token: 0`, so the orchestration charge is 0 and Switchyard's
  returned cost headers cannot reintroduce one (explicit custom pricing wins
  over provider cost headers)
- each child call is an ordinary gateway request on the concrete model group
  and carries that model's real price
- both rows attribute to the calling user/key; nothing is hidden behind an
  internal-call origin

Verified 2026-12-01 (Phase 1, stage_router + clef judge): for a complex
debugging request, parent row `adeo/auto` spend `0.0`, child row
`zai-org/GLM-5.3` spend `0.00063544` over 212 tokens, both under the calling
key's alias. For a simple request, child row
`deepseek-ai/DeepSeek-V4.1-Flash` spend `3.84e-06` over 27 tokens, parent
`0.0`. Classifier rows are separate: every clef judgment is billed under the
`switchyard-dev-systemone` alias, never the caller's, with the judge's own
token counts. Attribution of classifier spend back to a tenant is not
implemented; v0.4.0 records it under the service identity only.

## Session evidence

With `--routing-log-file /tmp/routing.jsonl` set, `GET
/v1/routing/session-stats?session_id=...` aggregates per session and splits
`answer_cost` from `routing_cost`. The routing log also records a per-decision
outcome object with the judge evidence, for example a clef verdict of
`capable` at `0.9529` probability against the 0.6 cutoff, and a `fail_open`
outcome with `reason_code: upstream_non_5xx` when the judge is unavailable.
It contains only routing/accounting fields; no header or credential
material. Verified live: simple and clean-progress sessions selected the
efficient tier; a complex debugging session and a repeated-failure history
both escalated to capable, the latter through Stage's own `override` path
with zero classifier calls.

## Rollback

The exact Phase 1 baseline is the state described by this page at commit
`20e372cb6a1` plus the Phase 1 config. To restore it after an experiment:

```bash
git checkout <phase1-baseline-commit> -- oicm-litellm-layer/deploy/dev/switchyard/
make switchyard-dev-deploy
make switchyard-dev-model-register
```

To remove the router entirely:

```bash
make switchyard-dev-model-unregister   # gateway model row
make switchyard-dev-uninstall          # Deployment, Service, ConfigMap, NetworkPolicy
kubectl -n adeo-litellm delete secret switchyard-dev-systemone-key
```

A live image rollback without touching the manifest:
`make switchyard-dev-rollback SWITCHYARD_DEV_ROLLBACK_TAG=v0.4.0-5386e20`.

To temporarily disable routing without removing Switchyard, remove
`litellm_hooks.switchyard_forward_auth.switchyard_forward_auth` from the
dev config callbacks, re-apply the overlay, and restart the gateway; calls to
`adeo/auto` then fail closed on auth, which is the safe direction. The
`switchyard-dev-systemone` key is the only credential that outlives a proof
run; every temporary proof key is deleted at the end of each session.

## Open items

- The second-caller test used a second virtual key minted for the purpose
  rather than a second real person; no human second user has exercised this.
- Delegated IdP (Microsoft SSO) traffic has not been driven through `adeo/auto`;
  only virtual-key bearers are proven.
- Switchyard runs one replica with no PDB; acceptable for dev, not for a
  traffic path.
- The 0.6 clef cutoff is a starting value, not a calibrated one. Live checks
  show a trivial typo fix scored `capable` at 0.043 (efficient, correct) and a
  detailed-debugging request at 0.9529 (capable, correct), but no benchmark
  fixes the false-positive/false-negative boundary; tune from evidence.
- Judge spend is recorded under the `switchyard-dev-systemone` service
  identity only. Reattributing classifier cost per tenant needs a separate
  measured mechanism; v0.4.0 does not provide one.
- The dev namespace has two deployments registered under the same
  `deepseek-ai/DeepSeek-V4.1-Flash` model name (both hosted_vllm, both priced
  identically). LiteLLM load-balances between them, so the routing log's
  `model` field names the model, not the exact deployment; spend rows do not
  distinguish which of the two served a given call.

## Phase 2 state: the Kimi review canary

The `adeo/auto-kimi-review` route (`stage_review`, see the
[Phase 2 design](switchyard-phase2-kimi-review-design.md)) is configured and
its image is built and pushed, but the cluster was unreachable when it was
finalized, so the live rollout and the on-cluster validation gate have not
run. The pending sequence, exactly as the Makefile encodes it:

```bash
# from oicm-litellm-layer, with the bastion tunnel up
make switchyard-dev-deploy   # applies the manifests, restarts, waits for rollout
make switchyard-dev-model-register  # then register adeo/auto-kimi-review at the
                                    # gateway per scripts/register_switchyard_dev_model.py
```

The image pin is
`switchyard:v0.4.0-f4d3362@sha256:5135b6f37c15bd5cc044bf289aee24ff7c5980dc75a365342016e33571024ad4`
(source commit `f4d336258` on the
[AITDEV00/Switchyard](https://github.com/AITDEV00/Switchyard) `adeo-stage-review`
branch). The podman `--dry-run` against the exact committed TOML prints
`server OK: adeo/auto, adeo/auto-kimi-review`, and the canary does not alter
the `adeo/auto` route: a rollback is `make switchyard-dev-rollback
SWITCHYARD_DEV_ROLLBACK_TAG=v0.4.0-5386e20`.

Do not mark the Phase 2 validation table complete until the nine live
scenarios in the design doc run against the port-forwarded gateway
(14001) and router (18800) with real spend evidence attached.
