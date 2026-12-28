"""Shared rendering and object-parsing helpers for deploy tests."""

from __future__ import annotations

import base64
import json
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Final

import yaml

LAYER_ROOT: Final = Path(__file__).resolve().parents[2]
OVERLAYS: Final = LAYER_ROOT / "deploy" / "overlays"

# Prod-only config keys wiring the gateway to the dedicated cache and
# coordination Redis Services; dev keeps the shared base wiring.
PROD_STATE_CONFIG_KEYS: Final = frozenset(
    {
        "general_settings.coordination_redis.host",
        "general_settings.coordination_redis.port",
        "general_settings.coordination_redis.password",
        "general_settings.coordination_redis.max_connections",
        "general_settings.coordination_redis.socket_timeout",
        "litellm_settings.cache_params.host",
        "litellm_settings.cache_params.port",
    }
)


def render_overlay(overlay: str) -> list[dict]:
    result = subprocess.run(
        ["kubectl", "kustomize", str(OVERLAYS / overlay)],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"kubectl kustomize {overlay} failed:\n{result.stderr}")
    return [document for document in yaml.safe_load_all(result.stdout) if isinstance(document, dict)]


def by_key(documents: list[dict]) -> dict[str, dict]:
    return {f"{document['kind']}/{document['metadata']['name']}": document for document in documents}


def pod_spec(deployment: dict) -> dict:
    return deployment["spec"]["template"]["spec"]


def containers_by_name(deployment: dict) -> dict[str, dict]:
    return {container["name"]: container for container in pod_spec(deployment)["containers"]}


def container_by_name(deployment: dict, name: str) -> dict:
    return containers_by_name(deployment)[name]


def first_container(deployment: dict) -> dict:
    return pod_spec(deployment)["containers"][0]


def env_entries(container: dict) -> dict[str, dict]:
    return {entry["name"]: entry for entry in container.get("env", [])}


def env_sources(container: dict) -> dict[str, object]:
    sources: dict[str, object] = {}
    for entry in container.get("env", []):
        value_from = entry.get("valueFrom") or {}
        if "secretKeyRef" in value_from:
            ref = value_from["secretKeyRef"]
            sources[entry["name"]] = ("secret", ref["name"], ref["key"], bool(ref.get("optional", False)))
        elif "configMapKeyRef" in value_from:
            ref = value_from["configMapKeyRef"]
            sources[entry["name"]] = ("configmap", ref["name"], ref["key"], bool(ref.get("optional", False)))
        elif "fieldRef" in value_from:
            ref = value_from["fieldRef"]
            sources[entry["name"]] = ("field", ref["fieldPath"])
        elif "value" in entry:
            sources[entry["name"]] = ("value", entry["value"])
        elif value_from:
            sources[entry["name"]] = ("other", tuple(sorted(value_from)))
        else:
            sources[entry["name"]] = ("empty",)
    return sources


def secret_value(secret: dict, key: str) -> str:
    if key in (secret.get("stringData") or {}):
        return str(secret["stringData"][key])
    raw = (secret.get("data") or {}).get(key)
    return base64.b64decode(raw).decode() if raw else ""


def _iter_label_selectors(node: object):
    if isinstance(node, dict):
        if "matchLabels" in node or "matchExpressions" in node:
            yield node
        for child in node.values():
            yield from _iter_label_selectors(child)
    elif isinstance(node, list):
        for child in node:
            yield from _iter_label_selectors(child)


def selector_terms(document: dict) -> tuple[tuple[str, str, tuple[str, ...]], ...]:
    terms: list[tuple[str, str, tuple[str, ...]]] = []
    spec = document.get("spec") or {}
    selector = spec.get("selector")
    if isinstance(selector, dict):
        for key, value in selector.items():
            if isinstance(value, str):
                terms.append((key, "In", (value,)))
    for label_selector in _iter_label_selectors(document):
        match_labels = label_selector.get("matchLabels")
        if isinstance(match_labels, dict):
            for key, value in match_labels.items():
                terms.append((str(key), "In", (str(value),)))
        match_expressions = label_selector.get("matchExpressions")
        if isinstance(match_expressions, list):
            for expression in match_expressions:
                if isinstance(expression, dict):
                    values = tuple(str(value) for value in (expression.get("values") or ()))
                    terms.append((str(expression.get("key")), str(expression.get("operator")), values))
    return tuple(sorted(set(terms)))


_SUPPORTED_SELECTOR_OPERATORS: Final = frozenset({"In", "Equals", "NotIn", "NotEquals", "Exists", "DoesNotExist"})


def selector_labels(document: dict) -> tuple[str, ...]:
    values = {
        value
        for _key, operator, term_values in selector_terms(document)
        if operator in ("In", "Equals", "NotIn", "NotEquals")
        for value in term_values
    }
    return tuple(sorted(values))


def selector_targets_label(document: dict, key: str, value: str) -> bool:
    """Whether a pod labeled ``key=value`` satisfies the selector's requirements for ``key``.

    Unknown selector operators raise instead of being ignored: an operator this
    helper does not understand could hide a selector that matches prod pods.
    """
    terms = tuple(term for term in selector_terms(document) if term[0] == key)
    if not terms:
        return False
    for _term_key, operator, values in terms:
        if operator not in _SUPPORTED_SELECTOR_OPERATORS:
            raise ValueError(f"unsupported label selector operator: {operator!r}")
        if operator in ("In", "Equals") and value not in values:
            return False
        if operator in ("NotIn", "NotEquals") and value in values:
            return False
        if operator == "DoesNotExist":
            return False
    return True


def load_yaml_documents(path: Path) -> list[dict]:
    return [document for document in yaml.safe_load_all(path.read_text()) if isinstance(document, dict)]


def live_ingress_documents() -> list[dict]:
    documents: list[dict] = []
    for path in sorted((LAYER_ROOT / "deploy").glob("**/*ingress*.yaml")):
        if "rollback" in path.parts:
            continue
        documents.extend(document for document in load_yaml_documents(path) if document.get("kind") == "Ingress")
    return documents


def exec_command_script(probe_or_command: list[str]) -> str:
    assert probe_or_command[0] in ("python3", "python"), probe_or_command
    assert probe_or_command[1] == "-c", probe_or_command
    return "\n".join(probe_or_command[2:])


def worker_status_path(state_dir: Path, pid: int) -> Path:
    return state_dir / f"worker-{pid}.done"


def proc_start_time(pid: int) -> int | None:
    try:
        stat_fields: Final = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return int(stat_fields[19])
    except (OSError, ValueError, IndexError):
        return None


def write_worker_status(state_dir: Path, pid: int, *, start_time: int | None = None) -> Path:
    path: Final = worker_status_path(state_dir, pid)
    path.write_text(
        json.dumps(
            {
                "pid": pid,
                "start_time": proc_start_time(pid) if start_time is None else start_time,
                "drained_requests": 0,
                "timed_out": False,
                "elapsed_seconds": 0.0,
            }
        )
    )
    return path


def wait_until(predicate: Callable[[], bool], *, timeout: float, message: str) -> None:
    deadline: Final = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError(message)
        time.sleep(0.02)
