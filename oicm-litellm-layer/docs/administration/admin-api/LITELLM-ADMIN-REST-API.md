# LiteLLM Proxy Admin REST API Guide

Comprehensive reference for admin REST endpoints in this checkout. Re-verified against the prod `openapi.json` for version `1.108.5` (761 paths) on 2026-11-25.

Use the [administration capability map](ADMIN-CAPABILITY-MAP.md) first for UI-to-API affordances and caveats not obvious from individual endpoints, including Default User Settings, SSO management, invitation/password flows, team-admin delegated fields, unified resource groups, and configuration persistence. Endpoints below are management reference, not an authorization recipe: inspect the corresponding handler, role/member scope, and optional integration config before treating a route as usable.
All endpoints are served by the proxy's FastAPI app (default port `4000`). Unless noted otherwise, every endpoint requires the `Authorization: Bearer <key>` header and uses the `user_api_key_auth` dependency for authentication.

## Connecting to the ADEO LiteLLM Proxy

The ADEO gateway serves a valid DigiCert wildcard certificate for `*.ecouncil.ae`, so TLS verification succeeds and the `-k` (insecure) flag is not required. The examples below keep `-k` for copy-paste safety, but it can be dropped.

| Setting | Value |
|---------|-------|
| **Base URL** | `https://litellm.ecouncil.ae` |
| **Master Key** | `{{ master_key }}` |
| **TLS** | Valid DigiCert wildcard; `-k` optional |

Set these environment variables for convenience:

```bash
export PROXY_BASE_URL="https://litellm.ecouncil.ae"
export LITELLM_API_KEY="{{ master_key }}"
```

Quick verification:

```bash
curl -sk "$PROXY_BASE_URL/health/liveness" \
  -H "Authorization: Bearer $LITELLM_API_KEY"
```

All curl examples in this guide use `$PROXY_BASE_URL` and `$LITELLM_API_KEY`. The gateway cert is publicly trusted, so `-k` is not needed; the examples keep it for copy-paste safety. For example:

```bash
curl -sk -X GET "$PROXY_BASE_URL/model/info" \
  -H "Authorization: Bearer $LITELLM_API_KEY"
```

**Source files** (all paths relative to repo root):
- `litellm/proxy/proxy_server.py` ; main app, route registration
- `litellm/proxy/management_endpoints/key_management_endpoints.py`
- `litellm/proxy/management_endpoints/team_endpoints.py`
- `litellm/proxy/management_endpoints/team_callback_endpoints.py`
- `litellm/proxy/management_endpoints/organization_endpoints.py`
- `litellm/proxy/management_endpoints/model_management_endpoints.py`
- `litellm/proxy/management_endpoints/internal_user_endpoints.py`
- `litellm/proxy/management_endpoints/budget_management_endpoints.py`
- `litellm/proxy/management_endpoints/fallback_management_endpoints.py`
- `litellm/proxy/management_endpoints/router_settings_endpoints.py`
- `litellm/proxy/_types.py` ; Pydantic request/response models
- `litellm/types/router.py` ; `UpdateRouterConfig`, `Deployment`
- `litellm/types/management_endpoints/router_settings_endpoints.py` ; `ROUTER_SETTINGS_FIELDS`

---

## Table of Contents

1. [Authentication and Roles](#1-authentication-and-roles)
2. [API Key (Virtual Key) Management](#2-api-key-virtual-key-management)
   - [Restricting Allowed Routes](#restricting-allowed-routes)
   - [Assigning Priority to Keys](#assigning-priority-to-keys)
   - [Browsing and Searching Keys](#browsing-and-searching-keys)
3. [Team Management](#3-team-management)
4. [Organization Management](#4-organization-management)
5. [Model Management and Model Rates](#5-model-management-and-model-rates)
   - [Model RPM/TPM Rate Limits](#model-rpmtpm-rate-limits)
6. [Fallback Management](#6-fallback-management)
7. [Router Settings](#7-router-settings)
8. [User Management](#8-user-management)
9. [Budget Management](#9-budget-management)
10. [Spend and Cost Tracking](#10-spend-and-cost-tracking)
11. [Cost Tracking Configuration](#11-cost-tracking-configuration)
12. [Hierarchical Router Settings](#12-hierarchical-router-settings)

---

## 1. Authentication and Roles

All endpoints validate the `Authorization: Bearer <key>` header via the `user_api_key_auth` dependency. The caller's role (stored on `UserAPIKeyAuth.user_role`) determines access scope.

| Role | Description |
|------|-------------|
| `proxy_admin` | Full access to all endpoints and data. Authenticated via the master key (`LITELLM_MASTER_KEY`) or a key with `user_role == PROXY_ADMIN`. |
| `proxy_admin_viewer` | Read-only access to all keys, teams, spend, etc. |
| `org_admin` | Admin over a specific organization; can create teams/users within it. |
| `internal_user` | Manage own keys, view own spend, access Admin UI. |
| `internal_user_viewer` | Read-only access to own data. |
| Team admin | A `Member` with `role: "admin"` in a team; can manage keys/members within that team. |

A custom header `litellm-changed-by` (optional) is accepted by mutation endpoints to record who initiated the action on behalf of another user, for audit trails.

---

## 2. API Key (Virtual Key) Management

**Source:** `litellm/proxy/management_endpoints/key_management_endpoints.py`
**Models:** `litellm/proxy/_types.py`, `litellm/types/proxy/management_endpoints/key_management_endpoints.py`

### Endpoint Summary

| Method | Path | Purpose |
|--------|------|---------|
| POST | `/key/generate` | Create a new virtual key |
| POST | `/key/service-account/generate` | Create a service account key (team-owned, no user) |
| POST | `/key/update` | Update an existing key |
| POST | `/key/bulk_update` | Bulk update multiple keys |
| POST | `/team/key/bulk_update` | Apply one update payload to many keys in a team |
| POST | `/key/delete` | Delete one or more keys |
| GET | `/key/info` | Get info about a single key |
| POST | `/v2/key/info` | Get info about multiple keys (admin only) |
| GET | `/key/list` | List keys with pagination and filtering |
| GET | `/key/aliases` | List key aliases with pagination and search |
| POST | `/key/{key}/regenerate` | Regenerate a key (Enterprise) |
| POST | `/key/regenerate` | Alias for regenerate (body-based key) |
| POST | `/key/{key}/reset_spend` | Reset a key's spend counter |
| POST | `/key/block` | Block a key from making requests |
| POST | `/key/unblock` | Unblock a previously blocked key |
| POST | `/key/health` | Check key health (logging callbacks) |

### POST `/key/generate` ; Create a Virtual Key

**Auth:** Any authenticated user. Non-admins have `user_id` auto-assigned.

**Request body:** `GenerateKeyRequest`

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `key` | `Optional[str]` | No | User-defined key value. Auto-generated `sk-` key if omitted. |
| `key_alias` | `Optional[str]` | No | Human-friendly alias. |
| `duration` | `Optional[str]` | No | Token validity (`"30s"`, `"30m"`, `"30h"`, `"30d"`). |
| `user_id` | `Optional[str]` | No | User ID to associate. Auto-assigned for non-admins. |
| `team_id` | `Optional[str]` | No | Team ID. |
| `organization_id` | `Optional[str]` | No | Organization ID. Defaults to team's org if `team_id` set. |
| `budget_id` | `Optional[str]` | No | Existing budget ID. |
| `models` | `Optional[list]` | No | Allowed model names. Empty = all models. |
| `aliases` | `Optional[dict]` | No | Model alias mappings. |
| `config` | `Optional[dict]` | No | Key-specific config overrides. |
| `spend` | `Optional[float]` | No | Initial spend. Default `0`. |
| `max_budget` | `Optional[float]` | No | Max budget (USD). |
| `soft_budget` | `Optional[float]` | No | Soft budget; triggers Slack alert. |
| `budget_duration` | `Optional[str]` | No | Budget reset period (`"30s"`, `"30m"`, `"30h"`, `"30d"`). |
| `budget_limits` | `Optional[List[BudgetLimitEntry]]` | No | Multiple concurrent budget windows. Each: `{budget_duration: str, max_budget: float, reset_at?: datetime}`. |
| `max_parallel_requests` | `Optional[int]` | No | Max concurrent requests. |
| `metadata` | `Optional[dict]` | No | Arbitrary metadata. |
| `tpm_limit` | `Optional[int]` | No | Tokens-per-minute limit. |
| `rpm_limit` | `Optional[int]` | No | Requests-per-minute limit. |
| `model_max_budget` | `Optional[dict]` | No | Per-model budgets. |
| `model_rpm_limit` | `Optional[dict]` | No | Per-model RPM limits. Keys must match the requested model name exactly; see [Per-Model Rate Limits](#per-model-rate-limits). |
| `model_tpm_limit` | `Optional[dict]` | No | Per-model TPM limits. |
| `tpm_limit_type` | `Optional[str]` | No | `"best_effort_throughput"`, `"guaranteed_throughput"`, or `"dynamic"`. |
| `rpm_limit_type` | `Optional[str]` | No | Same options as `tpm_limit_type`. |
| `allowed_cache_controls` | `Optional[list]` | No | Allowed cache-control values. |
| `permissions` | `Optional[dict]` | No | Key-specific permissions, e.g. `{"pii": false}`. |
| `guardrails` | `Optional[List[str]]` | No | Active guardrails. |
| `policies` | `Optional[List[str]]` | No | Policy names to apply. |
| `disable_global_guardrails` | `Optional[bool]` | No | Disable global guardrails for this key. |
| `prompts` | `Optional[List[str]]` | No | Allowed prompts. |
| `blocked` | `Optional[bool]` | No | Whether the key starts blocked. |
| `tags` | `Optional[List[str]]` | No | Tags for spend tracking and tag-based routing. |
| `allowed_routes` | `Optional[List[str]]` | No | Route groups the key is allowed to access. Empty or absent = all routes. See [Restricting Allowed Routes](#restricting-allowed-routes). |
| `router_settings` | `Optional[UpdateRouterConfig]` | No | Per-key router settings (see [Section 12](#12-hierarchical-router-settings)). |

**Response:** `GenerateKeyResponse`

| Field | Type | Description |
|-------|------|-------------|
| `key` | `str` | The generated key value (`sk-...`) |
| `key_name` | `Optional[str]` | Key name/alias |
| `expires` | `Optional[str]` | Expiry datetime |
| `user_id` | `Optional[str]` | Associated user ID |
| `team_id` | `Optional[str]` | Associated team ID |

**Example:**

```bash
curl -X POST 'http://localhost:4000/key/generate' \
  -H 'Authorization: Bearer {{ master_key }}' \
  -H 'Content-Type: application/json' \
  -d '{
    "key_alias": "dev-team-key",
    "team_id": "team-123",
    "models": ["gpt-4o", "claude-3-5-sonnet"],
    "max_budget": 100.0,
    "rpm_limit": 500,
    "tpm_limit": 100000,
    "budget_duration": "30d",
    "metadata": {"environment": "staging"}
  }'
```

### POST `/key/update` ; Update a Key

**Auth:** Proxy admin, team admin, org admin, or key owner.

**Request body:** `UpdateKeyRequest`

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `key` | `str` | Yes | The key to update. |
| `key_alias` | `Optional[str]` | No | New alias. |
| `models` | `Optional[list]` | No | Updated allowed models. |
| `max_budget` | `Optional[float]` | No | Updated max budget. |
| `rpm_limit` | `Optional[int]` | No | Updated RPM limit. |
| `tpm_limit` | `Optional[int]` | No | Updated TPM limit. |
| `metadata` | `Optional[dict]` | No | Updated metadata. **Replaces** the existing metadata dict; omit the field entirely to preserve it. See [Assigning Priority to Keys](#assigning-priority-to-keys). |
| `blocked` | `Optional[bool]` | No | Block/unblock. |
| `tags` | `Optional[List[str]]` | No | Updated tags. |
| `budget_duration` | `Optional[str]` | No | Updated budget reset period. |
| `router_settings` | `Optional[UpdateRouterConfig]` | No | Per-key router settings. |

All other fields from `GenerateKeyRequest` are also accepted.

**Example:**

```bash
curl -X POST 'http://localhost:4000/key/update' \
  -H 'Authorization: Bearer {{ master_key }}' \
  -H 'Content-Type: application/json' \
  -d '{
    "key": "sk-abc123...",
    "max_budget": 500.0,
    "rpm_limit": 1000
  }'
```

### POST `/key/delete` ; Delete Keys

**Request body:** `KeyRequest`

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `keys` | `List[str]` | Yes | Key values or aliases to delete. |

**Example:**

```bash
curl -X POST 'http://localhost:4000/key/delete' \
  -H 'Authorization: Bearer {{ master_key }}' \
  -H 'Content-Type: application/json' \
  -d '{"keys": ["sk-abc123..."]}'
```

### GET `/key/info` ; Get Key Info

**Query params:**

| Param | Type | Required | Description |
|-------|------|----------|-------------|
| `key` | `str` | No | Key value. If omitted, uses the caller's own key from the auth header. |

**Example:**

```bash
curl -X GET 'http://localhost:4000/key/info?key=sk-abc123...' \
  -H 'Authorization: Bearer {{ master_key }}'
```

### GET `/key/list` ; List Keys with Pagination

**Query params:**

| Param | Type | Default | Description |
|-------|------|---------|-------------|
| `page` | `int` | `1` | Page number |
| `size` | `int` | `10` | Items per page |
| `user_id` | `Optional[str]` | ; | Filter by user |
| `team_id` | `Optional[str]` | ; | Filter by team |
| `organization_id` | `Optional[str]` | ; | Filter by organization |
| `key_alias` | `Optional[str]` | ; | Filter by alias |
| `sort_by` | `Optional[str]` | ; | Sort field |
| `sort_order` | `Optional[str]` | `asc` | `asc` or `desc` |

**Example:**

```bash
curl -X GET 'http://localhost:4000/key/list?page=1&size=20&team_id=team-123' \
  -H 'Authorization: Bearer {{ master_key }}'
```

### POST `/key/block` ; Block a Key

**Request body:** `BlockKeyRequest`

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `key` | `str` | Yes | Key to block. |

**Example:**

```bash
curl -X POST 'http://localhost:4000/key/block' \
  -H 'Authorization: Bearer {{ master_key }}' \
  -H 'Content-Type: application/json' \
  -d '{"key": "sk-abc123..."}'
```

### POST `/key/unblock` ; Unblock a Key

Same request body as `/key/block`.

### POST `/key/{key}/regenerate` ; Regenerate a Key (Enterprise)

**Path param:** `key` ; the key to regenerate.

**Request body:** `RegenerateKeyRequest`

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `key` | `Optional[str]` | No | Key to regenerate (if not in path). |
| `duration` | `Optional[str]` | No | New validity duration. |
| `store_encrypted_key` | `Optional[bool]` | No | Whether to store the encrypted key. |

### Budget / Rate Limit Fields on Keys

The following fields can be set on `/key/generate` and `/key/update`:

| Field | Type | Scope | Description |
|-------|------|-------|-------------|
| `max_budget` | `float` | Key-level | Hard USD spend cap. Requests fail when exceeded. |
| `soft_budget` | `float` | Key-level | Alert-only threshold. Does not block. |
| `tpm_limit` | `int` | Key-level | Tokens-per-minute limit. |
| `rpm_limit` | `int` | Key-level | Requests-per-minute limit. |
| `model_max_budget` | `dict` | Per-model | e.g. `{"gpt-4o": 5.0}`. |
| `model_rpm_limit` | `dict` | Per-model | Per-model RPM limits. Keys must match the requested model name **exactly**. See [Per-Model Rate Limits](#per-model-rate-limits). |
| `model_tpm_limit` | `dict` | Per-model | Per-model TPM limits. Same exact-match rule. |
| `budget_duration` | `str` | Key-level | Reset window (`"1d"`, `"30d"`). |
| `budget_limits` | `List[BudgetLimitEntry]` | Key-level | Multiple concurrent budget windows. |
| `max_parallel_requests` | `int` | Key-level | Max concurrent requests. |
| `tpm_limit_type` | `str` | Key-level | `"best_effort_throughput"`, `"guaranteed_throughput"`, `"dynamic"`. |
| `rpm_limit_type` | `str` | Key-level | Same as `tpm_limit_type`. |
| `allowed_routes` | `List[str]` | Key-level | Route groups the key may access. Empty or absent = unrestricted. See [Restricting Allowed Routes](#restricting-allowed-routes). |

### Per-Model Rate Limits

`model_rpm_limit` and `model_tpm_limit` live inside `metadata` and cap a key on
specific models. They are hard caps: they apply regardless of model-group
saturation or priority reservation. A key with `metadata.priority: "prior2"` and
`metadata.model_rpm_limit: {"some-model": 100}` is bounded by both the priority
reservation and the 100 RPM cap, whichever is lower.

**The match is exact.** At request time the limiter checks membership of the
requested model name in the limit dict, with no wildcard, prefix, or model-group
resolution. Consequences:

- The dict key must be the literal model name the client sends in `"model"`.
- A model registered under several names needs an entry for each name. If a
  deployment is reachable as both `Qwen/Qwen3.6-35B-A3B-FP8` and
  `Qwen3.6-35B-A3B-FP8`, a limit on one name does not cover the other, and a
  client using the unlisted name bypasses the cap.
- Model names and model groups are distinct. Limits key off the model name, not
  the group.

**Set a per-model cap** (read-modify-write, because metadata is replaced):

```bash
current=$(curl -sk -X GET "$PROXY_BASE_URL/key/list?return_full_object=true&size=100" \
  -H "Authorization: Bearer $LITELLM_API_KEY" \
  | jq -c '.keys[] | select(.key_alias=="my-key") | .metadata')
merged=$(jq -c '. + {"model_rpm_limit": {"Qwen/Qwen3.6-35B-A3B-FP8": 100, "Qwen3.6-35B-A3B-FP8": 100}}' <<<"$current")
curl -sk -X POST "$PROXY_BASE_URL/key/update" \
  -H "Authorization: Bearer $LITELLM_API_KEY" \
  -H "Content-Type: application/json" \
  -d "{\"key\": \"sk-xxxx...\", \"metadata\": $merged}"
```

**Verify:**

```bash
curl -sk -X GET "$PROXY_BASE_URL/key/info?key=sk-xxxx..." \
  -H "Authorization: Bearer $LITELLM_API_KEY" \
  | jq '.info.metadata.model_rpm_limit'
```

Enforcement reference: `get_key_model_rpm_limit` in `proxy/auth/auth_utils.py`
returns the dict, and `parallel_request_limiter_v3` matches the requested model by
exact membership. The dict is also honored at team, project, and organization
level; key metadata is checked first.

### Restricting Allowed Routes

The `allowed_routes` field on keys restricts which HTTP endpoints the key can call. When empty or absent, the key can access all routes (subject to role-based checks). When set to a non-empty list, only matching routes are allowed; all others return `403`.

**Values accepted:** Each entry can be either a route group name (a member of the `LiteLLMRoutes` enum) or a literal path string with optional wildcard (`*`) suffix.

**Route group names:**

| Group Name | Covers |
|------------|--------|
| `openai_routes` | All OpenAI-compatible inference endpoints (`/chat/completions`, `/embeddings`, `/images/generations`, `/audio/*`, `/v1/models`, batches, files, fine-tuning, assistants, threads, rerank, realtime, responses, vector stores, search, OCR, containers) |
| `llm_api_routes` | All inference endpoints: `openai_routes` + Anthropic routes (`/v1/messages`), Google routes (`/v1beta/models/*:generateContent`), pass-through routes (`/anthropic/*`, `/vllm/*`, `/openai/*`, etc.), guardrail apply routes, MCP inference routes, LiteLLM native routes, and agent routes |
| `anthropic_routes` | Anthropic-native endpoints (`/v1/messages`, `/v1/messages/count_tokens`, `/v1/skills`) |
| `google_routes` | Google Gemini native endpoints (`/v1beta/models/*:generateContent`, `/v1beta/models/*:streamGenerateContent`, Google Interactions API, Google Managed Agents API) |
| `mcp_routes` | MCP tool-call/passthrough routes + MCP server CRUD routes (both inference and management) |
| `mcp_inference_routes` | MCP tool-call/passthrough routes only (data-plane) |
| `mcp_management_routes` | MCP server CRUD routes only (control-plane) |
| `agent_routes` | Agent endpoints (`/v1/agents`, `/agents`, A2A protocol routes) |
| `info_routes` | Read-only info endpoints (`/key/info`, `/team/info`, `/team/list`, `/model/info`, `/model_group/info`, `/health`, `/v1/models`, etc.) |
| `management_routes` | All management endpoints: user CRUD, team CRUD, model CRUD, key management routes, MCP management routes |
| `spend_tracking_routes` | Spend query endpoints (`/spend/keys`, `/spend/users`, `/spend/tags`, `/spend/logs`, `/spend/logs/v2`, `/cost/estimate`) |
| `global_spend_tracking_routes` | Proxy-wide spend endpoints (`/global/spend/*`, `/global/activity`, `/health/services`) + all `info_routes` |
| `internal_user_routes` | Internal user routes: activity, tag usage, key management, compliance checks, spend tracking |
| `internal_user_view_only_routes` | Read-only subset of `internal_user_routes`: spend tracking + compliance checks + tag usage |
| `self_managed_routes` | Routes that enforce their own access logic (team member ops, model CRUD, user activity, project reads, guardrail submissions, invitations) |
| `key_management_routes` | Key CRUD endpoints: `/key/generate`, `/key/update`, `/key/delete`, `/key/info`, `/key/list`, `/key/block`, `/key/unblock`, `/key/regenerate`, `/key/bulk_update`, `/team/key/bulk_update`, spend logs, reset spend, aliases |
| `compliance_check_routes` | Compliance report endpoints (`/compliance/eu-ai-act`, `/compliance/gdpr`) |
| `apply_guardrail_routes` | Guardrail application endpoint (`/guardrails/apply_guardrail`) |
| `admin_viewer_routes` | Read-only admin routes: user/team/tag activity, audit, customer list, spend logs, config/callbacks read, budget settings, guardrails/policies read, MCP semantic filter settings, model cost map status |
| `master_key_only_routes` | Routes restricted to the master key only: `/global/spend/reset`, `/memory-usage-in-mem-cache`, `/memory-usage-in-mem-cache-items` |
| `public_routes` | Unauthenticated public routes: `/health/liveness`, `/health/readiness`, `/test`, `/config/yaml`, `/.well-known/litellm-ui-config`, `/public/model_hub`, `/public/agent_hub`, `/public/mcp_hub`, `/public/skill_hub`, `/public/litellm_model_cost_map` |
| `litellm_native_routes` | LiteLLM-native routes. Upstream: `/rag/ingest`, `/rag/query`. This deployment also adds the OICM fork slices here, which is what makes them reachable for `key_type=llm_api` keys: `/v1/diarize`, `/v1/audio/speech/clone`, `/v1/voices*`, `/v1/audio/script`, `/v1/audio/models*`, `/lens*`, and `/v1/traces*` |
| `mapped_pass_through_routes` | Provider pass-through root paths (`/bedrock`, `/vertex-ai`, `/cohere`, `/anthropic`, `/azure`, `/openai`, `/vllm`, `/mistral`, `/watsonx`, etc.) |
| `passthrough_routes_wildcard` | Wildcard pass-through routes (`/bedrock/*`, `/anthropic/*`, `/vllm/*`, etc.) |
| `openai_route_names` | Logical names of OpenAI route groups (used for reference, not direct matching) |

**Literal path matching:**

Instead of a group name, you can pass a literal path or a wildcard pattern:

- Exact: `"/chat/completions"` matches only that path
- Wildcard: `"/v1/agents/*"` matches any path starting with `/v1/agents/`

**Create a key restricted to LLM inference only:**

```bash
curl -sk -X POST "$PROXY_BASE_URL/key/generate" \
  -H "Authorization: Bearer $LITELLM_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "key_alias": "inference-only-key",
    "team_id": "your-team-id",
    "models": ["gpt-4o"],
    "allowed_routes": ["llm_api_routes"]
  }'
```

**Update a key to restrict it to LLM inference + info endpoints:**

```bash
curl -sk -X POST "$PROXY_BASE_URL/key/update" \
  -H "Authorization: Bearer $LITELLM_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "key": "sk-xxxx...",
    "allowed_routes": ["llm_api_routes", "info_routes"]
  }'
```

**Restrict to a specific endpoint with a wildcard:**

```bash
curl -sk -X POST "$PROXY_BASE_URL/key/update" \
  -H "Authorization: Bearer $LITELLM_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "key": "sk-xxxx...",
    "allowed_routes": ["/v1/chat/completions", "/v1/embeddings"]
  }'
```

**How enforcement works:**

1. At request time, `RouteChecks.is_virtual_key_allowed_to_call_route()` checks the incoming path against `allowed_routes`.
2. If `allowed_routes` is `None`, not a list, or empty, the check passes (no restriction).
3. For each entry in `allowed_routes`, the checker tries (a) exact path match, (b) wildcard prefix match, then (c) `LiteLLMRoutes` enum name lookup.
4. If any entry matches, the request is allowed. If none match, the request returns `403`.
5. For `llm_api_routes`, registered pass-through endpoints are also checked, and a method-aware carve-out allows `GET` on MCP server discovery endpoints (`/v1/mcp/server`, `/v1/mcp/server/{id}`) so restricted keys can still list/inspect MCP servers.
6. The master key bypasses `allowed_routes` checks entirely.

**Adding a new fork route:** a route that is mounted but absent from every `LiteLLMRoutes` group is invisible to `llm_api_routes` and returns 403 for every `key_type=llm_api` key, while still working for the master key. That asymmetry is easy to miss when testing with the master key, so add new inference paths to `litellm_native_routes` in `litellm/proxy/_types.py` and verify with a real scoped key. `tests/unit/proxy/test_oicm_drop_detection.py` walks every path the fork routers serve and fails on a route that is neither authorized nor explicitly declared ops-only.

**Verify a key's allowed_routes:**

```bash
curl -sk -X GET "$PROXY_BASE_URL/key/info?key=sk-xxxx..." \
  -H "Authorization: Bearer $LITELLM_API_KEY"
```

The response includes the `allowed_routes` array in the key object.

### Assigning Priority to Keys

Priority is not a dedicated top-level field. It is a free-form string stored inside the `metadata` dict on keys, teams, and organizations. The string must match a key in the `priority_reservation` mapping configured under `litellm_settings` in `config.yaml`.

**Config (already set on the ADEO proxy):**

```yaml
litellm_settings:
  priority_reservation:
    prior1: 0.50    # 50% of model capacity
    prior2: 0.30    # 30% of model capacity
    prior3: 0.20    # 20% of model capacity
  priority_reservation_settings:
    saturation_threshold: 0.80
    default_priority: 0.25
```

**How it works at request time:**

1. The `DynamicRateLimitHandlerV3` reads `metadata["priority"]` from the API key.
2. Team metadata takes precedence over key metadata: if the key's team has `metadata.priority`, that wins.
3. The priority string is matched against `priority_reservation` to get a reservation weight (e.g. `"prior1"` -> `0.50`).
4. Reserved RPM/TPM = `model_group_capacity * weight`. For a 180 RPM model with `prior1`, the key gets 90 RPM reserved.
5. Below `saturation_threshold` (0.80): priority limits are tracked but not enforced (generous mode; any key can use spare capacity). At or above the threshold: priority limits are strictly enforced (strict mode).
6. Keys with no priority, or a priority not in the mapping, fall into a shared `default_pool` at `default_priority` (0.25).
7. Model-wide capacity (100% of RPM/TPM) is always enforced regardless of saturation.

**Create a key with priority:**

```bash
curl -sk -X POST "$PROXY_BASE_URL/key/generate" \
  -H "Authorization: Bearer $LITELLM_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "key_alias": "premium-tier-key",
    "metadata": {"priority": "prior1"},
    "models": ["gpt-4o"],
    "rpm_limit": 100
  }'
```

**Update a key's priority:**

```bash
# Read-modify-write: metadata is replaced, so send the whole dict back.
current=$(curl -sk -X GET "$PROXY_BASE_URL/key/list?return_full_object=true&size=100" \
  -H "Authorization: Bearer $LITELLM_API_KEY" \
  | jq -c '.keys[] | select(.key_alias=="premium-tier-key") | .metadata')
merged=$(jq -c '. + {"priority": "prior2"}' <<<"$current")
curl -sk -X POST "$PROXY_BASE_URL/key/update" \
  -H "Authorization: Bearer $LITELLM_API_KEY" \
  -H "Content-Type: application/json" \
  -d "{\"key\": \"sk-xxxx...\", \"metadata\": $merged}"
```

Metadata is **replaced**, not merged. Passing `{"metadata": {"priority": "prior2"}}`
sets the key's metadata to exactly that dict and drops every other metadata key it
previously had, which is why the example above reads the current metadata first and
sends the whole dict back.

The only merge-like behavior is the omitted-metadata case: if the request body has
no `metadata` key at all, the existing metadata is preserved untouched. The moment
you include `metadata`, it is the full replacement.

Some metadata fields are reserved and immutable once set (see
`LiteLLM_Reserved_Metadata_Fields` in `proxy/_types.py`). Omit them and they are
preserved; send them with a different value and the update returns `400`.

**Set priority on a team (applies to all keys on that team):**

```bash
curl -sk -X POST "$PROXY_BASE_URL/team/new" \
  -H "Authorization: Bearer $LITELLM_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "team_alias": "premium-team",
    "metadata": {"priority": "prior1"}
  }'
```

Update a team's priority via `/team/update` with the same `metadata` structure. Team metadata priority takes precedence over individual key metadata priority.

**Inspect a key's priority:**

```bash
curl -sk -X GET "$PROXY_BASE_URL/key/info?key=sk-xxxx..." \
  -H "Authorization: Bearer $LITELLM_API_KEY"
```

The response includes the `metadata` field containing `{"priority": "prior1"}`.

**How `rpm_limit`/`tpm_limit` interact with priority:**

| Mechanism | Field | Scope | Behavior |
|-----------|-------|-------|----------|
| Per-key hard cap | `rpm_limit` / `tpm_limit` | Top-level on key | Hard cap regardless of model or saturation |
| Per-key per-model cap | `metadata.model_rpm_limit` / `metadata.model_tpm_limit` | Metadata on key | Hard cap for a specific model (exact model-name match) |
| Priority reservation | `metadata.priority` | Metadata on key/team | Fraction of model-group capacity reserved when saturated |
| Model-group capacity | `model_group_info.rpm` / `.tpm` | Router config | Total capacity of the model group (100% baseline) |

A key with `rpm_limit: 100` and `metadata.priority: "prior1"` (0.50 reservation on a 180 RPM model) is bounded by both: 100 RPM (key cap) and 90 RPM (priority reservation when saturated). The lower of the two wins.

### Priority to Server-Side Scheduling

The priority string above governs proxy-layer RPM allocation. It does not, by
itself, reach the inference server. A separate hook bridges it to a server-side
`priority` field that the GPU scheduler (vLLM/SGLang) uses to order and preempt
requests:

- `hooks/priority_bridge.py` reads the `htb_priority` ContextVar set by
  `dynamic_rate_limiter_v3_htb` and looks up `litellm_settings.priority_body_fields`.
- The mapped field-value pairs are merged into `data["extra_body"]`, which the
  OpenAI-compatible handler spreads into the upstream request body.

Config (already set on the ADEO proxy):

```yaml
litellm_settings:
  callbacks:
    - litellm_hooks.priority_bridge.priority_bridge
  priority_body_fields:
    prior1:
      priority: 0
    prior2:
      priority: 100
    prior3:
      priority: 200
```

These integers are the server-side scheduler priorities (lower = higher
priority), independent of the `priority_reservation` weights and of LiteLLM's
internal `DefaultPriorities` enum. See `docs/operations/rate-limiting/PRIORITY-BRIDGE-FEASIBILITY.md`.

### Browsing and Searching Keys

#### List and Filter Keys: `GET /key/list`

The primary endpoint for browsing keys. Supports 16 query parameters with AND-combined filtering.

**Query parameters:**

| Param | Type | Default | Description |
|-------|------|---------|-------------|
| `page` | `int` | `1` | Page number |
| `size` | `int` | `10` | Page size (max 100) |
| `user_id` | `string` | ; | Filter by user. Admins get substring/case-insensitive match |
| `team_id` | `string` | ; | Filter by team ID (exact) |
| `organization_id` | `string` | ; | Filter by organization ID (exact) |
| `key_hash` | `string` | ; | Filter by hashed token (exact) |
| `key_alias` | `string` | ; | Filter by alias. Admins get substring/case-insensitive match |
| `return_full_object` | `bool` | `false` | Return full key objects instead of just token strings |
| `include_team_keys` | `bool` | `false` | Include all keys for teams where caller is admin |
| `include_created_by_keys` | `bool` | `false` | Include keys created by the calling user |
| `sort_by` | `string` | ; | `spend`, `max_budget`, `created_at`, `updated_at`, `token`, `key_alias` |
| `sort_order` | `string` | `desc` | `asc` or `desc` |
| `expand` | `list[string]` | ; | Expand related objects. Supports `user` |
| `status` | `string` | ; | Filter by status. Currently supports `deleted` |
| `project_id` | `string` | ; | Filter by project ID |
| `access_group_id` | `string` | ; | Filter by access group membership |

**Filter by team:**

```bash
curl -sk -X GET "$PROXY_BASE_URL/key/list?team_id=my-team-id&page=1&size=50" \
  -H "Authorization: Bearer $LITELLM_API_KEY"
```

**Filter by organization:**

```bash
curl -sk -X GET "$PROXY_BASE_URL/key/list?organization_id=org-uuid-here" \
  -H "Authorization: Bearer $LITELLM_API_KEY"
```

**Search by alias (admins get substring matching):**

```bash
curl -sk -X GET "$PROXY_BASE_URL/key/list?key_alias=prod" \
  -H "Authorization: Bearer $LITELLM_API_KEY"
```

**Combine team + alias + full objects + sort by spend:**

```bash
curl -sk -X GET "$PROXY_BASE_URL/key/list?team_id=my-team&key_alias=prod&return_full_object=true&sort_by=spend&sort_order=desc&size=100" \
  -H "Authorization: Bearer $LITELLM_API_KEY"
```

**Find keys that can access a specific model (client-side filter with jq):**

There is no server-side model filter. Fetch full objects and filter client-side:

```bash
curl -sk -X GET "$PROXY_BASE_URL/key/list?return_full_object=true&size=100" \
  -H "Authorization: Bearer $LITELLM_API_KEY" \
  | python3 -c "import sys,json; [print(k['key_alias'],k['token'][:12]) for k in json.load(sys.stdin)['keys'] if 'gpt-4o' in (k.get('models') or [])]"
```

Note that a key's effective model access is the union of its own `models` array, the team's `models` array, and access-group models. A key with an empty `models` array may still inherit model access from its team.

#### Get All Keys for a Team: `GET /team/info`

Returns full team info plus all keys that belong to the team in the `keys` array.

```bash
curl -sk -X GET "$PROXY_BASE_URL/team/info?team_id=your-team-id" \
  -H "Authorization: Bearer $LITELLM_API_KEY"
```

#### Get All Teams (Each with Keys): `GET /team/list`

Returns all teams the caller can see, each with its `keys` array populated. Filter by `organization_id` to scope to an org.

```bash
curl -sk -X GET "$PROXY_BASE_URL/team/list?organization_id=org-uuid-here" \
  -H "Authorization: Bearer $LITELLM_API_KEY"
```

#### Search Key Aliases: `GET /key/aliases`

Returns alias strings with case-insensitive partial matching. Can be combined with `team_id` filter.

```bash
curl -sk -X GET "$PROXY_BASE_URL/key/aliases?search=prod&team_id=my-team" \
  -H "Authorization: Bearer $LITELLM_API_KEY"
```

#### Bulk Key Lookup: `POST /v2/key/info`

Admin-only. Look up multiple keys by token or alias in a single call.

```bash
curl -sk -X POST "$PROXY_BASE_URL/v2/key/info" \
  -H "Authorization: Bearer $LITELLM_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"key_aliases": ["prod-key", "staging-key"]}'
```

#### Quick Reference: Filter Combinations

| Goal | Endpoint |
|------|----------|
| Keys for a team | `/key/list?team_id=X` |
| Keys for an org | `/key/list?organization_id=X` |
| Keys for a user | `/key/list?user_id=X` |
| Keys by alias search | `/key/list?key_alias=X` |
| Aliases by search | `/key/aliases?search=X` |
| Aliases for a team | `/key/aliases?team_id=X` |
| Team + org + alias combined | `/key/list?team_id=X&organization_id=Y&key_alias=Z` |
| Single key by token | `/key/info?key=sk-...` |
| Multiple keys by tokens/aliases | `POST /v2/key/info` |
| All keys for a team (with team info) | `/team/info?team_id=X` |
| All teams with their keys | `/team/list` |
| Keys for an org (indirect) | `/organization/info` then `/key/list?organization_id=X` |
| Keys by model | `/key/list?return_full_object=true` + client-side filter |
| Deleted keys | `/key/list?status=deleted` |

---

## 3. Team Management

**Source:** `litellm/proxy/management_endpoints/team_endpoints.py`, `litellm/proxy/management_endpoints/team_callback_endpoints.py`

### Endpoint Summary

| Method | Path | Purpose |
|--------|------|---------|
| POST | `/team/new` | Create a new team |
| POST | `/team/update` | Update team settings |
| POST | `/team/delete` | Delete one or more teams |
| GET | `/team/info` | Get detailed info on a single team |
| GET | `/team/list` | List teams (filtered by user/org) |
| GET | `/v2/team/list` | Paginated list with filtering, sorting |
| GET | `/team/available` | List teams a user is eligible to self-join |
| GET | `/team/filter/ui` | Proxy-admin-only paginated search |
| POST | `/team/member_add` | Add one or more members |
| POST | `/team/bulk_member_add` | Bulk-add members with per-result response |
| POST | `/team/member_delete` | Remove a member |
| POST | `/team/member_update` | Update a member's budget, role, limits |
| GET | `/team/{team_id}/members/me` | Get the caller's own membership row |
| POST | `/team/block` | Block all calls from a team's keys |
| POST | `/team/unblock` | Unblock a team |
| POST | `/team/model/add` | Add models to a team's allowed list |
| POST | `/team/model/delete` | Remove models from a team's allowed list |
| GET | `/team/permissions_list` | Get team member permissions |
| POST | `/team/permissions_update` | Set permissions for one team |
| POST | `/team/permissions_bulk_update` | Append permissions across teams |
| GET | `/team/daily/activity` | Paginated daily spend/activity report |
| POST | `/team/{team_id}/callback` | Add a logging callback |
| POST | `/team/{team_id}/disable_logging` | Disable all logging callbacks |
| GET | `/team/{team_id}/callback` | Retrieve callback settings |

### POST `/team/new` ; Create a Team

**Auth:** `PROXY_ADMIN` or `ORG_ADMIN`.

**Request body:** `NewTeamRequest`

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `team_alias` | `Optional[str]` | No | Human-friendly team name. |
| `team_id` | `Optional[str]` | No | Auto-generated UUID if omitted. |
| `organization_id` | `Optional[str]` | No | Parent organization. |
| `admins` | `list` | No | List of admin user IDs. |
| `members` | `list` | No | List of member user IDs. |
| `members_with_roles` | `List[Member]` | No | Members with explicit roles. |
| `team_member_permissions` | `Optional[List[str]]` | No | Permissions available to team members. |
| `metadata` | `Optional[dict]` | No | Arbitrary metadata. |
| `tpm_limit` | `Optional[int]` | No | Team-level TPM limit. |
| `rpm_limit` | `Optional[int]` | No | Team-level RPM limit. |
| `max_budget` | `Optional[float]` | No | Team-level max budget (USD). |
| `soft_budget` | `Optional[float]` | No | Alert-only threshold. |
| `budget_duration` | `Optional[str]` | No | Reset period (`"1d"`, `"30d"`). |
| `budget_limits` | `Optional[List[BudgetLimitEntry]]` | No | Multiple concurrent budget windows. |
| `models` | `list` | No | Allowed models for team. Default `[]`. |
| `blocked` | `bool` | No | Whether team starts blocked. Default `false`. |
| `router_settings` | `Optional[UpdateRouterConfig]` | No | Per-team router settings. |
| `access_group_ids` | `Optional[List[str]]` | No | Access group IDs. |
| `default_team_member_models` | `Optional[List[str]]` | No | Default models for new team members. |

**`Member` model:**

| Field | Type | Description |
|-------|------|-------------|
| `user_id` | `Optional[str]` | User ID (one of `user_id`/`user_email` required) |
| `user_email` | `Optional[str]` | User email |
| `role` | `Literal["admin", "user"]` | Member role |

**Response:** `LiteLLM_TeamTable`

**Example:**

```bash
curl -X POST 'http://localhost:4000/team/new' \
  -H 'Authorization: Bearer {{ master_key }}' \
  -H 'Content-Type: application/json' \
  -d '{
    "team_alias": "ml-platform",
    "models": ["gpt-4o", "claude-3-5-sonnet"],
    "max_budget": 1000.0,
    "rpm_limit": 2000,
    "tpm_limit": 500000,
    "budget_duration": "30d",
    "members_with_roles": [
      {"role": "admin", "user_id": "user-123"},
      {"role": "user", "user_id": "user-456"}
    ]
  }'
```

### POST `/team/update` ; Update a Team

**Auth:** Proxy admin, org admin, or team admin (via `_verify_team_access`).

**Request body:** `UpdateTeamRequest`

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `team_id` | `str` | Yes | Team to update. |
| All other `NewTeamRequest` fields | ; | No | Any field can be updated. |

**Response:** `{team_id, data}` with updated team object.

**Example:**

```bash
curl -X POST 'http://localhost:4000/team/update' \
  -H 'Authorization: Bearer {{ master_key }}' \
  -H 'Content-Type: application/json' \
  -d '{
    "team_id": "team-123",
    "max_budget": 5000.0,
    "models": ["gpt-4o", "gpt-4o-mini", "claude-3-5-sonnet"]
  }'
```

### POST `/team/delete` ; Delete Teams

**Request body:** `DeleteTeamRequest`

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `team_ids` | `List[str]` | Yes | Team IDs to delete. |

Cascades: deletes all keys and memberships for each team.

### GET `/team/info` ; Get Team Detail

**Query params:**

| Param | Type | Required | Description |
|-------|------|----------|-------------|
| `team_id` | `str` | Yes | Team ID. |

Returns team with keys, memberships, and budget table.

### POST `/team/member_add` ; Add Members

**Request body:** `TeamMemberAddRequest`

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `team_id` | `str` | Yes | Team ID. |
| `member` | `Union[List[Member], Member]` | Yes | Single member or list. |
| `max_budget_in_team` | `Optional[float]` | No | Member's budget within the team. |
| `rpm_limit` | `Optional[int]` | No | Member's RPM limit within the team. |
| `tpm_limit` | `Optional[int]` | No | Member's TPM limit within the team. |
| `models` | `Optional[List[str]]` | No | Models this member can access. |

**Example:**

```bash
curl -X POST 'http://localhost:4000/team/member_add' \
  -H 'Authorization: Bearer {{ master_key }}' \
  -H 'Content-Type: application/json' \
  -d '{
    "team_id": "team-123",
    "member": {"role": "user", "user_id": "user-789"},
    "max_budget_in_team": 100.0
  }'
```

### POST `/team/member_update` ; Update a Member

Same fields as `TeamMemberAddRequest` plus `team_id`. Can update `max_budget_in_team`, `role`, `rpm_limit`, `tpm_limit`, `models`.

### POST `/team/model/add` ; Add Models to Team

**Request body:**

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `team_id` | `str` | Yes | Team ID. |
| `models` | `List[str]` | Yes | Models to add. |

### POST `/team/model/delete` ; Remove Models from Team

Same request body as `/team/model/add`.

### POST `/team/block` and `/team/unblock`

**Request body:**

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `team_id` | `str` | Yes | Team to block/unblock. |

### Team Budget / Rate Limit Fields

All inherited from `LiteLLM_BudgetTable`:

| Field | Type | Description |
|-------|------|-------|
| `max_budget` | `Optional[float]` | Hard USD spend cap. |
| `soft_budget` | `Optional[float]` | Alert-only threshold. |
| `tpm_limit` | `Optional[int]` | Team-level TPM limit. |
| `rpm_limit` | `Optional[int]` | Team-level RPM limit. |
| `model_max_budget` | `Optional[dict]` | Per-model max budget. |
| `model_rpm_limit` | `Optional[dict]` | Per-model RPM limit. Accepted top-level or inside `metadata`; the handler relocates it into `metadata`. Exact model-name match; see [Per-Model Rate Limits](#per-model-rate-limits). |
| `model_tpm_limit` | `Optional[dict]` | Per-model TPM limit. Same handling and matching as `model_rpm_limit`. |
| `budget_duration` | `Optional[str]` | Reset window. |
| `budget_limits` | `Optional[List[BudgetLimitEntry]]` | Multiple concurrent budgets. |

---

## 4. Organization Management

**Source:** `litellm/proxy/management_endpoints/organization_endpoints.py`

### Endpoint Summary

| Method | Path | Purpose | Min Role |
|--------|------|---------|----------|
| POST | `/organization/new` | Create organization | `PROXY_ADMIN` |
| PATCH | `/organization/update` | Update organization | `PROXY_ADMIN` or `ORG_ADMIN` |
| DELETE | `/organization/delete` | Delete organizations | `PROXY_ADMIN` |
| GET | `/organization/list` | List organizations | Any authenticated (scoped) |
| GET | `/organization/info` | Get organization detail | `PROXY_ADMIN`/`PROXY_ADMIN_VIEW_ONLY` or `ORG_ADMIN` |
| POST | `/organization/info` | Deprecated; bulk info | Same as above |
| POST | `/organization/member_add` | Add members | `PROXY_ADMIN` or `ORG_ADMIN` |
| PATCH | `/organization/member_update` | Update member role/budget | `PROXY_ADMIN` or `ORG_ADMIN` |
| DELETE | `/organization/member_delete` | Remove member | `PROXY_ADMIN` or `ORG_ADMIN` |
| GET | `/organization/daily/activity` | Daily spend analytics | Any authenticated (scoped) |

### POST `/organization/new` ; Create an Organization

**Auth:** `PROXY_ADMIN` only.

**Request body:** `NewOrganizationRequest` (extends `LiteLLM_BudgetTable`)

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `organization_alias` | `str` | Yes | Human-friendly name. |
| `organization_id` | `Optional[str]` | No | Auto-generated UUID if omitted. |
| `models` | `List` | No | Models the org can access. Default `[]`. |
| `budget_id` | `Optional[str]` | No | Existing budget ID. If omitted, one is created from budget fields. |
| `metadata` | `Optional[dict]` | No | Free-form metadata. |
| `model_rpm_limit` | `Optional[Dict[str, int]]` | No | Per-model RPM limit. Exact model-name match; see [Per-Model Rate Limits](#per-model-rate-limits). |
| `model_tpm_limit` | `Optional[Dict[str, int]]` | No | Per-model TPM limit. Exact model-name match. |
| `object_permission` | `Optional[LiteLLM_ObjectPermissionBase]` | No | Org-scoped object permissions (MCP, vector stores, agents). |
| `soft_budget` | `Optional[float]` | No | Alert-only threshold. |
| `max_budget` | `Optional[float]` | No | Hard USD budget cap. |
| `tpm_limit` | `Optional[int]` | No | Org-level TPM limit. |
| `rpm_limit` | `Optional[int]` | No | Org-level RPM limit. |
| `model_max_budget` | `Optional[dict]` | No | Per-model max budget. |
| `budget_duration` | `Optional[str]` | No | Reset window (`"1d"`, `"30d"`). |
| `allowed_models` | `Optional[List[str]]` | No | Per-member model scope. |

**Response:** `NewOrganizationResponse` (extends `LiteLLM_OrganizationTable`)

**Example:**

```bash
curl -X POST 'http://localhost:4000/organization/new' \
  -H 'Authorization: Bearer {{ master_key }}' \
  -H 'Content-Type: application/json' \
  -d '{
    "organization_alias": "acme-corp",
    "models": ["gpt-4o", "claude-3-5-sonnet"],
    "max_budget": 500.0,
    "tpm_limit": 1000000,
    "rpm_limit": 5000,
    "budget_duration": "30d"
  }'
```

### PATCH `/organization/update` ; Update an Organization

**Auth:** `PROXY_ADMIN` or `ORG_ADMIN` of target org.

**Request body:** `LiteLLM_OrganizationTableUpdate`

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `organization_id` | `Optional[str]` | Yes (enforced in handler) | Target org. |
| `organization_alias` | `Optional[str]` | No | New alias. |
| `budget_id` | `Optional[str]` | No | Switch to a different budget. |
| `metadata` | `Optional[dict]` | No | Merged with existing. |
| `models` | `Optional[List[str]]` | No | Updated model access. |
| `object_permission` | `Optional[LiteLLM_ObjectPermissionBase]` | No | Upserted. |
| All inherited `LiteLLM_BudgetTable` fields | ; | No | Budget/rate-limit updates. |

Also accepts a nested `litellm_budget_table` object (UI-style payload).

**Response:** `LiteLLM_OrganizationTableWithMembers` (includes `members` and `teams` lists).

**Example:**

```bash
curl -X PATCH 'http://localhost:4000/organization/update' \
  -H 'Authorization: Bearer {{ master_key }}' \
  -H 'Content-Type: application/json' \
  -d '{
    "organization_id": "org-123",
    "organization_alias": "acme-corp-renamed",
    "max_budget": 1000.0,
    "models": ["gpt-4o", "gpt-4o-mini"]
  }'
```

### DELETE `/organization/delete` ; Delete Organizations

**Auth:** `PROXY_ADMIN` only. Cascades: deletes all teams, memberships, and keys.

**Request body:** `DeleteOrganizationRequest`

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `organization_ids` | `List[str]` | Yes | Org IDs to delete. |

**Example:**

```bash
curl -X DELETE 'http://localhost:4000/organization/delete' \
  -H 'Authorization: Bearer {{ master_key }}' \
  -H 'Content-Type: application/json' \
  -d '{"organization_ids": ["org-123"]}'
```

### GET `/organization/list` ; List Organizations

**Auth:** Any authenticated. Proxy admins see all; internal users see only their memberships.

**Query params:**

| Param | Type | Required | Description |
|-------|------|----------|-------------|
| `org_id` | `Optional[str]` | No | Exact org ID match. |
| `org_alias` | `Optional[str]` | No | Case-insensitive partial match. |

### GET `/organization/info` ; Get Organization Detail

**Query params:**

| Param | Type | Required | Description |
|-------|------|----------|-------------|
| `organization_id` | `str` | Yes | Org ID. |

Returns org with budget, members (including user objects), teams, and `object_permission`.

### POST `/organization/member_add` ; Add Members

**Request body:** `OrganizationMemberAddRequest`

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `organization_id` | `str` | Yes | Target org. |
| `member` | `Union[List[OrgMember], OrgMember]` | Yes | Single or list. |
| `max_budget_in_organization` | `Optional[float]` | No | User's max budget within the org. |

**`OrgMember`:**

| Field | Type | Description |
|-------|------|-------------|
| `user_id` | `Optional[str]` | User ID (one of `user_id`/`user_email` required) |
| `user_email` | `Optional[str]` | User email |
| `role` | `Literal["org_admin", "internal_user", "internal_user_viewer"]` | Org-scoped role |

**Example:**

```bash
curl -X POST 'http://localhost:4000/organization/member_add' \
  -H 'Authorization: Bearer {{ master_key }}' \
  -H 'Content-Type: application/json' \
  -d '{
    "organization_id": "org-123",
    "member": {"role": "internal_user", "user_id": "user-456"},
    "max_budget_in_organization": 100.0
  }'
```

### PATCH `/organization/member_update` ; Update a Member

**Request body:** `OrganizationMemberUpdateRequest`

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `organization_id` | `str` | Yes | Target org. |
| `user_id` | `Optional[str]` | One of required | User to update. |
| `user_email` | `Optional[str]` | One of required | Resolved to `user_id` if only email given. |
| `max_budget_in_organization` | `Optional[float]` | No | Creates/updates the member's org budget. |
| `role` | `Optional[LitellmUserRoles]` | No | `org_admin`, `internal_user`, or `internal_user_viewer`. |

### DELETE `/organization/member_delete` ; Remove a Member

**Request body:** `OrganizationMemberDeleteRequest`

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `organization_id` | `str` | Yes | Target org. |
| `user_id` | `Optional[str]` | One of required | User to remove. |
| `user_email` | `Optional[str]` | One of required | Resolved to `user_id`. |

---

## 5. Model Management and Model Rates

**Source:** `litellm/proxy/management_endpoints/model_management_endpoints.py`

### Endpoint Summary

| Method | Path | Purpose |
|--------|------|---------|
| POST | `/model/new` | Register a new model/deployment |
| POST | `/model/update` | Full update (PUT-style, legacy) |
| PATCH | `/model/{model_id}/update` | Partial update (preferred) |
| POST | `/model/delete` | Delete/deregister a model |
| GET | `/v1/models` | OpenAI-compatible list models |
| GET | `/models` | Alias for `/v1/models` |
| GET | `/v1/models/{model_id}` | Get single model |
| GET | `/models/{model_id}` | Alias for above |
| GET | `/model/info` | Detailed model info with pricing |
| GET | `/v1/model/info` | Alias for `/model/info` |
| GET | `/v2/model/info` | Paginated model info with search/sort |
| GET | `/model/settings` | Provider fields for UI |
| GET | `/model_group/info` | Pricing, mode, capabilities per model group |
| POST | `/access_group/new` | Create a model access group |
| GET | `/access_group/list` | List access groups |
| GET | `/access_group/{id}/info` | Get access group detail |
| PUT | `/access_group/{id}/update` | Update access group |
| DELETE | `/access_group/{id}/delete` | Delete access group |
| GET | `/model/streaming_metrics` | Streaming metrics |
| GET | `/model/metrics` | Model metrics |
| GET | `/model/metrics/slow_responses` | Slow response metrics |
| GET | `/model/metrics/exceptions` | Exception metrics |
| POST | `/reload/model_cost_map` | Reload the model cost map |
| POST | `/schedule/model_cost_map_reload` | Schedule a cost map reload |
| DELETE | `/schedule/model_cost_map_reload` | Cancel scheduled reload |
| GET | `/schedule/model_cost_map_reload/status` | Get scheduled reload status |
| GET | `/model/cost_map/source` | Get cost map source |

### POST `/model/new` ; Register a New Model/Deployment

**Auth:** Proxy admin or team admin. Requires `STORE_MODEL_IN_DB=True`.

**Request body:** `Deployment`

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `model_name` | `str` | Yes | Name users call this model by (e.g. `"my-gpt-4o"`). |
| `litellm_params.model` | `str` | Yes | Actual model identifier (e.g. `"azure/my-deployment"`). |
| `litellm_params.api_key` | `Optional[str]` | No | Provider API key. |
| `litellm_params.api_base` | `Optional[str]` | No | API base URL. |
| `litellm_params.api_version` | `Optional[str]` | No | API version (Azure). |
| `litellm_params.timeout` | `Optional[float]` | No | Request timeout. |
| `litellm_params.max_retries` | `Optional[int]` | No | Max retries. |
| `litellm_params.custom_llm_provider` | `Optional[str]` | No | Override provider detection. |
| `litellm_params.max_budget` | `Optional[float]` | No | Deployment-level max budget (USD). |
| `litellm_params.budget_duration` | `Optional[str]` | No | Budget reset period. |
| `litellm_params.input_cost_per_token` | `Optional[float]` | No | Custom input cost per token. |
| `litellm_params.output_cost_per_token` | `Optional[float]` | No | Custom output cost per token. |

**Example:**

```bash
curl -X POST 'http://localhost:4000/model/new' \
  -H 'Authorization: Bearer {{ master_key }}' \
  -H 'Content-Type: application/json' \
  -d '{
    "model_name": "gpt-4o",
    "litellm_params": {
      "model": "azure/gpt-4o-deployment",
      "api_key": "your-azure-key",
      "api_base": "https://my-resource.openai.azure.com",
      "api_version": "2024-06-01"
    }
  }'
```

### Duplicating a Model Without Controller Interference

There are two independent mechanisms that can delete manually-created model duplicates. Both must be accounted for.

#### 1. OICM Discovery Controller (`oicm_uuid` deduplication)

The controller (`oicm-litellm-layer/controller`) groups LiteLLM models by the `oicm_uuid` field in `model_info` and reconciles each group down to one deployment per UUID. Different deployment IDs sharing that UUID are managed duplicates; the controller retains the richest entry and removes the others on the next sync. Entries with a repeated deployment ID are multiple `/model/info` views of the same deployment, including a global alias, so they are all preserved.

The controller's `_pick_richest_entry` logic ranks genuinely separate deployments by the number of config keys (`rpm`, `tpm`, `max_parallel_requests`, cost fields) present in `litellm_params`. A duplicate that only adds extra body fields (e.g. `chat_template_kwargs`) loses to the original.

Models without an `oicm_uuid` in `model_info` are invisible to the controller and never deleted by it. That immunity is a supported, deliberate pattern, not a temporary workaround. An unmanaged entry exists so one upstream deployment can answer to more than one public name, where the second name needs its own request parameters, headers or body fields. Use `model_group_alias` when the second name needs nothing of its own (see "Model-group aliases"); use an unmanaged entry when it does. A `POST /model/new` that reuses a public `model_name` is another router deployment, not a global alias, and that is exactly what makes per-name parameters possible.

Both patterns are in production use and both are expected to outlive any single backend migration. A public name is a contract we keep with callers. The workload behind it is an implementation detail we replace. Renaming or repointing a public name onto different weights, a different engine, or a different vendor is intended behavior. A model id such as `zai-org/GLM-5.3-Flash` that currently reaches a `deepseek-ai/DeepSeek-V4.1-Flash` deployment is not a misconfiguration and is not a defect. Read the routing table, not the name, when you need to know what actually serves a request.

##### Verified regression: global aliases caused target deletion (2026-11-11)

Before the alias-aware controller fix, `/model/info` exposed both the canonical
name and its global alias with the same `model_info.id` / deployment ID and
`oicm_uuid`. The two entries represented **one** real deployment:

| Name | Deployment ID |
|------|---------------|
| `Qwen/Qwen3.6-35B-A3B-FP8` | one shared ID |
| `Qwen3.6-35B-A3B-FP8` | the same shared ID |

Duplicate selection counted these display entries as independent backends. It
scheduled a `/model/delete` for their shared ID, deleting the target behind both
names. If the alias was retained as the richer view, its short `model_name`
then differed from the discovered canonical name and caused a delete and
re-register instead of a no-op patch. Backend probes continued to return 200,
and `Deleted 1/1 models` reported success: those were valid operations on the
wrong selection, not evidence of backend failure or a missing OICM UUID.

The controller now collapses repeated deployment IDs, retains the original
canonical entry, and only compares genuinely different IDs for duplicate cleanup.
The regression reproduces canonical and alias rows sharing an ID and asserts
both `deletes == []` and `registers == []`.

After changing this behavior, verify beyond the startup log: wait for a later
`SYNC_INTERVAL` reconciliation and check successful short and full-name
inference share one `x-litellm-model-id` and canonical `x-litellm-model-api-base`.
Repeated `Starting full sync` / `Full sync complete` messages must contain no
`Deleted` / re-registration of that target. A `db_model` read, a transient
`Cannot edit config-based model` patch, or a stale router-settings read cannot
replace this direct identity check. Prefer an alias, or a deliberate unmanaged
entry when per-name parameters are required, over repointing this route ad hoc.

#### 2. LiteLLM Proxy `add_deployment` background job (in-memory eviction)

Even if a duplicate has no `oicm_uuid` (so the controller ignores it), the LiteLLM proxy itself runs a background `add_deployment` job every 30 seconds. This job fetches all models from the database, builds a combined ID list (DB models + config.yaml models), and evicts any router deployment whose ID is not in that list.

The `/model/new` endpoint returns `db_model: false` in its immediate response, which is a known inconsistency. The model IS written to the database, but the response object has `db_model: false` because it is constructed from the in-memory `LiteLLM_ProxyModelTable` before the 30-second `add_deployment` cycle corrects it to `db_model: true` in the router. As long as the model row exists in the DB, the `add_deployment` job will keep it in the router.

The real risk is a proxy restart. If the proxy restarts before the model has been confirmed in the DB (or if `store_model_in_db` is not `True`), the model will not be loaded on startup. Always verify persistence by checking `db_model: true` via `/model/info` after creation, and by confirming the model survives a PATCH to `/model/{model_id}/update`.

#### Creating a persistent duplicate

To create a duplicate that survives both mechanisms, omit the `model_info` block entirely (so no `oicm_uuid` is set) and include `"db_model": true` explicitly in `model_info` to force DB persistence from creation:

```bash
curl -sk -X POST "$PROXY_BASE_URL/model/new" \
  -H "Authorization: Bearer $LITELLM_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model_name": "MiniMaxAI/MiniMax-M3-MXFP8-no-think",
    "litellm_params": {
      "model": "hosted_vllm/MiniMaxAI/MiniMax-M3-MXFP8",
      "api_base": "http://s-908d3952-1e69-40a4-95b9-db1abff27fcb.adeo.svc.cluster.local:8080/v1",
      "api_key": "",
      "drop_params": true,
      "rpm": 500,
      "chat_template_kwargs": {"thinking_mode": "disabled"}
    },
    "model_info": {
      "db_model": true
    }
  }'
```

Key points:

- Include `"model_info": {"db_model": true}` to force DB persistence. The `/model/new` response may still show `db_model: false`, but the model IS in the DB; the 30-second `add_deployment` cycle will correct the router flag to `true`
- Do NOT include any `oicm_*` fields in `model_info`. Without `oicm_uuid`, the controller ignores the entry entirely
- Copy the `model` and `api_base` from the original deployment so traffic still routes to the same vLLM endpoint
- Add any extra body fields (like `chat_template_kwargs`) directly in `litellm_params`
- After creation, verify persistence by checking `/model/info` shows `db_model: true` and `oicm_uuid: NONE`, and confirm the model survives a PATCH to `/model/{model_id}/update`

#### Why an unmanaged entry survives, and the two mechanisms are different

The two mechanisms above are independent and neither substitutes for the
other. A row needs both properties, and each is controlled by a different
field:

| Property | Field | Protects against |
|----------|-------|------------------|
| Controller immunity | `model_info.oicm_uuid` absent | Discovery-controller deletion and duplicate reconciliation |
| Router persistence | `model_info.db_model: true` | The proxy's 30-second `add_deployment` eviction |

`db_model` has **no** effect on the controller. `_oicm_managed()` in
`controller/reconciler.py` returns `bool(model_info.get("oicm_uuid"))`, so
`db_model: true` alone still gets a row deleted once OICM stops listing its
load. Conversely, `oicm_uuid` absent alone leaves the row invisible to the
controller but still vulnerable to router eviction unless the DB lists it.

Verified 2026-11-17 on an unmanaged Qwen row: `db_model: true` with
`oicm_uuid: NONE` survived repeated controller syncs with no `Deleted` line,
and stayed routable.

The controller's `Full sync complete: N models registered` count reports only
its own managed keys, so it stays the same before and after an unmanaged row
is added. Do not use that count to confirm or deny the row's existence; read
`/v2/model/info` and check `db_model` and `oicm_uuid` per row instead.

#### Creating one by hand (used 2026-11-17)

There is no script for this. Use `POST /model/new`
with the payload shape above, taking `model`, `api_base`, and pricing from the
deployment you are duplicating and adding only the parameters you mean to
change:

```bash
curl -sk -X POST "$PROXY_BASE_URL/model/new" \
  -H "Authorization: Bearer $LITELLM_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{
    "model_name": "Qwen/Qwen3-Next-80B-A3B-Instruct",
    "litellm_params": {
      "model": "hosted_vllm/Qwen/Qwen3.8-Flash-Next-FP8",
      "api_base": "http://s-b3784f33-e53f-4dfb-b8ae-4f588f44f926.adeo.svc.cluster.local:8080/v1",
      "api_key": "",
      "drop_params": true,
      "input_cost_per_token": 1.5e-07,
      "output_cost_per_token": 4.7e-07,
      "reasoning_effort": "none"
    },
    "model_info": {"db_model": true}
  }'
```

Inherit `drop_params` and the source's pricing rather than inventing values:
the inherited `drop_params: true` is what lets a caller's unsupported parameter
be dropped instead of failing the request, and copying pricing keeps billing on
the real upstream's rate. Add no sampling parameters you were not asked for.

This is not a global alias. It is a separate deployment with its own
`model_info.id`, so it carries its own health state, cooldown, and RPM/TPM
counters, and it books its own `model_group` bucket in usage even though it
prices against the same upstream. Use an alias when both names should share
one deployment; use this when one name must send different parameters.

#### Reusing a public name that is still served

Creating an unmanaged row under a name that an OICM deployment still serves
does **not** take the name over. The router load-balances both rows, observed
on 2026-11-17 as a 58/42 split between the real deployment and the unmanaged
row, so the same model id returned reasoning content on some requests and none
on others. `POST /model/new` does not reject the duplicate name; only the
`db_model` payload above and `/v2/model/info` make the collision visible.

Rename or delete the unmanaged row, or retake the name after the original
workload is undeployed and the controller has removed its row. Do not leave a
shared name split across two deployments that behave differently.

### POST `/model/update` ; Full Update (Legacy)

**Request body:** `ModelUpdateRequest`

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `model_name` | `str` | Yes | Model name. |
| `litellm_params` | `dict` | Yes | Updated params. |

### PATCH `/model/{model_id}/update` ; Partial Update (Preferred)

**Path param:** `model_id` ; the LiteLLM model UUID (not the model name). Obtain it from `GET /model/info`.

**Request body:** Partial `Deployment` fields. Only the fields you want to change. Supports two top-level keys: `litellm_params` (provider connection settings, rate limits) and `model_info` (metadata, mode, custom IDs).

**Example:**

```bash
curl -X PATCH 'http://localhost:4000/model/7916282c-35b8-4242-85a3-dbfee75d54f5/update' \
  -H 'Authorization: Bearer {{ master_key }}' \
  -H 'Content-Type: application/json' \
  -d '{
    "litellm_params": {
      "api_key": "new-api-key"
    }
  }'
```

### Model RPM/TPM Rate Limits

Per-deployment RPM and TPM limits control how many requests or tokens per minute a single model deployment will accept. The router enforces these as pre-call checks before routing a request to the deployment.

**Setting RPM/TPM via PATCH `/model/{model_id}/update`:**

The rate limit must be set inside `litellm_params`, not `model_info`. The UI (`model_info_view.tsx`) reads `litellm_params.rpm` and `litellm_params.tpm` to display the values. Setting `model_info.rpm` alone stores the value but it will not appear in the UI.

```bash
curl -sk -X PATCH "$PROXY_BASE_URL/model/{model_id}/update" \
  -H "Authorization: Bearer $LITELLM_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "litellm_params": {
      "rpm": 100,
      "tpm": 100000
    }
  }'
```

**Finding the `model_id`:**

The `model_id` is a LiteLLM-generated UUID, not the model name. Fetch it from `GET /model/info`:

```bash
curl -sk -X GET "$PROXY_BASE_URL/model/info" \
  -H "Authorization: Bearer $LITELLM_API_KEY" \
  | python3 -c "
import json, sys
data = json.load(sys.stdin)
for m in data.get('data', []):
    name = m.get('model_name', '')
    model_id = m.get('model_info', {}).get('id', 'NO ID')
    rpm = m.get('litellm_params', {}).get('rpm', 'NOT SET')
    tpm = m.get('litellm_params', {}).get('tpm', 'NOT SET')
    print(f'{name}: model_id={model_id}  rpm={rpm}  tpm={tpm}')
"
```

**Field mapping:**

| Payload field | Stored as | UI reads | Router enforces |
|---------------|-----------|----------|-----------------|
| `litellm_params.rpm` | `litellm_params.rpm` | Yes (`litellm_params.rpm`) | Yes (pre-call RPM check) |
| `litellm_params.tpm` | `litellm_params.tpm` | Yes (`litellm_params.tpm`) | Yes (pre-call TPM check) |
| `model_info.rpm` | `model_info.rpm` + `litellm_params.rpm_limit` | No | Yes (via `rpm_limit`) |
| `model_info.tpm` | `model_info.tpm` + `litellm_params.tpm_limit` | No | Yes (via `tpm_limit`) |

To set RPM that is both enforced by the router and visible in the UI, use `litellm_params.rpm`. The `model_info.rpm` payload sets `rpm_limit` (which the router also enforces) but the UI does not display `rpm_limit`; it only displays `rpm`.

**Verifying after setting:**

```bash
curl -sk -X GET "$PROXY_BASE_URL/model/info" \
  -H "Authorization: Bearer $LITELLM_API_KEY" \
  | python3 -c "
import json, sys
data = json.load(sys.stdin)
for m in data.get('data', []):
    name = m.get('model_name', '')
    lp = m.get('litellm_params', {})
    print(f'{name}: rpm={lp.get("rpm", "NOT SET")}  tpm={lp.get("tpm", "NOT SET")}')
"
```

**How the router enforces RPM/TPM:**

At request time, the router performs a pre-call check on the selected deployment. It reads the deployment's `rpm`/`tpm` (or `rpm_limit`/`tpm_limit`) from `litellm_params`, checks the current rolling-window counter, and raises a `RateLimitError` if the limit would be exceeded. The deployment is then skipped (or the request fails if no other deployment is available). This is separate from key-level and team-level `rpm_limit`/`tpm_limit`, which are enforced by the `DynamicRateLimitHandler`.

### POST `/model/delete` ; Delete a Model

**Request body:** `ModelDeleteRequest`

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `id` | `str` | Yes | The LiteLLM model UUID to delete. |

### GET `/model/info` ; List Model Info with Pricing

Returns all registered models with pricing, provider, and configuration details.

**Query params:**

| Param | Type | Required | Description |
|-------|------|----------|-------------|
| `litellm_model_name` | `Optional[str]` | No | Filter by LiteLLM model name. |

**Example:**

```bash
curl -X GET 'http://localhost:4000/model/info' \
  -H 'Authorization: Bearer {{ master_key }}'
```

### GET `/model_group/info` ; Model Group Info

Returns pricing, mode, and capabilities per model group (model_name).

**Example:**

```bash
curl -X GET 'http://localhost:4000/model_group/info' \
  -H 'Authorization: Bearer {{ master_key }}'
```

### Model Pricing / Cost Map

LiteLLM maintains a built-in cost map (`model_prices_and_context_window.json`) with pricing for all known models. Custom pricing can be set per-deployment via `input_cost_per_token` / `output_cost_per_token` on the `Deployment` model.

| Endpoint | Method | Purpose |
|----------|--------|---------|
| `/reload/model_cost_map` | POST | Reload the cost map from source |
| `/schedule/model_cost_map_reload` | POST | Schedule a reload |
| `/schedule/model_cost_map_reload` | DELETE | Cancel scheduled reload |
| `/schedule/model_cost_map_reload/status` | GET | Get reload status |
| `/model/cost_map/source` | GET | Get the cost map source (url or file) |

---

## 6. Fallback Management

**Source:** `litellm/proxy/management_endpoints/fallback_management_endpoints.py`

> **Database requirement:** All three endpoints require `STORE_MODEL_IN_DB=True` and a connected Prisma database. If either is missing, they return `400`.

### Endpoint Summary

| Method | Path | Purpose |
|--------|------|---------|
| POST | `/fallback` | Create or update fallbacks for a model |
| GET | `/fallback/{model}` | Get fallbacks for a model |
| DELETE | `/fallback/{model}` | Delete fallbacks for a model |

### Important: Path Parameter Bug with Model Names Containing Slashes

The GET and DELETE endpoints use `/fallback/{model}` where `{model}` is a standard FastAPI path parameter. FastAPI path parameters do **not** match slashes by default. Model names that contain a `/` (e.g. `zai-org/GLM-5.2-FP8`, `openai/gpt-4o`, `azure/my-deployment`) will **not** match the route and will return a bare `404 {"detail":"Not Found"}` (FastAPI's default unmatched-route response, not a custom error from the handler).

The POST endpoint is unaffected because it takes the model name in the JSON request body, not the URL path.

**Affected:** `GET /fallback/{model}` and `DELETE /fallback/{model}` for any model name containing `/`.

**Not affected:** `POST /fallback` (body-based), and GET/DELETE for model names without slashes (e.g. `gpt-4o`).

### Correct Approach for Setting Fallbacks

Always use `POST /fallback` to create or update fallbacks. It accepts the model name in the JSON body, so slashes are not an issue.

```bash
curl -sk -X POST "$PROXY_BASE_URL/fallback" \
  -H "Authorization: Bearer $LITELLM_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "zai-org/GLM-5.2-FP8",
    "fallback_models": ["zai-org/GLM-5.1-FP8", "MiniMaxAI/MiniMax-M3-MXFP8"],
    "fallback_type": "general"
  }'
```

### Correct Approach for Verifying Fallbacks

Since `GET /fallback/{model}` may return 404 for model names with slashes, use these endpoints instead to verify that fallbacks are applied:

**1. `GET /router/settings` ; returns `current_values.fallbacks`:**

```bash
curl -sk -X GET "$PROXY_BASE_URL/router/settings" \
  -H "Authorization: Bearer $LITELLM_API_KEY" \
  | python3 -c "
import json, sys
data = json.load(sys.stdin)
for field in data.get('fields', []):
    if field['field_name'] == 'fallbacks':
        print(json.dumps(field['field_value'], indent=2))
"
```

This returns the live fallback configuration from the in-memory router instance, e.g.:

```json
[{"zai-org/GLM-5.2-FP8": ["zai-org/GLM-5.1-FP8", "MiniMaxAI/MiniMax-M3-MXFP8"]}]
```

**2. `GET /get/config/callbacks` ; returns `router_settings.fallbacks`:**

```bash
curl -sk -X GET "$PROXY_BASE_URL/get/config/callbacks" \
  -H "Authorization: Bearer $LITELLM_API_KEY" \
  | python3 -c "
import json, sys
data = json.load(sys.stdin)
print(json.dumps(data.get('router_settings', {}).get('fallbacks', []), indent=2))
"
```

**3. UI:** Global fallbacks are visible in the Admin UI under **Models** page > **Fallbacks** tab. They are NOT visible in the per-team Router Settings panel, because global fallbacks are stored in the `litellm_config` DB table and the in-memory router, not in the team's `router_settings` field. Per-team fallbacks (set via `router_settings` on `/team/new` or `/team/update`) would appear in the team detail page.

### POST `/fallback` ; Create or Update Fallbacks

**Request body:** `FallbackCreateRequest`

| Field | Type | Required | Default | Description |
|-------|------|----------|---------|-------------|
| `model` | `str` | Yes | ; | Primary model name (must exist in router). |
| `fallback_models` | `List[str]` | Yes | ; | Fallback model names in priority order (min 1, no duplicates). |
| `fallback_type` | `Literal["general", "context_window", "content_policy"]` | No | `"general"` | Type of fallback. |

**Validation performed:**

1. `model` must be non-empty.
2. `fallback_models` must have at least one entry and no duplicates.
3. The primary `model` must exist in `llm_router.model_names`. Returns `404` with `available_models` if not.
4. Every model in `fallback_models` must exist in `llm_router.model_names`. Returns `400` with `available_models` for invalid ones.
5. The primary `model` cannot be its own fallback. Returns `400`.

**Behavior:** Maps `fallback_type` to config key (`general` -> `fallbacks`, `context_window` -> `context_window_fallbacks`, `content_policy` -> `content_policy_fallbacks`). Persists to `litellm_config` DB table (param_name=`router_settings`) and updates the in-memory router live via `setattr(llm_router, <fallback_key>, existing_fallbacks)`.

**Response:** `FallbackResponse`

| Field | Type | Description |
|-------|------|-------------|
| `model` | `str` | Model name. |
| `fallback_models` | `List[str]` | Fallback model names. |
| `fallback_type` | `str` | Type of fallback. |
| `message` | `str` | Success message. |

**Example:**

```bash
curl -sk -X POST "$PROXY_BASE_URL/fallback" \
  -H "Authorization: Bearer $LITELLM_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "gpt-4o",
    "fallback_models": ["claude-3-5-sonnet", "gpt-4o-mini"],
    "fallback_type": "general"
  }'
```

### GET `/fallback/{model}` ; Get Fallbacks

**Path param:** `model`

> **Warning:** This endpoint returns `404 {"detail":"Not Found"}` for model names containing `/` (e.g. `zai-org/GLM-5.2-FP8`). This is a FastAPI path parameter limitation, not a missing fallback. Use `GET /router/settings` or `GET /get/config/callbacks` to verify fallbacks instead. See [Important: Path Parameter Bug](#important-path-parameter-bug-with-model-names-containing-slashes).

**Query params:**

| Param | Type | Default | Description |
|-------|------|---------|-------------|
| `fallback_type` | `Literal["general", "context_window", "content_policy"]` | `"general"` | Type to retrieve. |

Reads from the in-memory router via `get_all_fallbacks()` -> `getattr(llm_router, "fallbacks", [])` -> `get_fallback_model_group()`. Returns `404` if no fallbacks configured for the model.

**Example (works for model names without slashes):**

```bash
curl -sk -X GET "$PROXY_BASE_URL/fallback/gpt-4o?fallback_type=general" \
  -H "Authorization: Bearer $LITELLM_API_KEY"
```

### DELETE `/fallback/{model}` ; Delete Fallbacks

**Path param:** `model`

> **Warning:** Same slash limitation as GET. Use `POST /config/update` with `router_settings.fallbacks` to overwrite the full fallback list if you need to remove a fallback for a model with `/` in its name.

**Query params:** Same as GET.

Removes the fallback config from DB and updates the in-memory router. Returns `404` if not found.

**Example (works for model names without slashes):**

```bash
curl -sk -X DELETE "$PROXY_BASE_URL/fallback/gpt-4o?fallback_type=general" \
  -H "Authorization: Bearer $LITELLM_API_KEY"
```

### How Fallbacks Work at Request Time

When a request to the primary model fails (e.g. timeout, rate limit, 500 error), the router checks the `fallbacks` list for a matching entry. The lookup uses `get_fallback_model_group()` which checks: (1) exact model name match, (2) stripped model name match, (3) generic wildcard `*` fallback. If a match is found, the router tries each fallback model in order until one succeeds or all are exhausted (`max_fallbacks` controls the cap, default 5).

---

## 7. Router Settings

**Source:** `litellm/proxy/management_endpoints/router_settings_endpoints.py`, `litellm/proxy/proxy_server.py`

### Endpoint Summary

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/router/settings` | Get all router settings with current live values |
| GET | `/router/fields` | Get router field definitions (no values) |
| POST | `/config/update` | Update config including `router_settings` |
| GET | `/get/config/callbacks` | Get config including live router settings |

### GET `/router/settings` ; Get Router Settings

Returns all configurable router settings with metadata and their current live values.

**Response:** `RouterSettingsResponse`

| Field | Type | Description |
|-------|------|-------------|
| `fields` | `List[RouterSettingsField]` | All configurable settings with metadata. |
| `current_values` | `Dict[str, Any]` | Current values from router instance + config. |
| `routing_strategy_descriptions` | `Dict[str, str]` | Human-readable strategy descriptions. |

**Example:**

```bash
curl -X GET 'http://localhost:4000/router/settings' \
  -H 'Authorization: Bearer {{ master_key }}'
```

### POST `/config/update` ; Update Router Settings

**Auth:** `PROXY_ADMIN` only. Requires DB connected.

**Request body:** `ConfigYAML`

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `router_settings` | `Optional[UpdateRouterConfig]` | No | Router settings to update. Merged with existing. |
| `model_list` | `Optional[List[ModelParams]]` | No | Model list. |
| `litellm_settings` | `Optional[dict]` | No | LiteLLM module settings. |
| `general_settings` | `Optional[ConfigGeneralSettings]` | No | General proxy settings. |
| `environment_variables` | `Optional[dict]` | No | Environment variables. |

**`UpdateRouterConfig` fields:**

| Field | Type | Description |
|-------|------|-------------|
| `routing_strategy` | `Optional[str]` | `simple-shuffle`, `least-busy`, `usage-based-routing-v2`, `latency-based-routing`, `cost-based-routing`. |
| `routing_strategy_args` | `Optional[dict]` | Strategy arguments (e.g. `ttl`, `lowest_latency_buffer`). |
| `routing_groups` | `Optional[List[RoutingGroup]]` | Named subsets of models sharing a strategy. |
| `num_retries` | `Optional[int]` | Number of retries for failed requests. |
| `timeout` | `Optional[float]` | Request timeout in seconds. |
| `allowed_fails` | `Optional[int]` | Failures before cooldown. |
| `cooldown_time` | `Optional[float]` | Cooldown duration (seconds). |
| `max_retries` | `Optional[int]` | Max retries. |
| `retry_after` | `Optional[float]` | Min seconds to wait before retrying. |
| `fallbacks` | `Optional[List[dict]]` | General fallback mappings. |
| `context_window_fallbacks` | `Optional[List[dict]]` | Context-window-error fallback mappings. |
| `model_group_retry_policy` | `Optional[dict]` | Per-model-group retry policy. |
| `model_group_alias` | `Optional[Dict[str, Union[str, Dict]]]` | Model group aliases. |

### Model-group aliases

Use `model_group_alias` when callers should reach one existing model group
under another request-body model id. The key is the alias and the target is a
registered LiteLLM `model_name`. The target is not the `litellm_params.model`
upstream identifier and neither id is the deployment UUID.

The alias map is replaced as a whole, not patched per entry. Preserve existing
aliases and use a proxy-admin key. Config-file-owned maps are read-only through
the Admin API. These aliases are global and separate from key/team-scoped
aliases. Nested aliases are not resolved: use the underlying registered model
as the target. A routing group without deployments cannot be used as an alias
target and alias-only names are not separate deployment groups in `/v1/models`.

`/model/info` includes an alias under its target's deployment ID. The discovery
controller treats those as repeated views of one deployment, not independently
deletable backends. `/v2/model/info?size=1000` returns the registered deployments
needed by the helper for collision checks.

```json
{
  "router_settings": {
    "model_group_alias": {
      "Qwen3.6-35B-A3B-FP8": "Qwen/Qwen3.6-35B-A3B-FP8"
    }
  }
}
```

In the Admin UI, the alias editor is the **Model Group Alias** tab on the
**Models + Endpoints** page. The panel is read-only when `model_group_alias`
is owned by `config.yaml`.

An alias carries no parameters of its own. It is a name-to-name pointer, so
both names reach one deployment with one parameter set. When a public name
needs different request parameters on the same upstream, create a separate
unmanaged entry instead (see "Creating a persistent duplicate"). Usage
attribution splits either way: spend logs key on the requested `model_group`,
so an alias and its target already record two usage buckets while sharing one
`model_id`.

Picking between the two is a single question: does the second name need
anything of its own.

| Second name needs | Use |
|---|---|
| Nothing, just another id for the same behavior | `model_group_alias` |
| Its own headers, body fields, timeouts, retries or limit | Unmanaged `/model/new` entry |

An alias is the default and the cheaper option. It leaves one deployment, one
parameter set and one set of weights to reason about. Reach for an unmanaged
entry only when the extra per-name behavior is the whole point, for example a
name that must disable thinking to preserve instruct behavior while the
thinking name stays on the same upstream.

Per-name parameters are what an alias cannot express, and that is the only
reason the unmanaged pattern exists. Both names may also point at completely
different weights. A public name is not a promise about which model serves it.
Existing team and key allowlists keep working across either mechanism, because
authorization resolves the alias and the shared deployment id, not the
upstream weights.

An alias may also share its name with a live deployment. The alias wins, and
the deployment keeps existing, so a name can be retired before its weights are
removed. See "Retiring a model name onto another deployment" below.

#### Changing where an existing alias points

`add` refuses to change an alias that already exists and points somewhere else,
because a retarget silently moves every caller of that name onto different
weights with no way to separate the requests that wanted the old target. Confirm
it with `--retarget`:

```bash
./scripts/models/model_aliases.sh add Qwen3.6-35B-A3B-FP8 Qwen/Qwen3.8-Flash-Next-FP8 \
  --retarget --dry-run
./scripts/models/model_aliases.sh add Qwen3.6-35B-A3B-FP8 Qwen/Qwen3.8-Flash-Next-FP8 \
  --retarget --apply
```

Do not remove and re-add to get around the refusal. `model_group_alias` is one
map, so a retarget is a single write and the name never stops resolving. A remove
followed by an add is two writes with a window where the name is absent, and for
a name that is only an alias that window returns `Invalid model name` to live
callers. `Qwen3.6-35B-A3B-FP8` carried about 18,000 calls a day when it was
retargeted, so it was done with `--retarget`.

#### A stale read makes a whole-map write drop another writer's entry

`model_group_alias` is replaced as a whole, never merged per key, so the base
map you compose from has to be current. `/router/settings` reads a
`LiteLLM_Config` row through a cache with a 60 second TTL
(`LITELLM_CONFIG_PARAM_CACHE_TTL_SECONDS`), and the write path invalidates that
cache, so a read is normally fresh. The failure mode is two writers close
together: the second one can compose from a base that predates the first
write, and then its write deletes the first alias.

This is a silent failure. The write succeeds, the read-back matches the payload
the second writer built, and the only visible symptom is an alias that never
existed. Measured on production: five sequential adds, one alias missing
afterwards, and the cleanup that followed dropped a fourth. Nothing in the API
response indicated a problem.

Cross-worker invalidation does exist. `invalidate_config_param` publishes on
`litellm_proxy.config_change` after every write, and `router_settings` is in
`_RESYNC_APPLIED_CONFIG_PARAM_NAMES`, so other workers do resync. That publish is
debounced by 1 second, jittered up to 5 seconds, and rate limited to one resync
per 10 seconds, so a read taken inside that window can still serve the previous
value.

`/router/settings` is also answered by whichever worker takes the request, so a
dry-run can be composed from a stale worker and show a payload that would delete
live aliases. That happened on production during a retarget: the dry-run showed
one alias where four were live. Two settles do not help, because both reads can
land on the same stale worker.

`model_aliases.sh` therefore takes a lock file for `add` and `remove`, requires
the cached map to read identically twice a settle interval apart, and
cross-checks it against a second view rebuilt from `/model/info` joined with
`/v2/model/info`, which come from the router rather than the config cache. It
refuses to write when the two views disagree. Use the script rather than
hand-rolling a `POST /config/update` that reads and rewrites the whole map. If you
must write by hand, confirm the DB row before and after:

```bash
kubectl -n adeo-litellm exec adeo-litellm-postgres-1 -- \
  psql -U postgres -d litellm -tAc \
  "SELECT param_value->'model_group_alias' FROM \"LiteLLM_Config\" WHERE param_name='router_settings';"
```

#### Retiring a model name onto another deployment

You do not delete the old deployment. Add the alias and the name starts
resolving to the target immediately, while the deployment stays registered and
healthy.

The router consults `model_group_alias` before it looks at deployment names
(`get_model_from_alias` runs before `get_all_deployments(model_name=...)` in
`_common_checks_available_deployment`), and `resolve_model_group_alias` is a
plain map lookup with no collision check. An alias therefore wins over a
deployment that shares its name, deterministically, on every worker.

This matters because it is the whole point of an alias: retire the name, keep
serving. Do not delete the deployment first. Deleting buys nothing and costs a
window where the name is unroutable, which is what a delete-then-add sequence
did once, measured at 60 failed requests in 14 seconds.

A controller-managed deployment is the case where deleting actively breaks
things, since the controller re-registers it on the next sync from the same
OICM uuid. Shadowing it with an alias avoids the fight entirely.

```bash
PROXY_BASE_URL="$PROXY_BASE_URL" LITELLM_API_KEY="$LITELLM_API_KEY" \
  ./scripts/models/model_aliases.sh add \
    deepseek-ai/DeepSeek-V4-Flash-0731 deepseek-ai/DeepSeek-V4.1-Flash --dry-run
```

The helper prints a note when the name is also a live deployment, then proceeds.
That note is expected for this use case, not a warning to act on. Verify the
switch with a real call before and after, since the deployment id is what
actually changes:

```bash
curl -sk -D /tmp/h -o /dev/null "$PROXY_BASE_URL/v1/chat/completions" \
  -H "Authorization: Bearer $LITELLM_API_KEY" -H 'Content-Type: application/json' \
  -d '{"model":"deepseek-ai/DeepSeek-V4-Flash-0731",
       "messages":[{"role":"user","content":"hi"}],"max_tokens":4}'
grep -i x-litellm-model-id /tmp/h
```

Measured for `deepseek-ai/DeepSeek-V4-Flash-0731` on 2026-12-09: before the
alias, `84255415-f273-40ae-9ff0-4e44dd51a7d2` on its own host. After, the first
call already returned `9ecf26b7-3d63-4740-8475-29a4dd98ae94` on the V4.1 host,
with no failures and no gap. The old deployment stayed registered with its
`oicm_uuid` intact, so the controller had nothing to reconcile.

Authorization scope is unchanged and still tight. Twelve teams and their keys
reference that name. A key whose `models` list contains only the retired name
keeps working through the alias, and is still refused when it asks for the
target name directly. Removing the alias restores the old deployment name
because the deployment was never touched.

When the weights really are gone, the deployment disappears on its own. A
controller-managed row is deleted when OICM stops listing the deployment, and
the alias keeps the name alive with no further action. An unmanaged row has to
be deleted by hand, and only then, because nothing else will.

#### Current production inventory (2026-12-09)

Every public name in production resolves through one of these paths. Read this
table before concluding that a name is misrouted. A name that disagrees with
the weights it serves is expected.

| Public name | Mechanism | Serves |
|---|---|---|
| `Qwen3.6-35B-A3B-FP8` | alias | `Qwen/Qwen3.8-Flash-Next-FP8` |
| `Qwen/Qwen3.6-35B-A3B-FP8` | alias, shadowing its own live deployment | `Qwen/Qwen3.8-Flash-Next-FP8` |
| `zai-org/GLM-5.3-Flash` | alias | `deepseek-ai/DeepSeek-V4.1-Flash` |
| `deepseek-ai/DeepSeek-V4-Flash-0731` | alias, shadowing its own live deployment | `deepseek-ai/DeepSeek-V4.1-Flash` |
| `Qwen/Qwen3-Next-80B-A3B-Instruct` | unmanaged entry | `hosted_vllm/Qwen/Qwen3.8-Flash-Next-FP8` |
| `adeo/auto` | unmanaged entry | router pipeline, not a model |
| `hamsa-stt` | unmanaged entry | `hamsa/hamsa-stt` |
| `deepseek-ai/DeepSeek-V4.1-Flash` | controller-managed | vLLM on the B300 host |

`deepseek-ai/DeepSeek-V4-Flash-0731` and `Qwen/Qwen3.6-35B-A3B-FP8` are each both
a registered deployment and an alias. That is deliberate: those names were
retired ahead of their weights being removed, so callers keep the name while the
traffic already goes elsewhere. The deployments behind them stay registered and
unblocked until OICM stops listing them. A name that appears in both places is
not a misconfiguration, and the alias is what wins.

`Qwen3.6-35B-A3B-FP8` was retargeted rather than replaced. It previously pointed
at `Qwen/Qwen3.6-35B-A3B-FP8`; a remove followed by an add would have left that
name unroutable in between, and it carried about 18,000 calls a day at the time,
so the change was written as one map replacement with `--retarget` instead.

`zai-org/GLM-5.3-Flash` was an unmanaged entry carrying `reasoning_effort: max`
plus `extra_body: {chat_template_kwargs: {thinking: true}}`. It became an alias
once `reasoning_effort: max` on the target was sufficient to drive thinking, at
which point the extra body field had nothing left to do. The conversion removed
the second parameter set deliberately, so that name now inherits the target's
parameters exactly. Any future need for per-name thinking control on that
upstream is a reason to create an unmanaged entry again, not a reason to resist
it.

`Qwen/Qwen3-Next-80B-A3B-Instruct` stays as an unmanaged entry because the name
promises instruct behavior while the deployment is a thinking-capable model, so
the entry's own parameters are what keep it instruct. It carries
`reasoning_effort: "none"` where the thinking names carry `max`. It is the
reference case for the pattern: the name and the weights disagree on purpose,
and the per-name parameter is the entire point.

Value objects may use `{"model": "Qwen/Qwen3.6-35B-A3B-FP8", "hidden": true}`
when the alias should be omitted from normal model listings.

The helper [model_aliases.sh](../../../scripts/models/model_aliases.sh) validates
the target, preserves existing entries, refuses ambiguous/conflicting edits,
and reads back the whole alias map after a write. Writes, and reads that
initially appear to be no-ops, are retried against the exact map before success
is reported. If a subsequent read reveals necessary work, the helper performs
that write rather than discarding it. It requires Bash, curl, and jq.
Add/remove are dry-run by default:

```bash
export PROXY_BASE_URL="https://litellm.ecouncil.ae"
export LITELLM_API_KEY="{{ master_key }}"
./scripts/models/model_aliases.sh list
./scripts/models/model_aliases.sh add Qwen3.6-35B-A3B-FP8 Qwen/Qwen3.6-35B-A3B-FP8
./scripts/models/model_aliases.sh add Qwen3.6-35B-A3B-FP8 Qwen/Qwen3.6-35B-A3B-FP8 --apply
./scripts/models/model_aliases.sh remove Qwen3.6-35B-A3B-FP8 --apply
```

The script has no effect on any key's `models` access allowlist. Do not run
alias and router settings writers concurrently: a read/merge/write by two
writers can overwrite the other writer's alias map. TLS verification stays on;
opt in to `GATEWAY_INSECURE_TLS=1` only for a self-signed endpoint that you
deliberately trust. `NO_PROXY`/`no_proxy` are honored for trusted private
gateways that must bypass a corporate proxy.

#### Pruning a retired model from access lists

Once a name is aliased, the name keeps working, but idle keys and teams still
carry it in their `models` allowlist. [prune_model_refs.sh](../../../scripts/models/prune_model_refs.sh)
removes a named model from organization, team, and key allowlists, but only from
objects that recorded no spend against it inside a window. This is the opposite
selection rule to `remove_dangling_model_refs.sh`, which targets models that are
gone from the registry entirely. A retired model is still registered, so that
script will not touch it.

```bash
export PROXY_BASE_URL="https://litellm.ecouncil.ae"
export LITELLM_API_KEY="{{ master_key }}"
./scripts/models/prune_model_refs.sh --model zai-org/GLM-5.3-Flash --since 14
./scripts/models/prune_model_refs.sh --model zai-org/GLM-5.3-Flash --since 14 --apply
```

Two behaviours matter more than the report. Activity is decided from
`LiteLLM_SpendLogs` filtered to the named `model_group`, so an object that used
other models but never the retired one is still pruned. And removing the last
entry would leave an empty allowlist, which LiteLLM reads as "all models", the
opposite of restricting. Such an object is rewritten to `["no-default-models"]`,
which blocks all model access, so the script refuses those unless
`--allow-empty` is passed and reports them by name.

Reading spend requires database access, so the script shells out to `kubectl exec
psql` against the postgres pod. Override with `SPEND_POD`, `SPEND_NAMESPACE`,
`SPEND_USER`, `SPEND_DB`, or supply the rows yourself with `--spend-json` or
`--spend-cmd`. The query uses `SELECT DISTINCT`, because a busy model produces
tens of megabytes of raw requests for a result whose distinct ids number in the
thousands.

Measured on production 2026-12-09, pruning four retired names over a 14 day
window: 41 objects planned, 40 written, and one key held back because its only
allowlist entry was the retired name. Every remaining reference belonged to an
object that had used one of the names, cross-checked against spend rows, and a
key limited to a retired name still routed through its alias afterwards.

**Example:**

```bash
curl -X POST 'http://localhost:4000/config/update' \
  -H 'Authorization: Bearer {{ master_key }}' \
  -H 'Content-Type: application/json' \
  -d '{
    "router_settings": {
      "num_retries": 5,
      "timeout": 30,
      "allowed_fails": 3,
      "cooldown_time": 60,
      "routing_strategy": "latency-based-routing"
    }
  }'
```

### Router Settings Field Reference

Full list of fields exposed by `GET /router/settings`, defined in `ROUTER_SETTINGS_FIELDS`:

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `routing_strategy` | String | `simple-shuffle` | Load-balancing strategy |
| `routing_strategy_args` | Dictionary | `{}` | Strategy arguments |
| `routing_groups` | List | `[]` | Named model subsets with their own strategy |
| `num_retries` | Integer | `0` | Retries for failed requests |
| `timeout` | Float | `null` | Request timeout (seconds) |
| `stream_timeout` | Float | `null` | Streaming request timeout |
| `max_fallbacks` | Integer | `5` | Max fallbacks before exiting |
| `fallbacks` | List | `[]` | General fallback mappings |
| `context_window_fallbacks` | List | `[]` | Context-window-error fallbacks |
| `content_policy_fallbacks` | List | `[]` | Content-policy-error fallbacks |
| `allowed_fails` | Integer | `null` | Failures before cooldown |
| `cooldown_time` | Float | `null` | Cooldown duration |
| `retry_after` | Integer | `0` | Min wait before retry |
| `retry_policy` | Dictionary | `null` | Custom retry policy per exception type |
| `model_group_alias` | Dictionary | `{}` | Model group aliases |
| `enable_pre_call_checks` | Boolean | `false` | Pre-call checks before routing |
| `default_litellm_params` | Dictionary | `null` | Default params for router |
| `set_verbose` | Boolean | `false` | Verbose router logging |
| `default_max_parallel_requests` | Integer | `null` | Default max parallel requests |
| `enable_tag_filtering` | Boolean | `false` | Tag-based routing |
| `tag_filtering_match_any` | Boolean | `true` | Match any vs all tags |
| `disable_cooldowns` | Boolean | `null` | Disable cooldown mechanism |

### Available Routing Strategies

| Strategy | Description |
|----------|-------------|
| `simple-shuffle` | Random deployment selection. Simple and fast. |
| `least-busy` | Routes to the deployment with the fewest ongoing requests. |
| `usage-based-routing-v2` | Routes to the deployment with the lowest TPM usage. |
| `latency-based-routing` | Routes to the deployment with the lowest latency over a sliding window. |
| `cost-based-routing` | Routes to the deployment with the lowest cost per token. |

---

## 8. User Management

**Source:** `litellm/proxy/management_endpoints/internal_user_endpoints.py`

### Endpoint Summary

| Method | Path | Purpose |
|--------|------|---------|
| POST | `/user/new` | Create an internal user |
| GET | `/user/info` | Get user detail (keys + team memberships) |
| GET | `/v2/user/info` | Lightweight user info |
| GET | `/user/list` | Paginated, filterable user list |
| POST | `/user/update` | Update a user |
| POST | `/user/bulk_update` | Update multiple users |
| POST | `/user/delete` | Delete users + associated keys |
| GET | `/user/available_roles` | List available roles |
| GET | `/user/filter/ui` | Proxy-admin-only paginated search |
| GET | `/user/daily/activity` | Daily spend per user |
| GET | `/user/daily/activity/aggregated` | Aggregated daily spend |

### POST `/user/new` ; Create an Internal User

**Auth:** `PROXY_ADMIN` or `ORG_ADMIN`.

**Request body:** `NewUserRequest`

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `user_id` | `string` | No | Auto-generated if omitted. |
| `user_alias` | `string` | No | Descriptive name. |
| `user_email` | `string` | No | Must be unique. |
| `user_role` | `string` | No | `proxy_admin`, `proxy_admin_viewer`, `internal_user`, `internal_user_viewer`. Only proxy admins can create admin roles. |
| `teams` | `list[string] | list[object]` | No | Team IDs or `NewUserRequestTeam` objects. |
| `organizations` | `list[string]` | No | Organization IDs. |
| `max_budget` | `float` | No | Max budget (USD). |
| `soft_budget` | `float` | No | Soft budget; alerts fire but requests are not blocked. |
| `budget_duration` | `string` | No | Reset period (`"30s"`, `"30m"`, `"30h"`, `"30d"`, `"1mo"`). |
| `budget_limits` | `list[object]` | No | Concurrent budget windows. |
| `tpm_limit` | `int` | No | TPM limit. |
| `rpm_limit` | `int` | No | RPM limit. |
| `models` | `list[string]` | No | Allowed models. |
| `auto_create_key` | `bool` | No | Whether to auto-generate a key. Default `true`. |
| `metadata` | `dict` | No | Arbitrary metadata. |

**Example:**

```bash
curl -X POST 'http://localhost:4000/user/new' \
  -H 'Authorization: Bearer {{ master_key }}' \
  -H 'Content-Type: application/json' \
  -d '{
    "user_alias": "Jane Developer",
    "user_email": "jane@acme.com",
    "user_role": "internal_user",
    "teams": ["team-123"],
    "max_budget": 200.0,
    "budget_duration": "30d"
  }'
```

#### Strategy: How to Create a New User

Use `POST /user/new` to provision a person who needs to log into the Admin UI
and/or mint their own API keys. Follow this checklist so the user gets the
right access, the right guardrails, and a usable credential on the first call.

**1. Decide the role.** `user_role` controls what the user can see and do.

| Value | Can do | Use for |
|-------|--------|---------|
| `internal_user` | login, create/view/delete own keys, view own spend | Default for a normal developer |
| `internal_user_viewer` | login, view own keys, view own spend | Read-only humans |
| `proxy_admin_viewer` | login, view all keys + spend | Auditors, ops dashboards |
| `proxy_admin` | all permissions | Service/admin accounts (rare) |

Only a `PROXY_ADMIN` can create a `proxy_admin` or `proxy_admin_viewer`. For an
ordinary person pick `internal_user`.

**2. Set login credentials.** `NewUserRequest` does **not** accept a `password`
field, so a user created via `/user/new` starts passwordless and cannot log in
until one is set. Set the password with `POST /user/update` right after
creation (see the working example below). A user `password` authenticates that
specific account; `UI_USERNAME`/`UI_PASSWORD` govern only the top-level login.
The proxy hashes it server side. Alternatively provide `sso_user_id` so the user
authenticates via SSO instead of a password.

**3. Choose `auto_create_key`.**

- `true` (default): the response also returns a fresh `sk-...` key, so the user
  has a working credential immediately.
- `false`: only the user row is created. Use this if the user must not hold a
  key yet, or if key creation happens separately.

**4. Scope model access.** `models: []` (the default) means "all models".
To restrict, list explicit model names. To allow the user to call **no** models
outright (only inherit access from a team), set `models: ["no-default-models"]`.

**5. Put them in a team/org.** Pass `teams` (list of IDs, or
`[{"team_id": "...", "user_role": "admin"|"user", "max_budget_in_team": n}]`) and
`organizations` so the user inherits the team's model list, budgets, and
priority. Team metadata priority overrides key-level priority.

**6. Apply budget & rate limits.** `max_budget` + `budget_duration` cap spend
(e.g. `200` USD per `30d`); `soft_budget` alerts before the hard cap; `tpm_limit`
/ `rpm_limit` cap throughput. Set what is needed on day one.

**7. Capture the response.** Save `user_id` and the returned `key`. `user_id` is
the stable identifier for all subsequent `/user/update` and spend lookups.

**Working example (ADEO gateway):**

Create the user (role `internal_user`, auto-created key):

```bash
curl -sk -X POST "$PROXY_BASE_URL/user/new" \
  -H "Authorization: Bearer $LITELLM_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "user_email": "new-developer@example.com",
    "user_alias": "Example Developer",
    "user_role": "internal_user",
    "auto_create_key": true
  }'
```

Then set a password so the account can actually log in to the Admin UI:

```bash
curl -sk -X POST "$PROXY_BASE_URL/user/update" \
  -H "Authorization: Bearer $LITELLM_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "user_id": "<user_id_from_response>",
    "password": "REPLACE_WITH_A_STRONG_PASSWORD"
  }'
```

The `/user/new` response always supplies a `user_id`. When `auto_create_key` is false, its `key` is empty and no LLM/API token is returned. Otherwise the response includes an auto-created key. Save the immutable `user_id` for later password, membership, and ownership updates, not the display email or key alias.

`/user/new` rejects a client-supplied `password` with 422. Set it afterward through `POST /user/update` with only the selected `user_id` and the protected password value. `_hash_password_in_dict` validates policy and breached-password screening before hashing, and handoff through an administrator sets `password_reset_required=true`, `last_breach_check_at=NULL` automatically. `GET /user/info?user_id=<id>` in this verified version includes the filtered `user_info.password_reset_required` flag and team memberships while removing password and returned UI-session keys. In contrast `/v2/user/info` uses a whitelist excluding both password hash and reset flag. Do not trust `/v2/login`'s wrapper alone as the direct public management Bearer credential; validate the password-session inner key route

**Choose forced-reset semantics for the intended human or connector path, not one global flag rule:**

- **Interactive user provisioned by an administrator:** leave `password_reset_required=true` at handoff. Browser dashboard login issues a wrapper HS256 session JWT. The frontend decodes its inner `key`, a DB-backed `sk-` password-session credential, for API calls. This restricted session permits `/management/v1/users/me`, `/user/password/change`, and `/session/logout`, but denies other ordinary routes until the password changes. Do not send the wrapper itself as generic Entra/Bearer authentication; doing so is an auth-family mismatch, not evidence the browser cannot reset the password. In deployed frontend `AuthContext`, claim `key` becomes its `accessToken`
- **Persistent MCP source connector password:** connector login at `/sso/cli/password` deliberately refuses the same forced-reset state. Use the narrowly targeted source-agent handoff procedure to set `password_reset_required=false`, `last_breach_check_at=NULL` only after proving the intended connector identity. This is the bounded connector exception, not something to blanket clear on new interactive users

The timestamp nulling schedules a fresh breach screen on next credential use if the connector exception runs; it does not improve a person's password or turn a shared temporary password into a private initial credential. For ordinary interactive users, do not proactively clear the reset-required flag: their `POST /user/password/change` flow successfully clears it only when current and valid replacement passwords are supplied. They must log in again afterward with that new password. Choosing a private per-user invitation link avoids shared administrator-known passwords altogether

Secure local temporary password input and handoff belong outside documentation, command lines, issues, chat, or terminal logs for sharing. Strong password class, minimum length, and breach-service requirements continue at every self-service change. Any admin password update revokes a user's previous UI sessions, so a bulk repeated script must detect and resume existing accounts without resetting them

**Interactive-user validation:** with the inner password-session credential, establish a valid `/v2/login`, verify the wrapper's reset flag, accept restricted `/management/v1/users/me`, reject non-permitted key information, and verify wrong current passwords cannot complete `/user/password/change`. Revoke the test session. Completing a password change or setting reset false is not necessary to prove initial forced-reset provisioning

**Connector validation:** confirm the intended connector-specific reset-state exception and successful `POST /sso/cli/password`. Its returned virtual key permits only `/mcp-sources` and `/mcp-source-link-sources/*`; `/key/info` refusal is expected least privilege, not another account failure. Replace or revoke generated API keys only as authorized, never accidentally expose them through `/user/new` account registration, key regeneration, or transfer

### POST `/user/update` ; Update a User

Same fields as `/user/new` plus `user_id` (required).

### POST `/user/delete` ; Delete Users

**Request body:**

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `user_ids` | `List[str]` | Yes | User IDs to delete. |

Cascades: deletes associated API keys and team memberships.

### GET `/user/info` ; Get User Detail

**Query params:**

| Param | Type | Required | Description |
|-------|------|----------|-------------|
| `user_id` | `str` | No | User ID. Defaults to caller's own. |

Returns user row, all API keys, and team memberships.

### GET `/user/list` ; List Users

**Query params:**

| Param | Type | Default | Description |
|-------|------|---------|-------------|
| `page` | `int` | `1` | Page number. |
| `size` | `int` | `10` | Items per page. |
| `user_role` | `Optional[str]` | ; | Filter by role. |
| `team_id` | `Optional[str]` | ; | Filter by team. |
| `organization_id` | `Optional[str]` | ; | Filter by org. |
| `sort_by` | `Optional[str]` | ; | Sort field. |
| `sort_order` | `Optional[str]` | `asc` | Sort direction. |

---

## 9. Budget Management

**Source:** `litellm/proxy/management_endpoints/budget_management_endpoints.py`

### Endpoint Summary

| Method | Path | Purpose |
|--------|------|---------|
| POST | `/budget/new` | Create a budget |
| POST | `/budget/update` | Update a budget |
| POST | `/budget/info` | Query budgets by ID list |
| POST | `/budget/delete` | Delete a budget (proxy_admin only) |
| GET | `/budget/list` | List all budgets (admin view only) |
| GET | `/budget/settings` | Get configurable budget params |

### POST `/budget/new` ; Create a Budget

**Auth:** `PROXY_ADMIN`.

**Request body:** `BudgetNewRequest`

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `max_budget` | `Optional[float]` | No | Hard USD spend cap. |
| `soft_budget` | `Optional[float]` | No | Alert-only threshold. |
| `tpm_limit` | `Optional[int]` | No | TPM limit. |
| `rpm_limit` | `Optional[int]` | No | RPM limit. |
| `model_max_budget` | `Optional[dict]` | No | Per-model max budget. |
| `budget_duration` | `Optional[str]` | No | Reset window (`"1d"`, `"30d"`). |
| `budget_limits` | `Optional[List[BudgetLimitEntry]]` | No | Multiple concurrent budget windows. |

**Example:**

```bash
curl -X POST 'http://localhost:4000/budget/new' \
  -H 'Authorization: Bearer {{ master_key }}' \
  -H 'Content-Type: application/json' \
  -d '{
    "max_budget": 5000.0,
    "tpm_limit": 1000000,
    "rpm_limit": 10000,
    "budget_duration": "30d"
  }'
```

### POST `/budget/update` ; Update a Budget

Same fields as `/budget/new` plus `budget_id` (required).

### POST `/budget/info` ; Query Budgets

**Request body:**

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `budgets` | `List[str]` | Yes | Budget IDs to query. |

### POST `/budget/delete` ; Delete a Budget

**Auth:** `PROXY_ADMIN` only.

**Request body:**

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `id` | `str` | Yes | Budget ID to delete. |

### GET `/budget/list` ; List All Budgets

**Auth:** Admin view only (`proxy_admin` or `proxy_admin_viewer`).

### GET `/budget/settings` ; Get Configurable Params

Returns the list of fields that can be set on a budget, for UI rendering.

---

## 10. Spend and Cost Tracking

**Source:** `litellm/proxy/proxy_server.py` and spend tracking modules.

### Endpoint Summary

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/spend/logs` | Legacy spend logs (deprecated, use v2) |
| GET | `/spend/logs/v2` | Paginated spend logs with rich filtering |
| GET | `/spend/logs/ui/{request_id}` | Get a specific log entry |
| GET | `/spend/logs/session/ui` | Get logs by session ID |
| POST | `/spend/calculate` | Calculate cost before/after a call |
| GET | `/spend/keys` | Spend by API key |
| GET | `/spend/users` | Spend by user |
| GET | `/spend/tags` | Spend by tag |
| GET | `/global/spend` | Total spend across proxy |
| GET | `/global/spend/logs` | Daily spend (30d, uses DB views) |
| GET | `/global/spend/keys` | Top-N spend by API key |
| GET | `/global/spend/teams` | Top-N spend by team |
| GET | `/global/spend/models` | Top-N spend by model |
| GET | `/global/spend/provider` | Top-N spend by provider |
| GET | `/global/spend/report` | Detailed daily report grouped by team/customer/api_key |
| GET | `/global/spend/tags` | Spend by tag (global) |
| GET | `/global/spend/all_tag_names` | List all tag names |
| POST | `/global/spend/end_users` | Spend by end user |
| POST | `/global/spend/reset` | Reset all spend counters |
| POST | `/global/spend/refresh` | Refresh materialized spend views |
| GET | `/global/activity` | Global activity metrics |
| GET | `/global/activity/model` | Activity per model |
| GET | `/global/activity/exceptions` | Exception counts |
| GET | `/global/activity/exceptions/deployment` | Exceptions per deployment |
| GET | `/global/all_end_users` | List all end users |
| GET | `/provider/budgets` | Provider budget routing status |

### GET `/spend/logs/v2` ; Paginated Spend Logs

**Query params:**

| Param | Type | Default | Description |
|-------|------|---------|-------------|
| `api_key` | `Optional[str]` | ; | Filter by API key. |
| `user_id` | `Optional[str]` | ; | Filter by user. |
| `model` | `Optional[str]` | ; | Filter by model. |
| `start_date` | `Optional[str]` | ; | ISO date string. |
| `end_date` | `Optional[str]` | ; | ISO date string. |
| `page` | `int` | `1` | Page number. |
| `size` | `int` | `10` | Items per page. |
| `request_id` | `Optional[str]` | ; | Filter by request ID. |
| `team_id` | `Optional[str]` | ; | Filter by team. |
| `session_id` | `Optional[str]` | ; | Filter by session. |
| `customer_id` | `Optional[str]` | ; | Filter by customer. |
| `tags` | `Optional[str]` | ; | Filter by tags (JSON array). |

**Example:**

```bash
curl -X GET 'http://localhost:4000/spend/logs/v2?start_date=2026-07-01&end_date=2026-07-10&page=1&size=20' \
  -H 'Authorization: Bearer {{ master_key }}'
```

### POST `/spend/calculate` ; Calculate Spend

**Request body:**

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `model` | `str` | Yes | Model name. |
| `messages` or `prompt` | ; | Yes | Messages or prompt text. |
| `completion_response` | `Optional[dict]` | No | For post-call calculation. |

### GET `/global/spend` ; Total Spend

**Query params:**

| Param | Type | Default | Description |
|-------|------|---------|-------------|
| `start_date` | `Optional[str]` | ; | ISO date string. |
| `end_date` | `Optional[str]` | ; | ISO date string. |

**Example:**

```bash
curl -X GET 'http://localhost:4000/global/spend?start_date=2026-07-01&end_date=2026-07-10' \
  -H 'Authorization: Bearer {{ master_key }}'
```

### GET `/global/spend/models` ; Spend by Model

**Query params:**

| Param | Type | Default | Description |
|-------|------|---------|-------------|
| `start_date` | `Optional[str]` | ; | ISO date string. |
| `end_date` | `Optional[str]` | ; | ISO date string. |
| `limit` | `int` | `10` | Top N models. |

---

## 11. Cost Tracking Configuration

**Source:** `litellm/proxy/proxy_server.py`

### Endpoint Summary

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/config/cost_discount_config` | Get provider discount configuration |
| PATCH | `/config/cost_discount_config` | Update provider discount configuration |
| GET | `/config/cost_margin_config` | Get provider margin configuration |
| PATCH | `/config/cost_margin_config` | Update provider margin configuration |
| POST | `/cost/estimate` | Cost estimation with margins/discounts applied |

### POST `/cost/estimate` ; Estimate Cost

**Request body:**

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `model` | `str` | Yes | Model name. |
| `messages` or `prompt` | ; | Yes | Messages or prompt. |

Returns estimated cost with any configured discounts and margins applied.

---

## 12. Hierarchical Router Settings

Router settings are applied hierarchically at request time, resolved in priority order: **Key > Team > Global**.

### Global Router Settings

Come from the config file / DB `router_settings` row. Applied to the `Router` instance at config-load time via `llm_router.update_settings(...)`. Updated at runtime via `POST /config/update`.

### Per-Key Router Settings

Stored on the key object. Set via `router_settings` field on `/key/generate` and `/key/update`.

**Example:**

```bash
curl -X POST 'http://localhost:4000/key/generate' \
  -H 'Authorization: Bearer {{ master_key }}' \
  -H 'Content-Type: application/json' \
  -d '{
    "router_settings": {
      "model_group_retry_policy": {"max_retries": 5}
    }
  }'
```

### Per-Team Router Settings

Stored on the team object. Set via `router_settings` field on `/team/new` and `/team/update`.

### Resolution at Request Time

`ProxyConfig._get_hierarchical_router_settings()` looks up `router_settings` in priority order: Key > Team > Global. Per-key and per-team settings are not persisted to the `litellm_config` table; they live on the key/team rows in the database.

### `Router.update_settings()` Allowed Settings

When settings are applied to the router instance, only these keys are accepted (others are silently ignored):

`routing_strategy_args`, `routing_strategy`, `routing_groups`, `allowed_fails`, `cooldown_time`, `num_retries`, `timeout`, `max_retries`, `retry_after`, `fallbacks`, `context_window_fallbacks`, `model_group_retry_policy`, `model_group_alias`, `enable_weighted_failover`

Integer-cast settings: `timeout`, `num_retries`, `retry_after`, `allowed_fails`, `cooldown_time`.

When `routing_strategy` changes, `routing_strategy_init(...)` is re-run and routing groups are rebuilt.
