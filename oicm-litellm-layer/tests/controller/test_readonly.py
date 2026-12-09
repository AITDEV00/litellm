"""Tests for LiteLLMClient read-only mode (debug controller safety)."""

from unittest.mock import AsyncMock

import pytest

from controller.litellm_client import LiteLLMClient
from controller.models import OicmModel


def _make_model(model_id="test-model", provider="hosted_vllm", mode="chat"):
    return OicmModel(
        uuid="uuid-1",
        model_id=model_id,
        model_name=model_id,
        namespace="adeo",
        ready_replicas=1,
        total_replicas=1,
        mode=mode,
        provider=provider,
    )


@pytest.mark.asyncio
async def test_read_only_batch_does_not_write(caplog):
    client = LiteLLMClient(read_only=True)
    # If read_only were ignored, batch() would try to open an httpx client and
    # POST to the real gateway. Ensure the write helpers are never called.
    client._delete_one = AsyncMock(return_value=True)
    client._register_one = AsyncMock(return_value="fake-id")
    client._patch_one = AsyncMock(return_value=True)

    deleted, registered, patched, renamed = await client.batch(
        deletes=["litellm-id-del"],
        registers=[(_make_model(), None)],
        patches=[("litellm-id-p", {"model": "m"}, None)],
    )

    assert deleted == 0
    # One placeholder per register: callers align results to their inputs by
    # position, so a short list would break the zip.
    assert registered == [None]
    assert patched == 0
    assert renamed == 0
    client._delete_one.assert_not_awaited()
    client._register_one.assert_not_awaited()
    client._patch_one.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_rename_is_issued_exactly_once():
    """A rename must be applied by exactly one lane.

    batch() applies it, and execute() used to apply it again from the same
    plan, so every rename fired two PATCHes. Both succeed for an identical
    name, which is exactly why the duplicate stays invisible in the logs: the
    only evidence is the doubled write and the reload it forces.
    """
    client = LiteLLMClient(read_only=False)
    client._rename_one = AsyncMock(return_value=True)

    renamed = await client.batch(
        deletes=[],
        registers=[],
        patches=[],
        renames=[("id-1", "hosted_vllm/org/model", {"model": "hosted_vllm/org/model"})],
    )

    assert renamed[3] == 1
    client._rename_one.assert_awaited_once()


@pytest.mark.asyncio
async def test_read_only_register_model_is_noop(caplog):
    client = LiteLLMClient(read_only=True)
    client._register_one = AsyncMock(return_value="fake-id")

    result = await client.register_model(_make_model())

    assert result is None
    client._register_one.assert_not_awaited()


@pytest.mark.asyncio
async def test_read_write_batch_still_writes(monkeypatch):
    client = LiteLLMClient(read_only=False)
    # Simulate successful writes to confirm the normal (non-debug) path still
    # issues the write calls.
    client._delete_one = AsyncMock(return_value=True)
    client._register_one = AsyncMock(return_value="new-id")
    client._patch_one = AsyncMock(return_value=True)

    deleted, registered, patched, renamed = await client.batch(
        deletes=["litell-1"],
        registers=[(_make_model(), None)],
        patches=[("litell-2", {"model": "m"}, None)],
    )

    assert deleted == 1
    assert registered == ["new-id"]
    assert patched == 1
    assert renamed == 0
    client._delete_one.assert_awaited_once()
    client._register_one.assert_awaited_once()
    client._patch_one.assert_awaited_once()


@pytest.mark.asyncio
async def test_read_only_logs_would_write(caplog):
    client = LiteLLMClient(read_only=True)
    with caplog.at_level("INFO"):
        await client.register_model(_make_model())
    assert any("[READ-ONLY]" in r.message for r in caplog.records)

@pytest.mark.asyncio
async def test_read_only_set_blocked_is_noop():
    """The debug controller must not be able to pause a model either."""
    client = LiteLLMClient(read_only=True)
    client._client = AsyncMock()

    result = await client.set_blocked("litellm-id", True)

    assert result is False
    client._client.patch.assert_not_awaited()


@pytest.mark.asyncio
async def test_set_blocked_patches_only_the_flag():
    """`blocked` is a top-level column, so it must not be sent under model_info."""
    client = LiteLLMClient(read_only=False)
    response = AsyncMock()
    response.raise_for_status = lambda: None
    client._client = AsyncMock()
    client._client.patch = AsyncMock(return_value=response)

    result = await client.set_blocked("litellm-id", True)

    assert result is True
    _, kwargs = client._client.patch.call_args
    assert kwargs["json"] == {"blocked": True}
    assert "litellm_params" not in kwargs["json"]
    assert "model_info" not in kwargs["json"]


@pytest.mark.asyncio
async def test_set_blocked_reports_failure():
    client = LiteLLMClient(read_only=False)
    client._client = AsyncMock()
    client._client.patch = AsyncMock(side_effect=RuntimeError("boom"))

    assert await client.set_blocked("litellm-id", True) is False


@pytest.mark.asyncio
async def test_read_only_execute_survives_a_plan_with_registers(monkeypatch):
    """A read-only controller must be able to run a full plan.

    execute() zips plan.registers against the batch result positionally, so a
    read-only batch that returns a short list crashed the debug controller on
    every cycle that had something to register.
    """
    from unittest.mock import MagicMock

    from controller.reconciler import SyncReconciler

    pricing = MagicMock()
    pricing.resolve = AsyncMock(return_value=None)
    model = _make_model()
    reconciler = SyncReconciler(LiteLLMClient(read_only=True), pricing)
    plan = await reconciler.compute_plan({model.deployment_id: model}, {})
    assert plan.registers, "precondition: the plan must have something to register"

    deleted, registered, patched, _ = await reconciler.execute(plan)

    assert deleted == 0
    assert registered == 1
    assert patched == 0
