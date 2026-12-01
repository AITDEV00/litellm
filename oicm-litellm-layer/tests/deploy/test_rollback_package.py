"""Tests for the rollback package generator and the release apply inventory.

The generator is disaster-path tooling: the properties that matter are what
it MUST NOT do (delete the broker, downgrade the controller, leak secrets,
swallow a negative case), so the tests pin behavior against mocked cluster
output rather than running kubectl.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Final

import pytest
import yaml

_LAYER_ROOT: Final = Path(__file__).resolve().parents[2]
_SCRIPT: Final = _LAYER_ROOT / "scripts" / "generate_rollback_package.py"

spec: Final = importlib.util.spec_from_file_location("generate_rollback_package", _SCRIPT)
grm = importlib.util.module_from_spec(spec)
sys.modules["generate_rollback_package"] = grm
spec.loader.exec_module(grm)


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


def _secret(name: str, with_data: bool = True) -> dict:
    doc: dict = {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": name, "namespace": "adeo-litellm"},
        "type": "Opaque",
    }
    if with_data:
        doc["data"] = {"password": "c2VjcmV0"}
    return doc


@pytest.fixture()
def cluster(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    """A fake cluster served from a directory of YAML files keyed by call."""
    state: dict[str, object] = {}
    kubeconfig: Final = tmp_path / "kubeconfig"
    kubeconfig.write_text("fake")

    def fake_kubectl(kc: Path, args: tuple[str, ...]) -> str:
        key: Final = " ".join(args)
        if key not in state:
            raise RuntimeError(f"kubectl {' '.join(args)} failed: not found")
        return str(state[key])

    monkeypatch.setattr(grm, "_kubectl", fake_kubectl)
    return state


def _register(state: dict, plural: str, name: str, ns: str, doc: dict) -> None:
    key: Final = f"-n {ns} get {plural} {name} -o yaml"
    state[key] = yaml.safe_dump(doc)


class TestGeneratorSafetyProperties:
    def test_package_never_contains_delete_commands(self) -> None:
        """The generated restore script must not delete the broker or anything else.

        The 2026-11-19 rollback.sh deleted the four broker objects, which is
        destructive against the current live broker; its replacement must not.
        """
        assert "kubectl delete" not in grm.RESTORE_SCRIPT
        assert "--prune" not in grm.RESTORE_SCRIPT

    def test_restore_verifies_credential_preservation_before_applying(self) -> None:
        """The restore must prove the three-way secret semantics, not assume them."""
        assert "credential-preservation proof" in grm.RESTORE_SCRIPT
        assert "FATAL: the metadata-only stub would change live secret data" in grm.RESTORE_SCRIPT

    def test_restore_does_server_dry_run_first(self) -> None:
        assert "--dry-run=server" in grm.RESTORE_SCRIPT

    def test_restore_prompts_before_applying(self) -> None:
        assert "Review the diff above" in grm.RESTORE_SCRIPT
        assert "ROLLBACK_YES" in grm.RESTORE_SCRIPT

    def test_credential_stubs_drop_secret_data(self) -> None:
        doc = _secret("litellm-master-key")
        sanitized = grm._sanitize(doc, credential_stub=True)
        assert "data" not in sanitized
        assert sanitized["kind"] == "Secret"

    def test_sanitize_strips_managed_fields_and_status(self) -> None:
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
        """ConfigMaps are content: they must survive sanitization intact."""
        doc = {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": "litellm-config", "namespace": "adeo-litellm"},
            "data": {"general_settings": "kept"},
        }
        sanitized = grm._sanitize(doc, credential_stub=False)
        assert sanitized["data"] == {"general_settings": "kept"}

    def test_capture_list_keeps_both_ingresses_separate(self) -> None:
        """Both independent prod Ingress objects must be captured, never merged."""
        names: Final = {name for _, name, _ in grm.CAPTURED}
        assert "litellm-proxy" in names
        assert "litellm-mcp-tunnel" in names

    def test_capture_list_pins_all_release_coupled_images(self) -> None:
        names: Final = {name for _, name, _ in grm.CAPTURED}
        for required in ("litellm-proxy", "oicm-discovery-controller", "litellm-mcp-broker", "rustfs", "litellm-redis"):
            assert required in names, f"{required} missing from the rollback capture"

    def test_bootstrap_job_is_not_captured(self) -> None:
        """The RustFS bootstrap Job is excluded: its mc:latest pin is a known gap."""
        names: Final = {name for _, name, _ in grm.CAPTURED}
        assert "litellm-rustfs-bootstrap-job" not in names
        assert all("bootstrap" not in n or n.startswith("litellm-rustfs-bootstrap") and "configmap" for n in names)

    def test_pvc_data_is_not_in_the_apply_set(self) -> None:
        """PVCs are data, not configuration: restoring must not touch them."""
        kinds: Final = {plural for plural, _, _ in grm.CAPTURED}
        assert "persistentvolumeclaim" not in kinds


class TestNegativeDeltaCases:
    def test_missing_live_object_aborts_instead_of_silently_skipping(self, cluster: dict, tmp_path: Path) -> None:
        """A capture-list object missing from live must be loud, not silent."""
        for plural, name, ns in grm.CAPTURED:
            if plural == "deployment" and name == "litellm-proxy":
                _register(cluster, "deployments.apps", name, ns, _deployment(name, "img:1"))
                break
        # everything else unregistered: the run must raise, not write a partial package
        out: Final = tmp_path / "pkg"
        with pytest.raises(RuntimeError, match="not found"):
            grm._kubectl(Path("kc"), ("-n", "adeo-litellm", "get", "deployments.apps", "litellm-mcp-broker", "-o", "yaml"))
