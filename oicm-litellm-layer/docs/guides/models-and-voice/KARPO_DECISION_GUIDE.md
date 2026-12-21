# MachinePulseAI karpo-decision-31B (SystemOne decisions): Curl Guide

> **Scope**: How to call `MachinePulseAI/karpo-decision-31B` through the LiteLLM
> gateway at `/v1/systemone` and `/v1/decisions`: policy and triage decisions,
> structured state, multi-question fan-out, and image inputs.
> Responses below were captured from the production gateway on 2026-12-21 and
> are shown as returned.
>
> **Related docs**: [GATEWAY_GUIDE.md](GATEWAY_GUIDE.md) (gateway auth), the
> [model card](https://huggingface.co/MachinePulseAI/karpo-decision-31B) and
> the `karpo-decision` README for the underlying engine and TypeSafe System One
> compatibility rules

## What this model actually is

`karpo-decision-31B` is a **decision model** with a Gemma 4 31B backbone,
served here from the pre-quantized FP8 checkpoint on one H200 behind a batch
wrapper. It does not generate text. A request gives it a state (text, JSON
object, chat turns, or images) and a typed question schema, and it returns one
calibrated probability distribution per question in a single forward pass.

Three question types exist in both gateway formats:

| System One type | OpenAI Decisions type | Use when | Returns |
|---|---|---|---|
| `noul`   | `predicate` | A yes/no judgement call | probability the answer is true |
| `choice` | `choice`    | One of N named options | the winning option plus per-option probabilities and confidence |
| `score`  | `score`     | An ordered scale | weighted mean index plus per-level probabilities, legend and confidence |

The state is the thing being decided about, not a prompt to continue. Put facts
(dates, policies, records, images) in `state` and the questions in `questions`.

Base URL for every example: `https://litellm.ecouncil.ae`

Auth: `Authorization: Bearer <your-api-key>`

## Endpoints

| Method | Path | Working? |
|---|---|---|
| `POST` | `/v1/systemone` | **yes**, System One format, best path for structured state and images |
| `POST` | `/systemone`   | **yes**, same handler without the `/v1` prefix |
| `POST` | `/v1/decisions` | **yes**, OpenAI Decisions format over plain-text input |
| `POST` | `/decisions`   | **yes**, same handler without the `/v1` prefix |
| `GET`  | `/v1/models`   | yes, lists `MachinePulseAI/karpo-decision-31B` |
| `POST` | `/v1/chat/completions` | no, pod answers 404 `not found` |
| `POST` | `/v1/embeddings`       | no, pod answers 404 `not found` |
| `POST` | `/v1/rerank`           | no, pod answers 404 `not found` |

The pod serves only `POST /v1/systemone` and `GET /healthz`; LiteLLM translates
`/v1/decisions` into a System One request before calling it. Calling the chat,
embedding or rerank routes returns a 404 from the pod and counts as a router
failure, so repeated probes can put the deployment in LiteLLM's 30 second
cooldown and make the decision routes return 429 `all_deployments_in_cooldown`.
Send decision requests only to the four routes above.

## System One request shape (`/v1/systemone`)

```json
{
  "model": "MachinePulseAI/karpo-decision-31B",
  "state": <string | object | array>,
  "questions": {
    "<question-id>": <question>,
    ...
  }
}
```

- `state` may be a plain string, a JSON object, or an array of records or chat
  turns. A JSON object is passed through as structured state, so you do not need
  to flatten it into prose.
- `questions` is a map keyed by your own question id (1 to 128 entries). The
  response answers use the same keys.
- `noul`: `{"type": "noul", "instructions": "...", "criteria": {"true": "...", "false": "..."}}`.
  The gateway requires at least one of `instructions` or `criteria`; always send
  `instructions`.
- `choice`: `{"type": "choice", "instructions": "...", "criteria": {"<label>": "<description or null>"}}`.
  The `criteria` map holds 1 to 255 options.
- `score`: `{"type": "score", "instructions": "...", "criteria": ["lowest", "...", "highest"]}`.
  The gateway schema accepts 1 to 10 levels, but the pod requires at least 2:
  one level returns 422 `a score needs at least two levels`.
- `box` questions are not supported by Karpo and are rejected by the gateway on
  this hosted_vllm deployment.

## 1. Return-policy triage (all three question types)

```bash
KEY="Authorization: Bearer <your-api-key>"
BASE=https://litellm.ecouncil.ae

curl -s -X POST "$BASE/v1/systemone" \
  -H "$KEY" -H "Content-Type: application/json" \
  -d '{
    "model": "MachinePulseAI/karpo-decision-31B",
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

Live response (captured on the production gateway, 328 input tokens):

```json
{
  "model": "MachinePulseAI/karpo-decision-31B",
  "answers": {
    "eligible": {
      "type": "noul",
      "noul": 2.9623350152732734e-05
    },
    "action": {
      "type": "choice",
      "choice": "decline",
      "confidence": 0.9973624542017085,
      "probabilities": {
        "refund": 0.00016091845031220443,
        "decline": 0.9982416361344725,
        "escalate": 0.0015974454152153466
      }
    },
    "severity": {
      "type": "score",
      "score": 0.752990586397553,
      "confidence": 0.724911089488175,
      "legend": {"0": "Can wait", "1": "Normal", "2": "Urgent", "3": "Critical"},
      "probabilities": {
        "0": 0.261049162057136,
        "1": 0.7271995840733702,
        "2": 0.009462759284298605,
        "3": 0.0022884945851952194
      }
    }
  },
  "usage": {"input_tokens": 328, "output_tokens": 0},
  "id": "decision-a8d9a9d635f540c094a38df314c71d0c"
}
```

Reading it: the model puts essentially zero probability on eligibility, is 99.7%
sure the action is `decline`, and places urgency between "Normal" and "Urgent"
(0.75 on the 0..3 index, mass concentrated on level 1). You can gate a decline on
`eligible.noul < 0.1` and `action.confidence > 0.95`.

## 2. Structured invoice state

```bash
curl -s -X POST "$BASE/v1/systemone" \
  -H "$KEY" -H "Content-Type: application/json" \
  -d '{
    "model": "MachinePulseAI/karpo-decision-31B",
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

Live response (captured on the production gateway, 345 input tokens):

```json
{
  "model": "MachinePulseAI/karpo-decision-31B",
  "answers": {
    "overdue": {"type": "noul", "noul": 0.9999753127652149},
    "above_1000": {"type": "noul", "noul": 0.9999639706339764},
    "priority": {
      "type": "choice",
      "choice": "urgent",
      "confidence": 0.794863311448433,
      "probabilities": {
        "low": 0.0003012858236008082,
        "normal": 0.001052760759332686,
        "high": 0.1524984698307418,
        "urgent": 0.8461474835863247
      }
    }
  },
  "usage": {"input_tokens": 345, "output_tokens": 0},
  "id": "decision-fc5920de6d8e4796bcc072ebee02a279"
}
```

## 3. Multi-question fan-out

One state read by the schema head can answer many decisions in one round trip.
A 16-question `noul` batch over a billing complaint returned all 16 answers in
0.20 s with 1,386 input tokens, and the question matching the issue called out
in the state (`issue 3 is billing`) scored 0.998294 while unrelated aspects
stayed below 0.003. A 128-question request was accepted too: 200 in 3.1 s on
9,715 input tokens, matching the gateway cap.

## 4. Images in state (`/v1/systemone`)

Karpo reads data URL images embedded as OpenAI-style `image_url` parts in the
state (and in question instructions or criteria). For a page or screen capture,
put the part at `state.viewport_screenshot`. The `image_url` value is an object
with `url`, and `url` must be a `data:image/<type>;base64,<bytes>` URL: a remote
http(s) URL in a state part returns 400 `an image must be a data:image/... URL`,
and a plain string in place of the object makes the pod fail with a 500 encode
error. Top-level `images` on `/v1/systemone` accept http(s) URLs, and the gateway
fetches and inlines them before calling the pod.

```bash
python3 - <<'PY'
import base64, json, struct, zlib

def two_tone_png(width=336, height=336, left=(220, 20, 20), right=(20, 20, 220)):
    row = b"\x00" + b"".join(bytes(left if x < width // 2 else right) for x in range(width))
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xffffffff)
    png = (b"\x89PNG\r\n\x1a\n"
           + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(row * height))
           + chunk(b"IEND", b""))
    return base64.b64encode(png).decode()

body = {
    "model": "MachinePulseAI/karpo-decision-31B",
    "state": {
        "note": "Screenshot attached.",
        "viewport_screenshot": {
            "type": "image_url",
            "image_url": {"url": f"data:image/png;base64,{two_tone_png()}"},
        },
    },
    "questions": {
        "left_color": {
            "type": "choice",
            "instructions": "What color is the LEFT half of the image?",
            "criteria": {
                "red": "pure red",
                "green": "pure green",
                "blue": "pure blue",
                "yellow": "pure yellow",
            },
        },
        "has_text": {
            "type": "noul",
            "instructions": "Does the image contain any text?",
        },
    },
}
open("/tmp/karpo_image_req.json", "w").write(json.dumps(body))
PY

curl -s -X POST "$BASE/v1/systemone" \
  -H "$KEY" -H "Content-Type: application/json" \
  --data-binary @/tmp/karpo_image_req.json
```

Live response (captured on the production gateway, 764 input tokens):

```json
{
  "model": "MachinePulseAI/karpo-decision-31B",
  "answers": {
    "left_color": {
      "type": "choice",
      "choice": "red",
      "confidence": 0.9996924966039619,
      "probabilities": {
        "red": 0.9997693724529714,
        "green": 0.00001765596395351062,
        "blue": 0.000193992466243328,
        "yellow": 0.00001897911683180108
      }
    },
    "has_text": {"type": "noul", "noul": 0.00010646530305575583}
  },
  "usage": {"input_tokens": 764, "output_tokens": 0},
  "id": "decision-392edd1c61884b8d812cb09d1d920765"
}
```

The first image request after the pod has been idle pays a ~3 s lazy vision
initialisation on the server. Warm it before opening live vision traffic.

### Image and structured part routing

The gateway routes through LiteLLM's `hosted_vllm` decisions config. After the
`HostedVLLMDecisionsConfig` fix (`supports_images = True`,
`inlines_remote_images = True`), top-level `images` on `/v1/systemone` and
`input_image` on `/v1/decisions` are forwarded to the pod. `assets` is still
undeclared and dropped silently; `input_json` is dropped when accompanied by
text and rejected with 400 when it is the only input:

| Where you put the data | Reaches Karpo? |
|---|---|
| `image_url` part inside `state` (for example `state.viewport_screenshot`) or inside a question's `instructions` or `criteria`, with a `data:image/...` URL | **yes**; production returned 764 input tokens and `left_color: red` at 0.999692 |
| `image_url` part inside `state` with a remote http(s) URL, or a plain string instead of the `{url}` object | no; causes 400 `an image must be a data:image/... URL` or a 500 encode error |
| `state` as a JSON object or array | **yes** |
| top-level `images` array on `/v1/systemone` as a data URL or http(s) URL | **yes**; production returned 759 input tokens and `left_color: red` at 0.999758 (770 tokens with the remote-URL panda image) |
| top-level `images` entry as a `{content_type, base64}` object | no; rejected with 400 `an image must be a data:image/... URL` |
| `/v1/decisions` `input_image` content part as a data URL or http(s) URL | **yes**; production returned `left_color: red` at 0.999758 on 759 input tokens |
| top-level `assets` map on `/v1/systemone` | no, silently dropped by the gateway; the assets-only request returned 232 input tokens and the same answers as the 232-token text-only baseline, while the state image returned 764 tokens |
| `/v1/decisions` `input_json` content part | no; alone it returns 400 `dropping them leaves no input to decide on`, and alongside `input_text` it returns 200 with the JSON ignored (128 tokens, identical to the 128-token text-only baseline) |

The image routing above was verified through the production gateway on
2026-12-21 after the `jya0-v1.108.33` rollout.

For structured facts or images, use `/v1/systemone` with `state` (images in
`state` remain valid); the gateway also forwards images as top-level `images` or
as `/v1/decisions` `input_image`. For `/v1/decisions`,
send plain text `input` (or text message parts) and put structured facts in that
text; an `input_json` part alone is rejected with 400 and alongside text returns
200 with the JSON ignored

## 5. OpenAI Decisions format (`/v1/decisions`)

The OpenAI-shaped route works for text this model can decide on. Answers come
back in the same order as `questions`; give each question a unique `name` so you
can match them.

```bash
curl -s -X POST "$BASE/v1/decisions" \
  -H "$KEY" -H "Content-Type: application/json" \
  -d '{
    "model": "MachinePulseAI/karpo-decision-31B",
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

Live response (captured on the production gateway, 327 input tokens):

```json
{
  "model": "MachinePulseAI/karpo-decision-31B",
  "answers": [
    {"type": "predicate", "name": "eligible", "probability": 2.0979574427726848e-05},
    {
      "type": "choice",
      "name": "action",
      "choice": "decline",
      "probabilities": [
        {"value": "refund", "probability": 0.00017768815832227167},
        {"value": "decline", "probability": 0.997773251492116},
        {"value": "escalate", "probability": 0.002049060349561682}
      ],
      "confidence": 0.9966598772381741
    },
    {
      "type": "score",
      "name": "severity",
      "score": 0.6526344439431764,
      "probabilities": [
        {"value": 0, "label": "low", "probability": 0.3642430645059585},
        {"value": 1, "label": "normal", "probability": 0.6213913034759867},
        {"value": 2, "label": "urgent", "probability": 0.011853755586974794},
        {"value": 3, "label": "critical", "probability": 0.002511876431080034}
      ],
      "confidence": 0.6188794270449066
    }
  ],
  "usage": {
    "input_tokens": 327,
    "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
    "output_tokens": 0,
    "output_tokens_details": {"reasoning_tokens": 0},
    "total_tokens": 327
  }
}
```

In this format `choices` entries are objects with `value` and optional
`description`, not bare strings, and `levels` entries are objects with `label`
and optional `description`. Sending bare strings returns a 400 validation error
before the pod is called. `input_image` works with a `data:image/...` URL or an
http(s) URL, which the gateway inlines (verified: 759 tokens for the two-tone PNG,
770 tokens for the Hugging Face panda URL).

## Limits

- **Questions per request**: 1 to 128. 128 was accepted (9,715 input tokens,
  3.1 s); over 128 is a 400 from the gateway.
- **Length**: 32,768 tokens per sequence. A request over that limit is split
  into sequences of its questions, each repeating the whole state and images.
- **Request totals**: 120,000 tokens and 64 images across all sequences of one
  request (server defaults, no env override on this deployment). Past either
  limit the pod returns 422 before waiting for a GPU.
- **Images**: each image is scaled to at most 560 tokens. Inline data URLs must
  be base64 PNG/JPEG/WebP. In `state` or question parts the pod takes only
  `data:image/...` URLs (a remote URL returns 400); top-level `images` accept
  http(s) URLs and the gateway fetches and inlines them. The JSON body limit is
  32 MiB, and base64 image data counts toward it.
- **No generation parameters**: temperature, seed, top_p and streaming are not
  supported. Repeated identical calls are not byte-identical.
- **`output_tokens` is always 0** on both formats because there are no
  generated tokens. Cost trackers must use `input_tokens`. The OpenAI format
  also reports `total_tokens` equal to `input_tokens`.

## Error behaviour we verified

| Request | Status | Body |
|---|---|---|
| unknown question `type` | 400 | `Invalid Decisions request: ... Input tag 'magic' found ...` |
| `noul` with neither `instructions` nor `criteria` | 400 | `A noul question requires instructions or criteria` |
| 129 questions | 400 | `Dictionary should have at most 128 items after validation, not 129` |
| `box` question | 400 | `hosted_vllm does not support parameters: ['box questions'] ...` |
| `score` with 1 level | 422 | `Hosted_vllmException - Question 's': a score needs at least two levels` |
| `state` `image_url` with a remote http(s) URL | 400 | `Hosted_vllmException - an image must be a data:image/... URL` |
| top-level `images` entry as `{content_type, base64}` | 400 | `Hosted_vllmException - an image must be a data:image/... URL` |
| `/v1/decisions` with only `input_json` | 400 | `hosted_vllm does not support parameters: ['input_json'], ... dropping them leaves no input to decide on` |
| `POST /v1/chat/completions`, `/v1/embeddings`, `/v1/rerank` | 404 | `Hosted_vllmException - not found` from the pod |
| decision route while deployment is in cooldown | 429 | `No deployments available for selected model ... All deployments for selected model are in cooldown` |

The cooldown is 30 seconds after router failures caused by the 404 routes above.
Waiting about 35 seconds and retrying `/v1/systemone` or `/v1/decisions`
recovers to 200.

## Reading confidences like a pro

The output is a calibrated distribution, so use the probabilities rather than
only the top answer:

- gate a `noul` action on a threshold, for example `noul > 0.6` to page or
  `noul < 0.05` to auto-approve
- treat `choice` and `score` answers with low `confidence`, or nearly uniform
  `probabilities`, as ambiguous and route them to a human or a second check
- in a fan-out, use the same state once and ask all independent questions; each
  question gets its own distribution without extra round trips

## When not to use karpo-decision-31B

| Task | Use instead |
|---|---|
| Open-ended chat or assistant replies | any generative model on the gateway |
| Long-form text generation or summarising | same |
| Text embeddings or reranking | a dedicated embedding or rerank model |
| Streaming voice or chat | a TTS / STT stack |
| Object detection boxes in images | a model that supports `box` questions |

This model is the decision layer. Pair it with a generative model for anything
that writes prose.
