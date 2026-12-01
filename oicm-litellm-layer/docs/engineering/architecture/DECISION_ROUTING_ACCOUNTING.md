# Unified routing and LiteLLM accounting contract

Source review: 2026-12-01. External LiteLLM checkout at `a88b2ed3e1f5935eb92087f8c7b65db24f0ac3a1`; PINS routers pinned v0.4.0. No deployed code or secret credentials changed/read here.

## Supported public contract

```http
POST https://litellm.ecouncil.ae/v1/chat/completions
Authorization: Bearer <caller's LiteLLM virtual key>
x-litellm-trace-id: <new UUID per request>
x-litellm-session-id: <stable conversation/task UUID>
```

```json
{"model": "adeo/auto", "messages": [{"role":"user", "content":"..."}]}
```

Explicit high quality = same endpoint/body, but `model: adeo/deepthink`.
`adeo/deepthink` remains both selectable promotion target and directly callable public choice.

**Correcting the topology:** `adeo/auto` is now the one automatic entrypoint, not independent client-facing Switchyard and vLLM SR alternatives. Select the engine transparently in one non-generating coordinator:

| Request type | Engine |
|---|---|
| Simple/one inference batch OCR | vLLM SR selection → **one leaf** completion |
| Agentic multi-turn task/tool continuation | Switchyard per-turn stage routing |
| Complex multimodal OCR / hard one-shot | Promotion to vLLM SR Fusion |
| Explicit deepthink | Directly call vLLM SR Fusion, bypass selection |
| Individual Switchyard later-turn escalation | New internal Fusion child call |

Prefer `x-initiator: user|agent` or real task/tool history and registered task/session flags, not just number of messages: **multi-turn history is not necessarily a background batch task** but one ongoing agent conversation, your multi-turn criterion. Mapping those modes consistently requires a classifier/coordinator; engines alone don't understand this user-facing contract.

**Fusion promotion is a new internal request before the final response starts** — you cannot stream halfway through one model and swap that response into Fusion. That holds for user image/OCR promotion and agent-turn-to-deepthink.

## Topology — no route loops

```mermaid
flowchart TD
    C[Client virtual key] --> G[LiteLLM auth + per-key spend ledger]
    G -->|"model: adeo/auto"| CO[Tier coordinator]
    G -->|"model: adeo/deepthink"| F[SR Fusion / Micro-Agent]
    CO -->|"simple"| SR[vLLM SR selection only]
    CO -->|"multi-step / agent tool continuation"| SY[Switchyard]
    CO -->|"hard one-shot including multi-image OCR"| F
    SY -->|"turn escalation, as Fusion target"| F
    SR --> L[Concrete leaf inference]
    SY --> L
    F --> P[Concrete leaf panel + judges + synthesis]
```

Inside SR and Switchyard every model alias is **concrete**, e.g. `GLM-5.3`, `DeepSeek-V4.1-Flash`, `Kimi-K3.1-Pro`. Never `adeo/auto`, `vllm-sr/auto`, `vllm-sr/fusion`, or `adeo/deepthink` as a helper/panel/judge, except explicit promotion target.

Single-turn request via Switchyard configured `type = "auto"` **does not** automatically select vLLM SR: it defaults efficient-first with no classifier. If you intend one endpoint both modes, genuine tier coordinator (service/plugin) must make the mode choice before invoking either.

Deploy coordinator near LiteLLM; no user pay-token for model selection. Router services can use interservice transport credentials, but **leaf inference must be authenticated as the original caller or managed caller-derived virtual key**.

## The source-verified accounting rule that changes the launch plan

If the public custom adapter reports $\sum_iC_i$ response cost, while each child inference authenticates the same key,

$$caller\ total = \sum_iC_i + \left(\sum_iC_i\right) = 2\sum_iC_i.$$

**So do not manufacture a second direct parent charge when child charges already belong to the caller.**

Two supported patterns:

### A. Simple path best-practice: in-process pre-routing, one billed lifecycle

vLLM SR returns a model decision; LiteLLM invokes selected concrete deployment once. No external SR responds to user as generic provider because its returning `model`/usage/cost won't be per-stage coherent. LiteLLM's native auto-router shows exact mechanism:

- pre-routing selection `router.py:14985-15068;15544-15678`;
- requested **public model group preserved** `router.py:4310-4340`;
- actual backend/model id metadata `router.py:4478-4531`;
- marker itself not billed as another independent inference cost `router.py:11427-11445`.

Should have an adapter to call external vLLM SR selection handler that returns concrete model — native LiteLLM `auto_router` semantic selection is its own local SemanticRouter, NOT vLLM SR's existing external inference endpoint. `router_settings.plugins` filters candidates but cannot replace whole external router service. Built-in SDK child metadata utilities support identity forwarding but do **not** automatically group independent external HTTP callbacks into one parent charge.

### B. External agent/Fusion: zero-cost façade + real child accounting

- public router facade is an authenticated **configured pass-through endpoint** with `cost_per_request: 0.0` (or intentionally zero-priced scoped CustomLLM role, **test it**).
- every downstream selected/panel/judge helper goes to concrete model on same gateway using real caller/internal-derived key restricted to internal concrete aliases.
- standard every child spend row carries real model deployment ID, `model`, prompt/completion tokens, actual model rates and keyed user/team spend, unaffected by public zero markup.

```text
Facade record for orchestration: $0
Panel A: normal price × usage to actual key ✓
Panel B: normal price × usage to actual key ✓
    ... judge + synthesis ...
Caller key total = exactly sum(children)
Per-model cost breakdown = exactly group(children,model_id/model)
```

The façade's pass-through `cost_per_request=0.0` is genuine parent price. Its usage-request lifecycle still records auth/caller, but **do not forward vendor header `x-litellm-response-cost` into it**: existing `apply_upstream_reported_usage` overrides this with supplied sum (proxy/pass_through_endpoints/upstream_usage_headers.py:87-126). Strip/ignore untrusted client totals. Equivalent ordinary model provider requires CustomLLM zero-before-response assignment, because generic `openai`/`hosted_vllm` reflects headers but doesn't promote them to charge. Explicitly avoid `CustomLLM` returning synthetic billed-total followed by normal child charges.

**Critical:** do this pass-through route only with deliberate managed model/public entrypoint mapping. Verify exact header/provider auth mapping needed using the deployed checkout configuration — raw passthrough alias may not preserve ordinary `model_group` accounting metadata. Alternative parent does not blindly infer id from body; coordinator stores request trace, delivers public display model, logs consistent `entrypoint_model`.

### Related-observation costs are not free
Native internal-origin metadata preserves token/spend deductions; it only excludes child calls from client-facing request counts and some rollups. It does not create a parent/child transaction or global task budget. Ordinary local alias admission still applies per HTTP child. A master/service key on every child would attribute usage to that service account and is not acceptable for per-user totals.
- `disable_spend_logs` — key/user/team updates still run (db writer L717–752).
- `disable_spend_updates` — process-wide removal of logs and charges; not per-request logging-only behavior (`proxy/utils.py:8462–8474`).
- `internal_call_origin` — preserves child cost/tokens and suppresses caller-request counts; it is not a debit-owner switch (`internal_call_metadata.py:158–183`; db writer L3071–3129).
- keep physical child `model_group` — deployment configuration determines it; use shared trace/session and a trusted `adeo_entrypoint` audit tag to identify automatic routing.
- global `disable_spend_updates` is not log-and-audit-only behavior and is hazardous to toggle for selected traffic.


### Pass-through public endpoint

```yaml
 existingProxyConfig:
   general_settings:
     pass_through_endpoints:
       - path: /v1/chat/completions
         target: http://adeo-orchestrator.internal/v1/chat/completions
         cost_per_request: 0.0
         forward_headers: true
```

The shared `/v1/chat/completions` passthrough path has one configured target that must internally branch `adeo/auto` versus `adeo/deepthink`. This is conceptual: raw passthrough does not retain ordinary deployment `model_group`. Use a small authenticated custom proxy/provider with explicit per-request roles if dashboard/log-group fidelity is needed. For an ordinary model deployment choose a **dedicated zero-price custom `CustomLLM` façade role** and verify zero is enforced before any upstream header might reintroduce a charge. Test the exact integration rather than assuming `api_base` fields help bill children.


### Leaf model examples

```yaml
model_list:
  - model_name: zai-org/GLM-5.3
    litellm_params:
      model: hosted_vllm/zai-org/GLM-5.3
      api_base: os.environ/GLM53_UPSTREAM_URL
      api_key: os.environ/GLM53_UPSTREAM_API_KEY
  - model_name: deepseek-ai/DeepSeek-V4.1-Flash
    litellm_params:
      model: hosted_vllm/deepseek-ai/DeepSeek-V4.1-Flash
      api_base: os.environ/DEEPSEEK_UPSTREAM_URL
      api_key: os.environ/DEEPSEEK_UPSTREAM_API_KEY
  - model_name: moonshotai/Kimi-K3.1-Pro
    litellm_params:
      model: hosted_vllm/moonshotai/Kimi-K3.1-Pro
      api_base: os.environ/KIMI31_UPSTREAM_URL
      api_key: os.environ/KIMI31_UPSTREAM_API_KEY
litellm_settings:
  request_correlation_in_logs: true
```

Each child retains its actual current per-token cost-map rates. It's an ordinary concrete path. `model_info.id` is deployment uid, not selected user model. No `base_model` gives uniform needed pricing decomposition. Derived-key maps leaves allowed naturally from known physical leaf route ids; uncalled expensive paths never expose unauthorized clients via public auto.

### Switchyard targets

Switchyard can use `api_key_env` service credentials (would attribute to shared service identity) or `forward_auth = true`. For proper end-user identity forward the *caller-derived* leaf inference key, not public coordinator one. Its `id`s are exact leaf models (each single deployment for exact price). Enforced `x-switchyard-session-id` task = `x-litellm-session-id` conversation. Supply separate turn id. Only fallback_client passes broad upstream headers but no routing; don't designate it a route fallback for unknown models.

### SR direct/simple vs Fusion

For direct simple, configure/compile decision-only adapter: obtain eligible physical-model decision and feed into **one** LiteLLM completion route. Not selecting through one public alias whose server both decides and again serves through another external loop. The SR normal no-llm-cost selection mode can be mapped to return selected concrete model; it must not call Fusion as a fallback just because the direct task is complex — coordinator controls that promotion.

For Fusion `adeo/deepthink`: non-stream initially. Return model body `"adeo/deepthink"` to client as a virtual recipe label only and aggregate text from SR, but physical child calls happen as usual. Junction `Fusion` trace/model names are not actual per-stage tokens/cost; don't depend on aggregating top-level numbers.

## Correlation and reporting — exact child breakdown

Forward these identifiers on every physical inference, analysis and judge call:

```text
x-litellm-trace-id: the new request UUID
x-litellm-session-id: stable task/conversation UUID
x-switchyard-session-id: task/conversation UUID
x-switchyard-turn-id: unique turn UUID
```

`request_correlation_in_logs: true` allows independent trace/session field selection in logger (sdk logging L7022-7055); coordinator itself still forwards both — flag doesn't propagate anything. `x-litellm-trace-id` initially upstream precedence is explicit `trace` or session if one (`litellm_pre_call_utils.py:817-839`), child capture both. `_get_chain_id` can collapse ID early; outer callback get state and forward two fields appropriately.

Use keyed children spend records for actual money per model and tokens; report:

| Trace | stage | model_group | model_id/model | prompt/completion tokens | price | source |
|---|---|---|---|---|---|---|
| request | public façade | `adeo/auto` | virtual | optional aggregate only | 0 | orchestration |
| request | panel A | `adeo/deepthink` audit tag | concrete model A | actual | actual | child LiteLLM key |
| request | judge | `adeo/deepthink` | concrete model B | actual | actual | child LiteLLM key |
| request | final synthesis | `adeo/deepthink` | concrete model C | actual | actual | child LiteLLM key |
| request | direct simple native | `adeo/auto` | actual model X | actual | actual | one lifecycle |

These record distinct views of the same expenditure, not additive charges: zero-price facade is orchestration; child rows are invoice details. Single physical group values remain for the direct child as LiteLLM assigns them and user-facing entrypoint (such as `adeo/auto`) is recorded as separate trusted audit metadata.

Standard logging fields — `model_group`, `model_id`, `model`, `response_cost`, prompt/completion tokens, trace and session — are distinct in this checkout. Actual deployed DB schema may put trace inside metadata; verify migrations/schema before writing SQL. `CostBreakdown` is not automatically derived from hidden total; per-model child rows carry measured totals directly.


## Exact engine capabilities verified (v0.4.0)

- Switchyard forwards `x-litellm-response-cost`, but drops general `x-litellm-model-name`; returns `x-model-router-selected-model`, or `model` body label (selected upstream alias) and optional routing JSONL. `--routing-log-file` durable per-call record includes session/turn/target/model token counts/provider cost source. `/v1/routing/session-stats?session_id=...` aggregates per-model/target, splits routing/judge from answering. Paths `switchyard-server/src/lib.rs:70-109;1175-1229`, `routing_log.rs:51-96,240-411`; `libsy-llm-client/src/client.rs:727-779`.
- Switchyard general `type = "auto"` preset is efficient-first, zero-classifier `Stage`, NOT the proposed coordinator. (docs reference toml_schema 528-562).
- vLLM SR Fusion non-stream response `usage` sums panel + successful judges + synthesis. Only final model name in outer response. Streaming chunks contain no aggregate `usage`; `x-vsr-debug: true` optional aggregate headers. No general structured per-stage per-model usage list. Fusion explicitly avoids computing total at final synthesis model's price (`req_filter_looper.go:303-339`, `looper/fusion.go:218-230;535-579;610-667`).
- Consequently non-use of generic `openai/... adeo/deepthink` arbitrary top-level aggregate usage with judge token rates is essential — **child rows** are the only reliable full per-stage usage/cost ledger without adding source collector.
- Even debug logs not sufficient exact per-stage stage costs in that SR version; Replay can save traces but isn't a keyed price ledger. Do not "sum whatever ambiguous log usage are handy" claim exact bill.
- No currently mid-stream promotion. Define Switchyard `target = deepthink` sends whole turn to Fusion target and real client receives synthetic final answer. `forward_auth` supported on OpenAI route before host-by-name host detection; public caller credential remains separate from SR looper internal transport hop.

## Acceptance tests — remedy first, then expose public aliases

Mock actual provider mega tokens/prices as meaningful child invoice. Initial explicit deepthink non-stream:

```
Panel A = \$0.010; Panel B = \$0.020; analysis = \$0.005; synth = \$0.015
3-stage image OCR must total = \$0.050 (not judge-token price, not 2x totals).
```

| Test | Required one correct outcome |
|---|---|
| auto simple one-turn OCR | vLLM SR selection only; **one physical call** (no Switchyard/double inference) |
| auto agent/tool continuation | Switchyard chosen; session affinity matching current task, turn isolated |
| hard multi-image OCR | Fusion direct; not default cheap Stage selection |
| explicit `adeo/deepthink` | SR Fusion unconditional; no tier selection |
| mid-agent deepthink call | new turn API Fusion; cannot remove/absent new engine one same incomplete text |
| parent zero handler x-litellm-cost inbound malicious | cannot overwrite configured zero parent price |
| four cost children totaling 0.05 | caller daily/key totals exactly .05 (or native single .05); no second parent .05; stage breakdown equitable |
| price map varied | child billed actual backend rates; no synth token-rate applied to aggregate tokens |
| retry/judge failure, partial streams, fallback | all consumed provider outputs counted once; no silent unpriced success of same call |
| zero genuine cached request | 0 accepted, not confused with missing measured cost |
| returned JSON aggregate usage | selected body model can be virtual client alias; authoritative per-model costs already child rows; no duplicate token credit |
| public call with different user key | only selected/owned leaves and exact same user owner in child key/team metrics (no service account totals) |
| child internal call origin | actual token/spend billed but does not inflate dashboard caller request count / semantic savings |
| revoked public caller key | derived children rotate/revoke; no long-lived inference leak |
| comparison Switchyard per-session stats vs child rows | token/model totals match per turn with provider cost header where present |
| logging joined detailed report | every physical named model, number calls, tokens, costs; no duplicate router summary charges |

**Release blocker:** if you can't show successful per-key balances and per-model child-cost sums equal, no exact-cost claim. It is possible today with zero façade+normal children; it isn't something upstream standard `generalSettings` just merges automatically. Add portal group-by trace later.

## References from local checkout (external workspace)

- Pricing config/deployment direct model fallback: `litellm/router.py:10373-10423,10082-10189,11384-11445`.
- `CustomLLM.acompletion` class/dispatch external-service alternative at `litellm/llms/custom_llm.py:127-149`, `litellm/main.py:5166-5223`.
- Existing successful response authoritative hidden-cost precedence at `litellm/litellm_core_utils/litellm_logging.py:2105-2121`, `2823-2865`. Generic Simple OpenAI returns preserve response headers but doesn't set that total. Only direct masked parent-total design would require another charge-owner policy.
- Pass-through trust `proxy/pass_through_endpoints/upstream_usage_headers.py:36-56,87-126`; operation `proxy/pass_through_endpoints/pass_through_endpoints.py:3487-3537`, cost-per-request success `success_handler.py:718-754`.
- Single spend row into key user/team updates and disable behavior `proxy/db/db_spend_update_writer.py:643-717,717-752,12295-12690`. Ordinary direct child / native internal-origin maintain separate full-cost dedup problem, not automated shared reservation.
- Internal child identity forwarded retention `litellm/litellm_core_utils/internal_call_metadata.py:158-183`; internal API-request counts only suppression `db_spend_update_writer.py:3071-3129` test `tests/unit/proxy/db/test_db_spend_update_writer.py:3996-4041`.
- Child trace header literal chain priority `proxy/litellm_pre_call_utils.py:812-839`; enable user log correlation is `litellm_settings.request_correlation_in_logs: true` (SDK trace selector `litellm_core_utils/litellm_logging.py:7022-7055`). Flag doesn't group external HTTP records automatically.
- Current Simple native router markers are not a hosted external routing-service protocol; planar `litellm.SemanticRouter` is not vLLM's SR. Should have a v0.4.0 external-decision or custom pre-routing adapter, not clone native selection unchanged.
- Child native forwarding supports calling LiteLLM Router internally with inherited key/team; not independent remote service extension. Children are still actual key spends with cost status; no parent charge aggregation just because another router selected them.

No files in `/home/jyao/ADEO/llm/custom-images/deploy/AL_AIN` or the live LiteLLM runtime were edited. Only this repository's architecture/documentation files have changed.


`/adeo/auto` has three internal routes:

1. **Simple**, one inference-turn ordinary/batch OCR: vLLM Semantic Router performs eligibility/selection, then **one** direct leaf-model inference.
2. **Multi-step/agent continuation**: Switchyard chooses efficient/capable/deepthink target per agent turn. Switchyard's `x-switchyard-session-id` shares the call's conversation ID; a distinct `x-switchyard-turn-id` identifies this turn.
3. **Hard one-shot promotion** (including multi-image OCR): call Fusion before any inference tokens are emitted. Explicit `adeo/deepthink` is the equivalent direct route.

**Important:** Fusion escalation is a *new* internal request before that turn's final answer starts. No component can replay an already-streaming response through a different engine.

Explicit batch-vs-docker/source distinction: a request containing multiple assistant/user turns is **multi-turn**, not necessarily a long-running batch task. Classify explicit batch work from workload/context, not merely length.

## Topology — no double gateway hop or model recursion

```text
client virtual key
  -> LiteLLM public proxy: adeo/auto | adeo/deepthink
       -> orchestrator provider / tier coordinator
            -> internal (non-public) LB base where appropriate: router-auth key
                 -> vLLM SR selection OR Switchyard OR vLLM SR Fusion
                      -> LiteLLM internal authenticated LB base
                           -> leaf deployment#1, panel/judge#N, synthesis#M
```

Child inference models must be concrete, independently callable deployments such as `zai-org/GLM-5.3`, not `adeo/auto`, not `adeo/deepthink`, not Switchyard/Fusion/SR route aliases. Route selection only helps pick a model on the simple path; it alone cannot create token cost.

Switchyard forwards its requested target `id` as the upstream model; give it direct concrete deployment names and pin each alias to a single physical leaf. Multiple deployments behind an external child alias obscure which one actually ran and can make adjudicated costs impossible to join. Later model retries/failovers use concrete identifiers and their actual costs.

The public proxy may deploy an `allm_passthrough` endpoint as a simpler first integration. Its existing `apply_upstream_reported_usage()` trusts the total supplied by a private orchestrator in `x-litellm-response-cost`. Streaming or ordinary `model_list` provider support needs the custom handler below.

## Supplement: future alternative — outer-only charge (not launch path)

The following **rejected-for-launch** architecture is retained only to explain why exact per-key totals require a real accounting adapter if you choose an outer charge later. It is not the behavior supported automatically by this checkout. It would require one parent charge at the total already incurred by all children and safe per-child debit suppression while retaining individual observed-cost records. Do not implement by forwarding a new parent positive response cost onto today’s ordinary child calls.

For a hypothetical five-model Fusion job:

| Row | `model_group` | `model` | pricing | spend included? |
|---|---|---|---|---|
| public façade | `adeo/deepthink` | `vllm-sr/fusion` | aggregate trusted header | yes, parent key only |
| panel A | `adeo/deepthink` (audited) | physical A | normal actual child tokens/prices | included in façade total |
| panel B | `adeo/deepthink` | physical B | normal child | included |
| analysis | `adeo/deepthink` | analysis model | normal child | included |
| synthesis | `adeo/deepthink` | synthesis model | normal child | included |
| control calls | `adeo/deepthink` | classifier/router model | normal child | included |

Example SQL (literal concept; check the deployed Prisma schema):

```sql
-- Usage, price and models inside one request, retaining façade model group.
SELECT trace_id AS litellm_trace_id,
       request_id, model_group, model_id, model,
       prompt_tokens, completion_tokens, spend, response_cost,
       metadata->>'internal_call_origin' AS origin
FROM "LiteLLM_SpendLogs"
WHERE trace_id = :request_trace_id;
```

Deploy the actual joins from deployed JSON/metadata schema; some upstream implementations store the trace in metadata rather than a dedicated `trace_id` column. Use LiteLLM's existing per-request spend detail or `metadata.routing_decision`/`metadata.chain_id` helpers as applicable. Do not invent arithmetic prior to verifying the active schema.

Parent row supplies client-facing `model: adeo/auto`, total cost, and aggregated usage (where available). Child rows supply exact call distribution. If the outer row supplies a reliably audited aggregate total, don't sum it with the children or you double count. Actual key/team totals **must** be kept child-only or façade-plus-netless-through-service-proof; not independently both.

## Exact chosen counter ownership pattern

The internal child authentication key must represent the same logical caller as the public key:

- for public-key pass-through, same key on every child (only when this personal-key gateway mode is actually desired);
- otherwise a LiteLLM-managed child key bound to the user/team identity via its virtual-key DB record and restricted to the concrete internal aliases.

For the initial personal-key pilot:
1. create a caller-scoped child key blocked from public aliases;
2. put target group's Leaf ID restrictions on the private child model route;
3. coordinator injects that key for every SR/Switchyard/leaf diagnostic/synth callback;
4. delete/rotate on parent-key revocation lifecycle.

Each SR/Switchyard upstream call goes back to an **internal listener of the same LiteLLM**, so provider-specific cost calculators/gateway usage analytics/DB counters are exercised. `Authorization` forwarding is trusted only there; internal service-to-service loops still have separate authentication/service keys where the engines require them.

Do not put a shared service account on child inference calls. Spend belongs to whichever actual token is authenticated, not whichever parent dispatched the call. Retain separate per-request trace and per-conversation session IDs in each child.

Under the supported launch path, the public orchestrator facade bills $0; child calls carry own measured prices. No outer total is spliced into client response as second charge. Use in-process selection for simple requests; external agent/Fusion routing uses child rows as invoice.

Do not forge internal-call-origin from arbitrary public input. For a future parent-only charge, `INTERNAL_CALL_ORIGIN_METADATA_KEY` preserves costs and only excludes child calls from request counters / some rollups. Safe parent-only billing requires a trusted per-request child-debit isolation adapter first; this is not the launch path.

## Optional future registration path: custom provider, not plain openai alias

Generic `openai/foo`, `hosted_vllm/foo`, `api_base` routes forward response headers such as `llm_provider-x-litellm-response-cost`, but **do not set** `response._hidden_params["response_cost"]` for billing. Verified source facts:

- hidden total short Circuit in `response_cost_calculator` before calculator: `litellm/litellm_core_utils/litellm_logging.py:2067-2121`.
- success path consumes `response_cost` if present: `:2800-2865`.
- proxy emits its own `x-litellm-response-cost` from that exact total: `:3325-3376` in common_request_processing.
- custom HTTP-call interface `litellm/llms/custom_llm.py:127-149`.
- `custom_handler` protocol dispatch `litellm/main.py:5166-5223`.

**Advanced future option only — not launch path:** if an explicitly billed parent facade is later desired, its single upstream request obtains raw headers/body, constructs `ModelResponse.reserve` retaining usage and stamps `_hidden_params['response_cost']` to total—only after child debits have been isolated from entity/live counters by a custom accounting adapter. Ordinary logging cannot prevent double charge otherwise. Below is provider/registration interface only, not a complete billing implementation.

```python
# Illustrative only, test in this checkout before use.
# Provider's `api_key_env` remains an env-var name; never put secrets in YAML.
import litellm
from litellm.llms.custom_llm import CustomLLM


def on_startup():
    litellm.custom_provider_map.append({
        "provider": "adeo_orchestrator",
        "custom_handler": OrchestratorLLM(),
    })
```

```yaml
model_list:
  - model_name: adeo/auto
    litellm_params:
      model: adeo_orchestrator/adeo/auto
      api_base: os.environ/ADEO_ORCHESTRATOR_BASE_URL
      api_key: os.environ/ADEO_ORCHESTRATOR_API_KEY
      input_cost_per_token: 0
      output_cost_per_token: 0
    model_info:
      mode: chat
  - model_name: adeo/deepthink
    litellm_params:
      model: adeo_orchestrator/adeo/deepthink
      api_base: os.environ/ADEO_ORCHESTRATOR_BASE_URL
      api_key: os.environ/ADEO_ORCHESTRATOR_API_KEY
      input_cost_per_token: 0
      output_cost_per_token: 0
    model_info:
      mode: chat

litellm_settings:
  request_correlation_in_logs: true
```

Supply multiple nodes of `adeo/auto`/`adeo/deepthink` only for infrastructure replicas. No model-group `base_model` is applicable here because no single physical model price corresponds to aggregate Fusion. These optional future-rate fields must match the implemented parent-debit isolation adapter.

Important: a `model_group_alias` alias just causes another selection; it doesn't help accounting, and zero-valued `input/output_cost_per_token` must not erase the trusted hidden-total precedence. For reject/failure without a trusted total, log a visible billing-incomplete condition — never invoice zero as if there were zero computation.

LiteLLM child direct/serving aliases are configured independently, with their real `model_info.input_cost_per_token`, output rates and existing prices exactly as currently served. Do **not** give these rates 0. Every path must share active `llm_model cost` identity; per-deployment cost id `model_info.id` is a deployment ID, not the Switchyard-selected human name.

Do **not** explicitly set dynamic response `model_id` to child names for the facade. Static façade router model id identifies the configured deployment; child rows carry real deployment ids separately.

## Correlation mandatory

Propagate in every downstream HTTP child request (and internal callbacks, including SR judges):

```
x-litellm-trace-id: outer's trace ID
x-litellm-session-id: outer's stable conversation ID
```

Maintain separate IDs: `trace_id` = one request; `session_id` = an entire conversation/agent task. `get_chain_id_from_headers` collapses HTTP supplied ids initially, but the orchestrator can preserve both and forward the explicit headers.

`request_correlation_in_logs: true` decoded independently downstream rather than choosing one. It does not create children/parents automatically; you must deliberately propagate. `x-switchyard-session-id` = conversation and `x-switchyard-turn-id` = distinct request; log headers to structured event editor, not actual raw API key values.

## Engine-specific information, verified against pinned source

- **Switchyard v0.4.0:** forwards `x-litellm-response-cost` but drops `x-litellm-model-name`. It identifies the selected target in response/header `x-model-router-selected-model` and optional durable JSONL with `--routing-log-file`, target/session/turn/tokens/cost. `/v1/routing/session-stats` can aggregate per-turn by model and target. Buffered child provider cost is honored into `usage.cost`.
- **Semantic Router Fusion v0.4.0:** a nonstream response has **aggregate usage** (panel + successful judges + synthesis), only final synthesis model identity. Chat streaming chunks carry **no aggregate usage**, debug headers can furnish totals with `x-vsr-debug: true` but do not give a structured per-stage model usage list. Intentionally does not price the entire cascade at the final model. Source `pkg/extproc/req_filter_looper.go:303-339`, `pkg/looper/fusion.go:218-230`, `:535-579`, `:610-667`.
- Use nonstream for the initial Fusion contract. To expose exact aggregate response cost you need an intentional **child-usage collector** (on that task's trace key via Redis/Postgres) or a source auditing collector in SR; do not infer using final judge tokens or upstream total only. Store immutable `{trace, model_deployment_id, prompt_tokens, completion_tokens, actual provider response_cost, reason}` contributions keyed to request trace, and sign/inject final total only on completed service accounting. Race-free finish after accounting completion.
- Durable per-stage Fusion facts in plain v0.4.0 logs are incomplete for exact per-model dollar cost; per-child LiteLLM rows satisfy that detailed ledger but an exact outer aggregate still needs that collector.

## Required tests (acceptance gate before service)

Assuming mock leaf costs: panel A $0.01; panel B $0.02; judge $0.005; synthesis $0.015 = $0.05, and Switchyard turn leaf cost $0.003.

```text
inner simple direct selection  -> one leaf inference cost + 0 synthetic selection cost
outer direct deepthink         -> trusted total exactly 0.05, not synthesis-rate total
facade token usage             -> sum(stage usage), if supported
child spend rows               -> A,B,judge,synth with keys, concrete models, trace
user/key totals                -> precise 0.05, not 0.10 (and no service-only owner)
Switchyard per-turn            -> actual selected leaf names and actual 0.003 totals
session stats/report           -> sum of all actual turns, one unique parent per request
stream                         -> final total preserved; missing aggregate fails closed
failed judge retry/abandoned batch -> billed attempt included once if provider returned usage; uncalled panel returns zero
zero genuine cached requests   -> $0 honored, not overridden as falsy
internal_call-origin child     -> spends charged but not inflating user-request volume
non-public child access        -> caller cannot directly invoke unexposed paid models accidentally
two public alias replicas      -> same route behavior, consistent global correlation
```

Portal metrics and invoices derive from one authoritative ledger: keyed child rows for selected child-only billing, or parent-only billing only after tested child-debit isolation. Never sum a separately billed outer row with its children.

At launch, child rows supply the detailed dollar breakdown and the public facade remains zero. Its facade response cost is $0/ignored, even if an engine returns a trusted aggregate total. Switchyard summaries may be shown as observational alongside logs. Every model still gets its own cost.

## References (external checkout /home/jyao/ADEO/service/litellm)

- The native auto-router is a pre-routing selector; `litellm/auto_router.py` is not vLLM's router. For transparent direct selection it rewrites request model but leaves billing group public, so no synthetic parent inference price (router.py:4310-4340, 14588-14596, 15544-15678).
- Native children forward the identity then bill under the caller key (`litellm/litellm_core_utils/internal_call_metadata.py:158-183`; db writer at :643-717). They do not auto-reduce later parent cost; trace plus deployment identity are preserved through existing spend rows.
- `allm_passthrough` already uses `x-litellm-response-cost` via `proxy/pass_through_endpoints/upstream_usage_headers.py:87-125`; it is useful for first non-stream façade if conventional `model_list` behavior is not required.
- Native direct children are not a new external routing service; `router_settings.plugins` chooses/filters candidates, not a whole external tier engine with separate inference.

No production files under either AL_AIN deployments or current LiteLLM runtime were touched here.
