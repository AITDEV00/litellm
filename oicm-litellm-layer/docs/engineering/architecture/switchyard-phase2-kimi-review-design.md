# Phase 2 design — conditional Kimi deep review on the Stage cascade

Decision date: 2026-12-01. Status: **superseded 2026-12-02; retained as a
historical experiment record.** The post-answer review shape this page designs
was rejected by the user after it ran on dev: Kimi now serves as a direct
per-turn answer destination (the reasoner tier of the `stage_cascade` route on
`adeo/auto`), not as a reviewer of a finished DeepSeek answer. The
`adeo/auto-kimi-review` route, its gateway row, and its hook allowlist entry
no longer exist. What stays current from this page is its source-verified
constraint survey (advisor/direct/composite cannot express a gate over Stage)
and the consult-recovery bug fix it forced on the fork, whose host-contract
tests still run in the fork suite. The implemented-but-retired `stage_review`
composition is preserved on the fork's `adeo-stage-review` branch (commit
`9fb9b15787`), which remains the legacy pin anchor; current work lives on
`jya0-switchyard-v1.108.21`. Read the
[deployment page](switchyard-dev-deployment.md) for what runs today.

This page
records the source-verified design for the follow-up to the
[Phase 1 deployment](switchyard-dev-deployment.md), including what v0.4.0
cannot do, so the next implementation does not rediscover the constraints by
breaking them.

## What Phase 2 must not do (all verified in vendor/switchyard at 5386e2065)

- **`type = "advisor"` cannot wrap Stage.** `AdvisorGate` has exactly one
  `executor_target` and one `advisor_target` (`crates/switchyard-runner/src/algorithm.rs:462-464`),
  and its route always sends parent turns to `Category::Efficient` = the
  executor (`crates/libsy/src/algorithms/advisor_gate.rs:202-207`). An advisor
  route configured with GLM as executor would delete DeepSeek entirely; there
  is no key that makes it route DeepSeek/GLM first.
- **`stage_router` has no third answer tier.** Its config takes
  `capable_target` + `efficient_target` plus an optional binary judge
  (`crates/switchyard-runner/src/algorithm.rs`, `StageRouter` variant). No
  `heavy_target` exists anywhere in v0.4.0.
- **`llm_classifier mode = "direct"` adds a destination but loses Stage.**
  Direct mode is a per-trigger judge over model groups; the tool-result
  escalation that Phase 1 verified (repeated failure -> capable with zero
  classifier calls) is Stage-internal and would be gone.
- **Kimi as a parent orchestrator needs sub-agent identity.** Switchyard's
  sub-agent routing keys on harness-sent child identity
  (`subagent_affinity`), and Claude Code versions known to lack child
  identity get a warning, not synthetic delegation. Naming a target
  `advisor_target` does not create new delegated tasks.

## The chosen composition

A new algorithm, `stage_review`, in `crates/libsy/src/algorithms/`, built
the way `CompositeRouter` is built: as a `FallThrough` composition over
Stage's own machinery, not a reimplementation of it.

```
request
  -> Stage cascade exactly as Phase 1 runs it
     (build_stage_route with the same config: picker, thresholds, holds,
      clef decision fallback)
  -> outcome is RoutingOutcome::route_to(deepseek|glm)
  -> if the selected target is efficient AND the turn is terminal
       (Stage's own scoring already decided; review is a gate, not a router):
       buffer the executor's answer,
       send (task + bounded recent trajectory + candidate) to Kimi,
       verdict is strictly parsed: APPROVE | NEEDS_DEEPER_REASONING
       APPROVE    -> replay the buffered candidate byte-for-byte
       NEEDS_DEEPER_REASONING -> ONE Kimi synthesis/revision call, then that
                                 replaces the candidate once; no loop
       malformed/unavailable -> the original candidate, recorded as failure
  -> otherwise pass the Stage outcome through untouched
```

Key properties, each traceable to v0.4.0 primitives that already exist:

- **Stage is preserved verbatim.** `build_stage_route` is
  `pub(crate)` and is exactly the seam `CompositeRouter` uses
  (`crates/libsy/src/algorithms/stage.rs:262-266`). `stage_review` calls it
  with Phase 1's config; the DeepSeek/GLM behavior, holds, and clef fallback
  are inherited, not copied.
- **The reviewer is a judge-category model.** Kimi enters as
  `Category::Judge`, the same slot the advisor uses, so the driver's
  target restriction and the spend accounting treat it as routing-time
  work, never as an answer destination.
- **One revision, then stop.** The advisor's REDO loop is deliberately not
  reused. Its semantics re-invoke the executor with feedback
  (`advisor_gate.rs:554-573`); Phase 2's contract is a single bounded Kimi
  synthesis. The cap is structural: after one `NEEDS_DEEPER_REASONING`
  revision the turn is answered, full stop.
- **Budgets reuse the advisor's ledger.** `ReviewBudget`
  (`advisor_gate/budget.rs`) already implements per-session review counting
  with refund-on-failure and a failure cap that stops consulting a down
  reviewer. `stage_review` instantiates it with `max_reviews` per session
  and the same refund semantics.
- **The transcript is bounded.** `review_transcript` + `middle_drop`
  (`advisor_gate/transcript.rs:35-53`) serialize the conversation with a
  middle-truncation cap. Kimi K3.1 Pro's verified dev context is 460224
  tokens; the cap is a config knob, defaulting well below that.
- **Failure never bills for a phantom revision.** The advisor's
  `ConsultOutcome::Failed` path refunds the review and passes the buffered
  candidate through (`advisor_gate.rs:517-540`). The same shape applies:
  a Kimi failure or malformed verdict emits an audit record and answers
  with the DeepSeek/GLM candidate that Stage already paid for.

## What must be built (the honest size)

One new module (~300 lines of algorithm + ~600 lines of tests, modeled on
`advisor_gate`), a `StageReview` variant in the runner's `AlgorithmSpec`
(config keys: `stage.*` mirroring `stage_router`, plus `reviewer_target`,
`max_reviews_per_session`, `review_max_tokens`, `review_transcript_max_chars`,
`review_fail_open`, `review_min_tool_results`), and the runner wiring that
maps it to runtime categories with Kimi in `Judge`. The host composition
tests must cover: APPROVE byte preservation, one-revision cap, invalid
verdict fallback, reviewer timeout, reviewer refusal, tool-call turns
skipped (their obligations are unexecuted), each tier's candidate choice,
budget exhaustion, and the spent-budget passthrough.

## Publishing path (the previous blocker, resolved)

Upstream push is denied (`NVIDIA-NeMo/Switchyard` 403 to `jya0`), but the
fork can live in the org: `jya0` is an active admin of `AITDEV00`, which
already pins `incoming/switchyard` in `AITDEV00/routing-research`. The
sequence: fork `NVIDIA-NeMo/Switchyard` into `AITDEV00`, push the
`adeo-stage-review` branch there, then repoint the parent repo's submodule
URL to the fork (or add it as a second remote and keep the pinned SHA on the
fork branch). The image tag then names the fork SHA: `v0.4.0-<sha>`, digest
pinned in the dev Deployment exactly as Phase 1 does. Every other checkout
fetches the fork branch at that SHA; no gitlink points at an unpublished
local commit.

DCO: upstream requires `Signed-off-by` trailers; the fork branch must carry
them on every commit.

## Deliberately not chosen

- **No parallel orchestration service.** It would duplicate the driver,
  the budgets, and the streaming path, and it cannot preserve APPROVE
  byte-exactness through a second HTTP hop without the same buffering code
  anyway.
- **No `mode = "direct"` three-way classifier.** It cannot see tool results
  and would silently drop the recovery escalation Phase 1 verified.
- **No gateway-level post-hoc review.** LiteLLM cannot hold a streaming
  answer back after it starts relaying it; the decision must happen inside
  the router, which is why the composition belongs in libsy.

## Open question for the implementer

Whether `stage_review` should gate only efficient-tier terminal turns or
also GLM's. Gating GLM too doubles the reviewer cost on exactly the turns
that are already the most expensive; gating efficient-only bets that GLM's
output rarely needs synthesis. The safe default is efficient-only with
`review_min_tool_results >= 1`, and to widen only after the canary route
shows the false-negative rate is unacceptable. The canary is a separate
route id (`adeo/auto-kimi-review`), registered beside `adeo/auto`, so the
baseline is never at risk while the behavior is evaluated

