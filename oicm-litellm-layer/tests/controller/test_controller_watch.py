"""Tests for the watch handlers' handling of a deployment that stops serving.

A deployment OICM reports as Stopped has no k8s Deployment and no Service, so it
cannot be re-probed and its ClusterIP does not resolve. It must still be
registered and visible, and it must leave the routing pool, because leaving it
routable sends every request at a Service that no longer exists.
"""

import asyncio
import contextlib
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from controller.controller import DiscoveryController
from controller.models import OicmModel
from controller.status import OicmStatusSnapshot


def _model(uuid="uuid-1", serving=True, ready=1):
    return OicmModel(
        uuid=uuid,
        model_id="test-model",
        model_name="hosted_vllm/test-model",
        namespace="adeo",
        ready_replicas=ready,
        total_replicas=1,
        serving=serving,
    )


def _deployment(ready_replicas, replicas=1):
    return SimpleNamespace(
        status=SimpleNamespace(ready_replicas=ready_replicas, replicas=replicas)
    )


def _controller(models):
    """A controller with discovery and the gateway stubbed out.

    Dependencies are injected rather than monkeypatched, so the handlers are
    exercised through their real logic.
    """
    controller = DiscoveryController(
        sources=[MagicMock()], litellm=MagicMock(), status_poller=MagicMock()
    )
    controller._running = True
    controller.local_source.discover_for_deployment = AsyncMock(
        return_value={m.deployment_id: m for m in models}
    )
    controller.pricing_resolver.resolve = AsyncMock(return_value=None)
    controller.litellm.list_all_models_by_key = AsyncMock(return_value={})
    controller.litellm.register_model = AsyncMock(return_value="litellm-id")
    controller.litellm.set_blocked = AsyncMock(return_value=True)
    controller.fallback_reconciler.reconcile = AsyncMock()
    return controller


class TestDeploymentDeclaration:
    """The snapshot join that feeds every declared-fact detection tier."""

    def test_the_polled_server_identity_reaches_the_declaration(self):
        snap = OicmStatusSnapshot(
            workspace_id="ws1",
            workload_id="uuid-1",
            source_name="alain",
            cluster="alain",
            source_status=None,
            desired_replicas=1,
            available_replicas=1,
            unavailable_replicas=0,
            serving_available=True,
            error_msg=None,
            status_changed_at=None,
            observed_at=datetime.now(timezone.utc).isoformat(),
            inference_task="Automatic Speech Recognition",
            model_server_name="NVIDIA NIM Nemotron Transcribe",
            model_server_tag="1.0.0",
        )
        poller = MagicMock()
        poller.snapshot.return_value = snap
        controller = DiscoveryController(
            sources=[MagicMock()], litellm=MagicMock(), status_poller=poller
        )

        declaration = controller._deployment_declaration("uuid-1")

        assert declaration is not None
        assert declaration.inference_task == "Automatic Speech Recognition"
        assert declaration.model_server_name == "NVIDIA NIM Nemotron Transcribe"
        assert declaration.model_server_tag == "1.0.0"
        # The legacy task derivation reads through the same join, so the two
        # can never disagree about what OICM declared.
        assert controller._declared_task("uuid-1") == "Automatic Speech Recognition"

    def test_an_unpolled_deployment_declares_nothing(self):
        poller = MagicMock()
        poller.snapshot.return_value = None
        controller = DiscoveryController(
            sources=[MagicMock()], litellm=MagicMock(), status_poller=poller
        )

        assert controller._deployment_declaration("never-polled") is None
        assert controller._declared_task("never-polled") is None

    def test_a_submariner_uuid_joins_on_the_bare_workload_id(self):
        snap = OicmStatusSnapshot(
            workspace_id="ws1",
            workload_id="766b1720",
            source_name="abudhabi",
            cluster="abudhabi",
            source_status=None,
            desired_replicas=1,
            available_replicas=1,
            unavailable_replicas=0,
            serving_available=True,
            error_msg=None,
            status_changed_at=None,
            observed_at="2026-11-20T00:00:00+00:00",
            inference_task="Text Generation",
        )
        poller = MagicMock()
        poller.snapshot.return_value = snap
        controller = DiscoveryController(
            sources=[MagicMock()], litellm=MagicMock(), status_poller=poller
        )

        declaration = controller._deployment_declaration("submariner:abudhabi:766b1720")

        assert declaration is not None
        assert declaration.inference_task == "Text Generation"


@pytest.mark.asyncio
async def test_not_ready_deployment_is_registered_and_blocked():
    """A deployment seen before it is ready must not be dropped.

    It has to be registered so it is visible, then paused, because a model that
    is registered but not serving would otherwise take traffic.
    """
    model = _model(serving=True)
    controller = _controller([model])

    await controller._handle_add("uuid-1", _deployment(ready_replicas=0))

    controller.litellm.register_model.assert_awaited_once()
    registered = controller.litellm.register_model.await_args.args[0]
    assert registered.serving is False
    controller.litellm.set_blocked.assert_awaited_once_with("litellm-id", True)
    assert controller._state[model.deployment_id].serving is False


@pytest.mark.asyncio
async def test_ready_deployment_is_registered_unblocked():
    model = _model()
    controller = _controller([model])

    await controller._handle_add("uuid-1", _deployment(ready_replicas=1))

    controller.litellm.register_model.assert_awaited_once()
    registered = controller.litellm.register_model.await_args.args[0]
    assert registered.serving is True
    controller.litellm.set_blocked.assert_not_awaited()


@pytest.mark.asyncio
async def test_deployment_losing_its_pods_updates_state_without_writing_blocked():
    """Replicas dropping to zero must not remove the model.

    The watch records the transition but does not write `blocked`: OICM
    `serving_available` is the sole owner of that column, and a second writer
    would be a second opinion about the same fact.
    """
    model = _model()
    controller = _controller([])
    controller._state[model.deployment_id] = model

    await controller._handle_modify("uuid-1", _deployment(ready_replicas=0))

    controller.litellm.set_blocked.assert_not_awaited()
    assert controller._state[model.deployment_id].serving is False


@pytest.mark.asyncio
async def test_deployment_regaining_pods_updates_state_without_writing_blocked():
    """A deployment that comes back must be recorded as serving again."""
    model = _model(serving=False, ready=0)
    controller = _controller([])
    controller._state[model.deployment_id] = model

    await controller._handle_modify("uuid-1", _deployment(ready_replicas=1))

    controller.litellm.set_blocked.assert_not_awaited()
    assert controller._state[model.deployment_id].serving is True


@pytest.mark.asyncio
async def test_unchanged_serving_state_does_not_write():
    """A replica-count change alone must not pause or resume routing."""
    model = _model()
    controller = _controller([])
    controller._state[model.deployment_id] = model

    await controller._handle_modify("uuid-1", _deployment(ready_replicas=3, replicas=3))

    controller.litellm.set_blocked.assert_not_awaited()
    assert controller._state[model.deployment_id].ready_replicas == 3


@pytest.mark.asyncio
async def test_delete_keeps_the_row_and_lets_oicm_decide_removal():
    """A k8s deletion must not remove the row; only OICM can say it is deleted.

    A k8s Deployment disappearing is either a stop or a real delete, and only
    OICM can tell them apart. The row is kept so a Stopped deployment stays
    distinguishable from a deleted one, and routing is left to the status poll.
    """
    model = _model()
    controller = _controller([])
    controller._state[model.deployment_id] = model

    await controller._handle_delete("uuid-1")

    controller.litellm.set_blocked.assert_not_awaited()
    assert controller._state[model.deployment_id].serving is False


@pytest.mark.asyncio
async def test_redeploy_reusing_the_uuid_replaces_the_placeholder():
    """A redeploy under the same uuid must reuse the row, not register twice.

    A Stopped deployment keeps its row. If the k8s object comes back with the
    same uuid, the real record has to replace the placeholder, otherwise the
    model stays stuck on the placeholder's config.
    """
    placeholder = _model(serving=False, ready=0)
    controller = _controller([_model()])
    controller._state[placeholder.deployment_id] = placeholder

    await controller._handle_add("uuid-1", _deployment(ready_replicas=1))

    controller.litellm.register_model.assert_not_awaited()
    controller.litellm.set_blocked.assert_not_awaited()
    assert controller._state[placeholder.deployment_id].serving is True


@pytest.mark.asyncio
async def test_watch_add_skips_a_row_already_registered_in_the_gateway():
    """A replayed ADDED event must not create a second row for the same uuid."""
    model = _model()
    controller = _controller([model])
    controller.litellm.list_all_models_by_key = AsyncMock(
        return_value={
            model.deployment_id: [
                {
                    "model_id": "existing-litellm-id",
                    "model_name": model.model_name,
                    "model_info": {"oicm_uuid": model.deployment_id},
                }
            ]
        }
    )

    await controller._handle_add("uuid-1", _deployment(ready_replicas=1))

    controller.litellm.register_model.assert_not_awaited()
    controller.litellm.set_blocked.assert_not_awaited()
    assert controller._state[model.deployment_id] == model


@pytest.mark.asyncio
async def test_watch_add_defers_registration_when_gateway_inventory_is_unreadable():
    """An unknown gateway registry must not be read as "not registered"."""
    model = _model()
    controller = _controller([model])
    controller.litellm.list_all_models_by_key = AsyncMock(
        side_effect=RuntimeError("gateway unavailable")
    )

    await controller._handle_add("uuid-1", _deployment(ready_replicas=1))

    controller.litellm.register_model.assert_not_awaited()
    assert model.deployment_id not in controller._state


@pytest.mark.asyncio
async def test_concurrent_add_events_register_a_deployment_once():
    """Two ADDED events for one deployment must serialize under one lock."""
    model = _model()
    controller = _controller([model])
    discoveries = 0
    second_discovered = asyncio.Event()
    first_entered = asyncio.Event()
    second_entered = asyncio.Event()
    release = asyncio.Event()
    register_calls = 0

    async def discover(_dep):
        nonlocal discoveries
        discoveries += 1
        if discoveries == 2:
            second_discovered.set()
        return {model.deployment_id: model}

    async def register(_model, _inherited):
        nonlocal register_calls
        register_calls += 1
        if register_calls == 1:
            first_entered.set()
        else:
            second_entered.set()
        await release.wait()
        return "litellm-id"

    controller.local_source.discover_for_deployment = AsyncMock(side_effect=discover)
    controller.litellm.register_model = AsyncMock(side_effect=register)
    dep = _deployment(ready_replicas=1)

    first = asyncio.create_task(controller._handle_add("uuid-1", dep))
    await first_entered.wait()
    second = asyncio.create_task(controller._handle_add("uuid-1", dep))
    await second_discovered.wait()
    with contextlib.suppress(asyncio.TimeoutError):
        await asyncio.wait_for(second_entered.wait(), timeout=0.05)
    release.set()
    await asyncio.gather(first, second)

    assert register_calls == 1
