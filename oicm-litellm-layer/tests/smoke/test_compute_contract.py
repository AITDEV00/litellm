"""Direct-service compute contracts from contracts/models.yaml.

These models are not reachable through a gateway inference route, so the merge
gate talks to their ClusterIP through a dedicated port-forward and verifies the
documented health, simulate, status, manifest, and cleanup flow.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Final

import httpx
import pytest
import yaml

pytestmark = pytest.mark.compute_contract

REPO_ROOT: Final = Path(__file__).resolve().parents[3]
MODELS_YAML: Final = REPO_ROOT / "oicm-litellm-layer" / "contracts" / "models.yaml"
FIXTURES_DIR: Final = Path(__file__).resolve().parent / "fixtures"


def _compute_models() -> list[dict[str, Any]]:
    data = yaml.safe_load(MODELS_YAML.read_text(encoding="utf-8"))
    return [
        model
        for model in data.get("models", [])
        if model.get("transport", "gateway") == "direct-service"
    ]


COMPUTE_MODELS: Final = _compute_models()


def _base_url() -> str:
    base = os.environ.get("COMPUTE_BASE_URL")
    if not base:
        pytest.fail("COMPUTE_BASE_URL not set: start a port-forward to the compute service")
    return base.rstrip("/")


def _surface(model: dict[str, Any], kind: str) -> dict[str, Any]:
    return next(surface for surface in model["surfaces"] if surface["kind"] == kind)


@pytest.mark.parametrize("model", COMPUTE_MODELS, ids=[model["id"] for model in COMPUTE_MODELS])
def test_compute_health_and_run_contract(model: dict[str, Any]) -> None:
    base = _base_url()
    surface = _surface(model, "compute")
    fixture = FIXTURES_DIR / f"{surface['fixture']}.npz"
    assert fixture.is_file(), f"compute context fixture missing: {fixture}"
    run_id: str | None = None
    with httpx.Client(base_url=base, timeout=60.0, verify=False) as client:
        health = client.get(surface["health_path"])
        assert health.status_code == 200, f"{model['id']} health returned {health.status_code}: {health.text[:500]}"
        health_body = health.json()
        assert isinstance(health_body, dict), f"{model['id']} health is not JSON: {health_body!r}"
        assert health_body.get("status") == "ok", f"{model['id']} health status: {health_body!r}"

        started = client.post(
            surface["simulate_path"],
            data={"hyetograph": json.dumps(surface["hyetograph"])},
            files={"context": (fixture.name, fixture.read_bytes(), "application/octet-stream")},
        )
        assert started.status_code == 202, (
            f"{model['id']} simulate returned {started.status_code}: {started.text[:500]}"
        )
        started_body = started.json()
        run_id = started_body.get("run_id")
        assert isinstance(run_id, str) and run_id, f"{model['id']} simulate missing run_id: {started_body!r}"
        assert started_body.get("status") == "queued", f"{model['id']} simulate status: {started_body!r}"
        links = started_body.get("links") or {}
        for link in ("status", "manifest", "chunk", "meta", "delete"):
            assert isinstance(links.get(link), str) and links[link], f"{model['id']} missing link {link}"

        try:
            deadline = time.monotonic() + float(surface.get("poll_timeout_s", 120))
            status_body: dict[str, Any] = {}
            while time.monotonic() < deadline:
                status_response = client.get(links["status"])
                assert status_response.status_code == 200, (
                    f"{model['id']} status returned {status_response.status_code}: {status_response.text[:500]}"
                )
                status_body = status_response.json()
                state = status_body.get("status")
                if state in {"done", "error"}:
                    break
                time.sleep(1.0)
            assert status_body.get("status") == "done", f"{model['id']} run did not finish: {status_body!r}"

            manifest = client.get(links["manifest"])
            assert manifest.status_code == 200, (
                f"{model['id']} manifest returned {manifest.status_code}: {manifest.text[:500]}"
            )
            manifest_body = manifest.json()
            assert manifest_body.get("complete") is True, f"{model['id']} manifest incomplete: {manifest_body!r}"
            chunks = manifest_body.get("chunks") or []
            assert chunks, f"{model['id']} manifest has no chunks: {manifest_body!r}"
            total_bytes = manifest_body.get("total_bytes")
            assert isinstance(total_bytes, int) and total_bytes > 0, (
                f"{model['id']} manifest total_bytes={total_bytes!r}"
            )
            first = chunks[0]
            chunk_response = client.get(first["url"])
            assert chunk_response.status_code == 200, (
                f"{model['id']} chunk returned {chunk_response.status_code}: {chunk_response.text[:500]}"
            )
            assert len(chunk_response.content) == first["bytes"], (
                f"{model['id']} chunk bytes {len(chunk_response.content)} != manifest {first['bytes']}"
            )
        finally:
            deleted = client.delete(f"/compute/result/{run_id}")
            assert deleted.status_code == 200, (
                f"{model['id']} delete returned {deleted.status_code}: {deleted.text[:500]}"
            )
            assert deleted.json().get("deleted") is True, f"{model['id']} delete did not remove run"
