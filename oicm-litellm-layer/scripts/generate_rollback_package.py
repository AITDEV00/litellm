#!/usr/bin/env python3
# ruff: noqa: T201  -- CLI: prints progress and the package report
"""Generate or repair a production rollback package.

Capture mode reads the LIVE cluster through an injected kubectl runner and
writes a fresh dated package. Rebuild mode repairs a package that was already
captured: it re-derives only the generated script and metadata from the
sanitized YAML files already in the directory, so a historical baseline is
never overwritten with current live state.

Two properties drive the design:

- The apply set is an explicit, reviewed list of Kubernetes YAML files
  (`apply-inputs.txt`). Package metadata is never handed to kubectl, because a
  directory apply feeds `manifest.json` in as an object and kubectl rejects it
  with "apiVersion not set, kind not set".
- Credential Secrets are preserve-only and absent from the apply set. Their
  identity and required key names are audited; their values never are.

Usage (from oicm-litellm-layer/):

    # fresh capture
    python3 scripts/generate_rollback_package.py \\
        --output deploy/rollback/prod-live-<UTC date> \\
        --kubeconfig ~/.kube/oicm-alain.conf \\
        --release jya0-v1.108.21

    # repair a captured package in place (regenerates rollback.sh + metadata)
    python3 scripts/generate_rollback_package.py \\
        --rebuild deploy/rollback/prod-live-20261201
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Final, Protocol

_LAYER_ROOT: Final = Path(__file__).resolve().parents[1]

# The production kubectl context. Every restore must match it; overriding it is
# an explicit, recorded operator decision, never an accident of whichever
# context happened to be current.
EXPECTED_CONTEXT: Final = "kubernetes-admin@adeoaiengine"

# Package metadata filenames. Never Kubernetes restore inputs.
PACKAGE_METADATA_FILES: Final[frozenset[str]] = frozenset(
    {
        "README.md",
        "manifest.json",
        "SHA256SUMS",
        "rollback.sh",
        "apply-inputs.txt",
        "credentials.txt",
        "required-objects.txt",
        "expected-images.txt",
        "release-created.txt",
    }
)

# Audit-only directory holding metadata-only Secret stubs. Outside every apply
# input by construction: `apply_inputs()` reads top-level files only.
AUDIT_STUBS_DIRNAME: Final = "audit-stubs"

# Objects the package captures, as (resource plural, name, namespace).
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
    ("configmap", "litellm-redis-config", "redis"),
    ("cluster", "adeo-litellm-postgres", "adeo-litellm"),
    ("ingress", "litellm-proxy", "adeo-litellm"),
    ("ingress", "litellm-mcp-tunnel", "adeo-litellm"),
    ("servicemonitor", "litellm-proxy-service-monitor", "adeo-litellm"),
    ("networkpolicy", "allow-all-from-adeo-litellm", "adeo"),
    ("cronjob", "spend-logs-janitor-prod", "adeo-litellm"),
    ("configmap", "spend-logs-janitor-scripts-prod", "adeo-litellm"),
)


@dataclass(frozen=True, slots=True)
class CredentialSpec:
    """One preserve-only credential Secret: identity plus required key names."""

    name: str
    namespace: str
    required_keys: tuple[str, ...]


# Credential-bearing Secrets. Preserve-only: never applied, never created, never
# rotated by this package. The restore validates presence and non-emptiness of
# the listed keys without printing values, and aborts otherwise. Key names come
# from the committed manifests in deploy/base/gateway/secrets/ and
# deploy/base/rustfs/, not from guessing: litellm-db-credentials carries the
# assembled DATABASE_URL, not a username/password pair.
CREDENTIAL_SETS: Final[tuple[CredentialSpec, ...]] = (
    CredentialSpec("litellm-master-key", "adeo-litellm", ("master-key",)),
    CredentialSpec("litellm-salt-key", "adeo-litellm", ("salt-key",)),
    CredentialSpec("litellm-db-credentials", "adeo-litellm", ("DATABASE_URL",)),
    CredentialSpec("litellm-redis-password", "adeo-litellm", ("password",)),
    CredentialSpec("litellm-redis-password", "redis", ("password",)),
    CredentialSpec("litellm-rustfs-credentials", "adeo-litellm", ("access-key", "secret-key")),
    CredentialSpec("litellm-mcp-source-broker", "adeo-litellm", ("pepper", "service-token")),
)

# Coupled workloads whose container images the restore verifies by container
# NAME. The broker carries two containers with distinct images; selecting by
# list position silently records the sidecar image as the broker image.
WORKLOAD_IMAGES: Final[tuple[tuple[str, str, tuple[str, ...]], ...]] = (
    ("deployment", "litellm-proxy", ("litellm",)),
    ("deployment", "oicm-discovery-controller", ("controller",)),
    ("deployment", "litellm-mcp-broker", ("broker", "source-link")),
    ("statefulset", "rustfs", ("rustfs",)),
    ("statefulset", "litellm-redis", ("redis",)),
)

# Annotations that carry server noise, last-applied payloads or operator runtime
# state. Everything under these prefixes is dropped before a object is written.
_DROP_ANNOTATIONS: Final = frozenset(
    {
        "kubectl.kubernetes.io/last-applied-configuration",
        "deployment.kubernetes.io/revision",
        "kubectl.kubernetes.io/restartedAt",
    }
)
_DROP_ANNOTATION_PREFIXES: Final = frozenset(
    {
        "kubectl.kubernetes.io/",
        "deployment.kubernetes.io/",
        "cnpg.io/",
        "postgresql.cnpg.io/",
    }
)

# Redis objects this release creates after the pre-release capture. They are not
# apply inputs and the restore never creates or deletes them: rollback restores
# the captured old config and old litellm-redis endpoint, leaving these objects
# for optional explicit cleanup. Kept in one place so generator, package metadata
# and docs agree on the exact names.
RELEASE_CREATED_REDIS: Final[tuple[tuple[str, str, str], ...]] = (
    ("configmap", "litellm-redis-cache-config", "redis"),
    ("statefulset", "litellm-redis-cache", "redis"),
    ("service", "litellm-redis-cache", "redis"),
    ("configmap", "litellm-redis-coordination-config", "redis"),
    ("statefulset", "litellm-redis-coordination", "redis"),
    ("service", "litellm-redis-coordination", "redis"),
)

_PLURAL_TO_KIND: Final = {
    "deployment": "Deployment",
    "service": "Service",
    "poddisruptionbudget": "PodDisruptionBudget",
    "configmap": "ConfigMap",
    "secret": "Secret",
    "statefulset": "StatefulSet",
    "ingress": "Ingress",
    "networkpolicy": "NetworkPolicy",
    "servicemonitor": "ServiceMonitor",
    "serviceaccount": "ServiceAccount",
    "role": "Role",
    "rolebinding": "RoleBinding",
    "cronjob": "CronJob",
    "persistentvolumeclaim": "PersistentVolumeClaim",
    "job": "Job",
    "cluster": "Cluster",
}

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
    "Cluster": "cluster",
}


@dataclass(frozen=True, slots=True)
class ReleaseCreatedObject:
    """A Redis object created by the release after the pre-release capture."""

    kind: str
    name: str
    namespace: str
    present_at_capture: bool = False

    def line(self) -> str:
        return f"{self.kind}|{self.name}|{self.namespace}"

    def as_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "name": self.name,
            "namespace": self.namespace,
            "present_at_capture": self.present_at_capture,
        }


def release_created_objects(
    present_at_capture: frozenset[tuple[str, str, str]] = frozenset(),
) -> tuple[ReleaseCreatedObject, ...]:
    return tuple(
        ReleaseCreatedObject(
            _PLURAL_TO_KIND[plural],
            name,
            namespace,
            (plural, name, namespace) in present_at_capture,
        )
        for plural, name, namespace in RELEASE_CREATED_REDIS
    )


def _release_created_lines(objects: tuple[ReleaseCreatedObject, ...]) -> str:
    return "".join(obj.line() + "\n" for obj in objects)


def _release_created_from_manifest(previous: dict[str, object]) -> tuple[ReleaseCreatedObject, ...]:
    raw = previous.get("release_created_post_release")
    if not isinstance(raw, list):
        return release_created_objects()
    return tuple(
        ReleaseCreatedObject(
            str(entry.get("kind", "")),
            str(entry.get("name", "")),
            str(entry.get("namespace", "")),
            bool(entry.get("present_at_capture", False)),
        )
        for entry in raw
        if isinstance(entry, dict)
    )


class Runner(Protocol):
    """Injected kubectl seam: argv without the binary name, returns stdout."""

    def __call__(self, args: tuple[str, ...]) -> str: ...


def kubectl_runner(kubeconfig: Path) -> Runner:
    """A read-only kubectl runner bound to one kubeconfig."""

    def run(args: tuple[str, ...]) -> str:
        result: Final = subprocess.run(
            ("kubectl", "--kubeconfig", str(kubeconfig), *args), capture_output=True, text=True
        )
        if result.returncode != 0:
            raise RuntimeError(f"kubectl {' '.join(args)} failed: {result.stderr.strip()}")
        return result.stdout

    return run


def _is_dropped_annotation(key: str) -> bool:
    return key in _DROP_ANNOTATIONS or any(key.startswith(prefix) for prefix in _DROP_ANNOTATION_PREFIXES)


def _sanitize(doc: dict, *, credential_stub: bool) -> dict:
    """Strip server noise, runtime state and secret material from one object."""

    sanitized: Final = deepcopy(doc)
    meta = sanitized.get("metadata")
    if isinstance(meta, dict):
        for field in (
            "managedFields",
            "status",
            "generation",
            "resourceVersion",
            "uid",
            "creationTimestamp",
            "selfLink",
            "deletionTimestamp",
        ):
            meta.pop(field, None)
        annotations = meta.get("annotations")
        if isinstance(annotations, dict):
            kept_annotations: Final = {
                key: value for key, value in annotations.items() if not _is_dropped_annotation(str(key))
            }
            if kept_annotations:
                meta["annotations"] = kept_annotations
            else:
                meta.pop("annotations", None)
    sanitized.pop("status", None)

    if credential_stub and sanitized.get("kind") == "Secret":
        sanitized.pop("data", None)
        sanitized.pop("stringData", None)

    return sanitized


def _emit_yaml(docs: list[dict]) -> str:
    import yaml

    return "".join("---\n" + yaml.safe_dump(doc, sort_keys=True, default_flow_style=False) for doc in docs)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def container_images(doc: dict) -> dict[str, str]:
    """Map container name to image for one workload document.

    Named access only: a coupled workload's images are never selected by
    container order.
    """

    containers: Final = doc.get("spec", {}).get("template", {}).get("spec", {}).get("containers", ())
    return {c["name"]: c["image"] for c in containers}


def workload_images(doc: dict) -> dict[str, str]:
    """Named images for a workload, restricted to the containers a restore checks."""

    kind: Final = doc.get("kind")
    if kind not in ("Deployment", "StatefulSet"):
        return {}
    plural: Final = "deployment" if kind == "Deployment" else "statefulset"
    name: Final = doc.get("metadata", {}).get("name", "")
    wanted: Final = {(p, n): names for p, n, names in WORKLOAD_IMAGES}.get((plural, name), ())
    images: Final = container_images(doc)
    return {container: images[container] for container in wanted if container in images}


def object_file_stem(doc: dict) -> str:
    return f"{_KIND_TO_FILE.get(doc['kind'], doc['kind'].lower())}_{doc['metadata']['name']}.yaml"


def object_identity(doc: dict) -> tuple[str, str, str]:
    meta: Final = doc["metadata"]
    return (doc["kind"], meta["name"], meta.get("namespace", ""))


def is_apply_input(name: str) -> bool:
    """Whether a package filename is a Kubernetes restore input."""

    if name in PACKAGE_METADATA_FILES:
        return False
    return name.endswith((".yaml", ".yml"))


def apply_inputs(directory: Path) -> tuple[Path, ...]:
    """The exact, sorted, explicitly reviewed Kubernetes inputs of a package."""

    return tuple(sorted(p for p in directory.iterdir() if p.is_file() and is_apply_input(p.name)))


def credential_requirements() -> tuple[dict, ...]:
    return tuple(
        {"name": spec.name, "namespace": spec.namespace, "required_keys": list(spec.required_keys)}
        for spec in CREDENTIAL_SETS
    )


def load_package(directory: Path) -> tuple[tuple[str, dict], ...]:
    """Read a package's apply inputs and reject any credential Secret among them."""

    import yaml

    docs: list[tuple[str, dict]] = []
    for path in apply_inputs(directory):
        for doc in yaml.safe_load_all(path.read_text()):
            if not isinstance(doc, dict) or not doc:
                continue
            if doc.get("kind") == "Secret":
                name: Final = doc.get("metadata", {}).get("name", "")
                raise ValueError(
                    f"{path.name}: Secret/{name} is in the restore apply set; "
                    "credential Secrets are preserve-only and must live under "
                    f"{AUDIT_STUBS_DIRNAME}/"
                )
            docs.append((path.name, doc))
    return tuple(docs)


def _restore_script(package_name: str, *, release: str) -> str:
    """The restore script for one package.

    Every failure path returns nonzero, nothing is swallowed, and the complete
    apply set is passed explicitly to the dry-run, the diff and the apply.
    """

    return f'''#!/usr/bin/env bash
# Restore production to the state captured by package {package_name}.
#
# This is the CANONICAL rollback for release {release}. It never deletes, never
# prunes, never rotates credentials and never touches database contents.
#
# Enforced preconditions, in order, each aborting before any mutation:
#   1. kubectl context matches the captured production context
#   2. every declared credential Secret exists with its required keys non-empty
#      (values are never read into output)
#   3. every package file matches SHA256SUMS
#   4. the reviewed apply list contains no metadata and no Secret, and every
#      required object exists live
#   5. server-side dry-run over the exact reviewed input list
#   6. diff review; 0 means no change, 1 means differences to review, anything
#      else aborts
#   7. apply over the same exact list, then rollout waits, readiness, image,
#      PgBouncer and health verification
#
# ROLLBACK_YES=1 skips only the interactive confirmation prompt.
# ROLLBACK_API_KEY carries the authorized key for the post-restore /v1/models
# check; the check never runs anonymously.
set -euo pipefail

here=$(cd "$(dirname "${{BASH_SOURCE[0]}}")" && pwd)
expected_context=${{ROLLBACK_EXPECTED_CONTEXT:-{EXPECTED_CONTEXT}}}
namespace=${{ROLLBACK_NAMESPACE:-adeo-litellm}}
public_base=${{ROLLBACK_PUBLIC_BASE:-https://litellm.ecouncil.ae}}

fail() {{
  printf 'FATAL: %s\\n' "$*" >&2
  exit 1
}}

collect_inputs() {{
  # Build the kubectl argv once, in THIS shell (no pipeline, no subshell), so a
  # missing or unexpected input aborts the run instead of being swallowed.
  local list="$here/apply-inputs.txt"
  [ -f "$list" ] || fail "missing $list: package was not generated by the repaired generator"
  INPUTS=()
  local name
  while IFS= read -r name || [ -n "$name" ]; do
    [ -n "$name" ] || continue
    case "$name" in
      *.yaml|*.yml) ;;
      *) fail "apply-inputs.txt lists a non-YAML input: $name" ;;
    esac
    [ -f "$here/$name" ] || fail "apply input missing: $name"
    INPUTS+=( -f "$here/$name" )
  done < "$list"
  [ "${{#INPUTS[@]}}" -gt 0 ] || fail "apply-inputs.txt is empty"
}}

check_context() {{
  local current
  current=$(kubectl config current-context) || fail "cannot read the current kubectl context"
  if [ "$current" != "$expected_context" ]; then
    printf 'FATAL: kubectl context is %s, expected %s\\n' "$current" "$expected_context" >&2
    printf '       Set ROLLBACK_EXPECTED_CONTEXT only for a deliberate, reviewed override.\\n' >&2
    exit 1
  fi
  kubectl get nodes >/dev/null || fail "cluster is not reachable with this context"
}}

check_credentials() {{
  # Presence and non-emptiness only; no value is printed, hashed into a log or
  # otherwise leaked. A rollback never creates a credential.
  local line name ns keys key present
  while IFS= read -r line || [ -n "$line" ]; do
    [ -n "$line" ] || continue
    name=$(printf '%s' "$line" | cut -d'|' -f1)
    ns=$(printf '%s' "$line" | cut -d'|' -f2)
    keys=$(printf '%s' "$line" | cut -d'|' -f3)
    kubectl -n "$ns" get secret "$name" >/dev/null 2>&1 \\
      || fail "credential Secret $ns/$name is absent; restore it from backup first, a rollback never creates credentials"
    for key in $(printf '%s' "$keys" | tr ',' ' '); do
      present=$(kubectl -n "$ns" get secret "$name" -o "jsonpath={{.data.$key}}" || true)
      [ -n "$present" ] || fail "credential Secret $ns/$name is missing required key '$key'"
    done
  done < "$here/credentials.txt"
}}

check_hashes() {{
  local sha file actual
  while IFS= read -r line || [ -n "$line" ]; do
    [ -n "$line" ] || continue
    sha=$(printf '%s' "$line" | cut -d' ' -f1)
    file=$(printf '%s' "$line" | cut -d' ' -f3)
    [ -f "$here/$file" ] || fail "SHA256SUMS lists a missing file: $file"
    actual=$(sha256sum "$here/$file" | cut -d' ' -f1)
    [ "$actual" = "$sha" ] || fail "hash mismatch for $file: the package was modified after capture"
  done < "$here/SHA256SUMS"
}}

check_required_objects() {{
  local line kind name ns
  while IFS= read -r line || [ -n "$line" ]; do
    [ -n "$line" ] || continue
    kind=$(printf '%s' "$line" | cut -d'|' -f1)
    name=$(printf '%s' "$line" | cut -d'|' -f2)
    ns=$(printf '%s' "$line" | cut -d'|' -f3)
    kubectl -n "$ns" get "$kind" "$name" >/dev/null 2>&1 \\
      || fail "required object $kind/$name in namespace $ns is absent; a restore cannot recreate it safely"
  done < "$here/required-objects.txt"
}}

server_dry_run() {{
  kubectl apply --dry-run=server "${{INPUTS[@]}}" >/dev/null \\
    || fail "server-side dry-run failed; fix the manifests or the cluster state before restoring"
}}

diff_review() {{
  local status=0
  local diff_file="${{ROLLBACK_DIFF_FILE:-${{TMPDIR:-/tmp}}/litellm-rollback-last-diff.txt}}"
  kubectl diff "${{INPUTS[@]}}" > "$diff_file" 2>&1 || status=$?
  case "$status" in
    0) echo "   no differences: live already matches this package" ;;
    1) echo "   differences found; review $diff_file" ;;
    *) fail "kubectl diff failed with status $status; see $diff_file" ;;
  esac
  sed -n '1,200p' "$diff_file" || true
  if [ "${{ROLLBACK_YES:-0}}" != "1" ]; then
    printf 'Review the diff above. Restore this package? (yes/no) '
    read -r answer
    [ "$answer" = "yes" ] || fail "aborted by operator"
  fi
}}

apply_package() {{
  kubectl apply "${{INPUTS[@]}}" || fail "apply failed"
}}

wait_rollouts() {{
  kubectl -n "$namespace" rollout status deployment/litellm-proxy --timeout=600s || fail "gateway rollout did not complete"
  kubectl -n "$namespace" rollout status deployment/oicm-discovery-controller --timeout=600s || fail "controller rollout did not complete"
  kubectl -n "$namespace" rollout status deployment/litellm-mcp-broker --timeout=600s || fail "broker rollout did not complete"
  kubectl -n "$namespace" rollout status statefulset/rustfs --timeout=600s || fail "rustfs rollout did not complete"
  kubectl -n redis rollout status statefulset/litellm-redis --timeout=600s || fail "redis rollout did not complete"
}}

wait_postgres() {{
  kubectl -n "$namespace" wait --for=condition=Ready cluster/adeo-litellm-postgres --timeout=600s \
    || fail "CNPG cluster adeo-litellm-postgres did not become Ready"
}}

report_release_created() {{
  # Read-only: list release-created Redis objects that survive this restore.
  # Nothing is deleted or pruned; cleanup is a separate operator decision.
  local file="$here/release-created.txt"
  [ -f "$file" ] || return 0
  local kind name ns rest
  while IFS='|' read -r kind name ns rest || [ -n "$kind" ]; do
    [ -n "$kind" ] || continue
    if kubectl -n "$ns" get "$kind" "$name" >/dev/null 2>&1; then
      echo "   release-created $kind/$name (ns $ns) remains untouched; optional explicit cleanup only"
    fi
  done < "$file"
}}

check_ready_pods() {{
  local desired ready
  desired=$(kubectl -n "$namespace" get deployment litellm-proxy -o jsonpath='{{.spec.replicas}}') \\
    || fail "cannot read the gateway desired replica count"
  ready=$(kubectl -n "$namespace" get deployment litellm-proxy -o jsonpath='{{.status.readyReplicas}}') \\
    || fail "cannot read the gateway ready replica count"
  [ -n "$ready" ] || fail "the gateway reports no ready replicas"
  [ "$ready" = "$desired" ] || fail "gateway ready replicas $ready != desired $desired (stuck rollout)"
}}

verify_images() {{
  # Compare every expected workload container image BY CONTAINER NAME against
  # the captured desired value. Container order is never trusted.
  local line kind target_namespace name container expected actual
  while IFS= read -r line || [ -n "$line" ]; do
    [ -n "$line" ] || continue
    kind=$(printf '%s' "$line" | cut -d'|' -f1)
    target_namespace=$(printf '%s' "$line" | cut -d'|' -f2)
    name=$(printf '%s' "$line" | cut -d'|' -f3)
    container=$(printf '%s' "$line" | cut -d'|' -f4)
    expected=$(printf '%s' "$line" | cut -d'|' -f5-)
    [ -n "$target_namespace" ] || fail "expected-images line is missing namespace: $line"
    actual=$(kubectl -n "$target_namespace" get "$kind" "$name" \\
      -o "jsonpath={{.spec.template.spec.containers[?(@.name=='$container')].image}}") \\
      || fail "cannot read $kind/$name container $container in namespace $target_namespace"
    [ "$actual" = "$expected" ] \\
      || fail "image mismatch for $kind/$name container $container in namespace $target_namespace: expected $expected, live $actual"
  done < "$here/expected-images.txt"
}}

check_pgbouncer() {{
  # PgBouncer is part of production readiness: exactly one pooler per gateway
  # pod, transaction pool mode, connection ceilings configured.
  local pod count ini
  for pod in $(kubectl -n "$namespace" get pods -l app=litellm-proxy -o name); do
    count=$(kubectl -n "$namespace" exec "$pod" -c litellm -- sh -lc 'pgrep -x pgbouncer | wc -l | tr -d " "' 2>/dev/null || true)
    [ "$count" = "1" ] || fail "$pod does not run exactly one pgbouncer process (found '$count')"
    kubectl -n "$namespace" exec "$pod" -c litellm -- sh -lc \\
      'ini=$(ls /tmp/litellm-pgbouncer-*/pgbouncer.ini | head -1) && grep -q "^pool_mode = transaction" "$ini" && grep -q "^max_db_connections = " "$ini"' \\
      || fail "$pod: pgbouncer.ini is not a transaction-mode pooler with a connection ceiling"
  done
}}

check_health() {{
  local code
  code=$(curl -s -o /dev/null -w '%{{http_code}}' -m 20 "$public_base/health/liveness" || true)
  [ "$code" = "200" ] || fail "public liveness returned $code"
  [ -n "${{ROLLBACK_API_KEY:-}}" ] \
    || fail "ROLLBACK_API_KEY must be set: the post-restore /v1/models check is authorized, not anonymous"
  code=$(curl -s -o /dev/null -w '%{{http_code}}' -m 20 \
    -H "Authorization: Bearer ${{ROLLBACK_API_KEY}}" "$public_base/v1/models" || true)
  [ "$code" = "200" ] || fail "authorized /v1/models returned $code"
}}

echo "== 1. context check =="
check_context
echo "   context: $expected_context"

echo "== 2. credential presence =="
check_credentials
echo "   every declared credential Secret has its required keys (values never read)"

echo "== 3. package integrity =="
check_hashes
echo "   every file matches SHA256SUMS"

echo "== 4. apply-input hygiene and required objects =="
collect_inputs
check_required_objects
echo "   ${{#INPUTS[@]}} reviewed inputs; no metadata file, no Secret, all dependencies live"

echo "== 5. server-side dry-run =="
server_dry_run
echo "   admission accepted the exact reviewed input list"

echo "== 6. diff review =="
diff_review

echo "== 7. apply =="
apply_package

echo "== 8. verification =="
wait_rollouts
wait_postgres
check_ready_pods
verify_images
check_pgbouncer
check_health

echo "== 9. release-created Redis objects =="
report_release_created

echo "rollback complete: {package_name}"
'''


README_TEMPLATE: Final = """# Production rollback package: {date}

Captured read-only from the running production cluster at {timestamp} for the
{release} baseline. Generated by `scripts/generate_rollback_package.py` from the
sanitized captured resources.

This package restores the healthy **{baseline}** configuration. It is a
configuration restore, not a data restore and not a schema change.

## Provenance

| Item | Value |
|---|---|
| Source commit | `{source_commit}` |
| Captured at (UTC) | {timestamp} |
| Expected kubectl context | `{expected_context}` |
| Gateway image (pinned, immutable) | `{gateway_image}` |
| Controller image | `{controller_image}` |
| Broker image | `{broker_image}` |
| Source-link sidecar image | `{sidecar_image}` |

Every value above is read from the captured Deployment inputs in this
directory, not typed in by hand. The broker and its sidecar keep two distinct
images; they are selected by container name, never by container order.

## Restore inputs

`apply-inputs.txt` is the exact reviewed apply set. Every dry-run, diff and
apply in `rollback.sh` reads that file, so `README.md`, `manifest.json`,
`SHA256SUMS`, `rollback.sh`, `credentials.txt`, `required-objects.txt`,
`expected-images.txt`, `release-created.txt` and `{audit_dir}/` can never be submitted to kubectl as
an object. A previous version passed the package directory and its YAML files
together, which fed `manifest.json` to kubectl as an object and failed with
"apiVersion not set, kind not set".

| File | Object |
|---|---|
{per_file}

The captured set includes the Redis `litellm-redis-config` ConfigMap in
`redis` and the sanitized CNPG `Cluster adeo-litellm-postgres` spec. The CNPG
document carries no status, managedFields, runtime annotations or credential
Secret data; it restores configuration/spec only, never database data.

## Release-created Redis objects

The release creates these dedicated cache and coordination Redis objects after
the pre-release capture. They are absent from this package and are **not** apply
inputs:

| Kind | Name | Namespace |
|---|---|---|
{release_created_rows}

Rollback restores the captured old Redis config and the old `litellm-redis`
endpoint. These release-created objects are left untouched for optional explicit
cleanup; `rollback.sh` never deletes or prunes them.

## Credentials are preserve-only

Credential Secrets are **not** in the restore apply set and are never created,
overwritten or rotated by this package. `credentials.txt` records the required
Secret identity and key names only. Before any other rollback work the script
validates that each Secret exists with non-empty keys (values are never read
into output) and stops with an actionable message if one is absent. Rolling
back onto a cluster that is missing a credential Secret is refused rather than
fabricated.

`{audit_dir}/` holds metadata-only Secret YAMLs for audit context. That
directory is outside the apply set by construction and is never restored; its
presence does not mean any credential is restored.

## Deliberate exclusions

- CNPG-generated Secrets (operator-owned; preserve-only) and database contents
- Redis/RustFS/PVC contents, database contents and completed Jobs (data, not configuration)
- The RustFS bootstrap Job (digest-pinned, in its own overlay; creating it is a
  separate operator decision, never a restore side effect)
- OICM provisioning Jobs and tenant Secrets (re-running them rotates credentials)
- `litellm-db-credentials-dev` (must not exist; dev reads the CNPG dev secret)
- No prune of any kind. Objects created after this capture are surfaced by the
  diff for a separately reviewed decision and never deleted automatically
- A manifest-only diff cannot discover resources outside this input list. If a
  rollout created new objects, list them explicitly in the release plan

## Restoring

```bash
export KUBECONFIG="$HOME/.kube/oicm-alain.conf"
bash deploy/rollback/{package_name}/rollback.sh
```

The script aborts, nonzero, on a wrong context, a missing credential key, a
modified package file, an absent required object, a failed server-side dry-run,
or a diff status other than 0 or 1. After applying the reviewed list it waits on
each rollout, waits for the CNPG cluster to report Ready, requires the full ready
replica count, compares every workload container image by name, checks one
PgBouncer per gateway pod and checks public liveness plus authorized
`/v1/models`. It then reports any remaining release-created Redis objects for
optional explicit cleanup. It prints `rollback complete` only after all of that
succeeds.

## Migration and data limitations

Restoring this package does **not** undo Prisma migrations and restores no SQL
rows, Redis keys or RustFS objects. If the release being rolled back applied new
migrations, a separate reviewed schema-compatibility check is required first;
reapplying an older image against a migrated schema is not covered here.
Operator-controlled credentials are likewise out of scope beyond the presence
checks above.
"""


def image_tag(image: str) -> str:
    """The tag portion of a pinned image reference, without registry or digest."""

    without_digest: Final = image.split("@", 1)[0]
    return without_digest.rsplit(":", 1)[-1] if ":" in without_digest else without_digest


def _render_readme(
    *,
    package_name: str,
    captured_at: str,
    source_commit: str,
    release: str,
    images: dict[tuple[str, str], str],
    per_file: list[str],
    release_created: tuple[ReleaseCreatedObject, ...],
) -> str:
    gateway_image: Final = images.get(("litellm-proxy", "litellm"), "not captured")
    return README_TEMPLATE.format(
        date=captured_at[:10],
        timestamp=captured_at,
        release=release,
        baseline=image_tag(gateway_image) if gateway_image != "not captured" else "unknown",
        expected_context=EXPECTED_CONTEXT,
        gateway_image=gateway_image,
        controller_image=images.get(("oicm-discovery-controller", "controller"), "not captured"),
        broker_image=images.get(("litellm-mcp-broker", "broker"), "not captured"),
        sidecar_image=images.get(("litellm-mcp-broker", "source-link"), "not captured"),
        per_file="\n".join(per_file),
        release_created_rows="\n".join(
            f"| {obj.kind} | `{obj.name}` | `{obj.namespace}` |" for obj in release_created
        ),
        audit_dir=AUDIT_STUBS_DIRNAME,
        package_name=package_name,
        source_commit=source_commit,
    )


def _images_by_workload(docs: tuple[tuple[str, dict], ...]) -> dict[tuple[str, str], str]:
    """Map (workload name, container name) to image, from the captured documents."""

    images: dict[tuple[str, str], str] = {}
    for _, doc in docs:
        if doc.get("kind") not in ("Deployment", "StatefulSet"):
            continue
        name: Final = doc["metadata"]["name"]
        for container, image in workload_images(doc).items():
            images[(name, container)] = image
    return images


def _expected_images_lines(docs: tuple[tuple[str, dict], ...]) -> str:
    """expected-images.txt: kind|namespace|name|container|image, one line per checked container."""

    wanted: Final = {(plural, name): names for plural, name, names in WORKLOAD_IMAGES}
    lines: list[str] = []
    for _, doc in docs:
        kind: Final = doc["kind"]
        if kind not in ("Deployment", "StatefulSet"):
            continue
        plural: Final = "deployment" if kind == "Deployment" else "statefulset"
        namespace: Final = doc["metadata"].get("namespace", "")
        name: Final = doc["metadata"]["name"]
        names: Final = wanted.get((plural, name), ())
        images: Final = container_images(doc)
        for container in names:
            if container not in images:
                raise ValueError(f"{kind}/{name}: expected container {container!r} is not in the captured manifest")
            lines.append(f"{kind}|{namespace}|{name}|{container}|{images[container]}")
    return "".join(line + "\n" for line in lines)


def _credentials_lines() -> str:
    return "".join(f"{s.name}|{s.namespace}|{','.join(s.required_keys)}\n" for s in CREDENTIAL_SETS)


def _required_objects_lines(docs: tuple[tuple[str, dict], ...]) -> str:
    return "".join(f"{kind}|{name}|{ns}\n" for kind, name, ns in (object_identity(doc) for _, doc in docs))


def _write_sums(directory: Path) -> None:
    entries: Final = sorted(p for p in directory.iterdir() if p.is_file() and p.name != "SHA256SUMS")
    (directory / "SHA256SUMS").write_text("".join(f"{_sha256(p.read_text())}  {p.name}\n" for p in entries))


def _manifest(
    *,
    package_name: str,
    captured_at: str,
    source_commit: str,
    release: str,
    docs: tuple[tuple[str, dict], ...],
    directory: Path,
    release_created: tuple[ReleaseCreatedObject, ...],
) -> dict:
    images: Final = _images_by_workload(docs)
    gateway_image: Final = images.get(("litellm-proxy", "litellm"), "")
    return {
        "package": package_name,
        "captured_at_utc": captured_at,
        "source_commit": source_commit,
        "release_preceding": release,
        "baseline_gateway_tag": image_tag(gateway_image) if gateway_image else "unknown",
        "expected_context": EXPECTED_CONTEXT,
        "images_by_workload": {
            workload: {container: images.get((workload, container)) for container in containers}
            for _, workload, containers in WORKLOAD_IMAGES
        },
        "apply_inputs": [p.name for p in apply_inputs(directory)],
        "credentials_preserve_only": list(credential_requirements()),
        "release_created_post_release": [obj.as_dict() for obj in release_created],
        "audit_stubs_dir": AUDIT_STUBS_DIRNAME,
        "note": "credentials are preserve-only; package metadata is never an apply input",
    }


def _write_generated_files(
    directory: Path,
    docs: tuple[tuple[str, dict], ...],
    *,
    captured_at: str,
    source_commit: str,
    release: str,
    release_created: tuple[ReleaseCreatedObject, ...],
) -> None:
    """Write every generated (non-captured) file of a package."""

    (directory / "apply-inputs.txt").write_text("".join(f"{p.name}\n" for p in apply_inputs(directory)))
    (directory / "credentials.txt").write_text(_credentials_lines())
    (directory / "required-objects.txt").write_text(_required_objects_lines(docs))
    (directory / "expected-images.txt").write_text(_expected_images_lines(docs))
    (directory / "release-created.txt").write_text(_release_created_lines(release_created))

    script: Final = directory / "rollback.sh"
    script.write_text(_restore_script(directory.name, release=release))
    script.chmod(0o755)

    per_file: Final = [
        f"| `{name}` | {doc['kind']}/{doc['metadata']['name']} (ns {doc['metadata'].get('namespace', '-')}) |"
        for name, doc in docs
    ]
    (directory / "README.md").write_text(
        _render_readme(
            package_name=directory.name,
            captured_at=captured_at,
            source_commit=source_commit,
            release=release,
            images=_images_by_workload(docs),
            per_file=per_file,
            release_created=release_created,
        )
    )
    (directory / "manifest.json").write_text(
        json.dumps(
            _manifest(
                package_name=directory.name,
                captured_at=captured_at,
                source_commit=source_commit,
                release=release,
                docs=docs,
                directory=directory,
                release_created=release_created,
            ),
            indent=2,
        )
        + "\n"
    )
    _write_sums(directory)


def rebuild(directory: Path) -> int:
    """Repair a captured package in place from its sanitized YAML files.

    The captured Kubernetes documents stay the source of truth. Only the
    generated script, README, lists and manifest are re-derived, and the capture
    timestamp plus source commit are preserved, so the historical baseline is
    never replaced by current live state.
    """

    manifest_path: Final = directory / "manifest.json"
    if not manifest_path.is_file():
        print(f"FATAL: {manifest_path} missing; cannot rebuild", file=sys.stderr)
        return 1

    previous: Final = json.loads(manifest_path.read_text())

    stubs_dir: Final = directory / AUDIT_STUBS_DIRNAME
    stubs_dir.mkdir(exist_ok=True)
    moved: Final = 0
    for path in sorted(directory.iterdir()):
        if path.is_file() and path.name.startswith("secret_") and path.suffix in (".yaml", ".yml"):
            path.rename(stubs_dir / path.name)
            moved += 1

    docs: Final = load_package(directory)
    _write_generated_files(
        directory,
        docs,
        captured_at=previous.get("captured_at_utc", datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")),
        source_commit=previous.get("source_commit", "unknown"),
        release=previous.get("release_preceding", "unknown"),
        release_created=_release_created_from_manifest(previous),
    )

    images: Final = _images_by_workload(docs)
    print(f"package rebuilt: {directory}")
    print(f"  apply inputs:     {len(apply_inputs(directory))}")
    print(f"  audit-only stubs: {moved} (moved under {AUDIT_STUBS_DIRNAME}/, never applied)")
    print(f"  captured at:      {previous.get('captured_at_utc', 'unknown')} (preserved)")
    print(f"  gateway image:    {images.get(('litellm-proxy', 'litellm'), 'not captured')}")
    print(f"  broker image:     {images.get(('litellm-mcp-broker', 'broker'), 'not captured')}")
    print(f"  sidecar image:    {images.get(('litellm-mcp-broker', 'source-link'), 'not captured')}")
    return 0


def _group_name(plural: str) -> str:
    mapping: Final = {
        "configmap": "configmaps",
        "servicemonitor": "servicemonitors.monitoring.coreos.com",
        "poddisruptionbudget": "poddisruptionbudgets.policy",
        "cronjob": "cronjobs.batch",
        "statefulset": "statefulsets.apps",
        "deployment": "deployments.apps",
        "role": "roles.rbac.authorization.k8s.io",
        "rolebinding": "rolebindings.rbac.authorization.k8s.io",
        "networkpolicy": "networkpolicies.networking.k8s.io",
        "ingress": "ingresses.networking.k8s.io",
        "cluster": "clusters.postgresql.cnpg.io",
    }
    return mapping.get(plural, plural)


def _stub_filename(spec: CredentialSpec) -> str:
    return f"secret_{spec.namespace}_{spec.name}.yaml"


def _resource_exists(runner: Runner, plural: str, name: str, namespace: str) -> bool:
    raw: Final = runner(("-n", namespace, "get", _group_name(plural), name, "--ignore-not-found", "-o", "name"))
    return bool(raw.strip())


def capture(*, output: Path, runner: Runner, release: str, source_commit: str) -> int:
    """Capture a fresh package from live cluster state through the injected runner."""

    import yaml

    captured: list[dict] = []
    for plural, name, obj_ns in CAPTURED:
        raw: Final = runner(("-n", obj_ns, "get", _group_name(plural), name, "-o", "yaml"))
        doc: Final = yaml.safe_load(raw)
        if doc is None:
            print(f"WARN: {plural}/{name} not found live; skipping", file=sys.stderr)
            continue
        captured.append(_sanitize(doc, credential_stub=False))

    release_created_present: Final = frozenset(
        (plural, name, obj_ns)
        for plural, name, obj_ns in RELEASE_CREATED_REDIS
        if _resource_exists(runner, plural, name, obj_ns)
    )
    release_created: Final = release_created_objects(release_created_present)

    output.mkdir(parents=True)
    for doc in captured:
        (output / object_file_stem(doc)).write_text(_emit_yaml([doc]))

    stubs_dir: Final = output / AUDIT_STUBS_DIRNAME
    stubs_dir.mkdir()
    stub_count: Final = 0
    for spec in CREDENTIAL_SETS:
        raw: Final = runner(("-n", spec.namespace, "get", "secret", spec.name, "-o", "yaml"))
        doc: Final = yaml.safe_load(raw)
        if doc is None:
            continue
        (stubs_dir / _stub_filename(spec)).write_text(_emit_yaml([_sanitize(doc, credential_stub=True)]))
        stub_count += 1

    _write_generated_files(
        output,
        tuple((object_file_stem(doc), doc) for doc in captured),
        captured_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        source_commit=source_commit,
        release=release,
        release_created=release_created,
    )

    present_count: Final = sum(1 for obj in release_created if obj.present_at_capture)
    if present_count:
        print(
            f"WARN: {present_count} release-created Redis object(s) already exist live at capture time; "
            "they are excluded from the pre-release package",
            file=sys.stderr,
        )

    print(f"package written to {output}")
    print(f"  objects captured: {len(captured)}")
    print(f"  credential stubs: {stub_count} (under {AUDIT_STUBS_DIRNAME}/, never applied)")
    print(f"  release-created:  {len(release_created)} listed in release-created.txt (never applied or deleted)")
    print(f"  source commit:    {source_commit}")
    return 0


def main() -> int:
    parser: Final = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--output", type=Path, help="new package directory to create (capture mode)")
    parser.add_argument("--kubeconfig", type=Path, help="kubeconfig for capture mode")
    parser.add_argument("--release", help="the release label this package is captured for, e.g. jya0-v1.108.33-prod")
    parser.add_argument("--rebuild", type=Path, help="repair an existing package in place from its sanitized files")
    args: Final = parser.parse_args()

    if args.rebuild is not None:
        directory: Final = args.rebuild.resolve()
        if not directory.is_dir():
            print(f"FATAL: {directory} is not a directory", file=sys.stderr)
            return 1
        return rebuild(directory)

    if args.output is None or args.kubeconfig is None or args.release is None:
        parser.error("capture mode needs --output, --kubeconfig and --release")
        return 2

    output: Final = args.output.resolve()
    if output.exists():
        print(f"FATAL: {output} already exists; refusing to overwrite history", file=sys.stderr)
        return 1

    source_commit: Final = subprocess.run(
        ("git", "-C", str(_LAYER_ROOT), "rev-parse", "HEAD"), capture_output=True, text=True, check=True
    ).stdout.strip()
    return capture(
        output=output,
        runner=kubectl_runner(args.kubeconfig.resolve()),
        release=args.release,
        source_commit=source_commit,
    )


if __name__ == "__main__":
    sys.exit(main())
