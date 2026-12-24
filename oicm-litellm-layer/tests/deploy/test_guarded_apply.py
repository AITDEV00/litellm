"""The guarded apply wrapper must fail closed before any kubectl call."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Final

import pytest
import yaml

_LAYER_ROOT: Final = Path(__file__).resolve().parents[2]
_SCRIPT: Final = _LAYER_ROOT / "scripts" / "guarded_apply.py"
_MAKEFILE: Final = _LAYER_ROOT / "Makefile"

_FAKE_KUBECTL_TEMPLATE: Final = '''#!{python}
import importlib.util
import json
import os
import subprocess
import sys

log = os.environ["FAKE_KUBECTL_LOG"]
entry = {{"args": sys.argv[1:]}}
if sys.argv[1:] == ["apply", "-f", "-"]:
    rendered = sys.stdin.read()
    pathlib = __import__("pathlib").Path
    pathlib(log + ".stdin").write_text(rendered)
    entry["stdin_bytes"] = len(rendered)
with open(log, "a", encoding="utf-8") as handle:
    handle.write(json.dumps(entry) + "\\n")
if sys.argv[1:2] == ["kustomize"]:
    raise SystemExit(subprocess.run([os.environ["REAL_KUBECTL"], *sys.argv[1:]]).returncode)
raise SystemExit(0)
'''


@pytest.fixture
def fake_kubectl(tmp_path: Path) -> tuple[Path, Path]:
    real = shutil.which("kubectl")
    if real is None:
        pytest.skip("kubectl is required to render overlays")
    script = tmp_path / "fake-kubectl"
    script.write_text(_FAKE_KUBECTL_TEMPLATE.format(python=sys.executable))
    script.chmod(0o755)
    return script, tmp_path / "kubectl.log"


def _clean_env(log: Path, **extra: str) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in ("LITELLM_PROD_APPLY_APPROVAL", "LITELLM_PROD_APPROVAL_REFERENCE")
    }
    env.update({"FAKE_KUBECTL_LOG": str(log), "REAL_KUBECTL": shutil.which("kubectl") or "kubectl", **extra})
    return env


def _run(fake: Path, log: Path, *args: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(_SCRIPT), *args, "--kubectl", str(fake)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _calls(log: Path) -> list[dict]:
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text().splitlines() if line.strip()]


@pytest.mark.parametrize("target", ("gateway", "bootstrap"))
def test_unapproved_prod_apply_fails_closed_before_kubectl(
    fake_kubectl: tuple[Path, Path], target: str
) -> None:
    fake, log = fake_kubectl
    result = _run(fake, log, "prod", "--target", target, env=_clean_env(log))
    assert result.returncode == 1
    assert "approval" in result.stderr.lower()
    assert log.exists() is False, "the guard must fail before invoking kubectl"
    assert (log.parent / "kubectl.log.stdin").exists() is False


@pytest.mark.parametrize("target", ("gateway", "bootstrap"))
def test_approved_prod_apply_renders_and_applies(fake_kubectl: tuple[Path, Path], target: str) -> None:
    fake, log = fake_kubectl
    env = _clean_env(
        log,
        LITELLM_PROD_APPLY_APPROVAL="approved",
        LITELLM_PROD_APPROVAL_REFERENCE="change-123",
    )
    result = _run(fake, log, "prod", "--target", target, env=env)
    assert result.returncode == 0, result.stderr
    calls = _calls(log)
    kustomize_paths = [call["args"][1] for call in calls if call["args"][:1] == ["kustomize"]]
    applies = [call for call in calls if call["args"][:2] == ["apply", "-f"]]

    if target == "gateway":
        assert kustomize_paths == ["deploy/overlays/prod"]
        assert len(applies) == 2
        assert applies[0]["args"] == ["apply", "-f", "-"]
        assert applies[1]["args"] == ["apply", "-f", "deploy/prod/litellm-servicemonitor.yaml"]
        rendered = list(yaml.safe_load_all((log.parent / "kubectl.log.stdin").read_text()))
        keys = {(doc["kind"], doc["metadata"]["name"]) for doc in rendered if doc}
        assert ("Deployment", "litellm-proxy") in keys
        assert not any(kind == "Job" for kind, _name in keys)
    else:
        assert kustomize_paths == ["deploy/overlays/prod/rustfs-bootstrap", "deploy/overlays/prod"]
        assert len(applies) == 1
        rendered = list(yaml.safe_load_all((log.parent / "kubectl.log.stdin").read_text()))
        keys = {(doc["kind"], doc["metadata"]["name"]) for doc in rendered if doc}
        assert keys == {("Job", "litellm-rustfs-bootstrap")}


@pytest.mark.parametrize("target", ("gateway", "bootstrap"))
def test_dev_apply_is_allowed_without_prod_approval(fake_kubectl: tuple[Path, Path], target: str) -> None:
    fake, log = fake_kubectl
    result = _run(fake, log, "dev", "--target", target, env=_clean_env(log))
    assert result.returncode == 0, result.stderr
    assert any(call["args"][:2] == ["apply", "-f"] for call in _calls(log))


def _recipe_for(makefile_text: str, target: str) -> str:
    lines = makefile_text.splitlines()
    start: int | None = None
    for index, line in enumerate(lines):
        if line.startswith(f"{target}:"):
            start = index + 1
            break
    if start is None:
        raise AssertionError(f"target {target} not found in the Makefile")
    recipe: list[str] = []
    for line in lines[start:]:
        if line and not line.startswith(("\t", " ")):
            break
        recipe.append(line)
    return "\n".join(recipe)


def _prerequisites(definition: str) -> tuple[str, ...]:
    raw = definition.split(":", 1)[1].split("#", 1)[0]
    return tuple(raw.split())


def test_makefile_prod_apply_targets_invoke_guarded_wrapper() -> None:
    makefile = _MAKEFILE.read_text()
    for target in (
        "prod-config",
        "prod-gateway",
        "prod-gateway-scoped",
        "prod-controller",
        "controller-apply-prod",
        "deploy",
        "litellm-src-deploy-prod",
        "litellm-logo",
        "switchyard-prod-secret",
        "switchyard-prod-deploy",
        "switchyard-prod-rollback",
        "switchyard-prod-uninstall",
        "switchyard-prod-model-register",
        "switchyard-prod-model-unregister",
    ):
        definition = next(line for line in makefile.splitlines() if line.startswith(f"{target}:"))
        prerequisites = _prerequisites(definition)
        recipe = _recipe_for(makefile, target)
        assert "guarded_apply.py" in recipe or "prod-apply-guard" in prerequisites, (
            f"{target} must invoke scripts/guarded_apply.py or depend directly on prod-apply-guard"
        )


def _phony_targets(makefile_text: str) -> frozenset[str]:
    lines = makefile_text.splitlines()
    targets: list[str] = []
    for index, line in enumerate(lines):
        if not line.startswith(".PHONY:"):
            continue
        block = line
        cursor = index
        while block.rstrip().endswith("\\") and cursor + 1 < len(lines):
            cursor += 1
            block = f"{block[:-1]} {lines[cursor].strip()}"
        targets.extend(block.split(":", 1)[1].split())
    return frozenset(targets)


def test_makefile_phony_declares_guard_targets() -> None:
    phony = _phony_targets(_MAKEFILE.read_text())
    for target in ("prod-apply-guard", "prod-gateway-scoped", "litellm-logo"):
        assert target in phony, f"{target} must be declared .PHONY"


def test_makefile_prod_guard_recipe_runs_guarded_apply_before_cluster_calls() -> None:
    makefile = _MAKEFILE.read_text()
    guard_recipe = _recipe_for(makefile, "prod-apply-guard")
    assert "scripts/guarded_apply.py prod --check-only" in guard_recipe
    assert "KUBECONFIG=$${KUBECONFIG:-$(ALAIN_KUBECONFIG)}" in guard_recipe
    for target in ("prod-gateway", "prod-gateway-scoped", "prod-controller", "controller-apply-prod"):
        recipe_lines = [line.strip() for line in _recipe_for(makefile, target).splitlines() if line.strip()]
        guard_index = next(
            (index for index, line in enumerate(recipe_lines) if "scripts/guarded_apply.py" in line),
            None,
        )
        if guard_index is not None:
            cluster_lines = [
                index
                for index, line in enumerate(recipe_lines)
                if any(token in line for token in ("kubectl", "$(call apply_controller", "$(call rollout"))
            ]
            assert all(index > guard_index for index in cluster_lines), (
                f"{target} must invoke guarded_apply.py before any kubectl/apply command"
            )


def test_makefile_unapproved_prod_config_stops_before_kubectl(tmp_path: Path) -> None:
    make = shutil.which("make")
    if make is None:
        pytest.skip("make is required for the Makefile guard integration test")
    kubectl = tmp_path / "kubectl"
    log = tmp_path / "kubectl.log"
    kubectl.write_text(f"#!/bin/sh\necho invoked >> {log}\nexit 0\n")
    kubectl.chmod(0o755)
    env = _clean_env(log, PATH=f"{tmp_path}:{os.environ.get('PATH', '')}")
    result = subprocess.run(
        [make, "-C", str(_LAYER_ROOT), "-s", "prod-config"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "approval" in (result.stderr + result.stdout).lower()
    assert not log.exists(), "unapproved prod make target invoked kubectl"


def _load_guarded_apply():
    spec = importlib.util.spec_from_file_location("guarded_apply", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["guarded_apply"] = module
    spec.loader.exec_module(module)
    return module


def _bootstrap_job_doc() -> dict:
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": "litellm-rustfs-bootstrap", "namespace": "adeo-litellm"},
        "spec": {
            "template": {
                "spec": {
                    "containers": [
                        {
                            "name": "mc",
                            "env": [
                                {
                                    "name": "RUSTFS_ACCESS_KEY",
                                    "valueFrom": {
                                        "secretKeyRef": {
                                            "name": "litellm-rustfs-credentials",
                                            "key": "access-key",
                                        }
                                    },
                                }
                            ],
                        }
                    ],
                    "volumes": [
                        {"name": "script", "configMap": {"name": "litellm-rustfs-bootstrap"}}
                    ],
                }
            }
        },
    }


def test_gateway_render_guard_rejects_excluded_object() -> None:
    module = _load_guarded_apply()
    with pytest.raises(RuntimeError, match="apply-excluded objects"):
        module._check_no_excluded(
            (
                {
                    "apiVersion": "batch/v1",
                    "kind": "Job",
                    "metadata": {"name": "litellm-rustfs-bootstrap", "namespace": "adeo-litellm"},
                },
            ),
            "prod",
        )


def test_bootstrap_order_guard_rejects_missing_main_overlay_references() -> None:
    module = _load_guarded_apply()
    main_documents = (
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": "litellm-rustfs-bootstrap", "namespace": "adeo-litellm"},
        },
    )
    with pytest.raises(RuntimeError, match="apply deploy/overlays/prod first"):
        module._check_bootstrap_order((_bootstrap_job_doc(),), main_documents, "prod")
    main_with_secret = main_documents + (
        {
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": {"name": "litellm-rustfs-credentials", "namespace": "adeo-litellm"},
        },
    )
    module._check_bootstrap_order((_bootstrap_job_doc(),), main_with_secret, "prod")
