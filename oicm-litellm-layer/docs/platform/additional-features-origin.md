# Additional Features — Origin: Where OICM Custom Code Lives

> **What this document is.** The map of every OICM custom feature added on top of upstream LiteLLM: which file or package holds it, which pattern it follows, and how the runtime wiring is pinned by tests. It answers "where does this fork add behavior" and "where must new custom code go". It is a record of this repository, not a reusable technique; for the reusable method see [vertical slice design](../engineering/techniques/vertical_slice_technique.md).

> **Problem**: OICM custom features (voice routes, voice/script SDK, custom
> provider config, Prometheus in-flight gauge, HTB rate limiter, team cache
> invalidation, model-performance rollup) used to live **inline inside upstream
> files** (`proxy_server.py`, `main.py`, `prometheus.py`, `utils.py`). Every
> upstream merge conflicted on those giant files and risked silently dropping a
> custom feature.

> **Solution:** Extract each OICM feature into a **co-located vertical slice** —
> a self-contained module next to the code it extends, mirroring upstream's own
> `litellm/endpoints/<feature>/` layout — and re-export it through the public
> surface. The runtime wiring (mount lines, re-exports, callback registrations)
> is pinned by drop-detection tests so a future merge that drops a slice fails a
> test instead of failing in production.

This page is the **single source of truth for where OICM custom code now lives**
after the `v1.97.0` merge (last fully audited against the `v1.102.0` tree), what
pattern each slice follows, and how it is wired into the runtime. If you are
about to edit an OICM feature, start here.

---

## The vertical-slice pattern

OICM custom code is extracted into a self-contained module and re-exported
through the public surface, leaving the upstream-managed parent file with only a
thin import/delegation line.

1. **Co-locate.** Put the slice next to what it extends, mirroring upstream's own
   layout (`litellm/endpoints/voice/` mirrors
   `litellm/endpoints/speech/speech_to_completion_bridge`).
2. **Keep the public API.** `litellm.acreate_voice` etc. must still resolve.
   Re-export through `litellm/__init__.py` or the parent module so callers
   don't change.
3. **Pin the wiring with a drop-detection test.** Add a case to
   `tests/unit/proxy/test_oicm_drop_detection.py` that asserts the mount /
   re-export / callback registration still resolves. A future merge that deletes
   the slice or its wiring fails the test.

---

## Slice map (post-v1.97.0)

### Voice routes — `litellm/proxy/voice_routes.py`

- **Moved from:** inline route definitions in `litellm/proxy/proxy_server.py`
  (768 lines extracted).
- **Pattern:** a `router` object (FastAPI `APIRouter`) holding all OICM voice
  routes, mounted on the app.
- **Wiring:** `app.include_router(voice_routes.router)` in `proxy_server.py`.
- **Drop test:** `test_voice_routes_router_is_mounted_on_app`,
  `test_voice_routes_module_has_router`.

### Voice / script SDK — `litellm/endpoints/voice/`

```
litellm/endpoints/voice/
├── __init__.py        ← re-exports create_voice, acreate_voice, script, ascript
└── main.py            ← the slice implementation (282 lines, moved from litellm/main.py)
```

- **Moved from** `litellm/main.py` (255 lines removed).
- **Public API unchanged:** `litellm.create_voice`, `litellm.acreate_voice`,
  `litellm.script`, `litellm.ascript` still resolve, re-exported lazily via
  `litellm/__init__.py.__getattr__`.
- **Pattern:** mirrors upstream `litellm/endpoints/speech/speech_to_completion_bridge`.
- **Drop test:** `test_voice_sdk_slice_wired_into_litellm_namespace` asserts each
  name resolves and its `__module__` starts with `litellm.endpoints.voice`.
- **Test file:** `tests/test_litellm/endpoints/voice/test_voice_sdk_slice.py`.

### OICM provider config dispatch — `litellm/llms/oicm_providers/`

```
litellm/llms/oicm_providers/
├── __init__.py        ← package
└── registry.py        ← get_provider_voice_config and 3 sibling dispatchers
```

- **Moved from** inline branches in `litellm/utils.py` (76 lines removed).
- **What it owns:** configuration dispatch for OICM-custom providers (Hamsa,
  OmniVoice) and OICM-custom branches grafted into the upstream Inception
  provider (text-to-speech and transcription).
- **Pattern:** a `ProviderConfigManager` facade in `litellm/utils.py` delegates to
  the registry, one clean line per method, mirroring the upstream dispatch
  signature.
- **Drop test:** `test_oicm_provider_registry_dispatch_wired`,
  `test_oicm_provider_dispatch_reachable_through_utils`.
- **OICM test:** `tests/test_litellm/llms/oicm_providers/test_oicm_provider_registry.py`.

### Prometheus in-flight deployment gauge — `litellm/integrations/prometheus_helpers/`

```
litellm/integrations/prometheus_helpers/
└── deployment_in_flight.py
    ├── DeploymentInFlightLedger          ← the OICM ledger class
    └── DeploymentInFlightMetricsMixin    ← mixed into PrometheusLogger
```

- **Moved from** `litellm/integrations/prometheus.py` (206 lines moved).
- **Pattern:** a **mixin** (`DeploymentInFlightMetricsMixin`) is mixed into
  `PrometheusLogger`. The ledger class lives in the slice, not grafted into
  `prometheus.py`.
- **Drop test:** `test_prometheus_in_flight_ledger_wired` asserts
  `issubclass(PrometheusLogger, DeploymentInFlightMetricsMixin)` and that
  `async_pre_call_deployment_hook` / `_reconcile_deployment_in_flight` exist.
- **O test:** `tests/test_litellm/integrations/test_prometheus_deployment_in_progress_requests.py`.

### HTB rate limiter — `litellm/proxy/hooks/dynamic_rate_limiter_v3_htb.py`

- **Isolated** in its own module (commit `d9a2a1c0be`).
- **Registration:** the callback name `dynamic_rate_limiter_v3_htb` stays in
  `litellm/proxy/hooks.PROXY_HOOKS` so configs referencing it load.
- **Drop test:** `test_htb_rate_limiter_callback_registered`,
  `test_htb_rate_limiter_module_present`.

### Team key-cache invalidation — `litellm/proxy/management_helpers/`

```
litellm/proxy/management_helpers/
└── team_cache_invalidation.py     ← _invalidate_team_key_caches
```

- **Moved from** inline definition in
  `litellm/proxy/management_endpoints/team_endpoints.py` (39 lines removed).
- **Pattern:** both `team_endpoints.py` and `model_management_endpoints.py`
  **re-import** `_invalidate_team_key_caches` from the slice (not define inline).
- **Drop test:** `test_team_cache_invalidation_slice_wired` asserts the two
  call sites reference the *same* slice function (identity check), and
  `test_team_cache_invalidation_wired_into_model_management`.
- **O test:** `tests/test_litellm/proxy/management_helpers/test_team_cache_invalidation.py`.

### Model Performance rollup (proxy scheduler) — `litellm/proxy/proxy_server.py`

Not a new slice; an OICM scheduler job (`update_model_performance_rollup`) that
aggregates model-performance reads into coarse SQL buckets. In the `v1.97.0`
merge it was **kept alongside** upstream's new SGR `flush_gateway_requests` job
(both present in `proxy_server.py`).

### Hamsa `api_surface` passthrough — `litellm/litellm_core_utils/get_litellm_params.py`

Four-line allowlist entry (`api_surface` in `OPTIONAL_KWARGS_KEYS`) so the
DB-stamped `litellm_params.api_surface=v1` reaches
`HamsaTextToSpeechConfig.get_complete_url`. The v1.99.1 merge clobbered this and
it was restored in commit `147a4e93b6`; without it the URL builder defaults to
the native `/tts/stream` surface, which the current hamsa pod does not expose
(HTTP 405). Check this line survives every merge that touches
`get_litellm_params.py`.

### Rust OCR provider gate — `litellm/ocr/dispatch.py`

**Re-verified 2026-12-21: the OCR slice is wired through the Rust bridge and now has a drop-detection assertion.** The original `litellm/ocr/main.py`, its `_RUST_OCR_PROVIDERS` frozenset, and `_should_use_native()` are gone after upstream made OCR Rust-only. The provider gate now lives in `litellm/rust_bridge/catalog.py`, and `litellm/ocr/dispatch.py` binds a request and calls `NATIVE_OCR` / `NATIVE_AOCR` from `litellm.rust_bridge.ocr.entrypoints`. The fork restored PaddleX in Rust in `542a8511915`: `PaddlexOcrConfig` in `litellm-rust/crates/llms/src/paddlex/ocr/transformation.rs`, its `OcrConfigKind::Paddlex` registration in `litellm-rust/crates/inference-ocr/src/provider_config.rs`, `LlmProviders::Paddlex` in `litellm-rust/crates/core-utils/src/get_llm_provider_logic.rs`, and the Rust OCR test in `litellm-rust/crates/inference-ocr/tests/ocr/mistral.rs`. The Python-only catalog rule is not restored because the native core now supports PaddleX, so routing PaddleX to Rust is correct.

The PaddleX extension fields `include_native_labels` and `threshold` are back in `PaddlexOcrConfig.get_supported_ocr_params`, so Python kwarg projection and `consumed_optional_param_names` see the same allow-list as the old Python provider. The stale Python PaddleX test and the stale Azure Document Intelligence Python test were deleted because their modules no longer exist. `test_oicm_drop_detection.py` now pins PaddleX OCR routing as `RUST_REQUIRED`, while the Rust tests pin the PaddleX wire shape and extension params.

### Per-request stream tracing — `litellm/litellm_core_utils/stream_tracer.py`

JSONL writer (env-gated via `LITELLM_STREAM_TRACE_PATH`) recording
start/first_chunk/chunk/end with TTFC and per-chunk gaps, wired into
`CustomStreamWrapper`. Added after the v1.99.1 merge for the Kimi-K3 mid-stream
investigation; see `docs/operations/incidents/2026-09-21-kimi-k3-midstream-stop/` for usage and
caveats.

---

## Frontend slice — Model Performance (UI)

`ui/litellm-dashboard/src/components/UsagePage/components/ModelPerformance/`

```
ModelPerformance/
├── api.ts                   ← modelPerformanceCall fetch function
├── types.ts                 ← ModelPerformanceModel / Response / Scope / Summary / TimePoint
├── index.ts                 ← re-exports for the public import
├── ModelPerformanceView.tsx
├── api.test.ts              ← fetch contract
├── drop_detection.test.ts   ← fails if the networking.tsx re-export is removed
└── slice_wiring.test.ts     ← fails if any slice wiring point is deleted
```

- **Moved from** the global `ui/litellm-dashboard/src/components/networking.tsx`.
- **Pattern:** co-located vertical slice matching the codebase's feature-folder
  convention. `networking.tsx` still re-exports `modelPerformanceCall` for
  backward compatibility.
- **Mounted twice:** the global Usage page (`UsagePageView.tsx`, tab key
  `performance`) and every entity drill-down (`EntityUsage.tsx`, same key,
  scoped by entity type). Both mounts have to exist; losing either hides the
  tab for that surface only.
- **Shared pieces the slice depends on** (an upstream refactor can delete these
  without touching the slice itself): the optional `onPointClick` and
  `highlightOnHover` props on `shared/charts/line_chart.tsx`, and the
  `onKeyMouseEnter` / `onKeyMouseLeave` callbacks on `ChartLegendContent` in
  `components/ui/chart.tsx`. All are opt-in and default off.
- **Hook:** `app/(dashboard)/hooks/models/useModelPerformance.ts`, called with a
  grouped options object (`window`, `modelGroup`, `scope`, `step`, `live`).
- **Wiring tests:** `slice_wiring.test.ts` plus the two page-level tab
  assertions. Run them together with `npm run test:drop-detection` from
  `ui/litellm-dashboard`.

---

## Drop-detection tests

The Python safety net is `tests/unit/proxy/test_oicm_drop_detection.py`. It is
intentionally **shallow** (assert the wiring exists / resolves) rather than full
behavioral tests: the behavioral contract of each slice is covered by its own
co-located test module. Run it after every upstream merge:

```bash
python -m pytest tests/unit/proxy/test_oicm_drop_detection.py -q
```

It covers: voice routes mount, voice/script SDK re-export, OICM provider
dispatch, Prometheus in-flight ledger mixin, HTB callback registration, and
team cache invalidation slice identity.

The dashboard has its own counterpart, because an upstream UI refactor is not
visible to any Python test:

```bash
cd ui/litellm-dashboard && npm run test:drop-detection
```

> **Drop-detection proves wiring, not behavior.** It passes on a tree whose
> gateway is broken at runtime (a bad dependency, a startup import). The
> behavior gate is the live smoke suite in `tests/smoke/`, run against the dev
> deployment with `make smoke` after the merge. See
> [Upstream Merge Technique](../engineering/techniques/upstream_merge_technique.md) Step 7.

---

## Rules for new OICM custom code

- **Never graft a new OICM feature inline into an upstream-managed file.** Create
  a co-located slice and add a drop-detection wiring test.
- **Follow upstream's layout** (`litellm/endpoints/<feature>/`) rather than
  inventing a parallel structure.
- **Keep the public API stable** via re-export; callers (and upstream's facade
  classes) should not need to know the slice exists.
- **Reference files by identity** (import from the slice, don't redefine), so a
  merge that duplicates or drops the definition is caught by an identity assert.
- **Add a live smoke contract for every user-visible behavior.** Wiring tests
  prove the slice is mounted; `tests/smoke/` proves it works through the
  gateway. A new route or a changed response shape needs a case in the matching
  `test_contract.py` / `test_model_contract.py` class in the same PR, and the
  doc that documents the behavior updated with it.
---

## Merge-drop audit 2026-12-08 (branch at the time `jya0-v1.108.21`)

Triggered by the spend-logs enrichment recurrence, this audit checked every
fork-local commit against the current tree in three passes: added-code-line
presence, added-symbol presence, and module references from fork-authored tests.
780 fork-local commits were scanned.

**Existing drop-detection pins: all 45 pass.** No wiring that `test_oicm_drop_detection.py`
already guards is currently dropped. The exposures below are all wiring that the
suite does not cover.

### Confirmed lost: the PaddleX OCR Python path

`litellm.llms.paddlex.ocr.transformation` and its registry entry no longer exist,
but `tests/test_litellm/llms/paddlex/ocr/test_paddlex_ocr_transformation.py` still
does, and fails at collection with `ModuleNotFoundError`. The fork had patched
twice to keep PaddleX on the Python path (`031043b7795`, then `908664c08f9`
adding `PYTHON_ONLY_OCR_PROVIDERS = frozenset({"paddlex"})` and a
`Rule(Route.OCR, Rollout.PYTHON_ONLY, providers=...)`). Neither patch survives,
and the catalog is back to upstream's blanket `RouteRule(Route.OCR, Rollout.RUST_REQUIRED)`.

This is the slice §"Rust OCR provider gate" already flagged as the one entry in
the map whose wiring a merge could drop silently, and the prediction held.

Impact today: **none in production.** No deployed model row, gateway config, or
route uses a `paddlex/...` OCR model. Restoring it means re-adding the provider
package plus the catalog rule, and it only becomes live work if a PaddleX
endpoint is actually onboarded.

### Confirmed lost: the OCR python-path test module

`tests/unit/ocr/test_ocr_azure_document_intelligence_api_base.py` imports
`litellm.ocr.main`, which was replaced by `litellm/ocr/dispatch.py`. The test
fails at collection. This is stale-test debt from the rust-only OCR migration,
not a runtime regression.

### Confirmed lost: two client-distribution endpoints

`get_wheelhouse_index` (the PEP 503 `/install/pypi` find-links page) and the
`PYTHON_BUILD_TAG` / `PYTHON_VERSION` pinning in the installer template are both
absent, while every sibling route and helper in
`litellm/proxy/client_distribution/` survives and the router is still mounted.
Nothing else in the tree references either, so nothing is broken by the absence,
but the wheelhouse install path no longer exists.

### Replaced, not dropped (checked and fine)

`_DeploymentInFlightLedger` moved to
`litellm/integrations/prometheus_helpers/deployment_in_flight.py` and is still
wired (`self._deployment_in_flight_ledger`, `_release_deployment_in_flight`).
The router strategy-task leak fix keeps the
`routing_args_updated` rebuild guard, `cancel_sync_task`, and `selector.retire()`
at `router.py:1780`, and the sync key set is drained after each successful pass
and capped at `ROUTING_STRATEGY_IN_MEMORY_KEYS_MAX`. `test_oicm_drop_detection.py`
pins the guard, retirement, drain, and cap. The premium check moved from an
inline `_is_premium` to an injected `license_verifier: LicenseCheck`.

### Follow-up 2026-12-21

The 2026-12-08 findings were resolved as follows:

- **PaddleX OCR:** the Python path is superseded by the Rust provider restored in `542a8511915`. `PaddlexOcrConfig` now keeps the Mistral params plus `include_native_labels` and `threshold`, and `test_oicm_drop_detection.py` pins the catalog decision. The stale Python Paddlex and Azure OCR test modules were removed; the Rust tests cover the wire shape and extension params.
- **Client distribution:** the wheelhouse route and Python build pin were retired deliberately in `5ecb44c24f3`, not dropped by a merge. `test_pypi_index_route_gone` pins the retirement, and `test_oicm_drop_detection.py` now pins the mounted `/install` and source-agent routes.

The structural lesson from both recurrences stands: a fork fix with no pin is a fix
with no owner. `scripts/merge_content_audit.py` and `scripts/upstream_merge.py` now
enforce the pins and loss classes before a merge commit is created.

### Audit method, for the next merge

Per fork-local commit, extract added code lines and added module-level symbols,
then test each against the concatenated current `litellm/**/*.py`. Flag a commit
when ≥50% of its added lines, or all of its added symbols, are absent. Cross-check
hits by hand: a rename or an upstream rewrite produces the same signal as a real
drop, and a deliberate revert (e.g. the streaming parser in `1fb42132a9d`, whose
databricks additions were reverted on purpose) looks identical too.

The structural lesson from both recurrences: a fork fix with no pin is a fix
with no owner. Everything in this document's slice list that has a
`test_oicm_drop_detection.py` assertion survived every 1.108 merge; the OCR slice,
which the document itself noted had no assertion, did not.

---

## Feature contract registry (2026-12-21)

Every feature on this page has a machine-readable entry in
`oicm-litellm-layer/contracts/features.yaml`: stable id, code paths, image
imports that must resolve in the built gateway image, owner doc, model guides,
drop-detection tests, smoke contracts, origin headings, and deployment target.
`tests/contracts/test_contract_registry.py` validates the manifest, enforces
that every origin heading above is covered, that every model guide under
`docs/guides/models-and-voice/` is referenced by `contracts/models.yaml`, and
that every declared code path and guide exists.

When a feature is added, moved, or retired, update `features.yaml` in the same
change. `scripts/merge_dependency_audit.py` runs the unguarded-import and
image-import checks over these entries, and `scripts/merge_dev_verify.py` runs
the listed smoke contracts against the dev deployment before the merge is
considered complete.
