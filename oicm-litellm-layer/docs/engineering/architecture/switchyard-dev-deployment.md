# Switchyard dev deployment — `adeo/auto`

Status: **generic four-tier `stage_cascade_tiers` redeployed and verified on dev
2026-12-22 (`v0.4.0-d508ac0`); earlier three-tier `stage_cascade` deployed and
verified on dev and prod 2026-12-02, with failure-path hardening and honest
parameter stamping reverified in both environments 2026-12-03**.
This page describes what is running in both environments; the architecture
references and open future work live in
[the architecture index](README.md),
[THREE_SYSTEMS](THREE_SYSTEMS.md), and
[routing/accounting contract](DECISION_ROUTING_ACCOUNTING.md).

## What this is

NVIDIA NeMo Switchyard runs in namespace `adeo-litellm` as a model router,
deployed as `switchyard-dev` and `switchyard-prod` with the same pinned fork
commit. The dev gateway registers one ordinary model, `adeo/auto`, whose
upstream is Switchyard. Switchyard picks one of four configured dev tiers per
turn and calls the child **through the same dev gateway**, so the child call is
ordinary model inference under the original caller's identity. The implementation
plan and alive/dead code inventory is
[adeo-auto-routing-plan.md](adeo-auto-routing-plan.md):

```
caller -> dev gateway (adeo/auto, zero-priced parent)
       -> switchyard-dev:8800 (route adeo/auto, type=stage_cascade_tiers)
          |\ specialist: Qwen/Qwen4-35B-A3B       (judge-only, hard-forced off)
          |\ reasoner: moonshotai/Kimi-K3.1-Pro  (clef selects it only for
          |                                          genuinely reasoning-heavy turns)
          |\ capable: zai-org/GLM-5.3            (hard override or clef choice)
          |\ efficient: deepseek-ai/DeepSeek-V4.1-Flash (default)
          \-- on ambiguous turns only: Cloudflare/clef-flash over
              /v1/systemone as the four-choice tier judge (decision target `clef`)
       -> dev gateway (concrete child, normal price)
```

The route is a `stage_cascade_tiers`: the tool-signal scoring, tier holds, and
picker default of a `stage_router`, plus configuration-driven tiers above
`capable`.
Exactly one leaf answers each turn and its response is the final answer: no
second model reviews or rewrites it afterward, and no review budget exists.
The two selection origins are disjoint by design:

- Stage's own tool-result escalation from the default tier lands on GLM
  (`capable`) as it did before the reasoner existed. When the current tier is
  already `capable`, the generic rank step in `score_tier` currently selects
  the next higher non-judge-only rank, so a later signal can reach the reasoner
  even though the intended contract reserves it for the judge. That conflict is
  tracked in [adeo-auto-routing-plan.md](adeo-auto-routing-plan.md).
- In the intended contract the reasoner tier is reachable only through the clef
  judge, whose instructions reserve it for genuinely reasoning-heavy turns
  (multi-step mathematics, deep logical analysis, tight interacting constraints),
  not merely large tasks.
- When the judge is unavailable or its answer names no tier, the turn falls
  open to the picker default (efficient), which is exactly what a
  `stage_router` without a classifier does on the same request.

This is not the future cross-engine coordinator described in the architecture
docs; vLLM Semantic Router, Fusion, and `adeo/deepthink` are out of scope and
not deployed. `adeo/deepthink` remains multi-model panel synthesis and is a
separate surface from Kimi's per-turn reasoner role here.

## Configuration identity

| Item | Value |
| --- | --- |
| Submodule | `vendor/switchyard`, URL `https://github.com/AITDEV00/Switchyard.git` (the fork; upstream has no `stage_cascade`) |
| Pinned commit | `394643e443` on the fork's `jya0-switchyard-v1.108.21` branch (implementation `d508ac0d9e` plus the pinned third-party reference recipe; see `git submodule status vendor/switchyard` for the full SHA) |
| Reference recipe | `vendor/switchyard/references/third_party_repos.toml` pins each third-party repo the implementation uses; `vendor/switchyard/scripts/fetch_third_party_repos.py` checks them out |
| Image | `.../mlops-serving/switchyard:v0.4.0-d508ac0@sha256:3c00d6b19cbfc1c122d73ae9196c5c1bf6bff188ee9c1b6f16ab3b85c5e5a69e` |
| Namespace | `adeo-litellm` |
| Service | `switchyard-dev` (ClusterIP, port 8800) |
| Route | `adeo/auto` (`stage_cascade_tiers`), the only public name |
| Efficient target | `deepseek-ai/DeepSeek-V4.1-Flash` |
| Capable target | `zai-org/GLM-5.3` |
| Reasoner target | `moonshotai/Kimi-K3.1-Pro` |
| Specialist target | `Qwen/Qwen4-35B-A3B` (judge-only, `allow_hard_forced_judge_only = false`) |
| Tier judge | `Cloudflare/clef-flash` over `/v1/systemone`, decision target `clef`, four choices `efficient`/`capable`/`reasoner`/`specialist` |
| Classifier credential | virtual key `switchyard-dev-systemone` in Secret `switchyard-dev-systemone-key`, env `SWITCHYARD_DEV_SYSTEMONE_KEY` |

The judge's four choice IDs match the four configured target keys by exact
name; the route refuses to load if a choice is missing or an extra one is
present, so a tier can never be silently unreachable through the judge. The
binary cutoff (`cutoff`/`apply_cutoff_to`) is rejected on this route type:
selection is by the chosen option, not a probability threshold.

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

### Dev verification (2026-12-22)

`v0.4.0-d508ac0` (fork commit `d508ac0d9e`) was built, pushed, pinned, and
deployed to `switchyard-dev` through `make switchyard-dev-deploy`. The real
binary `--dry-run` accepted `adeo/auto` before the rollout, and the pod rolled
out on the pinned digest.

Live checks through the port-forwarded dev gateway with a temporary
`llm_api` key scoped to `adeo/auto` and all four leaves:

| Case | Result |
| --- | --- |
| `test_behavior_contract.py` (chat decision id, stream decision id, `reasoning_effort: none`) | 3 passed |
| Non-stream `adeo/auto` chat | 200, `x-switchyard-decision-id` header present |
| Stream `adeo/auto` chat | 200, `x-switchyard-decision-id` header present |
| Repeated failing tool results | 200, routed to `zai-org/GLM-5.3` with `source: override`, `outcome_class: NoProgress`, semantic actions `action_rounds: 3`, `action_kind_count: 1` |
| Reasoning-heavy prompt | 200, routed to `moonshotai/Kimi-K3.1-Pro` with `judge_called: true` and confidence `0.961748` |

Routing and turn-completion observation events now carry the full bounded
`semantic_actions` summary; the live events above confirmed it is populated for
tool turns and appears on both event types.

## Authentication flow

Switchyard holds no credential. Its single `llm_client` sets
`forward_auth = true` and omits `api_key_env`, so it replays whatever
`Authorization` arrived. The gateway's deployment hook
(`litellm_hooks.switchyard_forward_auth`, in the shared hooks ConfigMap) is
what restores the caller's raw bearer onto the outbound request; LiteLLM
itself never forwards it. The hook:

- acts only when the deployment's model group is in the exact allowlist
  `{adeo/auto}`; a near-miss name (say `adeo/auto-expensive`, or the retired
  `adeo/auto-kimi-review`) passes through untouched, because a prefix match
  would forward a caller credential to a model nobody vetted for that
  behaviour
- copies inbound `authorization` (any case) to exactly one outbound value
- fails closed with no service-key fallback when the caller credential is
  missing or malformed
- verifies the raw bearer against the authenticated credential object when
  present, failing closed on mismatch; strips inbound routing headers and
  re-emits only validated gateway-derived session, agent, turn, session-final,
  caller-scope, and correlation values
- validates identifiers and correlation values (length, control characters,
  printable header values) before forwarding; drops oversized or injected
  routing headers
- strips hop-by-hop headers, `Host`, `Content-Length`, `Cookie`, and gateway
  credential headers; keeps only an allowlist of safe correlation headers from
  `extra_headers`
- maps `x-litellm-session-id` or `x-session-id` to `x-switchyard-session-id`,
  derives `x-switchyard-turn-id` from metadata or the trace id, and forwards a
  hashed caller-scope reference so Switchyard state is isolated per caller
- publishes a cached `x-switchyard-tier-capacity` snapshot with schema version,
  source, degradation marker, cooldown-aware health, and raw in-flight/capacity
  values when real limits exist. Cold start is router-only; background refresh
  merges Prometheus latency percentiles, sample counts, streaming TTFT, failure
  and request rates, and per-deployment in-flight sums, with bounded timeouts
  and unknown-on-failure behavior. Latency values are normalized to milliseconds,
  failure rate is a bounded ratio, and saturated, unhealthy, stale, malformed, or
  high-failure candidates cannot receive optional deterministic escalation. It
  does not fabricate a concurrency limit or read unused legacy cache keys under
  `usage-based-routing-v2`
- restates `Content-Type: application/json`, because the header map is rebuilt
- reads the router's `x-switchyard-decision-id` response header from the
  upstream response metadata and re-emits it on the LiteLLM response so the
  gateway row can join the `routing_decision` and `turn_completion` events
- `GET /v1/routing/session-stats` is bounded by a 64 MiB log snapshot limit and
  can be disabled with `SWITCHYARD_DISABLE_SESSION_STATS=1` or protected with
  `SWITCHYARD_SESSION_STATS_TOKEN`; production should use the disable switch or
  token until log retention and access controls are verified

A consequence verified live: the caller's key must be **entitled to the child
models too**, because `forward_auth` re-authenticates every child call as that
same caller. A key scoped to `adeo/auto` alone gets 403 on the child when the
cascade selects a tier it is not entitled to, which is the correct behavior,
not a bug to work around.

Known live drift (2026-12-23): the dev `litellm-proxy-dev` Deployment still
mounts an out-of-repo `litellm-hooks-dev` ConfigMap (866-line hook), while the
repository overlay mounts the shared `litellm-hooks` ConfigMap (804-line current
hook) and the live shared copy is stale at 464 lines. The hook contract above
describes the repository hook; reconciling the dev mount and rolling the shared
hook remain open work tracked in
[adeo-auto-routing-plan.md](adeo-auto-routing-plan.md).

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
- rows attribute to the calling user/key; nothing is hidden behind an
  internal-call origin
- exactly one leaf completion is spent per turn: the cascade routes once, the
  selected tier's model answers, and no consult, review, or rewrite call
  follows

Verified live (Phase 1 posture, unchanged by the cascade): for a complex
debugging request, parent row `adeo/auto` spend `0.0`, child row
`zai-org/GLM-5.3` spend `0.00063544` over 212 tokens, both under the calling
key's alias. For a simple request, child row
`deepseek-ai/DeepSeek-V4.1-Flash` spend `3.84e-06` over 27 tokens, parent
`0.0`. Classifier rows are separate: every clef judgment is billed under the
`switchyard-dev-systemone` alias, never the caller's, with the judge's own
token counts. Attribution of classifier spend back to a tenant is not
implemented; v0.4.0 records it under the service identity only.

## Capability turn: modality eligibility and reasoning effort

Image `v0.4.0-73497fa@sha256:5686fa60cad88340adc28d05681699c18ce8b2ae61b0c27c800bc160b7afec5b`
(fork commit `73497fa2e8`) adds two behaviors to the cascade. The TOML now
declares `supports_images` per target: `true` on DeepSeek, `false` on GLM,
`true` on Kimi. A leading `ModalityGate` classifier runs before every other
classifier: a text-only turn abstains and the cascade behaves exactly as
before; a turn carrying images in the current messages, conversation
history, or a tool result is routed only along the vision-eligible chain
(efficient -> capable -> reasoner minus GLM), so GLM can never serve it, not
when the judge suggests it, not via a signal escalation or a hold. When the
signals would have escalated off the efficient tier, the gate escalates to
the reasoner instead. A turn whose images no tier accepts fails before any
model call with a routing error.

Reasoning effort passes through unchanged: `reasoning_effort` is accepted on
`adeo/auto` (the row declares `allowed_openai_params: ["reasoning_effort"]`),
decoded by the router, and re-emitted to whichever leaf serves the turn. A
target's TOML `reasoning_effort` pin still overrides, per operator intent;
without a pin the caller's value wins.

### Dev verification (2026-12-03)

Through the port-forwarded dev gateway with a temporary key scoped to
`adeo/auto` plus all three leaves:

| Case | Result |
| --- | --- |
| Text-only turn | 200; DeepSeek (efficient), behavior unchanged from before the gate |
| Image in the current turn | 200; DeepSeek served, answered "Red" |
| Image only in history | 200; DeepSeek served |
| Image inside a `tool` result | 200; DeepSeek served, answered "Red" |
| Image + `reasoning_effort: high` | 200; DeepSeek with 30 reasoning tokens on the leaf call |
| Streamed image turn | 200; DeepSeek served |
| Effort matrix (low/medium/high x all three leaves) | 9/9 200; judge-forced prompts landed DeepSeek/GLM/Kimi respectively, each with nonzero reasoning tokens on the leaf |
| GLM image spend | none: zero GLM rows in the routing log or `/spend/logs` for image turns; every image turn billed DeepSeek |

Normalized `/model_group/info` after a fresh gateway restart (the stamp
survives boot): `max_input_tokens` 460224, `max_output_tokens` 64000,
`supports_vision` true (backed by the eligibility gate), `supports_reasoning`
true, `supported_reasoning_efforts` `[low, medium, high]` (the set every leaf
accepted live), 33 `supported_openai_params` including `reasoning_effort`
(the count as stamped that day; the later hardening turn below removed
`thinking` and derives the list as an intersection, so the current stamp is
32), parent prices 0.0. `scripts/register_switchyard_dev_model.py` derives the
whole stamp from the live leaf rows: equal limits across leaves or it
refuses, vision true only when an eligible leaf declares it, efforts only
what every leaf lists as a supported param. Its dry run reconciles without
`--replace` once the row matches, and `tests/deploy/` holds 171 passing
tests over it. The dev gateway overlay had lost the forward-auth hook
callback during a regeneration (a ConfigMap `data` patch replaces the whole
file, so the base entry does not inherit); it is restored with a comment
explaining why the overlay must restate it.

`make check` on the fork workspace passed before this image was built (54
suites green there). On the layer tree this turn: the deploy suite is 171
passing, the touched Python files are ruff-strict and format clean, and the
Go `mcp-sidecar-check` leg passes again after restoring the user-local
toolchain (`/tmp/sa-build/bin/go`, go1.27.4 verified against the official
checksum API, plus the Makefile-pinned `staticcheck@2026.2.2`; both had been
wiped from `/tmp`). The full parent `make check` still fails on five
ceiling gates (strict-ruff ANN/B008/BLE001/C901, LIT001, TQ001/TQ002,
OA001, basedpyright rule totals) that compare the whole long-lived branch
against `origin/main`; those overruns come from the branch's earlier
voice/diarization/audio/openrouter_compat commits, are identical with this
turn's diff stashed, and are recorded as pre-existing branch debt, same as
the previous rollout noted in
`docs/operations/performance/spend-view-repair-plan.md`. This turn's own
diff adds zero new violations to any of those rules.

## Prod deployment

The same design runs in prod as `switchyard-prod`, registered once as
`adeo/auto` on the prod gateway, reachable through
`https://litellm.ecouncil.ae` (the public hostname never reaches dev). The
manifests live in `deploy/prod/switchyard/` with prod names, the prod gateway
`litellm-proxy` in the TOML base URLs, a NetworkPolicy admitting only prod
gateway pods, and the same dev-validated image pinned by digest.

| Item | Value |
| --- | --- |
| Image | `.../mlops-serving/switchyard:v0.4.0-0935ffc@sha256:5e2a5114...` (same digest as dev, promoted without rebuild) |
| Gateway image | `.../litellm-src:jya0-v1.108.21-prod@sha256:8a37234d...` (rebuilt from the same branch so `openai_like` chat dispatch exists; the previously pinned prod build predates it and could not route `openai_like/*` completions) |
| Service | `switchyard-prod` (ClusterIP, port 8800) |
| Classifier credential | virtual key `switchyard-prod-systemone-v2` in Secret `switchyard-prod-systemone-key`, env `SWITCHYARD_PROD_SYSTEMONE_KEY`, scoped to `Cloudflare/clef-flash` with a 1.0 monthly budget |
| Registration | one zero-priced `adeo/auto` row at `switchyard-prod.adeo-litellm.svc.cluster.local:8800/v1`, `openai_like` deployment |
| Hook | `litellm_hooks.switchyard_forward_auth.switchyard_forward_auth` registered in `deploy/overlays/prod/gateway/config.yaml` (dev carried it first; prod followed after dev validation) |

The gateway image row records the 2026-12-02 prod rollout and is kept as a dated observation. The current prod gateway image is pinned in `deploy/overlays/prod/gateway/deployment.yaml` (`jya0-v1.108.34-prod`; live prod runs that digest after the 2026-12-29 SO_REUSEPORT rollout)

Prod lifecycle targets mirror dev:

```bash
make switchyard-prod-config           # real-binary --dry-run of the prod TOML
make switchyard-prod-secret           # create/update the classifier key Secret (stdin)
make switchyard-prod-deploy           # apply manifests + restart + wait
make switchyard-prod-model-register    # (re)create the gateway model row (--prod reads the prod master-key Secret)
make switchyard-prod-rollback SWITCHYARD_PROD_ROLLBACK_TAG=<tag>
make switchyard-prod-uninstall
make switchyard-prod-model-unregister
```

Two credentials traps hit during the rollout and are recorded so they are
not repeated. `/key/generate` returns the usable `sk-` value under `key` and
the token hash under `token`; writing `token` anywhere a bearer is expected
yields 401 `expected to start with 'sk-'`, and the router logs a judge
`upstream_non_5xx` fail-open. And because gateway pods snapshot env at
creation, a rotated classifier Secret requires `kubectl rollout restart` of
`switchyard-prod` to take effect.

### Prod verification (2026-12-02)

All through the public hostname with temporary `llm_api` virtual keys,
joined by `x-litellm-session-id` in `/spend/logs`:

| # | Case | Result |
| --- | --- | --- |
| 1 | Ordinary turn | 200; parent `openai_like/adeo/auto` spend 0.0, child `hosted_vllm/deepseek-ai/DeepSeek-V4.1-Flash` spend 0.00011923 (142 tok) |
| 2 | Coding/diagnosis escalation | 200; judge live (no fail-open); child `hosted_vllm/zai-org/GLM-5.3` spend 0.06491 (14797 tok); no third-tier call |
| 3 | Reasoning escalation | 200; child `hosted_vllm/moonshotai/Kimi-K3.1-Pro` spend 0.069775 (5710 tok); exactly two rows, no review/synthesis row |
| 4 | No bearer | 401 `auth_error` |
| 5 | Key scoped to `adeo/auto` only | 403 `permission_error` naming the child model; routing log shows capable then efficient both rejected |
| 6 | Repeated tool failures | 200; GLM via the hard-signal override, one routing row, no judge consult |
| 7 | Verdict tokens | `APPROVE`/`NEEDS_DEEPER_REASONING`/`VERDICT:` absent from all saved bodies |

The usage-guide sweep (`scripts/probes/verify_usage_guide_models.sh`, now
including the two `adeo/auto` checks) passes 30+2 on prod. The two failures
are `Qwen/Qwen3.5-122B-A10B-GPTQ-Int4` and `moonshotai/Kimi-K3`, names that do
not exist in this prod's `/v1/models` at all (they 400 with the master key
too); they are stale guide entries predating this rollout, not a regression.

### Prod capability turn (2026-12-03)

The capability image (`v0.4.0-73497fa@sha256:5686fa60...`, the same digest
dev validated) rolled out with the `supports_images` TOML and a
`--replace` re-registration (model_id `71f3bd49-91a3-4f19-8890-68843748a7c4`),
whose dry run then reports the row as already wanted. Normalized
`/model_group/info` on `https://litellm.ecouncil.ae` matches dev exactly:
`max_input_tokens` 460224, `max_output_tokens` 64000, `supports_vision` true,
`supports_function_calling` true, `supports_reasoning` true,
`supported_reasoning_efforts` `[low, medium, high]`, 33
`supported_openai_params` including `reasoning_effort` (as stamped that
day; superseded by the 32-param intersection stamp in the hardening turn
below), parent prices 0.0.

Live checks with fresh, uncached bodies (the gateway serves repeated
identical bodies from cache without reaching the router, so validation runs
must vary prompt text or session ids) through temporary `llm_api` keys:

| Case | Result |
| --- | --- |
| Text-only turn | 200; DeepSeek (efficient), judge verdict `efficient` |
| Image in current turn | 200; DeepSeek, answered "Red"; no judge consult (the modality gate decides before it) |
| Image only in history | 200; DeepSeek |
| Image inside a tool result | 200; DeepSeek, answered "Red" |
| Image + `reasoning_effort: high` | 200; DeepSeek with 800 reasoning tokens on the child call |
| Text debugging prompt + `reasoning_effort: low` | 200; GLM (capable), judge verdict `capable`, reasoning tokens on the child |
| Text reasoning prompt + `reasoning_effort: high` | 200; Kimi (reasoner), judge verdict `reasoner` |
| GLM image spend | none: every image turn's routing row and child spend row name DeepSeek; no GLM row exists for an image-carrying turn |
| Parent billing | every `prod-cap-*` parent row 0.0; only leaf rows carry cost |

Two incidents from this rollout window, recorded so they are not repeated:

The judge credential in Secret `switchyard-prod-systemone-key` had gone
stale (its virtual key was gone from the DB, so every consult 401'd and the
cascade fail-opened to the efficient tier, silently, from before the
capability rollout until the fix). The routing log tells this apart from
healthy routing: consult rows with `source: fail_open, reason_code:
upstream_non_5xx` and pod logs' `judge verdict unavailable`. The fix was to
delete the orphaned alias row, mint a fresh key scoped to
`Cloudflare/clef-flash` under the same alias
(`switchyard-prod-systemone-v2`), patch the Secret, and restart
`switchyard-prod`. A future tool deleting "all proof keys" must query by
alias first: `key/list?key_alias=...&return_all_keys=true` (service keys
like this one do not surface without `return_all_keys`).

And validation runs that reuse identical request bodies can be answered by
the gateway cache without reaching the router, so a routing log that lacks a
request is not proof of misrouting; the fresh-body rerun is the evidence
that counts.

One reproducible gateway quirk, not introduced by this change but visible
through it: a gateway pod that has been serving for hours can flip the
normalized `/model_group/info` for `adeo/auto` from the stamped param list
(today 32, with `reasoning_effort`) to a provider-computed list one param
shorter, while `max_input_tokens`, `supports_vision`,
`supported_reasoning_efforts`, and prices stay correct; the dropped key is
`reasoning_effort` itself. Two prod replicas were observed disagreeing this
way until a `rollout restart`, after which all replicas serve the stamp
consistently; dev showed the same flip hours after boot. The registration
row is not wrong, `reasoning_effort` still routes and bills, and a gateway
restart restores the full stamp, so the operational rule is: after any
`adeo/auto` re-registration, `kubectl rollout restart` the gateway
deployment so every replica serves the stamped metadata from a clean boot.

### Failure-path hardening and honest parameter stamping (2026-12-03)

The first capability rollout kept image turns off GLM on the selection
paths but left the recovery paths open: `fall_through` built every
outcome's fallback list from the full `Category::Any` chain, and the host
walked every listed candidate on a retryable failure, so a 503 on the
DeepSeek tier would have retried an image-carrying request on GLM. The
registration stamp also advertised a union of the leaves'
`supported_openai_params` rather than what every fallback leaf and the
facade itself can honor. Fork commit `0935ffcf53` (image
`v0.4.0-0935ffc@sha256:5e2a51148a5b3f6793868105b0cf36e35fe58e54a06054fb8068a936a905de46`)
deploys the routing fix and narrows the stamped parameters. The remaining
semantic limitations of the parameter list are described below.

The modality fix follows the architecture instead of adding a parallel
loop: `RuntimeModels` (already `Arc`-shared between every algorithm's
driver and the host) now carries each target's `supports_images`
declaration via `with_image_targets`, plumbed from the TOML through the
runner's `build_with_target_capabilities`. Three layers enforce the same
set. The cascade's fallback construction calls the new
`Driver::eligible_models_for`, so the ordered candidate list never
contains a target the request's modality excludes. The host's `run()`
filters `outcome.selected_model_ids` through
`RuntimeModels::filter_request_targets` before the completion walk, so an
excluded target in the selected completion candidate list is not served,
buffered or streamed. Algorithm-owned routing-time model calls have a
separate `serve()` path without this candidate filter. The configured
three-leaf cascade does not issue its completion answers through that path:
the modality gate selects an eligible tier and the clef judge uses the
separate decision client. This change therefore proves protection for the
selected completion path, not a universal guard for every algorithm-owned
routing-time call. Text turns keep the full candidate list everywhere.

Mutation evidence, from the reviewer's requested check (reinstate the
unconditional `Category::Any` append, then remove the host filter, then
restore both): the source-side mutation fails
`fallback_candidates_on_an_image_turn_exclude_the_text_only_tier`, and
the host-side mutation fails all four new host tests
(`a_failed_vision_candidate_never_falls_back_to_the_text_only_target`,
`transport_failures_on_a_vision_candidate_still_skip_the_text_only_target`,
`a_failed_stream_establishment_on_a_vision_request_skips_the_text_only_target`,
`an_image_request_with_no_remaining_eligible_target_fails_without_any_call`),
while the text-regression test keeps passing because it does not depend on
the filter. Restored, all 19 suites across the three crates are green
(509 libsy, 109 llm-client, 120 runner, plus integration binaries), with
`cargo clippy --all-targets` clean on the touched crates.

New tests cover the reviewer's six cases: a 503/context-window failure on
the first vision leaf skips the text-only leaf (buffered and streaming,
through the real `run()` loop including a wiremock-backed transport 503),
text requests keep the full original fallback chain, and a reasoner-only
vision chain offers only reasoner candidates. The host filter keeps an
ineligible target out of the selected completion candidates even if the
algorithm offered one.

The parameter stamp changed from the union of leaf lists to their
intersection, minus what the facade itself cannot accept: live probes on
dev showed the `openai_like` gate rejects a caller's `thinking` outright
(`UnsupportedParamsError: openai_like does not support parameters:
['thinking']`) before the router ever sees it, while `web_search_options`
and `modalities` pass the gate and reach the leaf verbatim through
same-format request preservation. So `thinking` is no longer advertised
on the parent row even though every leaf integration lists it;
`reasoning_effort` stays, forwarded unchanged on every leaf (re-verified
live on both environments after the redeploy). `allowed_openai_params`
stays `["reasoning_effort"]`, which remains exactly the one value the
openai_like gate needs beyond its built-in list. The 32-field registry is
therefore not a guarantee that every leaf honors each option.
`modalities=["text"]` and a `web_search_options` probe prove request
pass-through on those calls, not native modality or live web-search support;
parent `supports_web_search` remains false. Target-dependent `audio`,
`modalities`, web search, legacy `functions`, `logit_bias` and `logprobs`
need per-leaf behavioral validation before they can be advertised as
supported features. They remain in the transport list pending that audit.
`reasoning_effort_levels` also controls the effort picker, not pre-routing
validation of an arbitrary caller-supplied effort value.

Both gateways were re-registered with `--replace` (dev model_id
`8e5f4e2e-cdc7-44a7-96a1-4c009be208c4`, prod model_id
`a2296325-078e-498a-ad60-bc1c1064e895`) and both gateway deployments
restarted per the quirk rule; all replicas then serve the 32-param stamp
consistently.

Dev failure-path proofs, all on the promoted digest with a scoped
temporary key (deleted afterward), joined by router logs rather than
spend rows alone:

| Case | Live evidence |
| --- | --- |
| Image request, efficient tier dead (target pointed at a dead client), capable ineligible | 200 served by `moonshotai/Kimi-K3.1-Pro`; router log `model call failed; trying next candidate from=efficient to=reasoner reason="unavailable"`; no capable candidate in the walk; usage carries `image_tokens: 1` |
| Same, streamed | 200 SSE stream served by Kimi; same `from=efficient to=reasoner` log line, `streaming=true` |
| Image request, no tier accepts images (both vision leaves flipped to `supports_images = false` in the dev ConfigMap) | 500 `"request carries image input but no tier accepts it"`, `selected_model=""`, `handling_duration_ms=0.31`, zero model calls |
| Text turn on the capable tier | 200 served by `zai-org/GLM-5.3` (unchanged eligibility for text) |
| Text recovery reaches the text-only tier | unit-proven (`a_text_request_keeps_every_original_candidate_under_image_constraints`); live GLM rows exist for text turns only |
| Effort matrix after redeploy | low/medium/high all 200 on the efficient tier, forwarded to the leaf |

Both fault injections were ConfigMap patches reverted immediately
afterward; `diff` of the live ConfigMap against the committed TOML
confirms byte-identical restoration, and the dev pod still runs the
pinned digest. Prod revalidated on the same digest: image turn 200 via
DeepSeek with zero GLM attempts in the router log, efforts 3/3 accepted,
and all replicas serving the identical 32-param stamp.

Code-smell and mutation status for this turn, per the reviewer's
L1-L4 request: L1 (naming/readability), L2 (structure, no parallel
loop, no dead config), L3 (the actual candidate construction and
host filter logic), and L4 (test quality) were each reviewed on the
final diff, with the mutation checks above as the kill-rate evidence
(every guardsite mutation fails at least one new test). Mutation
testing beyond these targeted mutations (a full mutagen run over the
whole fork) was not run and is not claimed. The full parent `make
check` still fails on the same five pre-existing branch-wide debt
ceilings recorded above; nothing in this turn's diff adds to them, and
the touched fork crates pass clippy with zero new warnings.

### Prod rollback

The pre-roll state had no `switchyard-prod` objects at all, so rollback is
deletion plus row removal:

```bash
make switchyard-prod-model-unregister   # remove the zero-priced adeo/auto row
make switchyard-prod-uninstall           # Deployment, Service, ConfigMap, NetworkPolicy
kubectl -n adeo-litellm delete secret switchyard-prod-systemone-key
```

Pre-roll snapshots of the touched prod objects are under
`/tmp/prod-rollback-20261202-auto-cascade/` on the deploy host (gateway
Deployment, shared hooks and config ConfigMaps, controller Deployment, with
SHA256SUMS). To restore the gateway image only:

```bash
git checkout <pre-roll-commit> -- oicm-litellm-layer/deploy/overlays/prod/gateway/deployment.yaml
make litellm-src-deploy-prod
```

To restore the pre-roll hook ConfigMap:

```bash
kubectl -n adeo-litellm apply -f /tmp/prod-rollback-20261202-auto-cascade/litellm-hooks-configmap.yaml
kubectl -n adeo-litellm rollout restart deployment/litellm-proxy
```

Removing the callback from `deploy/overlays/prod/gateway/config.yaml`, or the
dev overlay's, fails `adeo/auto` calls closed on auth, which is the safe
direction; the shared hook file itself is inert without registration.

## Semantic progress, judge citations, and shadow execution

The cascade projects tool steps into bounded semantic actions and read coverage.
Parallel calls in one assistant round count once, edits track whether the file was
read earlier, uncovered edits are reported separately, and repeated unchanged
reads across rounds become a no-progress loop. Raw paths stay internal and are
not exposed in signals or events. A shrinking failing set still requires no new
failures to count as recovery, and reads never count as progress.

Decision answers can carry optional bounded citations naming a message index,
content block, or tool-call evidence ID plus an optional reason code. The judge
validates every citation against the supplied context, records citations in its
evidence and cached verdicts, and treats malformed or unknown citations as
invalid decisions that fail open. Answers without citations remain valid.

Shadow policy mode records the proposed alternate tier without serving it. When
a bounded `[routes.<name>.policy.shadow]` table is present, a sampled copy of
the finalized request is dispatched in the background to the proposed tier
after the primary response is returned. Sampling, concurrency, queue depth,
timeout, response size, retries, and optional body capture are bounded, the
shadow backend uses only its own credentials and allowlisted non-credential
headers, redirects are rejected, and shadow failures never change the primary
response or latency. An enabled observation sink emits a `shadow_outcome` event
joining the primary `decision_id` to the shadow model, timing, usage, status,
digest, and optional bounded excerpt.

## Session evidence

With `--routing-log-file /tmp/routing.jsonl` set, `GET
/v1/routing/session-stats?session_id=...` aggregates per session and splits
`answer_cost` from `routing_cost`. The routing log also records a per-decision
outcome object with the judge evidence, for example a clef verdict of
`efficient`, `capable`, or `reasoner` naming the selected tier, and a
`fail_open` outcome with `reason_code: upstream_non_5xx` when the judge is
unavailable, after which the turn falls open to the default tier. It contains
only routing/accounting fields; no header or credential material.

## Rollback

The exact pre-cascade baseline is the state described by the Phase 2 sections
of this page at commit `8edcfb60264`. To restore it:

```bash
git checkout 8edcfb60264 -- oicm-litellm-layer/deploy/dev/switchyard/
git -C vendor/switchyard checkout 9fb9b1578763cdf0ef360a39e162ecc17f45e6d8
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
`make switchyard-dev-rollback SWITCHYARD_DEV_ROLLBACK_TAG=v0.4.0-9fb9b15`
(the validated Phase 2 image; its digested pin appears in the historical
sections below). The pre-fix `v0.4.0-f4d3362` build carries the consult
fail-open bug and must not be used as a rollback target.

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
- The judge's instructions and the efficient/capable wording are starting
  values, not calibrated ones. Live Phase 1 checks showed a trivial typo fix
  scored `capable` at 0.043 (efficient, correct) and a detailed-debugging
  request at 0.9529 (capable, correct) under the old binary cutoff; no
  benchmark fixes the three-way boundary; tune from evidence.
- Judge spend is recorded under the `switchyard-dev-systemone` service
  identity only. Reattributing classifier cost per tenant needs a separate
  measured mechanism; v0.4.0 does not provide one.
- The dev namespace has two deployments registered under the same
  `deepseek-ai/DeepSeek-V4.1-Flash` model name (both hosted_vllm, both priced
  identically). LiteLLM load-balances between them, so the routing log's
  `model` field names the model, not the exact deployment; spend rows do not
  distinguish which of the two served a given call.

## Historical Phase 2 experiment: the Kimi review canary (retired)

**This section is historical evidence, not the current behavior.** Between
2026-12-01 and 2026-12-02 dev ran a second public name,
`adeo/auto-kimi-review` (`stage_review`), whose Kimi reviewed a finished
DeepSeek answer and could replace it once per session. That post-answer review
shape was rejected by the user: in today's route Kimi is a direct answer
destination selected per turn, and the `adeo/auto-kimi-review` route, gateway
row, and hook allowlist entry no longer exist. The material below records what
was measured while the canary was live, including the fork fix it forced; the
[Phase 2 design doc](switchyard-phase2-kimi-review-design.md) is retained the
same way.

The rollout surfaced one router bug, fixed on the fork before the validation
completed: the `stage_review` consult used plain `call_model`, so
a reviewer transport error aborted the whole request instead of failing open
(the client received the reviewer's 4xx/5xx and the refund/failure-cap logic
never ran). The unit suite had missed it because its harness force-enables
`recover_errors` on every call. Fork commit `9fb9b15787` consults through
`call_model_with_error_recovery(.., true)` — the same call the advisor gate
makes — with two host-contract regression tests that fail if the fix is
reverted. That fix is carried forward by the cascade's pin; the pinned image
`f4d3362` is **not** a validated one and is not a rollback target.

The Phase 2 validated image was
`switchyard:v0.4.0-9fb9b15@sha256:c727ecab6bef012689caac78720a9efc84dac6610ce55056b1ef154de40d42f2`
(source commit `9fb9b15787` on the
[AITDEV00/Switchyard](https://github.com/AITDEV00/Switchyard) `adeo-stage-review`
branch). The podman `--dry-run` of that era printed
`server OK: adeo/auto, adeo/auto-kimi-review`.

### Phase 2 validation table (2026-12-02, dev, canary retired)

Every row below ran live while the canary was deployed, against the
port-forwarded gateway (14001) and router (18800) with `key_type=llm_api`
virtual keys minted for the proof and deleted afterward. Admin registration
used the master key; all scenario traffic used the scoped key `swy-p2-scoped`
(entitled to the canary, DeepSeek, GLM, and Kimi). Session ids below are the
live `x-litellm-session-id` values, so each row can be re-joined in
`/spend/logs?session_id=...`, the router's `/tmp/routing.jsonl`, and
`kubectl logs deployment/switchyard-dev`.

| # | Requirement | Live evidence | Result |
| --- | --- | --- | --- |
| 1 | Phase 1 `adeo/auto` unchanged | Session `p2-phase1-regression-1`: 200, tier judge `efficient` conf 1.0, child row `DeepSeek-V4.1-Flash` spend `6.12e-06`, parent row spend `0.0`, same model_id `6f252416-...` as before the rollout | pass |
| 2 | Efficient terminal turn gets APPROVE; streaming stays well-formed | Buffered: session `p2-kimi-s2-approve`, router log `stage_review: APPROVE; candidate released unchanged`, selected `DeepSeek-V4.1-Flash`, one Kimi consult row (484/121 tokens) on the caller's key. Streaming: session `p2-kimi-s2-stream`, 12 SSE chunks plus a terminal [DONE] marker, single `role=assistant`, `finish_reason=stop`, reassembles to one coherent answer, same APPROVE log, no second synthesis call | pass |
| 3 | NEEDS_DEEPER_REASONING causes exactly one revision, never a loop | Session `p2-kimi-s3i-needsdepth`: router log `deeper reasoning requested; one bounded revision` once, answer served by `moonshotai/Kimi-K3.1-Pro`, exactly two Kimi rows (consult 688/1555, revision 325/335), no re-review of the revised turn | pass |
| 4 | Capable-tier turns bypass review | Session `p2-kimi-s3-revision`: judge `capable` at 0.9099, served by `zai-org/GLM-5.3`, no `stage_review:` decision line, zero Kimi spend rows for that session | pass |
| 5 | Tool-call turns bypass review, calls preserved | Session `p2-kimi-s5-toolcall`: request with one `get_weather` tool, answer `finish_reason=tool_calls` with exactly one tool call `('get_weather', '{"city": "Paris"}')`, router handled in 354ms with no consult, zero Kimi rows | pass |
| 6 | Sessionless turns bypass review | No session header: span has no `session_id`, handled in 439ms, no consult log, zero Kimi rows. Control with the same prompt plus a session header (`p2-kimi-s4-sessionless`) did consult | pass |
| 7 | Malformed verdict falls open and refunds the budget | Dev-only fault injection (reviewer system prompt replaced to answer in prose): session `p2-kimi-s8d-malformed`, `consult failed; releasing the candidate reason="parse_error"`, 200 with the DeepSeek candidate ("Paris"), budget refunded — a second turn in the same session consulted again. Restored afterward | pass |
| 8 | Reviewer refusal/unavailability follows fail_open with the failure cap | Dev-only fault injection (reviewer target pointed at a nonexistent model → upstream 403): first validated on the unfixed image, which returned the reviewer's 403 to the caller — the bug above. After the fix: session `p2-kimi-s8b-reviewerdown` returns 200 with the candidate and logs `reviewer unavailable; releasing the candidate (fail open)`; session `p2-kimi-s8c-cap` shows the cap: 6 requests, only 3 fail-open consults (MAX_FAILED_CONSULTS=3), the rest passthrough. Restored afterward | pass |
| 9 | Budget exhaustion is passthrough with zero reviewer calls; budgets are per-session | Session `p2-kimi-s9-budget`: turn 1 APPROVE consumes the single review; turn 2 has zero Kimi rows and no consult log. Session `p2-kimi-s9-independent` in the same window still got its own consult and APPROVE | pass |

Authorization checks ran beside the scenarios: a key scoped to the canary
alone (`swy-p2-canary-only`) got 403 on the child call, which was the designed
fail-closed behavior; missing and malformed caller credentials got 401 at
the gateway before the hook mattered. Reviewer and judge spend rows carried
the caller's key hash, not the master key and not the systemone service key.

Two scenarios could not be forced honestly and were recorded as such: a
reviewer *timeout* (as distinct from unavailability) and a fail-closed
configuration (`review_fail_open = false`) were not injected live, because
both require changing the committed route config for the canary beyond what a
proof key is allowed to do; both are covered by the host-contract tests added
with the fork fix.
