# vLLM-SR d3-turbo (SystemOne decisions): Curl Guide

> **Scope**: How to call `vllm-sr/d3-turbo` through the LiteLLM gateway at
> `/v1/systemone` and `/v1/decisions`: text and JSON state, typed questions,
> calibrated answers, and what currently does and does not reach the model for
> image, box and asset inputs. Responses below were captured from the production
> gateway on 2026-12-21 and are shown as returned.
>
> **Related docs**: [GATEWAY_GUIDE.md](GATEWAY_GUIDE.md) (gateway auth),
> [KARPO_DECISION_GUIDE.md](KARPO_DECISION_GUIDE.md) (the other SystemOne
> decision model), the [d3-turbo model card](https://huggingface.co/vllm-sr/d3-turbo),
> the [d3-turbo-FP8 model card](https://huggingface.co/vllm-sr/d3-turbo-FP8)
> (FP8 decoder projections, 31.9 GB of weights), and the
> [d3-turbo-FP8 assets tree](https://huggingface.co/vllm-sr/d3-turbo-FP8/tree/main/assets)

## What this model actually is

`d3-turbo` is a **decision model** of the Decision 3.0 family, with a Qwen3.5
27B backbone (26.09B parameters including a 0.46B vision encoder) and a code
readout head. It does not generate text. A request gives it a state (text, a
JSON object, or an array) and typed questions, and it returns one calibrated
probability distribution per question

The gateway serves it through Flide's `d3` format, which puts the shared state
in a prefix read once and each question in its own branch, then reads the final
hidden state against a 255-row readout (`A`, `B`, ...). The response carries a
top-level `meta` object with the format name and engine timings. `meta` is
useful for debugging and is not part of the SystemOne contract

Three question types are available through the gateway (the gateway schema also
accepts `box`, but the deployment drops or rejects it, as section 4 shows):

| System One type | OpenAI Decisions type | Use when | Returns |
|---|---|---|---|
| `noul`   | `predicate` | A yes/no judgement call | probability the answer is true |
| `choice` | `choice`    | One of N named options | the winning option plus per-option probabilities and confidence |
| `score`  | `score`     | An ordered scale | weighted mean index plus per-level probabilities, legend and confidence |

The state is the thing being decided about, not a prompt to continue. Put facts
(dates, policies, records, JSON) in `state` and the questions in `questions`.

Base URL for every example: `https://litellm.ecouncil.ae`

Auth: `Authorization: Bearer <your-api-key>`

Use the exact gateway model id `vllm-sr/d3-turbo`. The model card's shorter name
`vllm-sr/d3` is not accepted by this key (`403 key_model_access_denied`)

## Endpoints

| Method | Path | Working? |
|---|---|---|
| `POST` | `/v1/systemone` | **yes**, System One format |
| `POST` | `/systemone`   | **yes**, same handler without the `/v1` prefix |
| `POST` | `/v1/decisions` | **yes**, OpenAI Decisions format |
| `POST` | `/decisions`   | **yes**, same handler without the `/v1` prefix |
| `GET`  | `/v1/models`   | yes, lists `vllm-sr/d3-turbo` |
| `POST` | `/v1/chat/completions` | no, pod answers 404 `Not Found` |
| `POST` | `/v1/embeddings`       | no, pod answers 404 `Not Found` |
| `POST` | `/v1/rerank`           | no, pod answers 404 `Not Found` |

The 404 routes count as router failures. After probing them, the decision routes
return 429 `all_deployments_in_cooldown` for 30 seconds, then recover to 200

## System One request shape (`/v1/systemone`)

```json
{
  "model": "vllm-sr/d3-turbo",
  "state": <string | object | array>,
  "questions": {
    "<question-id>": <question>,
    ...
  }
}
```

- `state` may be a plain string, a JSON object, or an array. Non-string state is
  rendered as JSON, so you do not need to flatten it into prose
- `questions` is a map keyed by your own question id (1 to 128 through the
  gateway). The response answers use the same keys
- `noul`: `{"type": "noul", "instructions": "...", "criteria": {"true": "...", "false": "..."}}`.
  The gateway requires at least one of `instructions` or `criteria`; always send
  `instructions`
- `choice`: `{"type": "choice", "instructions": "...", "criteria": {"<label>": "<description or null>"}}`.
  The `criteria` map holds 1 to 255 options
- `score`: `{"type": "score", "instructions": "...", "criteria": ["lowest", "...", "highest"]}`.
  The model requires 2 to 10 levels, ordered from lowest to highest. The gateway
  schema accepts 1 level, but the pod rejects it with a 422; always send at least 2

## 1. Return-policy triage (all three question types)

```bash
KEY="Authorization: Bearer <your-api-key>"
BASE=https://litellm.ecouncil.ae

curl -s -X POST "$BASE/v1/systemone" \
  -H "$KEY" -H "Content-Type: application/json" \
  -d '{
    "model": "vllm-sr/d3-turbo",
    "state": "Order 1182: the customer asks to return a blender bought 45 days ago. Policy: returns within 30 days.",
    "questions": {
      "eligible": {
        "type": "noul",
        "instructions": "Is the return eligible under the policy?"
      },
      "action": {
        "type": "choice",
        "instructions": "What should the agent do?",
        "criteria": {
          "refund": "Issue a full refund",
          "decline": "Politely decline the return",
          "escalate": "Escalate to a supervisor"
        }
      },
      "severity": {
        "type": "score",
        "instructions": "How urgent is this request?",
        "criteria": ["Can wait", "Normal", "Urgent", "Critical"]
      }
    }
  }'
```

Live response (measured 0.13 s through the gateway, 236 input tokens):

```json
{"model":"vllm-sr/d3-turbo","answers":{"eligible":{"type":"noul","noul":5.1e-05},"action":{"type":"choice","choice":"decline","confidence":0.995417,"probabilities":{"refund":4.4e-05,"decline":0.996945,"escalate":0.003012}},"severity":{"type":"score","score":0.511077,"confidence":0.488923,"legend":{"0":"Can wait","1":"Normal","2":"Urgent","3":"Critical"},"probabilities":{"0":0.525294,"1":0.443413,"2":0.026216,"3":0.005077}}},"usage":{"input_tokens":236,"output_tokens":0},"meta":{"format":"d3","tokens":236,"timing":{"plan_s":0.005200503394007683,"queue_s":0.0002065896987915039,"forward_s":0.021305164322257042,"gpu_wait_s":0.022118043154478073,"total_s":0.028825942426919937},"path":"graph","round":1}}
```

Reading it: the model puts essentially zero probability on eligibility, is 99.5%
sure the action is `decline`, and places urgency between "Can wait" and "Normal"
(0.51 on the 0..3 index, mass split 0.53/0.44 between levels 0 and 1). You can
gate a decline on `eligible.noul < 0.1` and `action.confidence > 0.95`

## 2. Structured invoice state

```bash
curl -s -X POST "$BASE/v1/systemone" \
  -H "$KEY" -H "Content-Type: application/json" \
  -d '{
    "model": "vllm-sr/d3-turbo",
    "state": {
      "invoice": {"vendor": "Acme", "total": 1250.0, "currency": "USD", "status": "overdue"},
      "customer": {"tier": "enterprise", "notes": "asked twice for an update"}
    },
    "questions": {
      "overdue": {
        "type": "noul",
        "instructions": "Is the invoice overdue?"
      },
      "above_1000": {
        "type": "noul",
        "instructions": "Is the total above 1000 USD?"
      },
      "priority": {
        "type": "choice",
        "instructions": "How should finance prioritise this?",
        "criteria": {
          "low": "within a month",
          "normal": "within two weeks",
          "high": "this week",
          "urgent": "today"
        }
      }
    }
  }'
```

Live response (measured 0.14 s through the gateway, 256 input tokens):

```json
{"model":"vllm-sr/d3-turbo","answers":{"overdue":{"type":"noul","noul":0.999903},"above_1000":{"type":"noul","noul":0.999913},"priority":{"type":"choice","choice":"high","confidence":0.732329,"probabilities":{"low":0.001336,"normal":0.016479,"high":0.799247,"urgent":0.182939}}},"usage":{"input_tokens":256,"output_tokens":0},"meta":{"format":"d3","tokens":256,"timing":{"plan_s":0.004043161869049072,"queue_s":0.00015391036868095398,"forward_s":0.020871661603450775,"gpu_wait_s":0.021673478186130524,"total_s":0.026904325932264328},"path":"graph","round":1}}
```

## 3. Multi-question fan-out

One state read serves many questions in one round trip. A 16-question `noul`
batch over a billing complaint returned all 16 answers in 0.18 s from 888 input
tokens, with the issue named in the state (`issue 3 is billing`) scoring 0.999304
and unrelated issue numbers staying below 0.009. A 128-question request was also
accepted (200, 6,228 input tokens, 0.47 s), matching the gateway cap

## 4. Images, the HF assets, and remaining media gaps

### Working image request

The gateway forwards top-level `images` on `/v1/systemone` and `input_image` on
`/v1/decisions` to the `hosted_vllm` decision deployment now that
`HostedVLLMDecisionsConfig` sets `supports_images = True` and
`inlines_remote_images = True`. Flide d3 reads top-level images in the shared
prefix, so every `noul`, `choice` and `score` question sees them

Images must be strings: a `data:image/<type>;base64,<bytes>` data URL or an
http(s) URL, which the gateway fetches and inlines. Two other forms do not work.
A `{content_type, base64}` object passes the gateway schema but the pod rejects
it with 422 `images: each image is a data URL or base64 string`, and a bare
base64 string without the `data:` prefix is dropped as if no image was sent

Verified on 2026-12-21 through the production gateway after the `jya0-v1.108.33`
rollout: `example-panda.jpg` as a data URL returned 200 on 1,195 input tokens with
`animal: 0.945055` and `kind: panda` at 0.78346 confidence. The same image passed
as the Hugging Face `http(s)` URL returned the same answer on 1,195 tokens after
the gateway inlined it

```bash
python3 - <<'PY'
import base64, json

panda = "data:image/jpeg;base64," + base64.b64encode(open("example-panda.jpg", "rb").read()).decode()
body = {
    "model": "vllm-sr/d3-turbo",
    "state": "A photo of an animal.",
    "images": [panda],
    "questions": {
        "animal": {"type": "noul", "instructions": "Does this photo show a panda?"},
        "kind": {
            "type": "choice",
            "instructions": "What kind of animal is it?",
            "criteria": {"panda": "A giant panda", "dog": "A dog", "cat": "A cat"},
        },
    },
}
open("d3_image_req.json", "w").write(json.dumps(body))
PY

curl -s -X POST "$BASE/v1/systemone" \
  -H "$KEY" -H "Content-Type: application/json" \
  --data-binary @d3_image_req.json
```

Live response (production gateway, 1,195 input tokens):

```json
{"model":"vllm-sr/d3-turbo","answers":{"animal":{"type":"noul","noul":0.945055},"kind":{"type":"choice","choice":"panda","confidence":0.78346,"probabilities":{"panda":0.85564,"dog":0.017558,"cat":0.126802}}},"usage":{"input_tokens":1195,"output_tokens":0},"meta":{"format":"d3","tokens":1195,"timing":{"plan_s":0.01954779587686062,"queue_s":0.0002241171896457672,"forward_s":0.0895511656999588,"gpu_wait_s":0.090444166213274,"total_s":0.11112389899790287},"path":"graph","round":1}}
```

The `/v1/decisions` route forwards the same image as `input_image`: with the
same panda and `predicate`/`choice` questions it returned `animal: 0.945055`
and `kind: panda` at `0.78346` on 1,195 input tokens, for both a data URL and an
http(s) URL

### What the HF assets are for

All example assets on the
[d3-turbo-FP8 assets tree](https://huggingface.co/vllm-sr/d3-turbo-FP8/tree/main/assets)
download and are valid images and video. The ones used by the model card
quickstart, and what they test when run through a runtime that supports media:

| Asset | Size | Used for | Expected output |
|---|---|---|---|
| `example-frisbee.jpg` | 1280x1600 JPEG | Four `box` questions about one photo | `example-box.jpg`, an annotated result figure (frisbee 0.99, tail 0.98, orange cone 1.00, camera 0.27) |
| `example-panda.jpg` | 1280x848 JPEG | Input animal for images-in-options | `example-options.jpg`, an annotated result figure (option `b` at 99.96%) |
| `example-option-a.jpg`, `example-option-b.jpg`, `example-option-c.jpg` | 1200x1600, 1280x848, 1280x853 JPEG | The three image options, raccoon, red panda, owl | Option `b`, the matching red panda |
| `example-hummingbird.mp4` | 567,906 bytes | 11-second clip for a `track` question at 2 updates per second | `example-track.jpg`, an annotated frame grid |

`example-box.jpg`, `example-options.jpg`, and `example-track.jpg` are annotated
result figures, not model inputs. `banner.png`, `ask-once.png`,
`index-areas.png`, and `index-rank.png` are documentation figures

### What still does not reach the model

The images-in-options, Box and video-tracking tests cannot be replicated through
this gateway yet. `assets` and `videos` are still not declared by the
`hosted_vllm` decisions config, `box` is still dropped or rejected, and `track`
is not in the gateway schema. The Flide `d3` format also only renders `noul`,
`choice` and `score`, ignores `assets` and `videos`, reads top-level `images`
only (not `image_url` inside `state`), and rejects `box`

Verified before and after the image-forwarding fix:

| Where you put the data | Reaches d3-turbo? | Evidence |
|---|---|---|
| `images` list on `/v1/systemone` as a data URL or http(s) URL | **yes**, verified on prod | Before the fix, with and without `images` returned identical answers and `input_tokens: 153`; after the fix, `example-panda.jpg` returned 1,195 input tokens on the production gateway with `animal: 0.945055` and `kind: panda` at 0.78346 |
| `images` entry as `{content_type, base64}` object | no, rejected | 422 `images: each image is a data URL or base64 string` from the pod |
| `images` entry as a bare base64 string (no `data:` prefix) | no, silently dropped | Returned 200 on 153 input tokens, identical to the text-only baseline with the same answers |
| `/v1/decisions` `input_image` part (data URL or http(s) URL) | **yes**, verified on prod | Production gateway returned `animal: 0.945055` and `kind: panda` at 0.78346 on 1,195 input tokens |
| `assets` map on `/v1/systemone` | no, silently dropped | The same images-in-options request with and without `assets` returned identical answers and `input_tokens: 110`; Flide d3 ignores assets |
| `videos` on `/v1/systemone` with a `noul` question | no, silently dropped | Returned 200 on 99 input tokens, identical to the 99-token text-only baseline; when videos reach Flide d3 it returns 422 `d3: videos are not supported yet` |
| `box` question alone on `/v1/systemone` | no, rejected | 400 `hosted_vllm does not support parameters: ['box questions'], ... dropping them leaves no questions to answer` |
| `box` plus a `noul` question | box dropped, `noul` answered on the state | Returned 200 with only the `noul` key in `answers` |
| `track` question | no, rejected by gateway schema | 400: input tag `track` does not match `noul`, `choice`, `score`, `box` |
| `state` `image_url` part (data URL or http(s) URL) | no | Flide d3 renders it as text, not an image: a 336x336 two-tone PNG produced 1,978 input tokens and a near-uniform red 0.5166 answer |
| `/v1/decisions` `input_json` part | no | Alone it returns 400 `dropping them leaves no input to decide on`; alongside `input_text` it returns 200 but the JSON is ignored (94 tokens, identical to the 94-token text-only baseline) |
| `state` as a JSON object or array | yes, as text | Verified in example 2 |
| top-level `images` or `assets` on `/v1/decisions` | not exposed | Use `input_image` for images |

To replicate the model card's Box, images-in-options and video-tracking tests,
run them through a runtime that accepts them, such as the model's own
`AutoModel` / `load_d3` path or `vllm-srun serve`, rather than this gateway

## 5. OpenAI Decisions format (`/v1/decisions`)

The OpenAI-shaped route works for text state. Answers come back in the same order
as `questions`; give each question a unique `name` so you can match them

```bash
curl -s -X POST "$BASE/v1/decisions" \
  -H "$KEY" -H "Content-Type: application/json" \
  -d '{
    "model": "vllm-sr/d3-turbo",
    "input": "Order 1182: the customer asks to return a blender bought 45 days ago. Policy: returns within 30 days.",
    "questions": [
      {"type": "predicate", "name": "eligible", "instructions": "Is the return eligible under the policy?"},
      {
        "type": "choice", "name": "action", "instructions": "What should the agent do?",
        "choices": [
          {"value": "refund", "description": "Issue a full refund"},
          {"value": "decline", "description": "Politely decline the return"},
          {"value": "escalate", "description": "Escalate to a supervisor"}
        ]
      },
      {
        "type": "score", "name": "severity", "instructions": "How urgent is this?",
        "levels": [
          {"label": "low", "description": "can wait"},
          {"label": "normal"},
          {"label": "urgent"},
          {"label": "critical"}
        ]
      }
    ]
  }'
```

Live response (measured 0.12 s through the gateway, 236 input tokens):

```json
{"model":"vllm-sr/d3-turbo","answers":[{"type":"predicate","name":"eligible","probability":5.1e-05},{"type":"choice","name":"action","choice":"decline","probabilities":[{"value":"refund","probability":4.4e-05},{"value":"decline","probability":0.996945},{"value":"escalate","probability":0.003012}],"confidence":0.995417},{"type":"score","name":"severity","score":0.674264,"probabilities":[{"value":0,"label":"low","probability":0.362526},{"value":1,"label":"normal","probability":0.606218},{"value":2,"label":"urgent","probability":0.02572},{"value":3,"label":"critical","probability":0.005535}],"confidence":0.600683}],"usage":{"input_tokens":236,"input_tokens_details":{"cached_tokens":0,"cache_write_tokens":0},"output_tokens":0,"output_tokens_details":{"reasoning_tokens":0},"total_tokens":236}}
```

In this format `choices` entries are objects with `value` and optional
`description`, not bare strings, and `levels` entries are objects with `label`
and optional `description`. Sending bare strings returns a 400 validation error
before the pod is called. `input_image` is forwarded as a data URL or http(s)
URL (both verified on prod); `input_json` alone is rejected with 400 and
alongside text is ignored; `track` is not usable through the gateway

## Limits

- **Questions per request**: 1 to 128 through the gateway. 128 was accepted and
  answered; 129 is a 400. The model card benchmarks up to 255 questions about one
  photo, but the gateway's pydantic layer caps requests at 128
- **Choice options**: 1 to 255. 0 and 256 are both 400 from the gateway
- **Score levels**: 2 to 10 for this model. 1 passes the gateway schema and then
  returns 422 `score criteria must be an ordered list of 2 to 10 levels` from the
  pod; 11 is a 400 from the gateway
- **Length**: the checkpoint's `validated_length` is 32,768 tokens per question
  (the model card also documents 131,072 with `long_context=True`, but the
  gateway does not expose `long_context`). Nothing is truncated by the model; a
  question over the cap is rejected
- **No generation parameters**: temperature, seed, top_p and streaming are not
  supported. Repeated identical calls are not byte-identical
- **`output_tokens` is always 0** on both formats because there are no generated
  tokens. Cost trackers must use `input_tokens`. The OpenAI format also reports
  `total_tokens` equal to `input_tokens`
- **Media through the gateway**: `images` on `/v1/systemone` and `input_image`
  on `/v1/decisions` are forwarded as `data:image/...;base64,...` data URLs or
  http(s) URLs (the gateway inlines remote URLs). `{content_type, base64}`
  objects and bare base64 strings do not work. `assets` and `videos` are still
  dropped silently, `box` is dropped or rejected, and `track` is not in the
  gateway schema. See section 4 for the verified matrix

## Error behaviour we verified

| Request | Status | Body |
|---|---|---|
| unknown question `type` | 400 | `Invalid Decisions request: ... Input tag 'magic' found using 'type' does not match any of the expected tags: 'noul', 'choice', 'score', 'box'` |
| `noul` with neither `instructions` nor `criteria` | 400 | `A noul question requires instructions or criteria` |
| `/v1/decisions` with only `input_json` | 400 | `hosted_vllm does not support parameters: ['input_json'], ... dropping them leaves no input to decide on` |
| `/v1/systemone` `images` entry as `{content_type, base64}` | 422 | `Hosted_vllmException - ... images: each image is a data URL or base64 string` |
| model `vllm-sr/d3` rather than `vllm-sr/d3-turbo` | 403 | `The requested model 'vllm-sr/d3' is not available for this API key, or the model name is invalid` |
| 129 questions | 400 | `Dictionary should have at most 128 items after validation, not 129` |
| score with 1 level | 422 | `Hosted_vllmException - ... question 's': score criteria must be an ordered list of 2 to 10 levels` |
| score with 11 levels | 400 | `Value should have at most 10 items after validation, not 11` |
| choice with 0 or 256 options | 400 | `Dictionary should have at least 1 item after validation, not 0` / `at most 255 items after validation, not 256` |
| `box` question alone | 400 | `hosted_vllm does not support parameters: ['box questions'], ... dropping them leaves no questions to answer` |
| `track` question | 400 | `Input tag 'track' found using 'type' does not match any of the expected tags: 'noul', 'choice', 'score', 'box'` |
| `POST /v1/chat/completions`, `/v1/embeddings`, `/v1/rerank` | 404 | `Hosted_vllmException - {"detail":"Not Found"}` from the pod |
| decision route while deployment is in cooldown | 429 | `No deployments available for selected model ... All deployments for selected model are in cooldown` |

The cooldown is 30 seconds after router failures caused by the 404 routes above.
Waiting about 35 seconds and retrying `/v1/systemone` or `/v1/decisions` recovers
to 200

## Reading confidences like a pro

The output is a calibrated distribution, so use the probabilities rather than
only the top answer:

- gate a `noul` action on a threshold, for example `noul > 0.6` to page or
  `noul < 0.05` to auto-approve
- treat `choice` and `score` answers with low `confidence`, or nearly uniform
  `probabilities`, as ambiguous and route them to a human or a second check
- in a fan-out, use the same state once and ask all independent questions; each
  question gets its own distribution without extra round trips
- the `meta` object on `/v1/systemone` reports engine timings (`plan_s`,
  `queue_s`, `forward_s`, `gpu_wait_s`, `total_s`) and the execution path; do not
  depend on it for answers

## When not to use d3-turbo through this gateway

| Task | Use instead |
|---|---|
| Open-ended chat or assistant replies | any generative model on the gateway |
| Long-form text generation or summarising | same |
| Text embeddings or reranking | a dedicated embedding or rerank model |
| Streaming voice or chat | a TTS / STT stack |
| Box questions, images-in-options, or video tracking | a serving path that supports those question types and inputs; the current gateway drops or rejects them (section 4) |

This model is the decision layer. Pair it with a generative model for anything
that writes prose
