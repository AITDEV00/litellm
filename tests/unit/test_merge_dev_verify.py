from __future__ import annotations

from typing import Final

import merge_dev_verify


def test_needs_rebuild_treats_unknown_diff_as_changed() -> None:
    assert merge_dev_verify._needs_rebuild(None, ("litellm/proxy/",)) is True
    assert merge_dev_verify._needs_rebuild(set(), ("litellm/proxy/",)) is False
    assert merge_dev_verify._needs_rebuild({"litellm/proxy/a.py"}, ("litellm/proxy/",)) is True


def test_broker_rebuilds_when_gateway_base_digest_changes() -> None:
    reason: Final = merge_dev_verify._broker_rebuild_reason(
        set(),
        gateway_pod_image_before="sha256:old",
        gateway_pod_image_after="sha256:new",
    )
    assert reason == "gateway base image changed"


def test_broker_rebuilds_when_broker_source_changes() -> None:
    reason: Final = merge_dev_verify._broker_rebuild_reason(
        {"litellm/proxy/mcp_source_broker/main.py"},
        gateway_pod_image_before="sha256:same",
        gateway_pod_image_after="sha256:same",
    )
    assert reason == "broker source changed"


def test_broker_is_reused_when_digest_and_source_are_unchanged() -> None:
    assert (
        merge_dev_verify._broker_rebuild_reason(
            {"litellm/proxy/proxy_server.py"},
            gateway_pod_image_before="sha256:same",
            gateway_pod_image_after="sha256:same",
        )
        is None
    )


def test_manifest_pin_updates_do_not_trigger_image_rebuilds() -> None:
    assert (
        merge_dev_verify._needs_rebuild(
            {"oicm-litellm-layer/deploy/overlays/dev/mcp-source-broker/broker.yaml"},
            merge_dev_verify.BROKER_REBUILD_PREFIXES,
        )
        is False
    )
    assert (
        merge_dev_verify._needs_rebuild(
            {"oicm-litellm-layer/deploy/overlays/dev/mcp-source-broker/source-link-patch.yaml"},
            merge_dev_verify.SIDECAR_REBUILD_PREFIXES,
        )
        is False
    )
    assert (
        merge_dev_verify._needs_rebuild(
            {"oicm-litellm-layer/deploy/dev/discovery-controller-dev.yaml"},
            merge_dev_verify.CONTROLLER_SOURCE_PREFIXES,
        )
        is False
    )
    assert (
        merge_dev_verify._needs_rebuild(
            {"oicm-litellm-layer/deploy/dev/discovery-controller-dev.yaml"},
            merge_dev_verify.CONTROLLER_DEPLOY_PREFIXES,
        )
        is True
    )
