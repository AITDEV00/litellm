# Spend-Logs UI Session Enrichment — Window-Bound Fix — Logic Map

> The `/spend/logs/ui` "Request Logs" page appeared to load forever (~14s for
> the last hour) after session-identity shipped. This is the fix that was
> already called out but never implemented in
> [analytics-reads-prisma-engine-oom-LOGIC-MAP.md](analytics-reads-prisma-engine-oom-LOGIC-MAP.md)
> §3.4 ("`_view_spend_logs` session enrichment — GROUP BY over raw SpendLogs
> **on every logs page load**"). Applied 2026-10-13, commit `d0b68e2465`.

---

## 0. One-paragraph answer

`ui_view_spend_logs` enriches each page row with per-session aggregates via
`_build_ui_spend_logs_response`. That enrichment query had **no `startTime`
filter** — it aggregated every `session_id` on the page across **all** of
`LiteLLM_SpendLogs`. With daily partitioning, Postgres had to probe every
partition per session (plus a `LEFT JOIN LATERAL` per session for distinct
models). Before session-identity, most rows had `session_id = NULL`, so the
enrichment was trivial or skipped. Once session-identity stamped **every** row
with a `session_id` (1.38M rows in 7 days on prod), a 50-row page probed all
**77** partitions per session and took ~14s. The fix threads the listing's own
date window into the enrichment query so partition pruning drops the partitions
outside it. Prod last-hour page: **14s -> 0.40s (35x)**.

---

## 1. Why it surfaced only after session-identity

The enrichment query is **stock upstream v1.102.0** — unchanged. It was always
unbounded, but it was never expensive in practice because:

- Without session-identity, almost no rows carried a `session_id`, so
  `session_ids` collected in `_build_ui_spend_logs_response` was small or empty
  and the `GROUP BY (session_id, api_key)` had little to aggregate.
- The affinity feature (`DeploymentAffinityCheck`) already pinned explicit
  client session ids, but those were a minority of traffic.

Session-identity flipped the denominator: 100% of the last 7 days' rows
(1,381,828) now carry a `session_id`, and those sessions are long-lived (TTL
86400s), so each one spans many daily partitions. The previously-harmless query
became a per-page full-table fan-out.

This is the same class of hazard the sibling `END_USER_FACET_SCAN_CAP` bound
(commit `229a288d39`) addressed for the `global_view_all_end_users` DISTINCT —
an unbounded analytics read over the raw table — but the enrichment query was
left out of that fix.

---

## 2. The exact fault

`_build_ui_spend_logs_response`
(`litellm/proxy/spend_tracking/spend_management_endpoints.py`) runs, for the
page's session ids:

```sql
SELECT s.*, COALESCE(m.session_models, ...) AS session_models
FROM (
    SELECT session_id, api_key, COUNT(*) AS session_total_count, ... 
    FROM "LiteLLM_SpendLogs"
    WHERE session_id = ANY($1::text[])
      AND api_key = ANY($2::text[])
    -- NO startTime bound: probes every partition
    GROUP BY session_id, api_key
) s
LEFT JOIN LATERAL (
    SELECT ARRAY_AGG(d.model ORDER BY d.model) AS session_models
    FROM (
        SELECT DISTINCT LEFT(model, $3::int) AS model
        FROM "LiteLLM_SpendLogs"
        WHERE session_id = s.session_id AND api_key = s.api_key
          AND model IS NOT NULL AND model <> ''
        -- NO startTime bound here either
        ORDER BY 1 LIMIT $4::int
    ) d
) m ON TRUE
```

Measured on prod (2026-10-13):

| Signal | Value |
|---|---|
| `/spend/logs/ui` last 1h, page_size=50 | **13.997s** |
| `/spend/logs/ui` last 1h, page_size=1 | 0.130s |
| `/spend/logs/v2/` same window (no enrichment) | 0.405s |
| Rows with `session_id`, last 7d | 1,381,828 (100%) |
| Partitions on `LiteLLM_SpendLogs` | 77 |
| Partitions scanned per session (no window) | all 77 |

The `page_size=1` vs `page_size=50` contrast proves the cost is **per enriched
row** (the aggregate + LATERAL per session), not the page COUNT and not query
planning.

---

## 3. The fix

Commit `d0b68e2465`. Pass the listing's date window
(`start_time_utc` / `end_time_utc`) into `_build_ui_spend_logs_response` and add
matching `startTime` bounds to **both** the aggregate and the LATERAL subquery
(`window_condition`). The window is optional: the request-id-lookup path has no
date window and keeps the prior unbounded behavior. Both the flat listing and
the session-grouped path (`_ui_session_grouped_spend_logs`) forward the window.

Result: partition pruning drops every partition outside the window. On dev (30
partitions) the per-session scan went **30 -> 2** partitions; on prod (77
partitions) the effect is larger.

The frontend only needs to know whether a session is expandable (multi-call),
so bounding the aggregate to the visible window is semantically correct for the
UI — the "total" for the page is unchanged (`total` comes from a separate,
already-bounded count query).

---

## 4. Verification

- **SQL**: `EXPLAIN` of the enrichment aggregate — no window scans all
  partitions; with the window bound it scans only the window's partitions
  (dev: 30 -> 2).
- **Endpoint (prod, after rollout)**:

| Window | Before | After |
|---|---|---|
| last 1 hour, page_size=50 | 14.0s | 0.40s |
| last 6 hours | — | 0.46s |
| last 24 hours | — | 0.53s |
| session-grouped view | — | 0.25s |

- Enrichment still populates correctly (`session_total_count` present); no
  `Error in ui_view_spend_logs` or prisma errors in prod logs after rollout.

---

## 5. Follow-ups

- **Upstream candidate.** Any upstream deployment with `use_spend_logs_partitioning`
  AND a meaningful fraction of rows carrying `session_id` hits the same wall.
  The window-bound is a safe, behavior-preserving improvement worth sending
  upstream.
- **Same hazard, still open** (from the OOM map §3): the GROUPING SETS
  aggregate (§3.1) and the lazily-created heavy-query engine (§3.5) are
  separate unbounded-read drivers not addressed by this fix. See
  [analytics-reads-prisma-engine-oom-LOGIC-MAP.md](analytics-reads-prisma-engine-oom-LOGIC-MAP.md)
  §5 for those.

---

## 6. Merge-drop recurrence (2026-12-08) and the JIT amplifier

The fix above was **lost in the v1.108.5 merge** (`b46288fadaa`, "chore: merge
upstream v1.108.5", 2026-11-11). Facts worth keeping:

- **How it was lost.** The pre-merge fork commit had `window_condition` (3
  occurrences); upstream `2a61f2114d4` did not, because the query is stock
  upstream. The merge resolution took upstream's unbounded function body, so the
  fork-local bound vanished with no conflict and no failing test. It shipped
  absent on `jya0-v1.107.0`, `v1.108.0` and `v1.108.5`, and was re-applied as
  `6f340215944`.
- **Why nothing caught it.** The original fix `d0b68e24657` shipped with **zero
  tests** and was never added to `tests/unit/proxy/test_oicm_drop_detection.py`.
  Its two regression tests now live in
  `tests/unit/proxy/spend_tracking/test_spend_management_endpoints.py`
  (`test_session_enrichment_is_bounded_to_the_listing_window`,
  `test_session_enrichment_without_a_window_omits_the_time_predicate`).

### The second layer: a wide plan is JIT-compiled

Even unfixed, the query is cheap on paper. What made it a 500 was Postgres JIT.
Unbounded, the plan's total cost is **4.5M**, far above `jit_above_cost`
(100k) and `jit_inline/optimize_above_cost` (500k), so the server compiled
**889 functions** on every page load:

```
JIT: Timing: Optimization 25453ms, Emission 24531ms, Total 50122ms
Execution Time: 50152ms
```

That is ~50s of compilation for **11ms** of actual row work, and it trips the
30s `SPEND_LOG_READ_STATEMENT_TIMEOUT_SECONDS` budget, so the endpoint returns
500 instead of a slow page. `jit = off` was set on both CNPG clusters
(`deploy/{dev,prod}/litellm-postgres*-cluster.yaml`) as defense in depth; it is
not the primary fix.

### Measured window behavior (prod, JIT on, 50 real sessions)

| Window | Execution time |
|---|---|
| 1 day | 0.67 ms |
| 8 days | 236 ms |
| 38 days | 8,798 ms |
| 90 days | 20,737 ms |

### Limitations of the window fix (by design, not defects)

1. **The window is the only bound.** Accuracy is scoped to what the user asked
   for. A session that lives across the window edge reports partial totals:
   session `343f0701839e1f1f2920303aaad30d6b` has 8,091 calls over 38 days but
   reports **79** under a one-day window. That is the correct answer for "what
   did this session do today", and it is why the window must never be silently
   dropped to make a query faster.
2. **Wide custom ranges still cross the JIT cost ceiling.** At ~38 days and
   beyond, the windowed plan is expensive enough to be JIT-compiled again
   (8.8s at 38 days, 20.7s at 90 days with `jit = on`). The cost scales with
   partitions in range, so this is a constant per-window cost, not a
   per-page-size one. Mitigated by `jit = off`; a durable fix would bound the
   enrichment's own scan (e.g. cap per-session lookback) rather than relying on
   the user's window.
3. **Two code paths cannot supply a window.** The `request_id` lookup sets both
   bounds to `None` on purpose (an id resolves across all time, LIT-3981), so
   that path enriches unbounded and measured 2.6s against today's data. It is
   small because it returns a single row's sessions; it grows with session age,
   not with call volume.
4. **The bound is `startTime` only.** Rows with a null or skewed `startTime`
   fall outside every window and drop out of the totals.
