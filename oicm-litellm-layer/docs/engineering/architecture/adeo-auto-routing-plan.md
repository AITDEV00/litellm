# `adeo/auto` evidence-governed routing plan

> Status: **Implementation plan and code-status inventory, updated 2026-12-23**.
> This page is a plan and inventory, not the deployment record. Current running state is in [switchyard-dev-deployment.md](switchyard-dev-deployment.md); the authentication and routing contracts are in [THREE_SYSTEMS.md](THREE_SYSTEMS.md) and [DECISION_ROUTING_ACCOUNTING.md](DECISION_ROUTING_ACCOUNTING.md). Sections 1-11 are the design plan; Section 12 is the current deployed, alive, dormant, and dead code map and the prioritized next work.

## 1. Target, scope, and what is actually live

The target is a routing system for long coding-agent sessions, up to roughly 50 model rounds, that improves verified task completion and reliability while reducing time to completion. The public route stays `adeo/auto`; the current efficient, capable, and reasoner models are defaults, not architectural constants.

The system must:

- keep the deterministic fast path and call the decision model only when genuine uncertainty remains;
- make tiers, capabilities, targets, and model identities separate concepts so new tiers and specialized models are added by configuration;
- use load, latency, health, and cooldown information LiteLLM already observes, without adding a new capacity service;
- preserve caller-owned billing and credential forwarding, caller/session/agent isolation, and hard modality, context, and tool eligibility;
- record versioned, privacy-bounded capability observations now for later offline capability learning;
- keep policy as a pure function over evidence, session state, route configuration, capacity data, and judge verdict.

Out of scope for this change: online capability learning, automatic profile updates, streaming mid-generation loop guards, client-side verification redirects, new Redis/queue/KV services for routing, and a wholesale Switchyard rewrite. Recording instrumentation is in scope. The learning algorithm and profile updater are deferred behind a data contract, not a runtime framework.

**Current environment reality (verified 2026-12-23):** the branch is pushed and two environments differ. `vendor/switchyard` at `394643e443` (implementation `d508ac0d9e` plus the pinned third-party reference recipe) and the parent branch at `97d85a56665` match their remotes. Dev runs the generic route: `switchyard-dev` is on `v0.4.0-d508ac0@sha256:3c00d6b1...`, route `adeo/auto` is `stage_cascade_tiers` with four tiers (`efficient`, `capable`, `reasoner`, and judge-only `specialist`), policy `mode = "enforce"`, and stdout observation events. Prod still runs `v0.4.0-0935ffc@sha256:5e2a5114...` with the legacy three-tier `stage_cascade` and no policy block, so the generic engine is not promoted there. The dev gateway also has a live hook drift: `litellm-proxy-dev` still mounts the out-of-repo `litellm-hooks-dev` ConfigMap (866-line hook) while the repository overlay mounts shared `litellm-hooks` (804-line current hook); the live shared ConfigMap is also stale at 464 lines. Section 12 records the full deployed, alive, dormant, and dead code map and the open gaps.

### Resolved design decisions

These were open in the earlier draft and must be fixed before implementation starts:

1. **Ledger and concurrency owner.** Keep `StageRouter` untouched. `StageCascade` is backed by the generic route engine and owns a bounded process-local `SessionLedgerStore` keyed by route + route-plan fingerprint + trusted caller identity + session + agent + task epoch. This store has its own per-key locks, and evidence is snapshotted, the judge is called outside the lock, then the decision is applied with revision validation. Do not serialize a ledger into `State` flat values and do not hold one `FallThrough` session mutex across classifier or judge calls. The current single Switchyard replica is the v1 continuity boundary; on restart, state is rebuilt from request history with `continuity=unknown`, and cold-start ledgers cannot de-escalate. Shared multi-replica ledger storage is a future design, not assumed here. The 8 gateway workers affect gateway hook caches, not this Switchyard ledger.
2. **`judge_only` semantics.** The legacy reasoner tier is not a strict `judge_only` tier. Existing image and hard-fallback behavior may select it, and that behavior is preserved and tested. For a generic tier marked `judge_only`, deterministic policy, holds, and capacity clamps may not select it. If a hard requirement leaves only a `judge_only` tier eligible, the route config is rejected unless it explicitly sets `allow_hard_forced_judge_only=true`, which is recorded as a distinct `HardForced` source.
3. **Observation sink.** Do not use `/tmp/routing.jsonl`; it is an unbounded `emptyDir` file and `GET /v1/routing/session-stats` rescans it without auth. Build a bounded emitter behind a narrow sink contract. The default v1 sink is structured JSON lines on stdout, captured by cluster logging, because it requires no new egress and no new platform service. Production capability recording is blocked until cluster logging retention, access control, and redaction are verified. If they are not verified, an approved append-only/OTLP sink with NetworkPolicy and credential changes is a release prerequisite. The emitter must support swap without touching policy code.
4. **Snapshot refresh owner.** The gateway hook owns a pure provider that reads LiteLLM sources and produces a cached immutable snapshot. Each of the 8 production gateway workers refreshes in the background with single-flight, jitter, timeout, and backoff. Request handling only reads the cache and serializes a bounded header. Cold start uses router-only or unknown data; it never blocks on Prometheus or fabricates healthy values.
5. **Config evolution.** New generic route fields are a new config schema version, not an unversioned edit to the current parser, because the existing Switchyard parser is strict and old binaries cannot read new fields. The new binary parses both legacy v1 and generic v2. Because dev and prod are single-replica `Recreate`, image and config roll forward and roll back together; a config rollback to v1 requires the matching old image. Dry-run parsing with both versions is required before rollout.
6. **Simplified abstractions.** Resolve route config once into an immutable `RoutePlan` with ordered `TierPlan` entries. Do not add a `TierRegistry` layer, runtime legacy mode, or a `CapabilityProfileProvider` trait before there is a second profile implementation. Declared capability profiles are data in `TierPlan`; future learned profiles are versioned soft overlays on the same data contract, loaded separately later.
7. **Scope trimming.** Land the sharpest detectors and contracts first. Semantic action projection, read coverage, heuristic task-epoch inference, rich outcome heuristics, shadow decisions, `session_outcome`, and learning propensity fields are deferred until the required data and replay harness exist. Do not ship them as broad speculative code. Reserve schema fields only where the event contract needs them.

## 2. Separation of concerns

The current implementation mixes decisions that need separate contracts:

1. **Facts and hard eligibility:** required modalities, context fit, tools/schema/protocol support, trusted hard capability constraints.
2. **Evidence:** deterministic trajectory facts, progress, verification, failure classes, tenure-scoped outcomes.
3. **Policy and economics:** whether evidence warrants a change and whether a candidate tier is worth its expected added time under current health and load.
4. **Model quality advice:** the decision model's assessment over the eligible candidate set.
5. **Execution and observation:** commit one tier, let LiteLLM choose within it, emit attributable records.

Rules:

- Hard eligibility can veto or require a tier. Soft declared capabilities and future learned profiles only rank, prefer, or inform the judge.
- Quality pressure and economics are separate inputs. The governor combines judge advice with capacity, health, switch cost, and required floors.
- Deterministic policy handles clear extremes and safety requirements. Ambiguous or conflicting cases go to the judge.
- Thresholds, windows, weights, and confidence rules live in a versioned typed `PolicyConfig` with named semantics and a config hash. No inline magic constants in policy branches.
- The engine is route-plan driven and has no literal tier-name branches. Legacy fields are adapted at configuration boundaries.

## 3. Architecture and module placement

Keep Switchyard's existing focused algorithm modules. Do not grow `algorithms/util/tool_signals.rs` and `algorithms/util/stage.rs` further as the center of the design.

Proposed layout:

- `algorithms/stage_cascade/plan.rs`: parsed `RoutePlan` and `TierPlan`, validation, route-plan fingerprint, model-group binding, category mapping, candidate generation.
- `algorithms/stage_cascade/capability.rs`: hard constraints, soft capability declarations, request-demand matching, capability evidence, future profile overlay data types. No runtime provider trait yet.
- `algorithms/stage_cascade/eligibility.rs`: generic eligibility and modality/context/tool gate replacing the fixed three-field `TierCapabilities`; keep legacy adapter behavior explicit.
- `algorithms/stage_cascade/policy.rs`: pure governor, rank/floor policy, switch gate, hysteresis, budget, arbitration, versioned policy config.
- `algorithms/stage_cascade/capacity.rs`: generic snapshot interpretation and economics classes, moved out of `util/capacity.rs`.
- `algorithms/stage_cascade/observe.rs`: bounded decision traces and event emission.
- `algorithms/stage_cascade/ledger.rs`: bounded `SessionLedgerStore`, lock discipline, TTL, counts, key scoping.
- `algorithms/util/trajectory.rs`: pure request-to-round/step parsing, canonical tool calls, mutation detection, result normalization and digests, verification parsing.
- `algorithms/util/progress.rs`: non-attributable filters, outcome classification, failing sets, anchored repetition, progress/regression evidence.
- Extend existing `algorithms/util/request_facts.rs` rather than creating an overlapping request-facts module.
- `algorithms/llm_class/decision.rs`: generic judge receiving per-request candidate descriptors and returning raw choice, ranking, probabilities, confidence, abstention, and cited evidence. Extract cache and breaker helpers only if they are reused.
- Runner/config: add tier config parsing and desugaring in the runner config module, not in a new config crate. `AlgorithmSpec` stays in the runner algorithm module. Port and map the nine upstream commits after the fork base before layering on top, resolving conflicts with behavior-preserving tests.
- Hook/deploy: consume a generated tier-to-model-group map, with legacy fallback. Extend `sync_switchyard_dev_config.py` or equivalent so adding a tier does not require editing Python defaults, and package every new hook module into the hook ConfigMap.

`StageRouter` and its tests stay intact. `StageCascade` uses the generic engine through a legacy adapter. Because the fixes must cover `adeo/auto`, shared trajectory and verification bugs are fixed in the engine used by `StageCascade`, and legacy parity tests are updated to assert the corrected behavior rather than preserving known bugs. The deployed image must be rebuilt and pinned before any live proof, and dev/prod apply inventory and rollback must include Switchyard objects.

## 4. Dynamic route plan and capability model

### 4.1 One resolved configuration artifact

Parse configuration into an immutable `RoutePlan` and use that single artifact to drive runtime targets, candidate lists, state keys, metric labels, judge choices, capacity mapping, hook tier mapping, registration, and config validation.

A `TierPlan` contains:

- `tier_id`: route-scoped validated identifier, bounded length and character set, unique, not interpreted by the engine; reject reserved ambiguous names such as `any`, `judge`, and empty values.
- `target_id` and explicit `model_group`: `model_group` defaults to `target_id` for simple configs. Do not infer separateness when they differ; when a separate model group is declared, thread it through runner targets, hook challenge forwarding, registration, and capacity mapping.
- `category`: explicit controlled mapping. Legacy tiers map to existing efficient/capable/reasoner categories; custom tiers map to `Category::Named`. The engine compares tier IDs, ranks, and capability data, never category variants or literal names.
- `rank`: unique policy order; rank drives escalation and de-escalation preference.
- `description`: generated judge choice text.
- hard constraints: modalities, context limit, tools/schema/protocol requirements.
- soft capability declarations: extensible named abilities such as editing, debugging, testing, refactoring, reasoning, long-context navigation, and tool use, with declared proficiency/confidence.
- flags: `judge_only`, `allow_hard_forced_judge_only`, and route-level default.

`RoutePlan` validates a bounded tier count, unique IDs and ranks, available targets/model groups, a valid default, and at least one non-`judge_only` default path. It carries a fingerprint of tiers, bindings, capabilities, and policy versions. Reject mixed or conflicting legacy and generic definitions. Keep old picker, `supports_images`, choice lists, hold keys, and metric series working through the adapter.

`judge_only` is enforced as described in the resolved decisions: legacy reasoner preserves existing image/fallback behavior, while a generic `judge_only` tier is not selectable by deterministic policy or capacity clamps unless hard eligibility forces it with the explicit route flag.

### 4.2 Hard constraints and soft capabilities

Hard constraints fail closed:

- input modalities (image, audio, documents), context fit against declared limits, required tool/schema/protocol features, and trusted host-declared requirements;
- support is `supported | unsupported | unknown`; unknown does not satisfy a hard requirement for generic routes;
- legacy "unset means unconstrained" is translated only by the legacy adapter;
- an empty eligible intersection fails before any model call with a typed error naming unmet requirements;
- route-level model capabilities used by registration are derived from tier declarations; if multiple heterogeneous leaves share a model group, the declared aggregate must describe the intersection for hard features and the supported set for soft features. Do not silently aggregate images as true if one leaf cannot serve them;
- hard eligibility is checked before fallback and capacity clamps. A fallback candidate list must filter to tiers eligible for the request, including any reasoner fallback, so it cannot route an image request to a text-only tier.

Soft capabilities are named abilities with proficiency and confidence. Missing soft capability means no preference, not incapable. Soft declarations and future learned profiles cannot expand hard eligibility, bypass the switch gate, override safety/default floors, or reorder away a required capability tier.

Keep hard and soft demand separate. Structural facts come from `request_facts` and request metadata. Trajectory-derived demands (debugging, refactoring, tests, reasoning) are soft and carry provenance and confidence. Replace substring `HARD_TEXT_CUES` as a hard classifier with tokenized, word-boundary feature extraction feeding task-demand evidence only. Keyword matching is injectable and inaccurate and must not directly route.

### 4.3 Candidate set and generated question

Build decision candidates per request:

1. Start with hard-eligible, non-empty, non-`judge_only` tiers.
2. Always retain the current tier if eligible, the deterministic proposal, and any hard-required or floor tier.
3. Add adjacent ranks and capability-matched specialists when relevant.
4. Cap candidate count by config; never drop a required tier; record omitted candidates.
5. If only one meaningful eligible choice remains, skip the judge.

Generate the question, choice schema, and descriptions per request from the candidate set. Legacy explicit choice lists become validated description overrides. Any returned choice outside the candidate set or no longer eligible is invalid and enters the failure/fallback path.

### 4.4 Future capability profiles

The declared `CapabilityProfile` data type supports a future soft overlay keyed by stable model/deployment identity plus configuration signature, not tier name. Learned overlays are versioned and reviewed, carry capability taxonomy version, context bucket, effective sample count, confidence or interval, estimator version, and review status, and fail closed to declared-only when stale, unknown, or unreviewed. Do not add a provider trait or online updater now. Changing a tier target must not inherit another model's history.

## 5. Ledger, evidence, and verification

### 5.1 Units, lag, identity, and trust boundaries

Define:

- `Step`: one tool call and its result.
- `Round`: one assistant response plus all its tool results. Parallel calls in one response are one round and must not inflate repetition or read-drift counts.
- `Request`: one Switchyard HTTP request.

Results in request N+1 were produced by response N. The decision at N never uses results generated by N. Record planned tier and served tier/model separately. Attribute outcomes to the served tier/model when reported; otherwise set `served_tier_known=false` and exclude cross-tier fallback from quality streaks.

Use content-derived IDs and digests for rounds/steps, but deduplicate with request identity and idempotent prefix hash so a retried request cannot double-count when content matches. Detect request-history compaction, fork boundaries, and new task epochs. Preserve the ledger while resetting anchors, streaks, and goal state appropriately. Never attribute a parent's work to a forked child or a new task.

Trusted context comes from the gateway, not raw caller headers:

- The hook strips all inbound `x-switchyard-*`, `x-litellm-*`, and related routing headers, then re-emits only values derived from the authenticated key and gateway state.
- `CallerScope` comes from authenticated key/user/team identity, never a caller header. Include route, route-plan fingerprint, caller scope, session, agent, and task epoch in state keys.
- Forwarded session, agent, turn, and `session_final` values are length/charset/control-character validated and bounded. `session_final` is accepted only when scoped to the authenticated caller and route. Rate-limit new session/agent ID creation and cap registry/ledger cardinality.
- Existing routing log, request log, OTel, session stats, and metrics must not leak raw session/agent IDs, task text, prompts, tool output, paths, or test names. Use environment-scoped HMAC-SHA-256 references with key version, bounded schema, redaction fail-closed, and access controls. Operational endpoints (`/v1/stats`, `/metrics`, `/health`, `/v1/routing/session-stats`) need authentication or network restriction, and the raw routing log/session-stats must be disabled or bounded in production until safe.
- Credential forwarding derives from the authenticated LiteLLM credential object, checks it against the raw Authorization header in constant time, fails closed on mismatch or ambiguity, and uses an explicit header allowlist rather than forwarding arbitrary caller or deployment headers. Do not forward cookies, x-api-key, or arbitrary extra headers. Preserve caller-owned billing and child entitlement checks. The judge uses a separate service credential, budget, and kill switch, never the caller's bearer token.

### 5.2 Ledger storage and concurrency

`SessionLedgerStore` is bounded per route/session/agent and has TTL and `session_final` cleanup. It stores per-agent ledgers separately while maintaining a session-level switch cap. On missing state, rebuild from request history and mark `continuity=unknown`; cold-start ledgers do not de-escalate and do not use prior-switch shortcuts. Snapshot evidence and a state revision, call the judge outside the lock, then apply with revision validation so a slow judge cannot stall parallel subagents.

Ledger contents, all bounded by count and byte size:

- recent rounds/steps with canonical call signatures, tool family, mutation confidence/paths, result digest and normalization version, error/exit/truncation metadata, verification outcome, and verified/inferred flags;
- edit generation and latest per-command verification state, including whether edits are unverified;
- failing-set history with `Known(ids) | Empty | Unknown`, hash and count, bounded IDs, and deltas;
- revert and oscillation evidence based on `Edit` old/new string hashes and `Write` content hashes, with command fingerprint fallback that does not claim revert detection;
- recent outcome window with categories, reason codes, attribution confidence, and non-attributable noise separated;
- tenure state: current tier, previous tier, tenure round count, dwell, required floor, confirmation and recovery streaks, last durable progress, switch history, reversal counts, ratchet state;
- goal/task epoch anchor preserved across compaction;
- pending answer observation state for unverified completion.

Keep raw free text out of durable records. Store normalized digests, bounded path hashes, and structured metadata needed for routing; test redaction and size bounds.

### 5.3 Outcome taxonomy and attribution

Top-level classes stay `progress`, `no_progress`, `regression`, and `unattributable`, with reason codes, attribution class, and confidence.

- `progress`: verified green after an edit, failing set shrinks, newly passing tests, resolved failing test, restored verified state, or new distinct productive evidence.
- `no_progress`: repeated call/result without durable progress, same failing set with flat counts, repeated unverified edits, repeated reads of already-seen material, oscillation, repeated monologue, activity without new evidence.
- `regression`: failed verification after an edit, newly failing test, new hard error, regression after progress, gated loop.
- `unattributable`: provider/network/rate-limit/timeout/auth/cancel/permission/dependency outage and missing observations.

Separate non-attributable subclasses because they drive different actions. Infrastructure and tier health failures feed availability, not model quality. Capability, schema, context, and modality errors feed eligibility or capability evidence. Model-quality tool misuse, refusal, or malformed arguments are attributable with confidence. Low-confidence attribution behaves like unattributable for streaks.

Durable mutation or a successful command alone is not progress. Separate activity from evidence. Infer task mode from the user goal; Q&A and review tasks with no mutations must not escalate on no-mutation drift. Exploration is productive when it increases distinct paths, symbols, or search coverage; drift is repeated or already-seen exploration. Use per-client verification contracts, not phrase scraping. Flaky green/red/green without an edit is unstable verification, not regression. Treat edit A-B-A-B patterns as weak until confirmed by absence of durable progress or new evidence.

### 5.4 Loop and progress evidence for v1

Implement inspectable components, not one opaque score:

- anchored repeated result/call and alternating patterns grouped by round, reset by durable progress, mutation, or verification-state change;
- volatile-output normalization for timestamps, PIDs, ports, temp paths, and hashes, plus structural and line-set similarity for changing-output loops, with per-client normalization version;
- failing-set stability, Jaccard, and deltas as primary progress evidence;
- edit churn, revert, and repeated unverified edits;
- consecutive tool-error streaks and repeated assistant text;
- repeated identical green runs with no edit are weak `no_progress`, not a loop; green after an edit that reverts or reformats previous content is not meaningful progress.

Defer broader heuristics such as semantic action projection, read coverage, and heuristic task-epoch inference until replay data shows they improve precision. Keep reserved extension points but no speculative implementation.

### 5.5 Verification trust and answer observation

Verification is inferred:

- Prefer structured exit metadata, tool headers, and stream status (`is_error`, exit code, truncation metadata). Text fallback must use per-client adapter contracts. "No failure trailer" is pass only when the tool contract guarantees a completed foreground command with an intact tail; otherwise `Unknown`.
- A verification command is trustworthy when it is the final foreground command whose exit status becomes the result: no backgrounding, no pipe without reliable exit propagation, no command substitution, and no trailing status-masking command. Allow safe wrappers and chains such as `cd repo && cargo test` and fd duplication such as `2>&1` after stripping redirects. Reject `pytest; echo done`, `cmd | tail`, background `&`, probes (`--help`, `--version`, `-V`, `--collect-only`, `--exit-zero`), watch/interactive modes, and status-masking scripts.
- Unwrap common runners such as `uv run`, `python -m`, `env`, and `timeout`. Handle commands that mutate and verify (formatters, `--fix`, snapshot updates) by recording the mutation before the verification outcome.
- Detect truncation markers and short tails. Uncertain results are `Unknown`, never green.
- Track multiple verification commands independently; a green test does not mask failed lint or typecheck. Decide explicitly whether docs and non-code paths are exempt; still record edit and verification state.

`observe_answer` exists in `Algorithm`/`Classifier`, but `StageCascade` does not delegate `tracks_answers` or `observe_answer`, and `FallThrough` removes session state on `session_final` before the model call and answer observation. Phase 1 wires this through the cascade controller: delegate answer tracking, extend `AnswerSummary` with request, turn, agent, and served tier/model identity where available, defer relevant cleanup until observation, and handle stream EOF and missing completions. Record `unverified_completion` as a routing observation, not enforcement. Client-side verification redirects remain out of scope.

## 6. Governor, switch gate, judge, and arbitration

### 6.1 Tenure-scoped governor

Evaluate evidence only from the current tier's tenure. Pre-switch regressions must not trigger immediate re-escalation and pre-switch progress must not trigger premature de-escalation.

- Require a minimum attributable outcome window before any switch. Noise never extends or breaks a quality streak.
- Use an ordered severity/evidence lattice, not exact string categories. Alternating regression and no-progress still indicates deterioration.
- De-escalation requires consecutive recovery-grade evidence (verified green after edits, failing-set shrink or newly passing tests), not neutral activity or reads, and requires clean verification with no unverified edits or unresolved new failures.
- Use turn-index dwell and cooldown, with optional wall time, so sparse user turns do not expire turn-based tenure. Cold start forbids downgrade.
- Separate the monotone escalation budget from the direction-reversal budget. Allow emergency escalation for clear strong regression or safety facts with a sticky tenure floor and ratchet. Repeated oscillation pins to the higher tier until strong recovery. Enforce max-switch limits at both agent and session levels. A parent waiting on a child is not parent stalling.
- Support observe, shadow, and enforce modes per gate and policy so behavior can be recorded before enforcement.

### 6.2 Deterministic extremes

- Hard eligibility and capability floors always win and are never downgraded for latency, load, or unavailable snapshots. If a required tier is saturated, keep it or another eligible tier satisfying hard requirements, record saturation, and let LiteLLM choose deployment or fail/retry. Never silently drop below the floor.
- Deterministic escalation only for strong attributable evidence with a healthy candidate whose expected switch cost is clearly acceptable under policy.
- Deterministic stay for progressing, no-signal, weak, suppressed, or unknown-capacity cases.
- Deterministic de-escalation only for confirmed recovery with a healthy lower tier and clearly acceptable cost.
- A saturated or unhealthy candidate never gets optional deterministic escalation. Strong quality pressure plus saturation is a judge case: stay, move, or choose an alternative eligible tier.
- Compaction or context overflow is context-capability pressure, not an automatic quality override unless declared context requirements require a tier. Critical errors and repeated failures are quality evidence routed through the gate, not capacity or health bypasses.
- Add an escalation admission budget per tier to avoid herd effects when many sessions see the same headroom. Record denials. Unknown capacity uses a conservative budget.

### 6.3 Judge as quality and capability advisor

The generic judge advises over the per-request candidate set and returns preferred tier or ranking, probability distribution, confidence/margin, explicit `abstain` or `insufficient_evidence`, and cited evidence fields.

Protocol and validation:

- The current judge config requires a default capable choice, uses a static question, ignores probability calibration, and has no abstention or citations. Extend the protocol with an explicit abstention result or reserved abstain choice accepted by the validator, and make question, choices, and descriptions per request.
- Validate known choice IDs, finite values, range and sum checks, consistency between choice, ranking, and probabilities. Missing, refused, out-of-candidate, or malformed answers are invalid.
- Do not hardcode a `0.6` cutoff. Use policy-calibrated confidence and margin bands; until calibrated, require stronger agreement and margin before switching, and stricter conditions for de-escalation.
- The judge does not apply capacity clamps and does not know `Category::Efficient` or `Capable`. The governor combines advice with economics, switch gate, capacity, and required floors. If a narrow conflict band includes economics, pass only a compact switch-cost summary. Do not ask the judge to reason over raw noisy histograms or choose tiers from them by default.
- Treat transcript, tool output, and cited evidence as untrusted data. Omit system prompts and private reasoning. Keep only goal anchor, bounded labeled transcript/tool summary, structured evidence components and reason codes, tenure and gate state, deterministic draft, prior verdicts and whether followed. Validate citations against supplied evidence.

Call discipline:

- Call only when evidence is genuinely new since the last verdict or state change. Skip calls for clear deterministic proposals, suppressed switches, plain progress or no-signal, and unchanged evidence.
- Single-flight per session/agent with a per-session call budget and cadence. Parallel subagents coalesce and do not multiply judge calls.
- Never hold the ledger or session lock during a judge call.
- Use a separate judge credential, budget, data boundary, and kill switch. Do not send caller credentials, prompts, or raw tool output. Judge latency, tokens, and cost are recorded separately from answer model cost.

Cache and breaker:

- Cache key includes route-plan and policy fingerprint, candidate set, evidence and context fingerprint including task epoch, tenure/gate state, judge identity and config, and extractor/normalization versions. Validate cached choices against current eligibility.
- Cache lookup happens before breaker checks. Use a per-judge consecutive failure threshold, short cooldown, and half-open probe. Never cache timeout, fail-open, or unavailable results.
- Bound the cache with LRU and size limits. Decide and test whether it is process-local or content-addressed shared; v1 is process-local to the single Switchyard process. Canonical serialization must be collision-resistant; do not build a weak format string. Do not let one cached verdict cross tenant/route boundaries unless the key includes route and candidate context and the cache is content-only.
- Fail-open order: deterministic proposal within safety and gate, then current healthy eligible tier, then required capability tier. Never blindly efficient. Invalid or low-confidence verdicts suppress change and keep the current healthy or required tier.
- Record raw verdict, probabilities, confidence, validation status, judge latency/tokens/cost, and whether the result came from cache, judge, or fallback.

### 6.4 Arbitration order

1. Hard eligibility and declared requirements or safety floors.
2. Required capability floor and any hard-forced tier.
3. Deterministic evidence and switch gate proposal, including tenure, budgets, hysteresis, and ratchet.
4. Judge advice when deterministic policy is uncertain and the call is admissible.
5. Economics and capacity admission, without lowering a required floor.
6. Fail-open to the current healthy or required tier if the judge fails or is invalid.

Every step records its source, inputs, rejections, and reason codes. There is exactly one final selected tier and a separate execution fallback plan that also respects hard eligibility.

## 7. LiteLLM latency and load snapshot

### 7.1 Metric contract

Do not treat a fixed "last-minute p50/p90" as a stable tier property. Scrape cadence, low sample counts, variable output length, censored slow requests, retries, rate limits, session affinity, mixed deployments, rolling restarts, and multiple gateway workers make it noisy and confounded.

Use the existing LiteLLM surfaces correctly:

- `litellm_llm_api_latency_metric` for provider API total latency.
- `litellm_llm_api_time_to_first_token_metric` for streaming TTFT only; never label non-streaming requests as TTFT samples. The TTFT histogram has no `api_base` and has high-cardinality caller labels, so query and aggregate deliberately.
- Keep gateway/proxy overhead separate from provider latency. Do not use `deployment_latency_per_output_token` as decode throughput; it mixes TTFT and total latency with output token counts.
- Exclude failed and timed-out requests from latency percentiles. Track failure, timeout, rate-limit, and cooldown rates separately as health. Censored in-progress requests must be visible through in-flight, peak, and failure or timeout metrics, not dropped from consideration.
- Aggregate histograms by merging bucket counts and deployment breakdowns (`sum by (le)` or equivalent), not averaging averages. Expose bucket bounds, sample counts, freshness, and confidence or uncertainty.
- Use a short reactive horizon for current congestion and a longer baseline horizon for intrinsic tier speed. The exact windows are policy config and must cover enough 30-second scrape intervals, not a hardcoded minute. Report both with sample counts and freshness.
- Record prompt and output length, streaming flag, and optionally bounded input/output length labels where LiteLLM supports them. Latency comparison should account for traffic mix; future calibration can model length-conditioned latency.
- Normalize concurrency only when a real configured limit exists. Remove the fabricated default of 8. Otherwise expose raw in-flight sum, peak, worst deployment, request rate, throughput, and trend. Do not read legacy least-busy or latency cache keys that are not populated under `usage-based-routing-v2`. Per-minute TPM/RPM keys may be a coarse supplementary load signal only when real limits exist.
- Include per-deployment health, load, latency, and dispersion, because session affinity can pin a session to one slow deployment while the tier aggregate looks healthy. Record whether affinity could pin to a bad deployment.
- The in-progress gauge is per worker; multiple workers and replicas disagree. Use stable classifications, hysteresis, and uncertainty rather than reacting to small transient differences. Unknown latency is not optimistic.

### 7.2 Snapshot envelope and delivery

Build a versioned snapshot adapter in the gateway hook driven by generated tier-to-model-group mapping.

Envelope fields:

- `schema_version`, captured time, expiry, age, source (`prometheus+router`, `router_only`, `none`), degraded reason, truncation flags, active tier map.
- Per tier: health status (active, healthy, cooling, earliest cooldown), failure/timeout/rate-limit rates, in-flight sum and peak, worst deployment, concurrency limit nullable, utilization nullable, request and token rates, load class and trend, short and baseline provider latency and streaming TTFT summaries, sample counts, windows, coverage, per-deployment view and worst summary, and confidence (`high | medium | low | insufficient`). Null means unknown.

Source priority is Prometheus for existing metrics, router memory or Redis cooldown and health, usage-v2 coarse limits where real, and router-only degraded fallback. Never fabricate latency, queue, or KV signals LiteLLM does not expose.

Refresh in the background per gateway worker with jitter, single-flight, timeout, and backoff, using stale-while-revalidate. The request path reads an in-process immutable snapshot and serializes a compact bounded header. Cold start uses router-only or unknown, not a blocking Prometheus call. Handle max age expiry, schema and parse errors per tier, clock skew, size cap, and dropping detail while preserving essential health and load. Destructive coercion and finite-number checks are mandatory; malformed, stale, future-dated, or oversized data degrades to unknown. Do not let one new session amplify Redis fan-out.

### 7.3 Switch-worthiness economics

The objective is expected remaining session time to a correct completion, not per-turn speed. The economics model estimates whether avoiding failed or looping turns outweighs extra per-turn latency, tail and queue risk, and switch cost.

v1 uses categorical economics classes rather than a calibrated expected-session-time model:

- hard eligibility and capability floors are independent of economics;
- clear extremes decide deterministically: clearly healthy acceptable candidate versus clearly slow, saturated, or unknown without quality need;
- borderline cases go to the judge with a compact economics summary (expected per-turn delta class, tail/load/health class, confidence and freshness, required floor), while final admission remains the governor's responsibility;
- low confidence or sparse samples do not make a tier "clearly best" or "clearly bad"; new tiers with no history start unknown;
- include an escalation admission budget to bound herd effects and record capacity or health denials;
- keep quality verdict cache independent of volatile latency unless economics is explicitly part of the judge question, in which case include only a coarse calibrated context and record it.

## 8. Observation events, privacy, and future learning

### 8.1 Event contract and v1 sink

Do not widen one per-turn record or rely on `/tmp/routing.jsonl`. Emit joinable versioned events with a non-blocking bounded emitter, drop counters, idempotent IDs, byte caps, fixed schema, unknown-field rejection, and a kill switch.

v1 events:

- `routing_decision`: schema and producer versions, event, decision, request, and trace IDs, timestamp, route, caller scope reference, session/agent/parent/turn/task references (HMAC references, not raw text), route-plan and policy versions, config hash, policy mode (observe/shadow/enforce), selected tier and rank, target and model group, raw and clamped proposal, prior tier and tenure/switch state, gate result, candidate set with eligibility and exclusions, bounded task-demand and evidence features, judge block (called, model identity, choices, verdict, confidence, validation, latency, tokens, cost), capacity snapshot summary, execution fallback plan.
- `turn_completion`: joined by decision ID; served model, deployment, provider model, usage and cost, TTFT and latency, status and error class, cancel/retry/fallback chain, cache hit, outcome class and reason, attribution confidence, rule version, verification known/unknown/truncated, pass/fail/skip counts, failing-set hash and count and bounded delta, mutation summary, unverified completion, missingness flags. Join keys must connect the Switchyard decision, LiteLLM parent route row, child deployment row, retries and fallbacks, and actual served deployment.

`session_outcome`, `shadow_decision`, propensity, arm, and exploration fields are deferred until a harness and shadow experiment exist. `session_final` and client task headers are untrusted hints: hash or classify them, never store raw free text. Propagation of decision ID and request/turn identifiers through LiteLLM must be implemented and spoof-stripped at the hook.

Privacy controls:

- No raw prompts, responses, tool output, commands, file paths, test names, task text, or secrets in event records. Use environment-scoped HMAC-SHA-256 references with key version, access control, retention policy, and rotation. Answer observation events carry booleans/classes and hashes, not raw final replies.
- Bounded cardinality and payload size. Metrics carry only route/tier/source/outcome labels, never session IDs or capability tags.
- Redaction is fail-closed. Schema and size violations reject the event and increment a bounded mismatch counter. Emitter queue overflow is counted, never blocking the request path.
- The v1 sink is structured stdout captured by cluster logging, or an approved store with NetworkPolicy and IAM if cluster logging is not sufficient. Production learning depends on verified sink durability and access. The existing raw routing log and unauthenticated `/v1/routing/session-stats` are disabled or bounded before production.

### 8.2 Future learning seam

Implement declared capability profiles and record full decision conditioning context. Offline learning later must key profiles by stable model or deployment identity plus configuration signature, estimate capabilities by taxonomy and context bucket with sample count, confidence, estimator version, and review status, and apply them only as reviewed soft overlays. Learned profiles fail closed to declared-only if stale or unreviewed and never change hard eligibility, safety, defaults, or `judge_only`, and never bypass the switch gate.

Recording must capture route-plan and policy versions, candidate sets, selected and served models, fallback, prior state, noise flags, missingness, and cluster identities for session/agent nesting. Randomization, propensity, arms, and shadow proposals are added only when those experiments exist; do not fabricate them. Future learning must handle selection bias and confounding with matched contexts, stratified comparisons, controlled exploration or shadow, not naive win rates. Do not implement online bandits, automatic profile updates, or counterfactual estimators now.

### 8.3 Observability and operations

- Update Prometheus metrics and stats projections for the generic engine, including `stage_cascade` and modality/eligibility decisions. Document metric semantics and avoid high-cardinality labels.
- Add a prometheus scrape path and NetworkPolicy for Switchyard, or explicitly keep metrics pull-only through an approved monitor path. Update NetworkPolicy only for the chosen observation sink.
- Add alerts and runbooks for Switchyard availability, judge failure rate and latency, capacity snapshot age or source degradation, observation drop rate, config drift, and routing error rate.
- Add Switchyard objects to apply inventory, rollback, image-pin tests, and parity checks. The current single-replica `Recreate` deployment has no PDB and no ServiceMonitor; record that as an accepted v1 availability limitation rather than silently assuming HA.
- Config generation must have a single canonical source for route plan, TOML, configmaps, hook tier map, model registration, and docs, with semantic drift tests. Package every hook module into the hook ConfigMap and test production/dev parity.
- Do not claim Redis or gateway worker state is shared when it is not. Verify Switchyard worker count; gateway hook snapshot caches are per worker. The 512 MB Redis limit and worker restarts constrain any future shared snapshot cache, not the v1 process-local ledger. The 12-hour worker recycle was removed in Wave 4 (`0e1003fb36f`), and multi-worker Granian runs isolated `SO_REUSEPORT` processes since the 2026-12-29 rollout.

### 8.4 Evaluation plan

Primary unit is session/root task, clustered by session and agent, with subagents nested. Primary endpoints: verified task success, turns to completion, wall-clock time to completion distribution (not only mean), cost per successful task. Secondary: error and abandonment, rework and regressions, judge overhead, capacity denials, false and missed escalation, loop precision/recall/time-to-detection, and judge utility via ablation (never, always, ambiguity-only) and calibration against outcomes.

Baselines: current route, static efficient, static capable, judge-only/no-judge, and capacity-blind policy on identical stratification (harness, task kind, modality, context bucket, session length). Offline replay validates policy decisions, counters, and schema completeness but cannot prove counterfactual answer quality; changing tier changes future trajectory. Quality claims require paired or controlled live runs on a task set.

Shadow computes alternate decisions on live traffic without serving or extra expensive calls; shadow model execution is a separate bounded costed experiment. Live experiments randomize at session level rather than turn level so stateful hysteresis stays clean, predefine strata, stopping, and guardrails relative to baseline distributions. Roll out through dev port-forward proof with real calls, then shadow, then a small canary, then wider rollout. Rollback triggers include quality, time, or cost regression, telemetry loss, privacy or schema failure, config error, and judge budget breach. Include independent kill switches for routing and observation emission. Track join success, dropped or invalid records, missing or stale capacity share, schema compatibility, and redaction or size violations.

## 9. Implementation phases

### Phase 0: decisions, baseline, upstream, and release prerequisites

- Convert simulation and review failures into focused failing tests first.
- Confirm the resolved decisions in code comments or design tests: cascade-owned ledger and locks, `judge_only`, stdout/approved observation sink, background snapshot owner, config schema v2, `RoutePlan`, v1 evidence scope.
- Fix immediate high-risk defects in the branch before new architecture: hook header validation and spoof stripping, credential provenance, usage-v2 capacity reads, judge cache-before-breaker ordering, missing-header behavior, raw identifier leaks, unbounded routing log/session stats, and missing `stage_cascade` metric projections.
- Map and port relevant upstream Switchyard commits after the fork base, including decision refusal/probability handling, caller session headers, retained-session fixes, judge image limits, and per-profile targets. Resolve conflicts with behavior-preserving tests.
- Record release prerequisites: push the submodule commit, build and push a Switchyard image containing it, pin dev and prod manifests by digest, fix Makefile tag derivation and image-pin tests, add Switchyard to apply inventory and rollback, and verify config/hook packaging. No live proof before this.

### Phase 1: route plan, dynamic tiers, and boundary hardening

- Implement `RoutePlan`/`TierPlan` parsing with legacy v1 and generic v2 schemas, validation, route-plan fingerprint, category mapping, model-group binding, generated candidate sets, and legacy adapter.
- Generate runtime targets, hook tier mapping, registration, metrics, state labels, and judge choices from the route plan. Update `register_switchyard_dev_model.py` and `sync_switchyard_dev_config.py`; package all hook modules.
- Implement hard eligibility and soft declared capabilities, route-level capability aggregation for registration, typed unmet-requirement errors, and fallback filtering.
- Enforce trusted `CallerScope`, header stripping and re-emission, credential provenance and allowlist, durable identifier hashing and redaction, operational endpoint auth, and bounded registry and ledger cardinality.
- Keep `StageRouter` and its tests intact. Prove existing `adeo/auto` behavior and a four-plus-tier/specialized-capability config need no engine code change. Add parity tests for corrected behavior.

### Phase 2: LiteLLM snapshot and economics

- Implement the versioned snapshot provider, metric queries, multiple horizons, bucket merging, sample counts, confidence, per-deployment dispersion, usage-v2-correct limit reads, and no fabricated concurrency defaults.
- Implement per-worker background refresh with single-flight, jitter, timeout, backoff, stale-while-revalidate, size caps, finite checks, schema versioning, spoof protection, and unknown fallback.
- Add anticipated-scenario tests: sparse or new tier, one slow deployment, session affinity, Prometheus outage, rolling deploy, burst traffic, malformed/stale/future/oversized snapshot, missing header, and 8-worker disagreement.
- Implement categorical economics classes and escalation admission budget.

### Phase 3: ledger, evidence, and observation v1

- Implement round/step/request parsing, content-addressed dedup with request identity, one-request attribution lag, bounded per-route/caller/session/agent ledger, TTL, compaction/fork/task-epoch handling, snapshot-call-apply concurrency, and cold-start continuity.
- Implement outcome taxonomy, reason codes, attribution confidence, progress versus activity, task-mode handling, failing-set `Known/Empty/Unknown`, volatile normalization and structural digests, anchored repetition, edit generation and revert/oscillation evidence, and bug fixes for long-result fingerprints, repeated green runs, Bash/apply_patch mutations, and `2>&1`.
- Implement per-command verification trust, per-client exit and truncation adapters, multiple verification commands, mixed mutate-verify commands, and `observe_answer` wiring with deferred cleanup and stream EOF handling. Defer broader semantic and read-coverage heuristics.
- Implement minimal `routing_decision` and `turn_completion` events with schema, bounds, HMAC refs, join ID propagation, non-blocking emitter, drop counters, kill switch, stdout default sink, and privacy tests. Do not use `/tmp/routing.jsonl`.

### Phase 4: governor, switch gate, and judge

- Implement pure versioned-policy governor with ordered tiers, tenure-scoped evidence, severity lattice, asymmetric hysteresis, turn-based dwell, monotone and reversal budgets, ratchet, per-agent and session limits, observe/shadow/enforce modes, required floor precedence, and escalation admission budget.
- First ship deterministic governor and switch gate in observe mode. Validate decisions and counters against simulated 50-turn sessions before enabling enforcement.
- Implement generic judge protocol and per-request candidate descriptors, abstention and citations, probability and choice validation, calibrated confidence bands, separations from capacity and category, new-evidence gating, single-flight, call budgets, cache and breaker ordering, per-judge isolation, credential and data boundaries, and fail-open matrix.
- Integrate judge advice through the governor and economics, then add arbitration tests covering every precedence combination, saturation with quality pressure, unknown capacity, parallel subagents, judge timeout, invalid verdict, and oscillation.

### Phase 5: validation, shadow, and rollout

- Convert all simulation, security, privacy, capacity, and concurrency scenarios into integration tests.
- Run Rust, Python hook/layer, config sync, schema, image-pin, and dry-run gates explicitly; root pre-commit does not cover `oicm-litellm-layer/tests` or `vendor/switchyard`.
- Dev live proof over `kubectl port-forward` with real model calls: stable inferred session, no-signal fast path, loop and verification fixes, dynamic tier config, snapshot evidence, saturation and quality conflict through governor and judge, observation join, caller billing, privacy checks.
- Verify the image actually running in dev contains the target commit before proving behavior. Then shadow, small canary, wider rollout with guardrails and rollback. Do not promote without the agreed quality, time, cost, and telemetry criteria.

## 10. Acceptance criteria

- Adding tiers and capabilities by configuration works through runner targets, eligibility, state, capacity map, decision choices, metrics, hook mapping, and registration without enum or literal-name changes; legacy route still works.
- Hard modality, context, tool, and capability constraints fail closed and are never silently downgraded; soft and learned profiles never override hard constraints; fallback candidates are hard-eligible.
- `judge_only` semantics and the legacy reasoner exception are explicit and tested; a route with only a hard-forced judge-only candidate is rejected unless explicitly allowed.
- All simulation failures are regression-tested: no truncated-result collision, no repeated-green false loop, Bash/apply_patch mutation invalidation, `2>&1` and safe chains handled, per-command and stale-green and masked and truncated and unknown verification semantics, attribution lag and fallback, compaction/fork/task epoch, answer observation and stream EOF.
- Snapshot surfaces real LiteLLM health, load, and latency with uncertainty, freshness, coverage, and per-deployment dispersion; separates provider latency, streaming TTFT, and failures; handles session affinity and unknown data without optimistic defaults; no fabricated limits and no wrong usage-v2 keys.
- Deterministic clear cases avoid the judge; ambiguous or cost-conflict cases send bounded structured context to the judge; low confidence and near-ties abstain; judge never decides hard eligibility or bypasses safety floors; fail-open never routes to an ineligible or blindly efficient tier.
- Switch gate prevents oscillation, handles sparse and idle sessions, handles alternating non-progress, requires verified recovery for de-escalation, and records observe, shadow, and enforce decisions.
- Security and privacy invariants hold: spoofed caller routing headers and forged session/agent/route headers cannot poison or evict state; forwarded credentials are authenticated and allowlisted; raw identifiers, task text, prompts, and tool output do not leak through logs, metrics, traces, stats, or events; operational endpoints are protected; capacity data is bounded, validated, and spoof-resistant; judge cache and breaker are isolated and bounded; ledger and registry state have TTL, cardinality caps, and rate limits.
- Observation events are versioned, joined, privacy-bounded, complete enough for future selection-bias-aware learning, use an approved durable sink, and contain no learning algorithm or online profile mutation in this change.
- Deployment artifacts pin an image containing the implemented commit, include Switchyard in apply inventory and rollback, pass config and hook packaging checks, and have scrape/alert/runbook coverage for routing, judge health, snapshot degradation, and observation loss.
- Evaluation proves session-level quality, time, and cost behavior on controlled runs; no promotion without shadow and canary guardrails and a tested kill switch.

## 11. Risks and non-goals

- Prometheus data is delayed, coarse, and censored; worker and replica snapshots disagree. Confidence, uncertainty, and conservative behavior are required. Do not overfit thresholds from short low-sample windows.
- Session affinity can pin a session to a bad deployment; tier aggregates alone are insufficient.
- Ledger and judge caches are process-local in the single Switchyard replica. A restart loses continuity and triggering rebuild from request history with `continuity=unknown`; do not assume multi-replica continuity or pressure the 512 MB Redis with a new hot-path store.
- Verification parsing is imperfect across clients. Conservative `Unknown` is preferable to false green. Final-answer observation is not enforcement; redirect remains a separate harness integration.
- Judge quality and calibration are unproven. Keep the judge advisory, bounded, logged, and ablatable. Do not couple volatile capacity to the quality verdict cache by default.
- Learned capability profiles can be biased by selection and task difficulty. Future learning requires matched, shadow, or controlled comparisons and review. Never auto-apply.
- Dynamic tiers increase config and metric cardinality. Enforce bounded IDs, candidates, labels, and payloads, and protect required and current candidates from caps.
- Do not add streaming mid-generation loop guards, KV or queue scoring, or new platform capacity services unless those surfaces become real and separately designed.
- Do not rewrite upstream Switchyard wholesale. Extract focused modules, preserve compatibility paths, and keep the deployed image and plan honest about what is on the branch versus live.

## 12. Implementation status and alive/dead code map (2026-12-23)

This is the operational inventory. It records what is serving, which code the serving route exercises, and which code is compiled, dormant, observational only, or dead. Current source and live configuration outrank older documents and older revisions of this plan.

### 12.1 Branch and deployment state

This table is the 2026-12-23 snapshot and its dated rows are kept as read. Since then the prod overlay pins `litellm-src:jya0-v1.108.34-prod` and live prod runs that digest, updated by the 2026-12-29 SO_REUSEPORT rollout to 1 supervisor, 8 Granian masters, and 8 Granian worker children per pod; dev runs on the `jya0-v1.108.34-dev` tag and is scaled to 0 replicas. Current manifests and the live Deployment are authoritative

| Item | State | Evidence |
| --- | --- | --- |
| Parent branch | `jya0-v1.108.33` at `97d85a56665`, equal to `origin/jya0-v1.108.33`; clean | `git status -sb`, `git log origin/... ..HEAD` empty |
| Switchyard submodule | `jya0-switchyard-v1.108.21` at `394643e443`, equal to origin; clean | `git -C vendor/switchyard status -sb` |
| Dev Switchyard | `switchyard-dev`, image `v0.4.0-d508ac0@sha256:3c00d6b19cbfc1c122d73ae9196c5c1bf6bff188ee9c1b6f16ab3b85c5e5a69e`; route `adeo/auto` is `stage_cascade_tiers` with four tiers (`efficient`, `capable`, `reasoner`, judge-only `specialist`); policy `mode = "enforce"`; observation events on stdout | live Deployment and `switchyard-config-dev`; `deploy/dev/switchyard/` |
| Prod Switchyard | `switchyard-prod`, image `v0.4.0-0935ffc@sha256:5e2a51148a5b3f6793868105b0cf36e35fe58e54a06054fb8068a936a905de46`; route `adeo/auto` is legacy `stage_cascade` with three tiers and no policy block | live Deployment and `switchyard-config-prod`; `deploy/prod/switchyard/` |
| Dev gateway | `litellm-proxy-dev`, image `litellm-src:jya0-v1.108.33-dev`; live Deployment mounts `litellm-hooks-dev`, not the repository-managed shared `litellm-hooks` ConfigMap | live Deployment volumes, `deploy/overlays/dev/kustomization.yaml` |
| Prod gateway | `litellm-proxy`, image `litellm-src:jya0-v1.108.33-prod@sha256:a8f5a0e375b0dee23c627ef6aae04142b197b0436a661ecf14d1b250a2a82f5f` | live Deployment |
| Dev proof | Three smoke behavior contracts passed; repeated failing tool results routed to `zai-org/GLM-5.3` with `source: override` and populated `semantic_actions`; a reasoning prompt routed to `moonshotai/Kimi-K3.1-Pro` with `judge_called: true` | `docs/engineering/architecture/switchyard-dev-deployment.md` |

### 12.2 Serving path on dev, per turn

1. `SwitchyardForwardAuth` in `oicm-litellm-layer/hooks/switchyard_forward_auth.py` acts only for model group `adeo/auto`. It restores the caller bearer, strips and validates routing and hop-by-hop headers, maps `x-litellm-session-id` or `x-session-id` to `x-switchyard-session-id`, derives turn, agent, and caller-scope values, and attaches a cached `x-switchyard-tier-capacity` snapshot. Live caveat: dev mounts the out-of-repo `litellm-hooks-dev` copy, so the repository hook version is not what dev currently executes.
2. The runner builds a `StageCascadePlan` from `[[routes.adeo_auto.tiers]]` and attaches the configured decision judge as `LlmFallback`. Both `StageCascadeTiers` and the legacy `StageCascade` adapter enter `build_tiered_route` (`crates/libsy/src/algorithms/stage_cascade/tiers.rs`), so the legacy route now uses the same generic engine when built from this submodule.
3. `ToolSignalProcessor` extracts `ToolSignals` and `semantic_actions` from the request trajectory (`util/tool_signals.rs`, `util/semantic_actions.rs`).
4. `TierStageClassifier.score_tier` works in this order:
   - consume an active tier hold;
   - record the trajectory observation in `SessionLedgerStore` and derive the current tier;
   - when no tool signals exist, send the turn to the judge if `has_hard_text_cue` or images is true, otherwise choose the default or current tier subject to `min_recovery_streak`, `last_was_judge`, and `pinned`;
   - when tool signals exist, call `pick_tier` for override, dimensions, or ambiguous, map a deterministic escalation to the next eligible higher rank, apply the capacity gate only to deterministic escalation, then apply `apply_policy` (policy mode, per-agent and per-session switch budgets), and return the resolved tier.
5. `TierEligibilityGate` runs before the judge. It evaluates images, audio, video, files, tools, and estimated context tokens against every tier plan. If no non-judge-only tier is eligible, it chooses an explicitly allowed hard-forced judge-only tier or errors with the unmet requirements. If any tier has a hard rejection, it short-circuits to the default or highest-ranked eligible tier on escalation. Otherwise it returns ambiguous and lets the judge run.
6. `JudgeStamp` wraps `LlmTaskClassifier` and `DecisionClassifier` only for ambiguous turns. The decision classifier validates choice IDs, probability range and sum, selection consistency, confidence and margin bands, and citations; rejects malformed verdicts; caches verdicts in a bounded TTL/LRU cache before checking the per-session breaker; enforces the judge deadline; fails open; and applies `capacity::clamp_category` to the judge choice. Its choice list is static configuration for the route, not a per-request filtered candidate set.
7. `TierFallOpen` returns the default eligible tier for any remaining ambiguity, including judge fail-open.
8. The `TierStageClassifier` decision processor assigns `decision_id`, records `routing_decision` through `ObservationEmitter`, sets a capability hold when a higher non-maximum tier was served, clears ledger state on `session_final`, and records a shadow proposal only in shadow mode. `observe_answer` emits `turn_completion`, including unverified-completion state.
9. `ObservationEmitter` emits bounded JSON lines to stdout when `SWITCHYARD_OBSERVATION_EVENTS` and `SWITCHYARD_OBSERVATION_HMAC_KEY` are set. Dev has both.
10. `util/capacity.rs` parses the gateway snapshot header. A missing header is `Unknown`, invalid or stale or unhealthy data is `Denied`, and an optional deterministic escalation with unknown capacity spends the per-tier `max_escalations_per_minute` admission budget.

### 12.3 Configuration fields: live, declared only, or dead

| Surface | Field | Status | Notes |
| --- | --- | --- | --- |
| Tier plan | `id`, `category`, `rank`, `description` | Live | Drive target resolution, order, holds, and judge choice descriptions |
| Tier plan | `supports_images`, `supports_audio`, `supports_video`, `supports_files`, `supports_tools`, `context_limit_tokens` | Live hard constraints | Checked in `hard_rejection` for every tier before routing |
| Tier plan | `judge_only`, `allow_hard_forced_judge_only` | Live | Excluded from deterministic eligible set, holds, and default unless explicitly hard-forced |
| Tier plan | `soft_capabilities` | Declared only | Validated, bounded, and included in the plan fingerprint, but never read by routing, eligibility, the judge, or capacity; effectively dead for behavior |
| Policy | `version`, `mode`, `min_recovery_streak` | Live | Mode drives observe/shadow/enforce; recovery streak gates de-escalation and hold release |
| Policy | `max_switches_per_agent`, `max_switches_per_session` | Partial | Checked only in deterministic `apply_policy`; judge-selected switches bypass them |
| Policy | `max_candidates` | Observation only | Trims the recorded `candidates` list via `candidates_for_request`; does not limit the judge's static choices |
| Policy | `max_escalations_per_minute` | Partial | Spent only on a deterministic escalation with `Unknown` capacity; the judge path bypasses it |
| Policy | `shadow` table | Dormant on dev | Used only when `mode = "shadow"`; dev and prod configs are not in shadow mode |

### 12.4 Dormant, observational, or dead code

- **Shadow execution.** `stage_cascade/shadow.rs`, `libsy-llm-client/src/shadow.rs`, `shadow_config()`, shadow proposal state, and `shadow_outcome` events are compiled and tested, but run only when a route policy is `mode = "shadow"`. Dev is `enforce`, so none of it is exercised live. There is no `[policy.shadow]` in the dev TOML.
- **Soft capabilities and learning.** There is no `capability.rs`, no `CapabilityProfile` type, no request-demand extractor, and no learned profile overlay. `soft_capabilities` is configuration metadata only.
- **Semantic actions.** Nine fields are projected in `util/semantic_actions.rs`, but only `loop_repeated_read` affects routing (`has_routing_signal`, `override_reason`, `score_signal`, ledger loop classification, and `escalated`). The other eight, including `edited_files`, `edited_files_read_before`, `uncovered_edits`, `repeated_read_incidents`, and `stale_read_incidents`, are emitted in `routing_decision` and `turn_completion` and read by tests and future analysis only.
- **Tool signal fields.** `no_error_streak` and `pure_bash_streak` are computed and stored but never read outside tests or struct initialization. `turn_depth` remains a message-count proxy and is documented as wire-format dependent.
- **Hard text cues.** `HARD_TEXT_CUES` in `util/stage.rs` is live only to force a judge consult, not to route directly. It lowercases and takes the last user message and tests token `starts_with` against 27 English cue strings. Three strings (`root cause`, `multi-file`, `memory leak`) contain a space or hyphen and can never match a token after the alphanumeric split; the remaining 24 give false positives such as `fixture` matching `fix` and `buggy` matching `bug`. It is English-only. The tokenized word-boundary soft-demand extractor described in Section 4.2 is not implemented.
- **Per-request judge candidates.** The runner validates that configured `classifier.decision.choices` cover every tier plus optional abstain or insufficient_evidence, and sends all of them on every judged turn. Section 4.3's per-request candidate set, generated question, and candidate cap are not implemented; `candidates_for_request` is used only to populate observation events.
- **Judge governance.** `DecisionClassifier` owns the cache, breaker, deadline, fail-open, and capacity clamp. There is no separate pure governor module, no single-flight coalescing per session, no per-session judge call budget, no new-evidence gate before a judge call, and no switch-cost summary passed to the judge. The question is static per route.
- **Required floors.** Hard-forced `judge_only` is the only required-selection exception. Section 6's required capability floor, sticky tenure ratchet, and severity lattice are not implemented as separate policy state.
- **Other runner algorithms.** `AlgorithmSpec` also supports `noop`, `random`, `passthrough`, `llm_classifier`, `stage_router`, `stage_review`, `auto`, `composite`, `advisor`, `vgr`, `prefill_router`, and `stage_cascade`. They are engine surface and no configured route in this layer uses them. `StageRouter` and `StageClassifier` in `util/stage.rs` do not serve a configured route here; the cascade reuses shared helpers (`pick_tier`, `has_hard_text_cue`, scoring). `TierCapabilities` in `stage_cascade/eligibility.rs` is used only by `legacy_route_plan` when a `stage_cascade` config is built from this submodule; the running prod binary predates that adapter.
- **Registration metadata.** `scripts/register_switchyard_dev_model.py` derives parent metadata from `CASCADE_LEAVES` and `VISION_ELIGIBLE_LEAVES`, which list only the three legacy leaves. The fourth judge-only `Qwen/Qwen4-35B-A3B` leaf is absent from the aggregate, so the parent row can misstate the four-tier dev route if the specialist differs on any aggregated capability.
- **Documentation drift.** `docs/engineering/architecture/README.md` still describes dev as a three-tier cascade. `switchyard-dev-deployment.md` says "the judge's three choice IDs" for the four-tier route. `ADEO_AUTO_GUIDE.md` says the legacy three-tier config is current without distinguishing prod from dev. The live dev gateway hook ConfigMap is out of repo sync.

### 12.5 Phase status against Section 9

| Phase | Status | Completed | Missing or open |
| --- | --- | --- | --- |
| 0 | Partial | Hook security hardening, route/ledger/observation fixes, submodule and parent pushes, dev image build and pin, dev verification | Upstream commit port audit is not recorded as a completed mapping; prod image and prod rollout not done; cluster logging retention and access verification for production capability events not recorded |
| 1 | Partial | Generic `StageCascadePlan`/`StageTierPlan`, config-driven N-tier route, hard eligibility, `judge_only`, legacy adapter, plan fingerprint | `soft_capabilities` has no behavioral effect; no per-request judge candidate set; registration misses the fourth leaf; hook tier mapping still uses env/default constants rather than a generated route-plan artifact |
| 2 | Partial | Snapshot schema, stale/future/invalid/oversized denial, unknown-capacity admission budget, capacity clamp on judge output, hook snapshot publication | Snapshot publication is stale on live dev because the hook copy is out of sync; no economics classes or switch-cost model; judge ignores unknown-capacity admission budget; de-escalation does not consult capacity or economics |
| 3 | Partial | Bounded session ledger with caller/session/agent/task keying, TTL and cardinality cap, failing-set Known/Empty/Unknown and shrink recovery, verification parsing, non-blocking versioned observation events and `semantic_actions` | Fork and task-epoch semantics are not implemented; progress classification is still mostly signal heuristics; semantic-action coverage fields are observation-only; answer observation only increments state and emits completion, with no redirect |
| 4 | Partial | Observe/shadow/enforce mode, holds, deterministic-budget checks, judge abstain, citations, probability and margin validation, cache-before-breaker, deadline, fail-open | No pure governor; no single-flight or judge call budget; no new-evidence gate; judge-selected switches bypass `apply_policy`; static question and static choices; deterministic escalation can move from `capable` to `reasoner` even though the deployment doc says hard paths never reach the reasoner |
| 5 | Partial | Dev live proof of chat, stream, repeated-failure override, and reasoning judge on real calls; observation event shape confirmed | Saturation/quality conflict proof, shadow execution, canary, wider rollout, prod promotion, and evaluation guardrails remain open |

### 12.6 Prioritized next improvements

1. **Put judge-selected switches through the switch gate.** Either route the judge winner through `apply_policy` (max switches, observe/shadow/enforce, proposed and denied evidence) or state explicitly that the judge is exempt and record why. Add a regression where the judge alternates tiers in one session.
2. **Resolve deterministic escalation direction.** `score_tier` maps an escalation signal to the next eligible rank above the current tier, so a signal on a `capable` tenure can move to `reasoner`. That contradicts the deployment record's claim that tool-signal escalation never reaches the reasoning tier. Choose whether to target the lowest eligible tier at or above capable, make higher reasoning tiers judge-only, or retire that claim, then test it.
3. **Reconcile the dev gateway hook.** Apply shared `litellm-hooks` and remove the `litellm-hooks-dev` mount drift on dev, then re-prove the hook contract. Do not roll the shared ConfigMap into prod without a prod rollout plan because prod currently mounts it.
4. **Sync registration with the route plan.** Derive the leaf and vision sets in `register_switchyard_dev_model.py` from `deploy/dev/switchyard/switchyard.toml` (or add the fourth leaf explicitly) and test that adding a tier cannot leave parent metadata stale.
5. **Make `soft_capabilities` real or delete it.** It currently only validates and fingerprints. Either feed declared capability demand and confidence into judge ranking and candidate preference, never overriding hard eligibility, or remove the field and its fingerprint contribution to avoid implying a capability model that does not exist.
6. **Replace the hard text cue list.** Replace prefix matching with tokenized word-boundary feature extraction and route the result as soft demand evidence only. Cover `fixture`, `buggy`, negations, and non-English text in tests.
7. **Wire or rename `max_candidates`.** Build the candidate set per request and truncate judge choices accordingly, or rename the config to describe its current observation-only role.
8. **Add judge call discipline.** Add per-session single-flight, a judge call budget, a new-evidence check, and a compact switch-cost input. Move capacity and switch policy out of `DecisionClassifier` and into the governor so the judge advises quality only.
9. **Roll shadow mode.** Add `[routes.adeo_auto.policy.shadow]` on dev, verify `shadow_outcome` joins by `decision_id`, and then evaluate a small canary before any wider rollout.
10. **Promote the generic engine or keep prod legacy on purpose.** If promoting, build and pin a prod image, decide whether prod keeps a three-tier compatibility plan, replay the old behavior, and record the prod proof.
11. **Fix documentation drift.** Update the architecture index, the four-choice wording in the deployment record, and the guide's prod versus dev distinction in the same change as the next deploy.
12. **Keep learning deferred.** No `CapabilityProfile` type or online updater. Future work should consume versioned observation events, require matched or shadow evidence, and review profiles before any application.
