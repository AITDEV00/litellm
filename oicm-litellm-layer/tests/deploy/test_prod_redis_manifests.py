"""Prod Redis manifests: rollback-safe split into cache and coordination instances.

The existing single `litellm-redis` StatefulSet stays untouched as the rollback
target. The 8-worker gateway shape adds dedicated cache and coordination Redis
StatefulSets/Services that reuse the existing password Secret without rotating
credentials. These tests pin the split, sizing, Redis config, and connection
budgets against the 10k concurrency capacity plan.
"""

from __future__ import annotations

from pathlib import Path
from typing import Final

import pytest
import yaml
from tests.deploy.helpers import (
    by_key,
    env_entries,
    first_container,
    load_yaml_documents,
    render_overlay,
)

_LAYER_ROOT: Final = Path(__file__).resolve().parents[2]
_DEPLOY: Final = _LAYER_ROOT / "deploy"
_PROD_REDIS_DIR: Final = _DEPLOY / "prod"

_EXISTING_REDIS: Final = _PROD_REDIS_DIR / "litellm-redis.yaml"
_CACHE_REDIS: Final = _PROD_REDIS_DIR / "litellm-redis-cache.yaml"
_COORDINATION_REDIS: Final = _PROD_REDIS_DIR / "litellm-redis-coordination.yaml"

_CACHE_HOST: Final = "litellm-redis-cache.redis.svc.cluster.local"
_COORDINATION_HOST: Final = "litellm-redis-coordination.redis.svc.cluster.local"
_REDIS_PORT: Final = 6379
_REDIS_NAMESPACE: Final = "redis"
_REDIS_PASSWORD_SECRET: Final = "litellm-redis-password"


def _documents(path: Path) -> dict[str, dict]:
    return by_key(load_yaml_documents(path))


def _redis_conf(configmap: dict) -> str:
    return str(configmap["data"]["redis.conf"])


def _conf_values(configmap: dict) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in _redis_conf(configmap).splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = stripped.split(None, 1)
        values[parts[0]] = parts[1] if len(parts) > 1 else ""
    return values


def _conf_directives(configmap: dict, name: str) -> tuple[str, ...]:
    return tuple(
        line.strip()
        for line in _redis_conf(configmap).splitlines()
        if line.strip().startswith(f"{name} ")
    )


@pytest.fixture(scope="module")
def prod() -> dict[str, dict]:
    return by_key(render_overlay("prod"))


@pytest.mark.parametrize(
    "path,statefulset_name,service_name,configmap_name,storage",
    (
        (
            _EXISTING_REDIS,
            "litellm-redis",
            "litellm-redis",
            "litellm-redis-config",
            "5Gi",
        ),
        (
            _CACHE_REDIS,
            "litellm-redis-cache",
            "litellm-redis-cache",
            "litellm-redis-cache-config",
            "128Gi",
        ),
        (
            _COORDINATION_REDIS,
            "litellm-redis-coordination",
            "litellm-redis-coordination",
            "litellm-redis-coordination-config",
            "32Gi",
        ),
    ),
)
def test_redis_statefulsets_have_distinct_rollback_safe_identities(
    path: Path,
    statefulset_name: str,
    service_name: str,
    configmap_name: str,
    storage: str,
) -> None:
    docs = _documents(path)
    expected_objects = {
        f"ConfigMap/{configmap_name}",
        f"StatefulSet/{statefulset_name}",
        f"Service/{service_name}",
    }
    if path == _EXISTING_REDIS:
        expected_objects.add(f"Secret/{_REDIS_PASSWORD_SECRET}")
    assert set(docs) == expected_objects, (
        "Redis manifests must declare exactly their config/statefulset/service (plus the existing "
        "password Secret only in litellm-redis.yaml; new instances reuse that Secret)"
    )
    statefulset = docs[f"StatefulSet/{statefulset_name}"]
    service = docs[f"Service/{service_name}"]
    configmap = docs[f"ConfigMap/{configmap_name}"]
    assert statefulset["metadata"]["namespace"] == _REDIS_NAMESPACE
    assert service["metadata"]["namespace"] == _REDIS_NAMESPACE
    assert configmap["metadata"]["namespace"] == _REDIS_NAMESPACE

    label = statefulset["spec"]["selector"]["matchLabels"]["app"]
    assert statefulset["spec"]["template"]["metadata"]["labels"]["app"] == label
    assert service["spec"]["selector"]["app"] == label
    assert statefulset["spec"]["serviceName"] == service_name
    assert service["spec"]["ports"] == [
        {"name": "tcp-redis", "port": _REDIS_PORT, "targetPort": "redis", "protocol": "TCP"}
    ]

    pvc = statefulset["spec"]["volumeClaimTemplates"][0]
    assert pvc["metadata"]["name"] == "redis-data"
    assert pvc["spec"]["resources"]["requests"]["storage"] == storage
    assert pvc["spec"]["storageClassName"] == "longhorn-rwx-crypto-retain"

    volumes = {volume["name"]: volume for volume in statefulset["spec"]["template"]["spec"]["volumes"]}
    assert volumes["redis-password"]["secret"]["secretName"] == _REDIS_PASSWORD_SECRET
    assert volumes["config"]["configMap"]["name"] == configmap_name
    assert statefulset["spec"]["replicas"] == 1


def test_existing_litellm_redis_is_untouched_rollback_target() -> None:
    docs = _documents(_EXISTING_REDIS)
    config = _conf_values(docs["ConfigMap/litellm-redis-config"])
    assert config["maxmemory"] == "4gb"
    assert config["maxmemory-policy"] == "volatile-lru"
    pvc = docs["StatefulSet/litellm-redis"]["spec"]["volumeClaimTemplates"][0]
    assert pvc["spec"]["resources"]["requests"]["storage"] == "5Gi"


def test_cache_redis_config_is_sized_for_response_cache() -> None:
    docs = _documents(_CACHE_REDIS)
    config = _conf_values(docs["ConfigMap/litellm-redis-cache-config"])
    assert config["maxmemory"] == "32gb"
    assert config["maxmemory-policy"] == "volatile-lru"
    assert config["maxclients"] == "65536"
    assert config["tcp-backlog"] == "4096"
    assert config["io-threads"] == "3"
    assert config["hz"] == "20"
    assert _conf_directives(docs["ConfigMap/litellm-redis-cache-config"], "client-output-buffer-limit")
    assert any(
        directive.startswith("client-output-buffer-limit pubsub ")
        for directive in _conf_directives(docs["ConfigMap/litellm-redis-cache-config"], "client-output-buffer-limit")
    )

    resources = docs["StatefulSet/litellm-redis-cache"]["spec"]["template"]["spec"]["containers"][0]["resources"]
    assert resources == {
        "requests": {"cpu": "2", "memory": "8Gi"},
        "limits": {"cpu": "8", "memory": "48Gi"},
    }


def test_coordination_redis_config_is_noeviction_and_sized() -> None:
    docs = _documents(_COORDINATION_REDIS)
    config = _conf_values(docs["ConfigMap/litellm-redis-coordination-config"])
    assert config["maxmemory"] == "16gb"
    assert config["maxmemory-policy"] == "noeviction"
    assert config["maxclients"] == "32768"
    assert config["tcp-backlog"] == "4096"

    resources = docs["StatefulSet/litellm-redis-coordination"]["spec"]["template"]["spec"]["containers"][0][
        "resources"
    ]
    assert resources == {
        "requests": {"cpu": "2", "memory": "4Gi"},
        "limits": {"cpu": "4", "memory": "24Gi"},
    }


def test_prod_config_points_at_dedicated_redis_services(prod: dict[str, dict]) -> None:
    config = yaml.safe_load(prod["ConfigMap/litellm-config"]["data"]["config.yaml"])
    cache_params = config["litellm_settings"]["cache_params"]
    assert cache_params["host"] == _CACHE_HOST
    assert cache_params["port"] == _REDIS_PORT
    assert cache_params["cache_streaming_responses"] is True
    assert cache_params["max_response_bytes"] == 65536

    coordination = config["general_settings"]["coordination_redis"]
    assert coordination["host"] == _COORDINATION_HOST
    assert coordination["port"] == _REDIS_PORT
    assert coordination["password"] == "os.environ/REDIS_PASSWORD"
    assert coordination["max_connections"] == 128
    assert coordination["socket_timeout"] == cache_params["socket_timeout"]

    # The password Secret reference stays the existing shared wiring, and the
    # deployment's base REDIS_HOST stays the existing rollback target.
    gateway_env = env_entries(first_container(prod["Deployment/litellm-proxy"]))
    assert gateway_env["REDIS_PASSWORD"]["valueFrom"]["secretKeyRef"]["name"] == _REDIS_PASSWORD_SECRET
    assert gateway_env["REDIS_HOST"]["value"] == "litellm-redis.redis.svc.cluster.local"


def test_redis_connection_pools_fit_under_maxclients_with_headroom(
    prod: dict[str, dict],
) -> None:
    deployment = prod["Deployment/litellm-proxy"]
    replicas = deployment["spec"]["replicas"]
    command = first_container(deployment)["command"]
    workers = int(command[command.index("--num_workers") + 1])

    config = yaml.safe_load(prod["ConfigMap/litellm-config"]["data"]["config.yaml"])
    cache_pool = config["litellm_settings"]["cache_params"]["max_connections"]
    coordination_pool = config["general_settings"]["coordination_redis"]["max_connections"]
    assert isinstance(cache_pool, int) and cache_pool > 0
    assert isinstance(coordination_pool, int) and coordination_pool > 0

    cache_docs = _documents(_CACHE_REDIS)
    coordination_docs = _documents(_COORDINATION_REDIS)
    cache_maxclients = int(_conf_values(cache_docs["ConfigMap/litellm-redis-cache-config"])["maxclients"])
    coordination_maxclients = int(
        _conf_values(coordination_docs["ConfigMap/litellm-redis-coordination-config"])["maxclients"]
    )

    for label, pool, maxclients in (
        ("cache", cache_pool, cache_maxclients),
        ("coordination", coordination_pool, coordination_maxclients),
    ):
        for pods in (replicas, replicas + 1):
            demand = 2 * pods * workers * pool
            assert demand <= int(maxclients * 0.7), (
                f"{label} Redis with {pods} pods x {workers} workers x {pool} sync+async pools demands {demand} "
                f"of maxclients={maxclients}, leaving under 30% headroom"
            )
