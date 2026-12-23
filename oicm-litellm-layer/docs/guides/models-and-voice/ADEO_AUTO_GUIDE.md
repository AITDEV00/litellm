# adeo/auto (stage cascade): Curl Guide

> **Scope**: How to call `adeo/auto` through the LiteLLM gateway. This is the
> only automatic model name: every call resolves to exactly one concrete leaf
> per turn and that leaf's answer is the final answer. There is no post-answer
> review, no verdict tokens, and no second model call in this route. `adeo/deepthink`
> is a different surface (multi-model panel synthesis) and is unrelated.
>
> **Related docs**: [Switchyard runtime record](../../engineering/architecture/switchyard-dev-deployment.md)
> (tier judge, image digests, per-environment verification evidence),
> [GATEWAY_GUIDE.md](GATEWAY_GUIDE.md) (gateway auth and key minting)

---

## What this model actually is

`adeo/auto` is a routed name, not a deployment. The legacy prod route plan is a
`stage_cascade` with three concrete leaf models; the dev route plan uses
`stage_cascade_tiers` with the same three leaves plus a fourth `specialist`
judge-only tier (`Qwen/Qwen4-35B-A3B`) used to exercise generic tier plans:

| Tier | Leaf model | Serves turns that are | Images |
|---|---|---|---|
| efficient (default) | `deepseek-ai/DeepSeek-V4.1-Flash` | ordinary coding, explanation, small edits, routine tests | yes |
| capable | `zai-org/GLM-5.3` | difficult coding, detailed debugging, error diagnosis, recovery after repeated failures | no |
| reasoner | `moonshotai/Kimi-K3.1-Pro` | genuinely reasoning-heavy turns: multi-step mathematics, deep logical analysis, tight interacting constraints | yes |
| specialist (dev judge-only) | `Qwen/Qwen4-35B-A3B` | testing-focused turns the judge selects; deterministic policy never picks it | yes |

The tier judge runs when the turn carries routing evidence the deterministic
scorer cannot resolve, and its verdict is cached for an unchanged conversation.
Turns with no routing signal use the picker default without paying for a judge
consult. Escalation from tool-result signals (repeated failures, critical
errors, compaction, repeated successful calls with identical results, file
churn, and failed verification after edits) lands on GLM directly and never
reaches the reasoner tier. When the judge is unavailable the turn falls open to
the efficient default, which is the safe direction. Optional escalation into a
saturated capable or reasoner tier is held back by the gateway capacity
snapshot. The snapshot is cached per gateway worker, starts router-only, and
refreshes in the background with Prometheus latency and failure metrics when
available; it reports degraded or unknown health conservatively and never invents
a concurrency limit. `usage-based-routing-v2` deployments do not read legacy
least-busy cache keys.

The legacy three-tier route is adapted into the generic route-plan engine, so
it shares the same bounded ledger, capacity gate, policy modes, and observation
events. The ledger is keyed by caller scope, session, agent, and task, tracks
tenure, recovery, and switch budgets, and requires consecutive verified recovery
before de-escalating a deterministic escalation. A shrinking failing set with no
new failures also counts as recovery evidence, while an unchanged failing set or
any new failure does not. An optional escalation into unknown capacity is allowed
only through a conservative per-tier admission budget; saturated, unhealthy,
stale, or high-failure candidates are denied.

Generic `stage_cascade_tiers` routes can also declare hard tier constraints for
images, audio, video, files, tools, and context limits, plus soft capability
scores. Hard constraints fail closed before any model call and are never relaxed
by soft capabilities. A route policy table can set `mode = "observe"`,
`"shadow"`, or `"enforce"`, recovery and switch budgets, candidate caps, and the
unknown-capacity escalation budget.

Trajectory extraction also projects tool steps into bounded semantic action
kinds (read, mutate, verify, plan, and other) and tracks read coverage without
exposing raw paths. An edit covered by an earlier read is counted separately
from an uncovered edit, parallel calls in one response share a round, and
repeated unchanged reads across rounds become a no-progress loop. Reads never
count as progress; verified green after an edit remains the progress signal.

The decision judge may return bounded citations alongside its choice, ranking,
and probabilities. A citation names a supplied message index, content block, or
tool-call evidence ID plus an optional reason code, and is validated against the
supplied context. Citations are recorded in judge evidence and cached verdicts;
missing citations stay valid, and malformed or unknown references are treated as
invalid verdicts so the route fails open as before.

`mode = "shadow"` can also carry a bounded `[routes.<name>.policy.shadow]`
table with `sample_rate`, `max_concurrency`, `max_queue_depth`, `timeout_ms`,
`max_response_bytes`, `max_retries`, `capture_response_body`,
`max_capture_bytes`, and `forward_headers`. The primary response is returned
first; a sampled shadow copy of the finalized request is dispatched to the
proposed tier in the background with the shadow backend's own credentials,
allowlisted non-credential headers only, redirects rejected, and bounded
response and error reads. Shadow work never affects the primary response, error,
or latency. An enabled observation sink emits a bounded `shadow_outcome` event
recording the primary and shadow tiers and models, timings, usage, status,
response digest, and optional bounded excerpt, joinable by `decision_id`.

Setting `SWITCHYARD_OBSERVATION_EVENTS=1` plus
`SWITCHYARD_OBSERVATION_HMAC_KEY` emits versioned `routing_decision`,
`turn_completion`, and `shadow_outcome` JSON events with HMAC session, agent,
turn, task, and request references. Events are off by default; the decision
event includes the proposed tier, served action, policy mode, candidate set,
outcome class, switch state, and a bounded failing-set summary (count and HMAC
digest, never raw test names), and the completion event joins on `decision_id`
with final-reply and token-usage fields. The same decision identifier is returned
on the LiteLLM response as `x-switchyard-decision-id` when the router emits it.

A generic `stage_cascade_tiers` route can declare arbitrary tier IDs, targets,
ranks, categories, vision constraints, descriptions, and judge-only flags
without engine code changes. The legacy three-tier `stage_cascade` remains the
compatibility path for the prod `adeo/auto` config and older pinned binaries;
dev runs the four-tier `stage_cascade_tiers` route.

## Image requests route only to vision-capable leaves

The leaves are mixed: DeepSeek and Kimi accept images, GLM does not. Any turn
whose messages carry image content (in the current turn, in conversation
history, or inside a tool result) is routed only to the vision-eligible
leaves. GLM never sees it, even when the judge, a signal escalation, or a
hold would otherwise have selected the capable tier. When the turn escalates
off the efficient tier while carrying images, it goes to Kimi, not GLM.

```bash
# One-pixel fixture is enough: the router inspects content shape, not pixels
B64=$(printf 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==')

curl -s https://litellm.ecouncil.ae/v1/chat/completions \
  -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "adeo/auto",
    "messages": [{"role": "user", "content": [
      {"type": "text", "text": "Describe this image in one sentence."},
      {"type": "image_url", "image_url": {"url": "data:image/png;base64,'"$B64"'"}}
    ]}]
  }'
```

A turn that sends images when no leaf can serve them fails before any model
call, with an error naming the modality, rather than landing on a leaf that
would misread it.

## Reasoning effort is forwarded unchanged

`adeo/auto` accepts `reasoning_effort` and passes it through to whichever
leaf serves the turn. The advertised set is the intersection every leaf
accepts: `low`, `medium`, `high`. Use one of these values. The advertised
set controls the effort picker; it is not a pre-routing value validator.
An unrecognized value goes through routing and may be rejected by the
selected leaf.

```bash
curl -s https://litellm.ecouncil.ae/v1/chat/completions \
  -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "adeo/auto",
    "messages": [{"role": "user", "content": "Prove that the sum of two odd numbers is even."}],
    "reasoning_effort": "high"
  }'
```

The effort value reaches the selected leaf exactly as sent. An operator can
still pin one effort for a target in the router's TOML; without that pin the
caller's value wins.

## Calling it

```bash
curl -s https://litellm.ecouncil.ae/v1/chat/completions \
  -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' \
  -H 'x-litellm-session-id: my-session-42' \
  -d '{
    "model": "adeo/auto",
    "messages": [{"role": "user", "content": "In one sentence, what does the assert keyword do in Python?"}]
  }'
```

The `x-litellm-session-id` header is optional but recommended: it joins your
spend rows to the routing decision and keeps the gateway cache from answering
a repeated prompt before the router is reached.

## Entitlement requirement

The caller's key must be allowed **both** `adeo/auto` and the concrete leaf
models, because every child call re-authenticates as the same caller. A key
scoped to `adeo/auto` alone receives `403 permission_error` naming the child
model when the cascade selects a tier it cannot serve. There is no service-key
fallback; that is deliberate.

## Billing

The `adeo/auto` row is priced at exactly zero; the concrete leaf completion is
the only charge, at that leaf's normal price, under your own key. In
`/spend/logs` each successful turn appears as two rows: the zero-priced
`openai_like/adeo/auto` parent and the concrete leaf (for example
`hosted_vllm/zai-org/GLM-5.3`). Join them by session id. Image turns bill the
same way, on whichever vision leaf served them.

## What you will never see in a response

`APPROVE`, `NEEDS_DEEPER_REASONING`, reviewer verdict tokens, or any second
voice commenting on the answer. The route consults no reviewer; the selected
leaf's output is returned verbatim.
