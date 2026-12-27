#!/usr/bin/env python3
# ruff: noqa: T201  -- CLI watcher prints capture progress
"""Temporary prod gateway restart capture.

Polls Kubernetes for prod litellm-proxy pod changes. On a container restart,
pod replacement, termination, or removal it records a tar.gz bundle with
deployment/pod/ReplicaSet JSON, namespace events, container logs (current and
previous), preStop process-state markers, and Prometheus instant plus range
results, then uploads the bundle to RustFS.
"""

from __future__ import annotations

import datetime as dt
import io
import json
import os
import tarfile
import time
import traceback
import uuid
from pathlib import Path
from typing import Final

import boto3
import requests
from botocore.config import Config
from botocore.exceptions import ClientError
from requests import PreparedRequest
from requests.auth import AuthBase

NAMESPACE: Final = os.getenv("CAPTURE_NAMESPACE", "adeo-litellm")
LABEL_SELECTOR: Final = os.getenv("CAPTURE_LABEL_SELECTOR", "app=litellm-proxy")
DEPLOYMENT_NAME: Final = os.getenv("CAPTURE_DEPLOYMENT", "litellm-proxy")
K8S_API: Final = os.getenv("KUBERNETES_API", "https://kubernetes.default.svc").rstrip("/")
PROMETHEUS_URL: Final = os.getenv(
    "PROMETHEUS_URL", "http://kube-prometheus-stack-prometheus.kube-prometheus-stack:9090"
).rstrip("/")
BUCKET: Final = os.getenv("RESTART_CAPTURE_BUCKET", "litellm-restart-capture")
PREFIX: Final = os.getenv("RESTART_CAPTURE_PREFIX", "gateway-restart-capture").strip("/")
POLL_SECONDS: Final = float(os.getenv("CAPTURE_POLL_SECONDS", "5"))
PROM_LOOKBACK_SECONDS: Final = int(os.getenv("CAPTURE_PROM_LOOKBACK_SECONDS", "1800"))
LOG_TAIL_LINES: Final = int(os.getenv("CAPTURE_LOG_TAIL_LINES", "10000"))
REQUEST_TIMEOUT: Final = float(os.getenv("CAPTURE_REQUEST_TIMEOUT_SECONDS", "60"))
PRESTOP_MARKER: Final = "RESTART_CAPTURE_PRESTOP_STATE "

PROM_QUERIES: Final = {
    "pod_restarts": f'kube_pod_container_status_restarts_total{{namespace="{NAMESPACE}",pod=~"{DEPLOYMENT_NAME}-.*"}}',
    "pod_last_terminated_reason": f'kube_pod_container_status_last_terminated_reason{{namespace="{NAMESPACE}",pod=~"{DEPLOYMENT_NAME}-.*"}}',
    "pod_last_terminated_exitcode": f'kube_pod_container_status_last_terminated_exitcode{{namespace="{NAMESPACE}",pod=~"{DEPLOYMENT_NAME}-.*"}}',
    "pod_last_terminated_timestamp": f'kube_pod_container_status_last_terminated_timestamp{{namespace="{NAMESPACE}",pod=~"{DEPLOYMENT_NAME}-.*"}}',
    "pod_phase": f'kube_pod_status_phase{{namespace="{NAMESPACE}",pod=~"{DEPLOYMENT_NAME}-.*"}}',
    "pod_ready": f'kube_pod_status_ready{{namespace="{NAMESPACE}",pod=~"{DEPLOYMENT_NAME}-.*"}}',
    "container_ready": f'kube_pod_container_status_ready{{namespace="{NAMESPACE}",pod=~"{DEPLOYMENT_NAME}-.*"}}',
    "in_flight": 'litellm_in_flight_requests{job="litellm-proxy"}',
    "in_flight_by_pod": 'sum by(pod)(litellm_in_flight_requests{job="litellm-proxy"})',
    "queue_p95": 'histogram_quantile(0.95, sum by(le)(rate(litellm_request_queue_time_seconds_bucket{job="litellm-proxy"}[2m])))',
    "queue_p99": 'histogram_quantile(0.99, sum by(le)(rate(litellm_request_queue_time_seconds_bucket{job="litellm-proxy"}[2m])))',
    "requests_rate": 'sum(rate(litellm_requests_metric_total{job="litellm-proxy"}[2m]))',
    "total_latency_p95": 'histogram_quantile(0.95, sum by(le)(rate(litellm_request_total_latency_metric_bucket{job="litellm-proxy"}[2m])))',
    "overhead_latency_p95": 'histogram_quantile(0.95, sum by(le)(rate(litellm_overhead_latency_metric_bucket{job="litellm-proxy"}[2m])))',
    "proxy_requests": 'litellm_proxy_total_requests_metric_total{job="litellm-proxy"}',
    "proxy_failed_requests": 'litellm_proxy_failed_requests_metric_total{job="litellm-proxy"}',
    "prober_probe_total": "prober_probe_total",
    "prober_probe_duration": "prober_probe_duration_seconds",
    "cpu_by_pod": f'sum by(pod)(rate(container_cpu_usage_seconds_total{{namespace="{NAMESPACE}",container="litellm",pod=~"{DEPLOYMENT_NAME}-.*"}}[2m]))',
    "memory_by_pod": f'sum by(pod)(container_memory_working_set_bytes{{namespace="{NAMESPACE}",container="litellm",pod=~"{DEPLOYMENT_NAME}-.*"}})',
    "throttling_by_pod": f'sum by(pod)(rate(container_cpu_cfs_throttled_periods_total{{namespace="{NAMESPACE}",container="litellm",pod=~"{DEPLOYMENT_NAME}-.*"}}[2m]))',
    "metrics_scrape_duration": 'max(scrape_duration_seconds{job=~"litellm-proxy.*"})',
    "postgres_max_tx": f'max(cnpg_backends_max_tx_duration_seconds{{namespace="{NAMESPACE}"}})',
    "postgres_waiting": f'sum(cnpg_backends_waiting_total{{namespace="{NAMESPACE}"}})',
    "postgres_backends": f'sum(cnpg_backends_total{{namespace="{NAMESPACE}"}})',
}


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


class _ProjectedServiceAccountToken(AuthBase):
    def __init__(self, token_path: Path) -> None:
        self._token_path = token_path

    def __call__(self, request: PreparedRequest) -> PreparedRequest:
        request.headers["Authorization"] = "Bearer " + self._token_path.read_text().strip()
        return request


def k8s_session() -> requests.Session:
    session = requests.Session()
    service_account_dir = Path("/var/run/secrets/kubernetes.io/serviceaccount")
    session.verify = str(service_account_dir / "ca.crt")
    session.auth = _ProjectedServiceAccountToken(service_account_dir / "token")
    return session


def get_json(session: requests.Session, path: str, params: dict[str, str] | None = None) -> dict:
    response = session.get(K8S_API + path, params=params, timeout=REQUEST_TIMEOUT)
    response.raise_for_status()
    return response.json()


def get_text(session: requests.Session, path: str, params: dict[str, str]) -> dict:
    try:
        response = session.get(K8S_API + path, params=params, timeout=REQUEST_TIMEOUT)
    except requests.RequestException as exc:
        return {"ok": False, "error": str(exc)}
    if response.status_code == 200:
        return {"ok": True, "text": response.text}
    return {"ok": False, "status": response.status_code, "body": response.text[:1000]}


def prom_get(session: requests.Session, path: str, params: dict[str, str]) -> object:
    response = session.get(PROMETHEUS_URL + path, params=params, timeout=REQUEST_TIMEOUT)
    response.raise_for_status()
    payload = response.json()
    if payload.get("status") != "success":
        raise RuntimeError(f"prometheus error: {payload}")
    return payload.get("data")


def list_pods(session: requests.Session) -> list[dict]:
    payload = get_json(
        session,
        f"/api/v1/namespaces/{NAMESPACE}/pods",
        {"labelSelector": LABEL_SELECTOR},
    )
    return list(payload.get("items") or [])


def pod_snapshot(pods: list[dict]) -> dict:
    snapshot: dict = {}
    for pod in pods:
        metadata = pod.get("metadata") or {}
        spec = pod.get("spec") or {}
        status = pod.get("status") or {}
        containers: dict = {}
        for container in status.get("containerStatuses") or []:
            last_terminated = (container.get("lastState") or {}).get("terminated") or {}
            containers[container.get("name")] = {
                "restart_count": container.get("restartCount", 0),
                "last_terminated_at": last_terminated.get("finishedAt"),
                "last_terminated_reason": last_terminated.get("reason"),
                "last_exit_code": last_terminated.get("exitCode"),
                "ready": container.get("ready"),
                "started_at": ((container.get("state") or {}).get("running") or {}).get("startedAt"),
                "image": container.get("image"),
                "image_id": container.get("imageID"),
            }
        snapshot[metadata.get("name")] = {
            "uid": metadata.get("uid"),
            "node": spec.get("nodeName"),
            "phase": status.get("phase"),
            "created_at": metadata.get("creationTimestamp"),
            "deletion_timestamp": metadata.get("deletionTimestamp"),
            "containers": containers,
        }
    return snapshot


def detect_changes(previous: dict, current: dict) -> list[dict]:
    changes: list[dict] = []
    for name, pod in current.items():
        old = previous.get(name)
        if old is None:
            changes.append(
                {
                    "kind": "pod_added",
                    "pod": name,
                    "uid": pod.get("uid"),
                    "node": pod.get("node"),
                    "phase": pod.get("phase"),
                }
            )
            continue
        if old.get("uid") != pod.get("uid"):
            changes.append(
                {
                    "kind": "pod_replaced",
                    "pod": name,
                    "old_uid": old.get("uid"),
                    "uid": pod.get("uid"),
                }
            )
            continue
        if not old.get("deletion_timestamp") and pod.get("deletion_timestamp"):
            changes.append(
                {
                    "kind": "pod_terminating",
                    "pod": name,
                    "uid": pod.get("uid"),
                    "deletion_timestamp": pod.get("deletion_timestamp"),
                }
            )
        for container_name, container in (pod.get("containers") or {}).items():
            old_container = (old.get("containers") or {}).get(container_name) or {}
            if container.get("restart_count", 0) > old_container.get("restart_count", 0):
                changes.append(
                    {
                        "kind": "container_restarted",
                        "pod": name,
                        "container": container_name,
                        "old_restart_count": old_container.get("restart_count", 0),
                        "restart_count": container.get("restart_count"),
                        "last_terminated_at": container.get("last_terminated_at"),
                        "last_terminated_reason": container.get("last_terminated_reason"),
                        "last_exit_code": container.get("last_exit_code"),
                    }
                )
    for name, old in previous.items():
        if name not in current:
            changes.append(
                {
                    "kind": "pod_removed",
                    "pod": name,
                    "uid": old.get("uid"),
                    "node": old.get("node"),
                }
            )
    return changes


def collect_events(session: requests.Session, relevant_names: set[str]) -> dict:
    try:
        payload = get_json(session, f"/api/v1/namespaces/{NAMESPACE}/events")
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    filtered = []
    for event in payload.get("items") or []:
        involved = event.get("involvedObject") or {}
        object_name = involved.get("name") or ""
        if object_name in relevant_names or object_name.startswith(DEPLOYMENT_NAME + "-"):
            filtered.append(event)
    return {"ok": True, "items": filtered}


def collect_logs(session: requests.Session, pods: list[dict]) -> tuple[dict, list[dict], list[str]]:
    files: dict[str, str] = {}
    errors: list[str] = []
    prestop_states: list[dict] = []
    for pod in pods:
        pod_name = (pod.get("metadata") or {}).get("name")
        if not pod_name:
            continue
        for container in (pod.get("spec") or {}).get("containers") or []:
            container_name = container.get("name")
            if not container_name:
                continue
            for previous in (False, True):
                label = "previous" if previous else "current"
                params = {
                    "container": container_name,
                    "tailLines": str(LOG_TAIL_LINES),
                    "timestamps": "true",
                }
                if previous:
                    params["previous"] = "true"
                result = get_text(
                    session,
                    f"/api/v1/namespaces/{NAMESPACE}/pods/{pod_name}/log",
                    params,
                )
                if not result.get("ok"):
                    if (
                        previous
                        and result.get("status") == 400
                        and "previous terminated container" in str(result.get("body", ""))
                    ):
                        continue
                    errors.append(f"log {pod_name}/{container_name}/{label}: {result}")
                    continue
                text = result.get("text") or ""
                files[f"logs/{pod_name}/{container_name}-{label}.log"] = text
                for line in text.splitlines():
                    marker_index = line.find(PRESTOP_MARKER)
                    if marker_index < 0:
                        continue
                    raw_state = line[marker_index + len(PRESTOP_MARKER) :].strip()
                    try:
                        state = json.loads(raw_state)
                    except json.JSONDecodeError:
                        state = {"raw": raw_state[:2000]}
                    prestop_states.append(
                        {
                            "pod": pod_name,
                            "container": container_name,
                            "source": label,
                            "state": state,
                        }
                    )
    return files, prestop_states, errors


def collect_metrics() -> dict:
    session = requests.Session()
    now = time.time()
    metrics: dict = {"queries": PROM_QUERIES, "instant": {}, "range": {}, "errors": {}}
    for name, query in PROM_QUERIES.items():
        try:
            metrics["instant"][name] = prom_get(session, "/api/v1/query", {"query": query, "time": str(now)})
            metrics["range"][name] = prom_get(
                session,
                "/api/v1/query_range",
                {
                    "query": query,
                    "start": str(now - PROM_LOOKBACK_SECONDS),
                    "end": str(now),
                    "step": "15s",
                },
            )
        except Exception as exc:
            metrics["errors"][name] = str(exc)
    return metrics


def collect_capture(
    session: requests.Session,
    changes: list[dict],
    triggered_at: dt.datetime,
    pods: list[dict],
) -> tuple[str, dict[str, str]]:
    files: dict[str, str] = {}
    errors: list[str] = []
    pod_names = sorted(str((pod.get("metadata") or {}).get("name")) for pod in pods if pod.get("metadata"))

    files["pods.json"] = json.dumps(pods, indent=2, sort_keys=True)
    try:
        deployment = get_json(
            session,
            f"/apis/apps/v1/namespaces/{NAMESPACE}/deployments/{DEPLOYMENT_NAME}",
        )
        files["deployment.json"] = json.dumps(deployment, indent=2, sort_keys=True)
    except Exception as exc:
        deployment = {}
        errors.append(f"deployment: {exc}")

    replicaset_names: set[str] = set()
    try:
        replicasets = get_json(
            session,
            f"/apis/apps/v1/namespaces/{NAMESPACE}/replicasets",
            {"labelSelector": LABEL_SELECTOR},
        )
        files["replicasets.json"] = json.dumps(replicasets, indent=2, sort_keys=True)
        replicaset_names = {
            str((item.get("metadata") or {}).get("name"))
            for item in replicasets.get("items") or []
            if item.get("metadata")
        }
    except Exception as exc:
        errors.append(f"replicasets: {exc}")

    relevant_names = set(pod_names) | {DEPLOYMENT_NAME} | replicaset_names
    events = collect_events(session, relevant_names)
    files["events.json"] = json.dumps(events, indent=2, sort_keys=True)
    if not events.get("ok"):
        errors.append(f"events: {events.get('error')}")

    log_files, prestop_states, log_errors = collect_logs(session, pods)
    files.update(log_files)
    errors.extend(log_errors)
    files["prestop_process_state.json"] = json.dumps(prestop_states, indent=2, sort_keys=True)

    metrics = collect_metrics()
    files["metrics.json"] = json.dumps(metrics, indent=2, sort_keys=True)
    errors.extend(f"metrics {name}: {error}" for name, error in (metrics.get("errors") or {}).items())

    capture_id = triggered_at.strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
    summary = {
        "capture_id": capture_id,
        "triggered_at": triggered_at.isoformat(),
        "watcher_pod": os.environ.get("HOSTNAME"),
        "changes": changes,
        "pod_names": pod_names,
        "deployment_replicas": (deployment.get("spec") or {}).get("replicas"),
        "deployment_generation": (deployment.get("metadata") or {}).get("generation"),
        "prestop_state_count": len(prestop_states),
        "errors": errors,
        "files": sorted(files),
    }
    files["summary.json"] = json.dumps(summary, indent=2, sort_keys=True)
    return capture_id, files


def build_tar_gz(files: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name in sorted(files):
            data = files[name].encode("utf-8", errors="replace")
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            info.mtime = int(time.time())
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def s3_client():
    return boto3.client(
        "s3",
        endpoint_url=os.environ["RUSTFS_ENDPOINT_URL"],
        aws_access_key_id=os.environ["RUSTFS_ACCESS_KEY"],
        aws_secret_access_key=os.environ["RUSTFS_SECRET_KEY"],
        region_name="us-east-1",
        config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
    )


def ensure_bucket(client) -> None:
    try:
        client.head_bucket(Bucket=BUCKET)
        return
    except ClientError:
        pass
    try:
        client.create_bucket(Bucket=BUCKET)
    except ClientError as exc:
        code = (exc.response.get("Error") or {}).get("Code")
        if code not in ("BucketAlreadyOwnedByYou", "BucketAlreadyExists"):
            raise


def upload_capture(client, capture_id: str, files: dict[str, str]) -> str:
    timestamp = utc_now()
    key = f"{PREFIX}/{timestamp:%Y/%m/%d}/{capture_id}.tar.gz"
    client.put_object(
        Bucket=BUCKET,
        Key=key,
        Body=build_tar_gz(files),
        ContentType="application/gzip",
    )
    latest_key = f"{PREFIX}/latest.json"
    client.put_object(
        Bucket=BUCKET,
        Key=latest_key,
        Body=files.get("summary.json", "{}").encode("utf-8"),
        ContentType="application/json",
    )
    return key


def main() -> None:
    print(
        f"restart-capture starting namespace={NAMESPACE} selector={LABEL_SELECTOR} bucket={BUCKET}",
        flush=True,
    )
    session = k8s_session()
    client = s3_client()
    ensure_bucket(client)
    previous: dict | None = None
    while True:
        try:
            pods = list_pods(session)
            current = pod_snapshot(pods)
            if previous is None:
                previous = current
                print(f"restart-capture baseline pods={sorted(current)}", flush=True)
            else:
                changes = detect_changes(previous, current)
                if changes:
                    print(f"restart-capture detected {json.dumps(changes)}", flush=True)
                    if any(change.get("kind") == "pod_terminating" for change in changes):
                        time.sleep(10)
                    triggered_at = utc_now()
                    capture_id, files = collect_capture(session, changes, triggered_at, pods)
                    key = upload_capture(client, capture_id, files)
                    print(f"restart-capture uploaded {key}", flush=True)
                previous = current
        except Exception:
            traceback.print_exc()
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
