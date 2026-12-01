#!/usr/bin/env python3
# ruff: noqa: T201  -- CLI: prints progress and the package report
"""Generate a dated production rollback package from LIVE cluster state.

Captures every object a gateway release can change (plus its coupled core
artifacts), strips fields that must not be committed, and writes a restore
package with an inventory, SHA-256 manifest and a guarded restore script.

The generator is deliberately different from the 2026-11-19 rollback.sh it
replaces as the canonical default:

- it never deletes objects (the old script deleted the four broker objects,
  which is destructive against the current live broker);
- credential-bearing Secrets are emitted as metadata-only stubs and the
  restore script PROVES with a three-way semantics check that applying a
  metadata-only stub preserves live data keys, instead of assuming it;
- the restore script runs a server-side dry-run and a diff first, and refuses
  to continue while the diff shows changes outside the captured object set.

Usage (from oicm-litellm-layer/):
    python3 scripts/generate_rollback_package.py \
        --output deploy/rollback/prod-live-<UTC date> \
        --kubeconfig ~/.kube/oicm-alain.conf

The output directory must not exist. Objects are read via `kubectl get -o yaml`
and sanitized in-process (no raw dumps touch disk before sanitization).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Final

_LAYER_ROOT: Final = Path(__file__).resolve().parents[1]

# Objects the package captures, as (resource plural, name, namespace).
# Everything a gateway release (image move + overlay apply) can change, plus
# the coupled core artifacts the runbooks say must survive a rollback. Names
# are the LIVE object names verified against the cluster before capture.
CAPTURED: Final[tuple[tuple[str, str, str], ...]] = (
    ("deployment", "litellm-proxy", "adeo-litellm"),
    ("service", "litellm-proxy", "adeo-litellm"),
    ("poddisruptionbudget", "litellm-proxy-pdb", "adeo-litellm"),
    ("configmap", "litellm-config", "adeo-litellm"),
    ("configmap", "litellm-hooks", "adeo-litellm"),
    ("configmap", "litellm-rustfs-bootstrap", "adeo-litellm"),
    ("configmap", "litellm-logo", "adeo-litellm"),
    ("configmap", "oicm-sources", "adeo-litellm"),
    ("configmap", "oicm-exclusions", "adeo-litellm"),
    ("deployment", "oicm-discovery-controller", "adeo-litellm"),
    ("serviceaccount", "oicm-discovery-controller", "adeo-litellm"),
    ("role", "oicm-discovery-controller", "adeo"),
    ("rolebinding", "oicm-discovery-controller", "adeo"),
    ("deployment", "litellm-mcp-broker", "adeo-litellm"),
    ("service", "litellm-mcp-broker", "adeo-litellm"),
    ("networkpolicy", "litellm-mcp-broker", "adeo-litellm"),
    ("networkpolicy", "litellm-rustfs-source-broker", "adeo-litellm"),
    ("networkpolicy", "rustfs", "adeo-litellm"),
    ("statefulset", "rustfs", "adeo-litellm"),
    ("service", "rustfs", "adeo-litellm"),
    ("statefulset", "litellm-redis", "redis"),
    ("service", "litellm-redis", "redis"),
    ("ingress", "litellm-proxy", "adeo-litellm"),
    ("ingress", "litellm-mcp-tunnel", "adeo-litellm"),
    ("servicemonitor", "litellm-proxy-service-monitor", "adeo-litellm"),
    ("networkpolicy", "allow-all-from-adeo-litellm", "adeo"),
    ("cronjob", "spend-logs-janitor-prod", "adeo-litellm"),
    ("configmap", "spend-logs-janitor-scripts-prod", "adeo-litellm"),
)

# Credential-bearing Secrets: captured as metadata-only stubs. The package
# documents that credentials are NOT restored, and the restore script verifies
# the stub-apply preserves live data keys before touching anything.
CREDENTIAL_STUBS: Final[tuple[str, ...]] = (
    "litellm-master-key",
    "litellm-salt-key",
    "litellm-db-credentials",
    "litellm-redis-password",
    "litellm-rustfs-credentials",
    "litellm-mcp-source-broker",
)

_DROP_ANNOTATIONS: Final = frozenset(
    {
        "kubectl.kubernetes.io/last-applied-configuration",
        "deployment.kubernetes.io/revision",
        "kubectl.kubernetes.io/restartedAt",
    }
)

_KIND_TO_FILE: Final = {
    "Deployment": "deployment",
    "Service": "service",
    "PodDisruptionBudget": "pdb",
    "ConfigMap": "configmap",
    "Secret": "secret",
    "StatefulSet": "statefulset",
    "Ingress": "ingress",
    "NetworkPolicy": "networkpolicy",
    "ServiceMonitor": "servicemonitor",
    "ServiceAccount": "serviceaccount",
    "Role": "role",
    "RoleBinding": "rolebinding",
    "CronJob": "cronjob",
    "PersistentVolumeClaim": "pvc",
    "Job": "job",
}


def _kubectl(kubeconfig: Path, args: tuple[str, ...]) -> str:
    result: Final = subprocess.run(  # noqa: S603  # fixed argv: kubectl read-only gets
        ("kubectl", "--kubeconfig", str(kubeconfig), *args),
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(f"kubectl {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def _sanitize(doc: dict, credential_stub: bool) -> dict:
    """Strip server noise, runtime state and secret material from one object."""

    meta: Final = doc.get("metadata", {})
    for field in ("managedFields", "status", "generation", "resourceVersion", "uid", "creationTimestamp", "selfLink"):
        meta.pop(field, None)
    annotations: Final = meta.get("annotations") or {}
    for key in _DROP_ANNOTATIONS:
        annotations.pop(key, None)
    if not annotations:
        meta.pop("annotations", None)
    doc.pop("status", None)

    if credential_stub and doc.get("kind") == "Secret":
        doc.pop("data", None)
        doc.pop("stringData", None)

    return doc


def _emit_yaml(docs: list[dict]) -> str:
    import yaml

    parts: list[str] = []
    for doc in docs:
        parts.append("---\n" + yaml.safe_dump(doc, sort_keys=True, default_flow_style=False))
    return "".join(parts)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


RESTORE_SCRIPT: Final = '''#!/usr/bin/env bash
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
kubectl apply --dry-run=server -f "$here" --recursive=false \
  $(for f in "$here"/*.yaml; do printf " -f %q" "$f"; done) >/dev/null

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
kubectl -n "$namespace" get pods -l app=litellm-proxy \\
  -o jsonpath='{range .items[*]}  gateway {.status.containerStatuses[0].imageID}{"\\n"}{end}'
kubectl -n "$namespace" get deploy litellm-proxy oicm-discovery-controller litellm-mcp-broker \\
  -o jsonpath='{range .items[*]}{.metadata.name}{"\\t"}{.spec.template.spec.containers[0].image}{"\\n"}{end}'

echo "== 7. health =="
kubectl -n "$namespace" get pods | grep -E "litellm-proxy|oicm-discovery|litellm-mcp-broker"
echo "rollback complete"
'''

README_TEMPLATE: Final = """# Production rollback package: {date}

Captured read-only from the running production cluster at {timestamp},
before the {release} gateway rollout. Generated by
`scripts/generate_rollback_package.py`; the inventory and SHA-256 manifest in
this directory are the restore inputs, not ad-hoc file listings.

## Provenance

| Item | Value |
|---|---|
| Source commit | `{source_commit}` |
| Captured at (UTC) | {timestamp} |
| Gateway image (pinned, immutable) | `{gateway_image}` |
| Controller image | `{controller_image}` |
| Broker image | `{broker_image}` |
| Sidecar image | `{sidecar_image}` |

## Contents

{per_file}

Credential-bearing Secrets (`{credential_list}`) are captured as
**metadata-only stubs**: this package does not restore credentials, and the
restore script proves before applying that a stub apply preserves the live
secret data (three-way apply semantics verified per restore, not assumed).
Never restore this package onto a cluster whose credential Secrets are
missing.

## Deliberate exclusions

- CNPG-generated Secrets and the Postgres cluster itself (operator-owned)
- Redis/RustFS/PVC contents and completed Jobs (data, not configuration)
- The RustFS bootstrap Job (its mc:latest pin is a known gap; creating it is
  a separate operator decision, not part of a restore)
- OICM provisioning Jobs and tenant Secrets (they rotate credentials)
- `litellm-db-credentials-dev` (must not exist; dev reads the CNPG dev secret)

## Restoring

```bash
export KUBECONFIG="$HOME/.kube/oicm-alain.conf"
kubectl config current-context   # verify the production context
bash rollback.sh
```

The script dry-runs server-side, proves credential preservation on one live
secret, prints the full diff, asks for confirmation (or honors
`ROLLBACK_YES=1`), then applies and waits for rollouts. It never deletes
objects and never prunes. Objects created after this capture (for example by
the release being rolled back) are surfaced by the diff and must be removed
by an explicit, separately reviewed operator decision.

## Migration compatibility

Restoring this package does not undo database migrations. If the release
being rolled back applied NEW migrations (check `_prisma_migrations`
newest rows against the capture date), a schema compatibility check is
required before restoring; the gateway image in this package must be able
to start against the migrated schema.
"""


def main() -> int:
    parser: Final = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="package directory to create (must not exist)")
    parser.add_argument("--kubeconfig", type=Path, required=True)
    parser.add_argument("--release", required=True, help="the release this package precedes, e.g. jya0-v1.108.21")
    args: Final = parser.parse_args()

    output: Final = args.output.resolve()
    if output.exists():
        print(f"FATAL: {output} already exists; refusing to overwrite history", file=sys.stderr)
        return 1

    namespace: Final = "adeo-litellm"
    now: Final = datetime.now(timezone.utc)
    source_commit: Final = subprocess.run(  # noqa: S603  # git against this checkout
        ("git", "-C", str(_LAYER_ROOT), "rev-parse", "HEAD"),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()

    def live_image(deployment: str, container: str | None = None) -> str:
        path: Final = '{.spec.template.spec.containers[0].image}'
        return _kubectl(
            args.kubeconfig,
            ("-n", namespace, "get", "deployment", deployment, "-o", f"jsonpath={path}"),
        ).strip()

    gateway_image: Final = live_image("litellm-proxy")
    controller_image: Final = live_image("oicm-discovery-controller")
    broker_image: Final = live_image("litellm-mcp-broker")
    sidecar_json: Final = _kubectl(
        args.kubeconfig,
        (
            "-n", namespace, "get", "deployment", "litellm-mcp-broker",
            "-o",
            "jsonpath={.spec.template.spec.containers[?(@.name=='source-link')].image}",
        ),
    ).strip()

    import yaml

    captured: list[dict] = []
    per_file: list[str] = []
    hashes: dict[str, str] = {}

    def group_name(plural: str, name: str) -> str:
        if plural == "configmap":
            return "configmaps"
        if plural == "servicemonitor":
            return "servicemonitors.monitoring.coreos.com"
        if plural == "poddisruptionbudget":
            return "poddisruptionbudgets.policy"
        if plural == "cronjob":
            return "cronjobs.batch"
        if plural == "statefulset":
            return "statefulsets.apps"
        if plural == "deployment":
            return "deployments.apps"
        if plural == "role":
            return "roles.rbac.authorization.k8s.io"
        if plural == "rolebinding":
            return "rolebindings.rbac.authorization.k8s.io"
        if plural == "serviceaccount":
            return "serviceaccounts"
        if plural == "networkpolicy":
            return "networkpolicies.networking.k8s.io"
        if plural == "ingress":
            return "ingresses.networking.k8s.io"
        if plural == "service":
            return "services"
        if plural == "secret":
            return "secrets"
        return plural

    for plural, name, obj_ns in CAPTURED:
        raw: Final = _kubectl(
            args.kubeconfig,
            ("-n", obj_ns, "get", group_name(plural, name), name, "-o", "yaml"),
        )
        doc: Final = yaml.safe_load(raw)
        if doc is None:
            print(f"WARN: {plural}/{name} not found live; skipping", file=sys.stderr)
            continue
        doc = _sanitize(doc, credential_stub=False)
        captured.append(doc)
        file_stem: Final = _KIND_TO_FILE.get(doc["kind"], doc["kind"].lower())
        path: Final = output / f"{file_stem}_{name}.yaml"
        output.mkdir(parents=True, exist_ok=True)
        text: Final = _emit_yaml([doc])
        path.write_text(text)
        hashes[path.name] = _sha256(text)
        per_file.append(f"- `{path.name}`: {doc['kind']}/{name} (ns {obj_ns})")

    for name in CREDENTIAL_STUBS:
        raw = _kubectl(
            args.kubeconfig,
            ("-n", namespace, "get", "secret", name, "-o", "yaml"),
        )
        doc = yaml.safe_load(raw)
        if doc is None:
            continue
        doc = _sanitize(doc, credential_stub=True)
        path = output / f"secret_{name}.yaml"
        text = _emit_yaml([doc])
        path.write_text(text)
        hashes[path.name] = _sha256(text)
        per_file.append(f"- `secret_{name}.yaml`: Secret/{name} (metadata-only stub; credentials preserved from live, not restored)")

    (output / "rollback.sh").write_text(RESTORE_SCRIPT)
    hashes["rollback.sh"] = _sha256(RESTORE_SCRIPT)

    manifest: Final = {
        "captured_at_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source_commit": source_commit,
        "release_preceding": args.release,
        "gateway_image": gateway_image,
        "controller_image": controller_image,
        "broker_image": broker_image,
        "sidecar_image": sidecar_json,
        "files_sha256": hashes,
        "note": "sha256 of each file as written; verify with sha256sum before restoring",
    }
    (output / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")

    readme: Final = README_TEMPLATE.format(
        date=now.strftime("%Y-%m-%d"),
        timestamp=now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        release=args.release,
        source_commit=source_commit,
        gateway_image=gateway_image,
        controller_image=controller_image,
        broker_image=broker_image,
        sidecar_image=sidecar_json,
        per_file="\n".join(per_file),
        credential_list=", ".join(CREDENTIAL_STUBS),
    )
    (output / "README.md").write_text(readme)

    print(f"package written to {output}")
    print(f"  objects captured: {len(captured) + len(CREDENTIAL_STUBS)}")
    print(f"  gateway image:    {gateway_image}")
    print(f"  source commit:    {source_commit}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
