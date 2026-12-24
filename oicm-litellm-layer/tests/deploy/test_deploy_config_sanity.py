"""Config and Postgres manifest sanity for the deploy layer.

Covers the gateway config parity between base and rendered overlays, the CNPG
resource fit and reload-safe parameter rules, and README image-pin consistency.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Final

import pytest
import yaml

_LAYER_ROOT: Final = Path(__file__).resolve().parents[2]
_DEPLOY: Final = _LAYER_ROOT / "deploy"
_BASE_CONFIG: Final = _DEPLOY / "base" / "gateway" / "config" / "litellm-config.yaml"
_README: Final = _DEPLOY / "README.md"

_PROD_CLUSTER: Final = _DEPLOY / "prod" / "litellm-postgres-cluster.yaml"
_DEV_CLUSTER: Final = _DEPLOY / "dev" / "litellm-postgres-dev-cluster.yaml"

_JWT_KEYS: Final = frozenset(
    {
        "general_settings.enable_jwt_auth",
        "general_settings.litellm_jwtauth.user_id_jwt_field",
        "general_settings.litellm_jwtauth.user_email_jwt_field",
        "general_settings.litellm_jwtauth.team_id_jwt_field",
        "general_settings.litellm_jwtauth.user_id_upsert",
    }
)
_DEV_CALLBACK: Final = "litellm_hooks.keda_metrics.keda_metrics"

_POSTMASTER_CONTEXT_PARAMS: Final = frozenset(
    {
        "archive_mode",
        "dynamic_shared_memory_type",
        "logging_collector",
        "max_connections",
        "max_parallel_workers",
        "max_replication_slots",
        "max_worker_processes",
        "shared_buffers",
        "shared_memory_type",
        "shared_preload_libraries",
        "wal_level",
        "wal_log_hints",
    }
)
_KNOWN_STATIC_POSTMASTER_PARAMS: Final = {
    "prod": frozenset(
        {
            "archive_mode",
            "dynamic_shared_memory_type",
            "logging_collector",
            "max_connections",
            "max_replication_slots",
            "max_worker_processes",
            "shared_buffers",
            "shared_memory_type",
            "shared_preload_libraries",
            "wal_level",
            "wal_log_hints",
        }
    ),
    "dev": frozenset(
        {
            "logging_collector",
            "max_connections",
            "shared_buffers",
            "wal_level",
        }
    ),
}
_RELOAD_SAFE_TUNING_PARAMS: Final = frozenset(
    {
        "autovacuum_work_mem",
        "checkpoint_timeout",
        "effective_cache_size",
        "idle_in_transaction_session_timeout",
        "log_lock_waits",
        "log_min_duration_statement",
        "maintenance_work_mem",
        "max_parallel_workers_per_gather",
        "max_wal_size",
        "work_mem",
    }
)
_SIZE_RE: Final = re.compile(r"^(\d+(?:\.\d+)?)([kKMGT]?i?B?)$")
_IMAGE_RE: Final = re.compile(r"^\s+image:\s*(\S+)\s*$", re.MULTILINE)


def _to_bytes(raw: object) -> int:
    value = str(raw).strip()
    match = _SIZE_RE.match(value)
    assert match, f"unrecognized size: {value!r}"
    number = float(match.group(1))
    unit = match.group(2)
    binary = "i" in unit
    base = 1024 if binary else 1000
    prefix = unit.replace("i", "").rstrip("B")
    powers = {"": 0, "k": 1, "K": 1, "M": 2, "G": 3, "T": 4}
    return int(number * (base ** powers[prefix]))


def _cluster(env: str) -> dict:
    path = _PROD_CLUSTER if env == "prod" else _DEV_CLUSTER
    return yaml.safe_load(path.read_text())


def _parameters(env: str) -> dict[str, str]:
    return _cluster(env)["spec"]["postgresql"]["parameters"]


def _assert_common_resource_fit(env: str) -> None:
    doc = _cluster(env)
    params = doc["spec"]["postgresql"]["parameters"]
    memory_limit = _to_bytes(doc["spec"]["resources"]["limits"]["memory"])
    wal_limit = _to_bytes(doc["spec"]["walStorage"]["size"])

    assert _to_bytes(params["effective_cache_size"]) <= memory_limit * 3 // 4
    assert _to_bytes(params["maintenance_work_mem"]) <= memory_limit // 8
    assert _to_bytes(params["autovacuum_work_mem"]) <= memory_limit // 16
    assert _to_bytes(params["work_mem"]) <= memory_limit // 32
    assert _to_bytes(params["max_wal_size"]) <= wal_limit // 2


@pytest.mark.parametrize("env", ("prod", "dev"))
def test_cluster_tuning_is_reload_safe(env: str) -> None:
    params = _parameters(env)
    assert "max_parallel_workers" not in params
    assert _RELOAD_SAFE_TUNING_PARAMS <= set(params)
    assert _RELOAD_SAFE_TUNING_PARAMS.isdisjoint(_POSTMASTER_CONTEXT_PARAMS)

    unexpected_postmaster = set(params) & _POSTMASTER_CONTEXT_PARAMS - _KNOWN_STATIC_POSTMASTER_PARAMS[env]
    assert not unexpected_postmaster, (
        f"{env} adds postmaster-context parameters to the reload-safe set: {sorted(unexpected_postmaster)}. "
        "Defer them to the restart/backup window."
    )


@pytest.mark.parametrize("env", ("prod", "dev"))
def test_cluster_parameters_fit_resources(env: str) -> None:
    _assert_common_resource_fit(env)


def test_dev_parallel_workers_fit_cpu_limit() -> None:
    doc = _cluster("dev")
    params = doc["spec"]["postgresql"]["parameters"]
    cpu_limit = int(str(doc["spec"]["resources"]["limits"]["cpu"]))
    assert int(params["max_parallel_workers_per_gather"]) <= cpu_limit


def _flatten(node: object, prefix: str = "") -> dict[str, object]:
    if not isinstance(node, dict):
        return {prefix: node}
    flat: dict[str, object] = {}
    for key, value in node.items():
        child = f"{prefix}.{key}" if prefix else str(key)
        flat.update(_flatten(value, child))
    return flat


def _config_from_rendered(env: str) -> dict:
    result = subprocess.run(
        ["kubectl", "kustomize", str(_DEPLOY / "overlays" / env)],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        pytest.fail(f"kubectl kustomize {env} failed:\n{result.stderr}")
    suffix = "" if env == "prod" else "-dev"
    name = f"litellm-config{suffix}"
    for doc in yaml.safe_load_all(result.stdout):
        if isinstance(doc, dict) and doc.get("kind") == "ConfigMap" and doc["metadata"]["name"] == name:
            return yaml.safe_load(doc["data"]["config.yaml"])
    pytest.fail(f"{name} missing from rendered {env} overlay")


def _base_config() -> dict:
    return yaml.safe_load(yaml.safe_load(_BASE_CONFIG.read_text())["data"]["config.yaml"])


def _assert_overlay_is_base_plus(
    overlay: dict,
    *,
    allowed_added: frozenset[str],
    allowed_changed: frozenset[str],
) -> None:
    base_flat = _flatten(_base_config())
    overlay_flat = _flatten(overlay)

    missing = sorted(set(base_flat) - set(overlay_flat))
    assert not missing, f"overlay config is missing base keys: {missing}"

    changed = sorted(key for key in base_flat if key in overlay_flat and base_flat[key] != overlay_flat[key])
    assert set(changed) == allowed_changed, (
        f"overlay config changes undeclared base keys: {sorted(set(changed) - allowed_changed)}"
    )

    added = sorted(set(overlay_flat) - set(base_flat))
    assert set(added) == allowed_added, f"overlay config adds undeclared keys: {sorted(set(added) - allowed_added)}"


def test_prod_config_is_base_plus_jwt_only() -> None:
    _assert_overlay_is_base_plus(
        _config_from_rendered("prod"),
        allowed_added=_JWT_KEYS,
        allowed_changed=frozenset(),
    )


def test_dev_config_adds_only_keda_callback_and_jwt() -> None:
    dev = _config_from_rendered("dev")
    _assert_overlay_is_base_plus(
        dev,
        allowed_added=_JWT_KEYS,
        allowed_changed=frozenset({"litellm_settings.callbacks"}),
    )

    base_callbacks = list(_flatten(_base_config())["litellm_settings.callbacks"])
    dev_callbacks = list(_flatten(dev)["litellm_settings.callbacks"])
    assert set(dev_callbacks) - set(base_callbacks) == {_DEV_CALLBACK}
    assert [callback for callback in dev_callbacks if callback in set(base_callbacks)] == base_callbacks


def _readme_pin_rows() -> dict[str, tuple[str, str]]:
    text = _README.read_text()
    section = text.split("## Image pins", 1)[1].split("\n## ", 1)[0]
    rows: dict[str, tuple[str, str]] = {}
    for line in section.splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) != 3 or not line.strip().startswith("|"):
            continue
        component, repo_tag, digest = cells
        repo_tag = repo_tag.strip("`")
        digest = digest.strip("`")
        if component in ("Component", "---") or not repo_tag or not digest.startswith("sha256:"):
            continue
        rows[component] = (repo_tag, digest)
    return rows


def _manifest_image(path: Path) -> str:
    images = _IMAGE_RE.findall(path.read_text())
    assert images, f"no image found in {path}"
    return images[0]


@pytest.mark.parametrize(
    "component,manifest",
    (
        ("gateway", _DEPLOY / "overlays" / "prod" / "gateway" / "deployment.yaml"),
        ("broker", _DEPLOY / "overlays" / "prod" / "mcp-source-broker" / "broker.yaml"),
        ("sidecar", _DEPLOY / "overlays" / "prod" / "mcp-source-broker" / "source-link-patch.yaml"),
        ("controller", _DEPLOY / "prod" / "discovery-controller.yaml"),
    ),
)
def test_readme_image_pins_match_manifests(component: str, manifest: Path) -> None:
    repo_tag, digest = _readme_pin_rows()[component]
    image = _manifest_image(manifest)
    assert image.endswith(f"{repo_tag}@{digest}"), (
        f"README pin for {component} ({repo_tag}@{digest}) does not match {manifest}: {image}"
    )


def test_readme_dev_image_matches_base_and_dev_overlay() -> None:
    base_image = _manifest_image(_DEPLOY / "base" / "gateway" / "proxy" / "deployment.yaml")
    dev_image = _manifest_image(_DEPLOY / "overlays" / "dev" / "gateway" / "deployment.yaml")
    assert base_image == dev_image
    short_ref = base_image.rsplit("/", 1)[-1]
    assert f"`{short_ref}`" in _README.read_text(), f"README does not mention the dev gateway image {short_ref}"
