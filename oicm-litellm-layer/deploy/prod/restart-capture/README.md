# Temporary gateway restart capture

Temporary prod-only diagnostic Deployment for the 2026-12-24 gateway probe
restart investigation. Apply it directly; it is not part of any overlay or the
release inventory.

It watches `adeo-litellm` pods labeled `app=litellm-proxy` and, on a container
restart, pod termination, replacement, addition, or removal, writes a tar.gz
bundle to RustFS bucket `litellm-restart-capture` under
`gateway-restart-capture/<YYYY>/<MM>/<DD>/`. A copy of the latest summary is
at `gateway-restart-capture/latest.json`.

Each bundle contains deployment, ReplicaSet, pod and event JSON, current and
previous container logs, preStop process-state marker lines, and Prometheus
instant plus 30-minute range results.

Apply:

```bash
kubectl apply -k deploy/prod/restart-capture
```

Remove when done:

```bash
kubectl delete -k deploy/prod/restart-capture
```
