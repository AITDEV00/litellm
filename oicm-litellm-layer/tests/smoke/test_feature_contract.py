"""Live contracts for cross-cutting features: session identity and MCP broker."""

from __future__ import annotations

import os
import time
import uuid
from typing import Any, Final

import httpx
import pytest

from .client import Gateway, Success, error_detail

WAIT_SECONDS: Final = 30.0


def _need_scoped(gw: Gateway) -> str:
    if not gw.scoped_key:
        pytest.fail("KEY not set: export a scoped llm_api key to run this check")
    return gw.scoped_key


def _spend_row(gw: Gateway, call_id: str) -> dict[str, Any] | None:
    deadline = time.monotonic() + WAIT_SECONDS
    while time.monotonic() < deadline:
        result = gw.get("/spend/logs", params={"request_id": call_id})
        if isinstance(result, Success) and isinstance(result.body, list):
            for row in result.body:
                if isinstance(row, dict) and row.get("litellm_call_id") == call_id:
                    return row
        time.sleep(1.0)
    return None


class TestSessionIdentity:
    @pytest.mark.model_contract
    def test_inferred_session_id_and_sticky_deployment(self, gw: Gateway) -> None:
        key = _need_scoped(gw)
        marker = uuid.uuid4().hex
        first_messages = [{"role": "user", "content": f"Remember the marker {marker}."}]
        with httpx.Client(
            base_url=gw.base.rstrip("/"),
            headers={"Authorization": f"Bearer {key}"},
            timeout=180.0,
            verify=False,
        ) as client:
            first = client.post(
                "/v1/chat/completions",
                json={
                    "model": "deepseek-ai/DeepSeek-V4.1-Flash",
                    "messages": first_messages,
                    "max_tokens": 64,
                    "reasoning_effort": "none",
                },
            )
            assert first.status_code == 200, f"first turn failed: {first.status_code} {first.text[:500]}"
            first_call_id = first.headers.get("x-litellm-call-id")
            first_model_id = first.headers.get("x-litellm-model-id")
            assert first_call_id, "first turn missing x-litellm-call-id"
            assert first_model_id, "first turn missing x-litellm-model-id"

            first_row = _spend_row(gw, first_call_id)
            assert first_row is not None, f"spend log for {first_call_id} never appeared"
            session_id = first_row.get("session_id")
            assert isinstance(session_id, str) and session_id, (
                f"resolver did not stamp session_id on the first turn: {first_row}"
            )

            second = client.post(
                "/v1/chat/completions",
                json={
                    "model": "deepseek-ai/DeepSeek-V4.1-Flash",
                    "messages": [
                        first_messages[0],
                        {"role": "assistant", "content": "Noted."},
                        {"role": "user", "content": f"Continue the same conversation about {marker}."},
                    ],
                    "max_tokens": 64,
                    "reasoning_effort": "none",
                },
            )
            assert second.status_code == 200, f"second turn failed: {second.status_code} {second.text[:500]}"
            second_call_id = second.headers.get("x-litellm-call-id")
            second_model_id = second.headers.get("x-litellm-model-id")
            assert second_call_id, "second turn missing x-litellm-call-id"
            assert second_model_id, "second turn missing x-litellm-model-id"

            second_row = _spend_row(gw, second_call_id)
            assert second_row is not None, f"spend log for {second_call_id} never appeared"
            assert second_row.get("session_id") == session_id, (
                f"continuation changed session id: {second_row.get('session_id')!r} != {session_id!r}"
            )
            assert second_model_id == first_model_id, (
                f"sticky affinity moved deployments: {second_model_id!r} != {first_model_id!r}"
            )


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
