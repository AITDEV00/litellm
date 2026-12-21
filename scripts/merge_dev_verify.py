"""Deterministic post-commit verification of the dev deployment.

Builds and rolls the merged image to dev, checks the built image's frozen Python
environment, exercises every model/API surface and custom feature contract, checks
the MCP broker and discovery controller, and verifies prod images stayed
untouched. Writes an auditable report to .git/upstream-merge-verification.json.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import subprocess
import sys
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Final

import httpx
import yaml

NAMESPACE_DEV: Final = "adeo-litellm"
GATEWAY_DEPLOYMENT_DEV: Final = "litellm-proxy-dev"
GATEWAY_SERVICE_DEV: Final = "litellm-proxy-dev"
BROKER_SERVICE_DEV: Final = "litellm-mcp-broker-dev"
BROKER_SECRET_DEV: Final = "litellm-mcp-source-broker-dev"
CONTROLLER_DEPLOYMENT_DEV: Final = "oicm-discovery-controller-dev"
PROD_DEPLOYMENTS: Final = ("litellm-proxy", "litellm-mcp-broker", "oicm-discovery-controller")
REPORT_NAME: Final = "upstream-merge-verification.json"

DEFAULT_BUILD_ARGS: Final = "--add-host=codeload.github.com:20.233.83.150"
BROKER_REBUILD_PREFIXES: Final = (
    "litellm/proxy/mcp_source_broker/",
    "oicm-litellm-layer/deploy/overlays/dev/mcp-source-broker/Dockerfile",
)
SIDECAR_REBUILD_PREFIXES: Final = ("oicm-litellm-layer/mcp-source-link/",)
CONTROLLER_SOURCE_PREFIXES: Final = (
    "oicm-litellm-layer/controller/",
    "oicm-litellm-layer/hooks/",
)
CONTROLLER_DEPLOY_PREFIXES: Final = (
    "oicm-litellm-layer/deploy/dev/discovery-controller-dev.yaml",
    "oicm-litellm-layer/deploy/dev/oicm-exclusions-dev.yaml",
    "oicm-litellm-layer/deploy/oicm/sources.yaml",
)


@dataclass(frozen=True, slots=True)
class PortForward:
    process: subprocess.Popen[str]
    local_port: int


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def _git_dir(repo: Path) -> Path:
    raw = _git(repo, "rev-parse", "--git-dir").strip()
    path = Path(raw)
    return path if path.is_absolute() else repo / path


def _kube_env() -> dict[str, str]:
    env = os.environ.copy()
    env.setdefault("KUBECONFIG", str(Path.home() / ".kube" / "oicm-alain.conf"))
    return env


def _run(
    argv: Sequence[str],
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
    timeout: int = 1800,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(argv),
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _must(label: str, argv: Sequence[str], *, cwd: Path, env: dict[str, str] | None = None, timeout: int = 1800) -> str:
    result = _run(argv, cwd=cwd, env=env, timeout=timeout)
    if result.returncode != 0:
        detail = (result.stderr.strip() or result.stdout.strip())[-4000:]
        raise RuntimeError(f"{label} failed (exit {result.returncode}): {detail}")
    return result.stdout


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_http(url: str, *, timeout: float = 60.0, expected: set[int] | None = None) -> bool:
    wanted = expected or {200}
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with httpx.Client(timeout=3.0, verify=False) as client:
                response = client.get(url)
            if response.status_code in wanted:
                return True
        except httpx.HTTPError:
            pass
        time.sleep(0.5)
    return False


def _start_port_forward(namespace: str, service: str, remote_port: int, env: dict[str, str]) -> PortForward:
    local_port = _free_port()
    process = subprocess.Popen(
        [
            "kubectl",
            "-n",
            namespace,
            "port-forward",
            f"svc/{service}",
            f"{local_port}:{remote_port}",
        ],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    return PortForward(process=process, local_port=local_port)


def _stop_forward(forward: PortForward | None) -> None:
    if forward is None:
        return
    forward.process.terminate()
    try:
        forward.process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        forward.process.kill()


def _prod_images(env: dict[str, str]) -> dict[str, str]:
    images: dict[str, str] = {}
    for name in PROD_DEPLOYMENTS:
        output = _must(
            f"prod image read {name}",
            [
                "kubectl",
                "-n",
                NAMESPACE_DEV,
                "get",
                "deployment",
                name,
                "-o",
                "jsonpath={range .spec.template.spec.containers[*]}{.name}={.image}{\"\\n\"}{end}",
            ],
            cwd=Path.cwd(),
            env=env,
            timeout=60,
        )
        images[name] = ",".join(line.strip() for line in output.splitlines() if line.strip())
    return images


def _dev_pod_image(env: dict[str, str], deployment: str) -> str:
    return _must(
        f"dev image read {deployment}",
        [
            "kubectl",
            "-n",
            NAMESPACE_DEV,
            "get",
            "pods",
            "-l",
            f"app={deployment}",
            "-o",
            "jsonpath={.items[0].status.containerStatuses[*].imageID}",
        ],
        cwd=Path.cwd(),
        env=env,
        timeout=60,
    ).strip()


def _manifest_images(path: Path) -> set[str]:
    text = path.read_text(encoding="utf-8")
    return {match.group(1) for match in re.finditer(r"^\s*image:\s+(\S+)", text, re.MULTILINE)}


def _dev_deployment_images(env: dict[str, str], deployment: str) -> dict[str, str]:
    output = _must(
        f"dev deployment image read {deployment}",
        [
            "kubectl",
            "-n",
            NAMESPACE_DEV,
            "get",
            "deployment",
            deployment,
            "-o",
            "jsonpath={range .spec.template.spec.containers[*]}{.name}={.image}{\"\\n\"}{end}",
        ],
        cwd=Path.cwd(),
        env=env,
        timeout=60,
    )
    return dict(
        (name, image)
        for line in output.splitlines()
        if "=" in line
        for name, image in (line.split("=", 1),)
    )


def _manifest_gateway_image(repo: Path) -> str:
    manifest = repo / "oicm-litellm-layer" / "deploy" / "base" / "gateway" / "proxy" / "deployment.yaml"
    match = re.search(r"^\s*image:\s+(\S+)", manifest.read_text(encoding="utf-8"), re.MULTILINE)
    if match is None:
        raise RuntimeError(f"no gateway image found in {manifest}")
    return match.group(1)


def _master_key(repo: Path) -> str:
    env_value = os.environ.get("MASTER_KEY") or os.environ.get("LITELLM_MASTER_KEY")
    if env_value:
        return env_value
    script = repo / "oicm-litellm-layer" / "scripts" / "get_master_key.py"
    return _must("master key lookup", [sys.executable, str(script)], cwd=repo, timeout=60).strip()


def _load_models(repo: Path) -> list[dict[str, object]]:
    data = yaml.safe_load((repo / "oicm-litellm-layer" / "contracts" / "models.yaml").read_text(encoding="utf-8"))
    return list(data.get("models", []))


def _head_parent(repo: Path) -> str | None:
    result = _run(["git", "rev-parse", "--verify", "HEAD^"], cwd=repo, timeout=30)
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def _changed_paths(repo: Path, previous: dict[str, object] | None, head: str) -> set[str] | None:
    base = previous.get("head") if isinstance(previous, dict) else None
    if not isinstance(base, str) or not base:
        base = _head_parent(repo)
    if not base:
        return None
    result = _run(["git", "diff", "--name-only", f"{base}..{head}"], cwd=repo, timeout=60)
    if result.returncode != 0:
        return None
    return {line.strip() for line in result.stdout.splitlines() if line.strip()}


def _needs_rebuild(changed: set[str] | None, prefixes: Sequence[str]) -> bool:
    if changed is None:
        return True
    return any(path.startswith(prefix) for path in changed for prefix in prefixes)


def _broker_rebuild_reason(
    changed: set[str] | None,
    *,
    gateway_pod_image_before: str,
    gateway_pod_image_after: str,
) -> str | None:
    if gateway_pod_image_before != gateway_pod_image_after:
        return "gateway base image changed"
    if _needs_rebuild(changed, BROKER_REBUILD_PREFIXES):
        return "broker source changed"
    return None


def _write_report(path: Path, report: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _mint_key(gateway_base: str, master_key: str, head: str) -> tuple[str, str]:
    alias = f"merge-verify-{head[:8]}-{uuid.uuid4().hex[:8]}"
    with httpx.Client(
        base_url=gateway_base,
        headers={"Authorization": f"Bearer {master_key}"},
        timeout=60.0,
        verify=False,
    ) as client:
        response = client.post("/key/generate", json={"key_alias": alias, "key_type": "llm_api"})
    if response.status_code >= 400:
        raise RuntimeError(f"key generate failed: {response.status_code} {response.text[:500]}")
    key = response.json().get("key")
    if not isinstance(key, str) or not key:
        raise RuntimeError(f"key generate returned no key: {response.text[:500]}")
    return key, alias


def _delete_key(gateway_base: str, master_key: str, key: str) -> None:
    with httpx.Client(
        base_url=gateway_base,
        headers={"Authorization": f"Bearer {master_key}"},
        timeout=60.0,
        verify=False,
    ) as client:
        client.post("/key/delete", json={"keys": [key]})


def verify(
    repo: Path,
    *,
    build: bool = True,
    previous_report: dict[str, object] | None = None,
) -> dict[str, object]:
    head = _git(repo, "rev-parse", "HEAD").strip()
    branch = _git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip()
    started_at = datetime.now(timezone.utc).isoformat()
    env = _kube_env()
    layer = repo / "oicm-litellm-layer"
    report: dict[str, object] = {
        "version": 1,
        "head": head,
        "branch": branch,
        "status": "failed",
        "started_at": started_at,
    }
    gateway_forward: PortForward | None = None
    compute_forward: PortForward | None = None
    broker_control_forward: PortForward | None = None
    broker_data_forward: PortForward | None = None
    temp_key: str | None = None
    master_key: str | None = None
    gateway_base: str | None = None

    try:
        prod_before = _prod_images(env)
        report["prod_images_before"] = prod_before
        gateway_pod_image_before = _dev_pod_image(env, GATEWAY_DEPLOYMENT_DEV)
        report["gateway_pod_image_id_before"] = gateway_pod_image_before

        changed = _changed_paths(repo, previous_report, head)
        rebuild_sidecar = _needs_rebuild(changed, SIDECAR_REBUILD_PREFIXES)
        rebuild_controller = _needs_rebuild(changed, CONTROLLER_SOURCE_PREFIXES)
        deploy_controller = _needs_rebuild(changed, CONTROLLER_DEPLOY_PREFIXES)

        make_env = env.copy()
        make_env.setdefault("LITELLM_SRC_BUILD_ARGS", DEFAULT_BUILD_ARGS)
        if build:
            report["gateway_build"] = _must(
                "dev gateway build/roll",
                ["make", "-C", str(layer), "litellm-src-release-dev"],
                cwd=repo,
                env=make_env,
                timeout=3600,
            )[-2000:]
        _must(
            "dev gateway rollout status",
            [
                "kubectl",
                "-n",
                NAMESPACE_DEV,
                "rollout",
                "status",
                f"deployment/{GATEWAY_DEPLOYMENT_DEV}",
                "--timeout=300s",
            ],
            cwd=repo,
            env=env,
            timeout=360,
        )

        gateway_image = _manifest_gateway_image(repo)
        gateway_pod_image_after = _dev_pod_image(env, GATEWAY_DEPLOYMENT_DEV)
        report["gateway_image"] = gateway_image
        report["gateway_pod_image_id"] = gateway_pod_image_after
        broker_reason = _broker_rebuild_reason(
            changed,
            gateway_pod_image_before=gateway_pod_image_before,
            gateway_pod_image_after=gateway_pod_image_after,
        )
        rebuild_broker = broker_reason is not None
        report["broker_rebuild_reason"] = broker_reason

        report["built_image_imports"] = _must(
            "built image imports",
            [sys.executable, str(repo / "scripts" / "merge_dependency_audit.py"), "--repo", str(repo), "--image", gateway_image],
            cwd=repo,
            timeout=300,
        ).strip()

        if rebuild_sidecar:
            report["sidecar_release"] = _must(
                "mcp sidecar release",
                ["make", "-C", str(layer), "mcp-sidecar-release"],
                cwd=repo,
                env=make_env,
                timeout=1800,
            )[-1000:]
        if rebuild_broker:
            report["broker_release"] = _must(
                "mcp broker release",
                ["make", "-C", str(layer), "mcp-broker-release-dev"],
                cwd=repo,
                env=make_env,
                timeout=1800,
            )[-1000:]
        if rebuild_broker or rebuild_sidecar:
            report["broker_overlay_apply"] = _must(
                "mcp broker overlay apply",
                ["kubectl", "apply", "-k", str(layer / "deploy" / "overlays" / "dev" / "mcp-source-broker")],
                cwd=repo,
                env=env,
                timeout=180,
            )[-1000:]
        _must(
            "mcp broker rollout status",
            [
                "kubectl",
                "-n",
                NAMESPACE_DEV,
                "rollout",
                "status",
                f"deployment/{BROKER_SERVICE_DEV}",
                "--timeout=300s",
            ],
            cwd=repo,
            env=env,
            timeout=360,
        )
        report["broker_pod_image_ids"] = _dev_pod_image(env, BROKER_SERVICE_DEV)
        broker_actual = _dev_deployment_images(env, BROKER_SERVICE_DEV)
        broker_expected = _manifest_images(layer / "deploy" / "overlays" / "dev" / "mcp-source-broker" / "broker.yaml")
        broker_expected |= _manifest_images(
            layer / "deploy" / "overlays" / "dev" / "mcp-source-broker" / "source-link-patch.yaml"
        )
        report["broker_deployment_images"] = broker_actual
        if set(broker_actual.values()) != broker_expected:
            raise RuntimeError(
                f"dev broker deployment images do not match the pinned overlay: "
                f"cluster={broker_actual} manifest={sorted(broker_expected)}"
            )

        if rebuild_controller:
            report["controller_release"] = _must(
                "controller deploy",
                ["make", "-C", str(layer), "controller-deploy-dev"],
                cwd=repo,
                env=make_env,
                timeout=1800,
            )[-1000:]
        elif deploy_controller:
            report["controller_config_apply"] = _must(
                "controller manifest apply",
                ["make", "-C", str(layer), "dev-controller"],
                cwd=repo,
                env=make_env,
                timeout=600,
            )[-1000:]
        report["controller_ready"] = _must(
            "controller rollout status",
            [
                "kubectl",
                "-n",
                NAMESPACE_DEV,
                "rollout",
                "status",
                f"deployment/{CONTROLLER_DEPLOYMENT_DEV}",
                "--timeout=180s",
            ],
            cwd=repo,
            env=env,
            timeout=240,
        ).strip()

        gateway_forward = _start_port_forward(NAMESPACE_DEV, GATEWAY_SERVICE_DEV, 4000, env)
        gateway_base = f"http://127.0.0.1:{gateway_forward.local_port}"
        if not _wait_http(f"{gateway_base}/health/liveness", timeout=60):
            raise RuntimeError(f"dev gateway port-forward did not become ready at {gateway_base}")
        report["gateway_base"] = gateway_base

        models = _load_models(repo)
        direct = next((model for model in models if model.get("transport") == "direct-service"), None)
        if direct is not None:
            compute_ns = str(direct["namespace"])
            compute_svc = str(direct["service"])
            compute_forward = _start_port_forward(compute_ns, compute_svc, 8080, env)
            compute_base = f"http://127.0.0.1:{compute_forward.local_port}"
            if not _wait_http(f"{compute_base}/health-check", timeout=30):
                raise RuntimeError(f"compute service port-forward did not become ready at {compute_base}")
            report["compute_base"] = compute_base
        else:
            compute_base = ""

        broker_control_forward = _start_port_forward(NAMESPACE_DEV, BROKER_SERVICE_DEV, 9091, env)
        broker_data_forward = _start_port_forward(NAMESPACE_DEV, BROKER_SERVICE_DEV, 8888, env)
        broker_control = f"http://127.0.0.1:{broker_control_forward.local_port}"
        broker_data = f"http://127.0.0.1:{broker_data_forward.local_port}"
        if not _wait_http(f"{broker_control}/health", timeout=30):
            raise RuntimeError(f"mcp broker control port-forward did not become ready at {broker_control}")
        if not _wait_http(f"{broker_data}/readyz", timeout=30, expected={200, 204}):
            raise RuntimeError(f"mcp broker data port-forward did not become ready at {broker_data}")
        broker_token = _must(
            "mcp broker service token",
            [
                "kubectl",
                "-n",
                NAMESPACE_DEV,
                "get",
                "secret",
                BROKER_SECRET_DEV,
                "-o",
                "jsonpath={.data.service-token}",
            ],
            cwd=repo,
            env=env,
            timeout=60,
        ).strip()
        broker_token = __import__("base64").b64decode(broker_token).decode()
        report["mcp_broker"] = {
            "control_url": broker_control,
            "data_url": broker_data,
            "health": True,
            "ready": True,
        }

        master_key = _master_key(repo)
        temp_key, key_alias = _mint_key(gateway_base, master_key, head)
        report["temp_key_alias"] = key_alias

        smoke_env = env.copy()
        smoke_env.update(
            {
                "BASE": gateway_base,
                "MASTER_KEY": master_key,
                "KEY": temp_key,
                "COMPUTE_BASE_URL": compute_base,
                "MCP_BROKER_CONTROL_URL": broker_control,
                "MCP_BROKER_DATA_URL": broker_data,
                "MCP_BROKER_TOKEN": broker_token,
            }
        )
        smoke = _run(
            [
                str(layer / ".venv" / "bin" / "python"),
                "-m",
                "pytest",
                "oicm-litellm-layer/tests/smoke",
                "-p",
                "no:cacheprovider",
                "-q",
                "-m",
                "not mutating",
            ],
            cwd=repo,
            env=smoke_env,
            timeout=3600,
        )
        report["smoke"] = {
            "exit_code": smoke.returncode,
            "passed": smoke.returncode == 0,
            "output_tail": (smoke.stdout + smoke.stderr)[-6000:],
        }
        if smoke.returncode != 0:
            raise RuntimeError(f"smoke suite failed with exit {smoke.returncode}")

        prod_after = _prod_images(env)
        report["prod_images_after"] = prod_after
        if prod_after != prod_before:
            raise RuntimeError(f"prod deployment images changed during dev verification: before={prod_before} after={prod_after}")
        report["prod_unchanged"] = True
        report["status"] = "passed"
        report["finished_at"] = datetime.now(timezone.utc).isoformat()
        return report
    except Exception as exc:  # noqa: BLE001  # report every failure verbatim
        report["error"] = f"{type(exc).__name__}: {exc}"
        report["finished_at"] = datetime.now(timezone.utc).isoformat()
        return report
    finally:
        if temp_key and gateway_base and master_key:
            try:
                _delete_key(gateway_base, master_key, temp_key)
            except Exception:
                pass
        _stop_forward(gateway_forward)
        _stop_forward(compute_forward)
        _stop_forward(broker_control_forward)
        _stop_forward(broker_data_forward)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", type=Path, default=Path("."))
    parser.add_argument("--no-build", action="store_true", help="skip building/rolling the gateway image")
    args = parser.parse_args(argv)

    repo = args.repo.resolve()
    report_path = _git_dir(repo) / REPORT_NAME
    previous: dict[str, object] | None = None
    if report_path.exists():
        try:
            loaded = json.loads(report_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                previous = loaded
        except ValueError:
            previous = None

    report = verify(repo, build=not args.no_build, previous_report=previous)
    _write_report(report_path, report)
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report.get("status") == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
