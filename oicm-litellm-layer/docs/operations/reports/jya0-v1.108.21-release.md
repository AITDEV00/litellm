# jya0-v1.108.21 prod release record (2026-12-01)

Gateway release from branch `jya0-v1.108.21` (required base commit `a88b2ed3e1f`, voice SDK-seam action guard). Released to dev first, then prod, per the standard two-stage flow

## Source and channels

Both channels carry byte-identical image `55470f0b4e32`, manifest digest `sha256:90bda0542d6fd61e26e6af6091549afc48c2a0560adb72413c08cf4933bbc6f0`. The prod tag was pushed as a retag of the dev-validated image (no rebuild), the documented equivalent path. All commits after `a88b2ed3e1f` touch only `oicm-litellm-layer/`, outside the image build context, so the runtime bytes equal the validated source

## Applied resources

The scoped prod apply (`make litellm-src-deploy-prod`, now `prod-gateway-scoped` + ServiceMonitor) applied the rendered overlay minus the excluded RustFS bootstrap Jobs, then restarted the gateway. The standalone tunnel ingress (`deploy/prod/mcp-tunnel-ingress.yaml`) was applied per its inventory command; this added the `proxy-body-size: "0"` annotation that live prod was missing. Nonapplication rules live in `scripts/release_apply_inventory.py`: bootstrap Jobs excluded (approval path only), service-account template never applied, credential secrets rendered but data-preserved

## Dev validation before promotion

Four gates (`ruff_strict`, `test_quality`, `type_discipline`, `type_check` vs base `jya0-v1.108.21`) passed. Focused suites: Prisma/PgBouncer/spend 449 pass + 1 pre-existing upstream drift failure (`test_prisma_query_span`, identical at base), voice 171, model-performance/in-flight 173, MCP 195, deploy 83. `make smoke` 59 passed / 1 deselected (mutating tier). Provider-backed voice lifecycle on dev passed after a transient 30s omnivoice cooldown from an earlier vendor 404 cleared: create 200, read 200, delete 200/204, list-absence. drama3 unsupported-action 400 names the provider and supported actions

## Prod validation (read-only, after rollout)

Both pods (`RS 6c58666cdf`) run the pinned digest, 2/2 Ready, 0 restarts. Per pod: one pgbouncer (transaction mode), four Prisma query engines, no orphans, `LITELLM_PGBOUNCER_ENABLED=true`. Admin console via runtime worker credentials: `default_pool_size=20`, `max_db_connections=20`, `max_client_conn=1000`, `pool_mode=transaction`; `SHOW POOLS` on both pods `cl_waiting=0`, `maxwait=0`. Health 200 through the public host; real inference on `deepseek-ai/DeepSeek-V4.1-Flash` 200 in 0.26s; 1040 spend rows in the preceding 10 minutes of real traffic. Voice register/list/read/delete on omnivoice passed with real provider round-trips; drama3 400 correct; `/mcp/tunnels` 200. Controller reconciliation window: zero delete/drop/remove lines in 15 minutes; heartbeats 200 every 10s. First-generation log scan: zero migration, pool-timeout, or UnmappedProvider errors; the 403 team-access ERROR lines are upstream traffic noise, the X-Forwarded-For advisory is pre-existing on v1.108.5

## Rollback

Fresh v1.108.5 rollback package at `deploy/rollback/prod-live-20261201/` (34 objects, gateway pinned at the pre-release digest `92fe45b8dee7...`, per-file server dry-run, credential preservation proof, no deletes). Schema is compatible by inspection: both ledgers sit at `20261126120000_add_rollup_array_sum_aggregate`, no new migrations in this release, so reapplying the older image needs no schema undo

## Known limitations

Mixed-provider voice routing may reject a chosen incompatible sibling at the SDK seam even when another deployment could serve the action, which is the guard working as designed. The 30s voice-management cooldown can surface a transient 500 after an upstream provider error; it clears on retry and is not a release regression. Reapplying an older gateway image does not undo database/schema changes; here none were made. The `test_prisma_query_span` failure is pre-existing upstream drift at base, not introduced by this release
