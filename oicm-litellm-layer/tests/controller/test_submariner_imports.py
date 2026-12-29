"""Tests for the Submariner EndpointSlice import source.

Pins the cross-cluster contract: imported EndpointSlices are read from every
configured import namespace, the source namespace follows the slice instead of
the local WATCH_NAMESPACE, and OICM declaration metadata joins through the
source-prefixed UUID.
"""

from types import SimpleNamespace

import pytest
from kubernetes.client.rest import ApiException

from controller.config import MODEL_DEPLOYMENT_TYPE, WORKLOAD_ID_LABEL, WORKLOAD_TYPE_LABEL
from controller.models import InferenceDeclaration
from controller.sources import submariner_imports
from controller.sources.submariner_imports import (
    LIGHTHOUSE_LABEL,
    LIGHTHOUSE_VALUE,
    SERVICE_NAME_LABEL,
    SOURCE_CLUSTER_LABEL,
    SubmarinerImportSource,
)


class _Response:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _HttpClient:
    def __init__(self, responses=None):
        self.responses = responses or {}
        self.urls = []

    async def get(self, url):
        self.urls.append(url)
        if url in self.responses:
            response = self.responses[url]
            if isinstance(response, Exception):
                raise response
            return response
        return _Response({"data": [{"id": "model-id"}]})


class _DiscoveryApi:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def list_namespaced_endpoint_slice(self, namespace, label_selector, _continue=None):
        self.calls.append((namespace, label_selector, _continue))
        response = self.responses.get(namespace, [])
        if isinstance(response, Exception):
            raise response
        if callable(response):
            response = response(_continue)
        if not hasattr(response, "items"):
            response = SimpleNamespace(items=response)
        return response


def _endpoint_slice(
    namespace="e2eoicm",
    *,
    uuid="11111111-1111-1111-1111-111111111111",
    service_name=None,
    address="242.0.0.10",
    port=8080,
    labels=None,
):
    if labels is None:
        labels = {
            LIGHTHOUSE_LABEL: LIGHTHOUSE_VALUE,
            WORKLOAD_TYPE_LABEL: MODEL_DEPLOYMENT_TYPE,
            WORKLOAD_ID_LABEL: uuid,
            SOURCE_CLUSTER_LABEL: "abudhabi",
            SERVICE_NAME_LABEL: service_name or f"s-{uuid}",
        }
    endpoints = [SimpleNamespace(addresses=[address])] if address else []
    ports = [SimpleNamespace(port=port)] if port is not None else []
    return SimpleNamespace(
        metadata=SimpleNamespace(namespace=namespace, labels=labels),
        endpoints=endpoints,
        ports=ports,
    )


def _source(discovery_api, http_client=None, *, declaration_lookup=None, task_lookup=None):
    source = SubmarinerImportSource.__new__(SubmarinerImportSource)
    source.discovery_api = discovery_api
    source._client = http_client or _HttpClient()
    source._declaration_lookup = declaration_lookup
    source._task_lookup = task_lookup
    return source


@pytest.mark.asyncio
async def test_discovers_every_import_namespace_and_propagates_slice_namespace(
    monkeypatch,
):
    monkeypatch.setattr(submariner_imports, "IMPORT_NAMESPACES", ("adeo", "e2eoicm"))
    uuid = "11111111-1111-1111-1111-111111111111"
    ad_slice = _endpoint_slice(
        "e2eoicm",
        uuid=uuid,
        address="242.0.0.10",
    )
    aa_slice = _endpoint_slice(
        "adeo",
        uuid="22222222-2222-2222-2222-222222222222",
        address="242.0.0.20",
    )
    discovery = _DiscoveryApi({"adeo": [aa_slice], "e2eoicm": [ad_slice]})
    source = _source(discovery)

    models = await source.discover()

    assert [call[0] for call in discovery.calls] == ["adeo", "e2eoicm"]
    assert all(WORKLOAD_TYPE_LABEL in call[1] for call in discovery.calls)
    assert all(LIGHTHOUSE_LABEL in call[1] for call in discovery.calls)

    ad_model = models[uuid]
    assert ad_model.namespace == "e2eoicm"
    assert ad_model.cluster == "abudhabi"
    assert ad_model.source == "submariner:abudhabi"
    assert ad_model.api_base == "http://242.0.0.10:8080/v1"
    assert ad_model.uuid == f"submariner:abudhabi:{uuid}"

    local_import = models["22222222-2222-2222-2222-222222222222"]
    assert local_import.namespace == "adeo"


@pytest.mark.asyncio
async def test_declaration_join_uses_composite_uuid_and_stamps_task(monkeypatch):
    monkeypatch.setattr(submariner_imports, "IMPORT_NAMESPACES", ("e2eoicm",))
    uuid = "11111111-1111-1111-1111-111111111111"
    slice_from_ad = _endpoint_slice("e2eoicm", uuid=uuid)
    seen = []

    def declaration_lookup(workload_id):
        seen.append(workload_id)
        return InferenceDeclaration(inference_task="Text-to-Speech")

    source = _source(
        _DiscoveryApi({"e2eoicm": [slice_from_ad]}),
        declaration_lookup=declaration_lookup,
    )

    models = await source.discover()

    assert seen == [f"submariner:abudhabi:{uuid}"]
    assert models[uuid].inference_task == "Text-to-Speech"


@pytest.mark.asyncio
async def test_task_lookup_is_used_when_no_declaration_lookup_is_configured(monkeypatch):
    monkeypatch.setattr(submariner_imports, "IMPORT_NAMESPACES", ("e2eoicm",))
    uuid = "11111111-1111-1111-1111-111111111111"
    source = _source(
        _DiscoveryApi({"e2eoicm": [_endpoint_slice("e2eoicm", uuid=uuid)]}),
        task_lookup=lambda workload_id: "Automatic Speech Recognition",
    )

    models = await source.discover()

    assert models[uuid].inference_task == "Automatic Speech Recognition"


@pytest.mark.asyncio
async def test_missing_import_namespace_is_skipped_without_failing_other_namespaces(
    monkeypatch, caplog
):
    monkeypatch.setattr(submariner_imports, "IMPORT_NAMESPACES", ("e2eoicm", "adeo"))
    uuid = "22222222-2222-2222-2222-222222222222"
    discovery = _DiscoveryApi(
        {
            "e2eoicm": ApiException(status=404, reason="Not Found"),
            "adeo": [_endpoint_slice("adeo", uuid=uuid)],
        }
    )
    source = _source(discovery)

    models = await source.discover()

    assert uuid in models
    assert "Import namespace e2eoicm not found" in caplog.text


@pytest.mark.asyncio
async def test_unexpected_api_error_still_propagates(monkeypatch):
    monkeypatch.setattr(submariner_imports, "IMPORT_NAMESPACES", ("e2eoicm",))
    discovery = _DiscoveryApi(
        {"e2eoicm": ApiException(status=500, reason="Internal Server Error")}
    )
    source = _source(discovery)

    with pytest.raises(ApiException):
        await source.discover()


@pytest.mark.asyncio
async def test_probe_failure_uses_uuid_fallback(monkeypatch, caplog):
    monkeypatch.setattr(submariner_imports, "IMPORT_NAMESPACES", ("e2eoicm",))
    uuid = "11111111-1111-1111-1111-111111111111"
    source = _source(
        _DiscoveryApi({"e2eoicm": [_endpoint_slice("e2eoicm", uuid=uuid)]}),
        http_client=_HttpClient(
            {"http://242.0.0.10:8080/v1/models": RuntimeError("boom")}
        ),
    )

    models = await source.discover()

    model = models[uuid]
    assert model.model_id == uuid
    assert model.model_id_is_fallback is True
    assert "using UUID as fallback" in caplog.text


@pytest.mark.asyncio
async def test_workload_id_falls_back_to_service_name_and_empty_slices_are_skipped(
    monkeypatch,
):
    monkeypatch.setattr(submariner_imports, "IMPORT_NAMESPACES", ("e2eoicm",))
    labels = {
        LIGHTHOUSE_LABEL: LIGHTHOUSE_VALUE,
        WORKLOAD_TYPE_LABEL: MODEL_DEPLOYMENT_TYPE,
        SOURCE_CLUSTER_LABEL: "abudhabi",
        SERVICE_NAME_LABEL: "s-service-only",
    }
    usable = _endpoint_slice("e2eoicm", labels=labels)
    no_address = _endpoint_slice("e2eoicm", uuid="33333333-3333-3333-3333-333333333333", address=None)
    no_port = _endpoint_slice("e2eoicm", uuid="44444444-4444-4444-4444-444444444444", port=None)
    source = _source(_DiscoveryApi({"e2eoicm": [usable, no_address, no_port]}))

    models = await source.discover()

    assert list(models) == ["s-service-only"]
    assert models["s-service-only"].uuid == "submariner:abudhabi:s-service-only"
    assert models["s-service-only"].namespace == "e2eoicm"


@pytest.mark.asyncio
async def test_slice_without_namespace_uses_listed_namespace(monkeypatch):
    monkeypatch.setattr(submariner_imports, "IMPORT_NAMESPACES", ("e2eoicm",))
    uuid = "55555555-5555-5555-5555-555555555555"
    es = _endpoint_slice("e2eoicm", uuid=uuid)
    es.metadata.namespace = None
    source = _source(_DiscoveryApi({"e2eoicm": [es]}))

    models = await source.discover()

    assert models[uuid].namespace == "e2eoicm"


@pytest.mark.asyncio
async def test_openapi_paths_and_declared_task_select_image_generation_mode(monkeypatch):
    monkeypatch.setattr(submariner_imports, "IMPORT_NAMESPACES", ("e2eoicm",))
    uuid = "11111111-1111-1111-1111-111111111111"
    client = _HttpClient(
        {
            "http://242.0.0.10:8080/v1/models": _Response(
                {
                    "data": [
                        {
                            "id": "Qwen/Qwen-Image-2.1-Turbo",
                            "owned_by": "sglang",
                            "max_model_len": 4096,
                        }
                    ]
                }
            ),
            "http://242.0.0.10:8080/openapi.json": _Response(
                {"paths": {"/v1/images/generations": {}}}
            ),
        }
    )
    source = _source(
        _DiscoveryApi({"e2eoicm": [_endpoint_slice("e2eoicm", uuid=uuid)]}),
        http_client=client,
        declaration_lookup=lambda _wid: InferenceDeclaration(
            inference_task="Text-to-Image"
        ),
    )

    models = await source.discover()

    model = models[uuid]
    assert model.model_id == "Qwen/Qwen-Image-2.1-Turbo"
    assert model.mode == "image_generation"
    assert model.max_model_len == 4096
    assert model.inference_task == "Text-to-Image"
    assert model.api_base == "http://242.0.0.10:8080/v1"


@pytest.mark.asyncio
async def test_paginated_endpoint_slice_lists_are_consumed_across_pages(monkeypatch):
    monkeypatch.setattr(submariner_imports, "IMPORT_NAMESPACES", ("e2eoicm",))
    first = _endpoint_slice(
        "e2eoicm",
        uuid="66666666-6666-6666-6666-666666666666",
        address="242.0.0.30",
    )
    second = _endpoint_slice(
        "e2eoicm",
        uuid="77777777-7777-7777-7777-777777777777",
        address="242.0.0.31",
    )
    pages = {
        None: SimpleNamespace(
            items=[first],
            metadata=SimpleNamespace(_continue="next-page"),
        ),
        "next-page": SimpleNamespace(
            items=[second],
            metadata=SimpleNamespace(_continue=None),
        ),
    }
    discovery = _DiscoveryApi({"e2eoicm": lambda token: pages[token]})
    source = _source(discovery)

    models = await source.discover()

    assert set(models) == {
        first.metadata.labels[WORKLOAD_ID_LABEL],
        second.metadata.labels[WORKLOAD_ID_LABEL],
    }
    assert [call[2] for call in discovery.calls] == [None, "next-page"]


@pytest.mark.asyncio
async def test_malformed_endpoint_slice_entries_are_skipped(monkeypatch):
    monkeypatch.setattr(submariner_imports, "IMPORT_NAMESPACES", ("e2eoicm",))
    uuid = "88888888-8888-8888-8888-888888888888"
    usable = _endpoint_slice("e2eoicm", uuid=uuid)
    usable.endpoints = [
        None,
        SimpleNamespace(addresses=[]),
        SimpleNamespace(addresses=["", "  "]),
        SimpleNamespace(addresses=["242.0.0.10"]),
    ]
    usable.ports = [
        None,
        SimpleNamespace(port=None),
        SimpleNamespace(port=0),
        SimpleNamespace(port=9090),
    ]
    no_metadata = SimpleNamespace(
        metadata=None,
        endpoints=[SimpleNamespace(addresses=["242.0.0.99"])],
        ports=[SimpleNamespace(port=8080)],
    )
    source = _source(_DiscoveryApi({"e2eoicm": [no_metadata, usable]}))

    models = await source.discover()

    assert list(models) == [uuid]
    assert models[uuid].api_base == "http://242.0.0.10:9090/v1"


@pytest.mark.asyncio
async def test_multiple_model_ids_registers_only_first_and_warns(monkeypatch, caplog):
    monkeypatch.setattr(submariner_imports, "IMPORT_NAMESPACES", ("e2eoicm",))
    uuid = "99999999-9999-9999-9999-999999999999"
    client = _HttpClient(
        {
            "http://242.0.0.10:8080/v1/models": _Response(
                {"data": [{"id": "org/first"}, {"id": "org/second"}]}
            )
        }
    )
    source = _source(
        _DiscoveryApi({"e2eoicm": [_endpoint_slice("e2eoicm", uuid=uuid)]}),
        http_client=client,
    )

    models = await source.discover()

    assert list(models) == [uuid]
    assert models[uuid].model_id == "org/first"
    assert models[uuid].model_id_is_fallback is False
    assert "advertises 2 model ids" in caplog.text


@pytest.mark.asyncio
async def test_405_on_v1_models_uses_uuid_fallback(monkeypatch, caplog):
    monkeypatch.setattr(submariner_imports, "IMPORT_NAMESPACES", ("e2eoicm",))
    uuid = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    client = _HttpClient(
        {"http://242.0.0.10:8080/v1/models": _Response({}, status_code=405)}
    )
    source = _source(
        _DiscoveryApi({"e2eoicm": [_endpoint_slice("e2eoicm", uuid=uuid)]}),
        http_client=client,
    )

    models = await source.discover()

    assert models[uuid].model_id == uuid
    assert models[uuid].model_id_is_fallback is True
    assert "using UUID as fallback" in caplog.text


@pytest.mark.asyncio
async def test_openapi_probe_failure_keeps_the_model(monkeypatch):
    monkeypatch.setattr(submariner_imports, "IMPORT_NAMESPACES", ("e2eoicm",))
    uuid = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    client = _HttpClient(
        {
            "http://242.0.0.10:8080/v1/models": _Response(
                {"data": [{"id": "org/model", "owned_by": "sglang"}]}
            ),
            "http://242.0.0.10:8080/openapi.json": RuntimeError("openapi down"),
        }
    )
    source = _source(
        _DiscoveryApi({"e2eoicm": [_endpoint_slice("e2eoicm", uuid=uuid)]}),
        http_client=client,
    )

    models = await source.discover()

    assert models[uuid].model_id == "org/model"
    assert models[uuid].mode == "chat"


@pytest.mark.asyncio
async def test_duplicate_import_across_namespaces_warns_and_keeps_the_last(
    monkeypatch, caplog
):
    monkeypatch.setattr(submariner_imports, "IMPORT_NAMESPACES", ("adeo", "e2eoicm"))
    uuid = "cccccccc-cccc-cccc-cccc-cccccccccccc"
    first = _endpoint_slice("adeo", uuid=uuid, address="242.0.0.40")
    second = _endpoint_slice("e2eoicm", uuid=uuid, address="242.0.0.41")
    source = _source(_DiscoveryApi({"adeo": [first], "e2eoicm": [second]}))

    models = await source.discover()

    assert list(models) == [uuid]
    assert models[uuid].namespace == "e2eoicm"
    assert models[uuid].api_base == "http://242.0.0.41:8080/v1"
    assert "Duplicate Submariner import" in caplog.text


@pytest.mark.asyncio
async def test_ipv6_globalnet_address_is_bracketed_in_api_base(monkeypatch):
    monkeypatch.setattr(submariner_imports, "IMPORT_NAMESPACES", ("e2eoicm",))
    uuid = "dddddddd-dddd-dddd-dddd-dddddddddddd"
    source = _source(
        _DiscoveryApi(
            {"e2eoicm": [_endpoint_slice("e2eoicm", uuid=uuid, address="fd00::10")]}
        )
    )

    models = await source.discover()

    assert models[uuid].api_base == "http://[fd00::10]:8080/v1"
