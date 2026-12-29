"""Tests for the controller's LITELLM_ADMIN_KEY resolution.

The key must come from LITELLM_ADMIN_KEY when set (in-cluster the Deployment
injects it via secretKeyRef), and otherwise fall back to the single source of
truth in deploy/base/gateway/secrets/litellm-master-key.yaml so local runs match
production.
"""

import importlib
import sys
from pathlib import Path

import pytest

_CONTROLLER_SRC = Path(__file__).parents[2] / "controller"
if str(_CONTROLLER_SRC.parent) not in sys.path:
    sys.path.insert(0, str(_CONTROLLER_SRC.parent))


def _reload_config_with_env(monkeypatch, env_value=None):
    if env_value is None:
        monkeypatch.delenv("LITELLM_ADMIN_KEY", raising=False)
    else:
        monkeypatch.setenv("LITELLM_ADMIN_KEY", env_value)
    # Re-import so module-level os.getenv runs under the patched env.
    module = importlib.import_module("controller.config")
    return importlib.reload(module)


@pytest.fixture(autouse=True)
def _restore_controller_config():
    """Reload config from the restored env after each test.

    Tests reload ``controller.config`` under a patched environment, and a
    monkeypatch teardown restores only ``os.environ``, not the module globals.
    Without this reload the last patched NAMESPACE/IMPORT_NAMESPACES/CLUSTER_NAME
    would leak into later test modules through class-level defaults.
    """
    yield
    importlib.reload(importlib.import_module("controller.config"))


def _manifest_master_key() -> str:
    """The master key the prod manifest declares, read the same way the config does."""
    import yaml

    manifest = (
        Path(__file__).parents[2]
        / "deploy"
        / "base"
        / "gateway"
        / "secrets"
        / "litellm-master-key.yaml"
    )
    for document in yaml.safe_load_all(manifest.read_text(encoding="utf-8")):
        if isinstance(document, dict) and (document.get("metadata") or {}).get("name") == "litellm-master-key":
            value = (document.get("stringData") or {}).get("master-key")
            assert isinstance(value, str) and value.strip()
            return value.strip()
    raise AssertionError("the prod manifest no longer declares a litellm-master-key Secret")


def test_admin_key_defaults_to_manifest_value(monkeypatch):
    config = _reload_config_with_env(monkeypatch)
    assert config.LITELLM_ADMIN_KEY == _manifest_master_key()


def test_admin_key_env_overrides_manifest(monkeypatch):
    config = _reload_config_with_env(monkeypatch, env_value="sk-custom")
    assert config.LITELLM_ADMIN_KEY == "sk-custom"


def test_master_key_from_manifest_reads_prod_manifest():
    import controller.config as config

    value = config._master_key_from_manifest()
    assert value == _manifest_master_key()

class TestClusterName:
    """CLUSTER_NAME is required, not defaulted.

    A model's cluster is what answers "Abu Dhabi or Al Ain" and is how a
    consumer finds the right source heartbeat. A guessed value would be a wrong
    answer that looks authoritative, so a missing one must fail at startup.
    """

    def test_missing_cluster_name_fails_at_import(self, monkeypatch):
        """The failure is at startup, which is the only place it is noticed."""
        monkeypatch.delenv("CLUSTER_NAME", raising=False)

        with pytest.raises(RuntimeError, match="CLUSTER_NAME is not set"):
            importlib.reload(importlib.import_module("controller.config"))

    def test_blank_cluster_name_fails_at_import(self, monkeypatch):
        monkeypatch.setenv("CLUSTER_NAME", "   ")

        with pytest.raises(RuntimeError, match="CLUSTER_NAME is not set"):
            importlib.reload(importlib.import_module("controller.config"))

    def test_present_cluster_name_is_used(self, monkeypatch):
        monkeypatch.setenv("CLUSTER_NAME", "abudhabi")
        config = importlib.reload(importlib.import_module("controller.config"))

        assert config._cluster_name() == "abudhabi"


class TestImportNamespaces:
    """IMPORT_NAMESPACES is a comma-separated list, defaulting to WATCH_NAMESPACE."""

    def test_defaults_to_watch_namespace(self, monkeypatch):
        monkeypatch.setenv("WATCH_NAMESPACE", "adeo")
        monkeypatch.delenv("IMPORT_NAMESPACES", raising=False)
        config = importlib.reload(importlib.import_module("controller.config"))
        assert config.NAMESPACE == "adeo"
        assert config.IMPORT_NAMESPACES == ("adeo",)

    def test_parses_comma_separated_namespaces_and_deduplicates(self, monkeypatch):
        monkeypatch.setenv("WATCH_NAMESPACE", "adeo")
        monkeypatch.setenv("IMPORT_NAMESPACES", " adeo, e2eoicm ,adeo ")
        config = importlib.reload(importlib.import_module("controller.config"))
        assert config.IMPORT_NAMESPACES == ("adeo", "e2eoicm")

    def test_blank_import_namespaces_defaults_to_watch_namespace(self, monkeypatch):
        monkeypatch.setenv("WATCH_NAMESPACE", "e2eoicm")
        monkeypatch.setenv("IMPORT_NAMESPACES", " , ")
        config = importlib.reload(importlib.import_module("controller.config"))
        assert config.IMPORT_NAMESPACES == ("e2eoicm",)

    def test_invalid_namespace_fails_at_import(self, monkeypatch):
        monkeypatch.setenv("IMPORT_NAMESPACES", "adeo,Not_A_Namespace")
        with pytest.raises(RuntimeError, match="IMPORT_NAMESPACES"):
            importlib.reload(importlib.import_module("controller.config"))
