"""Live contracts for cross-cutting features: session identity and MCP broker."""

from __future__ import annotations

import os

import httpx
import pytest

from .behavior_runner import run_behavior
from .client import Gateway


class TestSessionIdentity:
    @pytest.mark.model_contract
    def test_inferred_session_id_and_sticky_deployment(self, gw: Gateway) -> None:
        run_behavior(gw, "session-identity-sticky")


class TestMcpBroker:
    @pytest.mark.contract
    def test_control_health_and_sidecar_readiness(self) -> None:
        control_url = os.environ.get("MCP_BROKER_CONTROL_URL")
        token = os.environ.get("MCP_BROKER_TOKEN")
        data_url = os.environ.get("MCP_BROKER_DATA_URL")
        if not control_url or not token or not data_url:
            pytest.fail(
                "MCP broker env missing: set MCP_BROKER_CONTROL_URL, MCP_BROKER_TOKEN, MCP_BROKER_DATA_URL"
            )
        with httpx.Client(base_url=control_url.rstrip("/"), timeout=30.0, verify=False) as client:
            health = client.get("/health")
            assert health.status_code == 200, f"broker health {health.status_code}: {health.text[:300]}"
            assert health.json().get("status") == "ok", f"broker health body: {health.text[:300]}"
            peers = client.get(
                "/v1/source-link/peers",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert peers.status_code == 200, f"broker peers {peers.status_code}: {peers.text[:500]}"
            assert isinstance(peers.json(), list), f"broker peers body is not a list: {peers.text[:500]}"
        with httpx.Client(base_url=data_url.rstrip("/"), timeout=30.0, verify=False) as client:
            ready = client.get("/readyz")
            assert ready.status_code in {200, 204}, f"sidecar readyz {ready.status_code}: {ready.text[:300]}"
