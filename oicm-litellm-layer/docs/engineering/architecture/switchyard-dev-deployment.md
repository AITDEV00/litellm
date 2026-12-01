# Switchyard dev deployment — `adeo/auto`

Status: **deployed and verified on dev, 2026-12-01**. Nothing on this page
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
       -> switchyard-dev:8800 (route adeo/auto, type=auto)
       -> dev gateway (concrete child, normal price)
```

The `auto` preset is efficient-first with no first-turn classifier. It is not
the future cross-engine coordinator described in the architecture docs; vLLM
Semantic Router, Fusion, and `adeo/deepthink` are out of scope and not
deployed.

## Configuration identity

| Item | Value |
| --- | --- |
| Submodule | `vendor/switchyard` |
| Upstream | `https://github.com/NVIDIA-NeMo/Switchyard.git` |
| Pinned commit | `5386e20657a9a5e43bf6e4ba1895c1db5b68ea23` (tag v0.4.0) |
| Image | `.../mlops-serving/switchyard:v0.4.0-5386e20@sha256:69533f8c76da2c1eda4fd39fdcd589034900685a9d19263d62b172c6b6b17c45` |
| Namespace | `adeo-litellm` |
| Service | `switchyard-dev` (ClusterIP, port 8800) |
| Route | id `adeo/auto`, `type = "auto"` |
| Efficient target | `zai-org/GLM-5.3-Flash` |
| Capable target | `zai-org/GLM-5.3` |

Manifests: `deploy/dev/switchyard/` in this repository (ConfigMap, Deployment
with the Service, NetworkPolicy). The TOML source of truth is
`deploy/dev/switchyard/switchyard.toml`; the ConfigMap embeds the same file.
Validate a change locally before rollout:

```bash
podman run --rm -v $PWD/oicm-litellm-layer/deploy/dev/switchyard/switchyard.toml:/etc/switchyard/config.toml:ro,Z \
  registry.adeoaiengine.ecouncil.ae/openinnovationai/platform/mlops/mlops-serving/switchyard:v0.4.0-5386e20 \
  --config /etc/switchyard/config.toml --dry-run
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

## Billing contract

- parent `adeo/auto` is registered with `input_cost_per_token: 0` and
  `output_cost_per_token: 0`, so the orchestration charge is 0 and Switchyard's
  returned cost headers cannot reintroduce one (explicit custom pricing wins
  over provider cost headers)
- each child call is an ordinary gateway request on the concrete model group
  and carries that model's real price
- both rows attribute to the calling user/key; nothing is hidden behind an
  internal-call origin

Verified on 2026-12-01: for one 65-token call, parent row `adeo/auto` spend
`0.0`, child row `zai-org/GLM-5.3-Flash` spend `3.397e-05`, same 65 tokens,
same user. Two sequential callers sharing one session id were each billed to
themselves only.

## Session evidence

With `--routing-log-file /tmp/routing.jsonl` set, `GET
/v1/routing/session-stats?session_id=...` aggregates per session. Two
correlated turns in session `sess-cont-9` showed 2 calls, 70 prompt and 31
completion tokens, all on `zai-org/GLM-5.3-Flash`, with
`provider_reported_calls: 2`, matching the child rows in the gateway spend
log. The routing log itself records only routing/accounting fields (model,
target, tier, tokens, session_id, turn_id, cost) and no header or credential
material.

## Rollback

Dev objects are created by four files and none of them are referenced by
anything else, so rollback is a delete plus removing the model row:

```bash
kubectl -n adeo-litellm delete -f deploy/dev/switchyard/
# then delete the adeo/auto model row (admin API or UI), or:
# DELETE via /model/delete with model_id=<the id shown by /model/info>
```

To temporarily disable routing without removing Switchyard, remove
`litellm_hooks.switchyard_forward_auth.switchyard_forward_auth` from the
dev config callbacks, re-apply the overlay, and restart the gateway; calls to
`adeo/auto` then fail closed on auth, which is the safe direction. The two
proof users and temporary keys used during verification were already deleted.

## Open items

- The second-caller test used a second virtual key minted for the purpose
  rather than a second real person; no human second user has exercised this.
- Delegated IdP (Microsoft SSO) traffic has not been driven through `adeo/auto`;
  only virtual-key bearers are proven.
- Switchyard runs one replica with no PDB; acceptable for dev, not for a
  traffic path.
