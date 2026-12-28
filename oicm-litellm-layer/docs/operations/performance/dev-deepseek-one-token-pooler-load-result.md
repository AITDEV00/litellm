# Dev DeepSeek one-token PgBouncer load result (2026-11-30)

**Status:** measured in dev on 2026-11-30 with real `deepseek-ai/DeepSeek-V4.1-Flash` traffic. This is a bounded database-connection experiment, not a full provider-load benchmark. At experiment end the dev state was one worker with PgBouncer enabled (dev now runs 8 Granian workers per the current overlay). Production was not changed

The requested campaign of **10,000 calls completed successfully**, plus 1,200 smaller calibration and corrected-probe calls and two initial functional calls. Every generated prefix included a fresh UUID before the question. Every model call specified `max_tokens: 1` and a tiny natural-language prompt. The response summaries all had `completion_tokens: 1`, and every call returned HTTP 200

## What was tested

Dev started with its original one-worker direct route. The only declarative change left enabled is `LITELLM_PGBOUNCER_ENABLED=true` in the dev gateway overlay. No source image was rebuilt. Existing production support in `litellm/proxy/db/pgbouncer.py` supplies transaction pooling, loopback port 6432, a 20-server-per-pod cap and 1000 client cap

The two functional one-token requests before the load sequence returned HTTP 200 with 7 prompt tokens and one completion token each. The actual measured latencies were 0.507s and 0.043s. These were warm-up/functional checks, not a representative performance median

The temporary load topology was four workers and one PgBouncer, giving 40 local Prisma clients to a cap of 20 real server connections. It was restored to the normal one-worker dev shape after the experiment, with PgBouncer remaining opt-in as requested

Each batch generated a scoped `key_type=llm_api` key in the dev pod's memory, executed actual gateway HTTP completions, sampled PgBouncer every 250ms and deleted its key afterward. No credentials or full connection string were logged or preserved in this result

## Primary campaign

| Segment | Calls at HTTP 200 | Concurrency | p50 | p95 | Maximum PgBouncer waiting | Maximum observed active server connections |
|---|---:|---:|---:|---:|---:|---:|
| One-worker validation | 100 | 5 | 0.285s | 0.649s | 0 | 1 |
| One-worker c50 | 100 | 50 | 1.436s | 3.380s | 0 | 1 |
| Four-worker c50 | 900 | 50 | 1.110s | 2.214s | 0 | 4 |
| Four-worker c100 | 1000 | 100 | 2.183s | 3.872s | 1 sample at value 1; maxwait 0 | 6 |
| Four-worker nominal c200 | 2000 | 200, client cap 100 | 1.846s | 4.414s | 0 | 2 |
| Four-worker nominal c400 | 3000 | 400, client cap 100 | 3.376s | 6.548s | 0 | 3 |
| Four-worker nominal c800 | 2900 | 800, client cap 100 | 5.132s | 11.202s | 0 | 6 |

Exactly 100 + 100 + 900 + 1000 + 2000 + 3000 + 2900 = 10000 primary calls completed. All had one output token and all returned HTTP 200. There were no caught model-call error responses

## Concurrency correction and validation

The initial harness inherited `httpx` default `max_connections=100`. Tiers above 100 did not actually exercise their nominal simultaneous-request count and must not be used as true c200/c400/c800 throughput results. Their actual successful call counts remain valid

When the harness was corrected to allow requested concurrency and keepalive 100, a 100-call sanity run at c100 had p50 1.486s but p95 28.405s. The harness was changed back to HTTP keepalive 20, matching the original default behavior. An A/B 100-call run then produced p50 1.135s and p95 1.472s. That blamed the probe setting rather than PostgreSQL or PgBouncer; it does not establish which part of excessive local keepalive concurrency created stalls

A corrected, genuine c400 batch of 1000 calls then returned **1000/1000 HTTP 200**, each with one output token:

| Metric | Corrected c400 result |
|---|---:|
| Throughput | 44.074 calls/s |
| p50 | 4.488s |
| p95 | 8.158s |
| p99 | 8.749s |
| Maximum latency | 8.982s |
| PgBouncer waiting clients | 0 in all 250ms samples |
| PgBouncer maximum wait | 0 seconds |
| Maximum sampled active upstream connections | 3 |
| Active connection cap | 20 per pod |

There were 200 additional calibration/A/B calls and this 1000-call corrected batch beyond the requested 10000 primary calls, giving 11202 real submissions overall when the two initial functional requests are included. Aggregate per-run summaries are retained in `/tmp/litellm-dev-pg-observe-20261130/` (mode 0700). Pod-local raw request samples are ephemeral; only aggregate no-credential summaries belong in durable evidence

## Interpretation

This request shape did **not** create a PgBouncer bottleneck. At genuine 400 concurrent model requests there was no observed waiting queue and only 3 of 20 upstream slots simultaneously active. PgBouncer could finish small bookkeeping SQL interactions rapidly enough that the LLM request duration dominated resource sharing

The rising latency under larger groups is therefore **not evidence of a database-connection pool bottleneck**. It is consistent with downstream inference and other queues outside this database acquisition path, but this test does not measure provider-side GPU time or prove which downstream deployment caused the increase

The test does not exercise adversarially expensive analytics SQL, continuous simultaneous key lookups, a forced Prisma pool timeout, database CPU saturation or a connection storm at pgbouncer's admin console. It measures the actual model invocation route at small token workloads. Do not generalize it to every DB-heavy route

The maximum upstream consumption in all sampled tiers stayed below PgBouncer's cap of 20. Every temporary API key was deleted with HTTP 200. No keys are printed in these summaries

## Final state

The temporary four-worker deployment was replaced with the normal authoritative one-worker pooled overlay. Both dev-parity checks passed 14/14. The final pod has one PgBouncer, one worker, one attached Prisma engine and no orphan engines, with liveness 200 through a fresh dev port-forward

The final runtime image is the same `litellm-src:jya0-v1.108.5-dev` image verified earlier in this rollout: `sha256:9f8957a6c29133f501644eb7918f4efb7e0a467a52c05de3b5d3f20d400c0da5`

The raw final `make smoke-fast` result was 27 passed and 6 failed. Five failed only because this run intentionally does not retain or expose `KEY`, and those five explicitly abort with `KEY not set: export a scoped llm_api key to run this check`. One failed on the pre-existing `zai-org/GLM-5.3-Flash` token-budget metadata rule. Neither category is caused by this DeepSeek workload or the pooler. This document does not claim that complete smoke tier passed; the scoped-key and metadata issues remain outside this experiment

I should not pair PgBouncer enablement with a natural-recycle claim. At the time, dev remained a one-worker disposable debug service, not a 12-hour natural production worker recycle proof
