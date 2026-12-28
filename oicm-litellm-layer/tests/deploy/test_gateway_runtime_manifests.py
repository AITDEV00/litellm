"""Runtime manifest settings for the gateway: metrics port, drain hook, and config guards."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
import threading
import time
import types
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Final

import pytest
import yaml
from tests.deploy.helpers import (
    by_key,
    containers_by_name,
    env_entries,
    exec_command_script,
    first_container,
    live_ingress_documents,
    pod_spec,
    proc_start_time,
    render_overlay,
    secret_value,
    wait_until,
    worker_status_path,
    write_worker_status,
)

_SERVICEMONITORS: Final = (
    Path(__file__).resolve().parents[2] / "deploy" / "prod" / "litellm-servicemonitor.yaml",
    Path(__file__).resolve().parents[2] / "deploy" / "dev" / "litellm-servicemonitor-dev.yaml",
)


@pytest.fixture(scope="module")
def prod() -> dict[str, dict]:
    return by_key(render_overlay("prod"))


@pytest.fixture(scope="module")
def dev() -> dict[str, dict]:
    return by_key(render_overlay("dev"))


def _ingress_service_ports(ingress: dict) -> list[dict]:
    ports: list[dict] = []
    spec = ingress.get("spec") or {}
    default_backend = (spec.get("defaultBackend") or {}).get("service") or {}
    if isinstance(default_backend.get("port"), dict):
        ports.append(default_backend["port"])
    for rule in spec.get("rules") or []:
        for path in (rule.get("http") or {}).get("paths") or []:
            service = (path.get("backend") or {}).get("service") or {}
            if isinstance(service.get("port"), dict):
                ports.append(service["port"])
    return ports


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
    container = first_container(deployment)
    assert {"containerPort": 4001, "name": "metrics"} in container["ports"]
    assert env_entries(container)["PROMETHEUS_METRICS_PORT"]["value"] == "4001"
    service = docs[f"Service/{service_name}"]["spec"]
    assert service.get("type", "ClusterIP") == "ClusterIP"
    service_ports = service["ports"]
    assert {"port": 4001, "targetPort": "metrics", "name": "metrics"} in service_ports
    assert all(port.get("type") not in ("NodePort", "LoadBalancer") for port in service_ports)
    for ingress in live_ingress_documents():
        for backend_port in _ingress_service_ports(ingress):
            assert backend_port.get("number") != 4001, (
                f"{ingress['metadata']['name']} routes to the unauthenticated metrics port"
            )
            assert backend_port.get("name") != "metrics", (
                f"{ingress['metadata']['name']} routes to the metrics service port name"
            )


def test_servicemonitors_scrape_the_metrics_port_with_a_relaxed_timeout() -> None:
    for path in _SERVICEMONITORS:
        document = yaml.safe_load(path.read_text())
        endpoint = document["spec"]["endpoints"][0]
        assert endpoint["port"] == "metrics"
        assert endpoint["path"] == "/metrics/"
        assert endpoint["scrapeTimeout"] == "20s"
        assert "bearerTokenSecret" not in endpoint, "the cluster-internal metrics listener is unauthenticated"


@pytest.mark.parametrize(
    "env,policy_name,service_name",
    (
        ("prod", "litellm-proxy-metrics", "litellm-proxy"),
        ("dev", "litellm-proxy-metrics-dev", "litellm-proxy-dev"),
    ),
)
def test_metrics_network_policy_limits_scrapes_to_monitoring(
    env: str,
    policy_name: str,
    service_name: str,
    prod: dict[str, dict],
    dev: dict[str, dict],
) -> None:
    docs = prod if env == "prod" else dev
    deployment = docs[f"Deployment/{service_name}"]
    pod_labels = deployment["spec"]["template"]["metadata"]["labels"]
    policy = docs[f"NetworkPolicy/{policy_name}"]["spec"]
    assert policy["podSelector"]["matchLabels"] == pod_labels
    assert policy["policyTypes"] == ["Ingress"]
    ingress = policy["ingress"]
    api_rule, metrics_rule = ingress
    assert api_rule["ports"] == [{"protocol": "TCP", "port": 4000}]
    assert "from" not in api_rule
    assert metrics_rule["ports"] == [{"protocol": "TCP", "port": 4001}]
    assert metrics_rule["from"] == [
        {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-prometheus-stack"}}}
    ]


def test_stream_trace_is_disabled_in_both_environments(prod: dict[str, dict], dev: dict[str, dict]) -> None:
    for docs, name in ((prod, "litellm-proxy"), (dev, "litellm-proxy-dev")):
        env_names = set(env_entries(first_container(docs[f"Deployment/{name}"])))
        assert "LITELLM_STREAM_TRACE_PATH" not in env_names
        assert "LITELLM_STREAM_TRACE_GAP_THRESHOLD_MS" not in env_names


def test_session_identity_legacy_dual_read_rollout_flag_is_enabled(prod: dict[str, dict], dev: dict[str, dict]) -> None:
    for docs, name in ((prod, "litellm-proxy"), (dev, "litellm-proxy-dev")):
        entry = env_entries(first_container(docs[f"Deployment/{name}"]))["SESSION_IDENTITY_LEGACY_DUAL_READ"]
        assert entry == {"name": "SESSION_IDENTITY_LEGACY_DUAL_READ", "value": "true"}, (
            f"{name}: rollout window requires legacy dual-read enabled"
        )


def test_drain_hook_and_session_chunk_size_are_set_in_both_environments(
    prod: dict[str, dict], dev: dict[str, dict]
) -> None:
    for docs, name in ((prod, "litellm-proxy"), (dev, "litellm-proxy-dev")):
        deployment = docs[f"Deployment/{name}"]
        assert pod_spec(deployment)["terminationGracePeriodSeconds"] == 120
        container = first_container(deployment)
        env_by_name = env_entries(container)
        assert env_by_name["GRACEFUL_SHUTDOWN_TIMEOUT"]["value"] == "80"
        assert env_by_name["SESSION_IDENTITY_CHUNK_SIZE_BYTES"]["value"] == "16384"
        token_ref = env_by_name["DRAIN_ENDPOINT_TOKEN"]["valueFrom"]["secretKeyRef"]
        expected_token_secret = "litellm-drain-token" if name == "litellm-proxy" else "litellm-drain-token-dev"
        assert token_ref == {"name": expected_token_secret, "key": "drain-token"}
        script = exec_command_script(container["lifecycle"]["preStop"]["exec"]["command"])
        assert "/health/drain" in script
        assert "X-Drain-Token" in script
        assert "DRAIN_ENDPOINT_TOKEN" in script


def test_drain_tokens_are_different_per_environment(prod: dict[str, dict], dev: dict[str, dict]) -> None:
    prod_token = secret_value(prod["Secret/litellm-drain-token"], "drain-token")
    dev_token = secret_value(dev["Secret/litellm-drain-token-dev"], "drain-token")
    assert prod_token != dev_token


def test_dev_drain_token_patch_cannot_overwrite_prod_secret() -> None:
    patch_path = Path(__file__).resolve().parents[2] / "deploy" / "overlays" / "dev" / "gateway" / "drain-token.yaml"
    documents = [document for document in yaml.safe_load_all(patch_path.read_text()) if isinstance(document, dict)]
    assert len(documents) == 1
    assert documents[0]["metadata"]["name"] == "litellm-drain-token-dev"
    assert documents[0]["metadata"]["name"] != "litellm-drain-token"


def test_pdbs_allow_only_one_disruption_and_keep_five_prod_pods(prod: dict[str, dict], dev: dict[str, dict]) -> None:
    prod_pdb = prod["PodDisruptionBudget/litellm-proxy-pdb"]
    dev_pdb = dev["PodDisruptionBudget/litellm-proxy-pdb-dev"]
    for pdb in (prod_pdb, dev_pdb):
        spec = pdb["spec"]
        assert spec["maxUnavailable"] == 1
        assert "minAvailable" not in spec

    def _allowed_disruptions(spec: dict, total_replicas: int, healthy: int) -> int:
        desired_healthy = spec.get("minAvailable", total_replicas - spec["maxUnavailable"])
        return max(0, healthy - desired_healthy)

    prod_replicas = prod["Deployment/litellm-proxy"]["spec"]["replicas"]
    assert _allowed_disruptions(prod_pdb["spec"], prod_replicas, prod_replicas) == 1
    assert prod_replicas - 1 >= 5
    assert _allowed_disruptions(prod_pdb["spec"], prod_replicas, prod_replicas - 1) == 0
    dev_replicas = dev["Deployment/litellm-proxy-dev"]["spec"]["replicas"]
    assert _allowed_disruptions(dev_pdb["spec"], dev_replicas, dev_replicas) == 1

    for docs, deployment_key, pdb_key in (
        (prod, "Deployment/litellm-proxy", "PodDisruptionBudget/litellm-proxy-pdb"),
        (dev, "Deployment/litellm-proxy-dev", "PodDisruptionBudget/litellm-proxy-pdb-dev"),
    ):
        pod_labels = docs[deployment_key]["spec"]["template"]["metadata"]["labels"]
        assert docs[pdb_key]["spec"]["selector"]["matchLabels"] == pod_labels


def test_config_guards_are_enabled_in_both_environments(prod: dict[str, dict], dev: dict[str, dict]) -> None:
    for docs, name in ((prod, "litellm-config"), (dev, "litellm-config-dev")):
        config = yaml.safe_load(docs[f"ConfigMap/{name}"]["data"]["config.yaml"])
        general = config["general_settings"]
        cache_params = config["litellm_settings"]["cache_params"]
        assert general["max_request_size_mb"] == 16
        assert general["proxy_batch_write_at"] == 30
        assert general["enable_drain_endpoint"] is True
        assert general["max_in_flight_requests_per_worker"] == 320
        assert general["max_queued_requests_per_worker"] == 64
        assert general["admission_queue_timeout_seconds"] == 2.0
        assert "model_max_parallel_requests" not in general
        assert general["database_connection_pool_limit"] == 6
        assert general["user_api_key_cache_max_size"] == 5000
        assert cache_params["max_connections"] == 256
        assert cache_params["cache_streaming_responses"] is True
        assert cache_params["max_response_bytes"] == 65536
        retry_policy = config["router_settings"]["retry_policy"]
        assert retry_policy["RateLimitErrorRetries"] == 0
        assert retry_policy["ServiceUnavailableErrorRetries"] == 1
        assert "spend_logs_metadata_fields" not in general

    for docs, name in ((prod, "litellm-proxy"), (dev, "litellm-proxy-dev")):
        container = first_container(docs[f"Deployment/{name}"])
        command = container["command"]
        assert command[command.index("--num_workers") + 1] == "8"
        assert "--granian_workers_lifetime" not in command, (
            "worker lifetime recycling bypasses /health/drain and can cut active streams"
        )
        assert command[command.index("--granian_backlog") + 1] == "4096"
        assert command[command.index("--granian_backpressure") + 1] == "512"
        env = env_entries(container)
        assert env["AIOHTTP_CONNECTOR_LIMIT_PER_HOST"]["value"] == "320"
        assert env["AIOHTTP_CONNECTOR_LIMIT"]["value"] == "640"


def test_session_identity_shadow_teach_is_disabled(prod: dict[str, dict], dev: dict[str, dict]) -> None:
    for docs, name in ((prod, "litellm-proxy"), (dev, "litellm-proxy-dev")):
        env = env_entries(first_container(docs[f"Deployment/{name}"]))
        assert env["SESSION_IDENTITY_SHADOW_TEACH"]["value"] == "false"


def test_gateway_capacity_shape_matches_ten_thousand_target(prod: dict[str, dict]) -> None:
    deployment: Final = prod["Deployment/litellm-proxy"]
    assert deployment["spec"]["replicas"] == 6
    pod = pod_spec(deployment)
    assert pod["nodeSelector"]["kubernetes.io/hostname"] == "adeo-gpu-03"
    strategy = deployment["spec"]["strategy"]
    assert strategy["type"] == "RollingUpdate"
    assert strategy["rollingUpdate"] == {"maxUnavailable": 1, "maxSurge": 0}

    container = first_container(deployment)
    assert container["resources"] == {
        "requests": {"cpu": "8", "memory": "24Gi"},
        "limits": {"cpu": "16", "memory": "64Gi"},
    }
    startup_probe = container["startupProbe"]
    assert startup_probe["httpGet"] == {"path": "/health/liveliness", "port": "http"}
    assert startup_probe["periodSeconds"] == 5
    assert startup_probe["timeoutSeconds"] == 5
    assert startup_probe["failureThreshold"] == 60
    readiness_probe = container["readinessProbe"]
    assert readiness_probe["httpGet"] == {"path": "/health/readiness", "port": "http"}
    assert readiness_probe["periodSeconds"] == 10
    assert readiness_probe["timeoutSeconds"] == 5
    assert readiness_probe["failureThreshold"] == 5
    liveness_probe = container["livenessProbe"]
    assert liveness_probe["httpGet"] == {"path": "/health/liveliness", "port": "http"}
    assert liveness_probe["periodSeconds"] == 15
    assert liveness_probe["timeoutSeconds"] == 5
    assert liveness_probe["failureThreshold"] == 5


@dataclass(frozen=True, slots=True)
class _ProdPostgresBudget:
    base: int
    surge: int
    token_auth_collector: int

    def demands(self) -> tuple[tuple[str, int], ...]:
        return (
            ("base", self.base),
            ("surge", self.surge),
            ("token-auth collector", self.token_auth_collector),
        )


def _prod_postgres_budget(prod: dict[str, dict]) -> _ProdPostgresBudget:
    deployment: Final = prod["Deployment/litellm-proxy"]
    replicas: Final = deployment["spec"]["replicas"]
    container: Final = first_container(deployment)
    command: Final = container["command"]
    workers: Final = int(command[command.index("--num_workers") + 1])
    assert "DATABASE_URL_READ_REPLICA" not in env_entries(container)
    assert env_entries(container)["LITELLM_PGBOUNCER_ENABLED"]["value"] == "true"

    config: Final = yaml.safe_load(prod["ConfigMap/litellm-config"]["data"]["config.yaml"])
    writer_limit: Final = config["general_settings"]["database_connection_pool_limit"]
    assert isinstance(writer_limit, int)

    pgbouncer_source = Path(__file__).resolve().parents[3] / "litellm" / "proxy" / "db" / "pgbouncer.py"
    pgbouncer_text = pgbouncer_source.read_text()
    pgbouncer_field = re.search(r"max_db_connections: int = Field\(default=(\d+)", pgbouncer_text)
    client_conn_field = re.search(r"max_client_conn: int = Field\(default=(\d+)", pgbouncer_text)
    assert pgbouncer_field is not None, "could not read PgBouncerSettings.max_db_connections default"
    assert client_conn_field is not None, "could not read PgBouncerSettings.max_client_conn default"
    pgbouncer_upstream_per_pod: Final = int(pgbouncer_field.group(1))
    pgbouncer_max_client_conn: Final = int(client_conn_field.group(1))
    broker_connections: Final = 4
    non_gateway_reserve: Final = 25
    failover_reserve: Final = 50
    collector_direct_per_pod: Final = 4

    gateway_clients: Final = replicas * workers * writer_limit
    assert gateway_clients <= pgbouncer_max_client_conn, (
        f"prod gateway client demand {gateway_clients} exceeds PgBouncer max_client_conn={pgbouncer_max_client_conn}"
    )
    base_demand: Final = (
        replicas * pgbouncer_upstream_per_pod + broker_connections + non_gateway_reserve + failover_reserve
    )
    surge_demand: Final = (
        (replicas + 1) * pgbouncer_upstream_per_pod + broker_connections + non_gateway_reserve + failover_reserve
    )
    token_auth_demand: Final = surge_demand + (replicas + 1) * collector_direct_per_pod
    return _ProdPostgresBudget(
        base=base_demand,
        surge=surge_demand,
        token_auth_collector=token_auth_demand,
    )


def test_prod_postgres_connection_budget_has_headroom(prod: dict[str, dict]) -> None:
    cluster_path: Final = Path(__file__).resolve().parents[2] / "deploy" / "prod" / "litellm-postgres-cluster.yaml"
    cluster: Final = yaml.safe_load(cluster_path.read_text())
    max_connections: Final = int(cluster["spec"]["postgresql"]["parameters"]["max_connections"])
    usable_connections: Final = max_connections - 3

    demands: Final = _prod_postgres_budget(prod)
    for label, demand in demands.demands():
        assert demand < usable_connections, (
            f"prod {label} Postgres demand {demand} leaves no headroom under "
            f"{usable_connections} usable connections (max_connections={max_connections})"
        )


def test_live_postgres_max_connections_200_is_insufficient_until_500_restart_window(
    prod: dict[str, dict],
) -> None:
    """The captured live prod cluster still runs 200; the six-pod budget requires the 500 window."""
    committed_cluster: Final = yaml.safe_load(
        (Path(__file__).resolve().parents[2] / "deploy" / "prod" / "litellm-postgres-cluster.yaml").read_text()
    )
    committed_max: Final = int(committed_cluster["spec"]["postgresql"]["parameters"]["max_connections"])
    live_cluster: Final = yaml.safe_load(
        (
            Path(__file__).resolve().parents[2]
            / "deploy"
            / "rollback"
            / "prod-live-20261228"
            / "cluster_adeo-litellm-postgres.yaml"
        ).read_text()
    )
    live_max: Final = int(live_cluster["spec"]["postgresql"]["parameters"]["max_connections"])
    assert live_max < committed_max

    demands: Final = _prod_postgres_budget(prod)
    live_usable: Final = live_max - 3
    committed_usable: Final = committed_max - 3
    assert demands.base >= live_usable, (
        f"captured live max_connections={live_max} ({live_usable} usable) cannot cover base demand "
        f"{demands.base}; preflight must reject it until the {committed_max} restart window"
    )
    assert all(demand < committed_usable for _label, demand in demands.demands())


def test_collector_sidecar_is_wired_for_the_gateway(prod: dict[str, dict], dev: dict[str, dict]) -> None:
    for deployment in (prod["Deployment/litellm-proxy"], dev["Deployment/litellm-proxy-dev"]):
        deployment_pod_spec = pod_spec(deployment)
        if deployment["metadata"]["name"] == "litellm-proxy-dev":
            assert deployment["spec"]["replicas"] == 1

        containers = containers_by_name(deployment)
        assert set(containers) == {"litellm", "collector"}
        gateway = containers["litellm"]
        collector = containers["collector"]
        assert deployment_pod_spec["containers"][0]["name"] == "litellm", (
            "the gateway container must stay the pod's first container"
        )
        assert collector["image"] == gateway["image"], "the collector must run the same image as the gateway"

        address = env_entries(gateway)["LITELLM_COLLECTOR_ADDRESS"]["value"]
        assert address.startswith("unix:///")
        socket_dir = address.removeprefix("unix://").rsplit("/", 1)[0]
        assert collector["command"] == ["python", "-m", "litellm.proxy.collector"]

        gateway_env = env_entries(gateway)
        collector_env = env_entries(collector)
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
        for name, entry in collector_env.items():
            if name in collector_only:
                continue
            assert gateway_env[name] == entry, (
                f"collector env {name} drifted from the gateway; a DB/Redis/secret source that differs here "
                "would send spend writes to the wrong place"
            )

        gateway_mounts = {mount["name"]: mount for mount in gateway.get("volumeMounts", [])}
        collector_mounts = {mount["name"]: mount for mount in collector.get("volumeMounts", [])}
        assert gateway_mounts["collector-socket"]["mountPath"] == socket_dir
        assert collector_mounts["collector-socket"]["mountPath"] == socket_dir
        assert collector_mounts["config"] == {
            "name": "config",
            "mountPath": "/app/config.yaml",
            "subPath": "config.yaml",
        }
        assert collector_mounts["hooks"]["readOnly"] is True

        volumes = {volume["name"]: volume for volume in deployment_pod_spec["volumes"]}
        assert volumes["collector-socket"] == {"name": "collector-socket", "emptyDir": {"sizeLimit": "1Mi"}}

        assert "ports" not in collector, (
            "the collector serves no network ports; it only listens on the pod-local socket"
        )
        assert collector["resources"] == {
            "requests": {"cpu": "500m", "memory": "1Gi"},
            "limits": {"cpu": "1", "memory": "2Gi"},
        }
        assert deployment_pod_spec["terminationGracePeriodSeconds"] == 120
        assert int(env_entries(collector)["LITELLM_COLLECTOR_DRAIN_TIMEOUT_SECONDS"]["value"]) < 120

        for probe_name in ("startupProbe", "readinessProbe", "livenessProbe"):
            probe = collector[probe_name]
            command = probe["exec"]["command"]
            assert command[:2] == ["python3", "-c"], f"{probe_name} must probe the collector socket"
            script = command[2]
            assert "socket.AF_UNIX" in script
            assert "LITELLM_COLLECTOR_ADDRESS" in script
            assert "shutdown" in script and "recv(1) == b''" in script
            assert probe["timeoutSeconds"] == 5
            assert probe["failureThreshold"] >= 5


def test_prestop_env_mount_and_grace_constants_agree(prod: dict[str, dict]) -> None:
    """The preStop contract must be consistent across env vars, mounts, and the script."""
    deployment = prod["Deployment/litellm-proxy"]
    pod = pod_spec(deployment)
    container = first_container(deployment)
    env = env_entries(container)

    grace = pod["terminationGracePeriodSeconds"]
    assert grace == 120
    assert float(env["LITELLM_TERMINATION_GRACE_PERIOD_SECONDS"]["value"]) == grace
    graceful = float(env["GRACEFUL_SHUTDOWN_TIMEOUT"]["value"])
    assert graceful == 80
    assert 0 < graceful < grace

    state_dir = env["LITELLM_DRAIN_STATE_DIR"]["value"]
    mounts = {mount["name"]: mount for mount in container["volumeMounts"]}
    volumes = {volume["name"]: volume for volume in pod["volumes"]}
    assert mounts["drain-state"]["mountPath"] == state_dir
    assert "emptyDir" in volumes["drain-state"]

    command = container["command"]
    assert "--num_workers" in command
    worker_count = int(command[command.index("--num_workers") + 1])
    assert worker_count > 1

    script = exec_command_script(container["lifecycle"]["preStop"]["exec"]["command"])
    assert "LITELLM_DRAIN_STATE_DIR" in script
    assert state_dir in script
    assert "DRAIN_ENDPOINT_TOKEN" in script
    http_port = next(port["containerPort"] for port in container["ports"] if port["name"] == "http")
    assert f"http://127.0.0.1:{http_port}/health/drain" in script
    assert 'positive_float("LITELLM_TERMINATION_GRACE_PERIOD_SECONDS", 120.0)' in script
    assert 'positive_float("GRACEFUL_SHUTDOWN_TIMEOUT", 80.0)' in script
    assert 'os.environ.get("LITELLM_WORKER_COUNT")' in script


@contextmanager
def _drain_server() -> Iterator[tuple[ThreadingHTTPServer, list[tuple[str, str | None]]]]:
    received: list[tuple[str, str | None]] = []

    class DrainStub(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            received.append((self.path, self.headers.get("X-Drain-Token")))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *_args: object) -> None:
            return None

    server: Final = ThreadingHTTPServer(("127.0.0.1", 0), DrainStub)
    thread: Final = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, received
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _prestop_env(
    server: ThreadingHTTPServer, state_dir: Path, *, grace: str, graceful: str, workers: int
) -> dict[str, str]:
    env = os.environ.copy()
    env.update(
        {
            "DRAIN_ENDPOINT_URL": f"http://127.0.0.1:{server.server_address[1]}/health/drain",
            "DRAIN_ENDPOINT_TOKEN": "test-drain-token",
            "LITELLM_TERMINATION_GRACE_PERIOD_SECONDS": grace,
            "GRACEFUL_SHUTDOWN_TIMEOUT": graceful,
            "LITELLM_WORKER_COUNT": str(workers),
            "LITELLM_DRAIN_STATE_DIR": str(state_dir),
        }
    )
    return env


def _wait_for_drain_request(state_dir: Path, timeout: float = 5.0) -> None:
    wait_until(
        lambda: (state_dir / "drain-requested").exists(),
        timeout=timeout,
        message="preStop never wrote drain-requested",
    )


@contextmanager
def _worker_processes(count: int) -> Iterator[tuple[int, ...]]:
    processes: Final = tuple(
        subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"]) for _ in range(count)
    )
    try:
        yield tuple(process.pid for process in processes)
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)


def _manager_worker_status_writer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Load the production GracefulShutdownManager status writer with stubbed imports."""
    source = Path(__file__).resolve().parents[3] / "litellm" / "proxy" / "shutdown" / "graceful_shutdown_manager.py"
    if not source.is_file():
        pytest.skip(f"gateway source tree not present at {source}")
    modules: Final = {
        "litellm": types.ModuleType("litellm"),
        "litellm._logging": types.ModuleType("litellm._logging"),
        "litellm.proxy": types.ModuleType("litellm.proxy"),
        "litellm.proxy.middleware": types.ModuleType("litellm.proxy.middleware"),
        "litellm.proxy.middleware.in_flight_requests_middleware": types.ModuleType(
            "litellm.proxy.middleware.in_flight_requests_middleware"
        ),
    }
    for package_name in ("litellm", "litellm.proxy", "litellm.proxy.middleware"):
        setattr(modules[package_name], "__path__", [])
    setattr(
        modules["litellm._logging"],
        "verbose_proxy_logger",
        types.SimpleNamespace(
            warning=lambda *_args, **_kwargs: None,
            info=lambda *_args, **_kwargs: None,
        ),
    )
    setattr(
        modules["litellm.proxy.middleware.in_flight_requests_middleware"],
        "get_in_flight_requests",
        lambda: 0,
    )
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)
    spec = importlib.util.spec_from_file_location("graceful_shutdown_manager", source)
    assert spec is not None and spec.loader is not None
    loaded = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "graceful_shutdown_manager", loaded)
    spec.loader.exec_module(loaded)
    state_dir: Final = tmp_path / "manager-contract"
    monkeypatch.setenv("LITELLM_DRAIN_STATE_DIR", str(state_dir))
    loaded.GracefulShutdownManager._write_worker_status_sync(drained_requests=0, timed_out=False, elapsed_seconds=0.0)
    return state_dir


def test_worker_status_naming_matches_graceful_shutdown_manager(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir: Final = _manager_worker_status_writer(tmp_path, monkeypatch)
    written: Final = {path.name for path in state_dir.glob("worker-*.done")}
    assert written == {worker_status_path(state_dir, os.getpid()).name}


@pytest.mark.parametrize("worker_count", (1, 4))
def test_prestop_script_waits_for_every_worker_within_grace_budget(
    prod: dict[str, dict], tmp_path: Path, worker_count: int
) -> None:
    deployment = prod["Deployment/litellm-proxy"]
    script = exec_command_script(first_container(deployment)["lifecycle"]["preStop"]["exec"]["command"])
    state_dir: Final = tmp_path / "drain"
    grace = 10
    graceful = 4
    budget: Final = min(graceful + 5.0, grace - max(1.0, min(grace * 0.2, 15.0)))
    with _drain_server() as (server, received), _worker_processes(worker_count) as worker_pids:
        env = _prestop_env(server, state_dir, grace=str(grace), graceful=str(graceful), workers=worker_count)
        started: Final = time.monotonic()
        process: Final = subprocess.Popen(
            ["python3", "-c", script],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            _wait_for_drain_request(state_dir)
            wait_until(
                lambda: len(received) == worker_count * 4,
                timeout=5.0,
                message=f"expected worker_count * 4 drain requests, got {len(received)}",
            )
            assert process.poll() is None, "preStop exited before any worker signalled completion"

            for pid in worker_pids[:-1]:
                write_worker_status(state_dir, pid)
            time.sleep(0.5)
            assert process.poll() is None, (
                f"preStop exited after {len(worker_pids) - 1} of {len(worker_pids)} workers signalled"
            )
            assert {path.name for path in state_dir.glob("worker-*.done")} == {
                worker_status_path(state_dir, pid).name for pid in worker_pids[:-1]
            }
            write_worker_status(state_dir, worker_pids[-1])
            _, stderr = process.communicate(timeout=5)
            elapsed: Final = time.monotonic() - started
        finally:
            if process.poll() is None:
                process.kill()

    assert process.returncode == 0, stderr.decode()
    assert elapsed < grace, "preStop exceeded the termination grace budget"
    assert elapsed < budget + 2.0, "preStop did not exit promptly once every real worker signalled"
    assert {path for path, _token in received} == {"/health/drain"}
    assert {token for _path, token in received} == {"test-drain-token"}


def test_prestop_cleans_dead_worker_statuses_before_accounting_completion(
    prod: dict[str, dict], tmp_path: Path
) -> None:
    deployment = prod["Deployment/litellm-proxy"]
    script = exec_command_script(first_container(deployment)["lifecycle"]["preStop"]["exec"]["command"])
    state_dir: Final = tmp_path / "drain"
    state_dir.mkdir()
    grace = 10
    graceful = 4
    worker_count = 2
    dead_pids: list[int] = []
    for _ in range(worker_count):
        exited: Final = subprocess.Popen([sys.executable, "-c", "pass"])
        assert exited.wait(timeout=10) == 0
        dead_pids.append(exited.pid)

    with _drain_server() as (server, received), _worker_processes(worker_count) as worker_pids:
        for pid in dead_pids:
            write_worker_status(state_dir, pid)
        reused_pid: Final = worker_pids[0]
        reused_start: Final = proc_start_time(reused_pid)
        assert reused_start is not None
        write_worker_status(state_dir, reused_pid, start_time=reused_start + 1)
        env = _prestop_env(server, state_dir, grace=str(grace), graceful=str(graceful), workers=worker_count)
        process: Final = subprocess.Popen(
            ["python3", "-c", script],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            _wait_for_drain_request(state_dir)
            wait_until(
                lambda: len(received) == worker_count * 4,
                timeout=5.0,
                message=f"expected worker_count * 4 drain requests in stale-status case, got {len(received)}",
            )
            assert process.poll() is None, (
                "preStop counted a dead worker's stale status and exited before live workers drained"
            )
            assert not any(worker_status_path(state_dir, pid).exists() for pid in dead_pids)
            assert not worker_status_path(state_dir, reused_pid).exists()
            marker_payload: Final = json.loads((state_dir / "drain-requested").read_text())
            marker_pid: Final = marker_payload.get("pid")
            marker_start: Final = marker_payload.get("start_time")
            assert isinstance(marker_pid, int)
            assert isinstance(marker_start, int)
            assert marker_start == proc_start_time(marker_pid)

            for pid in worker_pids[:-1]:
                write_worker_status(state_dir, pid)
            time.sleep(0.5)
            assert process.poll() is None, "preStop exited before the last live worker signalled"
            write_worker_status(state_dir, worker_pids[-1])
            _, stderr = process.communicate(timeout=5)
        finally:
            if process.poll() is None:
                process.kill()

    assert process.returncode == 0, stderr.decode()
    assert {path for path, _token in received} == {"/health/drain"}


def test_prestop_times_out_when_a_worker_never_signals(prod: dict[str, dict], tmp_path: Path) -> None:
    deployment = prod["Deployment/litellm-proxy"]
    script = exec_command_script(first_container(deployment)["lifecycle"]["preStop"]["exec"]["command"])
    state_dir: Final = tmp_path / "drain"
    grace = 10
    graceful = 0.1
    budget: Final = min(graceful + 5.0, grace - max(1.0, min(grace * 0.2, 15.0)))
    worker_count = 2
    with _drain_server() as (server, received), _worker_processes(worker_count) as worker_pids:
        env = _prestop_env(server, state_dir, grace=str(grace), graceful=str(graceful), workers=worker_count)
        started: Final = time.monotonic()
        process: Final = subprocess.Popen(
            ["python3", "-c", script],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            _wait_for_drain_request(state_dir)
            wait_until(
                lambda: len(received) == worker_count * 4,
                timeout=5.0,
                message=f"expected worker_count * 4 drain requests in timeout case, got {len(received)}",
            )
            write_worker_status(state_dir, worker_pids[0])
            assert process.poll() is None, "preStop exited while a worker was still missing"
            process.wait(timeout=grace + 3)
            _, stderr = process.communicate(timeout=5)
            elapsed: Final = time.monotonic() - started
        finally:
            if process.poll() is None:
                process.kill()

    assert process.returncode == 0, stderr.decode()
    assert elapsed >= budget - 0.5, "preStop ignored its drain budget and returned before timeout"
    assert elapsed < grace, "preStop exceeded the termination grace budget while timing out"
    assert len(received) == worker_count * 4
    assert {path for path, _token in received} == {"/health/drain"}
