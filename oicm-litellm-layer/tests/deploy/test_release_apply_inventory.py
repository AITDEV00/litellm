"""Tests for the release apply inventory: one documented lifecycle rule per object."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from typing import Final

import pytest
import yaml
from tests.deploy.helpers import render_overlay

_LAYER_ROOT: Final = Path(__file__).resolve().parents[2]
_SCRIPT: Final = _LAYER_ROOT / "scripts" / "release_apply_inventory.py"

spec: Final = importlib.util.spec_from_file_location("release_apply_inventory", _SCRIPT)
inv = importlib.util.module_from_spec(spec)
sys.modules["release_apply_inventory"] = inv
spec.loader.exec_module(inv)


@pytest.fixture(scope="module")
def objects() -> tuple:
    return inv.inventory()


@pytest.fixture(scope="module")
def rendered_overlays() -> dict[str, set[tuple[str, str]]]:
    return {env: set(inv.overlay_objs(env)) for env in ("prod", "dev")}


class TestInventoryStructure:
    def test_every_object_has_all_fields(self, objects: tuple) -> None:
        for obj in objects:
            assert obj.kind and obj.name and obj.namespace
            assert obj.lifecycle in (inv.APPLIER, inv.OPERATOR, inv.EXCLUDED, inv.HISTORICAL)
            assert obj.source and obj.owner and obj.apply_cmd and obj.rule
            assert obj.approval in (inv.APPROVAL_NONE, inv.PROD_APPROVAL_REQUIRED)

    def test_no_duplicate_identities(self, objects: tuple) -> None:
        seen: set[tuple[str, str, str]] = set()
        for obj in objects:
            key = (obj.kind, obj.name, obj.namespace)
            assert key not in seen, f"duplicate {key}"
            seen.add(key)

    def test_validate_exits_zero(self, objects: tuple, capsys: pytest.CaptureFixture) -> None:
        assert inv.validate() == 0

    def test_every_rule_explains_its_lifecycle(self, objects: tuple) -> None:
        """An exclusion cannot just say 'skipped before'; it must state why and the path to change it."""
        for obj in objects:
            if obj.lifecycle == inv.EXCLUDED:
                assert len(obj.rule) > 40, f"{obj.name}: excluded without a substantive reason"

    def test_inventory_is_derived_not_hardcoded_count(self) -> None:
        """The count changes with the renders; the invariant is the members, not a number."""
        objs = inv.inventory()
        kinds = {f"{o.kind}/{o.name}" for o in objs}
        for required in (
            "Deployment/litellm-proxy",
            "Deployment/litellm-proxy-dev",
            "Deployment/litellm-mcp-broker",
            "Deployment/oicm-discovery-controller",
            "Ingress/litellm-mcp-tunnel",
            "Ingress/litellm-proxy",
            "StatefulSet/rustfs",
            "StatefulSet/rustfs-dev",
        ):
            assert required in kinds, f"{required} missing"


class TestRenderedOverlayDerivation:
    @pytest.mark.parametrize("env", ("prod", "dev"))
    def test_every_rendered_object_is_inventoried(
        self, env: str, objects: tuple, rendered_overlays: dict[str, set[tuple[str, str]]]
    ) -> None:
        inventoried = {(obj.kind, obj.name) for obj in objects}
        uninventoried = sorted(rendered_overlays[env] - inventoried)
        assert not uninventoried, f"{env} overlay renders objects missing from the inventory: {uninventoried}"

    @pytest.mark.parametrize("env", ("prod", "dev"))
    def test_every_overlay_sourced_inventory_object_renders(
        self, env: str, objects: tuple, rendered_overlays: dict[str, set[tuple[str, str]]]
    ) -> None:
        marker = f"deploy/overlays/{env}/"
        overlay_sourced = {
            (obj.kind, obj.name) for obj in objects if marker in obj.source and obj.lifecycle == inv.APPLIER
        }
        missing = sorted(overlay_sourced - rendered_overlays[env])
        assert not missing, f"inventory objects sourced from {marker} are not rendered: {missing}"

    @pytest.mark.parametrize("env", ("prod", "dev"))
    def test_default_render_excludes_all_excluded_objects(
        self, env: str, objects: tuple, rendered_overlays: dict[str, set[tuple[str, str]]]
    ) -> None:
        """A default overlay render must not contain any apply-excluded object."""
        excluded = {(obj.kind, obj.name) for obj in objects if obj.lifecycle == inv.EXCLUDED}
        leaked = sorted(excluded & rendered_overlays[env])
        assert not leaked, f"{env} default render contains apply-excluded objects: {leaked}"

    def test_every_inventory_source_exists(self, objects: tuple) -> None:
        missing: list[str] = []
        for obj in objects:
            token = obj.source.split(" ", 1)[0]
            if not token.startswith("deploy/"):
                continue
            paths = tuple(_LAYER_ROOT.glob(token)) if "*" in token else (_LAYER_ROOT / token,)
            if not any(path.exists() for path in paths):
                missing.append(f"{obj.kind}/{obj.name}: {obj.source}")
        assert not missing, f"inventory references missing source paths: {missing}"

    def test_servicemonitor_inventory_matches_manifest_names(self, objects: tuple) -> None:
        monitors = tuple(obj for obj in objects if obj.kind == "ServiceMonitor")
        assert monitors, "both ServiceMonitors must be inventoried"
        for obj in monitors:
            document = yaml.safe_load((_LAYER_ROOT / obj.source).read_text())
            assert document["metadata"]["name"] == obj.name, f"inventory name {obj.name!r} does not match {obj.source}"


class TestForbiddenRules:
    def test_service_account_template_is_never_applier_managed(self, objects: tuple) -> None:
        for obj in objects:
            if "service-account-secret.yaml" in obj.source:
                assert obj.lifecycle != inv.APPLIER, f"{obj.name}: the REPLACE_ME template must never be applied"

    def test_bootstrap_jobs_are_excluded(self, objects: tuple) -> None:
        bootstrap_jobs = [obj for obj in objects if obj.kind == "Job" and "bootstrap" in obj.name]
        assert bootstrap_jobs, "the rustfs bootstrap Jobs must stay inventoried"
        for obj in bootstrap_jobs:
            assert obj.lifecycle == inv.EXCLUDED
            assert "approval" in obj.rule.lower()
            assert "rustfs-bootstrap" in obj.source
            assert obj.apply_cmd.startswith("not applied by default")
            assert "scripts/guarded_apply.py" in obj.apply_cmd and "--target bootstrap" in obj.apply_cmd

    def test_deleted_dev_db_secret_is_never_applier_managed(self, objects: tuple) -> None:
        for obj in objects:
            if obj.name == "litellm-db-credentials-dev":
                assert obj.lifecycle != inv.APPLIER

    def test_shared_objects_declare_their_sharing_effect(self, objects: tuple) -> None:
        """Shared content sources and their isolated dev copies must state the effect."""
        shared = [obj for obj in objects if obj.name in ("litellm-hooks", "litellm-redis-password")]
        dev_shared = [
            obj
            for obj in objects
            if obj.name in ("litellm-hooks-dev", "litellm-redis-password-dev")
        ]
        assert shared and dev_shared
        for obj in shared:
            assert "shared" in obj.rule.lower()
            assert "isolated" in obj.rule.lower()
        for obj in dev_shared:
            assert "shared" in obj.rule.lower()
            assert "isolated" in obj.rule.lower()
            assert "prod" in obj.rule.lower()
        assert {obj.name for obj in shared}.isdisjoint({obj.name for obj in dev_shared})

    def test_every_object_declares_valid_environment_ownership(self, objects: tuple) -> None:
        ownership = {obj.environment for obj in objects}
        assert ownership <= {inv.ENV_PROD, inv.ENV_DEV, inv.ENV_SHARED}
        assert ownership == {inv.ENV_PROD, inv.ENV_DEV, inv.ENV_SHARED}

    def test_applier_approval_follows_environment_ownership_exhaustively(self, objects: tuple) -> None:
        """Every applier row's approval metadata is derived from its explicit ownership."""
        prod_affecting = tuple(o for o in objects if o.lifecycle == inv.APPLIER and o.environment != inv.ENV_DEV)
        dev_only = tuple(o for o in objects if o.lifecycle == inv.APPLIER and o.environment == inv.ENV_DEV)
        assert prod_affecting and dev_only
        for obj in prod_affecting:
            assert obj.environment in (inv.ENV_PROD, inv.ENV_SHARED)
            assert obj.approval == inv.PROD_APPROVAL_REQUIRED, (
                f"{obj.kind}/{obj.name} ({obj.environment}) must declare the explicit prod approval requirement"
            )
        for obj in dev_only:
            assert obj.approval == inv.APPROVAL_NONE, (
                f"{obj.kind}/{obj.name} is dev-only and must not carry the prod gate"
            )
        for obj in objects:
            if obj.environment == inv.ENV_DEV:
                assert obj.approval == inv.APPROVAL_NONE, (
                    f"{obj.kind}/{obj.name} is dev-owned and must not carry prod approval metadata"
                )

    def test_shared_logo_is_explicitly_shared_and_prod_gated(self, objects: tuple) -> None:
        logo = next(o for o in objects if o.kind == "ConfigMap" and o.name == "litellm-logo")
        assert logo.environment == inv.ENV_SHARED
        assert logo.approval == inv.PROD_APPROVAL_REQUIRED

    @pytest.mark.parametrize("env", ("prod", "dev"))
    def test_rendered_overlay_objects_carry_matching_environment(
        self, env: str, objects: tuple, rendered_overlays: dict[str, set[tuple[str, str]]]
    ) -> None:
        expected = inv.ENV_PROD if env == "prod" else inv.ENV_DEV
        by_identity = {(o.kind, o.name): o for o in objects}
        mismatches = sorted(
            f"{kind}/{name}: {by_identity[(kind, name)].environment}"
            for kind, name in rendered_overlays[env]
            if by_identity[(kind, name)].environment != expected
        )
        assert not mismatches, f"{env} overlay rows must be {expected}-owned: {mismatches}"

    @pytest.mark.parametrize("env", ("prod", "dev"))
    def test_overlay_objs_matches_yaml_parsed_render(self, env: str) -> None:
        parsed: Final = {
            (str(doc["kind"]), str(doc["metadata"]["name"])) for doc in render_overlay(env) if doc.get("kind")
        }
        assert set(inv.overlay_objs(env)) == parsed

    def test_apply_guard_requires_explicit_prod_approval(self) -> None:
        allowed, message = inv.check_apply_guard("prod", {})
        assert not allowed
        assert "approval" in message.lower()

        allowed, message = inv.check_apply_guard("prod", {inv.PROD_APPROVAL_ENV: inv.PROD_APPROVAL_VALUE})
        assert not allowed, "approval without a reference must not pass"
        assert inv.PROD_APPROVAL_REFERENCE_ENV in message

        allowed, _message = inv.check_apply_guard(
            "prod",
            {
                inv.PROD_APPROVAL_ENV: inv.PROD_APPROVAL_VALUE,
                inv.PROD_APPROVAL_REFERENCE_ENV: "change-123",
            },
        )
        assert allowed

        allowed, _message = inv.check_apply_guard("dev", {})
        assert allowed

    def test_apply_guard_cli_blocks_unapproved_prod(self) -> None:
        clean_env: Final = {
            key: value
            for key, value in os.environ.items()
            if key not in (inv.PROD_APPROVAL_ENV, inv.PROD_APPROVAL_REFERENCE_ENV)
        }
        result = subprocess.run(
            [sys.executable, str(_SCRIPT), "--check-apply-guard", "prod"],
            env=clean_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 1
        assert "approval" in result.stderr.lower()

        approved = subprocess.run(
            [sys.executable, str(_SCRIPT), "--check-apply-guard", "prod"],
            env={
                **os.environ,
                inv.PROD_APPROVAL_ENV: inv.PROD_APPROVAL_VALUE,
                inv.PROD_APPROVAL_REFERENCE_ENV: "change-123",
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert approved.returncode == 0
        assert "change-123" in approved.stdout

    def test_tunnel_ingress_stays_separate_from_the_gateway_ingress(self, objects: tuple) -> None:
        tunnel = next(o for o in objects if o.kind == "Ingress" and o.name == "litellm-mcp-tunnel")
        gateway = next(o for o in objects if o.kind == "Ingress" and o.name == "litellm-proxy")
        assert tunnel.source != gateway.source
        assert "never move its annotations" in tunnel.rule or "separate" in tunnel.rule.lower()

    def test_old_rollback_sets_are_historical_not_applier(self, objects: tuple) -> None:
        historical = [o for o in objects if o.lifecycle == inv.HISTORICAL]
        assert any("20261119" in o.name for o in historical)
        assert any("prod-live-20261201" in o.name for o in historical)
        assert any("prod-live-20261221" in o.name for o in historical)
        for obj in historical:
            assert obj.lifecycle != inv.APPLIER
            # Every historical set is restore-only or audit-only: never a deploy prep.
            lowered = obj.apply_cmd.lower()
            assert "restore only" in lowered or "never applied" in lowered, obj.apply_cmd
            assert "kubectl apply -k" not in obj.apply_cmd

    def test_canonical_rollback_is_restore_only_and_preserve_only(self, objects: tuple) -> None:
        canonical = next(o for o in objects if o.name.rstrip("/").endswith("prod-live-20261229b"))
        assert canonical.lifecycle == inv.HISTORICAL
        assert "apply-inputs.txt" in canonical.apply_cmd
        assert "preserve-only" in canonical.rule
        assert "no prune" in canonical.rule.lower() or "prune" in canonical.rule.lower()
        assert "no schema undo" in canonical.rule or "schema" in canonical.rule.lower()

    def test_audit_stub_directory_is_never_applied(self, objects: tuple) -> None:
        stubs = next(o for o in objects if "audit-stubs" in o.name)
        assert stubs.lifecycle == inv.HISTORICAL
        assert "never applied" in stubs.apply_cmd
        assert "Metadata-only" in stubs.rule or "no data" in stubs.rule.lower()
