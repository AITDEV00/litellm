# Integration architecture

Current source and deployed configuration outrank every reference document here. Treat dated material as a design input, not as evidence that a deployment exists or remains configured.

## Automatic model routing

| Reference | Trust label | Purpose |
|---|---|---|
| [Three-system architecture](THREE_SYSTEMS.md) | Architecture decision reference, dated 2026-11-30 and supplemented 2026-12-01 | Defines the selected routing engines, zero-cost orchestration, caller-owned child billing, and the non-passthrough Switchyard authentication design |
| [Routing and accounting contract](DECISION_ROUTING_ACCOUNTING.md) | Architecture decision reference, dated 2026-12-01 | Defines the future unified topology, child-model billing, correlation fields, model IDs, reporting, and acceptance gates |
| [Switchyard dev deployment](switchyard-dev-deployment.md) | Verified dev runtime record, 2026-12-01 | What is actually running: manifests, image digest, auth flow, billing evidence, session evidence, rollback |
| [Switchyard Phase 2 Kimi review design](switchyard-phase2-kimi-review-design.md) | Implemented on the AITDEV00 fork, 2026-12-01 | Why v0.4.0 advisor/direct cannot express conditional deep review, and the `stage_review` composition that can; live canary validation pending |

The deployment record above is the only page that states what is live. The
other two are design references; where they describe vLLM SR, Fusion,
`adeo/deepthink`, or a future unified coordinator, those remain future work and
are not implemented.

The [three-system supplement on non-passthrough dynamic authentication](THREE_SYSTEMS.md#non-passthrough-dynamic-authentication-verified-2026-12-01) is the current Switchyard integration contract. The use of `openai_like/adeo/auto` remains a local design assertion to validate against the running dev branch before rollout. If the branch cannot resolve that provider, do not silently substitute a pass-through endpoint; report the mismatch.

For the first Switchyard-only development rollout, scope `adeo/auto` to a native Switchyard `auto` route with efficient and capable leaf models. Use two real, accessible dev model registrations. The Switchyard `auto` preset is efficient-first and has no automatic model-capability classifier. Keep vLLM Semantic Router, Fusion, `adeo/deepthink`, and a future unified mode-selection coordinator out of that rollout.

Sections in these documents that describe a public pass-through endpoint or a custom outer façade proposal retain the design investigation. They are superseded for the Switchyard-only rollout by the normal model registration and scoped deployment-hook contract in the supplement.

## Other integration designs

- [Agent-platform fit assessment](AGENT-PLATFORM-FIT-ASSESSMENT.md)
- [Edge mirror design](EDGE-MIRROR-DESIGN.md)
- [Implementation plan](IMPLEMENTATION_PLAN.md)
