# Directory Structure

Single source of truth for **where things live** in `oicm-litellm-layer/`.
Every file maps to its purpose so an agent (or human) knows exactly which file
to open to edit a given thing.

## Top-level layout

```
oicm-litellm-layer/
├── README.md               ← project overview + architecture diagram
├── CHANGELOG.md            ← change history (newest first)
├── CLAUDE.md               ← layer coding guidelines (docs nav rules)
├── Makefile                ← build/push/deploy targets
├── pyproject.toml          ← Python project config (oicm-discovery entry point)
├── mkdocs.yml              ← THIS documentation site's config (nav = registry)
├── requirements-docs.txt   ← docs-site build deps (mkdocs + material)
├── Dockerfile.dev          ← local dev container
├── docker-compose.dev.yml  ← local dev stack
├── .env.datasource         ← local datasource env (see example)
├── .env.datasource.example
│
├── controller/             ← DISCOVERY CONTROLLER (component #1)
│   ├── __main__.py         ← entry point
│   ├── config.py           ← env vars, constants (incl. LITELLM_ADMIN_KEY default)
│   ├── controller.py       ← orchestration, reconcile loop, inline health server
│   ├── reconciler.py       ← model reconciliation
│   ├── models.py           ← OicmModel dataclass
│   ├── litellm_client.py   ← LiteLLM REST API client (uses LITELLM_ADMIN_KEY)
│   ├── exclusions.py       ← declarative excluded-model ids (never register)
│   ├── sources_config.py   ← OICM status-source definitions schema
│   ├── status_poller.py    ← polls OICM status sources on a cadence
│   ├── status_persister.py ← writes status snapshots / heartbeats
│   ├── status_sources.py   ← builds OicmStatusSource instances from config
│   ├── Dockerfile
│   ├── README.md           ← controller dev docs (env var table here)
│   ├── sources/            ← model sources (ABC + impls)
│   │   ├── base.py
│   │   ├── local_deployments.py
│   │   └── submariner_imports.py
│   ├── fallbacks/          ← fallback service
│   │   ├── client.py  service.py
│   ├── pricing/            ← model pricing resolution
│   │   ├── aggregator.py  matchers.py  models.py  normalizer.py
│   │   ├── resolver.py  source.py  utils.py
│   └── status/             ← OICM status -> LiteLLM status mapping
│       ├── base.py  availability.py  builder.py  oicm.py  snapshot.py  wire.py
│
├── config/                 ← component #5: LiteLLM PROXY CONFIG (local only)
│   ├── local_dev.yaml        ← local dev proxy config (master_key: os.environ/LITELLM_MASTER_KEY)
│   ├── local_datasource.yaml ← local datasource validation config
│   └── local_test_voice.yaml ← local voice test config
│                                (the DEPLOYED config is the `litellm-config`
│                                 ConfigMap in deploy/base/gateway/config/)
│
├── hooks/                  ← components #3 & #4: LiteLLM callbacks/hooks
│   ├── vllm_param_injector.py  ← relocates vLLM params to extra_body
│   ├── keda_metrics.py         ← Prometheus gauge for KEDA
│   ├── priority_bridge.py      ← HTB priority bridge
│   └── __init__.py
│
├── decor/                  ← images/assets (logo, favicon)
│
├── deploy/                 ← KUBERNETES MANIFESTS
│   ├── base/                          ← shared kustomize bases
│   │   ├── gateway/                        ← gateway objects (prod names/values)
│   │   │   ├── kustomization.yaml
│   │   │   ├── proxy/                      ← Deployment, Service, PDB
│   │   │   ├── config/litellm-config.yaml  ← shared base ConfigMap (overlays replace data.config.yaml)
│   │   │   └── secrets/                    ← litellm-master-key, litellm-salt-key,
│   │   │                                      litellm-db-credentials,
│   │   │                                      litellm-mcp-source-broker,
│   │   │                                      litellm-drain-token
│   │   └── shared/                        ← litellm-hooks ConfigMap + litellm-redis-password
│   │                                          Secret (unsuffixed; consumed by both envs)
│   ├── overlays/                      ← kustomize overlays that render what runs
│   │   ├── prod/                           ← base/gateway + base/shared, unchanged
│   │   └── dev/                            ← base/gateway with nameSuffix: -dev
│   │       └── gateway/                     ← the ONLY declared dev/prod delta
│   ├── oicm/                          ← OICM source/exclusion ConfigMaps, service-account Jobs
│   ├── prod/                          ← non-kustomized prod resources (apply these)
│   │   ├── discovery-controller.yaml       ← controller Deployment + RBAC + SA
│   │   ├── litellm-redis.yaml              ← legacy Redis StatefulSet (rollback target)
│   │   ├── litellm-redis-cache.yaml        ← dedicated response-cache Redis
│   │   ├── litellm-redis-coordination.yaml ← dedicated coordinator Redis (noeviction)
│   │   ├── litellm-ingress.yaml            ← ingress
│   │   ├── litellm-servicemonitor.yaml     ← Prometheus ServiceMonitor
│   │   ├── litellm-network-policy-to-adeo.yaml
│   │   ├── litellm-postgres-cluster.yaml
│   │   └── spend-logs-janitor/             ← CronJob + PVC + scripts/sql
│   ├── dev/                           ← dev variants (controller, exclusions,
│   │   │                                  postgres, servicemonitor, janitor)
│   └── rollback/                      ← dated live-production rollback packages
│       ├── prod-live-20261229b/        ← canonical rollback package for the 2026-12-29 SO_REUSEPORT rollout
│       ├── prod-live-20261229/         ← historical snapshot
│       ├── prod-live-20261228/         ← historical snapshot
│       └── prod-live-20261221/         ← historical snapshot (older dated packages remain history)
│
├── docs/                   ← ALL documentation; indexes add status and context
│   │                          mkdocs.yml nav is the full browsing registry
│   ├── index.md            ← task/symptom entry point (start here)
│   ├── AGENTS.md           ← agent maintenance and ownership rules
│   ├── document-status.md  ← trust levels: current, dated, plan, evidence, historical
│   ├── research-index.md   ← plans, logic maps, audits, measurements by concern
│   ├── COMPLETE-DOC-CATALOG.md ← exhaustive machine-readable page inventory
│   ├── structure.md
│   ├── docs-map.md         ← curated map of owning documents
│   ├── platform/           ← components/, discovery-controller/, model-pricing/,
│   │                         oicm-status/, openrouter/, custom feature origins
│   ├── administration/     ← admin-api/, access-control/, cache-invalidation/
│   ├── providers/          ← custom-providers/, custom-routes-plans/
│   ├── mcp/                ← runtime, guardrails, OpenCode and source-broker/
│   │   └── source-broker/  ← running-system/, decisions/, measurements/,
│   │                         transport/, history/ (adjacent live behavior stays explicit)
│   ├── distribution/       ← client-distribution/ artifacts, releases and storage
│   ├── guides/             ← models-and-voice/, mcp/ consumer invocation guides
│   ├── operations/         ← deployment, credentials, ssl/, runbooks/, incidents/,
│   │                         performance/, rate-limiting/, reports/, supporting evidence
│   └── engineering/        ← architecture/, compaction/, dashboard/, session-identity/,
│                             persona-drift/, techniques/; Model Performance diagnostics
│                             stay under operations/performance/
│
├── ../ (upstream litellm source tree, co-located OICM slices live there)
│   ├── litellm/proxy/voice_routes.py                          ← voice routes slice
│   ├── litellm/endpoints/voice/                          ← voice/script SDK slice
│   ├── litellm/llms/oicm_providers/                     ← OICM provider config registry
│   ├── litellm/integrations/prometheus_helpers/          ← in-flight deployment gauge slice
│   ├── litellm/proxy/hooks/dynamic_rate_limiter_v3_htb.py ← HTB rate limiter
│   ├── litellm/proxy/management_helpers/                  ← team cache invalidation slice
│   ├── tests/unit/proxy/test_oicm_drop_detection.py
│   └── ui/litellm-dashboard/src/components/UsagePage/components/ModelPerformance/
│
├── scripts/                ← helper scripts
│   │                          Root holds only scripts invoked by tooling
│   │                          (Makefile, mkdocs.yml), so their paths stay
│   │                          stable. Everything else is bucketed by task and
│   │                          run by hand.
│   ├── get_master_key.py       ← prints the master key from deploy/base/gateway (single source)
│   ├── mkdocs_master_key.py    ← MkDocs hook injecting {{ master_key }} into docs
│   ├── port-forward-datasources.sh ← datasource local-validation port-forwards
│   ├── make_service_account_secrets.sh ← generate OICM SA secrets (make oicm-sa-secrets)
│   ├── db/                 ← database maintenance
│   │   └── copy-prod-db-to-dev.sh  ← prod DB copy for dev analysis
│   ├── models/             ← model access-list and per-deployment settings
│   │   ├── add_model_if_has_refs.sh ← add model only if price refs exist
│   │   ├── model_aliases.sh       ← list/add/remove global model-group aliases
│   │   ├── remove_dangling_model_refs.sh ← clean dangling model references
│   │   └── set_reasoning_effort_default.sh ← set a deployment's default reasoning effort
│   ├── spend/              ← spend-log backfill and rollups
│   │   ├── backfill_hosted_vllm_spend.py  ← spend backfill after model onboarding
│   │   └── rebuild_daily_spend_rollups.py ← daily-spend rollup rebuild
│   ├── probes/             ← live probes and verification against a running gateway
│   │   ├── probe_reasoning.py ← cache-bypassing reasoning-control probe
│   │   ├── probe_oicm_status_api.py ← OICM status API probe
│   │   ├── stress_diarize.py  ← diarization stress test
│   │   └── verify_usage_guide_models.sh ← exercises every usage-guide model
│   ├── htb/                ← HTB rate-limiter live tests
│   │   └── htb_test.py  htb_test_v2.py
│   └── onboarding/         ← git-ignored per-model onboarding bundles
│       └── vllm-0.20.0/    ← vLLM 0.20.0 onboarding bundle (onboard/offboard)
│
├── benchmarks/             ← benchmark scripts
│   ├── bench_after.py  bench_final.py  bench_2replicas.py  bench_minimax_vision.py
│
├── mock-data/              ← OpenRouter / model-info mock data for local dev + tests
│   ├── build_master_mock.py  litellm_model_info.json  openrouter-models.json
│   └── upstream/             ← raw runtime probes (sglang/vllm)
│
├── examples/usage/         ← runnable usage tests for gateway endpoints
│   ├── hamsa-stt/          ← HAMSA STT WebSocket test page
│   ├── image-generation/   ← Qwen-Image guide (README.md, included into docs/guides/models-and-voice/QWEN_IMAGE_GUIDE.md),
│   │                          gen_image.sh, test_image_endpoints.sh (36 cases), inputs/; out/ is gitignored
│   └── openrouter/         ← /api/v1/models demo
│
├── tests/                  ← tests (controller, deploy, hooks, live smoke)
│   ├── controller/
│   │   ├── test_reconciler.py, test_controller_watch.py, test_exclusions.py, ...
│   │   └── pricing/        ← pricing tests
│   ├── deploy/             ← kustomize render / dev-prod parity tests
│   ├── hooks/
│   │   └── test_priority_bridge.py
│   └── smoke/              ← live post-merge behavior checks against a DEPLOYED
│       │                      gateway (make smoke-fast / smoke-models /
│       │                      smoke-leaks). See AGENTS.md there.
│       ├── client.py          ← typed httpx client + resource teardown
│       ├── conftest.py        ← BASE/KEY resolution, hard-fail-only fixtures
│       ├── test_contract.py   ← Tier A: no inference (CRUD, auth, error contracts)
│       ├── test_model_contract.py ← Tier B: real model calls (shape/determinism)
│       └── test_leaks.py      ← Tier C: task census + cache boundedness
│
└── downloaded_sources/     ← git-ignored; pinned upstream source trees kept
                               locally for reference (openrouter-docs,
                               openrouter-python-sdk)
```

## What maps to what task

| You want to... | Open |
|----------------|------|
| Change the proxy master key / UI password | `deploy/base/gateway` (single source) + restart both Deployments. See `docs/operations/credentials.md` |
| Edit discovery controller logic | `controller/controller.py`, `controller/reconciler.py`, `controller/sources/*` |
| Edit controller env defaults | `controller/config.py` |
| Edit LiteLLM proxy settings | `deploy/base/gateway/config/litellm-config.yaml` (the deployed `litellm-config` ConfigMap) |
| Add/edit a callback hook | `hooks/*.py` |
| Review a custom-route plan | `docs/providers/custom-routes-plans/*` (implementation code lives in the litellm source tree per the VSA plan) |
| Deploy / apply / rollout | `deploy/*.yaml` (see `docs/operations/deployment.md`) |
| Apply an upstream patch | none active (see `docs/platform/components/patches.md`) |
| Run local proxy | `config/local_dev.yaml` via `Makefile` |
| Generate / serve mock model data | `mock-data/` |
| Apply the wildcard TLS cert | `docs/operations/ssl/` runbooks + scripts |
| Find a doc | `docs/docs-map.md` |
| Read an incident report | `docs/operations/incidents/<date>-<slug>/` |