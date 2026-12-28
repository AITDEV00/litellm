# OpenRouter-compatible model endpoints: Usage Guide

> **Scope**: How to call the LiteLLM gateway's OpenRouter-compatible per-model
> endpoint-details route, `GET /api/v1/models/{author}/{slug}/endpoints`, and its
> bare-slug form `GET /api/v1/models/{slug}/endpoints`. The response lists the
> deployments behind one logical model, with per-deployment limits, pricing,
> status, and telemetry
>
> **Related docs**: [GATEWAY_GUIDE.md](../models-and-voice/GATEWAY_GUIDE.md)
> (gateway auth and model listing), [MAPPING-litellm-to-endpoints.md](../../platform/openrouter/MAPPING-litellm-to-endpoints.md)
> (field-by-field source mapping), [LOGIC-MAP-2026-10-07-endpoints-consumer.md](../../platform/openrouter/LOGIC-MAP-2026-10-07-endpoints-consumer.md)
> (request flow and dated live checks), [litellm_openrouter_models_design.md](../../platform/openrouter/litellm_openrouter_models_design.md)
> (design, including section 31)

---

## Overview

The OpenRouter-compatible discovery surface is separate from LiteLLM's own
`GET /v1/models`. The list route `GET /api/v1/models` returns logical models and
gives each model a `links.details` URL that points to this route. One model URL
returns one endpoint object per LiteLLM deployment registered under the model's
routing name

**Gateway URL**: `https://litellm.ecouncil.ae`

**API Key**: `<YOUR_API_KEY>` (a LiteLLM gateway key, `sk-...`)

All requests use `Authorization: Bearer <api_key>`

### URL forms

| Method | Path | Meaning |
|---|---|---|
| `GET` | `/api/v1/models/{author}/{slug}/endpoints` | Author-qualified model id |
| `GET` | `/api/v1/models/{slug}/endpoints` | Bare id with no author; treated as `litellm/{slug}` |

The URL matches the LiteLLM routing model name, the model string a caller sends
in a request body. It does not match the upstream served id reported by a
runtime's `/v1/models`. The two can differ, for example routing
`Qwen/Qwen-Image-2.1` versus served `Qwen-Image-2.1`. The routing name is the
match key because LiteLLM rejects the served id in request bodies. The served id
appears in each endpoint object as `model_name`

A routing name can have multiple deployments, so one URL can return several
endpoint objects

### Canonical ids

An id with no `/` is canonically namespaced under `litellm`. An id that already
contains `/` is unchanged

| Requested path | Canonical id | Result |
|---|---|---|
| `/api/v1/models/Qwen/Qwen3.6-35B-A3B-FP8/endpoints` | `Qwen/Qwen3.6-35B-A3B-FP8` | matches |
| `/api/v1/models/litellm/hamsa-tts/endpoints` | `litellm/hamsa-tts` | matches |
| `/api/v1/models/hamsa-tts/endpoints` | `litellm/hamsa-tts` | matches; same body as above |
| `/api/v1/models/wrong/hamsa-tts/endpoints` | `wrong/hamsa-tts` | 404 |

Visibility is scoped by the API key. A model the key cannot invoke is treated as
unknown and returns 404, not 403

### Base URLs and dev access

Production is `https://litellm.ecouncil.ae`. The dev gateway has no ingress, and
`litellm.ecouncil.ae` fronts production plus the dev broker tunnel path, not the
dev REST gateway. To test dev, forward the dev service and call localhost:

```bash
kubectl -n adeo-litellm port-forward svc/litellm-proxy-dev 14001:4000
```

Then replace the production host with `http://localhost:14001`. Re-run the
port-forward after a dev rollout, which replaces the pod

---

## Request parameters

| Parameter | Type | Default | Bounds | Meaning |
|---|---|---|---|---|
| `offset` | integer | `0` | `>= 0` | Number of deployments to skip |
| `limit` | integer | `50` | `1` to `500` | Maximum number of deployments to return |

`offset` and `limit` slice the model's deployment list before mapping. This
route has no `total_count` and no `links` object; those exist on
`GET /api/v1/models`. An `offset` past the last deployment returns an empty
`endpoints` array

---

## Examples

Set the key once:

```bash
export LITELLM_API_KEY="sk-..."
```

### Author-qualified model

```bash
curl -sS "https://litellm.ecouncil.ae/api/v1/models/Qwen/Qwen3.6-35B-A3B-FP8/endpoints" \
  -H "Authorization: Bearer $LITELLM_API_KEY" | python3 -m json.tool
```

### Bare model, standalone and namespaced forms

```bash
curl -sS "https://litellm.ecouncil.ae/api/v1/models/hamsa-tts/endpoints" \
  -H "Authorization: Bearer $LITELLM_API_KEY" | python3 -m json.tool

curl -sS "https://litellm.ecouncil.ae/api/v1/models/litellm/hamsa-tts/endpoints" \
  -H "Authorization: Bearer $LITELLM_API_KEY" | python3 -m json.tool
```

### Paginated

```bash
curl -sS "https://litellm.ecouncil.ae/api/v1/models/Qwen/Qwen3.6-35B-A3B-FP8/endpoints?offset=0&limit=50" \
  -H "Authorization: Bearer $LITELLM_API_KEY" | python3 -m json.tool
```

### Discover a model's `links.details` URL

```bash
curl -sS "https://litellm.ecouncil.ae/api/v1/models" \
  -H "Authorization: Bearer $LITELLM_API_KEY" | python3 -m json.tool
```

For the dev port-forward, keep the same paths and replace the host with
`http://localhost:14001`

---

## How deployment data is collected

The route reads deployments from the LiteLLM router, filtered to models the
caller's key can access. Deployments without an `api_base` are skipped, and
duplicate targets are deduplicated by `(api_base, provider)`

Runtime kind is selected in this order: an explicit `model_info.discovery_runtime`
override, then provider `sglang`, then provider `vllm`, otherwise
`openai-compatible`. Supported kinds are exactly `openai-compatible`, `vllm`, and
`sglang`. Probes attempted for each kind are:

| Runtime kind | Probes |
|---|---|
| `openai-compatible` | `GET /v1/models` |
| `vllm` | required `GET /v1/models`; optional `GET /openapi.json` |
| `sglang` | required `GET /v1/models`; optional `GET /model_info` (falls back to `GET /get_model_info` on 404); optional `GET /openapi.json` |

Optional probe failures are ignored. A deployment whose probe fails contributes
no endpoint object, while sibling deployments for the same model can still
return data. When discovery fails for every deployment of an accessible logical
model, the route returns HTTP 200 with an empty `endpoints` array, so the
`links.details` URL is not dead

---

## Response

The top-level body is `{"data": ...}`. The `data` object follows the OpenRouter
`ListEndpointsResponse` schema and carries a gateway extension on each endpoint

| Field | Type | Value |
|---|---|---|
| `id` | string | Canonical model id, for example `litellm/hamsa-tts` or `Qwen/Qwen3.6-35B-A3B-FP8` |
| `name` | string | Display name, falling back to the upstream model id, then the public id |
| `created` | integer | Model creation timestamp, or `0` when absent |
| `description` | string | `"<public id> served by the gateway across N deployment(s)."` for the current page |
| `architecture` | object | Always an empty architecture object: `modality: null`, `input_modalities: []`, `output_modalities: []`, `tokenizer: null`, `instruct_type: null` |
| `endpoints` | array | One endpoint object per deployment in the current page, in deployment order |

An accessible model whose discovery failed for all deployments returns HTTP 200
with `endpoints: []`. In that case the body has the same envelope with
`created: 0`, `name` set to the slug, and a description stating that no usable
endpoint was discovered

There is no `gateway_status`, `links`, or `total_count` at the top level;
`gateway_status` is per endpoint

### Endpoint object

Each endpoint is an OpenRouter `PublicEndpoint` extended by the gateway with
`gateway_status`, `live_concurrency`, and `requests_last_30m`

| Field | Type | Value and notes |
|---|---|---|
| `model_id` | string | LiteLLM routing name, shared by every endpoint of the logical model |
| `model_name` | string | Upstream served id from the `/v1/models` probe, falling back to the routing name |
| `name` | string | `"<runtime_kind>: <model_name>"` |
| `provider_name` | string | Runtime kind: `openai-compatible`, `vllm`, or `sglang` |
| `tag` | string | Runtime kind, same as `provider_name` |
| `context_length` | integer | Per-deployment context length from the `/v1/models` probe; `0` when unknown |
| `max_prompt_tokens` | integer or null | Nullable schema field; current live discovery does not populate it, so it is `null` |
| `max_completion_tokens` | integer or null | Nullable schema field; current live discovery does not populate it, so it is `null` |
| `pricing` | object | `{"prompt": "...", "completion": "..."}` strings, see [Pricing](#pricing) |
| `status` | integer or null | OpenRouter numeric status; omitted from JSON when unmanaged or stale, see [Status and availability](#status-and-availability) |
| `quantization` | null | Always `null` |
| `supported_parameters` | array | Always `[]` |
| `supports_diarization` | boolean | `true` only when the deployment is registered with `model_info.mode = "diarization"`; otherwise `false` |
| `supports_tool_choice` | object | Always `{"auto": false, "function": false, "none": false, "required": false}` |
| `supports_implicit_caching` | boolean | Always `false` |
| `supports_image_reference` | boolean | Always `false` |
| `supports_multiple_audio_references` | boolean | Always `false` |
| `supports_voice_cloning` | boolean | Always `false` |
| `native_tools` | object | Always `{}` |
| `service_tier` | null | Always `null` |
| `latency_last_30m` | object or null | `{"p50", "p75", "p90", "p99"}` in milliseconds from TTFT over 30m |
| `throughput_last_30m` | object or null | `{"p50", "p75", "p90", "p99"}` in tokens per second over 30m |
| `uptime_last_5m` | number or null | Success ratio percentage over 5m, 0 to 100 |
| `uptime_last_30m` | number or null | Success ratio percentage over 30m, 0 to 100 |
| `uptime_last_1d` | number or null | Success ratio percentage over 1d, 0 to 100 |
| `live_concurrency` | integer or null | Gateway extension: peak in-flight requests on the busiest replica |
| `requests_last_30m` | number or null | Gateway extension: total requests summed across replicas over 30m |
| `gateway_status` | object or null | Gateway extension: controller-observed status, see [Status and availability](#status-and-availability) |

Nullable fields serialize as explicit `null` when their source is unavailable.
`perf_last_30m_by_workload` is never set by this mapper, so it is absent from the
JSON rather than `null`

### Pricing

`pricing.prompt` and `pricing.completion` are strings. The resolver takes the
first available source for each deployment:

1. `deployment.model_info["input_cost_per_token"]` and `["output_cost_per_token"]`
2. `litellm.get_model_info(upstream_model_id)` with the same keys
3. `"0"` and `"0"` when no usable price is found

The mapper multiplies per-token costs by 1,000,000 and formats the result, so the
emitted strings are USD per 1M tokens. The installed OpenRouter SDK docstring
describes per-token pricing, so verify the unit against your billing
expectation. Optional pricing fields such as `audio`, `discount`, `image`,
`request`, and `web_search` are not populated

### Telemetry

Telemetry is read from cluster Prometheus and looked up by deployment id. If
`PROMETHEUS_URL` is unset or no metric series matches, the telemetry fields are
`null`

| Field | Window and formula |
|---|---|
| `latency_last_30m` | Histogram quantiles over the 30m TTFT rate, converted from seconds to milliseconds; `null` unless all four percentiles resolve |
| `throughput_last_30m` | Histogram quantiles over the 30m per-output-token latency rate, inverted to tokens per second; `null` unless all four percentiles resolve |
| `uptime_last_5m`, `uptime_last_30m`, `uptime_last_1d` | `success / (success + failure) * 100` over each window; `null` when the success series is missing |
| `live_concurrency` | `max` across replicas of the in-progress request gauge, truncated to an integer; `null` when no series exists |
| `requests_last_30m` | Sum across replicas of the 30m increase of the total-requests counter; `null` when no series exists |

A failed query for one metric blanks only that metric. A missing failure series
counts as zero, so traffic with no observed failures reports `100` uptime

### Status and availability

`gateway_status` has eight fields:

| Field | Type | Meaning |
|---|---|---|
| `oicm_status` | string or null | Raw controller lifecycle string passed through verbatim, for example `Ready` |
| `availability` | string | Derived verdict: `online`, `degraded`, `offline`, or `unknown` |
| `stale` | boolean | `true` when the source heartbeat `checked_at` is missing or older than 90 seconds |
| `source` | string or null | Cluster that owns the status, from `details.cluster` |
| `healthy` | boolean or null | Native health-row status is `healthy`; `null` when the health row is absent |
| `replicas` | object | `{"desired": integer or null, "available": integer or null}` |
| `observed_at` | string or null | When the model's status was last observed |
| `checked_at` | string or null | When the source heartbeat was last written |

Availability is `unknown` when the observation is stale. Otherwise it follows
the controller status and serving flag:

| `oicm_status` | `serving_available` | `availability` |
|---|---|---|
| `Stopped`, `Undeploying`, `Failed`, `Deploying`, `Pending` | any | `offline` |
| `Ready`, `Available` | `true` | `online` |
| `Ready`, `Available` | `false` | `degraded` |
| `Ready`, `Available` | `null` or absent | `unknown` |
| absent or any other string | any | `unknown` |

Freshness is judged on the source heartbeat `checked_at`, not on the model's
`observed_at`. A model row can be hours old and still fresh while its cluster
heartbeat is current. A missing heartbeat is stale. An age greater than 90
seconds is stale; exactly 90 seconds is not

An endpoint whose deployment has no health row or no Prisma reader gets
`gateway_status: null` and no `status` field

#### Numeric `status` field

OpenRouter's numeric `PublicEndpoint.status` enum is undocumented upstream. The
mapping below is the gateway's own reading, kept in one place so it can be
corrected in a single edit

| Condition | `status` |
|---|---|
| Unmanaged deployment, or `stale: true` | omitted |
| `availability: "online"` | `0` |
| `availability: "degraded"` | `-2` |
| `oicm_status` is `Deploying` or `Pending` | `-3` |
| `oicm_status` is `Failed` | `-5` |
| `oicm_status` is `Stopped` or `Undeploying` | `-10` |
| `availability: "unknown"` with an unlisted non-null status | `-2` |
| `availability: "unknown"` with `oicm_status: null` | omitted |

The value `-1` is deliberately unassigned. It is reserved for a load-based
signal that needs engine telemetry the gateway does not collect yet

### Example response

Illustrative values assembled from the current mapper and unit fixtures. Names,
numbers, timestamps, and metric values vary by deployment

```json
{
  "data": {
    "id": "Qwen/Qwen3.6-35B-A3B-FP8",
    "name": "Qwen3.6 35B",
    "created": 1791369763,
    "description": "Qwen/Qwen3.6-35B-A3B-FP8 served by the gateway across 1 deployment.",
    "architecture": {
      "modality": null,
      "input_modalities": [],
      "output_modalities": [],
      "tokenizer": null,
      "instruct_type": null
    },
    "endpoints": [
      {
        "context_length": 262144,
        "service_tier": null,
        "supports_diarization": false,
        "latency_last_30m": { "p50": 37.7, "p75": 44.1, "p90": 47.9, "p99": 68.0 },
        "max_completion_tokens": null,
        "max_prompt_tokens": null,
        "model_id": "Qwen/Qwen3.6-35B-A3B-FP8",
        "model_name": "Qwen3.6-35B-A3B-FP8",
        "name": "sglang: Qwen3.6-35B-A3B-FP8",
        "native_tools": {},
        "pricing": {
          "prompt": "0.25",
          "completion": "1.5"
        },
        "provider_name": "sglang",
        "quantization": null,
        "supported_parameters": [],
        "supports_tool_choice": {
          "auto": false,
          "function": false,
          "none": false,
          "required": false
        },
        "tag": "sglang",
        "throughput_last_30m": { "p50": 400.0, "p75": 266.7, "p90": 222.2, "p99": 202.0 },
        "uptime_last_1d": 100.0,
        "uptime_last_30m": 100.0,
        "uptime_last_5m": 100.0,
        "status": 0,
        "supports_image_reference": false,
        "supports_multiple_audio_references": false,
        "supports_voice_cloning": false,
        "gateway_status": {
          "oicm_status": "Ready",
          "availability": "online",
          "stale": false,
          "source": "alain",
          "healthy": true,
          "replicas": {
            "desired": 1,
            "available": 1
          },
          "observed_at": "2026-10-07T12:00:00+00:00",
          "checked_at": "2026-10-07T12:00:00+00:00"
        },
        "live_concurrency": 0,
        "requests_last_30m": 11.35
      }
    ]
  }
}
```

When Prometheus is unavailable, telemetry fields are `null`. When a deployment
has no health row, `gateway_status` is `null` and `status` is absent. When the
source heartbeat is stale, `gateway_status.availability` is `unknown` and
`status` is absent

---

## Error behaviour

| Status | Condition | Body |
|---|---|---|
| `200` | Model matches an accessible discovered model | `{"data": {...}}` |
| `200` with empty endpoints | Discovery failed for every deployment of an accessible logical model | `{"data": {..., "endpoints": []}}` |
| `401` | Missing, malformed, invalid, blocked, or expired key | Authentication error |
| `404` | No accessible model matches the canonicalized `author/slug`, including a wrong author for a bare model | `{"detail": "Model not found"}` |
| `422` | Query validation failure, for example `offset < 0`, `limit < 1`, or `limit > 500` | FastAPI `HTTPValidationError` |
| `500` | Router is not initialized when the service is first built | `{"detail": "Router not initialized"}` |

---

## Freshness and caching

Discovery results are cached per process for 15 seconds, keyed by deployment
identity, runtime kind, API base fingerprint, and the deployment's model field.
Failed discoveries are not cached, so the next call retries them

Telemetry snapshots are cached per model id for 15 seconds. A burst of calls
inside that window shares one set of Prometheus queries

Gateway status is computed fresh on every request from the health rows and the
source heartbeat

A single response can combine discovered deployment data up to 15 seconds old,
telemetry up to 15 seconds old, and a freshly computed status verdict. Caches
are per worker process, so calls that land on different workers can observe
different cache ages

---

## Current behaviour and limitations

The following behavior is present in the current tree and worth knowing before
relying on the route:

| Area | Current behavior |
|---|---|
| Runtime detection | Only an explicit `model_info.discovery_runtime` or the exact provider strings `sglang` and `vllm` select a specialized adapter. Other provider strings, such as `hosted_vllm`, resolve to `openai-compatible` unless overridden |
| Engine load | Instantaneous running/queued requests and KV cache utilization are not collected. Numeric status `-1` is unassigned because of this |
| Workload metrics | `perf_last_30m_by_workload` is absent; the metric-to-workload classifier does not exist |
| Token limits | `max_prompt_tokens` and `max_completion_tokens` are nullable in the schema but not populated by current live discovery. `context_length` is `0` when the `/v1/models` probe does not report a limit |
| Capabilities | `architecture` is empty, `quantization` is null, `supported_parameters` is empty, `supports_tool_choice` is all false, `native_tools` is empty, and the `supports_*` flags are false except `supports_diarization` for a deployment registered with `model_info.mode = "diarization"` |
| Numeric status | The OpenRouter status enum is undocumented upstream and this gateway's mapping is unverified against OpenRouter's own semantics. Published OpenRouter examples use only `0` |
| Runtime status coverage | The resolver maps all seven controller status strings, but the dated dev check observed only `Ready` and `Deploying` |
| Known undiscovered model | Returns HTTP 200 with an empty `endpoints` array, while an unknown model, a wrong author, or a model hidden from the key returns 404 |

---

## Dated live verification

The following is a dated observation from the dev cluster on 2026-10-07, recorded
in [LOGIC-MAP-2026-10-07-endpoints-consumer.md](../../platform/openrouter/LOGIC-MAP-2026-10-07-endpoints-consumer.md).
It is not a present-day guarantee

- All 28 canonical `/endpoints` URLs returned HTTP 200
- The 11 bare-id URLs returned HTTP 200 with byte-identical bodies
- 22 endpoints carried `status: 0`; 6 models returned an empty but valid endpoint list
- A wrong author returned 404 for both a discovered and an undiscovered bare id
- An unauthenticated request returned 401, and an unknown model returned 404
- Observed health-table statuses were `Ready` (505 rows) and `Deploying` (2 rows)

---

## Related implementation files

- Route handlers: `litellm/proxy/openrouter_compat/routes/models.py`
- Endpoint lookup and pagination: `litellm/proxy/openrouter_compat/models_service.py`
- Response mapping: `litellm/proxy/openrouter_compat/mapping/endpoints.py`, `litellm/proxy/openrouter_compat/mapping/openrouter.py`
- Status and numeric enum mapping: `litellm/proxy/openrouter_compat/gateway_status.py`, `litellm/proxy/openrouter_compat/status_reader.py`
- Telemetry: `litellm/proxy/openrouter_compat/enrichment/telemetry.py`
- Pricing: `litellm/proxy/openrouter_compat/enrichment/pricing.py`
- Code-level demo: `examples/usage/openrouter/demo_openrouter_models.py` (calls the service directly with a fake HTTP client)
