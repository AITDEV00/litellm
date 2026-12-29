"""Supplemental structural tests for the rollback package generator.

Behavioral coverage lives in `test_rollback_restore_behavior.py`, which runs the
actual generated `rollback.sh` under bash with a faithful kubectl fake. This file
keeps the cheap structural checks: the capture list, sanitization, credential
specs, and the shape and integrity of the committed package.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Final

import pytest
import yaml

_LAYER_ROOT: Final = Path(__file__).resolve().parents[2]
_SCRIPT: Final = _LAYER_ROOT / "scripts" / "generate_rollback_package.py"
_PACKAGE: Final = _LAYER_ROOT / "deploy" / "rollback" / "prod-live-20261229b"
_HISTORICAL_PACKAGE: Final = _LAYER_ROOT / "deploy" / "rollback" / "prod-live-20261221"

spec: Final = importlib.util.spec_from_file_location("generate_rollback_package", _SCRIPT)
grm = importlib.util.module_from_spec(spec)
sys.modules["generate_rollback_package"] = grm
spec.loader.exec_module(grm)


def _identities(package: Path) -> set[tuple[str, str, str]]:
    return {
        (doc["kind"], doc["metadata"]["name"], doc["metadata"].get("namespace", ""))
        for _, doc in grm.load_package(package)
    }


def _deployment(name: str, image: str) -> dict:
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": name, "namespace": "adeo-litellm"},
        "spec": {
            "replicas": 2,
            "template": {
                "metadata": {"labels": {"app": name}},
                "spec": {"containers": [{"name": "litellm", "image": image}]},
            },
        },
    }


def _secret(name: str) -> dict:
    return {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": name, "namespace": "adeo-litellm"},
        "type": "Opaque",
        "data": {"password": "c2VjcmV0"},
    }


class TestCaptureList:
    def test_both_ingresses_are_captured_separately(self) -> None:
        keys: Final = {(plural, name) for plural, name, _ in grm.CAPTURED}
        assert ("ingress", "litellm-proxy") in keys
        assert ("ingress", "litellm-mcp-tunnel") in keys

    def test_every_release_coupled_workload_is_captured(self) -> None:
        keys: Final = {(plural, name) for plural, name, _ in grm.CAPTURED}
        for required in (
            ("deployment", "litellm-proxy"),
            ("deployment", "oicm-discovery-controller"),
            ("deployment", "litellm-mcp-broker"),
            ("statefulset", "rustfs"),
            ("statefulset", "litellm-redis"),
            ("configmap", "litellm-redis-config"),
            ("cluster", "adeo-litellm-postgres"),
        ):
            assert required in keys, f"{required} missing from the rollback capture"

    def test_controller_rbac_is_captured_in_its_own_namespace(self) -> None:
        entries: Final = {(plural, name): ns for plural, name, ns in grm.CAPTURED}
        assert entries[("serviceaccount", "oicm-discovery-controller")] == "adeo-litellm"
        assert entries[("role", "oicm-discovery-controller")] == "adeo"
        assert entries[("rolebinding", "oicm-discovery-controller")] == "adeo"

    def test_shared_namespace_objects_are_captured(self) -> None:
        entries: Final = {(plural, name): ns for plural, name, ns in grm.CAPTURED}
        assert entries[("networkpolicy", "allow-all-from-adeo-litellm")] == "adeo"
        assert entries[("statefulset", "litellm-redis")] == "redis"
        assert entries[("service", "litellm-redis")] == "redis"
        assert entries[("configmap", "litellm-redis-config")] == "redis"
        assert entries[("cluster", "adeo-litellm-postgres")] == "adeo-litellm"

    def test_janitor_objects_are_captured(self) -> None:
        keys: Final = {(plural, name) for plural, name, _ in grm.CAPTURED}
        assert ("cronjob", "spend-logs-janitor-prod") in keys
        assert ("configmap", "spend-logs-janitor-scripts-prod") in keys

    def test_bootstrap_job_is_not_captured(self) -> None:
        """The bootstrap Job is outside the apply path and approval-gated; restore must not create it."""
        assert not any(plural == "job" for plural, _, _ in grm.CAPTURED)

    def test_pvc_data_is_not_captured(self) -> None:
        assert not any(plural in ("persistentvolumeclaim", "pvc") for plural, _, _ in grm.CAPTURED)

    def test_operator_owned_secrets_are_not_captured(self) -> None:
        names: Final = {name for plural, name, _ in grm.CAPTURED if plural == "secret"}
        assert "litellm-ecouncil-ae-tls" not in names
        assert "litellm-microsoft-sso-prod" not in names


class TestSanitization:
    def test_credential_stub_drops_secret_data(self) -> None:
        sanitized = grm._sanitize(_secret("litellm-master-key"), credential_stub=True)
        assert "data" not in sanitized
        assert "stringData" not in sanitized
        assert sanitized["kind"] == "Secret"

    def test_sanitize_strips_server_noise(self) -> None:
        doc = _deployment("litellm-proxy", "img:1")
        doc["metadata"]["managedFields"] = [{"manager": "kubectl"}]
        doc["metadata"]["annotations"] = {
            "kubectl.kubernetes.io/last-applied-configuration": "{}",
            "kubectl.kubernetes.io/restartedAt": "2026-11-19T13:07:16+04:00",
        }
        doc["status"] = {"readyReplicas": 2}
        sanitized = grm._sanitize(doc, credential_stub=False)
        assert "managedFields" not in sanitized["metadata"]
        assert "status" not in sanitized
        assert "annotations" not in sanitized["metadata"]
        assert sanitized["spec"]["replicas"] == 2

    def test_non_credential_objects_keep_their_data(self) -> None:
        doc = {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": "litellm-config", "namespace": "adeo-litellm"},
            "data": {"general_settings": "kept"},
        }
        assert grm._sanitize(doc, credential_stub=False)["data"] == {"general_settings": "kept"}

    def test_redis_configmap_keeps_redis_conf_without_metadata_noise(self) -> None:
        doc = {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {
                "name": "litellm-redis-config",
                "namespace": "redis",
                "annotations": {"kubectl.kubernetes.io/last-applied-configuration": "{}"},
                "resourceVersion": "12",
            },
            "data": {"redis.conf": "maxmemory 512mb\n"},
        }
        sanitized = grm._sanitize(doc, credential_stub=False)
        assert sanitized["data"] == {"redis.conf": "maxmemory 512mb\n"}
        assert "annotations" not in sanitized["metadata"]
        assert "resourceVersion" not in sanitized["metadata"]

    def test_sanitize_cnpg_cluster_strips_status_managed_fields_annotations_and_secret_refs(self) -> None:
        doc = {
            "apiVersion": "postgresql.cnpg.io/v1",
            "kind": "Cluster",
            "metadata": {
                "name": "adeo-litellm-postgres",
                "namespace": "adeo-litellm",
                "managedFields": [{"manager": "helm"}],
                "annotations": {
                    "kubectl.kubernetes.io/last-applied-configuration": "{}",
                    "cnpg.io/cluster": "runtime",
                },
            },
            "spec": {
                "instances": 1,
                "postgresql": {"parameters": {"max_connections": "200"}},
            },
            "status": {
                "phase": "Cluster in healthy state",
                "secretsResourceVersion": {"applicationSecretVersion": "1"},
                "certificates": {"serverTLSSecret": "adeo-litellm-postgres-server"},
            },
        }
        sanitized = grm._sanitize(doc, credential_stub=False)
        assert "status" not in sanitized
        assert "managedFields" not in sanitized["metadata"]
        assert "annotations" not in sanitized["metadata"]
        assert sanitized["spec"] == {
            "instances": 1,
            "postgresql": {"parameters": {"max_connections": "200"}},
        }
        dumped: Final = yaml.safe_dump(sanitized)
        assert "secretsResourceVersion" not in dumped
        assert "adeo-litellm-postgres-server" not in dumped
        assert "password" not in dumped

    def test_sanitize_does_not_mutate_the_captured_document(self) -> None:
        doc = _deployment("litellm-proxy", "img:1")
        doc["status"] = {"readyReplicas": 1}
        grm._sanitize(doc, credential_stub=False)
        assert doc["status"] == {"readyReplicas": 1}


class TestImageSelection:
    def test_container_images_are_keyed_by_name_not_order(self) -> None:
        doc = {
            "kind": "Deployment",
            "metadata": {"name": "litellm-mcp-broker"},
            "spec": {
                "template": {
                    "spec": {
                        "containers": [
                            {"name": "source-link", "image": "side:1"},
                            {"name": "broker", "image": "brk:1"},
                        ]
                    }
                }
            },
        }
        images: Final = grm.container_images(doc)
        assert images["broker"] == "brk:1"
        assert images["source-link"] == "side:1"

    def test_workload_images_are_restricted_to_checked_containers(self) -> None:
        doc = {
            "kind": "Deployment",
            "metadata": {"name": "litellm-mcp-broker"},
            "spec": {
                "template": {
                    "spec": {
                        "containers": [
                            {"name": "broker", "image": "brk:1"},
                            {"name": "unrelated-sidecar", "image": "x:1"},
                        ]
                    }
                }
            },
        }
        assert grm.workload_images(doc) == {"broker": "brk:1"}

    def test_no_workload_image_selection_by_container_zero(self) -> None:
        """The old defect selected containers[0]; a coupled workload must never do that."""
        assert "containers[0].image" not in _SCRIPT.read_text()


class TestPackageShape:
    def test_metadata_files_are_never_apply_inputs(self) -> None:
        names: Final = {p.name for p in grm.apply_inputs(_PACKAGE)}
        assert not (names & grm.PACKAGE_METADATA_FILES)

    def test_apply_inputs_are_all_yaml(self) -> None:
        assert all(p.suffix in (".yaml", ".yml") for p in grm.apply_inputs(_PACKAGE))

    def test_audit_stub_directory_is_outside_the_apply_set(self) -> None:
        assert not any(p.parent.name == grm.AUDIT_STUBS_DIRNAME for p in grm.apply_inputs(_PACKAGE))

    def test_package_has_every_generated_file(self) -> None:
        for name in (
            "README.md",
            "SHA256SUMS",
            "apply-inputs.txt",
            "credentials.txt",
            "required-objects.txt",
            "expected-images.txt",
            "release-created.txt",
            "manifest.json",
            "rollback.sh",
        ):
            assert (_PACKAGE / name).is_file(), f"{name} missing from the package"

    def test_manifest_records_provenance_and_context(self) -> None:
        manifest: Final = json.loads((_PACKAGE / "manifest.json").read_text())
        assert manifest["expected_context"] == grm.EXPECTED_CONTEXT
        assert manifest["release_preceding"] == "jya0-v1.108.34-prod"
        assert manifest["baseline_gateway_tag"] == "jya0-v1.108.34-prod"
        assert manifest["captured_at_utc"]

    def test_release_created_redis_objects_are_listed_but_not_apply_inputs(self) -> None:
        listed: Final = {line for line in (_PACKAGE / "release-created.txt").read_text().splitlines() if line.strip()}
        apply_names: Final = {p.name for p in grm.apply_inputs(_PACKAGE)}
        assert "release-created.txt" not in apply_names
        expected: Final = {
            f"{obj.kind}|{obj.name}|{obj.namespace}" for obj in grm.release_created_objects()
        }
        assert listed == expected
        manifest: Final = json.loads((_PACKAGE / "manifest.json").read_text())
        manifest_objects: Final = {
            f"{entry['kind']}|{entry['name']}|{entry['namespace']}"
            for entry in manifest["release_created_post_release"]
        }
        assert manifest_objects == expected

    def test_captured_apply_set_includes_cnpg_cluster_and_redis_configmap(self) -> None:
        identities: Final = _identities(_PACKAGE)
        assert ("Cluster", "adeo-litellm-postgres", "adeo-litellm") in identities
        assert ("ConfigMap", "litellm-redis-config", "redis") in identities

    def test_release_created_objects_are_absent_from_the_pre_release_package(self) -> None:
        identities: Final = _identities(_PACKAGE)
        for obj in grm.release_created_objects():
            assert (obj.kind, obj.name, obj.namespace) not in identities

    def test_manifest_credentials_are_identity_and_keys_only(self) -> None:
        manifest: Final = json.loads((_PACKAGE / "manifest.json").read_text())
        for entry in manifest["credentials_preserve_only"]:
            assert set(entry) == {"name", "namespace", "required_keys"}
            assert entry["required_keys"]

    def test_sha256sums_covers_every_file_but_itself(self) -> None:
        listed: Final = {
            line.split("  ", 1)[1] for line in (_PACKAGE / "SHA256SUMS").read_text().splitlines() if line.strip()
        }
        actual: Final = {p.name for p in _PACKAGE.iterdir() if p.is_file() and p.name != "SHA256SUMS"}
        assert listed == actual

    def test_sha256sums_hashes_are_current(self) -> None:
        for line in (_PACKAGE / "SHA256SUMS").read_text().splitlines():
            if not line.strip():
                continue
            digest, name = line.split("  ", 1)
            assert grm._sha256((_PACKAGE / name).read_text()) == digest, f"{name} hash is stale"

    def test_apply_inputs_file_matches_the_directory(self) -> None:
        listed: Final = {line for line in (_PACKAGE / "apply-inputs.txt").read_text().splitlines() if line.strip()}
        actual: Final = {p.name for p in grm.apply_inputs(_PACKAGE)}
        assert listed == actual

    def test_required_objects_file_matches_the_apply_inputs(self) -> None:
        listed: Final = {line for line in (_PACKAGE / "required-objects.txt").read_text().splitlines() if line.strip()}
        docs: Final = grm.load_package(_PACKAGE)
        expected: Final = {
            f"{doc['kind']}|{doc['metadata']['name']}|{doc['metadata'].get('namespace', '')}" for _, doc in docs
        }
        assert listed == expected

    def test_load_package_rejects_a_secret_in_the_apply_set(self, tmp_path: Path) -> None:
        pkg: Final = tmp_path / "pkg"
        pkg.mkdir()
        (pkg / "secret_x.yaml").write_text(yaml.safe_dump(_secret("some-credential")))
        with pytest.raises(ValueError, match="preserve-only"):
            grm.load_package(pkg)


class TestCredentialSpecs:
    def test_every_declared_key_is_a_real_key_shape(self) -> None:
        for spec_entry in grm.CREDENTIAL_SETS:
            assert spec_entry.name and spec_entry.namespace and spec_entry.required_keys
            assert all(key and " " not in key for key in spec_entry.required_keys)

    def test_db_credentials_requires_the_assembled_url(self) -> None:
        """The committed Secret carries DATABASE_URL, not a username/password pair."""
        specs: Final = {(spec_entry.name, spec_entry.namespace): spec_entry for spec_entry in grm.CREDENTIAL_SETS}
        assert specs[("litellm-db-credentials", "adeo-litellm")].required_keys == ("DATABASE_URL",)

    def test_broker_credential_requires_both_pepper_and_token(self) -> None:
        specs: Final = {(spec_entry.name, spec_entry.namespace): spec_entry for spec_entry in grm.CREDENTIAL_SETS}
        assert set(specs[("litellm-mcp-source-broker", "adeo-litellm")].required_keys) == {"pepper", "service-token"}

    def test_redis_namespace_password_secret_is_preserve_only(self) -> None:
        specs: Final = {(spec_entry.name, spec_entry.namespace): spec_entry for spec_entry in grm.CREDENTIAL_SETS}
        assert specs[("litellm-redis-password", "redis")].required_keys == ("password",)
        assert specs[("litellm-redis-password", "adeo-litellm")].required_keys == ("password",)
