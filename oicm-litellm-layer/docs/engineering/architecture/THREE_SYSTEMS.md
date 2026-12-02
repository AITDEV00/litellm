# ADEO routing architecture — the three selected systems

**Decision date:** 2026-11-30
**Status:** Decided. These three systems are the agreed foundation; everything else is reference material.

Each system answers a *different* question, at a *different* cost, with a *different* objective. They are not alternatives to each other and they are not a merge target. They are three tiers of the same product.

---

## 1. **`adeo/deepthink` — vLLM Semantic Router**

> ### **FOR BEST-QUALITY BENCHMARKS, USE vLLM SEMANTIC ROUTER'S FUSION / MICRO-AGENT.**
>
> ### **This is the highest-compute configuration. It exists to maximize answer quality, not latency.**

**Repository:** https://github.com/vllm-project/semantic-router
**Fusion API blog:** https://vllm.ai/blog/2026-06-16-vllm-sr-fusion-api
**Pinned:** `v0.4.0` (release 2026-09-27)
**Clone:** `incoming/semantic-router`

### What it does

A single OpenAI-compatible endpoint — `model: "vllm-sr/fusion"` — where **multiple models collaborate on one answer**. The system runs a model panel in parallel, analyses their responses for missing information and contradictions, and synthesizes a final answer. It has evolved beyond the original Fusion algorithm into a broader framework with several collaboration recipes:

| Algorithm               | Strategy                                        | Best for                   |
| ----------------------- | ----------------------------------------------- | -------------------------- |
| Fusion                  | Independent responses → analysis → synthesis  | Research, technical advice |
| ReMoM                   | Multiple reasoning paths, repeated synthesis    | Complex reasoning          |
| Ratings                 | Generate and evaluate candidates                | Answer selection           |
| Confidence              | Confidence-based escalation                     | Selective deep reasoning   |
| Workflows / Router Flow | Bounded collaboration between specialised roles | Coding, agentic tasks      |

In production it is a full serving platform: configurable collaboration recipes, session handling, distributed deployment, observability, execution budgets, failure recovery.

### Why it is the benchmarking tier

This is the only one of the three whose *purpose* is maximum accuracy. It spends the most compute by design — running a panel rather than a single model. That makes it the correct **upper bound reference** when you want the best achievable answer regardless of cost.

### Honest limits

- The standard Fusion architecture includes **sequential judging and synthesis** — it is engineered for quality, not to beat the strongest single model on wall-clock latency.
- The published scorecard (LiveCodeBench 92.6%, GPQA Diamond 96.0%, HLE 50.0% vs GPT-5.5) is **developer-published**, uses multiple recipes and closed models, and is **not** independent proof it beats your strongest local model.
- Known counter-evidence: a community evaluation of full-response synthesis reported median 216s versus 28.5s standalone. **Naive fusion can be worse than naive routing.**
- The Self-MoA finding must be tested: multiple samples from *one* strong model sometimes beat heterogeneous fusion.

---

## 2. **`adeo/auto` (fast path) — NVIDIA NeMo Switchyard**

> ### **FOR FASTEST TASK COMPLETION WITH HIGH COMPLETION RATE, USE SWITCHYARD'S ROUTING.**
>
> ### **It improves both task completion accuracy and completion time by routing across an efficient/strong model pair.**

**Repository:** https://github.com/NVIDIA-NeMo/Switchyard
**Docs:** https://nvidia-nemo.github.io/Switchyard/
**Pinned:** `v0.4.0` (release 2026-11-23)
**Clone:** `incoming/switchyard`

### What it does

An open-source library (`libsy`, a **Rust core**) that decides **which model handles each request**, combining efficient models with more capable ones to balance task success, cost and latency. It is embedded in your gateway — you own the model clients, credentials and service; Switchyard supplies only the routing decision.

Two properties matter more than the description:

1. **Routing can change as the agent works.** It examines the request *or the agent's recent tool activity* — so it can start on a cheap model and escalate mid-task when tool errors appear or context is compacted. That is task-level adaptation, not per-request guessing.
2. **It is evaluated on complete agent runs**, and its documentation explicitly warns: *"A cheaper model call does not guarantee a cheaper successfully completed task."*

### Why this is the fast tier

Its published results are measured on real coding agents with accuracy counted across every task, including execution errors:

| Benchmark     | Strategy            |         Accuracy | Cost vs. strong-only |
| ------------- | ------------------- | ---------------: | -------------------: |
| DeepSWE v1.1  | Stage               | **72.86%** |              −22.6% |
| DeepSWE v1.1  | Astra only (strong) |           72.27% |             baseline |
| SWE-Atlas-QnA | Stage               |           58.60% |               −9.2% |
| SWE-Atlas-QnA | Astra only (strong) |           59.95% |             baseline |

**Note the DeepSWE result carefully: the routed configuration slightly *exceeded* the strong model's accuracy (72.86% vs 72.27%) while using 22.6% less.** On SWE-Atlas it gave up only 1.35 points for 9.2% savings. That is the combination you asked for — better or equal completion rate, at lower cost and latency.

### Honest limits

- It is a **library, not a gateway**. You build the serving layer.
- Accuracy gains are small and workload-dependent. On SWE-Atlas it slightly *lost* accuracy.
- Results are on GPT-6 Astra/Luna pairs via Codex CLI, not your DeepSeek/GLM/Kimi pool.
- It routes; it does **not** fuse. It will never produce an answer better than its best model.

---

## 3. **`adeo/auto` (selection tier) — vLLM Semantic Router (routing mode)**

> ### **TO START, USE vLLM SEMANTIC ROUTER AS THE PLAIN AUTO-ROUTER.**
>
> ### **It simply helps pick the first model for a request. That is its only job in this tier.**

**Repository:** https://github.com/vllm-project/semantic-router
**Pinned:** `v0.4.0`
**Clone:** `incoming/semantic-router`

### What it does in this mode

With Fusion and learning disabled, the router runs its decision funnel:

1. **Hard eligibility** — remove every model that cannot serve the request (no tools, no vision, insufficient context, incompatible structured output).
2. **Semantic matching** — match the request to a declared *decision* (policy bucket) whose candidate set is the permitted models.
3. **Multi-factor ranking** — pick within the bucket using a quality-first objective (default lexicographic order: quality → cost → latency → load, each with a tolerance).
4. **Optional learning** — off by default for this tier.

It is the same codebase as tier 1, so starting here means **one system to operate, three configurations to enable progressively.**

### Why start here

- It is the most mature, most tested codebase of the three (13,153 files, 3,379 tests, 39 CI workflows).
- Requires **no extra compute** — the decision is local.
- Capability eligibility prevents routing an image to a blind model, which was a real gap in earlier candidates.
- You get correct baseline behaviour from day one, and can enable learning or fusion later without migrating.

### Honest limits

- **Per-request, not per-task.** No atomic task binding with verified attribution.
- **No capacity/KV admission** — deliberately out of scope per its own ADR.
- Its learning starts every model at a neutral 50% prior with **no capability-profile prior**, and there is no explicit exploration dial — discovery of a newly deployed model is slow and emergent.
- The quality-gain claim is not independently proven on your pool.

---

## How the three fit together

**`adeo/auto` is the common automatic-routing entrypoint, not independently named Switchyard.**
Public routing is exactly one URL and either `model: adeo/auto` or `model: adeo/deepthink`, so agents/clients never guess which engine to call. The coordinator checks each new request/turn: one-shot/simple tasks use vLLM SR selection; multi-step agent tasks use Switchyard; demanding one-shot tasks (including multi-image OCR) can directly use Fusion. Switchyard can start an internal Fusion call on a later turn when its configured escalation conditions demand it.

Switchyard and vLLM SR never directly target `adeo/auto`: their internal requests use concrete leaf-model aliases, preventing routing loops. They also never hold/keep client quota ownership; every child inference gets an authenticated caller-derived key so usage belongs to the originating user.

```mermaid
flowchart TD
    C[Client] --> G[LiteLLM — auth, keys, spend ledger]

    G -->|"model: adeo/auto"| CO[Tier coordinator]
    CO -->|"simple / one-turn"| R[vLLM SR — routing mode]
    CO -->|"multi-step / agent-continuation"| SY[Switchyard — stage routing]
    CO -->|"promote hard one-shot task"| F[vLLM SR — Fusion / Micro-Agent]
    SY -->|"turn escalates to Fusion"| F

    R --> L[Leaf model deployment]
    SY -->|"efficient or capable leaf, or deepthink"| L
    F --> P[Leaf model panel + judges + synthesis]

    G -->|"explicit model: adeo/deepthink"| F
    P --> OUT[Answer]
    L --> OUT
```

Promotion to Fusion is a **new internal request**, not conversion of an answer already being generated. Don't implement it as streaming halfway through one response. Mark an original single-turn batch job as `batch` explicitly; multi-turn *history* does not imply a long-running background batch.

### Switchyard's live dev surface (supplement, 2026-12-02)

The Switchyard side of this diagram is live on dev as one public name: `adeo/auto`, a three-tier stage cascade. Each turn resolves into exactly one concrete leaf: `deepseek-ai/DeepSeek-V4.1-Flash` (default), `zai-org/GLM-5.3` (coding/complex escalation), or `moonshotai/Kimi-K3.1-Pro` (genuinely reasoning-heavy turns). The selected leaf owns the final answer; no second model reviews it afterward. The former `adeo/auto-kimi-review` canary, where Kimi judged a finished DeepSeek answer, was rejected and retired.

That per-turn Kimi role is distinct from `adeo/deepthink`: `adeo/deepthink` remains vLLM SR Fusion, multi-model panel synthesis with its own judges, invoked explicitly and unchanged by this rollout. Kimi inside `adeo/auto` is a single direct answer destination selected per turn, not a panel and not a judge of another model's output. The full live record is in [switchyard-dev-deployment.md](switchyard-dev-deployment.md).

| Entry / tier | Objective | Engine selected by coordinator |
| ------------ | --------- | ------------------------------ |
| `adeo/auto`, simple | Pick one eligible model cheaply | vLLM SR routing mode |
| `adeo/auto`, agentic | Fast task completion with escalation, including optional Fusion | Switchyard |
| `adeo/auto`, hard one-shot | Higher-quality promotion, including complex multimodal batches | vLLM SR Fusion |
| `adeo/deepthink`, explicit | Maximum achievable accuracy, bypassing tier selection | Directly invoke vLLM SR Fusion |

### Accounting requirement (source-verified LiteLLM design)

**Supported launch: actual child inference calls own billing; the public proxy façade is zero-price.** Every authenticated child call to a concrete model creates its normal keyed spend row with model, deployment ID, input/output/reasoning tokens and real cost. A caller-derived authentication key (restricted to concrete internal models) ties each row to the original user. Reports group the keyed child rows by shared request trace and task session. Physical lite aliases remain single-deployment for exact attribution.

The external orchestration HTTP hop itself must not charge the user for `sum(childCosts)` while children already charge the same identity — that would double cost. Expose the façade as **authenticated pass-through with `cost_per_request: 0.0`**, or an equivalent explicit non-charging provider role. Strip/ignore unverified incoming `x-litellm-response-cost`: passthrough code would otherwise trust that total and override the configured zero price. Preserve IDs in the parent response without inventing a second billed parent inference. Aggregate totals across all children equal spend billed to the original caller/shared key. `disable_spend_logs` is not a safe fix, because it deliberately retains key/user/team deductions.

For simpler requests, use an in-process pre-routing selection adapter: SR returns **just which concrete model** to call, and LiteLLM then makes one real completion under the public `adeo/auto` group. There is no extra zero-price HTTP parent row on that optimized path. (**Different from using vLLM SR as its own upstream inference service.**)

Propagate `x-litellm-trace-id` per HTTP request and **one stable** `x-litellm-session-id` per conversation into every child and judge call; set `request_correlation_in_logs: true` to keep trace/session distinguishable. Switchyard also receives the session as `x-switchyard-session-id`, plus a distinct `x-switchyard-turn-id`.

Do not change child `model_group` naïvely: normal deployment config drives the group's value, while the request trace gives automatic-request attribution. Use a tested routing-audit tag/metadata field to label calls by original entrypoint; never trust inbound clients to mark themselves internal. Plain `openai/...` aliases cannot show accurate cost decomposition at the outer alias since ordinary transports do not treat upstream cost headers as authoritative service-level totals; children give exact model/token/cost evidence. vLLM SR does not price aggregate Fusion output at the final synthesis model's rate. Optional parent-only billing would need deliberate per-child debit suppression plus separate observed-cost/audit reporting: `internal_call_origin` alone does not provide that. Its existing semantics preserve cost/tokens and only exclude children from caller-request counts and some rollups. Portal/direct simple calls can stay directly priced as usual; the automatic coordinator itself is explicitly zero-cost.

### Non-passthrough dynamic authentication (verified 2026-12-01)

Use **normal `model_list` registration plus a request-scoped `CustomLogger.async_pre_call_deployment_hook`**, not a pass-through endpoint. The proxy preserves authenticated raw inbound headers in `secret_fields.raw_headers`, but the ordinary metadata headers are intentionally redacted. The trusted callback copies the validated raw Authorization and allowed trace/session/application headers into the outbound `headers` after the orchestrator deployment is selected; it must never accept tokens from ordinary unvalidated header maps.

Register `model: openai_like/adeo/auto`, not `openai/...` or `hosted_vllm/...`: the legacy OpenAI-like legacy handler preserves any canonical existing `Authorization` instead of replacing it and allows no key when that header exists. `adeo/auto` is merely Switchyard's local route ID, not a provider key. Register `adeo/auto` public with token rates 0; its actual public usage group stays `adeo/auto`. Forward children now have exact caller identity and ordinary concrete-model price.

Use only trusted same-namespace HTTPS/mTLS or loopback for the coordinator target. Keep forwarding limited to this registered role. Strip transport framing/credentials not wanted upstream (e.g. `host`, `content-length`, service keys). Do not allow bearer values in logs, metadata tags, callback request bodies, cache keys, or model routing input. Disable authorization-dropping normal `api_key` global fallbacks for this role and fail closed if a validated bearer is absent.

Switchyard needs `forward_auth = true` on every OpenAI Chat client for every completion/judge/fallback client; `api_key_env` must be omitted. It preserves incoming authorization unchanged across next-turn and internal target calls. Normal response-child spending is then under that exact caller key — nothing is re-keyed into the router service identity.

**vLLM SR distinction:** ordinary direct per-hop trusted ext-auth header-injection is supported; this isn't raw-Authorization-forwarding. Fusion's `base_url` + `api_key` materializes one static model credential. Reference-setting these supports reaching each model, but generates no caller-specific token. Looper does not keep original headers and accessKeyForModel reads model config. A trusted custom coordinator must reattach validated per-user token at each known Fusion child, or SR source needs an internal-hop dynamic credential extension; don't invent Switchyard-style `forward_auth` on it. Only Switchyard native per-caller forward is a turnkey bridge for full per-stage user-token attribution.

**Initial contract:** non-stream fusion; dispatch child calls with derived-key restrictions and correlation headers; reconcile model-by-model child costs to parent key totals. A model-specific pricing map remains the real scientific cost evidence, not public `adeo/auto` arbitrary token rates. Full topology, YAML sketch and test gate: [DECISION_ROUTING_ACCOUNTING.md](DECISION_ROUTING_ACCOUNTING.md).

**Progression:** start with semantic-router routing → add Switchyard for agentic coding workloads where escalation pays → enable Fusion for the queries where accuracy matters more than time.

---

## What these three do NOT give you

Stated plainly so the decision is not read as more than it is:

1. **Nothing here accelerates a single token-generating model.** Fusion improves *answer quality* by spending more compute in parallel; Switchyard improves *task success and completion time* by routing and escalating. Neither makes one model decode faster.
2. **No verified-task-outcome learning with atomic binding.** ORACLE's model (`program_id` → model → verifier → delayed reward) is absent from all three. Switchyard comes closest with mid-task escalation.
3. **No KV-cache reservation/admission control.** ORACLE's DISC remains the only implementation of that idea in this research set.
4. **None of these benchmarks were run on your DeepSeek/GLM/Kimi pool.** Every accuracy figure above is from other models on other workloads.
5. **Fusion can be slower than a single strong model** and the Self-MoA alternative has not been ruled out.

---

## Pinned versions and reproduction

```bash
# vLLM Semantic Router (serves both adeo/auto and adeo/deepthink)
git clone https://github.com/vllm-project/semantic-router.git
git -C semantic-router checkout v0.4.0

# NVIDIA NeMo Switchyard (fast agentic routing)
git clone https://github.com/NVIDIA-NeMo/Switchyard.git
git -C Switchyard checkout v0.4.0
```

| Project                | Release                 | Notes                                                          |
| ---------------------- | ----------------------- | -------------------------------------------------------------- |
| vLLM Semantic Router   | `v0.4.0` (2026-09-27) | Latest tagged release; docs may describe newer unreleased work |
| NVIDIA NeMo Switchyard | `v0.4.0` (2026-11-23) | Latest stable (earlier `0.4.0-rc.*` are pre-releases)        |

**Verification limits:** version pins were confirmed against upstream tags on 2026-11-30. None of the three has been built, deployed, or benchmarked locally. Published figures are the projects' own, not independently reproduced.
