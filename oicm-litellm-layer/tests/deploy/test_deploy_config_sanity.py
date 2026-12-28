"""Config and Postgres manifest sanity for the deploy layer.

Covers the gateway config parity between base and rendered overlays, the CNPG
resource fit plus exact static-baseline and reload-safe parameter contracts, and
README image-pin consistency.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Final

import pytest
import yaml
from tests.deploy.helpers import PROD_STATE_CONFIG_KEYS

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

# Static baseline parameters carried by each cluster. These are startup/postmaster
# or logging baseline fields, not reload-time tuning: changing any value waits for
# the planned restart and backup window. Tests pin the exact set and values so an
# accidental edit cannot hide behind a one-key allowlist.
_STATIC_BASELINE_PARAMS: Final = {
    "prod": {
        "archive_mode": "on",
        "archive_timeout": "5min",
        "dynamic_shared_memory_type": "posix",
        "full_page_writes": "on",
        "jit": "off",
        "log_destination": "csvlog",
        "log_directory": "/controller/log",
        "log_filename": "postgres",
        "log_rotation_age": "0",
        "log_rotation_size": "0",
        "log_truncate_on_rotation": "false",
        "logging_collector": "on",
        "max_connections": "500",
        "max_replication_slots": "32",
        "max_worker_processes": "32",
        "pg_stat_statements.max": "10000",
        "pg_stat_statements.track": "all",
        "shared_buffers": "4GB",
        "shared_memory_type": "mmap",
        "shared_preload_libraries": "",
        "ssl_max_protocol_version": "TLSv1.3",
        "ssl_min_protocol_version": "TLSv1.3",
        "wal_keep_size": "512MB",
        "wal_level": "logical",
        "wal_log_hints": "on",
        "wal_receiver_timeout": "5s",
        "wal_sender_timeout": "5s",
    },
    "dev": {
        "jit": "off",
        "log_destination": "csvlog",
        "log_directory": "/controller/log",
        "log_filename": "postgres",
        "log_rotation_age": "0",
        "log_rotation_size": "0",
        "logging_collector": "on",
        "max_connections": "100",
        "shared_buffers": "128MB",
        "wal_level": "logical",
    },
}

# Reload-safe tuning parameters and their exact per-environment values.
_RELOAD_SAFE_TUNING_PARAMS: Final = {
    "prod": {
        "autovacuum_work_mem": "256MB",
        "checkpoint_timeout": "10min",
        "effective_cache_size": "12GB",
        "idle_in_transaction_session_timeout": "60s",
        "log_lock_waits": "on",
        "log_min_duration_statement": "1000ms",
        "maintenance_work_mem": "512MB",
        "max_parallel_workers_per_gather": "2",
        "max_wal_size": "4GB",
        "work_mem": "32MB",
    },
    "dev": {
        "autovacuum_work_mem": "64MB",
        "checkpoint_timeout": "10min",
        "effective_cache_size": "1GB",
        "idle_in_transaction_session_timeout": "60s",
        "log_lock_waits": "on",
        "log_min_duration_statement": "1000ms",
        "maintenance_work_mem": "128MB",
        "max_parallel_workers_per_gather": "0",
        "max_wal_size": "1GB",
        "work_mem": "16MB",
    },
}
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
def test_cluster_parameters_are_exact_static_baseline_plus_reload_safe(env: str) -> None:
    params = _parameters(env)
    static = _STATIC_BASELINE_PARAMS[env]
    reload_safe = _RELOAD_SAFE_TUNING_PARAMS[env]
    assert set(static).isdisjoint(reload_safe), "static baseline and reload-safe tuning must not overlap"
    assert "max_parallel_workers" not in params, (
        "max_parallel_workers is postmaster-context; it waits for the restart/backup window. "
        "Use max_parallel_workers_per_gather for reload-safe tuning."
    )
    assert params == {**static, **reload_safe}, (
        f"{env} cluster parameters drifted from the exact static-baseline plus reload-safe contract. "
        "A static/postenmaster edit needs a planned backup and restart; declare any contract change "
        "explicitly in the test and README."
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


def test_prod_config_is_base_plus_declared_env_additions() -> None:
    _assert_overlay_is_base_plus(
        _config_from_rendered("prod"),
        allowed_added=_JWT_KEYS | PROD_STATE_CONFIG_KEYS,
        allowed_changed=frozenset(),
    )


def test_prod_cluster_resources_match_capacity_plan() -> None:
    doc = _cluster("prod")
    resources = doc["spec"]["resources"]
    assert resources["requests"] == {"cpu": "2", "memory": "8Gi"}
    assert resources["limits"] == {"cpu": "8", "memory": "16Gi"}
    assert doc["spec"]["storage"]["size"] == "200Gi"
    assert doc["spec"]["walStorage"]["size"] == "50Gi"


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
        ("mc", _DEPLOY / "base" / "rustfs-bootstrap" / "job.yaml"),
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
