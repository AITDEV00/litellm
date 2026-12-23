"""Runtime manifest settings for the gateway: metrics port, drain hook, and config guards."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Final

import pytest
import yaml

_LAYER_ROOT: Final = Path(__file__).resolve().parents[2]
_OVERLAYS: Final = _LAYER_ROOT / "deploy" / "overlays"
_INGRESS: Final = _LAYER_ROOT / "deploy" / "prod" / "litellm-ingress.yaml"
_SERVICEMONITORS: Final = (
    _LAYER_ROOT / "deploy" / "prod" / "litellm-servicemonitor.yaml",
    _LAYER_ROOT / "deploy" / "dev" / "litellm-servicemonitor-dev.yaml",
)


def _render(overlay: str) -> dict[str, dict]:
    result = subprocess.run(  # noqa: S603  # fixed argv against the committed tree
        ["kubectl", "kustomize", str(_OVERLAYS / overlay)],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        pytest.fail(f"kubectl kustomize {overlay} failed:\n{result.stderr}")
    docs = (d for d in yaml.safe_load_all(result.stdout) if isinstance(d, dict))
    return {f"{d['kind']}/{d['metadata']['name']}": d for d in docs}


@pytest.fixture(scope="module")
def prod() -> dict[str, dict]:
    return _render("prod")


@pytest.fixture(scope="module")
def dev() -> dict[str, dict]:
    return _render("dev")


def _container(deployment: dict) -> dict:
    return deployment["spec"]["template"]["spec"]["containers"][0]


def _env(deployment: dict) -> dict[str, dict]:
    return {entry["name"]: entry for entry in _container(deployment).get("env", [])}


def _secret_value(secret: dict, key: str) -> str:
    value = (secret.get("stringData") or {}).get(key)
    assert isinstance(value, str) and value, f"{secret['metadata']['name']} has no stringData.{key}"
    return value


@pytest.mark.parametrize(
    "env,deployment_name,service_name",
    (
        ("prod", "litellm-proxy", "litellm-proxy"),
        ("dev", "litellm-proxy-dev", "litellm-proxy-dev"),
    ),
)
def test_metrics_use_a_dedicated_cluster_internal_port(
    env: str,
    deployment_name: str,
    service_name: str,
    prod: dict[str, dict],
    dev: dict[str, dict],
) -> None:
    docs = prod if env == "prod" else dev
    deployment = docs[f"Deployment/{deployment_name}"]
    container = _container(deployment)
    assert {"containerPort": 4001, "name": "metrics"} in container["ports"]
    assert _env(deployment)["PROMETHEUS_METRICS_PORT"]["value"] == "4001"
    service_ports = docs[f"Service/{service_name}"]["spec"]["ports"]
    assert {"port": 4001, "targetPort": "metrics", "name": "metrics"} in service_ports
    ingress_text = _INGRESS.read_text()
    assert "4001" not in ingress_text, "the unauthenticated metrics port must stay off the ingress"


def test_servicemonitors_scrape_the_metrics_port_with_a_relaxed_timeout() -> None:
    for path in _SERVICEMONITORS:
        document = yaml.safe_load(path.read_text())
        endpoint = document["spec"]["endpoints"][0]
        assert endpoint["port"] == "metrics"
        assert endpoint["path"] == "/metrics/"
        assert endpoint["scrapeTimeout"] == "20s"


def test_stream_trace_is_disabled_in_both_environments(prod: dict[str, dict], dev: dict[str, dict]) -> None:
    for docs, name in ((prod, "litellm-proxy"), (dev, "litellm-proxy-dev")):
        env_names = set(_env(docs[f"Deployment/{name}"]))
        assert "LITELLM_STREAM_TRACE_PATH" not in env_names
        assert "LITELLM_STREAM_TRACE_GAP_THRESHOLD_MS" not in env_names


def test_drain_hook_and_session_chunk_size_are_set_in_both_environments(
    prod: dict[str, dict], dev: dict[str, dict]
) -> None:
    for docs, name in ((prod, "litellm-proxy"), (dev, "litellm-proxy-dev")):
        deployment = docs[f"Deployment/{name}"]
        assert deployment["spec"]["template"]["spec"]["terminationGracePeriodSeconds"] == 120
        container = _container(deployment)
        env_by_name = _env(deployment)
        assert env_by_name["GRACEFUL_SHUTDOWN_TIMEOUT"]["value"] == "80"
        assert env_by_name["SESSION_IDENTITY_CHUNK_SIZE_BYTES"]["value"] == "16384"
        token_ref = env_by_name["DRAIN_ENDPOINT_TOKEN"]["valueFrom"]["secretKeyRef"]
        expected_token_secret = "litellm-drain-token" if name == "litellm-proxy" else "litellm-drain-token-dev"
        assert token_ref == {"name": expected_token_secret, "key": "drain-token"}
        pre_stop = container["lifecycle"]["preStop"]["exec"]["command"]
        assert pre_stop[0] == "python3"
        script = "\n".join(pre_stop[1:])
        assert "/health/drain" in script
        assert "X-Drain-Token" in script
        assert "DRAIN_ENDPOINT_TOKEN" in script


def test_drain_tokens_are_different_per_environment(prod: dict[str, dict], dev: dict[str, dict]) -> None:
    prod_token = _secret_value(prod["Secret/litellm-drain-token"], "drain-token")
    dev_token = _secret_value(dev["Secret/litellm-drain-token-dev"], "drain-token")
    assert prod_token != dev_token


def test_dev_pdb_can_disrupt_its_single_replica(prod: dict[str, dict], dev: dict[str, dict]) -> None:
    prod_pdb = prod["PodDisruptionBudget/litellm-proxy-pdb"]["spec"]
    dev_pdb = dev["PodDisruptionBudget/litellm-proxy-pdb-dev"]["spec"]
    assert prod_pdb["minAvailable"] == 1
    assert "maxUnavailable" not in prod_pdb
    assert dev_pdb["maxUnavailable"] == 1
    assert "minAvailable" not in dev_pdb


def test_config_guards_are_enabled_in_both_environments(prod: dict[str, dict], dev: dict[str, dict]) -> None:
    for docs, name in ((prod, "litellm-config"), (dev, "litellm-config-dev")):
        config = yaml.safe_load(docs[f"ConfigMap/{name}"]["data"]["config.yaml"])
        general = config["general_settings"]
        assert general["max_request_size_mb"] == 16
        assert general["proxy_batch_write_at"] == 30
        assert general["enable_drain_endpoint"] is True
        assert "max_in_flight_requests_per_worker" not in general
        assert "spend_logs_metadata_fields" not in general


def _containers_by_name(deployment: dict) -> dict[str, dict]:
    return {container["name"]: container for container in deployment["spec"]["template"]["spec"]["containers"]}


def _env_entries(container: dict) -> dict[str, dict]:
    return {entry["name"]: entry for entry in container.get("env", [])}


def test_collector_sidecar_is_wired_for_the_gateway(prod: dict[str, dict], dev: dict[str, dict]) -> None:
    assert "collector" not in _containers_by_name(prod["Deployment/litellm-proxy"])
    deployment = dev["Deployment/litellm-proxy-dev"]
    pod_spec = deployment["spec"]["template"]["spec"]
    assert deployment["spec"]["replicas"] == 1

    containers = _containers_by_name(deployment)
    assert set(containers) == {"litellm", "collector"}
    gateway = containers["litellm"]
    collector = containers["collector"]
    assert pod_spec["containers"][0]["name"] == "litellm", "the gateway container must stay the pod's first container"
    assert collector["image"] == gateway["image"], "the collector must run the same image as the gateway"

    address = _env_entries(gateway)["LITELLM_COLLECTOR_ADDRESS"]["value"]
    assert address.startswith("unix:///")
    socket_dir = address.removeprefix("unix://").rsplit("/", 1)[0]
    socket_path = address.removeprefix("unix://")
    assert collector["command"] == ["python", "-m", "litellm.proxy.collector", "--address", address]

    gateway_env = _env_entries(gateway)
    collector_env = _env_entries(collector)
    for name, value in (
        ("LITELLM_COLLECTOR_ENABLED", "true"),
        ("LITELLM_COLLECTOR_ADDRESS", address),
        ("LITELLM_COLLECTOR_BUFFER_SIZE", "1000"),
        ("LITELLM_COLLECTOR_ON_UNAVAILABLE", "fallback"),
        ("LITELLM_COLLECTOR_DRAIN_TIMEOUT_SECONDS", "10"),
    ):
        assert gateway_env[name]["value"] == value, f"gateway producer env {name} drifted"
        assert collector_env[name]["value"] == value, f"collector consumer env {name} drifted"

    assert collector_env["LITELLM_JOB_ROLE"]["value"] == "collector"
    assert "LITELLM_JOB_ROLE" not in gateway_env, "the gateway must never run as the collector job role"
    assert collector_env["CONFIG_FILE_PATH"]["value"] == "/app/config.yaml"
    assert "CONFIG_FILE_PATH" not in gateway_env

    collector_only = frozenset({"LITELLM_JOB_ROLE", "CONFIG_FILE_PATH"})
    shared_collector = {name: entry for name, entry in collector_env.items() if name not in collector_only}
    assert shared_collector == gateway_env, (
        "the collector must see the gateway's exact env; a DB/Redis/secret source that differs here "
        "would send spend writes to the wrong place"
    )

    gateway_mounts = {mount["name"]: mount for mount in gateway.get("volumeMounts", [])}
    collector_mounts = {mount["name"]: mount for mount in collector.get("volumeMounts", [])}
    assert gateway_mounts["collector-socket"]["mountPath"] == socket_dir
    assert collector_mounts["collector-socket"]["mountPath"] == socket_dir
    assert collector_mounts["config"] == {"name": "config", "mountPath": "/app/config.yaml", "subPath": "config.yaml"}
    assert collector_mounts["hooks"]["readOnly"] is True

    volumes = {volume["name"]: volume for volume in pod_spec["volumes"]}
    assert volumes["collector-socket"] == {"name": "collector-socket", "emptyDir": {"sizeLimit": "1Mi"}}

    assert "ports" not in collector, "the collector serves no network ports; it only listens on the pod-local socket"
    assert collector["resources"] == {
        "requests": {"cpu": "500m", "memory": "1Gi"},
        "limits": {"cpu": "1", "memory": "2Gi"},
    }
    assert pod_spec["terminationGracePeriodSeconds"] == 120
    assert int(_env_entries(collector)["LITELLM_COLLECTOR_DRAIN_TIMEOUT_SECONDS"]["value"]) < 120

    expected_probe_command = [
        "python3",
        "-c",
        (
            f"import socket; s=socket.socket(socket.AF_UNIX); s.settimeout(2); "
            f"s.connect({socket_path!r})"
        ),
    ]
    for probe_name in ("startupProbe", "readinessProbe", "livenessProbe"):
        probe = collector[probe_name]
        assert probe["exec"]["command"] == expected_probe_command, f"{probe_name} must probe the collector socket"
        assert probe["timeoutSeconds"] == 5
        assert probe["failureThreshold"] >= 5
