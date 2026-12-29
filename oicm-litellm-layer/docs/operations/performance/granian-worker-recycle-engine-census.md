# Granian worker recycle: query-engine census runbook

**Status:** verified in dev on 2026-11-28 against image manifest digest `sha256:9f8957a6c291...` (tag `litellm-src:jya0-v1.108.5-dev`, source commit `00dcafd6b21d`). Dev is the only environment measured. Prod has not been rolled with this image

**Superseded note (2026-12-29):** the worker recycle this runbook studies was removed from base, dev, and prod in Wave 4 (`0e1003fb36f`), and since the 2026-12-29 SO_REUSEPORT rollout multi-worker Granian runs as one isolated single-worker process per worker (see [the SO_REUSEPORT fix record](so-reuseport-worker-isolation-and-overhead-fixes.md)). The procedure below and its 2026-11-28 result are historical. Granian worker counts and process layout in this file are not current

**Deployment-shape note (2026-12-28):** this runbook and its measured result describe the 2026-11-28 shape (prod 4 workers, dev 1 worker). Current base deployment is 6 replicas with 1 supervisor, 8 Granian masters, and 8 Granian worker children per pod; dev uses the same isolated 8-worker shape and is scaled to 0. The 2026-11-28 result remains dated evidence, not a statement about the current worker count

This runbook is the repeatable way to answer one question: after a Granian worker recycles, does the pod still hold exactly one Prisma query engine per live worker, and is there any query engine adopted by PID 1

It exists because healthy HTTP and green unit tests cannot answer that. Granian supervises its workers differently from uvicorn and gunicorn, and a clean in-process close can coexist with a parent-docked orphan engine

## Why the ASGI server matters

`litellm/proxy/db/prisma_client.py` retires a captured engine when a close fails, times out or is cancelled, and `litellm/proxy/db/query_engine_reaper.py` terminates orphans adopted by the supervisor. At the 2026-11-28 measurement the reaper was started only on the uvicorn multi-worker branch and inside the gunicorn arbiter, and the Granian branch called neither `start_query_engine_reaper()` nor anything equivalent, so the bounded close in `PrismaWrapper.disconnect()` was the only mechanism that kept the count bounded on that path. Since 2026-12-21 (`2cfe99e87bf`) `proxy_cli.py` also starts the reaper on the Granian path, before the single-worker and isolated-worker branches, so the historical Granian gap no longer exists

Granian 2.7.4 paused a recycled worker as follows (`granian/server/mp.py`, `granian/server/common.py`):

- the `ASGI` interface maps to `_spawn_asgi_lifespan_worker`, so a compliant ASGI lifespan shutdown is what a recycle is supposed to run
- `_respawn_workers` starts the replacement worker, sleeps `respawn_interval` (3.5s), then calls `old_wrk.terminate()` and `old_wrk.join(workers_kill_timeout)`
- `workers_kill_timeout` defaults to `None`, which is a bare `terminate()` with no grace escalation, and there is no automatic `kill()` unless a timeout is configured
- a worker that exits while `interrupt_by_parent` is false logs `Unexpected exit from worker-N`, which is how an abrupt death is told apart from a planned recycle

## Procedure

Run from a workstation with cluster access. Nothing here writes to prod

1. Capture shell functions for a sanitized process census and an aggregate database census. Both print counts and parentage only, never command arguments, environment values or query text

```bash
NS=adeo-litellm
DB=adeo-litellm-postgres-dev

census() {
  POD=$(kubectl -n "$NS" get pods -l app=litellm-proxy-dev -o jsonpath='{.items[?(@.status.phase=="Running")].metadata.name}' | awk '{print $NF}')
  kubectl -n "$NS" exec "$POD" -c litellm -- ps -eo pid,ppid,comm,etime,stat | tee /tmp/census-raw.txt >/dev/null
  awk '$3 ~ /^query-engine/ { if ($2 == 1) orphan++; else { live++; owner[$2]++ } }
       $3 ~ /^litellm/ && $2 == 1 { sup++ } END {
         printf "supervisors=%d orphans=%d live_engines=%d\n", sup + 0, orphan + 0, live + 0
         for (p in owner) printf "  worker %s owns %d engine(s)\n", p, owner[p]
       }' /tmp/census-raw.txt
}

db_census() {
  POD=$(kubectl -n "$NS" get pods -l app=litellm-proxy-dev -o jsonpath='{.items[?(@.status.phase=="Running")].metadata.name}')
  IP=$(kubectl -n "$NS" get pod "$POD" -o jsonpath='{.status.podIP}')
  PRIMARY=$(kubectl -n "$NS" get pods -l "cnpg.io/cluster=$DB,cnpg.io/instanceRole=primary" -o jsonpath='{.items[0].metadata.name}')
  kubectl -n "$NS" exec "$PRIMARY" -c postgres -- psql -U postgres -d litellm -t -A -F'|' -c \
    "SELECT state, count(*) FROM pg_stat_activity WHERE datname=current_database() AND backend_type='client backend' AND client_addr='$IP' GROUP BY state ORDER BY state;"
}
```

2. Capture the immutable rollback point before changing anything: `kubectl -n adeo-litellm get deploy litellm-proxy-dev -o yaml`, the ReplicaSet of the previous revision, and the running pod `imageID`. Store them outside the repository in a mode 0700 directory

3. Patch the dev Deployment to the production worker shape with a short lifetime. Four workers mirrored prod at the time of this run (current prod shape is 8 workers), and Granian refuses any lifetime below 60 seconds. Five minutes keeps a generation short while leaving room for the steady-state drain

```bash
kubectl -n adeo-litellm patch deploy litellm-proxy-dev --type=json -p '[
  {"op":"replace","path":"/spec/template/spec/containers/0/command/7","value":"4"},
  {"op":"add","path":"/spec/template/spec/containers/0/command/-","value":"--granian_workers_lifetime"},
  {"op":"add","path":"/spec/template/spec/containers/0/command/-","value":"300"}
]'
kubectl -n adeo-litellm rollout status deploy/litellm-proxy-dev --timeout=400s
```

4. Sample `census` every 30 to 60 seconds for at least three full generations plus the drain, and run `db_census` at baseline, at each generation boundary and after the final drain. Keep PgBouncer disabled for the whole run

5. Restore the standard one-worker shape used in this 2026-11-28 run (current dev runs 8 workers) by replacing the whole command array. Removing two adjacent JSON-patch indices in one patch fails because the second index shifts, so replace the array instead

```bash
kubectl -n adeo-litellm patch deploy litellm-proxy-dev --type=json -p '[
  {"op":"test","path":"/spec/template/spec/containers/0/command/9","value":"--granian_workers_lifetime"},
  {"op":"replace","path":"/spec/template/spec/containers/0/command","value":
    ["litellm","--config","/app/config.yaml","--port","4000","--run_granian","--num_workers","1","--use_v2_migration_resolver"]}
]'
```

6. Recreate the port-forward and check `liveliness`, `readiness` and the census on the restored shape

## Pass criteria

One engine per live worker at steady state, zero query engines with PPID 1, zero defunct query-engine processes, no `Unexpected exit from worker-` line, and a database backend count that follows the live engine count instead of the number of generations that have run

A single sample that shows one extra supervisor and one extra engine is the respawn race window, where the old engine is still parented while the replacement worker starts. Confirm it clears on the next sample rather than treating one sample as a failure

## Measured result, dev, 2026-11-28

The test shape was four workers with `--granian_workers_lifetime 480`, PgBouncer off, on image digest `sha256:9f8957a6c291...` at source commit `00dcafd6b21d`. Dev revision 214 was the test shape, 212 the pre-release shape, 215 the restored shape

Four generations recycled. Granian logged four `worker-N lifetime expired`, four `Respawning`, four `Stopping old` and four `Stopping` lines, with zero `Unexpected exit`. The app logged no shutdown line in that window, so the in-process close that the unit tests cover was not what ran on this image's recycle path

Across those generations the census held at one engine per live worker with zero PPID 1 orphans and zero defunct engines, and the database backend count tracked the live engine count. After restoring one worker the pod served `liveness` and `readiness` 200 with a single engine and three idle backends

Prod's pre-change census in the same session showed 11 and 13 PPID 1 query-engine orphans per pod on image `sha256:754159cc12a7...`, so this dev image does not reproduce the orphan population. What this run proves is that the current image does not orphan engines on recycle. What it does not prove is why the image's recycle path skips the lifespan shutdown the local reproduction shows, so do not read this as proof that prod's older image would behave the same

## Related

- The plan this runbook implements: `prisma-shutdown-pgbouncer-verification-rollout-plan.md`
- Engine ownership and the bounded close: `prisma-shutdown-pgbouncer-verification-rollout-plan.md` and `litellm/proxy/db/prisma_client.py`
- The supervisor reaper and where it starts: `litellm/proxy/db/query_engine_reaper.py` and `litellm/proxy/proxy_cli.py`
