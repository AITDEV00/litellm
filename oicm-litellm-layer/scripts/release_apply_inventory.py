#!/usr/bin/env python3
# ruff: noqa: T201  -- CLI: prints the inventory/apply plan on stdout
"""The one authoritative apply inventory for the OICM layer.

Every object the release path can touch is declared here with an explicit
application lifecycle, so "which objects does a deploy manage" is answered by
this file rather than by memory of what previous releases skipped.

Environment ownership is explicit on every row (``environment``): ``prod`` for
prod-only objects, ``dev`` for dev-only objects, and ``shared`` for objects both
environments use and therefore affect prod. Every prod or shared applier row
must carry the explicit prod approval metadata; dev rows never do.

Lifecycle rules (one per object, no defaults):

- ``applier``     rendered by a committed manifest, applied by the documented
                  per-environment command, and expected to match live after
                  apply. A non-noop diff outside a release is a conflict.
- ``operator``    created and owned by a controller/operator (CNPG, the
                  discovery controller's jobs, SSO operators). Never applied;
                  recorded so an inventory diff explains them instead of
                  flagging them as drift.
- ``excluded``    a committed manifest exists but applying it needs a separate
                  approval or runbook. The rule states why and how to change it.
- ``historical``  a point-in-time snapshot. Applying it is a rollback, not a
                  deploy, and only through its own runbook.

Usage:
    python3 scripts/release_apply_inventory.py                # print inventory
    python3 scripts/release_apply_inventory.py --json        # machine form
    python3 scripts/release_apply_inventory.py --validate    # test the rules
    python3 scripts/release_apply_inventory.py --check-apply-guard prod
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Final

import yaml

_LAYER_ROOT: Final = Path(__file__).resolve().parents[1]

APPLIER: Final = "applier"
OPERATOR: Final = "operator"
EXCLUDED: Final = "excluded"
HISTORICAL: Final = "historical"

ENV_PROD: Final = "prod"
ENV_DEV: Final = "dev"
ENV_SHARED: Final = "shared"

APPROVAL_NONE: Final = "none"
PROD_APPROVAL_REQUIRED: Final = "explicit prod rollout approval"
PROD_APPROVAL_ENV: Final = "LITELLM_PROD_APPLY_APPROVAL"
PROD_APPROVAL_REFERENCE_ENV: Final = "LITELLM_PROD_APPROVAL_REFERENCE"
PROD_APPROVAL_VALUE: Final = "approved"

# The dev-only router lives outside the overlays, so its apply command is a
# dedicated make target rather than `kubectl apply -k`. One constant so the five
# Switchyard object rows cannot disagree about how they are installed.
SWITCHYARD_APPLY_DEV: Final = "make switchyard-dev-deploy"


@dataclass(frozen=True)
class InvObj:
    kind: str
    name: str
    namespace: str
    lifecycle: str
    source: str
    owner: str
    apply_cmd: str
    rule: str
    environment: str
    approval: str = APPROVAL_NONE


def _o(
    kind: str,
    name: str,
    namespace: str,
    lifecycle: str,
    source: str,
    owner: str,
    apply_cmd: str,
    rule: str,
    approval: str = APPROVAL_NONE,
    *,
    environment: str,
) -> InvObj:
    return InvObj(kind, name, namespace, lifecycle, source, owner, apply_cmd, rule, environment, approval)


def overlay_objs(env: str) -> tuple[tuple[str, str], ...]:
    """Render one overlay with kubectl kustomize and return its (kind, name) pairs."""
    render: Final = subprocess.run(
        ["kubectl", "kustomize", f"deploy/overlays/{env}"],
        cwd=_LAYER_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return tuple(
        (str(document.get("kind")), str((document.get("metadata") or {}).get("name")))
        for document in yaml.safe_load_all(render)
        if isinstance(document, dict) and document.get("kind") and (document.get("metadata") or {}).get("name")
    )


def object_key(document: Mapping[str, object]) -> tuple[str, str]:
    metadata = document.get("metadata")
    name = metadata.get("name") if isinstance(metadata, Mapping) else None
    return str(document.get("kind", "")), str(name or "")


def excluded_keys() -> frozenset[tuple[str, str]]:
    return frozenset((obj.kind, obj.name) for obj in inventory() if obj.lifecycle == EXCLUDED)


def inventory() -> tuple[InvObj, ...]:
    """Every managed or explained object, kept in lockstep with the overlay
    renders (asserted by tests) plus the explicit outside-the-overlay group."""

    def env_gateway_objs(env: str) -> tuple[InvObj, ...]:
        suffix: Final = "" if env == "prod" else "-dev"
        env_scope: Final = ENV_PROD if env == "prod" else ENV_DEV
        shared_source: Final = "deploy/base/shared" if env == "prod" else "deploy/overlays/dev/shared"
        shared_rule_hooks: Final = (
            "Prod-owned shared hooks ConfigMap; dev renders its own isolated litellm-hooks-dev copy "
            "from the same source, so a dev apply cannot overwrite prod's shared object"
            if env == "prod"
            else "Dev-isolated copy of the shared hooks ConfigMap (name suffixed -dev); applying dev "
            "cannot overwrite prod's litellm-hooks object"
        )
        shared_rule_redis: Final = (
            "Prod-owned shared Redis password Secret; dev renders its own isolated litellm-redis-password-dev "
            "copy from the same source, so a dev apply cannot overwrite prod's shared object. Value is committed "
            "plaintext (documented debt), an apply is idempotent while unchanged"
            if env == "prod"
            else "Dev-isolated copy of the shared Redis password Secret (name suffixed -dev); applying dev "
            "cannot overwrite prod's litellm-redis-password object. Value mirrors the shared Redis credential"
        )
        objs: list[InvObj] = [
            _o(
                "ConfigMap",
                f"litellm-hooks{suffix}",
                "adeo-litellm",
                APPLIER,
                shared_source,
                "gateway",
                f"python3 scripts/guarded_apply.py {env} --target gateway",
                shared_rule_hooks,
                environment=env_scope,
            ),
            _o(
                "Secret",
                f"litellm-redis-password{suffix}",
                "adeo-litellm",
                APPLIER,
                shared_source,
                "gateway",
                f"python3 scripts/guarded_apply.py {env} --target gateway",
                shared_rule_redis,
                environment=env_scope,
            ),
            _o(
                "ConfigMap",
                f"litellm-config{suffix}",
                "adeo-litellm",
                APPLIER,
                f"deploy/overlays/{env}/gateway",
                "gateway",
                f"python3 scripts/guarded_apply.py {env} --target gateway",
                "Environment config; full ConfigMap data replacement, parity-tested against the base",
                environment=env_scope,
            ),
            _o(
                "ConfigMap",
                f"litellm-rustfs-bootstrap{suffix}",
                "adeo-litellm",
                APPLIER,
                "deploy/base/rustfs (suffix via overlay)",
                "rustfs",
                f"python3 scripts/guarded_apply.py {env} --target gateway",
                "Rendered in every overlay apply; content-only ConfigMap, idempotent",
                environment=env_scope,
            ),
            _o(
                "Deployment",
                f"litellm-proxy{suffix}",
                "adeo-litellm",
                APPLIER,
                f"deploy/overlays/{env}/gateway/deployment.yaml",
                "gateway",
                f"make {'prod-gateway' if env == 'prod' else 'dev-gateway'}",
                "The gateway workload; image pin lives in the committed manifest and moves only through the pin targets",
                environment=env_scope,
            ),
            _o(
                "Service",
                f"litellm-proxy{suffix}",
                "adeo-litellm",
                APPLIER,
                f"deploy/overlays/{env}",
                "gateway",
                f"python3 scripts/guarded_apply.py {env} --target gateway",
                "ClusterIP in front of the gateway",
                environment=env_scope,
            ),
            _o(
                "PodDisruptionBudget",
                f"litellm-proxy-pdb{suffix}",
                "adeo-litellm",
                APPLIER,
                "deploy/base/gateway (suffix via overlay)",
                "gateway",
                f"python3 scripts/guarded_apply.py {env} --target gateway",
                "Gateway PDB",
                environment=env_scope,
            ),
            _o(
                "Deployment",
                f"litellm-mcp-broker{suffix}",
                "adeo-litellm",
                APPLIER,
                f"deploy/overlays/{env}/mcp-source-broker",
                "mcp-broker",
                f"python3 scripts/guarded_apply.py {env} --target gateway",
                "Two containers: broker control app on gateway bytes + source-link sidecar; digests pinned per environment",
                environment=env_scope,
            ),
            _o(
                "Service",
                f"litellm-mcp-broker{suffix}",
                "adeo-litellm",
                APPLIER,
                f"deploy/overlays/{env}/mcp-source-broker",
                "mcp-broker",
                f"python3 scripts/guarded_apply.py {env} --target gateway",
                "Broker service exposing control + tunnel ports",
                environment=env_scope,
            ),
            _o(
                "NetworkPolicy",
                f"litellm-proxy-metrics{suffix}",
                "adeo-litellm",
                APPLIER,
                "deploy/base/gateway/proxy/service.yaml",
                "gateway",
                f"python3 scripts/guarded_apply.py {env} --target gateway",
                "Restricts the unauthenticated metrics port to the monitoring namespace while keeping the API port cluster-internal",
                environment=env_scope,
            ),
            _o(
                "NetworkPolicy",
                f"litellm-mcp-broker{suffix}",
                "adeo-litellm",
                APPLIER,
                f"deploy/overlays/{env}/mcp-source-broker",
                "mcp-broker",
                f"python3 scripts/guarded_apply.py {env} --target gateway",
                "Broker ingress policy",
                environment=env_scope,
            ),
            _o(
                "NetworkPolicy",
                f"litellm-rustfs{'-dev' if env == 'dev' else ''}-source-broker",
                "adeo-litellm",
                APPLIER,
                f"deploy/overlays/{env}",
                "rustfs",
                f"python3 scripts/guarded_apply.py {env} --target gateway",
                "Broker to rustfs egress policy",
                environment=env_scope,
            ),
            _o(
                "StatefulSet",
                f"rustfs{suffix}",
                "adeo-litellm",
                APPLIER,
                "deploy/base/rustfs (suffix via overlay)",
                "rustfs",
                f"python3 scripts/guarded_apply.py {env} --target gateway",
                "Object store; its PVC is data, never pruned by any apply",
                environment=env_scope,
            ),
            _o(
                "Service",
                f"rustfs{suffix}",
                "adeo-litellm",
                APPLIER,
                "deploy/base/rustfs (suffix via overlay)",
                "rustfs",
                f"python3 scripts/guarded_apply.py {env} --target gateway",
                "RustFS headless service",
                environment=env_scope,
            ),
            _o(
                "NetworkPolicy",
                f"rustfs{suffix}",
                "adeo-litellm",
                APPLIER,
                "deploy/base/rustfs (suffix via overlay)",
                "rustfs",
                f"python3 scripts/guarded_apply.py {env} --target gateway",
                "RustFS network policy",
                environment=env_scope,
            ),
        ]
        if env == "prod":
            objs.append(
                _o(
                    "Secret",
                    "litellm-db-credentials",
                    "adeo-litellm",
                    APPLIER,
                    "deploy/base/gateway/secrets",
                    "gateway",
                    "python3 scripts/guarded_apply.py prod --target gateway",
                    "Committed plaintext (documented debt). Deliberately DELETED from the dev overlay so a -dev copy pointing at prod's DB cannot exist",
                    environment=env_scope,
                ),
            )
        objs.extend(
            (
                _o(
                    "Secret",
                    f"litellm-master-key{suffix}",
                    "adeo-litellm",
                    APPLIER,
                    "deploy/base/gateway/secrets",
                    "gateway",
                    f"python3 scripts/guarded_apply.py {env} --target gateway",
                    "Committed plaintext. Applying an unchanged value is a no-op; rotating is a runbook action, never part of a release",
                    environment=env_scope,
                ),
                _o(
                    "Secret",
                    f"litellm-salt-key{suffix}",
                    "adeo-litellm",
                    APPLIER,
                    "deploy/base/gateway/secrets",
                    "gateway",
                    f"python3 scripts/guarded_apply.py {env} --target gateway",
                    "Committed plaintext; rotation is a runbook action",
                    environment=env_scope,
                ),
                _o(
                    "Secret",
                    f"litellm-drain-token{suffix}",
                    "adeo-litellm",
                    APPLIER,
                    "deploy/base/gateway/secrets" if env == "prod" else "deploy/overlays/dev/gateway/drain-token.yaml",
                    "gateway",
                    f"python3 scripts/guarded_apply.py {env} --target gateway",
                    "Gateway preStop drain token; committed plaintext with a distinct dev value supplied by the dev overlay patch",
                    environment=env_scope,
                ),
                _o(
                    "Secret",
                    f"litellm-rustfs-credentials{suffix}",
                    "adeo-litellm",
                    APPLIER,
                    "deploy/base/rustfs",
                    "rustfs",
                    f"python3 scripts/guarded_apply.py {env} --target gateway",
                    "Committed plaintext",
                    environment=env_scope,
                ),
                _o(
                    "Secret",
                    f"litellm-mcp-source-broker{suffix}",
                    "adeo-litellm",
                    APPLIER,
                    f"deploy/overlays/{env}/mcp-source-broker",
                    "mcp-broker",
                    f"python3 scripts/guarded_apply.py {env} --target gateway",
                    "Broker pepper + service token; committed plaintext",
                    environment=env_scope,
                ),
                _o(
                    "Job",
                    f"litellm-rustfs-bootstrap{suffix}",
                    "adeo-litellm",
                    EXCLUDED,
                    f"deploy/overlays/{env}/rustfs-bootstrap",
                    "rustfs",
                    f"not applied by default: separate approval required; after approval: python3 scripts/guarded_apply.py {env} --target bootstrap",
                    "The bootstrap Job lives in its own kustomization, not the gateway overlay, so a default overlay apply cannot create it. Creating it runs bucket setup and requires separate approval; its mc image is digest-pinned to the Harbor manifest digest recorded in docs/distribution/client-distribution/rustfs.md. To apply: explicit operator decision recorded in the release plan, then python3 scripts/guarded_apply.py <env> --target bootstrap",
                    environment=env_scope,
                ),
            )
        )
        if env == "prod":
            return tuple(
                replace(obj, approval=PROD_APPROVAL_REQUIRED) if obj.lifecycle == APPLIER else obj for obj in objs
            )
        return tuple(objs)

    outside_overlay: Final[tuple[InvObj, ...]] = (
        _o(
            "Deployment",
            "oicm-discovery-controller",
            "adeo-litellm",
            APPLIER,
            "deploy/prod/discovery-controller.yaml",
            "controller",
            "make prod-controller",
            "Outside the overlay by design; image pinned by digest and moved only by the controller targets",
            PROD_APPROVAL_REQUIRED,
            environment=ENV_PROD,
        ),
        _o(
            "ServiceAccount",
            "oicm-discovery-controller",
            "adeo-litellm",
            APPLIER,
            "deploy/prod/discovery-controller.yaml",
            "controller",
            "make prod-controller",
            "Controller SA",
            PROD_APPROVAL_REQUIRED,
            environment=ENV_PROD,
        ),
        _o(
            "Role",
            "oicm-discovery-controller",
            "adeo-litellm",
            APPLIER,
            "deploy/prod/discovery-controller.yaml",
            "controller",
            "make prod-controller",
            "Namespaced RBAC for the controller",
            PROD_APPROVAL_REQUIRED,
            environment=ENV_PROD,
        ),
        _o(
            "RoleBinding",
            "oicm-discovery-controller",
            "adeo-litellm",
            APPLIER,
            "deploy/prod/discovery-controller.yaml",
            "controller",
            "make prod-controller",
            "Namespaced RBAC binding",
            PROD_APPROVAL_REQUIRED,
            environment=ENV_PROD,
        ),
        _o(
            "Deployment",
            "oicm-discovery-controller-dev",
            "adeo-litellm",
            APPLIER,
            "deploy/dev/discovery-controller-dev.yaml",
            "controller",
            "make dev-controller",
            "Dev controller; independent artifact from prod",
            environment=ENV_DEV,
        ),
        _o(
            "Ingress",
            "litellm-proxy",
            "adeo-litellm",
            APPLIER,
            "deploy/prod/litellm-ingress.yaml",
            "gateway",
            "kubectl apply -f deploy/prod/litellm-ingress.yaml",
            "General gateway ingress: both hostnames, / path, buffering-off annotations. MUST stay separate from the tunnel ingress",
            PROD_APPROVAL_REQUIRED,
            environment=ENV_PROD,
        ),
        _o(
            "Ingress",
            "litellm-mcp-tunnel",
            "adeo-litellm",
            APPLIER,
            "deploy/prod/mcp-tunnel-ingress.yaml",
            "mcp-broker",
            "kubectl apply -f deploy/prod/mcp-tunnel-ingress.yaml",
            "Dedicated gRPC tunnel ingress: only /grpctunnel.v1.TunnelService/ with backend-protocol GRPC. Merging it into the gateway ingress would force the gateway's HTTP traffic to gRPC; never move its annotations",
            PROD_APPROVAL_REQUIRED,
            environment=ENV_PROD,
        ),
        _o(
            "ServiceMonitor",
            "litellm-proxy-service-monitor",
            "adeo-litellm",
            APPLIER,
            "deploy/prod/litellm-servicemonitor.yaml",
            "gateway",
            "make prod-gateway",
            "Prometheus scrape of /metrics; applied by the prod-gateway composition alongside the overlay",
            PROD_APPROVAL_REQUIRED,
            environment=ENV_PROD,
        ),
        _o(
            "ServiceMonitor",
            "litellm-proxy-dev-service-monitor",
            "adeo-litellm",
            APPLIER,
            "deploy/dev/litellm-servicemonitor-dev.yaml",
            "gateway",
            "kubectl apply -f deploy/dev/litellm-servicemonitor-dev.yaml",
            "Dev scrape",
            environment=ENV_DEV,
        ),
        _o(
            "ConfigMap",
            "litellm-redis-cache-config",
            "redis",
            APPLIER,
            "deploy/prod/litellm-redis-cache.yaml",
            "redis",
            "kubectl apply -f deploy/prod/litellm-redis-cache.yaml",
            "Dedicated response-cache Redis config ConfigMap. New StatefulSet/SVC avoid mutating the "
            "existing litellm-redis PVC, which is not rollback-safe; rollback restores the old "
            "litellm-redis endpoint and leaves this object for optional explicit cleanup",
            PROD_APPROVAL_REQUIRED,
            environment=ENV_PROD,
        ),
        _o(
            "StatefulSet",
            "litellm-redis-cache",
            "redis",
            APPLIER,
            "deploy/prod/litellm-redis-cache.yaml",
            "redis",
            "kubectl apply -f deploy/prod/litellm-redis-cache.yaml",
            "Dedicated response-cache Redis StatefulSet with its own PVC. Existing litellm-redis stays "
            "running as the rollback target; PVC expansion/shrink and volumeClaimTemplates mutation are "
            "not rollback-safe, so rollback leaves this new StatefulSet for optional explicit cleanup, "
            "never delete/prune",
            PROD_APPROVAL_REQUIRED,
            environment=ENV_PROD,
        ),
        _o(
            "Service",
            "litellm-redis-cache",
            "redis",
            APPLIER,
            "deploy/prod/litellm-redis-cache.yaml",
            "redis",
            "kubectl apply -f deploy/prod/litellm-redis-cache.yaml",
            "ClusterIP for the dedicated response-cache Redis; new object, left untouched by rollback "
            "for optional explicit cleanup",
            PROD_APPROVAL_REQUIRED,
            environment=ENV_PROD,
        ),
        _o(
            "ConfigMap",
            "litellm-redis-coordination-config",
            "redis",
            APPLIER,
            "deploy/prod/litellm-redis-coordination.yaml",
            "redis",
            "kubectl apply -f deploy/prod/litellm-redis-coordination.yaml",
            "Dedicated coordination Redis config ConfigMap (noeviction). New object separate from the "
            "rollback target litellm-redis; rollback leaves it for optional explicit cleanup, never "
            "delete/prune",
            PROD_APPROVAL_REQUIRED,
            environment=ENV_PROD,
        ),
        _o(
            "StatefulSet",
            "litellm-redis-coordination",
            "redis",
            APPLIER,
            "deploy/prod/litellm-redis-coordination.yaml",
            "redis",
            "kubectl apply -f deploy/prod/litellm-redis-coordination.yaml",
            "Dedicated coordination Redis StatefulSet with its own PVC. Existing litellm-redis stays "
            "running as the rollback target; rollback leaves this new StatefulSet and its PVC for "
            "optional explicit cleanup, never delete/prune",
            PROD_APPROVAL_REQUIRED,
            environment=ENV_PROD,
        ),
        _o(
            "Service",
            "litellm-redis-coordination",
            "redis",
            APPLIER,
            "deploy/prod/litellm-redis-coordination.yaml",
            "redis",
            "kubectl apply -f deploy/prod/litellm-redis-coordination.yaml",
            "ClusterIP for the dedicated coordination Redis; new object, left untouched by rollback for "
            "optional explicit cleanup",
            PROD_APPROVAL_REQUIRED,
            environment=ENV_PROD,
        ),
        _o(
            "Cluster",
            "adeo-litellm-postgres",
            "adeo-litellm",
            OPERATOR,
            "deploy/prod/litellm-postgres-cluster.yaml (declaration)",
            "cnpg-operator",
            "never applied by the release path",
            "CNPG owns the live cluster; the YAML documents intent. Recovery is a runbook (spec.bootstrap.recovery rebuilds from a snapshot) and must never be applied casually",
            PROD_APPROVAL_REQUIRED,
            environment=ENV_PROD,
        ),
        _o(
            "Cluster",
            "adeo-litellm-postgres-dev",
            "adeo-litellm",
            OPERATOR,
            "deploy/dev/litellm-postgres-dev-cluster.yaml (declaration)",
            "cnpg-operator",
            "never applied by the release path",
            "Same contract as the prod cluster",
            environment=ENV_DEV,
        ),
        _o(
            "CronJob",
            "spend-logs-janitor-prod",
            "adeo-litellm",
            APPLIER,
            "deploy/prod/spend-logs-janitor/",
            "janitor",
            "kubectl apply -f deploy/prod/spend-logs-janitor/kustomization.yaml rendered set",
            "Janitor CronJob + scripts ConfigMap + archive PVC; bounded archival operations only",
            PROD_APPROVAL_REQUIRED,
            environment=ENV_PROD,
        ),
        _o(
            "CronJob",
            "spend-logs-janitor",
            "adeo-litellm",
            APPLIER,
            "deploy/dev/spend-logs-janitor/",
            "janitor",
            "kubectl apply -f deploy/dev/spend-logs-janitor/ (rendered)",
            "Dev janitor",
            environment=ENV_DEV,
        ),
        _o(
            "Deployment",
            "switchyard-dev",
            "adeo-litellm",
            APPLIER,
            "deploy/dev/switchyard/deployment.yaml",
            "switchyard",
            SWITCHYARD_APPLY_DEV,
            "Dev-only model router behind the `adeo/auto` gateway model. Outside every kustomize overlay on purpose: no prod overlay references deploy/dev/switchyard, so a dev apply cannot create it in prod. Image is pinned by tag plus registry manifest digest; rollback is `make switchyard-dev-uninstall`",
            environment=ENV_DEV,
        ),
        _o(
            "Service",
            "switchyard-dev",
            "adeo-litellm",
            APPLIER,
            "deploy/dev/switchyard/deployment.yaml",
            "switchyard",
            SWITCHYARD_APPLY_DEV,
            "ClusterIP, cluster-internal only. No Ingress references it, so it is unreachable from outside the cluster; the dev gateway is its only caller",
            environment=ENV_DEV,
        ),
        _o(
            "ConfigMap",
            "switchyard-config-dev",
            "adeo-litellm",
            APPLIER,
            "deploy/dev/switchyard/configmap.yaml",
            "switchyard",
            SWITCHYARD_APPLY_DEV,
            "Routing TOML embedded from deploy/dev/switchyard/switchyard.toml. A committed edit that skips scripts/sync_switchyard_dev_config.py fails tests/deploy/test_switchyard_dev_config.py, so the mounted bytes cannot silently differ from the reviewed file",
            environment=ENV_DEV,
        ),
        _o(
            "NetworkPolicy",
            "switchyard-dev",
            "adeo-litellm",
            APPLIER,
            "deploy/dev/switchyard/networkpolicy.yaml",
            "switchyard",
            SWITCHYARD_APPLY_DEV,
            "Ingress only from app=litellm-proxy-dev on 8800; egress only to that same gateway on 4000 and to kube-dns. Removing it would expose the router to every pod in the cluster",
            environment=ENV_DEV,
        ),
        _o(
            "Secret",
            "switchyard-dev-systemone-key",
            "adeo-litellm",
            APPLIER,
            "created from a scoped dev virtual key, never committed",
            "switchyard",
            "make switchyard-dev-secret (reads the key from stdin)",
            "Holds SWITCHYARD_DEV_SYSTEMONE_KEY, a virtual key scoped to Cloudflare/clef-flash with a small budget. v0.4.0 decision_clients cannot forward a caller bearer, so this is the router's own classifier identity. Never commit the value; the gateway master key must never be used here",
            environment=ENV_DEV,
        ),
        _o(
            "Secret",
            "switchyard-dev-observation-hmac",
            "adeo-litellm",
            APPLIER,
            "created from a random host-generated key, never committed",
            "switchyard",
            "make switchyard-dev-observation-secret",
            "Holds SWITCHYARD_OBSERVATION_HMAC_KEY for the HMAC references in routing_decision and turn_completion observation events. The deployment requires it; the value is a log-correlation key and is not a caller credential",
            environment=ENV_DEV,
        ),
        _o(
            "ConfigMap",
            "oicm-sources",
            "adeo-litellm",
            APPLIER,
            "deploy/oicm/sources.yaml",
            "controller",
            "applied with the controller manifests (prod-controller/dev-controller composition)",
            "OICM status sources the controller polls",
            PROD_APPROVAL_REQUIRED,
            environment=ENV_SHARED,
        ),
        _o(
            "ConfigMap",
            "oicm-exclusions",
            "adeo-litellm",
            APPLIER,
            "deploy/oicm/exclusions.yaml",
            "controller",
            "applied with the prod controller",
            "Prod excluded models (empty)",
            PROD_APPROVAL_REQUIRED,
            environment=ENV_PROD,
        ),
        _o(
            "ConfigMap",
            "oicm-exclusions-dev",
            "adeo-litellm",
            APPLIER,
            "deploy/dev/oicm-exclusions-dev.yaml",
            "controller",
            "applied with the dev controller",
            "Dev excluded models",
            environment=ENV_DEV,
        ),
        _o(
            "ConfigMap",
            "litellm-logo",
            "adeo-litellm",
            APPLIER,
            "make litellm-logo output",
            "gateway",
            "make litellm-logo",
            "Shared logo ConfigMap mounted by both prod and dev gateway pods; changing it changes what prod serves",
            PROD_APPROVAL_REQUIRED,
            environment=ENV_SHARED,
        ),
        _o(
            "Secret",
            "litellm-ecouncil-ae-tls",
            "adeo-litellm",
            OPERATOR,
            "external TLS",
            "tls",
            "never applied by the release path",
            "External certificate; rotation is an operator action outside the release",
            environment=ENV_PROD,
        ),
        _o(
            "Secret",
            "litellm-microsoft-sso-prod",
            "adeo-litellm",
            OPERATOR,
            "SSO deployment",
            "sso",
            "never applied by the release path",
            "Operator-created SSO credentials",
            environment=ENV_PROD,
        ),
        _o(
            "Secret",
            "litellm-microsoft-sso-dev",
            "adeo-litellm",
            OPERATOR,
            "SSO deployment",
            "sso",
            "never applied by the release path",
            "Operator-created SSO credentials",
            environment=ENV_DEV,
        ),
        _o(
            "Secret",
            "litellm-provider-hamsa-dev",
            "adeo-litellm",
            OPERATOR,
            "provider onboarding",
            "gateway",
            "never applied by the release path",
            "Hamsa provider credential created out of band",
            environment=ENV_DEV,
        ),
        _o(
            "Secret",
            "registry-credentials",
            "adeo-litellm",
            OPERATOR,
            "cluster setup",
            "platform",
            "never applied by the release path",
            "Image pull secret for the private registry",
            environment=ENV_SHARED,
        ),
        _o(
            "Secret",
            "oicm-keycloak-admin",
            "adeo-litellm",
            OPERATOR,
            "OICM provisioning",
            "oicm",
            "never applied by the release path",
            "Keycloak admin credential used by the provisioning Jobs",
            environment=ENV_SHARED,
        ),
        _o(
            "Secret",
            "oicm-status-api",
            "adeo-litellm",
            OPERATOR,
            "OICM provisioning",
            "oicm",
            "never applied by the release path",
            "Status API credential",
            environment=ENV_SHARED,
        ),
        _o(
            "ConfigMap",
            "oicm-service-account-provisioner",
            "adeo-litellm",
            EXCLUDED,
            "deploy/oicm/",
            "oicm",
            "make oicm-sa-config",
            "Provisioning ConfigMap; applied only by its own make target, never by a gateway release",
            environment=ENV_SHARED,
        ),
        _o(
            "ConfigMap",
            "oicm-service-account-config-alain",
            "adeo-litellm",
            EXCLUDED,
            "deploy/oicm/",
            "oicm",
            "make oicm-sa-secrets + provision Jobs",
            "Tenant provisioning state, not part of the gateway release path",
            environment=ENV_SHARED,
        ),
        _o(
            "ConfigMap",
            "oicm-service-account-config-abudhabi",
            "adeo-litellm",
            EXCLUDED,
            "deploy/oicm/",
            "oicm",
            "make oicm-sa-secrets + provision Jobs",
            "Tenant provisioning state for the Abu Dhabi cluster, not part of the gateway release path; a gateway release must never rotate tenant credentials",
            environment=ENV_SHARED,
        ),
        _o(
            "Secret",
            "oicm-service-account-alain",
            "adeo-litellm",
            EXCLUDED,
            "scripts/make_service_account_secrets.sh (template only: deploy/oicm/service-account-secret.yaml is NEVER applied)",
            "oicm",
            "make oicm-sa-secrets",
            "Generated by the script; the committed YAML is a REPLACE_ME template, applying it would break the password",
            environment=ENV_SHARED,
        ),
        _o(
            "Job",
            "provision-oicm-sa-alain",
            "adeo-litellm",
            EXCLUDED,
            "deploy/oicm/provision-*.yaml",
            "oicm",
            "make oicm-sa-provision",
            "One-shot provisioning Job, run only by its own target; re-running rotates tenant credentials",
            environment=ENV_SHARED,
        ),
        _o(
            "Secret",
            "litellm-db-credentials-dev",
            "adeo-litellm",
            OPERATOR,
            "deleted from the dev overlay on purpose",
            "gateway",
            "must never exist",
            "The dev overlay DELETES this Secret so dev cannot point at the prod connection string; dev reads CNPG's adeo-litellm-postgres-dev-app",
            environment=ENV_DEV,
        ),
        _o(
            "Secret",
            "adeo-litellm-postgres-app",
            "adeo-litellm",
            OPERATOR,
            "CNPG-generated",
            "cnpg-operator",
            "never applied by the release path",
            "Operator-owned DB credential; the prod broker carries DATABASE_URL from litellm-db-credentials instead",
            environment=ENV_PROD,
        ),
        _o(
            "Secret",
            "adeo-litellm-postgres-dev-app",
            "adeo-litellm",
            OPERATOR,
            "CNPG-generated",
            "cnpg-operator",
            "never applied by the release path",
            "Operator-owned dev DB credential; the dev gateway and broker read this one",
            environment=ENV_DEV,
        ),
        _o(
            "PodDisruptionBudget",
            "adeo-litellm-postgres-primary",
            "adeo-litellm",
            OPERATOR,
            "CNPG-generated",
            "cnpg-operator",
            "never applied by the release path",
            "Operator-managed",
            environment=ENV_PROD,
        ),
        _o(
            "Role",
            "adeo-litellm-postgres",
            "adeo-litellm",
            OPERATOR,
            "CNPG-generated",
            "cnpg-operator",
            "never applied by the release path",
            "Operator-managed",
            environment=ENV_PROD,
        ),
        _o(
            "RoleBinding",
            "adeo-litellm-postgres",
            "adeo-litellm",
            OPERATOR,
            "CNPG-generated",
            "cnpg-operator",
            "never applied by the release path",
            "Operator-managed",
            environment=ENV_PROD,
        ),
        _o(
            "ServiceAccount",
            "adeo-litellm-postgres",
            "adeo-litellm",
            OPERATOR,
            "CNPG-generated",
            "cnpg-operator",
            "never applied by the release path",
            "Operator-managed",
            environment=ENV_PROD,
        ),
        _o(
            "Service",
            "adeo-litellm-postgres-r",
            "adeo-litellm",
            OPERATOR,
            "CNPG-generated",
            "cnpg-operator",
            "never applied by the release path",
            "Operator-managed",
            environment=ENV_PROD,
        ),
        _o(
            "Service",
            "adeo-litellm-postgres-ro",
            "adeo-litellm",
            OPERATOR,
            "CNPG-generated",
            "cnpg-operator",
            "never applied by the release path",
            "Operator-managed",
            environment=ENV_PROD,
        ),
        _o(
            "Service",
            "adeo-litellm-postgres-rw",
            "adeo-litellm",
            OPERATOR,
            "CNPG-generated",
            "cnpg-operator",
            "never applied by the release path",
            "Operator-managed",
            environment=ENV_PROD,
        ),
        _o(
            "PersistentVolumeClaim",
            "spend-logs-archive",
            "adeo-litellm",
            OPERATOR,
            "created by the janitor apply, then data",
            "janitor",
            "never deleted or pruned by any apply",
            "Archive data PVC; the janitor apply creates it, no apply ever removes it",
            environment=ENV_DEV,
        ),
        _o(
            "PersistentVolumeClaim",
            "spend-logs-archive-prod",
            "adeo-litellm",
            OPERATOR,
            "created by the janitor apply, then data",
            "janitor",
            "never deleted or pruned by any apply",
            "Archive data PVC",
            environment=ENV_PROD,
        ),
    )

    return env_gateway_objs("prod") + env_gateway_objs("dev") + outside_overlay + _historical()


def _historical() -> tuple[InvObj, ...]:
    return (
        _o(
            "ManifestSet",
            "deploy/rollback/gateway.yaml + flat set",
            "adeo-litellm",
            HISTORICAL,
            "deploy/rollback/*.yaml",
            "rollback",
            "never applied as prep; restore only via the dated runbook",
            "The 2026-11-12 flat snapshot pins v1.106.6, several versions behind the healthy v1.108.5 baseline. Quarantined as immutable history; the canonical rollback is the newest dated directory. To change: cut a fresh dated package with scripts/generate_rollback_package.py and update the rollback runbook",
            environment=ENV_PROD,
        ),
        _o(
            "ManifestSet",
            "deploy/rollback/prod-live-20261119/",
            "adeo-litellm",
            HISTORICAL,
            "deploy/rollback/prod-live-20261119/",
            "rollback",
            "never applied as prep; restore only via its own runbook",
            "The 2026-11-19 dated snapshot. Its rollback.sh DELETES the four broker objects, which is destructive against the current live broker: treat as immutable history, not the normal rollback command. The canonical package is the newest dated directory",
            environment=ENV_PROD,
        ),
        _o(
            "ManifestSet",
            "deploy/rollback/prod-live-20261201/",
            "adeo-litellm",
            HISTORICAL,
            "deploy/rollback/prod-live-20261201/",
            "rollback",
            "restore only through its rollback.sh, driven by apply-inputs.txt",
            "Historical v1.108.5 configuration restore, superseded by the prod-live-20261229b package. Its apply set is the explicit apply-inputs.txt (28 non-Secret objects), never the directory, because a directory apply feeds manifest.json to kubectl and fails. Credential Secrets are preserve-only: credentials.txt records identity and key names, the stubs in audit-stubs/ are never applied, and the script aborts if a required key is absent. Restores configuration only: no SQL/Redis/RustFS data, no PVCs, no schema undo, no prune, no broker deletion",
            environment=ENV_PROD,
        ),
        _o(
            "ManifestSet",
            "deploy/rollback/prod-live-20261201/audit-stubs/",
            "adeo-litellm",
            HISTORICAL,
            "deploy/rollback/prod-live-20261201/audit-stubs/",
            "rollback",
            "never applied; audit context only",
            "Metadata-only Secret stubs kept for provenance. They carry no data and are outside every apply input by construction; their presence does not mean credentials are restored",
            environment=ENV_PROD,
        ),
        _o(
            "ManifestSet",
            "deploy/rollback/prod-live-20261221/",
            "adeo-litellm",
            HISTORICAL,
            "deploy/rollback/prod-live-20261221/",
            "rollback",
            "restore only through its rollback.sh, driven by apply-inputs.txt",
            "Historical v1.108.21 configuration restore captured before the jya0-v1.108.33 release, "
            "superseded by the prod-live-20261229b package. Its apply set is the explicit "
            "apply-inputs.txt (28 non-Secret objects), never the directory, because a directory apply "
            "feeds manifest.json to kubectl and fails. Credential Secrets are preserve-only: "
            "credentials.txt records identity and key names, the stubs in audit-stubs/ are never "
            "applied, and the script aborts if a required key is absent. Restores configuration only: "
            "no SQL/Redis/RustFS data, no PVCs, no schema undo, no prune, no broker deletion",
            environment=ENV_PROD,
        ),
        _o(
            "ManifestSet",
            "deploy/rollback/prod-live-20261221/audit-stubs/",
            "adeo-litellm",
            HISTORICAL,
            "deploy/rollback/prod-live-20261221/audit-stubs/",
            "rollback",
            "never applied; audit context only",
            "Metadata-only Secret stubs kept for provenance. They carry no data and are outside every apply input by construction; their presence does not mean credentials are restored",
            environment=ENV_PROD,
        ),
        _o(
            "ManifestSet",
            "deploy/rollback/prod-live-20261229b/",
            "adeo-litellm",
            HISTORICAL,
            "deploy/rollback/prod-live-20261229b/",
            "rollback",
            "restore only through its rollback.sh, driven by apply-inputs.txt",
            "Canonical configuration restore captured read-only from live prod running "
            "jya0-v1.108.34-prod at sha256:d2fd30c3187539a9c0ea805e06fd582bbb8e2c5c2304923a7aa88d4a1d818451. "
            "Its apply set is the explicit apply-inputs.txt (30 non-Secret objects), including the Redis "
            "litellm-redis-config ConfigMap and the sanitized CNPG Cluster adeo-litellm-postgres spec. "
            "Credential Secrets are preserve-only, audit-stubs/ are never applied, and the script aborts "
            "if a required key is absent. Restores configuration only: no SQL/Redis/RustFS data, no PVC "
            "undo, no CNPG data restore, no schema undo, no prune, no broker deletion",
            environment=ENV_PROD,
        ),
        _o(
            "ManifestSet",
            "deploy/rollback/prod-live-20261229b/audit-stubs/",
            "adeo-litellm",
            HISTORICAL,
            "deploy/rollback/prod-live-20261229b/audit-stubs/",
            "rollback",
            "never applied; audit context only",
            "Metadata-only Secret stubs kept for provenance, including the redis-namespace "
            "litellm-redis-password stub. They carry no data and are outside every apply input by "
            "construction; their presence does not mean credentials are restored",
            environment=ENV_PROD,
        ),
        _o(
            "ManifestSet",
            "deploy/rollback/prod-live-20261229b/release-created.txt",
            "adeo-litellm",
            HISTORICAL,
            "deploy/rollback/prod-live-20261229b/release-created.txt",
            "rollback",
            "never applied; metadata only",
            "Lists the release-created cache/coordination Redis ConfigMaps, StatefulSets and Services "
            "present at capture. Rollback restores the captured gateway config and leaves these objects "
            "untouched for optional explicit cleanup, never automatic delete or prune",
            environment=ENV_PROD,
        ),
        _o(
            "ManifestSet",
            "deploy/rollback/prod-live-20261229/",
            "adeo-litellm",
            HISTORICAL,
            "deploy/rollback/prod-live-20261229/",
            "rollback",
            "restore only through its rollback.sh, driven by apply-inputs.txt",
            "Historical configuration restore captured read-only from live prod running "
            "jya0-v1.108.34-prod at sha256:9bc49a13c1071e51647ab9e5dc096975204d6d1e1d5ff2964ba39beafb9ef341, "
            "superseded by prod-live-20261229b. "
            "Its apply set is the explicit apply-inputs.txt (30 non-Secret objects), including the Redis "
            "litellm-redis-config ConfigMap and the sanitized CNPG Cluster adeo-litellm-postgres spec. "
            "Credential Secrets are preserve-only, audit-stubs/ are never applied, and the script aborts "
            "if a required key is absent. Restores configuration only: no SQL/Redis/RustFS data, no PVC "
            "undo, no CNPG data restore, no schema undo, no prune, no broker deletion",
            environment=ENV_PROD,
        ),
        _o(
            "ManifestSet",
            "deploy/rollback/prod-live-20261229/audit-stubs/",
            "adeo-litellm",
            HISTORICAL,
            "deploy/rollback/prod-live-20261229/audit-stubs/",
            "rollback",
            "never applied; audit context only",
            "Metadata-only Secret stubs kept for provenance, including the redis-namespace "
            "litellm-redis-password stub. They carry no data and are outside every apply input by "
            "construction; their presence does not mean credentials are restored",
            environment=ENV_PROD,
        ),
        _o(
            "ManifestSet",
            "deploy/rollback/prod-live-20261229/release-created.txt",
            "adeo-litellm",
            HISTORICAL,
            "deploy/rollback/prod-live-20261229/release-created.txt",
            "rollback",
            "never applied; metadata only",
            "Lists the release-created cache/coordination Redis ConfigMaps, StatefulSets and Services "
            "present at capture. Rollback restores the captured gateway config and leaves these objects "
            "untouched for optional explicit cleanup, never automatic delete or prune",
            environment=ENV_PROD,
        ),
        _o(
            "ManifestSet",
            "deploy/rollback/prod-live-20261228/",
            "adeo-litellm",
            HISTORICAL,
            "deploy/rollback/prod-live-20261228/",
            "rollback",
            "restore only through its rollback.sh, driven by apply-inputs.txt",
            "Historical configuration restore captured read-only from live prod running "
            "jya0-v1.108.33-prod, superseded by prod-live-20261229b. Its apply set is the explicit apply-inputs.txt (30 non-Secret "
            "objects), adding the Redis litellm-redis-config ConfigMap and the sanitized CNPG Cluster "
            "adeo-litellm-postgres spec to the 28 objects. Credential Secrets are preserve-only: "
            "credentials.txt records identity and key names for both adeo-litellm and redis "
            "namespaces, audit-stubs/ are never applied, and the script aborts if a required key is "
            "absent. Restores configuration only: no SQL/Redis/RustFS data, no PVC shrink or expansion "
            "undo, no CNPG data restore, no schema undo, no prune of release-created Redis objects, "
            "no broker deletion",
            environment=ENV_PROD,
        ),
        _o(
            "ManifestSet",
            "deploy/rollback/prod-live-20261228/audit-stubs/",
            "adeo-litellm",
            HISTORICAL,
            "deploy/rollback/prod-live-20261228/audit-stubs/",
            "rollback",
            "never applied; audit context only",
            "Metadata-only Secret stubs kept for provenance, including the redis-namespace "
            "litellm-redis-password stub. They carry no data and are outside every apply input by "
            "construction; their presence does not mean credentials are restored",
            environment=ENV_PROD,
        ),
        _o(
            "ManifestSet",
            "deploy/rollback/prod-live-20261228/release-created.txt",
            "adeo-litellm",
            HISTORICAL,
            "deploy/rollback/prod-live-20261228/release-created.txt",
            "rollback",
            "never applied; metadata only",
            "Lists the release-created cache/coordination Redis ConfigMaps, StatefulSets and Services "
            "absent from the pre-release capture. Rollback restores the old litellm-redis config and "
            "endpoint; these objects remain untouched for optional explicit cleanup, never automatic "
            "delete or prune",
            environment=ENV_PROD,
        ),
    )


def check_apply_guard(env: str, environ: Mapping[str, str]) -> tuple[bool, str]:
    """Whether a deploy of ``env`` is allowed right now."""
    if env == "dev":
        return True, "dev apply allowed; the prod approval gate does not apply"
    if env != "prod":
        return False, f"unknown environment {env!r}; expected 'dev' or 'prod'"
    approved: Final = environ.get(PROD_APPROVAL_ENV, "").strip().lower()
    reference: Final = environ.get(PROD_APPROVAL_REFERENCE_ENV, "").strip()
    if approved == PROD_APPROVAL_VALUE and reference:
        return True, f"prod apply approved ({PROD_APPROVAL_REFERENCE_ENV}={reference})"
    return False, (
        "prod-bound manifests are prepared but not applied; explicit approval is required before a prod apply. "
        f"Set {PROD_APPROVAL_ENV}={PROD_APPROVAL_VALUE} and "
        f"{PROD_APPROVAL_REFERENCE_ENV}=<approval or change reference>"
    )


def validate() -> int:
    """Invariants the inventory itself must hold."""
    objs: Final = inventory()
    failures: list[str] = []

    seen: set[tuple[str, str, str]] = set()
    for obj in objs:
        key = (obj.kind, obj.name, obj.namespace)
        if key in seen:
            failures.append(f"duplicate identity {key}")
        seen.add(key)
        if obj.lifecycle not in (APPLIER, OPERATOR, EXCLUDED, HISTORICAL):
            failures.append(f"{obj.name}: unknown lifecycle {obj.lifecycle}")
        if not obj.rule:
            failures.append(f"{obj.name}: empty rule")
        if obj.approval not in (APPROVAL_NONE, PROD_APPROVAL_REQUIRED):
            failures.append(f"{obj.name}: unknown approval {obj.approval}")
        if obj.environment not in (ENV_PROD, ENV_DEV, ENV_SHARED):
            failures.append(f"{obj.name}: unknown environment ownership {obj.environment!r}")
        if obj.lifecycle == APPLIER:
            prod_affecting: Final = obj.environment in (ENV_PROD, ENV_SHARED)
            expected_approval: Final = PROD_APPROVAL_REQUIRED if prod_affecting else APPROVAL_NONE
            if obj.approval != expected_approval:
                failures.append(
                    f"{obj.name}: {obj.environment} applier must declare approval={expected_approval!r}, "
                    f"got {obj.approval!r}"
                )
        if obj.environment == ENV_DEV and obj.approval != APPROVAL_NONE:
            failures.append(f"{obj.name}: dev-owned object must not carry prod approval metadata")

    applier = tuple(o for o in objs if o.lifecycle == APPLIER)
    if not any(o.kind == "Deployment" and o.name == "litellm-proxy" for o in applier):
        failures.append("prod gateway missing from applier set")
    if not any(o.kind == "Ingress" and o.name == "litellm-mcp-tunnel" for o in applier):
        failures.append("tunnel ingress missing from applier set")
    if any(o.name == "litellm-db-credentials-dev" and o.lifecycle == APPLIER for o in objs):
        failures.append("the deleted-from-dev Secret must never be applier-managed")
    for obj in objs:
        if "service-account-secret.yaml" in obj.source and obj.lifecycle == APPLIER:
            failures.append(f"{obj.name}: the service-account template must never be applier-managed")
        if obj.kind == "Job" and "bootstrap" in obj.name and obj.lifecycle == APPLIER:
            failures.append(f"{obj.name}: bootstrap Jobs must be excluded, never applier-managed")

    if failures:
        for failure in failures:
            print(f"FAIL: {failure}", file=sys.stderr)
        return 1
    print(f"OK: {len(objs)} objects, {len(applier)} applier-managed, invariants hold")
    return 0


def main() -> int:
    parser: Final = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="emit the inventory as JSON")
    parser.add_argument("--validate", action="store_true", help="run the inventory invariants and exit")
    parser.add_argument(
        "--check-apply-guard",
        choices=("dev", "prod"),
        help="exit non-zero unless the environment's apply approval guard passes",
    )
    args: Final = parser.parse_args()

    if args.check_apply_guard:
        allowed, message = check_apply_guard(args.check_apply_guard, os.environ)
        print(message, file=sys.stdout if allowed else sys.stderr)
        return 0 if allowed else 1

    if args.validate:
        return validate()

    objs: Final = inventory()
    if args.json:
        print(json.dumps([o.__dict__ for o in objs], indent=2))
        return 0

    for lifecycle in (APPLIER, EXCLUDED, OPERATOR, HISTORICAL):
        print(f"\n== {lifecycle} ==")
        for obj in (o for o in objs if o.lifecycle == lifecycle):
            print(f"{obj.kind}/{obj.name} [{obj.namespace}] <- {obj.source}")
            print(f"    apply: {obj.apply_cmd}")
            print(f"    rule:  {obj.rule}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
