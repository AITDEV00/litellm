# Smell audit: prisma shutdown / pgbouncer db slice (2026-11-29, re-passed 2026-11-30)

> **Historical audit (2026-12-29 note).** This audit reflects the 2026-11-30 tree. L2 item 2 is stale: `proxy_cli.py` now starts `start_query_engine_reaper()` on the Granian path since `2cfe99e87bf`, before the single-worker and isolated-worker branches. The worker recycle the audit references was removed in Wave 4 (`0e1003fb36f`), and multi-worker Granian runs isolated `SO_REUSEPORT` processes since the 2026-12-29 rollout. The rest of the audit is preserved as written

Second pass note (2026-11-30, after the prod option 1 + option 2 rollouts, HEAD
`44e499d9fff`): the only non-docs delta since the first pass is one prod
`44e499d9fff`): the only non-docs delta since the first pass is one prod
overlay env (`LITELLM_PGBOUNCER_ENABLED=true`) plus the image digest pin, so
`litellm/` is byte-identical to the first pass and L1 findings are unchanged
by construction. The rerun confirmed the identical rule profile (pyflakes 1,
vulture 13, ruff 94) with two exceptions the first pass's ruff filter happened
not to surface, both in upstream code predating this branch:

- `B905` `zip()` without `strict=` at db_spend_update_writer.py:1035 (upstream
  `ed40241d26f6`, 2026-09-14). Both zip sides iterate the same 6-key
  `DAILY_SPEND_TABLES` mapping, so lengths are equal by construction and
  `asyncio.gather` without `return_exceptions` cannot silently truncate.
  Benign; a `strict=True` would be safe but is upstream churn, not ours.
- `ARG004` unused static-method argument `proxy_logging_obj` at
  db_spend_update_writer.py:2961 (upstream `2ad2e68db0d0`, 2026-08-11). Both
  callers pass it positionally-compatible keyword; the body ignores it.
  Vestigial parameter, not a wiring bug; removing it would touch upstream call
  sites for zero behavior change.

No new smells introduced by the lifecycle or pooler work. The option 2
overlay's own semantic check passed: the env comment matches the live
defaults verified via `SHOW CONFIG` (20/1000/transaction), and the digest pin
matches the registry manifest.

The rest of this page is the original 2026-11-29 audit, unchanged.

---

Scope: the db-layer files behind the worker-recycle and PgBouncer rollout on
`jya0-v1.108.5` (commits `f61dbcae559`, `84ea7d20eed`, `c24dd8ccfee9`,
`06e3adaa9e0`). Baseline: 35 tests in `tests/unit/proxy/db/test_prisma_client.py`
pass; basedpyright merge-base-equal on the db modules (18->17 improvement).
Tools in `/tmp/lint-env`: pyflakes, vulture (min-confidence 80), ruff with the
technique's actionable set.

## L1 — automated

Full scope (11 files + `db_transaction_queue/`): ruff 94 findings, pyflakes 1,
vulture 12. Rule profile is dominated by PLC0415 (59) — function-local imports,
the file's own established convention (avoids import cycles and speeds CLI
startup). PLR0917/PLR0912/PLR0915 and RET505 are legacy-file complexity, not
this branch's additions.

| Finding | Location | Verdict |
|---|---|---|
| pyflakes redefinition of `disconnect` | prisma_client.py:961 | IGNORE (TYPE_CHECKING overload stub for the wrapper, intentional) |
| vulture unused import `HttpConfig` | prisma_client.py:38, routing_prisma_wrapper.py:18 | IGNORE (TYPE_CHECKING, used in string annotations at 655/693 and 242/281) |
| vulture unused imports (writer, queue modules) | db_spend_update_writer.py, spend_log_cleanup_metrics.py, spend_logs_partition_manager.py | IGNORE (same TYPE_CHECKING pattern; all used in quoted annotations) |
| vulture unused `exc_type`/`exc_value`/`id` | db_spend_update_writer.py:224/236/474 | IGNORE (Protocol `__aexit__` signatures must match; `id` is a Protocol method param) |
| ruff PLC0415 | 59 sites | IGNORE (established lazy-import convention) |
| ruff SIM105 except-pass | query_engine_reaper.py:107, prisma_client.py:828 | KEEP (deliberate: kill of an already-dead PID; cancel-and-reap of the refresh task). Rewriting to contextlib.suppress adds a decorator to mark-sweep style code for zero behavior gain |
| ruff RET505 else-after-return | prisma_client.py:1101 | IGNORE (upstream `665fdfc78802`) |
| ruff PLW0603 global singleton | tool_registry_writer.py:498 | IGNORE (upstream `6becdf304e9`, standard module singleton) |
| ruff PLR0917 too many positional args | pgbouncer.py:649 | KEEP (private helpers called twice; keyword-only rewrite is churn on working code) |
| ruff PLR0911 7 returns | pgbouncer.py:686 | IGNORE (early-return ladder, the required style) |

## L2 — semantic

1. **pgbouncer.py module docstring says "uvicorn worker" while dev runs
   Granian.** The docstring's argument is per-worker engine pools, which holds
   for any multi-worker ASGI server, but the named server is now wrong for our
   deployment. Doc-level fix candidate only (code is correct).
2. **query_engine_reaper.py docstring names uvicorn/gunicorn only.** Granian
   skips `start_query_engine_reaper()` (proxy_cli.py:686 gunicorn, :1657
   uvicorn; no granian call). This gap is exactly why the rollout relies on the
   worker-lifetime recycle path instead, and the census runbook records it, but
   the reaper docstring itself does not say "not wired on granian". Doc-level
   fix candidate.
3. Docstrings-first everywhere; no module code before docstrings. No bare
   `except:`, no `except Exception: pass` in the core files. Both SIM105 sites
   re-verified as deliberate narrow catches.

## L3 — cross-reference

1. `DISCONNECT_TIMEOUT_SECONDS` / `SHUTDOWN_DRAIN_TIMEOUT_SECONDS` defined
   once (prisma_client.py:247-248), used at 427/432/441/452, and referenced by
   the tests. No duplicate literals elsewhere.
2. Every `RunOutcome` literal member is produced and dispatched
   (spend_log_cleanup.py 388/395/417/444/455 produce; 690-703 reduce).
   `_run_outcome` precedence (aborted > budget_exhausted > batch_cap_reached)
   matches the docstring claim.
3. All doc-named symbols exist: `_retire_engine_when_drained`,
   `_kill_engine_process`, `start_query_engine_reaper`,
   `start_in_container_pgbouncer`, `PgBouncerSettings`, `workers_lifetime`.
   mkdocs.yml nav (both forms), docs-map.md rows, and the two new pages
   cross-check clean.
4. Blame attribution: every flagged line in the scope predates this branch
   (IAM refresh, upstream merge, older fork work). `git blame` on all 17
   ruff-flagged prisma_client lines names zero commits from this rollout.

## L4 — fix-then-recheck

Rule-profile diff between merge-base `43be1c2ae7f7` and HEAD on
prisma_client.py: identical (13 PLC0415, 1 SIM105, 1 RET505). The two shutdown
commits and the recycle/pooler commits added **zero** new findings, so there is
nothing to fix and no recheck delta to show. The B010 `setattr` findings in the
test file are from our commits but are load-bearing: they assign the
name-mangled `_Prisma__engine` attribute, which cannot be written as a normal
property access.

## Not smells (checked, deliberately left)

- PLC0415 lazy imports: the repo's convention for import cycles and CLI
  startup latency.
- `except (ProcessLookupError, PermissionError, OSError): pass` in the reaper:
  the entire point is best-effort signaling of a PID that may have already died.
- vulture's 90%-confidence TYPE_CHECKING import reports: false-positive class
  the technique doc warns about (used only in quoted annotations).
- PLR0917 on private pgbouncer helpers: two callers, private, stable.

## Verdict

No action items in code. Two doc-level notes (L2 items 1-2) are worth folding
into the owning docs when they are next touched, but the reaper/pgbouncer
docstrings are accurate as written about their mechanism, and the deployment
context is correctly captured in the census runbook and the A/B result page.
The branch's own delta is smell-clean by this technique's definition: no new
L1 findings, no stale comment/symbol mismatches, no unwired literals.
