# adeo/auto (three-tier cascade): Curl Guide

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

`adeo/auto` is a routed name, not a deployment. The router behind it is a
`stage_cascade` with three concrete leaf models:

| Tier | Leaf model | Serves turns that are |
|---|---|---|
| efficient (default) | `deepseek-ai/DeepSeek-V4.1-Flash` | ordinary coding, explanation, small edits, routine tests |
| capable | `zai-org/GLM-5.3` | difficult coding, detailed debugging, error diagnosis, recovery after repeated failures |
| reasoner | `moonshotai/Kimi-K3.1-Pro` | genuinely reasoning-heavy turns: multi-step mathematics, deep logical analysis, tight interacting constraints |

A tier judge scores each turn and picks one tier; exactly one leaf answers.
Escalation from tool-result signals (repeated failures, critical errors) lands
on GLM directly and never reaches the reasoner tier. When the judge is
unavailable the turn falls open to the efficient default, which is the safe
direction.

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
`hosted_vllm/zai-org/GLM-5.3`). Join them by session id.

## What you will never see in a response

`APPROVE`, `NEEDS_DEEPER_REASONING`, reviewer verdict tokens, or any second
voice commenting on the answer. The route consults no reviewer; the selected
leaf's output is returned verbatim.
