# Reasoning control on the gateway

How `reasoning_effort` behaves per model on `litellm.ecouncil.ae`, how to turn
thinking off, and where the behavior is implemented in SGLang. Verified against
the SGLang source at `/home/jyao/ADEO/mlops/sglang` (v0.5.20), the SGLang
cookbook, and live probes through the gateway.

## Summary

| Model | Tiers honored | Default | Can thinking be disabled |
|---|---|---|---|
| `deepseek-ai/DeepSeek-V4.1-Flash` | none, minimal, low, medium, high, xhigh, max | max | Yes, `reasoning_effort: "none"` |
| `moonshotai/Kimi-K3` | low, high, max | max | Yes, `reasoning_effort: "none"` |
| `zai-org/GLM-5.3-Flash` (alias) | as its target | as its target | as its target |
| `zai-org/GLM-5.3` | low, high | max | No, always-on |
| `Qwen/Qwen3.8-Flash-Next-FP8` | low, medium, xhigh | xhigh | Yes, `reasoning_effort: "none"` |

The tier set is not a gateway-wide enum. SGLang forwards `reasoning_effort`
straight into the checkpoint's chat template, so each model implements its own
accepted set. A tier that a sibling model accepts can be ignored or rejected
here.

Tiers follow the weights, not the name. `zai-org/GLM-5.3-Flash` is an alias of
`deepseek-ai/DeepSeek-V4.1-Flash`, so it accepts every DeepSeek tier and
defaults to `max`. An earlier revision of this table listed a narrower GLM tier
set for that name, from when the name existed as its own unmanaged entry with
its own parameters. Read the routing table in the admin API guide before you
assume a name's tier set, and probe the name you actually send.

The table covers the models that were probed directly. Four other models on the
gateway also emit reasoning content and are not tabulated above:
`Qwen/Qwen3.5-122B-A10B-GPTQ-Int4`, `Qwen/Qwen3.6-35B-A3B-FP8`,
`Qwen3.6-35B-A3B-FP8`, and `deepseek-ai/DeepSeek-V4-Flash-0731`. Their accepted
tiers have not been measured, so treat the summary as authoritative only for the
rows listed.

## Turning thinking off

`reasoning_effort: "none"` disables thinking on every toggle-based model. The
reliable way to confirm it actually disabled, rather than stripped the block, is
the usage block: `completion_tokens_details` comes back as `{}` with no
`reasoning_tokens` key, versus `{"reasoning_tokens": N}` when thinking ran.

GLM-5.3 (non-Flash) is the exception. It cannot be disabled by any request
parameter. Sending `none` or `chat_template_kwargs: {"enable_thinking": false}`
makes it spend its whole token budget on reasoning and return `content: null`,
the opposite of disabling.

## Per-model notes

DeepSeek-V4.1-Flash accepts every tier and defaults to `max` through
`litellm_params.reasoning_effort` on the deployment. Effort maps to reasoning
token spend rather than a hard cap: on a multi-step word problem, `max` and
`xhigh` produced roughly twice the reasoning tokens of `high`, and an unset
request matched `max` rather than `xhigh`, which is what the stored default
buys.

The DS41H frontend that serves it validates all seven tiers but collapses them
to four budgets: `minimal` -> `low` (50), `medium` and `xhigh` -> `high` (75),
`max` -> 100, `none` turns thinking off. An unset request uses the frontend
default `high` (75), so the gateway-level `max` default is what raises it to
100.

Kimi K3 always thinks. `low`, `high`, and `max` are honored and default to
`max`. Other tiers are accepted without error but are not honored, so they
fall back to the template default.

GLM-5.3-Flash is an alias of DeepSeek-V4.1-Flash, so it honors the full
DeepSeek tier set and inherits the `max` default. The name is kept because
callers depend on it, not because the weights are GLM. When the name existed as
its own entry it honored only `low` and `high`; that measurement no longer
describes what the name does.

GLM-5.3 (non-Flash) honors `low` and `high`. Everything else, including
`medium`, `xhigh`, `max`, and `none`, falls through to `max`. It is always-on.

Qwen3.8-Flash-Next honors `low`, `medium`, and `xhigh` (default). Sending
`high`, `max`, or `minimal` returns HTTP 400 with `Unexpected reasoning effort
{x}. Supported types are xhigh (default), medium, and low.` The SGLang cookbook
claims thinking cannot be turned off, but the gateway honors `reasoning_effort:
"none"` and stops it.

## Mechanism

`reasoning_effort` is forwarded to the chat template as an
`extra_template_kwargs` entry (`serving_chat.py`, around line 1510). Kimi
additionally maps it to the template's `thinking_effort` kwarg and accepts only
`low`, `high`, and `max`, warning and using the encoder default otherwise.

The universal off switch is in `protocol.py`, `normalize_reasoning_inputs`
(around line 1046). Any `reasoning_effort` value other than `none` sets
`chat_template_kwargs.thinking` and `.enable_thinking` to true, and `none` sets
both to false. Both keys are set because families differ, `thinking` for
DeepSeek and Kimi, `enable_thinking` for Qwen and GLM. The write uses
`setdefault`, so an explicit `chat_template_kwargs` value from the caller wins
over the top-level effort.

GLM-5.3 (non-Flash) is detected as always-on in `template_detection.py`.
`_is_glm53` requires the template to contain `Reasoning Effort:` and to not
contain `enable_thinking`, and resolves to
`ReasoningToggleConfig(special_case="always")`. `_is_glm45` requires the
`enable_thinking` toggle. That is why the `enable_thinking: false` key is a
no-op on GLM-5.3: its template uses a `Reasoning Effort:` header instead of a
boolean toggle. `_get_reasoning_from_request` returns true unconditionally for
always-on models, and `apply_reasoning_enabled` raises if a caller tries to
disable one.

## Setting a gateway default

An operator-level default lives in `litellm_params.reasoning_effort` on the
deployment, which the Router merges into every request that carries no effort of
its own. Use `scripts/models/set_reasoning_effort_default.sh` to set it. The patch
carries only that key, so it is reconcile-safe: the OICM controller patches the
same way and never sends the key, and the merge preserves it.

Note that `model_info.default_reasoning_effort` is not an injection mechanism.
Its only consumer is the OpenAI GPT-5 sampling-param guard, and it cannot hold
`max`.

### Runbook: set DeepSeek-V4.1-Flash to max

Run this from `oicm-litellm-layer/`. The deployment **id** is required, not the
model name: several deployments share the name `deepseek-ai/DeepSeek-V4.1-Flash`
(two local Al Ain deployments and the Submariner-imported Abu Dhabi one), and
the script refuses an ambiguous match rather than guessing.

```bash
export PROXY_BASE_URL="https://litellm.ecouncil.ae"
export LITELLM_API_KEY="$(python3 scripts/get_master_key.py | tr -d '\n\r')"

# 1. Find every serving deployment's id.
curl -sk "$PROXY_BASE_URL/model/info" -H "Authorization: Bearer $LITELLM_API_KEY" \
  | jq -r '.data[]
      | select(.model_name == "deepseek-ai/DeepSeek-V4.1-Flash")
      | "\(.model_info.id)  status=\(.model_info.oicm.status // "n/a")  cluster=\(.model_info.oicm_cluster // "?")  effort=\(.litellm_params.reasoning_effort // "<unset>")"'
```

Every `Ready` deployment in the group needs the setting: the router
load-balances across all of them, so a default on only one leaves the others at
the frontend default `high`. For each id, dry-run, then apply:

```bash
./scripts/models/set_reasoning_effort_default.sh <model-id> max          # dry run
./scripts/models/set_reasoning_effort_default.sh <model-id> max --apply  # write
```

The script prints the current value, the tiers the deployment advertises, then
verifies with repeated reads requiring two consecutive agreements, because
`/model/info` is served from a per-replica cache that lags writes by a few
seconds. A single read is not evidence either way.

### Advertise the accepted tiers

`/model_group/info` derives `supported_reasoning_efforts` by intersecting what
each deployment in the group declares, so every deployment needs the metadata.
Without it the group reports `supports_reasoning: false` and
`supported_reasoning_efforts: null`. For each deployment id:

```bash
ID=<model-id>
jq -n --arg id "$ID" '{model_info: {
  id: $id,
  supports_reasoning: true,
  reasoning_effort_levels: ["none","minimal","low","medium","high","xhigh","max"]
}}' | curl -sk -X PATCH "$PROXY_BASE_URL/model/$ID/update" \
  -H "Authorization: Bearer $LITELLM_API_KEY" -H "Content-Type: application/json" -d @-

curl -sk "$PROXY_BASE_URL/model_group/info?model_group=deepseek-ai/DeepSeek-V4.1-Flash" \
  -H "Authorization: Bearer $LITELLM_API_KEY" \
  | jq '.data[] | {supports_reasoning, supported_reasoning_efforts}'
```

Keep `id` in the `model_info` patch: the endpoint parses a partial `ModelInfo`,
which mints a fresh id into the stored blob when `id` is omitted. Both keys
survive the controller's shallow model_info merges, but a delete and re-register
rebuilds the row without them, so re-check after any re-registration.

### Prove it took effect

`reasoning_effort` is not visible in the response, so measure the reasoning
tokens. Every request carries a unique nonce so the response cache always
misses; without it a repeated prompt is served from Redis and the reasoning
count is meaningless.

```bash
KEY=$(python3 scripts/get_master_key.py | tr -d '\n\r')
M="deepseek-ai/DeepSeek-V4.1-Flash"
Q="A farmer has 17 sheep. All but 9 run away. Then he buys 3 times the remaining number, then sells half. How many does he have? Show each step."
run() {
  N=$(date +%s%N)
  echo -n "$1 "
  curl -sk https://litellm.ecouncil.ae/v1/chat/completions \
    -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
    -d "{\"model\":\"$M\",\"messages\":[{\"role\":\"user\",\"content\":\"nonce $N: $Q\"}],\"max_tokens\":4000,\"temperature\":0.1$2}" \
    | jq -c '{reasoning: .usage.completion_tokens_details.reasoning_tokens, ct: .usage.completion_tokens}'
}
run "default(max)   " ""
run "none           " ',"reasoning_effort":"none"'
run "high           " ',"reasoning_effort":"high"'
run "max explicit   " ',"reasoning_effort":"max"'
```

Expected shape, from verified runs on 2026-12-09:

```
default(max)     {"reasoning":152,"ct":271}
none             {"reasoning":0,"ct":177}
high             {"reasoning":106,"ct":224}
max explicit     {"reasoning":207,"ct":328}
```

The signal is the relationship, not these exact counts, which move with the
prompt and the model's own sampling. The default must be far above `high`, in
the same range as an explicit `max`, and `none` must be `reasoning: 0`. Give the
run several seconds of room: `max_tokens` must be large enough that a thinking
run is not truncated into `content: null`.

### What silently removes this setting again

Two events drop the stored value, and both look harmless in the logs.

A **served-id change** used to be handled as a delete plus a register, and
registration rebuilds the row from `_register_payload`, which never writes
`reasoning_effort`. The controller now patches the name in place instead, so a
rename preserves the value. This is why a rollout that flips the served name
between `DeepSeek-V4.1-Flash-1017` and `DeepSeek-V4.1-Flash` no longer costs the
setting.

A **failed `/v1/models` probe during a rollout** makes discovery substitute the
deployment uuid for the model id, which is not a rename. Models carry
`model_id_is_fallback` for that case, and the controller reconciles only routing
state for such a row, never identity.

Neither fix is a substitute for the check: after any controller rollout or host
replacement, re-read the row and re-run the probe above. If the value is gone,
re-run the apply step. See
`docs/platform/discovery-controller/logic-map-and-code-smell-audit.md` for the
code paths.

### Setting it from the Admin UI instead

The UI also works, because the edit form round-trips every `litellm_params` key
through the LiteLLM Params JSON textarea. Open
`https://litellm.ecouncil.ae/ui/models-and-endpoints/?model=<model-id>`, choose
the Ready row, Edit Settings, and add `"reasoning_effort": "max"` to
`litellm_params`.

Prefer the script for this. It patches only the one key, verifies the write, and
records what it changed, while a UI save rewrites the whole parameter blob
including keys you did not intend to touch.

Do not use `extra_body.chat_template_kwargs.thinking: true` for this. It is the
raw SGLang switch, it pins thinking on with no effort tier, and it lives on a
field no controller source produces, so it is the first thing lost when a row is
rebuilt. It is the mechanism that failed before `reasoning_effort` became the
sanctioned default.

## Reproducing

`scripts/probes/probe_reasoning.py` runs the probes. Every request carries a unique
nonce so the LiteLLM response cache always misses, and a repeated response id is
flagged as a cache hit, so a cached answer cannot be mistaken for a fresh
generation.

```bash
export PROXY_BASE_URL="https://litellm.ecouncil.ae"
export LITELLM_API_KEY="sk-..."

python3 scripts/probes/probe_reasoning.py --list
python3 scripts/probes/probe_reasoning.py --label kimi --repeat 3 --summary
python3 scripts/probes/probe_reasoning.py --probe 'tag|model|{"reasoning_effort":"low"}'
```

Two cautions when reading results. LiteLLM response caching is on, so any probe
that reuses a prompt without a nonce will serve a stale body. And at a low
`max_tokens` a thinking model burns the whole budget on reasoning and returns
`content: null`, so empty content is itself a thinking-on signal.
