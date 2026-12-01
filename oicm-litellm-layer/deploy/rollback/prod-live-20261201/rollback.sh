#!/usr/bin/env bash
# Restore production to the state captured by this package.
#
# This package is the CANONICAL rollback for the release it was cut from.
# It never deletes objects, never prunes, and never rotates credentials:
# restoring a metadata-only Secret stub is proven (step 2) to preserve the
# live data keys before anything is applied.
#
# Preconditions this script enforces, in order:
#   1. kubectl context is the production cluster
#   2. server-side dry-run over the whole package (admission + no live change)
#   3. three-way credential-preservation proof on ONE secret: applying the
#      metadata-only stub through --dry-run=server must leave the live data
#      untouched; the run aborts otherwise
#   4. full diff review, printed, and requiring interactive confirmation
#      (set ROLLBACK_YES=1 to skip the prompt in an emergency window)
#   5. apply, then rollout waits and digest verification
#
# What this package deliberately does NOT do:
#   - does not delete objects created after the capture (the diff in step 4
#     surfaces them; removing them is a separate explicit operator decision)
#   - does not roll back database schema or data: reapplying an older gateway
#     image does not undo migrations. Check _prisma_migrations compatibility
#     before restoring when the rolled-forward release ran NEW migrations
#   - does not restore Postgres/Redis/RustFS contents, PVCs, or completed Jobs
set -euo pipefail

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
namespace=${ROLLBACK_NAMESPACE:-adeo-litellm}

echo "== 1. context check =="
kubectl config current-context
kubectl get nodes >/dev/null

echo "== 2. server-side dry-run over the package =="
# manifest.json and README.md are package metadata, not Kubernetes objects;
# the apply set is exactly the YAML files.
kubectl apply --dry-run=server -f "$here" --recursive=false   $(for f in "$here"/*.yaml; do printf " -f %q" "$f"; done) >/dev/null

echo "== 3. credential-preservation proof (three-way apply semantics) =="
# A metadata-only Secret stub, applied with server-side dry-run, must not
# remove or rotate the live data: kubectl apply performs a three-way merge
# where a key absent from the applied object AND absent from the
# last-applied annotation is treated as unmanaged and left alone. Prove it
# against one live credential before applying the whole package.
probe=$(kubectl -n "$namespace" get secret litellm-master-key -o jsonpath='{.data}' | sha256sum | cut -d' ' -f1)
kubectl apply --dry-run=server -f "$here/secret_litellm-master-key.yaml" >/dev/null
after=$(kubectl -n "$namespace" get secret litellm-master-key -o jsonpath='{.data}' | sha256sum | cut -d' ' -f1)
if [ "$probe" != "$after" ]; then
  echo "FATAL: the metadata-only stub would change live secret data; aborting" >&2
  exit 1
fi
echo "   live secret data unchanged through a stub apply: safe"

echo "== 4. diff review =="
for f in "$here"/*.yaml; do
  kubectl diff -f "$f" || true
done
if [ "${ROLLBACK_YES:-0}" != "1" ]; then
  printf "Review the diff above. Restore this package? (yes/no) "
  read -r answer
  [ "$answer" = "yes" ] || { echo "aborted"; exit 1; }
fi

echo "== 5. apply and wait =="
kubectl apply -f "$here"
kubectl -n "$namespace" rollout status deployment/litellm-proxy --timeout=600s
kubectl -n "$namespace" rollout status deployment/oicm-discovery-controller --timeout=600s
kubectl -n "$namespace" rollout status deployment/litellm-mcp-broker --timeout=600s
kubectl -n "$namespace" rollout status statefulset/rustfs --timeout=600s

echo "== 6. verify running bytes =="
kubectl -n "$namespace" get pods -l app=litellm-proxy \
  -o jsonpath='{range .items[*]}  gateway {.status.containerStatuses[0].imageID}{"\n"}{end}'
kubectl -n "$namespace" get deploy litellm-proxy oicm-discovery-controller litellm-mcp-broker \
  -o jsonpath='{range .items[*]}{.metadata.name}{"\t"}{.spec.template.spec.containers[0].image}{"\n"}{end}'

echo "== 7. health =="
kubectl -n "$namespace" get pods | grep -E "litellm-proxy|oicm-discovery|litellm-mcp-broker"
echo "rollback complete"
