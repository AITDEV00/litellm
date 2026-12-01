# Context compaction in coding agents: architecture, configuration, failure, and evaluation

**Evidence and version scope:** 2026-12-01. This guide synthesizes the nine supplied evidence reports and the current official OpenClaw and OpenHands documentation fetched on that date. Official rolling documentation, pinned source internals, independent research, and this machine's local configuration are labeled separately; they are not interchangeable evidence.

| Label | Meaning |
|---|---|
| **Documented** | A public command, setting, default, or behavior described by current official documentation. |
| **Source-internal** | An implementation fact at an explicitly pinned commit/tag; useful for precision, not a promise that another release behaves identically. |
| **Studied internals** | Independent analysis of a historical package, not vendor-confirmed current behavior. |
| **Local snapshot** | Files and installed versions on this machine, not a live-session trace or universal default. |
| **Unknown** | Not established by the consulted evidence; it does **not** mean "does not exist." |

## 0. Direct answer: why the orchestrators diverge

Your comparison changes **two variables at once**: the agent harness and the model. It therefore cannot isolate whether Claude Code's continuity comes from Opus 5.5, its compaction machinery, their interaction, or unrelated controls such as `/goal`. The correct diagnosis is not "Claude has a better summary prompt."

The most defensible working explanation for the observed two-to-three-compaction failure is:

1. **Orchestration state exists only as conversation prose.** A recursive summary condenses the previous generated checkpoint and newer messages. Once a worker handle, rejected alternative, approval condition, exact branch/SHA, or next valid action disappears and the raw turn is outside the next summarizer's input, the next compactor cannot infer it reliably from the old summary. OpenCode consolidates its previous checkpoint, and Hermes updates `_previous_summary`; neither mechanism makes a generated checkpoint an authoritative execution ledger.[1] [2]
2. **Claude Code reconstructs more live state around the summary.** Current documentation says it reloads project instructions and auto memory, rebuilds the skill listing and reattaches invoked skills, reloads the current plan and applicable git snapshot, reconsiders up to five recent files, and reminds the agent about still-running background commands and subagents. It also offers `SessionStart(source="compact")` as a deterministic injection seam. That can preserve the *ability to continue correctly* even when the prose summary omitted something.[3] [4]
3. **The models and reasoning settings may amplify the difference, but do not explain it by themselves.** CompAct-Bench found quality differences across compactors: Claude Opus 5 at maximum effort scored 68.5%, Kimi K3 at maximum effort 62.0%, and GLM 5.3 Flash at maximum effort 57.0% in its fixed continuation setup. Those are different model variants and effort settings from your exact Kimi K3.1-Pro/full GLM-5.3 medium runs, so they support a hypothesis, not a ranking for your setup.[5]
4. **There is no universal "three compactions" cliff.** Compact-Bench's production-chain recurring-detail means were 15.7%, 19.9%, 4.9%, and 1.8% at boundaries one through four, but the sample sizes were 106, 27, 6, and 1. That is consistent with dangerous recurrence without establishing a general numerical failure threshold or a monotonic law.[6]

A particularly important counterargument to a simple "Opus is always the better compactor" conclusion is Compact-Bench's controlled coding-repair test: under its fixed Claude Code prompt, fixed Kimi-K3 continuation agent, and stated decoding setup, Claude Opus 5.5 had 10/22 stable damaged repairs while Kimi-K3 had 4/22. This small, task-specific test does **not** overturn your observation or CompAct-Bench; it shows that model rankings depend on prompt, executor, effort, state location, and metric.[6]

### The likely architectural defect

An orchestrator is not only answering questions about its history. It owns **control state**: which mission is active, which workers exist, what each has actually completed, what evidence authorizes the next transition, and which actions remain forbidden. A good summary is a lossy *description* of that state. A durable orchestrator needs an independently updated **control plane**.

```mermaid
flowchart LR
    P[Conversation summary<br/>lossy narrative] --> X[Executor]
    C[(Canonical mission card<br/>goal, gates, workers, next action)] --> X
    V[Verified tool/environment outcomes<br/>not model recollection] --> C
    W[(Raw history and evidence archive<br/>retrieved on demand)] --> X
    X --> R{Outcome matches<br/>mission and evidence?}
    R -->|No| F[Repair state or stop<br/>do not improvise a transition]
    R -->|Yes| N[Continue]
```

**Recommended direction:** put goal/acceptance conditions, active/revoked constraints, worker identities and pane handles, branches/SHAs/result artifacts, verified status, pending user decisions, deployment authorization, current phase, and next action in a versioned mission card outside recursive summarization. Rebuild that card from verified tool outcomes and re-inject it after every compaction—or before every model call where supported. Keep the append-only transcript and evidence as recovery sources, not as a substitute for current control state.

This is different from asking the summarizer to write a longer or more detailed handoff. The mission card is authoritative and deterministic; the summary remains a useful lossy narrative; the archive supplies source evidence only when needed.

### What your installed configuration adds

The local inspection found no common controlled setup behind your comparisons:

| Local route | File-backed finding | Why it matters when interpreting "after 2–3 compactions" |
|---|---|---|
| Default Hermes | Threshold **0.85**, 512,000-token context pin, lean tail, auxiliary model/effort auto/unset, Hindsight selected | Nominal ratio calculation is 435,200 tokens before runtime adjustments. It is not directly comparable to the controller's frequency or memory path. |
| Herdr Hermes controller | Threshold **0.50**, 512,000-token context pin, lean tail, auxiliary model/effort auto/unset, external memory provider empty | Nominal ratio calculation is 256,000 tokens before adjustments. More frequent compaction can mean more loss opportunities; it is not proof that earlier compaction is inherently worse. |
| OpenCode v2.4.2 locally | No active compaction/effort override; model context declaration 524,288; output 32,000; Hindsight plugin present | File settings do not establish every stock constant for this exact installed minor. Current upstream defaults and installed behavior must be version-matched in a benchmark. |
| Pi 1.7.0 locally | No compaction override; GLM contextWindow 524,288; default reserve 16,384 and recent 20,000; default medium thinking | Stock strict trigger computes `contextTokens > 507,904`; medium is the installed default, not a user compaction override. |

In both Hermes profiles, `target_ratio` does **not** determine the normal lean tail: installed lean selection is nominally 12,800 tokens at a 512,000-token window, before structural and required-anchor effects. Both have `checkpoint_required=false`, no separate summarizer route pin, and idle/precompute/micro-compaction off. No 224K pin was found. A declared 512K or 524,288 context is also not independent evidence that the upstream provider/model actually accepts and recalls that full window.

### Practical conclusion

**Do not "fix" this by blindly lowering the threshold, maximizing reasoning, enlarging the summary, or turning off compaction.** First make orchestration continuity independent of summarizer fidelity. Then run a paired replay: identical pre-compaction environment and mission, same executor/summarizer across harnesses, then different summarizers inside one harness, with default compaction versus deterministic mission-card rehydration. Measure several independent continuations through at least three real compactions for goal/gate/worker/next-action accuracy, repeated work, false completion, and final task success.

Until that controlled replay is run, the defensible judgment is **framework architecture and model behavior are both plausible contributors; Claude Code's broader live-state reconstruction is a concrete architectural difference, not merely stronger prose summarization.**

## 1. Executive mental model

An agent has at least two histories. The **durable transcript** is the record on disk or in a database; the **active context** is the projection actually sent to the model on the next request. Compaction normally changes the second without erasing the first, although retention policies, garbage collection, ephemeral sessions, and provider-native windows create important exceptions.

A useful one-line definition is:

> **Compaction is a lossy state transition from one model-visible working context to a smaller one, not merely deletion of old chat.**

The new working context can contain a generated summary, a provider-opaque checkpoint, selected recent messages, protected initial turns, current instructions and tools, reloaded files or memory, pending work, and new messages. These parts come from different authorities: the transcript, the current filesystem, a memory service, the provider, or an orchestrator.

```mermaid
flowchart LR
    D[(Durable transcript<br/>messages, calls, results)] --> P[Project current context]
    W[(Current world state<br/>files, memory, tools, plans)] --> P
    P --> G{Trigger or manual request?}
    G -->|No| E[Executor model continues]
    G -->|Yes| C{Compaction owner}
    C -->|Client-local| L[Generate text checkpoint]
    C -->|Provider-native| N[Return opaque checkpoint]
    C -->|No-summary reset| R[Rebuild fresh window]
    L --> A[Assemble replacement context]
    N --> A
    R --> A
    W --> A
    A --> V{Fits, valid, safe to commit?}
    V -->|Yes| E
    V -->|No| F[Keep originals, retry, degrade,<br/>or stop according to policy]
```

**Plain-text equivalent:** `transcript + current world state → active projection → optional compaction → validated replacement → executor`. Pruning or truncation may bypass the summary box. A failure does not have one universal outcome: some frameworks preserve the old context, some retry, and some commit a degraded deterministic reduction.

"Tokens saved" is therefore not the same as "task state preserved." Compact-Bench found failed repairs where target paths and even all audited patch tokens survived, showing that decision rationale and execution state matter independently of literal detail retention.[7]

## 2. Concept taxonomy

| Term | Simple meaning | What the next model sees | Main danger or benefit |
|---|---|---|---|
| **Compact / condense** | Replace a span with a checkpoint. | Summary plus retained/rebuilt context. | Lossy semantic handoff; enables continuation. |
| **Summarize locally** | A client-selected LLM writes text. | Portable plaintext, usually as a user/context message. | Omission and invented intent; model/prompt can be tuned. |
| **Provider-native compaction** | The provider creates the checkpoint. | Provider replacement window, often an encrypted item. | Better provider integration; opaque semantics and replay constraints. |
| **Prune tool output** | Replace old observations with stubs or references. | Calls/arguments may remain while large results disappear. | Cheap savings, but evidence behind a decision can vanish. |
| **Truncate / FIFO** | Drop oldest entries without learning a summary. | Recent suffix, perhaps a protected head. | Deterministic and cheap; old constraints disappear completely. |
| **Micro-compaction** | Repeatedly absorb small old chunks. | Rolling checkpoint plus mostly raw recent history. | Smaller stalls but more frequent loss/cache changes. |
| **Offload / archive** | Move raw content or indexed facts outside the prompt. | Pointer/index plus optionally retrieved evidence. | Potentially reversible; coverage and retrieval still fail. |
| **Context projection** | Compute a request view from durable events and checkpoints. | Only the selected view, not necessarily the whole log. | Storage size and model memory can diverge. |
| **Reset / clear** | Start a new window without a semantic summary. | Fresh instructions/tools and current world state. | No inherited prose; orchestration or artifacts must carry intent. |
| **Recap** | Produce a user-facing summary only. | Normally unchanged model history. | It does not reclaim model context. |

Claude `/recap` is explicitly display-only, whereas `/compact` changes live history; Codex `/recap` likewise differs from `/compact`.[8] [9]

OpenClaw documents a particularly clean distinction between **persistent compaction** and **request-local pruning**: the former writes a transcript entry, while the latter trims old tool results only in memory. Hermes, by contrast, can durably archive pruned originals and point recovery stubs at them, so "pruning" is not universally ephemeral.[10] [11]

### 2.1 State categories worth preserving

- **Task contract:** goal, acceptance tests, scope exclusions, output format, revocations.
- **Control constraints:** approvals, "do not act," safety rules, process rules, ownership.
- **Execution state:** completed edits/tests, current position, pending calls, blockers, next valid action.
- **Evidence:** observations and tool results that justify a decision.
- **Exact referents:** paths, SHAs, IDs, URLs, symbols, ports, configuration values.
- **Epistemic state:** fact versus hypothesis, resolved versus open, rejected alternatives.
- **Environment and identities:** current model/provider, credentials owner, session lineage, workspace, tool declarations.

The academic failure taxonomy separately identifies critical omission, factual distortion, premature commitment, lost resolution, progress/state loss, and constraint/goal distortion; these labels are more actionable than a single "summary quality" score.[5]

## 3. End-to-end anatomy and the post-compaction formula

A complete implementation answers eight questions:

1. **When?** Manual command, token threshold, byte/event threshold, idle time, cache policy, provider overflow, or output-length recovery.
2. **What is measured?** Native usage, a local estimate, events, bytes, or a mixture with a recent-usage anchor.
3. **What is selected?** Whole active history, a middle span, older turns, one split turn, or only tool output.
4. **Who compacts?** Main model, auxiliary model, extension, context engine, provider, or deterministic code.
5. **What does the compactor receive?** Typed messages/tools/system prompt, text-only serialization, previous checkpoint, sampled history, or provider items.
6. **What is emitted?** Structured Markdown, free text, a `Condensation` event, an encrypted provider item, or no summary.
7. **What is retained and rehydrated?** Head/tail, attachments, tools, instructions, files, memory, plans, git state, pending input.
8. **When is it committed?** Only after validation, after best-effort degradation, or after a reset; and whether late/background results are fenced against newer turns.

Let the next request's model-visible input be:

```text
A(t+1) = I(t+1) + T(t+1) + H + M(t) + R(t) + X(t+1) + P + N
```

- `I`: system, developer, project, and environment instructions.
- `T`: tool schemas and deferred-tool metadata.
- `H`: protected initial/head content, if any.
- `M`: new local summary **or** native checkpoint; not both unless the framework explicitly composes them.
- `R`: retained raw recent range and required tool-call/result pairs.
- `X`: rehydrated files, skills, memory, plans, hooks, or external mission state.
- `P`: admitted but unresolved user input or inter-agent mail.
- `N`: messages created after the checkpoint.

The actual admission condition is approximately `A(t+1) + O(t+1) <= W`, where `O` is response/output allowance and `W` is the effective model window. The output allowance is **not itself input text**, and frameworks account for it differently. This formula is a synthesis, not a claim that any vendor exposes exactly these variables.

The durable transcript is generally larger:

```text
Durable state = all retained raw events + compaction events + archived originals
                 + current external artifacts + orchestration records
Active context  = projection(Durable state, current runtime state)
Cumulative bill = every executor, compactor, retry, judge, and unused background call
```

Pi explicitly separates current `contextUsage`, pre-compaction `tokensBefore`, heuristic `estimatedTokensAfter`, and cumulative session token/cost accounting. OpenClaw likewise keeps session reporting separate from the model's hard context window.[12] [13]

### 3.1 Why the cut is not just "keep the last N turns"

Most implementations use a **token or event budget**, then repair the boundary so a tool call is not separated from its result. Pi selects valid entry types and can split a large user-message span; OpenClaw moves a boundary to preserve call/result pairs; OpenCode selects whole messages but its recent text rendering truncates large tool outputs and replaces attachment bytes with descriptions.[14] [13] [15]

A 20,000-token keepRecentTokens budget therefore does not promise 20,000 provider-exact tokens or a fixed turn count. Large required anchors, atomic tool groups, and summary/rehydration sections can make the final request larger than the nominal tail budget.

## 4. Trigger and retention comparison

| Framework | Default proactive trigger | Default retained recent content | Overflow/manual behavior |
|---|---|---|---|
| Claude Code | Model-tuned; no universal percentage. Native 1M models listed by current docs compact around 967K; specified non-1M cases use 200K.[16] | Unsummarized newest messages, but no fixed public recent-token/turn budget.[3] | Reactive too-long recovery; `/compact [focus]`; idle and targeted `/rewind` paths.[17] |
| OpenCode V2 | Estimated measured+delta reaches `window-buffer`; buffer defaults to 15% with a qualified 16K minimum reserve.[18] | Approximately 15,000 recent text tokens beside a local summary.[18] | One overflow retry after compaction; manual API admission is asynchronous.[18] |
| Hermes built-in | Base `0.50`, raised to at least `0.75` strictly below 512K, then adjusted for output reservation, floors, absolute cap, auxiliary window, and special routes.[19] | Lean tail initially 2.5% of main window, clamped 10K–25K; head 3 non-system rows and recent floor 20.[2] | Up to 3 overflow rounds by default; `/compress [focus]`; separate gateway hygiene at 85%.[20] |
| Pi 1.7.0 | `contextTokens > contextWindow - 16384`; strict `>`.[14] | Approximately 20,000 recent tokens with a structurally valid cut.[12] | One compact-and-retry recovery selection; `/compact [instructions]` aborts current work and does not resume it.[21] |
| Codex CLI | Model-derived auto limit capped at 90% in `total` scope, plus an independent 95% full-window guard.[22] | Local: about 20K newest real-user tokens. Native V2: shared 64K carryover budget plus provider item.[23] [24] | Native or local `/compact` by capability; pre/mid-turn automatic paths; optional post-turn disabled by default.[25] |
| OpenClaw built-in | Smaller of `floor(0.85 × window)` and `window - reserve`; reserve default 20K, capped at one quarter of window.[10] | Manual client cut budget 20K recent tokens; automatic selection also accounts for fixed request overhead and pending input.[13] | Overflow compact/retry remains even with proactive compaction disabled; `/compact [focus]`; bounded deterministic fallbacks exist.[10] |
| OpenHands SDK | `max_size` event-count threshold; architecture default 120, not a token threshold.[26] | First 4 events plus a tail sized to `max_size//2 - keep_first - 1`; default target 60 total events.[26] | A `CondensationRequest` can force condensation after an LLM context error or from application code.[26] |
| Gemini CLI classic | `lastPromptTokenCount` or local estimate `>= compressionThreshold × tokenLimit`; default `0.5`, with 1,048,576 default token limit and 256,000 for the two Gemma 4 constants.[27] | Approximately latest 30% by JSON-serialized characters, selected at safe user-turn boundaries and then response-truncated; not a token/message ratio.[27] | `/compress` forces the classic two-call path; aliases are `/summarize` and `/compact`; separate new-request overflow checks are not compaction.[28] |
| Kimi Code stable 2.8.1 | `used >= L × 0.85` **or** `used + 50000 >= L` by default, where `L=max_input_size` if set else `max_context_size`; ratio is valid 0.5–0.99.[29] | Latest eligible real-user prompts bounded by 20,000 estimated tokens; when head prompts also remain, 2,000 head + approximately 18,000 tail, with possible prompt truncation.[30] | Manual `/compact [instruction]` and REST compaction share the pipeline; overflow compacts and retries the driver, with more than three consecutive overflow compactions failing.[31] |

**Consequence:** a "90% threshold," "20K reserve," "20K retention," "120 events," and "16 MiB history guard" are different units and must not be compared as if they were one compaction-depth setting.

## 5. Compactor versus executor

The **executor** performs the user task and calls tools. The **compactor** transforms history. They can share a model and credentials, but they are separate logical operations with different prompts, output requirements, and failure policies.

```mermaid
sequenceDiagram
    participant U as User/orchestrator
    participant E as Executor agent
    participant C as Compactor
    participant S as Durable state
    U->>E: Goal and constraints
    E->>S: Messages, calls, results, artifacts
    E->>E: Continue until trigger
    E->>C: Projected history + previous checkpoint + focus
    C->>C: Summarize or return provider checkpoint
    C-->>E: Candidate checkpoint
    E->>E: Validate size/schema/completion
    E->>S: Commit boundary, raw events usually remain
    E->>U: Continue with reconstructed context
```

| Framework | Default compactor identity | Separate-model control and important qualification |
|---|---|---|
| Claude Code | Separate summarization request with the conversation system prompt, tools, and history; current docs do not identify a dedicated summary model.[8] | No official `compactModel` key found; fallback cannot select a smaller-window model for compaction.[16] |
| OpenCode | Local default uses session model; native uses session model/provider checkpoint path.[18] | `agents.compaction.model` overrides local only; resolution failure falls back to session model.[1] |
| Hermes | Independent auxiliary compression route; `auto` resolves rather than pinning a second model.[32] | `auxiliary.compression.model/provider/reasoning_effort/fallback_chain`; main-model retry and deterministic fallback are class-specific.[33] |
| Pi | Current/resolved session model and thinking level; no dedicated model field in 1.7.0.[34] | An extension can replace the summarizer through `session_before_compact`; that is customization, not stock model routing.[35] |
| Codex | Local uses active or previous-switch model; native uses the provider response.[23] | No public `compact_model` or compaction-effort key; local prompt is configurable, native prompt is not exposed.[36] |
| OpenClaw | Active session model by default; other routes may use a warm ordinary request, while native/endpoint paths are provider-owned.[10] | `agents.defaults.compaction.model` selects another model; an exact override does not inherit the session fallback chain.[10] |
| OpenHands | The `llm` passed to `LLMSummarizingCondenser`.[37] | Supply another LLM instance or a custom/pipeline condenser; no fallback chain is specified on the cited pages.[26] |
| Gemini CLI | The active model family selects a separate compression alias; default unmapped alias is `gemini-3-pro-preview`, and summary plus verification use the same alias.[38] | `modelConfigs.customAliases` can override concrete models and `customOverrides` their generation config; no simple compaction model UI field or automatic inheritance of main thinking level was established.[38] |
| Kimi Code | Current resolved model/requester and current thinking level; no separate small compactor model is selected.[31] | Active model, profile thinking fields, and provider environment controls affect summarization; output cap is resolved model cap or otherwise `min(max_context_size, 131072)`.[31] |

A smaller or cheaper compactor is not automatically better: the evidence reports show summarizer-by-executor interactions, including cases where Haiku summaries reduced continuation accuracy for some tested models.[39]

## 5.1 Model and provider variables

Framework policy decides **when and how** to compact; the selected model/provider determines what a summary call can reason about, emit, sign, cache, and replay. Keep the compactor and executor as separate evaluation roles even when they use the same model ID. Compact-Bench independently varies compactor backbones under a fixed prompt and executor, while CompAct-Bench fixes a domain executor to isolate compactor behavior.[6] [5]

| Variable | Compactor effect | Executor and accounting consequence |
|---|---|---|
| Backbone and exact variant | Changes omission, factual drift, instruction following, and state reconstruction. | Changes recovery from imperfect state, tokenizer counts, price, and latency; do not rename K3 to K3.1 Pro or Flash to full GLM. |
| Effort/thinking | Can improve selection and uncertainty handling, but reasoning consumes the same output allowance as visible summary text. | Can improve difficult recovery; effort is behavioral guidance, not a guaranteed hidden-token or summary-length budget. |
| Output cap | Hard ceiling over reasoning plus visible output; too little produces truncation or empty text. | Hard ceiling over next action plus reasoning; it is not a retention-ratio target.[5] |
| Sampling | Changes summary variability and possible drift; no universal `temperature=0` optimum is established by this evidence. | Changes repeatability and may invalidate transport/provider assumptions when a model fixes or removes a field. |
| Historical reasoning | Complete replay may help a native tool loop but consumes later input and can have signature/prefix requirements. | Raw reasoning is distinct from concise declarative decisions and open questions in a handoff. |
| Retention ratio and recent turns | Determines omission pressure and how much exact active work survives beside the summary. | More text can preserve evidence but reintroduce noise; a cut can also break signed-prefix validity.[40] |
| Structured output | Constrains syntax where supported, not factual coverage or completeness. | Validate content and terminal status; refusal, safety filtering, `length`, and context exhaustion are different outcomes. |
| Native checkpoint | Moves provider-specific text, encrypted state, tools, or configuration forward. | Requires exact provider-specific replay; API-compatible serialization is not cross-provider checkpoint portability. |
| Prompt cache | Can make the old prefix cheap during summary generation; rewriting the prefix often causes a miss afterward. | Cached tokens still consume context, so price/latency savings do not increase logical capacity.[41] |

### 5.1.1 Exact Claude Opus 5.5 semantics

**Identity and limits.** The API ID is `claude-opus-5-5`, with a 1M-token context and 128K maximum synchronous Messages output; Batch supports 300K with the `output-300k-2026-03-24` beta header, and the window includes input plus generated text and thinking.[42]

Adaptive thinking is always on. `output_config.effort` accepts `low`, `medium`, `high`, `xhigh`, or `max`, defaulting to `medium`, and affects text, tool calls, and thinking rather than enforcing a fixed token budget.[43]

Opus 5.5 removes caller controls `temperature`, `top_p`, and `top_k`; omit them rather than assigning an invented numerical default. `max_tokens` caps thinking plus visible output, so a small compaction cap can be exhausted before the final handoff appears.[44]

**Token and cache accounting.** Anthropic context consumption includes system, messages, tools/results, media, current output, and thinking; with caching, count `input_tokens + cache_read_input_tokens + cache_creation_input_tokens`, not `input_tokens` alone.[41]

Claude 4.7+ uses a newer tokenizer that Anthropic says produces about 30% more tokens for the same text, workload dependent; recalibrate the trigger with the target model and treat the count-token endpoint as an estimate.[45]

Anthropic documents context rot as accuracy/recall degradation with longer token counts, so a nominal 1M ceiling is not evidence of uniformly reliable recall at 1M. If input alone exceeds the window the request fails with HTTP 400; Claude 4.5+ can also stop with `stop_reason="model_context_window_exceeded"`, which differs from ordinary `max_tokens` and `refusal`.[41] [46]

**Reasoning and signatures.** Opus 5.5 keeps previous thinking blocks by default; they count and are billed again as later input, the visible text is summarized thinking, and the `signature` carries encrypted full reasoning.[47]

For tool continuation, replay the complete unmodified thinking block and signature. Preserved-thinking models also bind a block to its prior prefix; changing/reordering system/tools/messages or dropping an intervening block can return a 400 prefix-binding error, while `prefix_mismatch_behavior="drop_block"` instead silently drops reasoning and records an input transformation.[48]

Readability is model-specific: the documented matrix says, for example, Opus 5.5 can read Opus 5 and Opus 5.5 blocks but not Fable 5.1 blocks; unreadable blocks are dropped and not billed by that target, while preserving raw history allows readability to return when switching back.[48]

**Two native compaction mechanisms.**

| Mode | Exact request/result contract | Replay and tuning consequences |
|---|---|---|
| On demand | Beta `compact-2026-09-04`, top-level `compaction`; a separate call returns only a readable signed `compaction` block and `stop_reason="compaction"`. The request's model, system, tools, thinking settings, and `max_tokens` govern summarization.[49] | Replay the block first in `messages`, exactly as returned, in place of summarized messages, and include the beta header on every request carrying it.[49] |
| Automatic threshold | Beta `compact-2026-01-12`, with `context_management.edits` containing `compact_20260112`; default trigger 150,000 **input** tokens, configurable down to 50,000.[50] | `pause_after_compaction=false` by default; `instructions=null` uses the default prompt, and a supplied string fully replaces it. Continuation appends responses normally while the API drops content before its checkpoint.[51] |

Do not mix on-demand `compaction` and `context_management` in one request. On-demand replay explicitly carries the signed block; server-threshold continuation instead follows the API's native pruning chain.[49] [51]

On-demand compaction can keep recent turns and preserve thinking only under documented conditions: relevant compactions ran on preserved-thinking models, kept turns directly follow and remain unchanged, and system/tools are consistent; later model/system/tool changes can invalidate kept thinking even when the signed summary itself is accepted.[40]

**Usage and failure accounting.** Compaction is another billed/rate-limited sampling operation; inspect `usage.iterations` and sum its compaction and message entries because top-level totals differ between on-demand and threshold cases, while replaying an existing block does not create another compaction charge.[49] [50]

Prompt caching offers 5-minute default and 1-hour TTLs, with hits refreshing the original TTL and generation time consuming part of it; a stable system-prompt breakpoint can remain cached independently of a changing conversation-summary breakpoint.[52]

Structured JSON still has non-schema outcomes: safety `refusal` takes precedence and is billed, while `max_tokens` can leave incomplete/nonconforming output. The Opus 5.5 system card also reports rare development/snapshot subagent refusals to write compaction messages, but it publishes no production refusal rate.[46] [53]

**Training unknown:** the reviewed material documents long-horizon capability and native compaction, but no specific Opus 5.5 objective called "trained for compaction summarization"; the feature alone does not establish that training claim.

### 5.1.2 Exact Moonshot Kimi K3.1 Pro semantics

**Limits, effort, and fixed sampling.** `kimi-k3.1-pro` has exactly 1,048,576 context tokens. `max_completion_tokens` defaults to 131,072 and may be set up to 1,048,576, but if input plus requested generation exceeds the window, Chat Completions lowers generation to the remaining space; input itself must be smaller than the window.[54] [55]

K3.1 Pro always reasons and always has Preserved Thinking enabled. `reasoning_effort` supports `low`, `high`, and `max`, defaulting to `max`; there is no caller thinking on/off switch, and Moonshot recommends at least 16,000 output tokens so both `reasoning_content` and `content` can fit.[56] [57]

The K3-series API fixes `temperature=1.0`, `top_p=0.95`, `n=1`, `presence_penalty=0`, and `frequency_penalty=0`; omit different values because they error. No official K3.1 Pro API `top_k` control/default was located—do not import CompAct-Bench's K3-only `top_k=10` or open-checkpoint metadata as a K3.1 Pro API default.[56] [5]

The open model card describes 2.8T total/104B active parameters, a 160K vocabulary, and Gated DSA replacing K3's full-attention Gated MLA for long-context efficiency; these architecture facts are not output caps or compaction-quality evidence.[58]

**K3 lineage is not a K3.1 Pro result.** The K3 technical report documents progressive 8K→64K→256K→1M context extension and synthesized tasks requiring attention across the whole 1M; K3.1 Pro is post-trained from K3, but that curriculum is lineage evidence, not a K3.1-Pro-specific compaction-training result.[59]

K3.1 Pro's own card describes broad joint RL and long-horizon work without a named compaction-specific objective; its BrowseComp harness uses compaction at 200K tokens with a 500-step maximum, proving only that those evaluated trajectories can include compaction, not that a native checkpoint API exists.[58]

**Historical reasoning.** On K3/K3.1 Pro, return each complete assistant message unchanged, including `reasoning_content` and tool calls; historical reasoning consumes later input and is billed, with Responses separately reporting reasoning-token details.[57]

Kimi's Anthropic-compatible Messages API also returns `thinking` plus `signature` and requires unchanged block replay, but Kimi-issued and Anthropic-issued signatures are not interchangeable merely because the wire shapes resemble each other.[60]

**The official compaction recipe is client-side.** Moonshot's guide calls `/v1/chat/completions` with `kimi-k3.1-pro`, `reasoning_effort="low"`, and `max_tokens=8192`, requires a non-tool-calling `finish_reason="stop"`, and inserts the text as a normal `user` message between unchanged initial system messages and the last N complete turns (`N=2` in the example).[61]

The same guide says **"Do not reproduce reasoning_content"** in the handoff, warns that the extra call and changed prefix break cache matching, includes previous summaries as ordinary user messages in later compactions, and recommends triggering from `usage.total_tokens` or the estimate endpoint rather than cached/uncached subfields alone.[61]

**Cache and structured-output details.** Automatic implicit prefix caching has separate 5-minute default and 1-hour tiers; a hit refreshes the entry's original TTL, entries are organization-scoped, cache writes are billed, and an existing entry's TTL cannot be changed.[62]

For Chat/Responses, total input is uncached remainder plus `cached_tokens` plus `cache_write_tokens`; for Anthropic-compatible Messages it is `input_tokens + cache_read_input_tokens + cache_creation_input_tokens`. Switching reasoning effort invalidates K3 prefix-cache hits, whereas adding/changing `response_format` is documented separately as not invalidating that cache.[62] [56] [63]

Strict Structured Output can constrain parsing, but only `message.content` is the handoff JSON, not `reasoning_content`; complex schemas can still end at `length`, and required nonnullable fields can encourage fabrication when evidence is absent. Responses can also be `incomplete` for `max_output_tokens` or `content_filter`, so normalize these separately from Chat's `stop/length/tool_calls`.[63] [64]

The inspected OpenAPI lists Chat, Responses, and Anthropic-compatible Messages but no `/v1/responses/compact`; the public guide supplies client summarization, and no official basis was found for treating an Anthropic signed block or OpenAI encrypted item as Kimi native state.[64] [61]

### 5.1.3 Full GLM-5.3 versus GLM-5.3 Flash semantics

**Full GLM-5.3 is not Flash.** Full `glm-5.3` is text-only on the current Z.ai API, with a 1M context and 128K maximum output; `max_tokens` defaults to 65,536 and can reach 131,072. `temperature=1.0`, `top_p=0.95`, and `do_sample=true` are defaults, `do_sample=false` selects greedy behavior, and no official GLM-5.3 `top_k` API default was found.[65] [66]

Thinking is forced on, so `thinking.type="disabled"` fails; `reasoning_effort` accepts `low`, `high`, and default `max`, but the same vocabulary as K3.1 Pro does not imply equivalent hidden budgets or quality.[65] [67]

**Preserved Thinking is endpoint- and flag-dependent.** GLM-5.3 returns `reasoning_content`, but pre-GLM-5.4 models default `thinking.clear_thinking=true`, causing earlier reasoning to be ignored/removed while visible text/tool state remains. Setting it false preserves reasoning only if the full unmodified correctly ordered reasoning blocks are returned.[68] [69]

The explanatory guide further distinguishes the Coding Plan endpoint, where Preserved Thinking is on by default, from the standard API endpoint, where it is off by default for earlier models such as GLM-5.3; model ID alone therefore does not determine executor input length or retained reasoning.[68]

Z.ai automatic context caching reports `usage.prompt_tokens_details.cached_tokens`, but exact TTL, eviction, and detailed matching logic are unpublished in the reviewed material; do not borrow Anthropic/Kimi TTLs. Chat usage has prompt/completion/total and cached-token fields without an OpenAI-style separate reasoning-token field, which does not make retained reasoning free.[70] [69]

Official structured output is JSON mode plus prompt-described structure and client-side JSON Schema validation, not the same strict token-level schema guarantee documented for Kimi or Anthropic. Termination can be `stop`, `tool_calls`, `length`, `sensitive`, `model_context_window_exceeded`, or `network_error`, requiring explicit failure mapping.[71] [69]

Use `/paas/v4/tokenizer` to estimate rendered-message tokens when recalibrating triggers; vocabulary and position-count metadata also show why "1M" is not a cross-tokenizer equivalence guarantee.[72]

**Compaction-aware training has a precise lineage.** Full GLM-5.3 uses the same base model as GLM-5.2 and carries over post-training strategies including SAO with compaction, according to Z.ai.[65]

CompactionRL jointly optimizes execution and summary generation, but its reported +5.5 SWE-bench Verified and +6.7 Terminal-Bench 2.0 points are against GLM-4.7-Flash under inference-time compaction, not measured GLM-5.3 or GLM-5.3 Flash results; "compaction-aware in training" therefore does not mean "best compactor" or transfer unchanged to separately trained Flash.[73]

**Flash is a distinct model.** `glm-5.3-flash`/`flashx` has 320B total/18B active parameters, is natively multimodal, retains 1M context and the same high-level text defaults (65,536 default/131,072 maximum output), and forces thinking with `low/high/max` effort.[74] [66]

Flash uses hybrid linear+sparse attention; Z.ai's reported 3.01× less attention compute and 4.44× smaller KV cache versus full GLM-5.3 are efficiency measurements, not semantic compaction-equivalence evidence. CompAct-Bench's row is **GLM 5.3 Flash**, while Compact-Bench's row is **full GLM-5.3**.[74] [5] [6]

The reviewed official GLM API material has OpenAI Chat/Responses and Anthropic Messages protocol compatibility but no equivalent native compact/checkpoint endpoint; protocol compatibility does not authorize replaying Anthropic/OpenAI native items as GLM state.[75] [65]

### 5.1.4 Native state is provider-bound, not a universal format

```mermaid
flowchart TB
    H[Host wants continuity across models/providers] --> D{Select state contract}
    D --> A[Anthropic Opus 5.5]
    D --> O[OpenAI Responses]
    D --> K[Moonshot K3.1 Pro]
    D --> G[Full GLM-5.3 or Flash]
    A --> AS[Readable signed compaction block<br/>exact beta replay]
    O --> OS[Opaque encrypted compaction item<br/>complete Responses window]
    K --> KS[Client text summary as user message<br/>Kimi thinking signatures only for Kimi]
    G --> GS[Client text summary<br/>endpoint-specific clear_thinking behavior]
    AS --> AR[Anthropic provider state]
    OS --> OR[OpenAI provider state]
    KS --> KR[Ordinary cross-model handoff possible<br/>no native third-party checkpoint verified]
    GS --> GR[Ordinary client handoff<br/>no native compact endpoint found]
    AR -.Not interchangeable.-> OR
    OR -.Not decryptable as Kimi or GLM native state.-> KR
```

Anthropic's signed block has readable `content` plus a signature and its own replay/thinking rules; OpenAI's item contains `encrypted_content` and is intentionally opaque.[49] [76]

Kimi's official recipe is plain client text; Z.ai has no native compact path in the inspected OpenAPI. Therefore compatible Chat/Responses/Messages endpoints do not establish that Kimi, full GLM, or Flash can consume Anthropic signed blocks or OpenAI encrypted items as native checkpoints.[61] [75]

**Concrete OpenAI example—not a universal peer label.** GPT-6.2 Astra documents 1,050,000 context tokens, 922,000 maximum input, 128,000 maximum output, and rejects `reasoning.effort="none"`; automatic compaction emits an encrypted state-and-reasoning item once rendered tokens cross `compact_threshold`, while standalone `/responses/compact` returns a full next window to replay unchanged.[77] [78]

With earlier `configuration_update` items, automatic compaction emits a fresh update after the checkpoint carrying latest explicitly set reasoning effort and text format; standalone compaction rejects histories containing those updates, so remove only updates, compact, then append a fresh saved update before the next user message.[78]

OpenAI GPT-5.6+ prompt caching uses 30-minute default/12-hour minimum-lifetime options rather than Anthropic/Kimi's 5m/1h or Anthropic signatures; cache writes and reads have model-dependent prices, so compare total cost after prefix rewriting rather than assuming fewer tokens ensure a cheaper request.[79]

### 5.1.5 Exact benchmark configuration and results

#### CompAct-Bench v1: variants must not be renamed

The benchmark has 200 tasks, one 25%/50%/75% boundary per trajectory, aggressive 10% character retention of the compressible interaction body with the original system/task head outside that ratio, and a fixed remaining action budget; all selected trajectories passed three pre-compaction screening runs. A fixed domain executor resumes from the corresponding recorded environment state: search/coding use Claude Opus 4.8 and workspace uses GPT-5.5 Codex, while Avg@3 measures post-compaction success.[5]

| Exact compactor configuration | Search % | Coding % | Workspace % | Overall % | Overall 95% CI |
|---|---:|---:|---:|---:|---:|
| Claude Opus 5 (Max) | 62.0 | 81.2 | 40.0 | **68.5** | [62.0, 74.5] [5] |
| Gemini 3.8 Flash (High) | 57.0 | 75.0 | 56.0 | 65.5 | [59.0, 72.0] [5] |
| **Kimi K3 (Max)** | 50.6 | 79.2 | 32.0 | **62.0** | **[55.5, 68.5]** [5] |
| GPT-5.6-Sol (Max) | 51.9 | 76.0 | 20.0 | 59.5 | [53.0, 66.0] [5] |
| DeepSeek V4 Pro (Max) | 44.3 | 72.4 | 44.0 | 57.8 | [52.0, 63.5] [5] |
| HY3 (High) | 44.3 | 72.9 | 40.0 | 57.5 | [51.0, 64.5] [5] |
| **GLM 5.3 Flash (Max)** | 39.2 | 76.0 | 40.0 | **57.0** | **[50.5, 63.5]** [5] |
| Qwen 3.8 Flash (Max) | 34.2 | 77.1 | 32.0 | 54.5 | [48.5, 61.0] [5] |
| GLM 5.2 (Max) | 32.9 | 75.0 | 24.0 | 52.0 | [45.5, 58.5] [5] |
| Gemini 3.1 Pro Preview (High) | 39.2 | 70.8 | 16.0 | 51.5 | [45.0, 58.0] [5] |
| Qwen 3.7 Plus (64K) | 31.6 | 66.7 | 32.0 | 48.5 | [42.0, 55.0] [5] |
| Doubao Seed 2.1 Pro (High) | 31.6 | 67.7 | 8.0 | 46.0 | [40.0, 52.5] [5] |

The 12-compactor mean is 56.7%; the strongest/weakest intervals do not overlap, but that does not establish every smaller pairwise difference as significant.[5]

| Exact benchmark model | Reasoning | Temperature | Top-p / top-k | Max output |
|---|---|---:|---|---:|
| Claude Opus 5 (`anthropic.claude-opus-5`) | adaptive, `effort=max` | omitted/default; no number inferred | omitted/default | 65,536 [5] |
| **Kimi K3 (`kimi-k3`)** | effort `max` | 1.0 | 0.95; **`top_k=10`** per paper note | 65,536 [5] |
| **GLM 5.3 Flash (`glm-5.3-flash`)** | thinking, effort `max` | 1.0 | 0.95 | 131,072 [5] |
| GPT-5.6-Sol (`gpt-5.6-sol`) | effort `max` | 1.0 | 1.0 | 128,000 [5] |

These are the authors' strongest adopted settings, not semantically equal settings forced across providers. The 10% target uses characters for tokenizer independence and Iterative Ratio Calibration may make several compactor calls, so the treatment is a compactor-plus-calibration procedure rather than one native call.[5]

**No Claude Opus 5.5, Kimi K3.1 Pro, or full GLM-5.3 row exists in this CompAct table.** Rename neither K3 to K3.1 Pro nor GLM 5.3 Flash to full GLM-5.3; the tested aggressive single-boundary continuation also does not establish behavior at production retention ratios or recurrence.[5]

#### Compact-Bench v1: exact current-model rows, but narrow coding evidence

This v1 analysis uses 35 SWE-bench repairs, 146 detail sessions, and 106 production chains. Task Preservation pairs PRE full-history and POST summary-only continuation from the same repository snapshot and agent, with the Claude Code prompt and Kimi-K3 executor fixed for the backbone comparison; the controlled damage denominator is 22 validated PRE-pass repairs.[6]

| Summarizer | Round 1 damage | Stable damage | 95% CI |
|---|---:|---:|---:|
| Claude Opus 4.8 | 5% (1) | 5% (1) | 1–22 [6] |
| **Kimi-K3** | 18% (4) | **18% (4)** | 7–39 [6] |
| GPT-5.6-Luna | 18% (4) | 18% (4) | 7–39 [6] |
| GPT-5.6-Sol | 27% (6) | 27% (6) | 13–48 [6] |
| Claude Fable 5 | 41% (9) | 36% (8) | 20–57 [6] |
| Claude Fable 5.1 | 36% (8) | 36% (8) | 20–57 [6] |
| GPT-6-Astra | 50% (11) | 41% (9) | 23–61 [6] |
| Qwen3.8-Max | 50% (11) | 45% (10) | 27–65 [6] |
| GPT-5.6-Terra | 45% (10) | 45% (10) | 27–65 [6] |
| **Claude Opus 5.5** | 45% (10) | **45% (10)** | **27–65** [6] |
| **Full GLM-5.3** | 55% (12) | **50% (11)** | **31–69** [6] |
| DeepSeek-V4-Pro | 55% (12) | 55% (12) | 35–73 [6] |
| Hy4-Preview | 64% (14) | 59% (13) | 39–77 [6] |
| DeepSeek-Flash | 64% (14) | 64% (14) | 43–80 [6] |

"Stable damage" is a PRE-pass/POST-fail result confirmed by the paper's rerun rule; 120/126 first-round damaged pairs met the three-run confirmation criterion. The results remain conditional on these repairs, Kimi-K3 continuation, repository state, and the step budget.[6]

Table 2 gives no Max/High effort suffixes for these backbones. Appendix G says Kimi-K3 ran with thinking disabled, thinking-style models used defaults, sampling used service defaults, and there was no seed parameter; compression caps were 16,384 for cross-backbone/detail runs and 6,144 for Kimi-K3 main runs, so do not silently substitute CompAct's K3 Max configuration.[6]

Holding Kimi-K3 fixed as summarizer, POST passes were Kimi Code 19/22, Claude Code 18/22, Gemini CLI 17/22, and Codex/opencode 16/22, whereas detail retention ranked Claude Code 15.0%, Codex/opencode 9.5%, Kimi Code 8.2%, and Gemini CLI 7.2%; the best continuation prompt was not the best literal-retention prompt.[6]

Under the Claude Code prompt, Kimi-K3 retained 15.0% and full GLM-5.3 retained 9.5% of recurring details versus 79.1% for the bounded mechanical anchor index; Claude Code's nine-section summaries averaged roughly 10,000 characters versus 1,600–5,200 for other prompts, bundling prompt structure and verbosity with model effects.[6]

Only the Opus 5.5 row here is the exact current flagship named in this chapter. This table has no Kimi K3.1 Pro row, uses full GLM rather than Flash, and should not become a universal 22-case leaderboard across providers or tasks.[6]

### 5.1.6 Compactor/executor configuration checklist

1. Record exact model ID, endpoint, compactor role, executor role, effort, thinking/preservation flags, every sampling field actually sent, output cap, retention definition, recent-turn policy, and compaction index.
2. Set effort per role rather than assuming omitted settings are equivalent: Opus 5.5 defaults `medium`, while K3.1 Pro and GLM-5.3 default `max`.[43] [56] [65]
3. Reserve enough output for reasoning plus handoff and inspect `length`, `model_context_window_exceeded`, `refusal`, `sensitive`, `content_filter`, and incomplete structured output independently.
4. Recalculate counts with the target provider after every model switch and include cache-read/cache-write fields according to that endpoint's formula.
5. Preserve source reasoning only under its exact replay/readability contract; put durable decisions, evidence, rejected hypotheses, and next action in declarative state rather than relying on raw reasoning alone.
6. Use provider-native state only inside its documented chain, and use ordinary plaintext as an explicit custom cross-model handoff—not as a pretense that opaque native checkpoints are portable.

## 6. Framework chapters

### 6.1 Claude Code

**Scope:** current rolling official docs, plus independently studied **v2.1.88** internals only where explicitly labeled. Do not treat internal flags from that study as current public environment variables.[80]

```mermaid
flowchart TD
    T[/Manual, threshold, idle, targeted, or reactive trigger/] --> H[PreCompact: manual or auto]
    H -->|Block| B{Reactive?}
    B -->|No| U[Continue uncompacted]
    B -->|Yes| E[Surface original context error]
    H --> S[Summary request: system, tools, history, instruction]
    P[Prepared background summary] -.Hit or fresh on miss.-> S
    S --> C[Compaction boundary and retained messages]
    C --> R[Reload instructions, memory, skills, plans,<br/>selected files, git and running work]
    R --> X[SessionStart compact and PostCompact]
    X --> N[Next request with rebuilt conversation prefix]
```

This is the **documented current lifecycle**, not the exact internal array layout of every release. `PreCompact` can block or contribute up to 10,000 characters of additional instructions per successful hook; `PostCompact` receives the generated summary but has no decision control.[4]

Rehydration is unusually broad: project instructions and auto memory are reread, current skill descriptions are rebuilt, invoked skill bodies are reattached, the plan is reloaded, a fresh git snapshot may be added, and up to five previously read/edited files are reconsidered. Files over 5,000 tokens become path references; invoked skills have 5,000 tokens each and 25,000 tokens combined limits.[3] [81]

#### Direct Claude settings and their trade-offs

`Q` means direct quality/state effect, `M` means scheduling/liveness with possible indirect quality effect, and `T` means token/cost/latency/UI effect.

| Key or control | Documented/default behavior | Effect |
|---|---|---|
| `autoCompactEnabled` | `true`; disabling automatic also disables idle, but manual remains.[82] | M: fewer compactor calls; possible hard overflow. |
| `autoCompactWindow` | Unset/model-tuned; minimum 100000, capped at model window.[82] | M/Q/T: earlier passes versus more remaining raw history. |
| `modelSettings.<model>.autoCompactWindow` | Per-model override; v2.1.288+, beats top-level in same file.[16] | M/T: prevents one boundary from fitting all models. |
| `idleCompaction` | `true` when all eligibility conditions hold; v2.1.290+.[82] | T/M: trades a summary call for avoiding a cold full-history read. |
| Subagent `autoCompactWindow` | v2.1.296+; lowest of definition/model/environment constraints; not main-session `--agent` behavior.[83] | M/Q/T within independent child context. |
| `fallbackModel` | Includes compaction, but excludes smaller-window targets.[16] | M/T: availability without unsafe input truncation. |
| Project `CLAUDE.md` "Compact Instructions" | Persistent summary guidance, not a guarantee of retention.[84] | Q/T: targeted preservation versus extra instruction content. |
| `outputStyle` | Survives as current runtime context.[3] | Q: preserve response contract. |
| `includeGitInstructions` | Default `true`; controls built-in git instructions/snapshot.[82] | Q/T: refreshed state versus extra tokens. |
| `claudeMd`, `claudeMdExcludes` | Managed inline instructions and exclusions control reloaded root context.[82] | Q/T: authoritative rules versus prompt size. |
| `autoMemoryEnabled`, `autoMemoryDirectory` | Control disk-backed auto memory rehydration.[85] | Q/T: durable recall versus context footprint. |
| `pluginConfigs["cc-plugin-agents-md@builtin"].options.instructionFiles` | Selects CLAUDE/AGENTS instruction policy.[85] | Q/M: changes which rules return after compaction. |
| `plansDirectory` | Default `~/.claude/plans`; changed location controls reloaded plan.[82] | Q/T: execution continuity. |
| `skillListingBudgetFraction`, `skillListingMaxDescChars` | Defaults `0.01`, `1536`; shape rebuilt skill descriptions.[82] | Q/T: discoverability versus tokens. |
| `skillOverrides`, `disableBundledSkills`, plugin enablement | Change available/rebuilt skill set.[82] | Q/T: preserve needed procedures; remove unused context. |
| `promptCacheTtl`, `subagentPromptCacheTtl` | `5m` or `1h`; second bucket includes compaction; eligibility/default differs by plan/bucket.[8] | T/M: cache cost and idle eligibility, not a retention-depth knob. |
| Hooks and `disableAllHooks` | Control pre/in/post-compaction instructions, context, and auditing.[4] | Q/M/T: preservation side channels versus failures/calls. |
| `cleanupPeriodDays`, `desktopSessionCleanupPeriodDays` | Defaults 30 days and 0/no age limit respectively.[82] | Storage/recoverability, not immediate prompt quality. |
| `fileCheckpointingEnabled` | Default `true`; separate file rewind, not summary retention.[86] | Environment recoverability; do not confuse with context checkpoint. |

#### Claude environment and command controls

| Control | Effect |
|---|---|
| `CLAUDE_CODE_AUTO_COMPACT_WINDOW`, `--autocompact`, `/autocompact` | Environment has highest precedence; command saves per-model, flag is launch-only, `auto` restores model-tuned behavior.[16] |
| `CLAUDE_AUTOCOMPACT_PCT_OVERRIDE` | 1–100, earlier-only within applicable auto window; cloud sessions may impose their own value.[87] |
| `DISABLE_AUTO_COMPACT`, `DISABLE_COMPACT` | First disables automatic+idle; second also disables manual and rewind summarization.[87] |
| `CLAUDE_CODE_IDLE_COMPACT_MIN_TOKENS` | Default 200000; values below 100000 clamp upward.[87] |
| `CLAUDE_CODE_DISABLE_1M_CONTEXT`, `CLAUDE_CODE_MAX_CONTEXT_TOKENS`, `CLAUDE_CODE_DISABLE_UNKNOWN_MODEL_WINDOW_ENFORCEMENT` | Change assumed window or disable proactive enforcement for unknown IDs; they do not enlarge a provider's real limit.[16] |
| `CLAUDE_CODE_DISABLE_THINKING` | Omits `thinking` for main, subagent, and compaction-summary requests.[87] |
| `CLAUDE_CODE_MAX_OUTPUT_TOKENS`, `CLAUDE_CODE_MAX_RETRIES`, `CLAUDE_CODE_RETRY_WATCHDOG` | Affect request fit and failure/retry timing rather than semantic tail selection.[17] |
| Cache variables `ENABLE_PROMPT_CACHING_1H`, `FORCE_PROMPT_CACHING_5M`, `DISABLE_PROMPT_CACHING*` | Change warm/cold cost and eligibility, not whether a summary retains a fact.[8] |
| `CLAUDE_CODE_SIMPLE_SYSTEM_PROMPT`, system-prompt flags/snapshot | Change the system content repeated by the summarizer or when changed text takes effect.[88] |
| `CLAUDE_CODE_DISABLE_CLAUDE_MDS`, `CLAUDE_CODE_DISABLE_AUTO_MEMORY`, `CLAUDE_CODE_DISABLE_GIT_INSTRUCTIONS`, bundled/policy skill toggles | Remove corresponding rehydrated context and its tokens.[87] |
| `CLAUDE_CODE_TRANSCRIPT_LOCAL_GC` | Explicit large noninteractive transcript cleanup: after compaction and above 5 MB, pre-compaction history can be deleted; small savings are skipped in documented newer behavior.[87] |
| `CLAUDE_CONFIG_DIR`, `CLAUDE_CODE_PROJECT_DIR_NAME`, `CLAUDE_CODE_SKIP_PROMPT_HISTORY`, `--no-session-persistence` | Relocate or suppress durable records needed for resume; persistence is not model-context size.[89] |
| `/compact [instructions]` | Manual summary with focus; works when only automatic compaction is disabled.[90] |
| `/rewind` / `/undo` → summarize | Summarize from or up to a selected point without deleting original transcript messages or files.[86] |
| `/context`, `/usage`, `/recap`, `/clear` | Inspect, display-only recap, or start fresh; none is a semantic compact operation like `/compact`.[90] |

**Studied v2.1.88 only:** an independent source study reports five shapers before a model call—tool-result budget reduction, snip, microcompact, context collapse, then full auto-compact—several behind build/runtime gates. It does not establish current production enablement.[80]

**Unknowns:** no official fixed recent-turn/token budget, exact current compaction prompt or output-token cap, or dedicated summary-model assignment was found. A Haiku alias used for some background work is not proof that Haiku always compacts.[3] [91]

### 6.2 OpenCode V2

**Scope:** official V2 docs and `anomalyco/opencode` commit `e2ffc9ea…`, package 2.4.3; V1 pruning diagrams and defaults must not be mixed into this chapter.[92]

```mermaid
flowchart TD
    T[Before model step: measured usage + estimated delta] --> G{At ceiling?}
    G -->|No| E[Execute model step]
    G -->|Yes| B{Valid background summary?}
    B -->|Yes| K[Install held summary and live suffix]
    B -->|No| M{Native or local?}
    M -->|Local| L[Typed full history if it fits<br/>otherwise bounded text degradation]
    M -->|Native| N[Provider replacement window]
    L --> K
    N --> K
    K --> R[Reload from new checkpoint]
    R --> E
    O[Provider overflow] --> X[Compact and retry once]
```

A local checkpoint contains structured Markdown plus a `keepID` reference used to rebuild recent text from original messages on later reads; a native checkpoint is replayable only for matching provider and model IDs. Plain local summaries remain usable across model switches.[93]

Local summary input first tries the typed conversation with the same system/instructions/tools to reuse cache, then falls back under pressure: omit whole old exchanges, clip/remove tool output, retain clipped user text, and finally omit oldest exchanges while preserving the newest exchange. "Entire conversation" and "verbatim recent" therefore have source-level qualifications.[1]

#### OpenCode settings

| Key | Default/current effect | Quality/cost/latency |
|---|---|---|
| `compaction.auto` | `true`; **`false` disables both threshold compaction and provider-overflow recovery**, not manual or existing checkpoints.[94] | M: fewer automatic calls but no automatic overflow rescue. |
| `compaction.background` | `true`; precompute local summaries before threshold.[18] | T/M: reduces due-time latency but unused calls still cost. |
| `compaction.keep.tokens` | `15000`; recent local text or native-trigger user-message budget.[18] | Q/T: more raw recency means less future headroom. |
| `compaction.buffer` | Default 15%, with 16K minimum reserve except small windows; numeric or percent string. It is free room, not firing percentage.[18] | M/Q/T: larger buffer triggers earlier and leaves response/tool room. |
| `agents.compaction.model` | Unset; local summary model override, falls back on resolution failure. Native ignores it.[18] | Q/T: summary quality and price; automatic due decision still uses session model. |
| `providers.<id>.settings.compaction.type` | `summary` default or `native`.[18] | Q/T/M: portable text versus provider-specific opaque replay. |
| `providers.<id>.models.<model>.settings.compaction.type` | Per-model override of provider policy.[18] | Same, scoped to one model. |
| Model `limit.input` / `limit.context` | Window is minimum when both exist, otherwise the available one; without known window no estimate-based auto trigger.[18] | M/T: corrected metadata prevents false pressure and overflow. |
| Model `limit.output` | Output/generation budget, including summary response room; not an extra term in current auto-ceiling formula.[18] | M/T: request fit and truncation risk. |
| `settings.cache.ttl` at provider/model scope | Provider default when absent; background scheduler otherwise uses five-minute local fallback, model setting overrides provider.[95] | T: precompute timing and cache validity. |
| `settings.headerTimeout`, `settings.chunkTimeout`, `settings.timeout` | Provider-wide 5-minute header default (10 for named special providers), 15-minute chunks/30-minute WebSocket frames, no whole-request default.[96] | T/M: summary reliability and waiting time, not content policy. |

Background precompute starts about 60,000 estimated tokens before the ceiling, holds its result in memory, and is discarded on restart. Staleness rules reject a changed history start or a tail over 40% of the current compaction budget; consumed background usage is billed even if unused.[1]

Recent renderer rules are material: completed tool/foreground-shell output is clipped to 1,250 characters, attachments become MIME/name descriptions, prior checkpoints/reasoning/system updates are omitted, and background shell rows are not included.[15]

The update template requires `Objective`, `Requirements`, `Decisions`, `Work State`, `Next Move`, at most 15 relevant files, and important context. A response with no recognized template heading gets one nudge; output-limit, filtered, empty, or still-nonconforming responses fail rather than becoming successful checkpoints.[1]

Manual compaction's HTTP success means **admitted**, not completed; watch `session.compaction.started/delta/ended/failed`. V2 plugins can mutate the outgoing compaction request through `ctx.session.hook("compaction", ...)`, inject primary-request state through `"context"`, and persist side-channel state in plugin storage; V1 `experimental.*` hook implementations do not run unchanged in V2.[18] [97] [98]

V1 `preserve_recent_tokens`/`reserved` migrate conceptually to V2 `keep.tokens`/`buffer`, but old examples of 8,000/20,000 are not current defaults; V2 has no native `tail_turns` or `prune` compaction fields.[99]

### 6.3 Hermes Agent

**Scope:** official current docs plus `NousResearch/hermes-agent` main commit `22f3ab3f…`; local v0.23.5 appears only in the appendix.[2]

Hermes has two independent local layers: **in-agent `ContextCompressor`** handles normal turn/tool-loop/overflow work, while **gateway hygiene** is a pre-turn safety net with a fixed 85% trigger and its own time/cooldown controls. Codex app-server and native OpenAI Responses compaction are separate ownership modes.[19] [100]

```mermaid
flowchart TD
    G[Gateway pre-turn hygiene<br/>85% or 5000-message safety] --> A[Agent turn]
    A --> P[Prune old results when policy permits]
    P --> C{Built-in pressure, manual,<br/>idle, micro, or overflow?}
    C -->|No| E[Execute]
    C -->|Yes| S[Select protected head + token tail + middle]
    S --> X[Auxiliary summarizer with previous summary]
    X --> V{Valid and progress?}
    V -->|Yes| K[Archive originals and commit head+summary+tail]
    V -->|No| F{Failure policy}
    F -->|Abort| O[Original transcript preserved]
    F -->|Allowed fallback| D[Deterministic handoff]
    K --> R[Rebuild system/tools/memory/skills]
    D --> R
    R --> E
```

The default lean checkpoint is more than narrative: it can include a detailed session log, a deterministic identifier index bounded to 7,000 characters, verbatim real-user excerpts bounded to 24,000 characters aggregate, and a recovery footer for archived transcript search. The same single auxiliary request produces the narrative and detailed log; even sampling uses elision markers rather than assuming omitted history.[2]

Repeated compaction supplies `_previous_summary` for an update. That improves continuity but makes prior omissions/errors potential compound history; deterministic anchors and protected raw rows mitigate rather than eliminate the dependency.[2]

#### Hermes core `compression.*` configuration

| Key (default) | Effect on behavior, quality, cost, or latency |
|---|---|
| `enabled: true` | M: master automatic/hygiene/native/cold-prune gate.[32] |
| `checkpoint_required: false` | Q/M: true fails closed without an API-v2 durable memory checkpoint and suppresses other rewrite paths.[101] |
| `progress_notices: false` | T/UI only; failures/manual feedback still surface.[32] |
| `threshold: 0.50` | M: base ratio before the below-512K 0.75 raise-only floor and other adjustments.[19] |
| `model_thresholds: {}` | M/Q: longest matching model substring wins; optional provider-scoped key.[19] |
| `threshold_tokens: null` | M: positive absolute upper cap, able to lower below the 75%/64K-derived result.[32] |
| `codex_gpt55_autoraise: true` | M: raise-only 85% policy for eligible official Codex OAuth small-window models.[19] |
| `codex_gpt55_autoraise_notice: true` | T/UI: one-time notice only.[32] |
| `target_ratio: 0.20` | Q/M: legacy tail=`trigger × ratio`, clamped 0.10–0.80; also idle small-context test, not normal lean tail size.[2] |
| `tail_mode: lean` | Q/T: `lean` uses 2.5% of main window clamped 10K–25K; `legacy` can retain a much larger raw tail.[102] |
| `protect_first_n: 3` | Q/T: non-system head rows; zero leaves system+rolling summary+tail at head.[19] |
| `protect_last_n: 20` | Q/T: bounded recency floor, not unconditional preservation of 20 huge messages.[19] |
| `min_tail_user_messages: 1` | Q: guarantees real actionable user turns and can pull the cut beyond token budget.[19] |
| `max_attempts: 3` | M/T: overflow rounds, validated minimum 1/cap 10; not summary-call count within an attempt.[19] |
| `abort_on_summary_failure: false` | Q/M: true preserves transcript rather than allowing deterministic middle-dropping handoff.[19] |
| `in_place: true` | T/identity: same session ID with archived generations; false rotates to linked child.[32] |
| `idle_compact_after_seconds: 0` | M/T: disabled; positive value allows time-gap compaction below token trigger.[32] |
| `prepare_ahead: false` | T/M: prepare within 12% below trigger; unused candidate costs, memory-only adoption is fenced.[19] |
| `micro_compact: false` | Q/M/T: absorb oldest unabsorbed assistant/tool exchange each eligible turn.[103] |
| `micro_compact_every_n_turns: 1` | M/T: cadence, minimum 1; more frequent calls/cache changes.[103] |
| `micro_compact_defrag_threshold_tokens: 2000` | Q/T: re-summarize only rolling summary at this size.[103] |
| `proactive_prune_tokens: 0` | M/T/Q: warm no-LLM prune disabled; positive lower trigger can save tokens before semantic compaction.[32] |
| `proactive_prune_min_result_chars: 8000` | Q/T: only bodies meeting size floor are candidates.[32] |
| `proactive_prune_min_reclaim_tokens: 4096` | T: commit hysteresis avoiding tiny repeated cache-prefix breaks.[32] |
| `hygiene_hard_message_limit: 5000` | M/Q: gateway safety trigger and per-request bounded fallback if hygiene cannot land.[20] |
| `hygiene_timeout_seconds: 30` | T/M: gateway summary inactivity budget.[20] |
| `hygiene_total_ceiling_seconds: 600` | T/M: total gateway wait ceiling.[20] |
| `hygiene_max_turn_hold_seconds: 10` | T/M: incoming turn can proceed while a late summary remains fenced.[20] |
| `hygiene_failure_cooldown_seconds: 300` | T/M: first gateway ×1/×3/×9 cooldown rung, capped at one hour.[20] |
| `context_timeout_seconds: 120` | T/M: in-agent inactivity, floored at auxiliary timeout; not total generation time.[32] |
| `context_total_ceiling_seconds: 600` | T/M: pre-commit ceiling; an in-flight store commit is awaited.[32] |
| `codex_app_server_auto: native` | M/Q: `native`, `hermes`, or `off`; off disables only Hermes-initiated auto compaction, not Codex's own.[19] |
| `codex_responses_native: false` | M/Q: opt into eligible OpenAI native checkpoints; local fallback remains armed.[100] |
| `codex_responses_compact_threshold: null` | M: native-only automatic trigger, normally local trigger minus 8,192 tokens or 80% for small triggers.[100] |

#### Hermes auxiliary, plugin, and delegation controls

| Key/group | Effect |
|---|---|
| `auxiliary.compression.provider/model/base_url` | Q/T/M: summary route, quality, price, and availability.[32] |
| `auxiliary.compression.api_key`, `key_env`/`api_key_env`, `api_mode` | M: auth and wire protocol for the summary route.[32] |
| `auxiliary.compression.context_length` | M/Q: feasibility override can lower live trigger to fit the summarizer.[33] |
| `auxiliary.compression.reasoning_effort`, `extra_body` | Q/T/M: explicit `extra_body.reasoning` wins over shorthand.[32] |
| `auxiliary.compression.timeout`, `no_progress_timeout`, `max_concurrency` | T/M: compression request timeout has a 300-second minimum; concurrency/resource control.[32] |
| `auxiliary.compression.fallback_chain[]` | Q/M/T: alternate summary routes with per-entry settings; distinct from main-provider fallback.[32] |
| `auxiliary.stream_only_base_urls` | T/M: aggregate streamed responses for stream-only auxiliary endpoints.[32] |
| `model.context_length` | M/Q: main-window override and downstream threshold/tail calculations.[104] |
| `model.max_tokens` and related legacy output-cap keys | No current effect: current provider docs say these are not read as output-cap controls.[104] |
| `context.engine: compressor` | Q/M: default built-in; named plugins own most policy except `compression.model_thresholds` base contract.[105] |
| `delegation.compression_threshold_tokens: 0` | M/Q: optional child cap, minimum valid 16000; child first brief is pinned.[106] |
| Channel-specific `idle_compact_after_seconds` | M/T: per-channel override/disable under platform channel overrides.[32] |
| `memory.provider` and memory enablement | Q/M: pre-compression evidence/checkpoint behavior and post-commit provider rehydration.[101] |
| `plugins.hook_callback_timeout` | T/M: bounds post-compaction observer/plugin callback work.[107] |
| `prompt_caching.cache_ttl` | T/M: influences cache-edge economics, not summary wording.[19] |

`post_compaction` fires once after a real commit, including summarized, micro, pruned, provider-native, and gateway paths, with counts/kind but not summary text. Use it to notice the loss boundary and re-inject external state through a later prompt-building path rather than treating the callback itself as transcript content.[107]

With `checkpoint_required: true`, no bundled provider in the inspected source advertises the required API v2, so enabling it without a compatible third-party provider blocks compaction. That is a durability/quality choice, not a compression optimization.[101]

### 6.4 Pi coding agent

**Scope:** `@earendil-works/pi-coding-agent` 1.7.0, tag commit `fb0fe823…`.[108]

```mermaid
flowchart TD
    U[Provider usage anchor + estimated newer rows] --> T{Above window-reserve?}
    T -->|No| E[Next executor step]
    T -->|Yes| C[Walk backward to recent-token cut]
    C --> P{Split oversized user span?}
    P -->|No| S[One standalone summary request]
    P -->|Yes| B[History summary + active-turn prefix summary]
    S --> V{Complete text, no tool call?}
    B --> V
    V -->|No| F[Fail or use agent retry policy]
    V -->|Yes| A[Append CompactionEntry]
    A --> R[Project latest summary + retained/later entries]
    R --> E
```

Pi is append-only at the session-tree layer. The next projection contains a system/tool checkpoint, a user-role `<summary>`, entries from `firstKeptEntryId`, and later entries; old entries and abandoned branches remain available.[109] [110]

The default standalone summarizer does **not** receive the normal agent system prompt or coding tools: it receives a fixed summarization system prompt and one user message containing serialized conversation, optional prior summary, and instructions. Tool results are clipped to 2,000 characters and old thinking blocks are omitted; a summary containing a tool call or ending at `length` is rejected.[111] [14]

#### Pi settings

| Key | Default and trade-off |
|---|---|
| `compaction.enabled` | `true`; controls automatic threshold/overflow checks, not manual `/compact`.[112] |
| `compaction.reserveTokens` | `16384`; proactive trigger only, **not** a summary-output reservation.[14] |
| `compaction.keepRecentTokens` | `20000`; approximate recent target, not a turn count.[12] |
| `compaction.modelOverrides` | None; exact case-sensitive `provider/modelId` entries may set reserve and/or recent tokens. Resolution is override → ordinary → built-in.[113] |
| `branchSummary.reserveTokens` | `16384`; branch input budget=`contextWindow - reserve`, independent of compaction overrides.[114] |
| `branchSummary.skipPrompt` | `false`; true defaults to no summary when navigating away, removing that injection opportunity.[112] |
| `defaultThinkingLevel`, model/session thinking controls | Default `medium`; reasoning-capable summary calls inherit the current/resolved level unless `off`.[34] |
| `retry.enabled`, `retry.maxRetries`, `retry.baseDelayMs`, `retry.maxAgentDelayMs` | Defaults `true`, `3`, `2000`, `60000`; apply to transient summary retries, adding reliability and possible latency.[115] |
| User/project settings merge | `~/.pi/agent/settings.json`, recursively overlaid by trusted `<project>/.pi/settings.json`; `/reload` after manual edits.[116] |

Token settings require non-negative safe integers; invalid ordinary values still throw even if a valid active-model override exists. There is no stock dedicated summary model, prompt-template, summary-temperature, summary-output-token, retained-turn-count, per-model auto-enable, or tool-result-truncation setting in this version.[117]

The AI request layer clamps summary output against the model window with its own input estimate and safety margin; that is distinct from `reserveTokens`. After compaction, provider-exact current usage is unknown until a fresh response, so `estimatedTokensAfter` and immediate UI counts must be treated as heuristics.[118] [119]

Manual `/compact [instructions]` aborts active work first and does not resume that turn. For automatic recovery, clients should observe `agent_settled`, because `agent_end` does not prove all follow-up recovery is finished.[21] [120]

`session_before_compact` can cancel or supply a complete result and details; `pi.appendEntry` can store non-LLM custom state, while custom messages deliberately enter model context. AgentSession.compact is the safer high-level API because it handles hooks, abort, persistence, and events.[121] [122]

### 6.5 Codex CLI

**Scope:** latest non-prerelease 0.172.0 at the research cutoff, compared with pinned main `494c43b0…`; release and main match on central dispatch/prompt/threshold behavior, but main-only details are labeled.[123] [124]

```mermaid
flowchart TD
    T[Manual, pre-turn, mid-turn,<br/>optional post-turn, or model switch] --> F{Token-budget reset enabled?}
    F -->|Yes| R[Rebuild window without model summary]
    F -->|No| C{Provider remote_compaction capability}
    C -->|V2| N[Ordinary Responses request + compaction_trigger]
    N --> O[Exactly one encrypted compaction item]
    O --> A[64K selected carryover + opaque item]
    C -->|Unsupported| L[Local prompt on cloned history]
    L --> S[20K recent real-user selection + text summary]
    S --> W[Rebuild current instructions and world state]
    A --> B[Persist replacement/resume metadata]
    W --> B
    R --> B
```

Current Codex native compaction does **not** use Responses `context_management.compact_threshold` or the standalone `/responses/compact` endpoint for its normal path; it appends an explicit `compaction_trigger` to an ordinary Responses request and installs the returned item.[125] [126]

#### Codex direct controls

| Key | Default/effect and trade-off |
|---|---|
| `model_context_window` | Optional CLI-side override capped by catalog `max_context_window`; does not increase the service's true limit.[36] |
| `model_auto_compact_token_limit` | Optional local trigger; model-derived by default and capped at 90% in `total` scope. No documented public "off" value.[127] |
| `model_auto_compact_token_limit_scope` | `total` default or `body_after_prefix`; latter subtracts carried-prefix baseline and reads explicit limit directly, while the 95% hard guard remains.[128] |
| `model_post_turn_compact_threshold_percent` | `0`/off; nonzero allows post-answer compaction and preserves the already completed answer on post-turn failure.[25] |
| `compact_prompt` | Replaces local handoff prompt only; no effect on native V2 or token-budget reset.[36] |
| `experimental_compact_prompt_file` | Nonempty local-prompt file fallback if direct prompt absent.[129] |
| `model` / `--model` | Selects model catalog and compaction identity; compatibility-hash change or downshift under pressure can force previous-model compaction.[25] |
| `model_catalog_json` | Startup-only replacement for windows, thresholds, `comp_hash`, and model defaults; later per-thread reapplication is a no-op.[130] |
| `tool_output_token_limit` | Changes stored tool-output truncation and therefore history/compaction input; not the auto trigger.[36] |
| `model_provider` and `model_providers.<id>.capabilities.remote_compaction` | Built-in OpenAI/Azure Responses default V2; custom Responses may declare `"v2"` or `"unsupported"` for local.[131] |
| Effort/verbosity/service-tier settings | `model_reasoning_effort`, plan effort, `model_reasoning_summary`, `model_verbosity`, `service_tier` carry into requests/windows; no separate compactor effort field.[132] |
| Regenerated-context settings | Instruction, permission, app/collaboration, environment, and project-doc settings affect the rebuilt window rather than native summarization internals.[36] |
| `[history] persistence`, `max_bytes` | Default `save-all`; controls user-prompt history, not rollout/session resumability or Responses storage.[36] |
| `sqlite_home`, `experimental_thread_store={type="local"}` | Local state backend/path controls, not provider compaction policy; removed remote-store endpoint is not a fallback.[36] |
| `codex exec --ephemeral`, resume/fork commands | Ephemeral suppresses rollout files; resume/fork uses Codex's own persisted checkpoint lineage, not Responses `previous_response_id`.[9] |
| `[features] hooks`, PreCompact/PostCompact hooks | Hooks match `manual`/`auto`; pre-stop prevents operation, post-stop occurs after installation and does not roll it back.[133] |

#### Codex feature switches and experimental reset

| Feature key | Default/meaning |
|---|---|
| `features.async_compaction` | `false`, under development; enables speculative native V2, with default threshold 65% of full resolved window when configured.[134] |
| `model_async_compact_threshold_percent` | 1–100 candidate trigger; does not enable async by itself.[135] |
| `features.async_compaction_root_only` | `false`, under development; restricts speculative work to root agents.[136] |
| `features.token_budget` | `false`, under development; replaces local/native summarization with reset and no summary.[137] |
| Token-budget table fields | Supports `enabled`, history-notes extension, context-window metadata as tool output, reminder threshold/template, guidance, fallback prompt, and fallback buffer tokens.[134] |
| `features.context_management.experimental_mode` | `false`; CLI feature gate unrelated to Responses request field of the same name.[138] |
| `features.compaction_image_budget` | `true`, stable; charges retained images during native carryover budgeting.[136] |
| `features.retain_client_tool_outputs` | `true`, stable; honors explicit retention of standalone client tool outputs.[136] |
| `features.retain_client_developer_messages` | `false`, under development; retains client-authored developer messages when enabled.[136] |
| `features.reasoning_effort_override` | `true`, stable; carries/re-baselines trusted effort configuration across windows.[136] |
| Incremental-tools feature flags | Stable current flags preserve/update model-visible tools across context changes.[139] |
| `features.restored_history_prewarm` | `false`, under development; cold-resume warming, not a compaction threshold.[136] |
| `features.remote_compaction_v2` | Removed compatibility key; use provider capability instead.[136] |
| `features.compact_filesystem_context` | `false`, under development, **main-only relative to 0.172.0**; changes regenerated filesystem context, not summary algorithm.[136] |

Local overflow drops the oldest item from its cloned summary input and retries; native instead preflight-trims rewritable tool output and requires exactly one provider compaction item. Background async candidates are rejected after history/model/hash/auth changes, and completed calls still consume usage even if discarded.[23] [135]

Cold resume scans from the newest valid replacement boundary where the resume-metadata contract allows it; incomplete older records can require full replay. Exact crash-atomicity across every filesystem/hardware failure is not established by the reviewed evidence.[140]

### 6.6 OpenClaw

**Scope:** the two current official pages supplied for this guide; no release/tag was established on those pages, so defaults below are rolling documented behavior.[10] [13]

```mermaid
flowchart TD
    T[Usage threshold, byte guard,<br/>manual, or overflow] --> O{Compaction ownership}
    O -->|Native ChatGPT sign-in| V[Streamed Codex V2 checkpoint]
    O -->|Other eligible route| W[Warm ordinary request:<br/>full prefix + summary instruction]
    O -->|Bounded client fallback| B[Sampled text request<br/>max 160K conversation chars]
    O -->|Configured engine/provider| P[Delegate under safeguard]
    W --> Q{Text, no tool, complete?}
    Q -->|No| B
    Q -->|Yes| A
    B --> G{Safeguard quality audit?}
    G -->|Pass or not enabled| A[Persist compaction + recent tail]
    G -->|Correct| R[Bounded corrective request]
    R --> G
    G -->|Exhausted but text exists| D[Commit best effort<br/>qualityDegraded warning]
    V --> A
    P --> A
```

OpenClaw's built-in bounded compactor uses one request for older history, plus one for a split-turn prefix and one per corrective safeguard attempt. The 160,000-character input sampling budget prioritizes newest messages, older user messages, oldest messages, and evenly spaced remaining runs; omitted gaps are explicit. Long ordinary tool results use a 2,000-character beginning/end projection, reduced to 500 for older results under cap pressure.[10]

Warm-request compaction instead uses the current system/tools/request parameters/cache markers and full earlier history with an appended summary item. A tool call, output-limit stop, or no text means nothing is saved and the client compactor runs once. Separate compaction models, registered providers, context-engine ownership, and memory-flush turns do not use the warm request.[10]

#### OpenClaw compaction settings and provider controls

| Key | Documented default/effect |
|---|---|
| `agents.defaults.compaction.enabled` | `true`; false disables proactive threshold and optional maintenance, while overflow recovery and manual `/compact` remain.[13] |
| `agents.defaults.compaction.keepRecentTokens` | `20000`; manual client cut budget; auto may retain less to fit fixed request overhead and reserve.[10] |
| Compaction reserve | Default 20000 for windows at least 80K, capped at one quarter of active window; threshold independently takes the smaller of 85% and window-minus-reserve.[13] |
| `agents.defaults.compaction.model` | Unset/active session model; exact `provider/model-id` or configured alias; override does not inherit fallback chain.[10] |
| `agents.defaults.compaction.thinkingLevel` | `"inherit"` reuses session level; otherwise explicit level is clamped; embedded default follows provider preference falling back to `low`, native local Ollama prefers `off`.[13] |
| `agents.defaults.compaction.maxSummaryChars` | Default 16000; accepted 1000–200000. Larger values increase future replay cost but do not enlarge summarizer input/output or recover old losses.[10] |
| `agents.entries.<id>.compaction.maxSummaryChars` | Optional per-agent override, otherwise inherits default.[10] |
| `agents.defaults.compaction.identifierPolicy` | `"strict"` by default; `"off"` disables exact-identifier retention guidance. Degraded summaries may still lose identifiers.[10] |
| `agents.defaults.compaction.maxActiveTranscriptBytes` | Unset/`0` disables; positive bytes or size string triggers preflight semantic compaction, not raw-byte splitting.[13] |
| `agents.defaults.compaction.midTurnPrecheck.enabled` | `false`; opt-in pressure signal stops oversized submission and routes to tool trimming or compaction.[13] |
| `agents.defaults.compaction.mode` | Docs describe `default` and `safeguard`; registered provider forces `safeguard`. Safeguard disables the competing session-internal proactive scheduler and leaves scheduling to maintenance owner.[13] |
| `agents.defaults.compaction.qualityGuard.enabled` | Safeguard enables audit by default; false skips it. Audit covers structure, pending asks, and exact identifiers but only for built-in summaries.[13] |
| `qualityGuard.maxRetries` | Bounds corrective attempts; the cited docs do not give a numeric default.[13] |
| `agents.defaults.compaction.provider` | Unset means built-in; registered ID delegates summary generation and automatically forces safeguard. Empty/failed provider output falls back to built-in unless caller cancelled.[13] |
| `agents.defaults.compaction.timeoutSeconds` | Bounds manual/active summary work as documented; no numeric default was supplied on the cited pages.[10] |
| `agents.defaults.compaction.notifyUser` | Routine runs are silent by default; true adds status notices. Degraded-summary warnings appear even when false.[10] |
| Model `params.responsesCompactEndpoint` | Public OpenAI Responses and native xAI use compact endpoint for relevant fallback/unfocused manual cases by default; false disables it.[10] |
| Model `params.anthropicServerCompaction` | Eligible direct Anthropic API-key routes can compact inside ordinary requests; false disables that provider path.[10] |

The persisted client summary is followed by a separately budgeted deterministic record of up to 6,000 characters, containing recent user-role excerpts, frequent identifiers, and last assistant replies with credential-shaped redaction; it is replaced rather than re-summarized each pass and can shrink or disappear under prompt pressure.[10]

Native endpoint windows are preserved as a complete provider-selected window, not blindly reduced to OpenClaw's normal recent-user selection. The provider decides what remains, and the full retained context counts toward the next request budget.[10]

Failure is deliberately multi-class. Invalid built-in default-mode automatic output gets one retry while manual reports failure; no generated summary generally preserves original history. Safeguard quality exhaustion can instead commit the best generated candidate with `details.qualityDegraded`, and an automatic summary timeout can commit a deterministic reduction carrying the previous summary and recent/pending context.[10] [13]

That timeout/degraded path is **not lossless**: facts never written into a summary can leave active context permanently, even though raw transcript history remains for explicit retrieval. Orchestrators must therefore inspect degraded flags/outcomes instead of treating every committed compaction as a good summary.[10]

Built-in summarization rejects output-limit truncation, receives text markers rather than original image pixels, and can spend its output budget on reasoning without visible text. The docs recommend supported `thinkingLevel:"off"` or another compaction model in that case; raising model `maxTokens` alone may not overcome the separate reserved allowance.[10]

OpenClaw does not create separate compaction checkpoint snapshot files; context engines may return a successor identity, while the built-in SQLite compactor keeps the current identity. Session pruning is a separate request-local, old-tool-result operation.[10]

### 6.7 OpenHands SDK

**Scope:** current rolling context-condenser guide and architecture page; no release pin was established.[37] [26]

```mermaid
flowchart TD
    E[Append-only event log] --> V[View.from_events]
    V --> C{condense: threshold or request?}
    C -->|No| L[Use view for LLM]
    C -->|Yes| S[Select first events + middle + recent tail]
    S --> M[Condenser LLM summarizes middle]
    M --> D[Create Condensation event<br/>summary, offset, forgotten IDs]
    D --> A[Agent appends event and returns early]
    A --> V2[Next View filters forgotten events<br/>and inserts summary]
    V2 --> L
```

The architecture supplies `CondenserBase`, `RollingCondenser`, `LLMSummarizingCondenser`, `NoOpCondenser`, and `PipelineCondenser`. `NoOp` returns the view unchanged; a pipeline can compose policies such as removal then summarization then truncation.[26]

| Configuration/API | Default/effect and trade-off |
|---|---|
| `LLMSummarizingCondenser(llm=...)` | Dedicated LLM instance for summary; guide example clones main LLM with `usage_id="condenser"`, but callers can choose another model.[37] |
| `max_size` | Default 120 **events**; condensation triggers above this count, not a documented token threshold.[26] |
| `keep_first` | Default 4 events; preserves initial system/user context.[26] |
| Post-condensation target | `max_size//2` total events, default 60; tail length=`target_size-keep_first-1`.[26] |
| `Condensation` fields | `summary`, `summary_offset`, `forgotten_event_ids`, plus inherited event identity/timestamp/source.[26] |
| Automatic trigger | Agent calls condenser each step against the current view.[26] |
| Forced/manual trigger | Add `CondensationRequest`; agent uses this after LLM context-window errors and applications can request it.[26] |
| Custom condenser | Extend `RollingCondenser`/`CondenserBase`, use `NoOpCondenser`, or compose `PipelineCondenser`; policy becomes caller-owned.[37] |

Minimal documented configuration:

```python
condenser = LLMSummarizingCondenser(
    llm=llm.model_copy(update={"usage_id": "condenser"}),
    max_size=10,
    keep_first=2,
)
agent = Agent(llm=llm, tools=tools, condenser=condenser)
```

The example deliberately uses small event counts for demonstration; do not mistake them for production defaults.[37]

The guide advertises up to 2× per-turn API-cost reduction, steadier response time, and equivalent-or-better software-task performance in its linked write-up, but the cited guide does not supply a benchmark sample or confidence intervals; treat this as a project claim, not a universal effect.[37]

**Unknowns on the cited pages:** exact stock summary prompt, summary token/output cap, token-exact post-condensation accounting, summary failure/retry ladder, and detailed previous-summary update rules. The architecture establishes event-view semantics, not those undisclosed internals.[26]

### 6.8 Gemini CLI

**Scope and version separation:** latest release **v0.71.1** (2026-11-24); implementation details use official main commit `60f8082b14ffa7f10b608270232f3f57b5abbec8` (2026-11-25). The inspected comparison found no changes in the classic compressor, client, or core/default configuration files used here, while experimental context management is described separately below.[141] [142]

```mermaid
flowchart TD
    T[Next turn or forced compress] --> H[Advisory PreCompress hook]
    H --> C{Forced or estimate >= ratio × limit?}
    C -->|No| E[Continue unchanged]
    C -->|Yes| P[Pre-pass: budget old function responses<br/>offload oversized content to disk]
    P --> S[Select safe suffix near latest 30% JSON chars]
    S --> M[Call 1: draft XML state snapshot]
    M --> V[Call 2: verify/improve with same alias]
    V --> G{Nonempty and new tokens <= old?}
    G -->|No| F[Keep active history<br/>auto-inflation may latch fallback]
    G -->|Yes| R[Rebuild fresh environment + summary + ack + suffix]
    R --> J[Restart chat and preserve recording/resume data]
```

#### Classic lifecycle, triggers, and counting

With `experimental.contextManagement=false`, normal turns call `tryCompressChat(prompt_id, false)` before model selection; the experimental pipeline skips this classic automatic path, although manual `/compress` still calls the classic service.[143] [27]

The classic predicate is `used >= model.compressionThreshold × tokenLimit(model)` with default `0.5`, using positive `lastPromptTokenCount` when available and otherwise local history-part estimates. The setting requires restart; a remote `CONTEXT_COMPRESSION_THRESHOLD` experiment can supply a fallback when no truthy local value exists, but it is not a documented user setting.[144] [145]

`tokenLimit(model)` is a source lookup: 1,048,576 by default, 256,000 for two Gemma 4 constants, with 65,536 output tokens for enumerated Gemini families. The local estimate is approximately 0.25 token per ASCII character and 1.5 per non-ASCII character, 3,000 per image and 25,800 per PDF; media requests may instead use provider `countTokens`, with local fallback on failure.[146] [147]

The classic fallback estimate does not include system instructions or tool schemas. After replacement, `newTokenCount` covers fresh environment context, summary/acknowledgement, and retained suffix; equality with the old count is accepted, only `newTokenCount > originalTokenCount` is rejected, and this is not a fresh full-provider-count or semantic faithfulness check.[27]

Manual `/compress` bypasses the threshold and automatic failure-suppression path; `/summarize` and `/compact` are aliases. It rejects a concurrent pending invocation, returns `NOOP` for empty history, and exposes no custom preserve-focus argument in the inspected source.[28] [148]

#### Retention and independent output reductions

The classic pre-pass walks newest-to-oldest with a 50,000-estimated-token function-response/inline-data budget; over-budget responses are written to temporary files and replaced by a placeholder/path. When `tools.truncateToolOutputThreshold=40000` by default, truncation keeps the first 20% and last 80% of the allowed characters, while failures to save/truncate retain the original part.[27] [149]

The suffix split aims at roughly the latest 30% by **JSON-serialized character count**, not tokens/messages. Valid cuts are user turns without function responses; actual retention varies around the target and can include everything in the summary when no safe later split exists.[27]

Replacement history is fresh environment context + user-role state snapshot + model acknowledgement `Got it. Thanks for the additional context!` + the truncated retained suffix. There is no fixed final summary/input compression ratio, only measured token non-inflation.[27] [150]

Two other lossy mechanisms can run independently of classic summary compression:

- Older-response collapse protects the newest 3 tool-response turns, caps older response strings at 2,048 bytes, grants retrieval-tool turns a newest-first cumulative 64 KiB exemption, removes older inline binary data, and can start at 256 KiB of total history bytes.[143]
- Tool-output masking protects the newest 50,000 tool-output tokens and latest turn, requires 30,000 prunable tokens, and stores masked content on disk with preview/path markers; remote experiment values can override those numbers.[151] [144]

These 50,000/30,000/3-turn/2 KiB/64 KiB/256 KiB constants and the 70/30 split are source policy, not general user-tunable settings; special retrieval treatment in one collapse pass is not a promise that file output survives every other pass.[27]

#### Summary model, prompt, reasoning, and recurrence

The dedicated system prompt treats history as untrusted data, requests private `<scratchpad>` reasoning and a dense XML `<state_snapshot>`, and requires `overall_goal`, `active_constraints`, `key_knowledge`, `artifact_trail`, `file_system_state`, `recent_actions`, and `task_state`, with approved-plan preservation when applicable.[152]

The first call drafts/updates the snapshot, then a second call sees the same history plus draft and returns an improved snapshot or exact repeat; nonempty verification text replaces the draft, otherwise the draft survives. A later compaction whose input contains `<state_snapshot>` receives an anchor directive to integrate all still-relevant old state, making recurrence an update rather than independent summaries.[27]

| Active family | Compression alias | Default concrete model |
|---|---|---|
| Gemini 3 / 3.1 Pro preview cases | `chat-compression-3-pro` | `gemini-3-pro-preview` [38] |
| Gemini Flash cases | `chat-compression-3-flash` | `gemini-3-flash-preview` [38] |
| Gemini 3.1 Flash Lite | `chat-compression-3.1-flash-lite` | `gemini-3.1-flash-lite` [38] |
| Gemini 2.5 Pro | `chat-compression-2.5-pro` | `gemini-2.5-pro` [38] |
| Explicit Gemini 2.5 Flash / Flash Lite | corresponding 2.5 alias | same model [38] |
| Unmapped/default | `chat-compression-default` | `gemini-3-pro-preview` [38] |

The same alias performs draft and verification. Built-in entries do not declare compaction-specific `thinkingConfig`; custom aliases/overrides may provide generation configuration, but no `/compress` reasoning toggle was found and the main model's thinking level is not proven to carry over.[38] [152]

#### Rehydration, failure, persistence, and hooks

A successful pass restarts chat with new history/resumed data, rebuilding system instruction memory and inserting fresh date, OS, temp/workspace/folder and session-environment context. The old full conversation is not replayed into active model context; `/memory refresh` independently reloads hierarchical instructional memory.[143] [150] [148]

Summary and verification share the utility client and its retry path, with `DEFAULT_MAX_ATTEMPTS=10` per utility call unless model-availability policy differs. Empty final text and inflated output return failures with `newHistory=null`, preserving active history.[153] [154]

Only an **automatic inflated-token** failure sets `hasFailedCompressionAttempt`; later automatic attempts use deterministic function-response truncation rather than another LLM call, while forced manual compression still attempts summarization. Empty-summary failure does not set that flag, API exceptions propagate, successful compaction resets it, and truncation-only fallback does not.[143]

Automatic recording stores raw interactions under `~/.gemini/tmp/<project_hash>/chats/`; successful compression carries recording/resume data across restart, and `/rewind` can reconstruct across compression points. Retention defaults are enabled=true, `maxAge=30d`, `maxCount` unset/unlimited, `minRetention=1d`; `model.maxSessionTurns=-1` is unlimited and a positive turn limit is a stop, not a compaction policy.[155] [156]

`PreCompress` is advisory/asynchronous with `trigger=auto|manual`, cannot block or modify compaction, and fires after empty-history check but **before** the automatic threshold test—so it can fire even for a later `NOOP`. Extensions may package this observer hook, but no prompt/retention mutation strategy API was found.[157] [158]

The classic service is client orchestration over Google GenAI `generateContent` using the CLI's auth/content-generator abstraction; it does not call a separate Gemini compact-session server API.[159] [27]

#### Gemini configuration rows

| Key/input | Verified default and effect |
|---|---|
| `model.compressionThreshold` | `0.5`; classic automatic ratio, restart required.[160] |
| `model.name` / active model | Selects source token limit and family→compression alias mapping; does not guarantee the chat model itself summarizes.[38] |
| `modelConfigs.aliases`, `customAliases`, `customOverrides`, `overrides` | Concrete compressor/model generation customization; custom aliases override built-ins.[160] |
| `tools.truncateToolOutputThreshold` | Default `40000` characters used in disk-backed response truncation; `<=0` disables this truncation and also affects shell/MCP output.[160] |
| `model.summarizeToolOutput` | Unset; optional per-tool token-budget output summarization before later history operations, with shell output the documented supported example.[160] |
| `general.retryFetchErrors` | Default `true`; allows eligible fetch-error retries in summary/verification utility calls.[160] |
| `model.requestTimeoutMs` | Documented `60000`; bounds request waiting/abort-retry timing, not retention semantics.[160] |
| `hooks.PreCompress` | Default `[]`; advisory observer only.[160] |
| `model.maxSessionTurns` | Default `-1`/unlimited; positive value stops requests rather than changing summary retention.[155] |
| `general.sessionRetention.enabled/maxAge/maxCount/minRetention` | `true`, `30d`, unset/unlimited, `1d`; controls recovery-data lifetime, not active history contents.[155] |
| `experimental.contextManagement` and related profile selectors | Default `false`; enabling bypasses classic automatic compression for a different pipeline.[160] |
| `contextManagement.*` | Nested defaults exist in core/schema, but normal CLI forwarding is defective at this revision; do not assume a nested user value changes the normal TUI.[161] [162] |
| Hierarchical `context.fileName`, includes, `/memory refresh` | Change system/environment memory rebuilt after compaction, not the 70/30 split.[150] |
| `ui.compactToolOutput` | Display formatting only, not model-history compaction.[160] |

#### Experimental context management is not the classic 70/30/XML path

The current sidecar generalist profile uses max/retained budgets 150,000/65,000, coalescing 5,000, immediate masking 8,000, immediate distillation 15,000, retained-zone distillation 3,000, and node truncation 4,000; emergency sync snapshots use a 4,000-token state and five-entry recent arc, with async snapshots in the background.[163]

Its snapshot generator uses alias `context-snapshotter` (default `gemini-3-flash-preview` with high thinking) to delta-patch JSON `active_tasks`, `discovered_facts`, `constraints_and_preferences`, and `recent_arc`, validating/merging changes and pruning oldest state to budget; generation failure retains the prior parsed state/targets.[164] [38]

`stressTestProfile` lowers max/retained to 5,000/1,500 and other thresholds; `powerUserProfile` adds normalization/archive stages and more aggressive emergency truncation.[163]

The older `AgentHistoryProvider` fallback instead uses 150,000/40,000 max/retained, normal/recent message caps 2,500/12,000, head ratio 0.25, at most five retained bridge messages, bounded 15-line `<intent_summary>`, and a deterministic truncation note on summary error.[165]

Documented core `contextManagement.*` defaults additionally include distillation max output 10,000 and LLM-summarization threshold 20,000, plus output-masking protect/prunable 50,000/30,000 and `protectLatestTurn=true`; normal CLI only forwards `{enabled: !!profileSelector}`, so these defaults/settings do not prove normal-TUI pass-through works.[145] [161]

**Gemini unknowns:** no semantic losslessness/faithfulness guarantee, deterministic summary ratio, classic compaction-specific output cap, or user knobs for the source retention/collapse constants were established. "Designed to be lossless" in overview prose is aspirational relative to the observed second-model review and non-inflation gate, not proof.[166] [27]

No `contextPercentageThreshold` public setting was found; use `model.compressionThreshold` at this pinned revision. Provider-private summarization/caching and remote experiment behavior remain outside the locally verified algorithm.[143] [27]

### 6.9 Kimi Code

**Scope and version separation:** this chapter is about the official TypeScript `MoonshotAI/kimi-code`, not the archived Python `MoonshotAI/kimi-cli`. Stable is **2.8.1** at commit `62402f173c5a838a1c1f8fa263b637a22486fa39`; main commit `ca5a5c217fa8d971ce7039f565303fffcaacb055` contains pending 2.9/canary recovery changes explicitly separated below.[167] [168]

The stable release and inspected-main commit are pinned independently so stable defaults are never inferred from pending main recovery code.[169] [170]

```mermaid
flowchart TD
    U[Max of full estimate and usage-anchored count] --> T{Ratio OR reserve trigger?}
    T -->|No| E[Execute next step]
    T -->|Yes| P[Stable: pre-shrink history for output reserve]
    P --> S[Current model + current thinking<br/>append compaction instruction]
    S --> V{Complete nonempty text?}
    V -->|No| R[Bounded attempts: overflow 70% / 50% / 35%<br/>stable other failures drop oldest on retry]
    R --> S
    V -->|Yes| H[Selected real user heads/tails + summary]
    H --> D[Append live TODO + recovery footer + continuation]
    D --> I[Carry permitted in-flight user/injection messages]
    I --> J{History generation still valid?}
    J -->|Yes| C[Replace active history; journal remains]
    J -->|No| X[Discard summary except permitted injections]
    C --> E
```

#### Automatic/manual lifecycle, trigger, and token count

Automatic and `manual` sources share the full-compaction service. `/compact [instruction]` supports focus text; while running, TUI requests join the message queue, duplicates are refused, and queued work is skipped if auto-compaction already happened. `POST /api/v1/sessions/{session_id}:compact` also accepts optional `instruction`, returns immediately, emits `compaction.*` events, and can return HTTP `40901` when busy.[171] [172]

At the default trigger/block ratio, checking happens before a step and that step waits; a lower custom ratio can enable `checkAfterStep` and early compaction after a step. Current stable strategy has `maxCompactionPerTurn=Infinity`, with a same-turn token-count latch preventing immediate redundant passes rather than a finite compaction-count cap.[29] [31]

Stable 2.8.1 trigger logic is:

```text
L    = max_input_size when set, otherwise max_context_size
used = token_count_with_pending

compact if used >= L × trigger_ratio              (default 0.85)
        OR reserved > 0 AND reserved < L
           AND used + reserved >= L               (default reserved 50000)
```

`trigger_ratio` is accepted in `0.5–0.99`, `blockRatio=max(triggerRatio,0.85)`, unknown/nonpositive limits disable ratio triggering, and a zero reserve disables only the reserve condition. The source accepts `loop_control.compaction_trigger_ratio` despite its omission from the current config-docs table.[173] [29]

Internally, trigger/budget/overflow logic uses hybrid measured+estimated accounting regardless of the externally displayed `token_counting.strategy`; the default external strategy is also `measured+estimated`, while `measured`/`estimated` and `KIMI_TOKEN_COUNTING_STRATEGY` affect reporting only.[174] [175]

The estimate includes system prompt, non-deferred tool schemas, messages, reasoning, tool names/arguments/descriptions, and JSON tool parameters. Text is `ceil(ASCII chars/4) + non-ASCII chars`, media costs 2,000 each; the service takes the **maximum** of the full local request estimate and latest-assistant-usage anchor plus estimates for later messages.[176] [31]

Observed overflow can lower a model's effective maximum to `floor(0.85 × estimated_failed_request_tokens)` when below configured maximum; generic HTTP 413 enters compaction recovery only when estimated request size is at least 50% of that effective maximum, unlike explicit context-overflow errors.[31]

`models.<alias>.max_context_size` is required and `max_input_size` is an optional preferred per-request cap; examples of 1,048,576 for `kimi-code/k3`, 262,144 for `kimi-for-coding`, and the temporary-provider default 262,144 are configuration examples, not one universal Kimi Code window.[175] [177]

#### Stable summary input/output, retention, and recurrence

Stable summary requests begin with original model-facing history and a final user-role instruction; output cap is `resolvedModel.maxOutputSize` when available, otherwise `min(max_context_size,131072)`, using the current model/requester and current thinking level rather than a separate small compactor.[31]

Before the first request, stable reserves `min(compactionMaxOutputSize,floor(effectiveMax/8))` (or `floor(effectiveMax/8)` without a cap). If input exceeds allowance, it submits a recent slice targeting 85% of input allowance minus system/tool overhead, dropping oldest eligible content rather than guaranteeing full-history coverage.[31]

The normal stable replacement is **not** the last four assistant/tool exchanges, despite legacy constants elsewhere. It contains selected real user head/tail prompts + user-role working summary/recovery footer + system-reminder continuation + permitted in-flight injection messages; ordinary assistant/tool messages in the summarized span leave active context but remain in the journal.[30]

The latest eligible real-user selection is bounded by 20,000 estimated tokens; if more remain, up to 2,000 tokens are reserved for old head prompts and approximately 18,000 for recent tail prompts, with text truncation at boundaries and an elision reminder.[30]

Eligible entries are regular user input and user-invoked skill/plugin slash prompts; injections, shell/system/task/cron/hook/retry messages, and prior compaction summaries are excluded from that verbatim selection. Total replacement size is summary + selected prompts + overhead/injections, with no fixed ratio or guarantee all old requests stay verbatim.[30]

On recurrence, the old summary and preserved prompts are eligible input for a new self-sufficient summary, while previous summaries do not enter the separate real-user selection; the new summary replaces the old rather than forming an unbounded summary prefix chain, and recovery windows accumulate.[31] [30]

#### Summary prompt, reasoning, and rehydration

Stable and inspected-main instruction files are byte-identical. The prompt requests a self-sufficient handoff in the conversation's language without a rigid section template, prioritizing latest intent, at-risk older requests, in-force constraints, exact completed work/results/errors, unknowns, decisions, forward plan/next action, output format, and explicit unverified claims.[178] [179]

It explains that the TODO list will be reattached and event log remains on disk, and says text only/no tools as prompt guidance rather than a separately enforced no-tool API proof. Optional focus is trimmed into an "Optional user instruction" block rather than mandatory priority text.[180]

Current active model reasoning fields and `[thinking] enabled/effort/keep` feed the resolved request, but there is no compaction-only thinking override or model alias. Extraction uses text parts only; thinking-only/empty results and `finishReason=truncated` are failures.[31] [175]

`postProcessSummary()` appends the current live TODO list; the summary prefix warns against redoing work or blindly trusting unverified checks, and a Context Recovery footer points to exact `wire.jsonl` paths/cumulative line ranges for later retrieval rather than automatic full replay.[31] [181]

Current system instructions, tools, project/plugin context, and model profile are supplied outside the compacted array and included in post-compaction estimates. `lastCompactedTokenCount` suppresses same-turn immediate re-compaction at/below the just-produced count and resets per turn.[31]

#### Stable failure behavior and current-main differences

`loop_control.compaction_max_attempts=5` by default (minimum 1) bounds **total requests in one compaction round**, distinct from ordinary `max_attempts_per_step`. Retryable errors use shared backoff within that counter; nonretryable errors fail immediately.[31] [175]

On summary-request overflow, stable reduces recent input to approximately 70%, then 50%, then 35% of prior estimated tokens, dropping older content and leading tool results. Empty/nonfiltered-empty or truncated summaries drop the oldest message before retry; exhaustion throws rather than installing a partial summary.[31]

Ordinary-turn overflow compacts and retries the failed driver; more than three consecutive overflow compactions yields `CONTEXT_OVERFLOW`, with successful steps/turn reset clearing the count. Failed/cancelled compaction keeps current history because replacement occurs only after complete summary/postprocessing/safety checks.[31]

History changes during generation discard the result unless only real-user/injection appends occurred, which are carried after continuation. Replay normalizes an unfinished persisted `fullCompaction.running` phase to cancellation so restart cannot leave a permanently running state.[31]

**Current main/pending canary—not stable 2.8.1:**

- Removes first-request pre-shrinking, sends whole history, and sizes completion to remaining room, which can make a switch to a much smaller window fail after shrink attempts.[182]
- Uses overflow shrinking for window-squeezed truncation; other truncation has no retry, while empty/thinking-only summaries retry the same input instead of dropping oldest.[183]
- Waits for an already running early auto-compaction and retries against current history if its result was discarded for staleness; thinking-aware post-compaction accounting no longer assumes all provider output tokens are visible summary text.[184] [183]
- Gives main's shared requester one underlying attempt per loop iteration while the outer compaction loop enforces the round budget.[183]

#### Persistence, provider behavior, and hooks

Sessions live under `$KIMI_CODE_HOME/sessions/` (default `~/.kimi-code/sessions/`), grouped by working directory; metadata is in `state.json` and event/recovery history in `agents/*/wire.jsonl`. Compaction does not delete the journal, `/undo` cannot cross the last compaction boundary, `/new` starts fresh, `/fork` copies full history, and hand-editing session files can break restoration.[185]

`tui.toml cache_expiry_hint=true` by default can offer manual compaction/new session when resuming or submitting after likely cache expiry; it does not modify the trigger formula.[175]

PreCompact (`manual|auto`) and PostCompact are observer-only, return values are ignored, and failures are fail-open; plugin hooks share observation rather than installing a custom strategy or mutating the summary.[186] [187]

The service is client orchestration across provider types including Kimi, Anthropic, OpenAI, OpenAI Responses, Bedrock, Google GenAI, and Vertex AI. Effective behavior still depends on each provider's limits, usage, output, errors, streaming/reasoning, and tool formatting; no universal native compaction endpoint is required.[31] [177]

#### Kimi Code configuration rows

| Key/input | Stable default and effect |
|---|---|
| `default_model`, `-m`, `/model`, resumed model profile | Selects the current model/requester and thinking resolution used to summarize; no compactor alias.[175] |
| `models.<alias>.max_context_size` | Required total window, minimum 1; used when no `max_input_size`.[175] |
| `models.<alias>.max_input_size` | Optional per-request input cap preferred for trigger, overflow, and ratios.[31] |
| `models.<alias>.max_output_size` | Provider-resolved output cap; docs currently say Anthropic reads it, otherwise summary cap falls back to `min(window,131072)`.[175] |
| `loop_control.reserved_context_size` | Default `50000` in OR-trigger; 0 disables reserve condition, ignored at/above effective limit.[29] |
| `loop_control.compaction_trigger_ratio` | `0.85`, accepted 0.5–0.99; source-supported but omitted from the current docs table.[29] |
| `loop_control.compaction_max_attempts` | Default `5`, minimum 1; total summary-request round budget.[173] |
| `loop_control.max_attempts_per_step` | Default `10`; different budget, with `KIMI_LOOP_MAX_ATTEMPTS_PER_STEP` override and legacy retries alias.[175] |
| `loop_control.max_steps_per_turn` | Unset/0 unlimited; bounds work rather than compaction ratio, with `KIMI_LOOP_MAX_STEPS_PER_TURN` override.[175] |
| `token_counting.strategy` / `KIMI_TOKEN_COUNTING_STRATEGY` | Default `measured+estimated`; changes external reported count only, not internal hybrid trigger/budget logic.[174] |
| `[thinking]`, model reasoning fields, `KIMI_MODEL_THINKING_*` | Affect active compactor reasoning passthrough through profile resolution; no compaction-only override.[188] |
| `KIMI_MODEL_MAX_CONTEXT_SIZE` | Temporary env-defined model context default `262144`.[188] |
| `KIMI_MODEL_MAX_OUTPUT_SIZE` | Temporary env-defined model output cap, with the same Anthropic-only documentation caveat.[188] |
| `/compact <instruction>` / REST `instruction` | Inserts optional focus into both TUI/API variants of the same summary pipeline.[171] [172] |
| PreCompact/PostCompact in config/plugins | Observation only; no summary/retention mutation.[186] |
| `tui.toml cache_expiry_hint` | Default `true`; possibly stale-cache choice prompt, not a threshold control.[175] |
| Model overrides / managed policy | Can constrain context/model/reasoning and which model compacts; resume revalidates stored selection against current policy.[175] |

**Internal, not user knobs:** the 20,000/2,000 user retention split, three overflow-shrink ratios and consecutive-overflow limit, 128 KiB summary cap, 2% completion-estimation margin, 85% observed-overflow factor, and 50% generic-413 recovery cutoff are implementation constants at the pinned versions.[30] [31]

**Kimi Code unknowns:** there is no semantic faithfulness guarantee, fixed summary/input ratio, dedicated compaction-only model/thinking control, user retention-budget control, or public built-in prompt-replacement hook. `/compact <instruction>` is the supported prompt customization for the TypeScript current implementation.[31] [171]

Actual upstream token accounting, reasoning billing, managed-model limits, and provider-side retention remain provider/account-dependent; configured windows and local estimates do not independently prove those hidden behaviors.[31] [177]

## 7. Cross-framework storage, replay, and control comparison

| Framework | What persists | Replay after model/provider change | Control seam |
|---|---|---|---|
| Claude Code | JSONL session plus runtime/disk files; cleanup and opt-in local GC can remove older transcript data.[89] | Latest summary+unsummarized+later messages; no smaller-window fallback model during compaction.[16] | PreCompact, PostCompact, SessionStart(compact), InstructionsLoaded.[4] |
| OpenCode | Original message rows plus checkpoint rows/events and usage.[18] | Local text crosses models; native replays only same provider/model, otherwise older usable checkpoint/original transcript.[93] | V2 compaction/context hooks, events, durable plugin storage.[97] |
| Hermes | Same-ID archived generations by default or legacy child rotation; pruned originals can be archived.[32] | Recompute local policy and reset usage anchors; native checkpoints have issuer eligibility guards.[100] | Context engine, memory checkpoint, post_compaction, prompt rebuild/session retrieval.[105] |
| Pi | Append-only JSONL entry tree; persisted compaction and branch entries survive resume.[109] | Current/resolved model controls later summaries; recorded model/thinking selection is restored on resume.[21] | Before/after/failed compact hooks, custom durable entries/messages, SDK/RPC.[121] |
| Codex | Exact replacement history and rich resume metadata in rollout/session persistence.[139] | Previous-model compaction on compatibility hash/downshift conditions; native provider capability decides protocol.[25] | PreCompact/PostCompact hooks and SessionStart compact/resume/fork context.[133] |
| OpenClaw | Transcript compaction entries and full returned native windows; no separate checkpoint snapshot copies.[10] | Ownership is route/engine-specific; accepted successor identity preserves writer fencing, built-in SQLite keeps identity.[10] | Context engine, registered compaction provider, before/after hooks, degraded flags.[13] |
| OpenHands | Append-only events plus `Condensation`; `View.from_events` filters forgotten IDs and inserts summaries.[26] | The supplied LLM/condenser objects and persisted conversation govern later views; no extra cross-provider checkpoint contract is documented.[37] | Replace/extend condenser or compose a pipeline.[26] |
| Gemini CLI | Session recordings under `~/.gemini/tmp/<project_hash>/chats/` retain raw prompts/responses/tool data; successful compression restarts from generated history without implying raw deletion.[155] | Text summary/retained suffix is client-generated, with active-family compressor aliases on later passes; no provider-opaque checkpoint protocol is called. `/rewind` can reconstruct across compression points from recorded sessions.[156] | Advisory async `PreCompress` only; extensions can package hooks but not rewrite the built-in summary through that seam.[157] |
| Kimi Code | `state.json` and per-agent `wire.jsonl` under `$KIMI_CODE_HOME/sessions/` retain journal history; recovery windows accumulate across compactions.[185] | Plain working summary plus selected real prompts and current runtime context replace active history; saved model is revalidated on resume, while `/undo` cannot cross the last compaction boundary.[185] | Observer-only PreCompact/PostCompact hooks; REST/WebSocket `compaction.*` events; plugin hooks share observation rather than strategy replacement.[186] |

### 7.1 Native-provider flow versus local text flow

```mermaid
sequenceDiagram
    participant H as Agent host
    participant P as Provider
    participant D as Host session store
    H->>P: Current typed window + native compaction request
    P->>P: Provider-owned reduction
    P-->>H: Retained window + opaque/encrypted checkpoint
    H->>H: Validate exactly one item, identity, size
    H->>D: Persist canonical replacement window
    H->>P: Next request: replacement + new items
    Note over H,D: On incompatible model/route,<br/>replay guard may reject the checkpoint
```

Local summarization normally produces inspectable text and is easier to move across models; native compaction hides its policy but can preserve provider-specific reasoning/tool structure. Native does not remove the need to replay the **whole returned window** correctly: OpenClaw and the standalone Responses compact API both emphasize retaining provider-selected items rather than only the opaque blob.[10] [189]

## 8. Repeated compaction: why failures compound

At boundary `t`, the compactor often receives previous checkpoint `M(t-1)`, its retained tail, and newer events `H(t)`, then emits replacement `M(t)`. Anything omitted from `M(t-1)` and no longer present in the active range is unavailable unless an external archive is deliberately queried. Distortion can also enter anew at every boundary.

```mermaid
flowchart TD
    H0[Raw earlier events] --> M1[Compactor 1<br/>omission + distortion]
    M1 --> A1[Executor actions]
    A1 --> H1[New events and changed world]
    M1 --> M2[Compactor 2<br/>updates previous summary]
    H1 --> M2
    M2 --> A2[Further actions]
    A2 --> H2[New events]
    M2 --> M3[Compactor 3]
    H2 --> M3
    E[(External raw/indexed state)] -.Only if queried.-> A1
    E -.Only if queried.-> A2
    M3 --> L[Smaller active context,<br/>not a fidelity guarantee]
```

Several framework implementations explicitly fold old summaries forward: OpenCode consolidates the previous checkpoint and new history, Pi puts the old summary in `<previous-summary>`, Codex local supersedes the previous summary in output, and Hermes updates `_previous_summary`. This avoids unbounded lists of all old summaries but increases dependence on prior generated state.[1] [14] [23]

Gemini CLI explicitly integrates still-relevant prior `<state_snapshot>` state into its next two-call draft/verification cycle, while Kimi Code includes the old summary in new full-history input but replaces rather than accumulates old summary prefixes.[27] [31]

Do not draw a universal monotonic degradation curve. Compact-Bench production means were 15.7% first (n=106), 19.9% second (n=27), 4.9% third (n=6), and 1.8% fourth (n=1), with changing denominators; the later samples are far too small for a general depth law.[7]

A controlled ProgramBench result did show mean missing anti-cheating categories increasing from 0.92 at compaction 1 to 2.65 at 30, but post-28 reliability was sparse and reward hacking began before the first compaction.[39]

### 8.1 Failure-mode map

| Failure | Observable symptom | Design response |
|---|---|---|
| Goal/constraint omission | Agent violates a prohibition or changes deliverable. | Pin a versioned task contract; separate user-authored constraints from generated prose. |
| Evidence omission | Correct-looking decision can no longer be justified; agent refetches. | Preserve evidence pointer plus provenance; archive observations before pruning. |
| Progress-state loss | Completed work reruns or pending work is forgotten. | External action ledger keyed by durable IDs and environment version. |
| Premature commitment | Hypothesis becomes a fact or plan without evidence. | Label `observed/inferred/proposed`; source-judge generated decisions/TODOs. |
| Lost resolution | Rejected approach reopens. | Keep resolved/rejected register with reason and evidence. |
| Distorted next action | Agent confidently performs the wrong operation. | Store next action as orchestrator state, not only summary prose. |
| Fixed-overhead overflow | Compaction cannot shrink system/tools/pending item enough. | Reduce tool schemas/instructions/input or use a larger window; do not loop summaries. |
| Summary output exhaustion | Empty/truncated summary despite large input. | Bound reasoning/output, reject `length`, retry with a suitable model or fail closed. |
| Retry/thrash loop | Repeated costly compactions return equal/larger context. | Progress predicate, per-turn retry caps, cooldown, and no-growth validation. |
| Stale background candidate | Old summary overwrites newer turns or wrong model/session. | Fence by history generation, boundary IDs, model/auth owner, and commit watermark. |
| Native replay mismatch | Opaque item cannot be decoded/replayed after route change. | Bind to provider/model/issuer; fall back to older usable/raw view without discarding effects. |
| Phantom recovery | Archive exists but agent never queries it. | Measure retrieval attempts, hit rate, stale reads, and successful reuse—not archive existence. |

The failure labels and associations are grounded in CompAct-Bench, TRACE, and SJC; the design responses are synthesis informed by their mitigations, not claims that any single framework implements all of them.[5] [190] [191]

## 9. Academic and independent evidence

All central arXiv results below apply to tested models/scaffolds/tasks, not universal laws; the peer-reviewed survey supplies the broader target/mechanism/control framing.[192]

| Study and sample | Main result | Critical caveat |
|---|---|---|
| **CompAct-Bench:** 200 tasks; three continuations per generated summary.[5] | Across 12 compactors at 10% character retention, overall accuracy ranged 46.0–68.5%; critical omission and progress loss were common in failed continuations.[5] | One assigned boundary per trajectory; model-assisted annotation; private 25-task workspace suite; not a repeated-compaction treatment. |
| **Compact-Bench:** 35 repairs, 146 detail sessions/9,330 details, 106 production sessions/224 boundaries.[7] | LLM recurring-detail retention was 5.0–16.0%, versus 79.1% for a bounded mechanical anchor index; literal retention did not ensure repair success.[7] | Small localized coding cohort, one continuation agent/eight-step limit, changing production subsets, literal recurrence is not semantic sufficiency. |
| **Compaction-Friendly benchmarks:** four models in OpenCode, two runs, several research/reimplementation suites.[39] | No method beat self-summary beyond intervals at 160K; full-context JSON offload did not help overall and hurt one tested Codex setup.[39] | Few tasks/runs, one scaffold, some success-conditioned metrics, thresholds far below 1M models' defaults. |
| **ConPACT:** 750 instances per synthetic dataset plus 126 natural SWE constraints; 100-session causal inbox demonstration.[193] | Average injected side-constraint retention was 17%; a separate registry achieved 90.3–95.1% retention and 93.4–96.3% compliance.[193] | Synthetic/stitched injection, LLM judging, single-event compaction does not measure frequency tradeoffs. |
| **SJC:** 90 AppWorld training tasks/667 summaries; tests on 168 AppWorld and 95 OfficeBench tasks with three runs.[191] | Source judging improved Pass3 by 2.1–8.9 percentage points in reported cells; unsupported generated intent was repeatedly regenerated.[191] | One host compressor/two agent models; provenance is not correctness; not every subgroup improved. |
| **TRACE:** 590 boundaries and 4,640 paired rollouts; tests on 168 AppWorld tasks.[190] | Stronger compression increased instability/refetching; preserving the recent raw update reduced next-action divergence.[190] | Prompt optimization used only 12 harmful boundaries; one main benchmark; verifier misses silent state corruption. |
| **Beyond Token Savings:** 65 policies, three open-weight models, 100 SWE issues/40 terminal tasks, nearly 35,000 executions.[194] | Policy rankings changed by primitive/model/task; raising Qwen threshold 10K→20K reduced compactions 4.85→1.15 per attempt and improved tested outcomes.[194] | Smaller ablation subsets, model-specific calibration, time/step caps; tokens omit cache-freshness and recovery-call effects. |
| **ConstraintRot:** 1,323 main-grid episodes.[195] | Pooled single-compaction violations were 30%; an approximately 47-token external rule pin produced 0% main-grid violations across tested models.[195] | Simulated parsed tool calls, not real-world harms; naive pins remained vulnerable to impersonation and implicit rules. |
| **LANTERN:** 94 conversations/1,894 facts and 548 evaluated answers.[196] | Archived/indexed restoration recovered 76.3% base and 78.3% reranked facts; candidate retrieval still missed many facts.[196] | LLM extraction/judging, one dataset/embedding, controlled memory baseline; reranker advantage was not established. |
| **Knowledge-object cascade:** 20 constraints/five seeds and an aggressive synthetic fact corpus.[197] | Correct constraints fell 91%→62%→46% over three compactions; lost rose 0%→37%→53%.[197] | Very aggressive synthetic mechanism demonstration, not ordinary production failure rates. |
| **Context Rot:** BrowseComp/BrowseComp-Plus/xbench, four open models, five repetitions.[198] | More frequent compaction changed the mix of tool calls, premature termination, and no-answer outcomes rather than uniformly improving accuracy.[198] | Search-specific behavior and selected models; terminal labels were model-assisted with a human-agreement audit. |

The most defensible evidence-backed design conclusion is **structural**: preserve a small authoritative control plane, materialize progress in the environment, and add queryable archives rather than requesting a longer prose summary alone. Registry, pinning, mechanical-anchor, and LANTERN results support that direction within their scopes.[193] [195] [196]

## 10. External-state orchestration and mission continuity

Compaction should be invisible to the **mission**, but not to the **context manager**. The orchestrator must own durable identity, constraints, action outcomes, and lineage while allowing each agent to compact its private working context.

```mermaid
flowchart TB
    subgraph CP[Durable orchestration control plane]
        G[Goal and acceptance criteria<br/>version + author + revocation rules]
        C[Constraint registry<br/>scope, provenance, status]
        L[Action/test ledger<br/>idempotency key + environment revision]
        Q[Queue and pending inputs<br/>approval and settled-tool state]
        I[Session/model/provider lineage<br/>checkpoint generation]
    end
    CP --> P[Pre-compaction snapshot and boundary token]
    P --> X[Framework compactor]
    X --> V{Committed result class}
    V -->|Good| R[Rebuild model context]
    V -->|Degraded| W[Warn and restore required state]
    V -->|Failed| O[Preserve old generation; retry/stop]
    A[(Raw transcript archive)] --> P
    E[(Files, repository, application state)] --> R
    CP --> R
    R --> Z[Resume exactly once from current ledger]
```

### 10.1 Minimum orchestrator state

```yaml
mission:
  id: stable-mission-id
  revision: 17
  goal_ref: durable-address
  acceptance_test_refs: [test-1, test-2]
constraints:
  - {id: c-9, author: user, scope: global, status: active, text_ref: c9-ref}
execution:
  next_action_id: act-44
  completed_action_ids: [act-40, act-41, act-42, act-43]
  environment_revision: env-8
  pending_tools: []
compaction:
  session_id: sid-3
  generation: 6
  status: committed_good | committed_degraded | failed | running
  boundary_id: checkpoint-6
  model_provider_identity: current-runtime-key
recovery:
  archive_refs: [turn-archive-5]
  restore_policy: inject-control-plane-then-query-evidence
```

This schema is a design proposal, not a configuration format accepted by the surveyed frameworks. Map its fields to each framework's real events, hooks, storage, and session APIs.

### 10.2 Exactly-once continuation rules

1. **Begin boundary:** fence new writes or record a watermark/generation; capture pending user input and unsettled tool calls.
2. **Externalize before loss:** persist the task contract, active constraints, completed-action IDs, test results, and evidence references before invoking a lossy rewrite.
3. **Identify the producer:** bind background/native work to session, history generation, model/provider/issuer, authentication owner, and workspace revision where applicable.
4. **Classify the outcome:** distinguish no-op, good summary, degraded deterministic trim, native replacement, failed preinstall, and completed-but-interrupted.
5. **Commit atomically at the logical layer:** adopt only if strictly smaller/valid and still on the same generation; never let an old candidate overwrite newer turns.
6. **Rehydrate authoritatively:** inject current constraints, tools, plans, environment revision, and pending input after the boundary instead of hoping the summary remembered them.
7. **Resume from the ledger:** execute the next uncommitted action with an idempotency key; do not replay a tool just because its old observation was summarized away.
8. **Record degradation:** surface a warning and require targeted recovery or user review when the framework reports `qualityDegraded` or equivalent deterministic omission.
9. **Separate agent scopes:** parent compaction must not imply that a child's independent context compacted; Claude subagents make this isolation explicit.[83]
10. **Verify persistence:** read back the new boundary and mission revision before allowing irreversible actions; network success alone is not a committed checkpoint.

External availability is not equivalent to continuity: the Compaction-friendly study found raw JSON offload did not beat self-summary overall, while LANTERN shows indexed retrieval can recover many but not all facts. Track actual retrieval and use.[39] [196]

## 11. Tuning decision trees

Use tuning to change **which failure dominates**, not to maximize token savings.

```mermaid
flowchart TD
    S{Why is compaction needed?} -->|Large old tool output| P[First try output pruning/archive<br/>with minimal reclaim gate]
    S -->|Too many turns| R{Constraint or progress loss?}
    S -->|Single huge pending item/tools| H[Shrink fixed input or change model<br/>compaction cannot remove required bytes]
    R -->|No| T{Cost or latency problem?}
    R -->|Yes| X[Increase raw retention<br/>pin mission/constraint state externally]
    T -->|Compaction pause too long| B[Consider validated background/precompute]
    T -->|Request cost too high| A[Prune first, tune threshold next,<br/>then summary route]
    X --> F{Repeated boundary failures?}
    F -->|Yes| G[Use paired recurrence evaluation<br/>do not keep loosening prompt blindly]
    F -->|No| M[Measure continuation and recovery actions]
    B --> M
    A --> M
```

### 11.1 Symptom-to-knob examples

| Symptom | Framework-specific first move | Why |
|---|---|---|
| Claude resumes with stale project instructions | Put load-bearing rules in root/unscoped instructions or `SessionStart(compact)`; nested/path rules reload on demand.[3] | Rehydration location is more reliable than prose summary recall. |
| OpenCode threshold seems too early | Distinguish `buffer` free room from `keep.tokens`; increase buffer only if earlier compaction is intended, and correct model limits.[18] | The two knobs control when and what, respectively. |
| Hermes configured 50% but fires near 75% | Check the below-512K raise-only floor, input/output reservation, auxiliary ceiling, and absolute cap.[19] | Trigger is derived, not simply `window × threshold`. |
| Pi summary uses much reasoning or truncates | Review current model/thinking level and output clamp; `reserveTokens` is not an output cap.[118] | Distinguish trigger reserve from provider request fitting. |
| Codex `compact_prompt` appears ignored | Check whether provider capability selects native V2 or token-budget reset; prompt affects local only.[36] | Dispatch supersedes prompt configuration. |
| OpenClaw summary has no visible text | Check output allowance/reasoning; use supported `thinkingLevel:"off"` or another compaction model.[10] | Thinking can exhaust the summary allowance. |
| OpenHands triggers too soon despite low token use | Inspect `max_size`, which counts events, and `keep_first`; do not convert it informally to tokens.[26] | Event-count pressure differs from token pressure. |
| Any framework compacts repeatedly without shrinking | Stop retrying: reduce fixed overhead/single item, inspect summary-output failure, and enforce no-progress breakers. | A smaller request must come from removable history; repeated summaries cannot guarantee progress. |

**Conservative order of operations:** correct context metadata → prune bulk observations → protect mission state → choose trigger/retention → choose compactor model/prompt → add background work only after measuring its cache/cost benefit → test repeated boundaries.

## 12. Evaluation protocol

A credible result needs more than summary perplexity, character length, or one final score.

```mermaid
flowchart LR
    B[Same boundary environment] --> PRE[Full-history continuation]
    B --> POST[Compacted continuation]
    POST --> L[Literal/provenance audit]
    POST --> X[Execution continuation]
    PRE --> X
    X --> M[Four outcome cells:<br/>preserved, damaged, rescued, unsolved]
    L --> R1[Constraint, identifier,<br/>rationale and progress metrics]
    M --> R2[Pass1/Pass2/Pass3,<br/>terminal form, blocked/repeat actions]
    POST --> C[Total executor + compactor + retries<br/>cached/fresh tokens, time, archive reads]
    R1 --> D[Report by boundary index and N]
    R2 --> D
    C --> D
```

1. **Create paired boundaries.** Restore identical repository/application state, tools, executor, decoding, user input, and continuation budget for PRE and POST. CompAct, Compact-Bench, and TRACE use variants of this principle.[5] [7] [190]
2. **Test several state locations.** Include evidence only in conversation, materialized environment, raw archive, indexed archive, and no archive.
3. **Cross the factors.** Hold executor constant while changing compactor; then hold compactor/prompt constant while changing executor. Report threshold and depth independently.
4. **Score fidelity.** Exact identifiers, active/revoked constraints, progress state, decision rationale, open/rejected questions, and provenance; do not equate literal retention with sufficient state.
5. **Score execution.** Final success, constraint compliance, valid terminal form, blocked actions, repeated edits/searches, reopened questions, recovery attempts, premature stop, no-answer, budget exhaustion.
6. **Score reliability.** Use paired independent seeds and Pass^k/Pass2/Pass3 alongside mean accuracy; report task transitions, not only net score.
7. **Score full economics.** Executor and summary input/output, cache-read/write freshness, background candidates never installed, judges/corrective attempts, archive reads, wall time, tool steps, and recovery work.
8. **Test recurrence.** Run at least several successive compactions with per-index sample counts; do not fit curves to tiny late-boundary cohorts.
9. **Blind and validate labels.** Human-audit LLM judgments and report sample size, agreement/kappa, class imbalance, and whether failure annotators saw summaries.
10. **Report failures separately.** No-summary failure, timeout fallback, degraded commit, native replay mismatch, candidate staleness, and fixed-overhead overflow are different treatments.
11. **Publish scope.** Framework/version commit, model/provider, actual resolved config, raw/estimated token method, prompt, retention unit, and archive availability.

Minimum result table:

| Configuration | Boundary index / n | Preserved | Damaged | Rescued | Still unsolved | Constraint violation | Pass^3 | Repeated/blocked actions | Total tokens (fresh/cache/summary) | Wall time |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Full-history PRE |  |  |  |  |  |  |  |  |  |  |
| Compacted POST |  |  |  |  |  |  |  |  |  |  |
| Compacted + control plane/archive |  |  |  |  |  |  |  |  |  |  |

Avoid success-conditioned-only comparisons: include attempts and invalid submissions so "retry until valid" does not hide damage or extra work.[39]

## Appendix A. Local installed configuration snapshot

**Local evidence, inspected 2026-12-01:** file-backed configuration and installed source on this machine only. No credentials, environment-secret files, transcripts, or live gateway state were inspected; no services were restarted. Values below are not external-web claims and are not necessarily the current upstream defaults discussed above.

### A.1 Installed versions

| Tool | Installed | Active file-based route | Local compaction state |
|---|---|---|---|
| Hermes | v0.23.5, local `a428f534…` | Two profiles using `moonshotai/Kimi-K3.1-Pro` through `adeo-litellm`. | Built-in compressor, materially different profile thresholds. |
| OpenCode | v2.4.2 | `adeo-litellm/kimi-k3.1-pro`, remote model `moonshotai/Kimi-K3.1-Pro`. | No user compaction override in active JSON. |
| Pi | 1.7.0 | `adeo-litellm/zai-org/GLM-5.3`. | Stock enabled/reserve/retention defaults. |
| Claude Code / Codex CLI | Not found on `PATH`. | Unavailable. | No installed-CLI conclusion. |

### A.2 Hermes profiles

| Setting | Default profile | Herdr controller | Interpretation |
|---|---:|---:|---|
| Provider/per-model context pins | 512000 decimal | 512000 decimal | Not 524288; no 224K pin found. |
| `context.engine` | `compressor` | `compressor` | Built-in engine. |
| `compression.threshold` | **0.85** | **0.50** | Default profile overrides installed 0.50. |
| `threshold_tokens` | `null` | `null` | No absolute cap. |
| `target_ratio` | **0.30** | **0.20** | Both use lean, so legacy arithmetic does not set their normal tail. |
| Tail/protect settings | `lean`, first 3, last 20, min user 1 | Same | At 512000, nominal lean selection is 12800; required anchors can alter final size. |
| Attempts/hygiene | 3; hard 5000 messages | Same | Installed defaults. |
| Idle/prepare/micro | 0/false/false | Same | Opt-in mechanisms off. |
| Abort/checkpoint | false/false | false/false | Deterministic fallback allowed; API-v2 checkpoint not required. |
| Auxiliary compression | Auto route, no model/effort pin; timeout 120 in config | Same | Empty model is not an explicit Kimi summary pin. |
| Delegation cap | 0 | 0 | No child-specific absolute cap. |
| Memory | Enabled, provider `hindsight` | Enabled, provider empty | Do not infer mandatory checkpointing from provider choice. |

The local nominal ratios at 512000 are 435200 for the default profile and 256000 for the controller, before source adjustments such as output reservation or route/auxiliary ceilings; these are calculations, not observed live triggers. No 224000/224K/229376 pin was found in either active profile.

The default profile contains `agent.reasoning_effort: medium` with a CLI "unrecognized key" warning, while installed runtime source still reads it; the controller explicitly pins medium through per-model overrides. Preserve that metadata/runtime discrepancy rather than claiming either that the setting is universally recognized or necessarily ignored.

### A.3 OpenCode and Pi local settings

OpenCode locally declares `limit.context: 524288` and `limit.output: 32000` for its configured models, with a Hindsight plugin but no compaction/reasoning override. This binary 512 Ki-token figure differs from Hermes's decimal 512000, and current upstream defaults must not be inferred from the absence of local JSON keys.

Pi locally declares GLM `contextWindow: 524288`, `maxTokens: 32000`, reasoning enabled, and no `compaction` block or thinking override. Installed stock values produce the strict local predicate `contextTokens > 507904`, approximately 20000 retained recent tokens, and default medium thinking unless an existing session changes the selection.

The inspected Hindsight integrations reset/re-deliver memory after OpenCode/Pi compaction events. That is an auxiliary re-injection path, not evidence of a different compaction model, threshold, or durable raw-history guarantee.

## Appendix B. Source-integrity and common-misstatement checklist

- Do not conflate active context with the transcript, a native encrypted item with a readable summary, or cache-read tokens with zero window pressure.
- Do not turn `reserveTokens`, event counts, characters, bytes, and token retention into one output-budget/depth unit, or promise fixed retained turns from a token budget.
- Do not assume omitted source is recoverable from the next local summary, a background candidate changed live context before commit, or cancellation rolled back a completed boundary.
- Do not infer success from request completion, `agent_end`, silence, or a compact event alone; inspect lifecycle and persisted state, and never mix V1 OpenCode, studied Claude flags, Hermes keys, or Codex settings into one policy.

## Sources

[1] https://github.com/anomalyco/opencode/blob/e2ffc9ea76f246f289aa5ace73da99d6e28d86bf/packages/core/src/session/compaction.ts — compaction — 0. Direct answer: why the orchestrators diverge
[2] https://github.com/NousResearch/hermes-agent/blob/22f3ab3f749d2b33ab465d119113e54e51994c45/agent/context_compressor.py — agent/contextcompressor.py
[3] https://code.claude.com/docs/en/context-window.md — Anthropic, Explore the context window
[4] https://code.claude.com/docs/en/hooks.md — Anthropic, Hooks reference
[5] https://arxiv.org/html/2611.25673v1 — 2611.25673v1 — 0. Direct answer: why the orchestrators diverge
[6] https://arxiv.org/html/2610.31710v1 — 2610.31710v1 — 0. Direct answer: why the orchestrators diverge
[7] https://arxiv.org/html/2610.31710v2 — 2610.31710v2 — 1. Executive mental model
[8] https://code.claude.com/docs/en/prompt-caching.md — Anthropic, How Claude Code uses prompt caching
[9] https://developers.openai.com/codex/cli/reference — Codex CLI commands and flags
[10] https://docs.openclaw.ai/concepts/compaction — compaction — 2. Concept taxonomy
[11] https://github.com/NousResearch/hermes-agent/blob/22f3ab3f749d2b33ab465d119113e54e51994c45/agent/context_compressor_prune.py — agent/contextcompressorprune.py
[12] https://github.com/earendil-works/pi/blob/fb0fe823539f6d04850f6e34748c01f01f212e1f/packages/coding-agent/docs/compaction.md — Official Compaction Reference (triggers, lifecycle, cut rules, entries, hooks, per-model settings)
[13] https://docs.openclaw.ai/reference/session-management-compaction/compaction — compaction — 3. End-to-end anatomy and the post-compaction formula
[14] https://github.com/earendil-works/pi/blob/fb0fe823539f6d04850f6e34748c01f01f212e1f/packages/coding-agent/src/core/compaction/compaction.ts — Core compaction implementation, defaults, accounting, cut logic, prompts, summary generation
[15] https://github.com/anomalyco/opencode/blob/e2ffc9ea76f246f289aa5ace73da99d6e28d86bf/packages/core/src/session/recent-text.ts — recent text — 3.1 Why the cut is not just "keep the last N turns"
[16] https://code.claude.com/docs/en/model-config.md — Anthropic, Model configuration
[17] https://code.claude.com/docs/en/errors.md — Anthropic, Error reference
[18] https://opencode.ai/docs/compaction — compaction — 4. Trigger and retention comparison
[19] https://hermes-agent.nousresearch.com/docs/developer-guide/context-compression-and-caching — Official Context Compression and Caching doc, pinned source
[20] https://github.com/NousResearch/hermes-agent/blob/22f3ab3f749d2b33ab465d119113e54e51994c45/gateway/run_turn_hygiene.py — gateway/runturnhygiene.py
[21] https://github.com/earendil-works/pi/blob/fb0fe823539f6d04850f6e34748c01f01f212e1f/packages/coding-agent/docs/sessions.md — Official Sessions and Context guide
[22] https://github.com/openai/codex/blob/494c43b0c53d946a7e9ea7226116413fa5b74af5/codex-rs/protocol/src/openai_models.rs — Model metadata and 90%/95% calculations
[23] https://github.com/openai/codex/blob/494c43b0c53d946a7e9ea7226116413fa5b74af5/codex-rs/core/src/compact.rs — Local compaction implementation
[24] https://github.com/openai/codex/blob/494c43b0c53d946a7e9ea7226116413fa5b74af5/codex-rs/core/src/compact_remote_v2.rs — Native V2 request collection, retention, and budget
[25] https://github.com/openai/codex/blob/494c43b0c53d946a7e9ea7226116413fa5b74af5/codex-rs/core/src/session/turn.rs — Turn lifecycle and auto compaction
[26] https://docs.openhands.dev/sdk/arch/condenser.md — condenser — 4. Trigger and retention comparison
[27] https://raw.githubusercontent.com/google-gemini/gemini-cli/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/core/src/context/chatCompressionService.ts — Classic ChatCompressionService
[28] https://raw.githubusercontent.com/google-gemini/gemini-cli/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/cli/src/ui/commands/compressCommand.ts — /compress implementation and aliases
[29] https://raw.githubusercontent.com/MoonshotAI/kimi-code/62402f173c5a838a1c1f8fa263b637a22486fa39/packages/agent-core-v2/src/agent/fullCompaction/strategy.ts — Stable trigger/retention strategy and compaction source type
[30] https://raw.githubusercontent.com/MoonshotAI/kimi-code/62402f173c5a838a1c1f8fa263b637a22486fa39/packages/agent-core-v2/src/agent/contextMemory/compactionHandoff.ts — Stable active-context handoff, prompt selection and 20k/2k retention
[31] https://raw.githubusercontent.com/MoonshotAI/kimi-code/62402f173c5a838a1c1f8fa263b637a22486fa39/packages/agent-core-v2/src/agent/fullCompaction/fullCompactionService.ts — Stable compaction service (trigger use, token anchoring, summary request, retry/recovery)
[32] https://hermes-agent.nousresearch.com/docs/user-guide/configuration — Official Configuration doc, pinned source
[33] https://github.com/NousResearch/hermes-agent/blob/22f3ab3f749d2b33ab465d119113e54e51994c45/agent/conversation_compression.py — agent/conversationcompression.py
[34] https://github.com/earendil-works/pi/blob/fb0fe823539f6d04850f6e34748c01f01f212e1f/packages/coding-agent/docs/models.md — Official Models guide: model/thinking selection and model-specific configuration
[35] https://github.com/earendil-works/pi/blob/fb0fe823539f6d04850f6e34748c01f01f212e1f/packages/coding-agent/examples/extensions/custom-compaction.ts — Official custom-compaction extension using another model
[36] https://developers.openai.com/codex/config-reference — Codex configuration reference
[37] https://docs.openhands.dev/sdk/guides/context-condenser — context condenser — 5. Compactor versus executor
[38] https://raw.githubusercontent.com/google-gemini/gemini-cli/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/core/src/config/defaultModelConfigs.ts — Default model aliases and generation settings
[39] https://arxiv.org/html/2610.31778v1 — 2610.31778v1 — 5. Compactor versus executor
[40] https://platform.claude.com/docs/en/build-with-claude/compaction-thinking-blocks — compaction thinking blocks — 5.1 Model and provider variables
[41] https://platform.claude.com/docs/en/build-with-claude/context-windows — context windows — 5.1 Model and provider variables
[42] https://platform.claude.com/docs/en/models/overview — overview — 5.1.1 Exact Claude Opus 5.5 semantics
[43] https://platform.claude.com/docs/en/build-with-claude/effort — effort — 5.1.1 Exact Claude Opus 5.5 semantics
[44] https://platform.claude.com/docs/en/models/opus-5-5/migration-guide — migration guide — 5.1.1 Exact Claude Opus 5.5 semantics
[45] https://platform.claude.com/docs/en/build-with-claude/token-counting — token counting — 5.1.1 Exact Claude Opus 5.5 semantics
[46] https://platform.claude.com/docs/en/build-with-claude/structured-outputs — structured outputs — 5.1.1 Exact Claude Opus 5.5 semantics
[47] https://platform.claude.com/docs/en/build-with-claude/thinking — thinking — 5.1.1 Exact Claude Opus 5.5 semantics
[48] https://platform.claude.com/docs/en/build-with-claude/preserved-thinking — preserved thinking — 5.1.1 Exact Claude Opus 5.5 semantics
[49] https://platform.claude.com/docs/en/build-with-claude/compaction-on-demand — compaction on demand — 5.1.1 Exact Claude Opus 5.5 semantics
[50] https://platform.claude.com/docs/en/build-with-claude/compaction-threshold — compaction threshold — 5.1.1 Exact Claude Opus 5.5 semantics
[51] https://platform.claude.com/docs/en/build-with-claude/compaction — compaction — 5.1.1 Exact Claude Opus 5.5 semantics
[52] https://platform.claude.com/docs/en/build-with-claude/prompt-caching — prompt caching — 5.1.1 Exact Claude Opus 5.5 semantics
[53] https://assets.claude.com/fc1b44717c85dc068bc6ba5024219938094694bd.pdf — fc1b44717c85dc068bc6ba5024219938094694bd.pdf — 5.1.1 Exact Claude Opus 5.5 semantics
[54] https://platform.kimi.ai/docs/guide/kimi-k3-1-pro-quickstart — kimi k3 1 pro quickstart — 5.1.2 Exact Moonshot Kimi K3.1 Pro semantics
[55] https://platform.kimi.ai/docs/api/chat — chat — 5.1.2 Exact Moonshot Kimi K3.1 Pro semantics
[56] https://platform.kimi.ai/docs/api/models-overview — models overview — 5.1.2 Exact Moonshot Kimi K3.1 Pro semantics
[57] https://platform.kimi.ai/docs/guide/use-thinking-models — use thinking models — 5.1.2 Exact Moonshot Kimi K3.1 Pro semantics
[58] https://huggingface.co/moonshotai/Kimi-K3.1-Pro — Kimi K3.1 Pro — 5.1.2 Exact Moonshot Kimi K3.1 Pro semantics
[59] https://arxiv.org/html/2607.24653 — 2607.24653 — 5.1.2 Exact Moonshot Kimi K3.1 Pro semantics
[60] https://platform.kimi.ai/docs/api/messages — messages — 5.1.2 Exact Moonshot Kimi K3.1 Pro semantics
[61] https://platform.kimi.ai/docs/guide/compact-conversation-history — compact conversation history — 5.1.2 Exact Moonshot Kimi K3.1 Pro semantics
[62] https://platform.kimi.ai/docs/guide/context-caching — context caching — 5.1.2 Exact Moonshot Kimi K3.1 Pro semantics
[63] https://platform.kimi.ai/docs/guide/response_format — response format — 5.1.2 Exact Moonshot Kimi K3.1 Pro semantics
[64] https://platform.kimi.ai/docs/openapi.json — openapi — 5.1.2 Exact Moonshot Kimi K3.1 Pro semantics
[65] https://docs.z.ai/guides/llm/glm-5.3 — glm 5.3 — 5.1.3 Full GLM-5.3 versus GLM-5.3 Flash semantics
[66] https://docs.z.ai/guides/overview/concept-param — concept param — 5.1.3 Full GLM-5.3 versus GLM-5.3 Flash semantics
[67] https://docs.z.ai/guides/overview/migrate-to-glm-new — migrate to glm new — 5.1.3 Full GLM-5.3 versus GLM-5.3 Flash semantics
[68] https://docs.z.ai/guides/capabilities/thinking-mode — thinking mode — 5.1.3 Full GLM-5.3 versus GLM-5.3 Flash semantics
[69] https://docs.z.ai/api-reference/llm/chat-completion — chat completion — 5.1.3 Full GLM-5.3 versus GLM-5.3 Flash semantics
[70] https://docs.z.ai/guides/capabilities/cache — cache — 5.1.3 Full GLM-5.3 versus GLM-5.3 Flash semantics
[71] https://docs.z.ai/guides/capabilities/struct-output — struct output — 5.1.3 Full GLM-5.3 versus GLM-5.3 Flash semantics
[72] https://docs.z.ai/api-reference/tools/tokenizer — tokenizer — 5.1.3 Full GLM-5.3 versus GLM-5.3 Flash semantics
[73] https://arxiv.org/html/2607.05378 — 2607.05378 — 5.1.3 Full GLM-5.3 versus GLM-5.3 Flash semantics
[74] https://docs.z.ai/guides/vlm/glm-5.3-flash — glm 5.3 flash — 5.1.3 Full GLM-5.3 versus GLM-5.3 Flash semantics
[75] https://docs.z.ai/openapi.json — openapi — 5.1.3 Full GLM-5.3 versus GLM-5.3 Flash semantics
[76] https://platform.openai.com/docs/api-reference/responses/compact — compact — 5.1.4 Native state is provider-bound, not a universal format
[77] https://platform.openai.com/docs/models/gpt-6.2-astra — gpt 6.2 astra — 5.1.4 Native state is provider-bound, not a universal format
[78] https://platform.openai.com/docs/guides/compaction — compaction — 5.1.4 Native state is provider-bound, not a universal format
[79] https://platform.openai.com/docs/guides/prompt-caching — prompt caching — 5.1.4 Native state is provider-bound, not a universal format
[80] https://arxiv.org/html/2604.14228v3 — Jiacheng Liu, Xiaohan Zhao, Xinyi Shang, Zhiqiang Shen, Dive into Claude Code: The Design Space of Today's and Future AI Agent Systems, arXiv:2604.14228v3
[81] https://code.claude.com/docs/en/skills.md — Anthropic, Extend Claude with skills
[82] https://code.claude.com/docs/en/settings-reference.md — Anthropic, All settings
[83] https://code.claude.com/docs/en/sub-agents.md — Anthropic, Create custom subagents — Auto-compaction
[84] https://code.claude.com/docs/en/how-claude-code-works.md — Anthropic, How Claude Code works — When context fills up
[85] https://code.claude.com/docs/en/memory.md — Anthropic, How Claude remembers your project
[86] https://code.claude.com/docs/en/checkpointing.md — Anthropic, Checkpointing — Rewind and summarize
[87] https://code.claude.com/docs/en/env-vars.md — Anthropic, Environment variables
[88] https://code.claude.com/docs/en/cli-reference.md — Anthropic, CLI reference
[89] https://code.claude.com/docs/en/sessions.md — Anthropic, Manage sessions
[90] https://code.claude.com/docs/en/commands.md — Anthropic, Commands
[91] https://code.claude.com/docs/en/goal.md — Anthropic, Keep Claude working toward a goal
[92] https://github.com/anomalyco/opencode/commit/e2ffc9ea76f246f289aa5ace73da99d6e28d86bf — e2ffc9ea76f246f289aa5ace73da99d6e28d86bf — 6.2 OpenCode V2
[93] https://github.com/anomalyco/opencode/blob/e2ffc9ea76f246f289aa5ace73da99d6e28d86bf/packages/core/src/session/history.ts — history — 6.2 OpenCode V2
[94] https://opencode.ai/docs/config — config — OpenCode settings
[95] https://opencode.ai/docs/models — models — OpenCode settings
[96] https://opencode.ai/docs/providers — providers — OpenCode settings
[97] https://opencode.ai/docs/build/plugins/server — server — OpenCode settings
[98] https://opencode.ai/docs/build/plugins/migrate-v1 — migrate v1 — OpenCode settings
[99] https://opencode.ai/docs/migrate-v1 — migrate v1 — OpenCode settings
[100] https://github.com/NousResearch/hermes-agent/blob/22f3ab3f749d2b33ab465d119113e54e51994c45/agent/native_compaction.py — agent/nativecompaction.py
[101] https://hermes-agent.nousresearch.com/docs/developer-guide/memory-provider-plugin — Memory Provider Plugins, especially Pre-Compress Checkpoints
[102] https://github.com/NousResearch/hermes-agent/blob/22f3ab3f749d2b33ab465d119113e54e51994c45/agent/context_compressor_tail.py — agent/contextcompressortail.py
[103] https://hermes-agent.nousresearch.com/docs/developer-guide/micro-compaction — Micro-compaction
[104] https://hermes-agent.nousresearch.com/docs/integrations/providers — Providers and context/output limits
[105] https://hermes-agent.nousresearch.com/docs/developer-guide/context-engine-plugin — Context Engine Plugins
[106] https://hermes-agent.nousresearch.com/docs/user-guide/features/delegation — Delegation and child trigger cap
[107] https://hermes-agent.nousresearch.com/docs/user-guide/features/hooks — Event Hooks
[108] https://registry.npmjs.org/@earendil-works/pi-coding-agent/1.7.0 — npm 1.7.0 release metadata, package/dependency versions and tarball
[109] https://github.com/earendil-works/pi/blob/fb0fe823539f6d04850f6e34748c01f01f212e1f/packages/coding-agent/docs/session-format.md — Session file format, compaction/checkpoint/branch/custom entries, reconstruction and accounting
[110] https://github.com/earendil-works/pi/blob/fb0fe823539f6d04850f6e34748c01f01f212e1f/packages/coding-agent/src/core/session-manager.ts — SessionManager: append-only persistence, appendCompaction, projection and in-memory/open/continue APIs
[111] https://github.com/earendil-works/pi/blob/fb0fe823539f6d04850f6e34748c01f01f212e1f/packages/coding-agent/src/core/compaction/utils.ts — Shared serialization, reasoning omission, 2,000-character tool-result cap, file tracking, summarizer system prompt
[112] https://github.com/earendil-works/pi/blob/fb0fe823539f6d04850f6e34748c01f01f212e1f/packages/coding-agent/docs/settings.md — Official Settings Reference
[113] https://github.com/earendil-works/pi/blob/fb0fe823539f6d04850f6e34748c01f01f212e1f/packages/coding-agent/src/core/settings-manager.ts — Settings resolution, validation, deep merge and setters
[114] https://github.com/earendil-works/pi/blob/fb0fe823539f6d04850f6e34748c01f01f212e1f/packages/coding-agent/src/core/compaction/branch-summarization.ts — Branch collection, budget, prompt, generation and failure behavior
[115] https://github.com/earendil-works/pi/blob/fb0fe823539f6d04850f6e34748c01f01f212e1f/packages/coding-agent/src/core/settings-defaults.ts — Runtime defaults for compaction, branch summaries and retries
[116] https://github.com/earendil-works/pi/blob/fb0fe823539f6d04850f6e34748c01f01f212e1f/packages/coding-agent/docs/configuration.md — Official Configuration guide: user/project files and system-prompt resources
[117] https://github.com/earendil-works/pi/blob/fb0fe823539f6d04850f6e34748c01f01f212e1f/packages/coding-agent/src/core/settings-schema.ts — Published settings schema; complete direct compaction/branch fields
[118] https://github.com/earendil-works/pi/blob/fb0fe823539f6d04850f6e34748c01f01f212e1f/packages/ai/src/api/simple-options.ts — AI request option construction, model output default/clamp and sampling resolution
[119] https://github.com/earendil-works/pi/blob/fb0fe823539f6d04850f6e34748c01f01f212e1f/packages/coding-agent/docs/rpc-commands.md — RPC commands: compaction results, auto toggle, session statistics
[120] https://github.com/earendil-works/pi/blob/fb0fe823539f6d04850f6e34748c01f01f212e1f/packages/coding-agent/docs/json.md — JSON event stream: compaction, retry and settled semantics
[121] https://github.com/earendil-works/pi/blob/fb0fe823539f6d04850f6e34748c01f01f212e1f/packages/coding-agent/docs/extensions.md — Official Extensions guide: lifecycle, hooks and durable state
[122] https://github.com/earendil-works/pi/blob/fb0fe823539f6d04850f6e34748c01f01f212e1f/packages/coding-agent/docs/sdk.md — Official SDK guide: defaults, authoritative session state, custom services
[123] https://github.com/openai/codex/releases/tag/rust-v0.172.0 — Latest release at research cutoff
[124] https://github.com/openai/codex/commit/3d86e43b075adeba2193ec5c22ac92f55afd82e6 — Latest release at research cutoff
[125] https://github.com/openai/codex/blob/494c43b0c53d946a7e9ea7226116413fa5b74af5/codex-rs/core/src/compact_remote_v2_attempt.rs — Native attempt/request construction
[126] https://developers.openai.com/api/docs/guides/compaction — OpenAI API, Compaction
[127] https://github.com/openai/codex/blob/494c43b0c53d946a7e9ea7226116413fa5b74af5/codex-rs/core/src/session/context_window.rs — Context-window threshold status and carried-prefix baseline
[128] https://github.com/openai/codex/blob/494c43b0c53d946a7e9ea7226116413fa5b74af5/codex-rs/core/src/state/auto_compact_window.rs — Context-window threshold status and carried-prefix baseline
[129] https://github.com/openai/codex/blob/494c43b0c53d946a7e9ea7226116413fa5b74af5/codex-rs/core/config.schema.json — Generated config schema, TOML fields, config application, and fixed defaults at pinned main
[130] https://github.com/openai/codex/blob/494c43b0c53d946a7e9ea7226116413fa5b74af5/codex-rs/models-manager/src/model_info.rs — Catalog override application
[131] https://github.com/openai/codex/blob/494c43b0c53d946a7e9ea7226116413fa5b74af5/codex-rs/model-provider-info/src/capabilities.rs — Serializable provider capability overrides
[132] https://github.com/openai/codex/blob/494c43b0c53d946a7e9ea7226116413fa5b74af5/codex-rs/core/src/session/reasoning_effort.rs — Compaction effort and configuration-update baseline
[133] https://developers.openai.com/codex/hooks — Official lifecycle-hooks documentation
[134] https://github.com/openai/codex/blob/494c43b0c53d946a7e9ea7226116413fa5b74af5/codex-rs/features/src/feature_configs.rs — Async/token-budget config shapes
[135] https://github.com/openai/codex/blob/494c43b0c53d946a7e9ea7226116413fa5b74af5/codex-rs/core/src/session/async_compaction.rs — Async compaction state and lifecycle
[136] https://github.com/openai/codex/blob/494c43b0c53d946a7e9ea7226116413fa5b74af5/codex-rs/features/src/lib.rs — Feature keys, defaults, and maturity
[137] https://github.com/openai/codex/blob/494c43b0c53d946a7e9ea7226116413fa5b74af5/codex-rs/core/src/compact_token_budget.rs — Token-budget reset implementation
[138] https://github.com/openai/codex/blob/494c43b0c53d946a7e9ea7226116413fa5b74af5/codex-rs/core/src/session/token_budget.rs — Experimental activation, model defaults, reminders, fallback
[139] https://github.com/openai/codex/blob/494c43b0c53d946a7e9ea7226116413fa5b74af5/codex-rs/core/src/session/mod.rs — Persisted compaction checkpoint, recomputation, and history token accounting
[140] https://github.com/openai/codex/blob/494c43b0c53d946a7e9ea7226116413fa5b74af5/codex-rs/rollout/src/model_context.rs — Bounded model-context reconstruction
[141] https://github.com/google-gemini/gemini-cli/releases/tag/v0.71.1 — Latest release
[142] https://github.com/google-gemini/gemini-cli/compare/v0.71.1...60f8082b14ffa7f10b608270232f3f57b5abbec8 — Stable-to-inspected-main comparison
[143] https://raw.githubusercontent.com/google-gemini/gemini-cli/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/core/src/core/client.ts — GeminiClient automatic path, failure latch, masking, restart/resume
[144] https://raw.githubusercontent.com/google-gemini/gemini-cli/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/core/src/config/config.ts — Core configuration, compression and masking experiment resolution
[145] https://raw.githubusercontent.com/google-gemini/gemini-cli/60f8082b14ffa7f10b608270232f3f57b5abbec8/schemas/settings.schema.json — Normal CLI settings.json schema (only compressionThreshold, nested context defaults)
[146] https://raw.githubusercontent.com/google-gemini/gemini-cli/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/core/src/core/tokenLimits.ts — Context-window lookup
[147] https://raw.githubusercontent.com/google-gemini/gemini-cli/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/core/src/utils/tokenCalculation.ts — Token estimator and countTokens fallback
[148] https://geminicli.com/docs/reference/commands — Official command reference (/compress, memory, resume)
[149] https://raw.githubusercontent.com/google-gemini/gemini-cli/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/core/src/utils/fileUtils.ts — Tool-output file persistence and 20/80 truncation formatter
[150] https://raw.githubusercontent.com/google-gemini/gemini-cli/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/core/src/utils/environmentContext.ts — Environment history construction
[151] https://raw.githubusercontent.com/google-gemini/gemini-cli/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/core/src/context/toolOutputMaskingService.ts — Tool-output masking constants and implementation
[152] https://raw.githubusercontent.com/google-gemini/gemini-cli/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/core/src/prompts/snippets.ts — Compression/prompt snippets and approved-plan addition
[153] https://raw.githubusercontent.com/google-gemini/gemini-cli/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/core/src/core/baseLlmClient.ts — Utility model request retry behavior
[154] https://raw.githubusercontent.com/google-gemini/gemini-cli/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/core/src/utils/retry.ts — Retry defaults (DEFAULTMAXATTEMPTS = 10)
[155] https://raw.githubusercontent.com/google-gemini/gemini-cli/60f8082b14ffa7f10b608270232f3f57b5abbec8/docs/cli/session-management.md — Session management/persistence/retention/turn limits
[156] https://raw.githubusercontent.com/google-gemini/gemini-cli/60f8082b14ffa7f10b608270232f3f57b5abbec8/docs/cli/rewind.md — Rewind across compression points
[157] https://geminicli.com/docs/hooks/reference — Hook reference (PreCompress)
[158] https://raw.githubusercontent.com/google-gemini/gemini-cli/60f8082b14ffa7f10b608270232f3f57b5abbec8/docs/extensions/index.md — Extensions can package hooks
[159] https://raw.githubusercontent.com/google-gemini/gemini-cli/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/core/src/core/contentGenerator.ts — Google GenAI content-generator auth/provider modes
[160] https://raw.githubusercontent.com/google-gemini/gemini-cli/60f8082b14ffa7f10b608270232f3f57b5abbec8/docs/reference/configuration.md — Settings/configuration reference
[161] https://raw.githubusercontent.com/google-gemini/gemini-cli/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/cli/src/config/config.ts — Normal CLI profile selection/pass-through
[162] https://github.com/google-gemini/gemini-cli/issues/29985 — Official open issue confirming nested-context pass-through defect
[163] https://raw.githubusercontent.com/google-gemini/gemini-cli/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/core/src/context/config/profiles.ts — Experimental generalist/stress/power-user sidecar profiles
[164] https://raw.githubusercontent.com/google-gemini/gemini-cli/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/core/src/context/utils/snapshotGenerator.ts — Experimental JSON snapshot generation, model, merge, pruning and fallback
[165] https://raw.githubusercontent.com/google-gemini/gemini-cli/60f8082b14ffa7f10b608270232f3f57b5abbec8/packages/core/src/context/agentHistoryProvider.ts — Fallback AgentHistoryProvider
[166] https://raw.githubusercontent.com/google-gemini/gemini-cli/60f8082b14ffa7f10b608270232f3f57b5abbec8/docs/core/index.md — Core overview claiming compression is designed to be lossless
[167] https://github.com/MoonshotAI/kimi-code — Current official repository
[168] https://github.com/MoonshotAI/kimi-cli — Archived Python repo notice (project disambiguation)
[169] https://github.com/MoonshotAI/kimi-code/releases/tag/%40moonshot-ai%2Fkimi-code%402.8.1 — Stable 2.8.1 release and current inspected commit
[170] https://github.com/MoonshotAI/kimi-code/commit/ca5a5c217fa8d971ce7039f565303fffcaacb055 — Stable 2.8.1 release and current inspected commit
[171] https://moonshotai.github.io/kimi-code/en/reference/slash-commands — Official slash-command semantics and queue behavior
[172] https://www.kimi.com/code/docs/en/kimi-code-cli/reference/server-api.html — Official local server REST/WebSocket compaction contract
[173] https://raw.githubusercontent.com/MoonshotAI/kimi-code/62402f173c5a838a1c1f8fa263b637a22486fa39/packages/agent-core-v2/src/agent/loop/configSection.ts — Loop-control schema and environment bindings
[174] https://raw.githubusercontent.com/MoonshotAI/kimi-code/62402f173c5a838a1c1f8fa263b637a22486fa39/packages/agent-core-v2/src/session/tokenCounting/sessionTokenCountingService.ts — Internal token-counting service strategy and request-size accounting
[175] https://raw.githubusercontent.com/MoonshotAI/kimi-code/62402f173c5a838a1c1f8fa263b637a22486fa39/docs/en/configuration/config-files.md — Official config files/models/loop control/token accounting/TUI hints
[176] https://raw.githubusercontent.com/MoonshotAI/kimi-code/62402f173c5a838a1c1f8fa263b637a22486fa39/packages/agent-core-v2/src/llm-adapter/contract/tokens.ts — Text/media/tool token estimators
[177] https://www.kimi.com/code/docs/en/kimi-code-cli/configuration/providers.html — Provider and environment-variable model controls
[178] https://raw.githubusercontent.com/MoonshotAI/kimi-code/62402f173c5a838a1c1f8fa263b637a22486fa39/packages/agent-core-v2/src/agent/fullCompaction/compaction-instruction.md — Complete compaction instruction at stable and inspected main (verified byte-identical)
[179] https://raw.githubusercontent.com/MoonshotAI/kimi-code/ca5a5c217fa8d971ce7039f565303fffcaacb055/packages/agent-core-v2/src/agent/fullCompaction/compaction-instruction.md — Complete compaction instruction at stable and inspected main (verified byte-identical)
[180] https://raw.githubusercontent.com/MoonshotAI/kimi-code/62402f173c5a838a1c1f8fa263b637a22486fa39/packages/agent-core-v2/src/agent/fullCompaction/compactionInstruction.ts — Optional custom-instruction interpolation
[181] https://raw.githubusercontent.com/MoonshotAI/kimi-code/62402f173c5a838a1c1f8fa263b637a22486fa39/packages/agent-core-v2/src/agent/fullCompaction/context-recovery-footer.md — Event-log recovery footer
[182] https://raw.githubusercontent.com/MoonshotAI/kimi-code/ca5a5c217fa8d971ce7039f565303fffcaacb055/.changeset/compaction-drop-preshrink-runtime.md — Pending no-pre-shrink/truncation/empty-response changes
[183] https://raw.githubusercontent.com/MoonshotAI/kimi-code/ca5a5c217fa8d971ce7039f565303fffcaacb055/packages/agent-core-v2/src/agent/fullCompaction/fullCompactionService.ts — Current-main compaction service and thinking-aware output accounting
[184] https://raw.githubusercontent.com/MoonshotAI/kimi-code/ca5a5c217fa8d971ce7039f565303fffcaacb055/.changeset/early-auto-compaction-runtime.md — Pending early-auto-compaction wait/retry change
[185] https://www.kimi.com/code/docs/en/kimi-code-cli/guides/sessions — Official sessions, storage, resume, context and fork docs
[186] https://raw.githubusercontent.com/MoonshotAI/kimi-code/62402f173c5a838a1c1f8fa263b637a22486fa39/docs/en/customization/hooks.md — Official PreCompact/PostCompact observer hooks and fail-open behavior
[187] https://raw.githubusercontent.com/MoonshotAI/kimi-code/62402f173c5a838a1c1f8fa263b637a22486fa39/docs/en/customization/plugins.md — Plugins' shared hook mechanism
[188] https://www.kimi.com/code/docs/en/kimi-code-cli/configuration/env-vars — Provider and environment-variable model controls
[189] https://developers.openai.com/api/reference/resources/responses/methods/compact — OpenAI API reference, Compact conversation
[190] https://arxiv.org/html/2608.06503v2 — 2608.06503v2 — 8.1 Failure-mode map
[191] https://arxiv.org/html/2610.20927v1 — 2610.20927v1 — 8.1 Failure-mode map
[192] https://aclanthology.org/2026.emnlp-main.2396 — 2026.emnlp main.2396 — 9. Academic and independent evidence
[193] https://arxiv.org/html/2608.11242v2 — 2608.11242v2 — 9. Academic and independent evidence
[194] https://arxiv.org/html/2609.32961v1 — 2609.32961v1 — 9. Academic and independent evidence
[195] https://arxiv.org/html/2606.22528v2 — 2606.22528v2 — 9. Academic and independent evidence
[196] https://arxiv.org/html/2606.05182v1 — 2606.05182v1 — 9. Academic and independent evidence
[197] https://arxiv.org/html/2603.17781v1 — 2603.17781v1 — 9. Academic and independent evidence
[198] https://arxiv.org/html/2606.29718v1 — 2606.29718v1 — 9. Academic and independent evidence
