#!/usr/bin/env python3
# ruff: noqa: T201  -- CLI: prints the inventory/apply plan on stdout
"""The one authoritative apply inventory for the OICM layer.

Every object the release path can touch is declared here with an explicit
application lifecycle, so "which objects does a deploy manage" is answered by
this file rather than by memory of what previous releases skipped.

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
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Final

_LAYER_ROOT: Final = Path(__file__).resolve().parents[1]

APPLIER: Final = "applier"
OPERATOR: Final = "operator"
EXCLUDED: Final = "excluded"
HISTORICAL: Final = "historical"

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


def _o(
    kind: str,
    name: str,
    namespace: str,
    lifecycle: str,
    source: str,
    owner: str,
    apply_cmd: str,
    rule: str,
) -> InvObj:
    return InvObj(kind, name, namespace, lifecycle, source, owner, apply_cmd, rule)


def overlay_objs(env: str) -> tuple[tuple[str, str], ...]:
    """Render one overlay with kubectl kustomize and return its (kind, name) pairs."""
    render = subprocess.run(  # fixed argv against the committed tree
        ["kubectl", "kustomize", f"deploy/overlays/{env}"],
        cwd=_LAYER_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    entries: list[tuple[str, str]] = []
    for doc in render.split("\n---\n"):
        kind = None
        name = None
        in_metadata = False
        for line in doc.splitlines():
            if line.startswith("kind:"):
                kind = line.split(":", 1)[1].strip()
            elif line == "metadata:":
                in_metadata = True
            elif in_metadata and line.startswith("  ") and not line.startswith("   "):
                key, _, value = line.strip().partition(":")
                if key == "name":
                    name = value.strip()
                    in_metadata = False
            elif in_metadata and line and not line.startswith(" "):
                in_metadata = False
        if kind and name:
            entries.append((kind, name))
    return tuple(entries)


def inventory() -> tuple[InvObj, ...]:
    """Every managed or explained object, kept in lockstep with the overlay
    renders (asserted by tests) plus the explicit outside-the-overlay group."""

    shared: Final[tuple[InvObj, ...]] = (
        _o(
            "ConfigMap",
            "litellm-hooks",
            "adeo-litellm",
            APPLIER,
            "deploy/base/shared",
            "gateway",
            "kubectl apply -k overlays/<env>",
            "Shared unsuffixed: identical bytes serve both environments, so one apply is correct for both and a dev apply cannot change what prod serves",
        ),
        _o(
            "Secret",
            "litellm-redis-password",
            "adeo-litellm",
            APPLIER,
            "deploy/base/shared",
            "gateway",
            "kubectl apply -k overlays/<env>",
            "Shared unsuffixed; value is committed plaintext (documented debt), an apply is idempotent while the value is unchanged",
        ),
    )

    def env_gateway_objs(env: str) -> tuple[InvObj, ...]:
        suffix: Final = "" if env == "prod" else "-dev"
        objs: list[InvObj] = [
            _o(
                "ConfigMap",
                f"litellm-config{suffix}",
                "adeo-litellm",
                APPLIER,
                f"deploy/overlays/{env}/gateway",
                "gateway",
                f"kubectl apply -k deploy/overlays/{env}",
                "Environment config; full ConfigMap data replacement, parity-tested against the base",
            ),
            _o(
                "ConfigMap",
                f"litellm-rustfs-bootstrap{suffix}",
                "adeo-litellm",
                APPLIER,
                "deploy/base/rustfs (suffix via overlay)",
                "rustfs",
                f"kubectl apply -k deploy/overlays/{env}",
                "Rendered in every overlay apply; content-only ConfigMap, idempotent",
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
            ),
            _o(
                "Service",
                f"litellm-proxy{suffix}",
                "adeo-litellm",
                APPLIER,
                f"deploy/overlays/{env}",
                "gateway",
                f"kubectl apply -k deploy/overlays/{env}",
                "ClusterIP in front of the gateway",
            ),
            _o(
                "PodDisruptionBudget",
                f"litellm-proxy-pdb{suffix}",
                "adeo-litellm",
                APPLIER,
                "deploy/base/gateway (suffix via overlay)",
                "gateway",
                f"kubectl apply -k deploy/overlays/{env}",
                "Gateway PDB",
            ),
            _o(
                "Deployment",
                f"litellm-mcp-broker{suffix}",
                "adeo-litellm",
                APPLIER,
                f"deploy/overlays/{env}/mcp-source-broker",
                "mcp-broker",
                f"kubectl apply -k deploy/overlays/{env}",
                "Two containers: broker control app on gateway bytes + source-link sidecar; digests pinned per environment",
            ),
            _o(
                "Service",
                f"litellm-mcp-broker{suffix}",
                "adeo-litellm",
                APPLIER,
                f"deploy/overlays/{env}/mcp-source-broker",
                "mcp-broker",
                f"kubectl apply -k deploy/overlays/{env}",
                "Broker service exposing control + tunnel ports",
            ),
            _o(
                "NetworkPolicy",
                f"litellm-proxy-metrics{suffix}",
                "adeo-litellm",
                APPLIER,
                "deploy/base/gateway/proxy/service.yaml",
                "gateway",
                f"kubectl apply -k deploy/overlays/{env}",
                "Restricts the unauthenticated metrics port to the monitoring namespace while keeping the API port cluster-internal",
            ),
            _o(
                "NetworkPolicy",
                f"litellm-mcp-broker{suffix}",
                "adeo-litellm",
                APPLIER,
                f"deploy/overlays/{env}/mcp-source-broker",
                "mcp-broker",
                f"kubectl apply -k deploy/overlays/{env}",
                "Broker ingress policy",
            ),
            _o(
                "NetworkPolicy",
                f"litellm-rustfs{'-dev' if env == 'dev' else ''}-source-broker",
                "adeo-litellm",
                APPLIER,
                f"deploy/overlays/{env}",
                "rustfs",
                f"kubectl apply -k deploy/overlays/{env}",
                "Broker to rustfs egress policy",
            ),
            _o(
                "StatefulSet",
                f"rustfs{suffix}",
                "adeo-litellm",
                APPLIER,
                "deploy/base/rustfs (suffix via overlay)",
                "rustfs",
                f"kubectl apply -k deploy/overlays/{env}",
                "Object store; its PVC is data, never pruned by any apply",
            ),
            _o(
                "Service",
                f"rustfs{suffix}",
                "adeo-litellm",
                APPLIER,
                "deploy/base/rustfs (suffix via overlay)",
                "rustfs",
                f"kubectl apply -k deploy/overlays/{env}",
                "RustFS headless service",
            ),
            _o(
                "NetworkPolicy",
                f"rustfs{suffix}",
                "adeo-litellm",
                APPLIER,
                "deploy/base/rustfs (suffix via overlay)",
                "rustfs",
                f"kubectl apply -k deploy/overlays/{env}",
                "RustFS network policy",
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
                    "kubectl apply -k deploy/overlays/prod",
                    "Committed plaintext (documented debt). Deliberately DELETED from the dev overlay so a -dev copy pointing at prod's DB cannot exist",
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
                    f"kubectl apply -k deploy/overlays/{env}",
                    "Committed plaintext. Applying an unchanged value is a no-op; rotating is a runbook action, never part of a release",
                ),
                _o(
                    "Secret",
                    f"litellm-salt-key{suffix}",
                    "adeo-litellm",
                    APPLIER,
                    "deploy/base/gateway/secrets",
                    "gateway",
                    f"kubectl apply -k deploy/overlays/{env}",
                    "Committed plaintext; rotation is a runbook action",
                ),
                _o(
                    "Secret",
                    f"litellm-drain-token{suffix}",
                    "adeo-litellm",
                    APPLIER,
                    "deploy/base/gateway/secrets" if env == "prod" else "deploy/overlays/dev/gateway/drain-token.yaml",
                    "gateway",
                    f"kubectl apply -k deploy/overlays/{env}",
                    "Gateway preStop drain token; committed plaintext with a distinct dev value supplied by the dev overlay patch",
                ),
                _o(
                    "Secret",
                    f"litellm-rustfs-credentials{suffix}",
                    "adeo-litellm",
                    APPLIER,
                    "deploy/base/rustfs",
                    "rustfs",
                    f"kubectl apply -k deploy/overlays/{env}",
                    "Committed plaintext",
                ),
                _o(
                    "Secret",
                    f"litellm-mcp-source-broker{suffix}",
                    "adeo-litellm",
                    APPLIER,
                    f"deploy/overlays/{env}/mcp-source-broker",
                    "mcp-broker",
                    f"kubectl apply -k deploy/overlays/{env}",
                    "Broker pepper + service token; committed plaintext",
                ),
                _o(
                    "Job",
                    f"litellm-rustfs-bootstrap{suffix}",
                    "adeo-litellm",
                    EXCLUDED,
                    "deploy/base/rustfs (rendered by the overlay)",
                    "rustfs",
                    "not applied: separate approval required",
                    "The overlay renders the bootstrap Job, but no environment apply list includes it. Creating it pulls an UNPINNED mc:latest and runs bucket setup; it must be intentionally applied only after approval, not created as a side effect of an overlay apply. To apply: explicit operator decision recorded in the release plan, then kubectl apply -f <rendered job>",
                ),
            )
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
        ),
        _o(
            "Cluster",
            "postgresql",
            "adeo-litellm",
            OPERATOR,
            "deploy/prod/litellm-postgres-cluster.yaml (declaration)",
            "cnpg-operator",
            "never applied by the release path",
            "CNPG owns the live cluster; the YAML documents intent. Recovery is a runbook (spec.bootstrap.recovery rebuilds from a snapshot) and must never be applied casually",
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
        ),
        _o(
            "ConfigMap",
            "litellm-logo",
            "adeo-litellm",
            APPLIER,
            "make litellm-logo output",
            "gateway",
            "make litellm-logo",
            "Created from decor/ images by the make target, not a committed YAML",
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
        ),
    )

    return shared + env_gateway_objs("prod") + env_gateway_objs("dev") + outside_overlay + _historical()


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
        ),
        _o(
            "ManifestSet",
            "deploy/rollback/prod-live-20261201/",
            "adeo-litellm",
            HISTORICAL,
            "deploy/rollback/prod-live-20261201/",
            "rollback",
            "restore only through its rollback.sh, driven by apply-inputs.txt",
            "Historical v1.108.5 configuration restore, superseded by the prod-live-20261221 package. Its apply set is the explicit apply-inputs.txt (28 non-Secret objects), never the directory, because a directory apply feeds manifest.json to kubectl and fails. Credential Secrets are preserve-only: credentials.txt records identity and key names, the stubs in audit-stubs/ are never applied, and the script aborts if a required key is absent. Restores configuration only: no SQL/Redis/RustFS data, no PVCs, no schema undo, no prune, no broker deletion",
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
        ),
        _o(
            "ManifestSet",
            "deploy/rollback/prod-live-20261221/",
            "adeo-litellm",
            HISTORICAL,
            "deploy/rollback/prod-live-20261221/",
            "rollback",
            "restore only through its rollback.sh, driven by apply-inputs.txt",
            "Canonical v1.108.21 configuration restore captured before the jya0-v1.108.33 release. Its apply set is the explicit apply-inputs.txt (28 non-Secret objects), never the directory, because a directory apply feeds manifest.json to kubectl and fails. Credential Secrets are preserve-only: credentials.txt records identity and key names, the stubs in audit-stubs/ are never applied, and the script aborts if a required key is absent. Restores configuration only: no SQL/Redis/RustFS data, no PVCs, no schema undo, no prune, no broker deletion",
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
        ),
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
    args: Final = parser.parse_args()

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
