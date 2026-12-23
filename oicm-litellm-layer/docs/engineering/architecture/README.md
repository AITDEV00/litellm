# Integration architecture

Current source and deployed configuration outrank every reference document here. Treat dated material as a design input, not as evidence that a deployment exists or remains configured.

## Automatic model routing

| Reference | Trust label | Purpose |
|---|---|---|
| [Three-system architecture](THREE_SYSTEMS.md) | Architecture decision reference, dated 2026-11-30 and supplemented 2026-12-01 | Defines the selected routing engines, zero-cost orchestration, caller-owned child billing, and the non-passthrough Switchyard authentication design |
| [Routing and accounting contract](DECISION_ROUTING_ACCOUNTING.md) | Architecture decision reference, dated 2026-12-01 | Defines the future unified topology, child-model billing, correlation fields, model IDs, reporting, and acceptance gates |
| [`adeo/auto` routing plan (SSOT)](adeo-auto-routing-plan.md) | Implementation plan and code-status inventory, updated 2026-12-23 | The future-improvement plan plus the current deployed, alive, dormant, and dead code map and prioritized open gaps |
| [Switchyard dev deployment](switchyard-dev-deployment.md) | Verified runtime record, dev and prod, 2026-12-23 | What is actually running in each environment: dev runs the four-tier `stage_cascade_tiers` and prod runs the legacy three-tier `stage_cascade`, with manifests, image digests, auth flow, billing evidence, session evidence, rollback |
| [Switchyard Phase 2 Kimi review design](switchyard-phase2-kimi-review-design.md) | Historical experiment record, superseded 2026-12-02 | The rejected post-answer review shape, why v0.4.0 advisor/direct could not express it, and the `stage_review` composition that could; retained as design input and bug-fix provenance only |

The deployment record above is the only page that states what is live. The
other two are design references; where they describe vLLM SR, Fusion,
`adeo/deepthink`, or a future unified coordinator, those remain future work and
are not implemented.

The [three-system supplement on non-passthrough dynamic authentication](THREE_SYSTEMS.md#non-passthrough-dynamic-authentication-verified-2026-12-01) is the current Switchyard integration contract. The use of `openai_like/adeo/auto` is validated on the running dev branch and now on prod: it was the missing `openai_like` chat dispatch in the previously pinned prod gateway image that made `openai_like/*` completions fail with `Unmapped LLM provider`, fixed by rolling prod onto the branch-built `jya0-v1.108.21-prod` image

The Switchyard rollout is live with one public name: `adeo/auto`. Dev runs `stage_cascade_tiers` with four tiers (DeepSeek V4.1 Flash, GLM 5.3, Kimi K3.1 Pro, and a judge-only Qwen specialist) while prod still runs the legacy three-tier `stage_cascade`. Each turn resolves to exactly one leaf, with the selected leaf owning the final answer and no post-answer review. The earlier two-name surface with the `adeo/auto-kimi-review` review canary was rejected and retired; its record is historical. Keep vLLM Semantic Router, Fusion, `adeo/deepthink`, and a future unified mode-selection coordinator out of this surface.

Sections in these documents that describe a public pass-through endpoint or a custom outer façade proposal retain the design investigation. They are superseded for the Switchyard-only rollout by the normal model registration and scoped deployment-hook contract in the supplement.

## Other integration designs

- [Agent-platform fit assessment](AGENT-PLATFORM-FIT-ASSESSMENT.md)
- [Edge mirror design](EDGE-MIRROR-DESIGN.md)
- [Implementation plan](IMPLEMENTATION_PLAN.md)
