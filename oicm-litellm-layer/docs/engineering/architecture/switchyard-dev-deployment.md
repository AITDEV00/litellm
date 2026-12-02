# Switchyard dev deployment — `adeo/auto`

Status: **deployed and verified on dev, 2026-12-01 (Phase 1: stage_router with a SystemOne tier judge); Phase 2 canary deployed and verified 2026-12-02**. Nothing on this page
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
| Submodule | `vendor/switchyard`, URL `https://github.com/AITDEV00/Switchyard.git` (the fork; upstream has no `stage_review`) |
| Pinned commit | `9fb9b1578763cdf0ef360a39e162ecc17f45e6d8` = tip of the fork's `adeo-stage-review` branch |
| Image | `.../mlops-serving/switchyard:v0.4.0-9fb9b15@sha256:c727ecab6bef012689caac78720a9efc84dac6610ce55056b1ef154de40d42f2` |
| Namespace | `adeo-litellm` |
| Service | `switchyard-dev` (ClusterIP, port 8800) |
| Routes | `adeo/auto` (`stage_router`) and `adeo/auto-kimi-review` (`stage_review`) |
| Efficient target | `deepseek-ai/DeepSeek-V4.1-Flash` |
| Capable target | `zai-org/GLM-5.3` |
| Reviewer (Phase 2) | `moonshotai/Kimi-K3.1-Pro`, one review per session, fail open |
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

- acts only when the deployment's model group is in the exact allowlist
  `{adeo/auto, adeo/auto-kimi-review}`; a near-miss name (say
  `adeo/auto-expensive`) passes through untouched, because a prefix match
  would forward a caller credential to a model nobody vetted for that
  behaviour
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
models too** (and, for the canary, the reviewer), because `forward_auth`
re-authenticates every child call as that same caller. A key scoped to
`adeo/auto-kimi-review` alone gets 403 on the child, which is the correct
behavior, not a bug to work around.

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
`make switchyard-dev-rollback SWITCHYARD_DEV_ROLLBACK_TAG=v0.4.0-5386e20`
(Phase 1 baseline) or `SWITCHYARD_DEV_ROLLBACK_TAG=v0.4.0-f4d3362` (Phase 2
before the consult fix; note that build carries the fail-open bug). The
canary's registration can be removed independently of `adeo/auto` by deleting
its gateway row, since the register script manages each group separately.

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

Status: **deployed and verified on dev, 2026-12-02**. The
`adeo/auto-kimi-review` route (`stage_review`, see the
[Phase 2 design](switchyard-phase2-kimi-review-design.md)) is live beside
`adeo/auto`, both gateway model rows are registered through
`scripts/register_switchyard_dev_model.py`, and the nine-scenario validation
gate below ran against the port-forwarded gateway (14001) and router (18800)
with real spend evidence.

The rollout also surfaced one router bug, fixed on the fork before the
validation completed: the `stage_review` consult used plain `call_model`, so
a reviewer transport error aborted the whole request instead of failing open
(the client received the reviewer's 4xx/5xx and the refund/failure-cap logic
never ran). The unit suite had missed it because its harness force-enables
`recover_errors` on every call. Fork commit `9fb9b15787` consults through
`call_model_with_error_recovery(.., true)` — the same call the advisor gate
makes — with two host-contract regression tests that fail if the fix is
reverted. The image pin and submodule below carry that fix; the pinned image
`f4d3362` is **not** the validated one.

The image pin is
`switchyard:v0.4.0-9fb9b15@sha256:c727ecab6bef012689caac78720a9efc84dac6610ce55056b1ef154de40d42f2`
(source commit `9fb9b15787` on the
[AITDEV00/Switchyard](https://github.com/AITDEV00/Switchyard) `adeo-stage-review`
branch; the digest is the registry's manifest digest, which is what the kubelet
resolves). The podman `--dry-run` against the exact committed TOML prints
`server OK: adeo/auto, adeo/auto-kimi-review`, and the canary does not alter
the `adeo/auto` route: a rollback is `make switchyard-dev-rollback
SWITCHYARD_DEV_ROLLBACK_TAG=v0.4.0-5386e20`.

### Phase 2 validation table (2026-12-02, dev)

Every row ran live on dev against the port-forwarded gateway (14001) and
router (18800) with `key_type=llm_api` virtual keys minted for the proof and
deleted afterward. Admin registration used the master key; all scenario traffic
used the scoped key `swy-p2-scoped` (entitled to the canary, DeepSeek, GLM,
and Kimi). Session ids below are the live `x-litellm-session-id` values, so
each row can be re-joined in `/spend/logs?session_id=...`, the router's
`/tmp/routing.jsonl`, and `kubectl logs deployment/switchyard-dev`.

| # | Requirement | Live evidence | Result |
| --- | --- | --- | --- |
| 1 | Phase 1 `adeo/auto` unchanged | Session `p2-phase1-regression-1`: 200, tier judge `efficient` conf 1.0, child row `DeepSeek-V4.1-Flash` spend `6.12e-06`, parent row spend `0.0`, same model_id `6f252416-...` as before the rollout | pass |
| 2 | Efficient terminal turn gets APPROVE; streaming stays well-formed | Buffered: session `p2-kimi-s2-approve`, router log `stage_review: APPROVE; candidate released unchanged`, selected `DeepSeek-V4.1-Flash`, one Kimi consult row (484/121 tokens) on the caller's key. Streaming: session `p2-kimi-s2-stream`, 12 SSE chunks + `[DONE]`, single `role=assistant`, `finish_reason=stop`, reassembles to one coherent answer, same APPROVE log, no second synthesis call | pass |
| 3 | NEEDS_DEEPER_REASONING causes exactly one revision, never a loop | Session `p2-kimi-s3i-needsdepth`: router log `deeper reasoning requested; one bounded revision` once, answer served by `moonshotai/Kimi-K3.1-Pro`, exactly two Kimi rows (consult 688/1555, revision 325/335), no re-review of the revised turn | pass |
| 4 | Capable-tier turns bypass review | Session `p2-kimi-s3-revision`: judge `capable` at 0.9099, served by `zai-org/GLM-5.3`, no `stage_review:` decision line, zero Kimi spend rows for that session | pass |
| 5 | Tool-call turns bypass review, calls preserved | Session `p2-kimi-s5-toolcall`: request with one `get_weather` tool, answer `finish_reason=tool_calls` with exactly one tool call `('get_weather', '{"city": "Paris"}')`, router handled in 354ms with no consult, zero Kimi rows | pass |
| 6 | Sessionless turns bypass review | No session header: span has no `session_id`, handled in 439ms, no consult log, zero Kimi rows. Control with the same prompt plus a session header (`p2-kimi-s4-sessionless`) did consult | pass |
| 7 | Malformed verdict falls open and refunds the budget | Dev-only fault injection (reviewer system prompt replaced to answer in prose): session `p2-kimi-s8d-malformed`, `consult failed; releasing the candidate reason="parse_error"`, 200 with the DeepSeek candidate ("Paris"), budget refunded — a second turn in the same session consulted again. Restored afterward | pass |
| 8 | Reviewer refusal/unavailability follows fail_open with the failure cap | Dev-only fault injection (reviewer target pointed at a nonexistent model → upstream 403): first validated on the unfixed image, which returned the reviewer's 403 to the caller — the bug above. After the fix: session `p2-kimi-s8b-reviewerdown` returns 200 with the candidate and logs `reviewer unavailable; releasing the candidate (fail open)`; session `p2-kimi-s8c-cap` shows the cap: 6 requests, only 3 fail-open consults (MAX_FAILED_CONSULTS=3), the rest passthrough. Restored afterward | pass |
| 9 | Budget exhaustion is passthrough with zero reviewer calls; budgets are per-session | Session `p2-kimi-s9-budget`: turn 1 APPROVE consumes the single review; turn 2 has zero Kimi rows and no consult log. Session `p2-kimi-s9-independent` in the same window still got its own consult and APPROVE | pass |

Authorization checks run beside the scenarios: a key scoped to the canary
alone (`swy-p2-canary-only`) gets 403 on the child call, which is the designed
fail-closed behavior; missing and malformed caller credentials get 401 at the
gateway before the hook matters. Reviewer and judge spend rows carry the
caller's key hash, not the master key and not the systemone service key.

Two scenarios could not be forced honestly and are recorded as such: a
reviewer *timeout* (as distinct from unavailability) and a fail-closed
configuration (`review_fail_open = false`) were not injected live, because
both require changing the committed route config for the canary beyond what a
proof key is allowed to do; both are covered by the host-contract tests added
with the fork fix. The remaining open items below still apply.

## Phase 2 open items

- The `NEEDS_DEEPER_REASONING` path was exercised with a deliberately
  constraint-heavy prompt; whether real traffic ever triggers it is unknown
  until the canary serves a coding harness.
- Reviewer spend is attributed to the calling key, which matches the Phase 1
  accounting posture but reattributes nothing per tenant; same limitation as
  the tier judge.
- The dev router is one replica with no PDB; unchanged from Phase 1.
- The 0.6 clef cutoff and the review gate's prompt are starting values, not
  calibrated ones.
