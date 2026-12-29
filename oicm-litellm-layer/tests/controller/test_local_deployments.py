"""Tests for LocalDeploymentSource multi-model fan-out."""

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from controller.models import InferenceDeclaration
from controller.sources.base import probe_v1_models_details
from controller.sources.local_deployments import LocalDeploymentSource


def _make_deployment(uuid, ready=1, replicas=1):
    dep = MagicMock()
    dep.metadata.labels = {"oip/workload-id": uuid}
    dep.status.ready_replicas = ready
    dep.status.replicas = replicas
    return dep


@pytest.mark.asyncio
async def test_single_model_deployment_is_keyed_by_uuid():
    source = LocalDeploymentSource.__new__(LocalDeploymentSource)
    source._get_configmap_field = AsyncMock(return_value=None)
    source._probe_openapi_paths = AsyncMock(return_value=frozenset({"/v1/chat/completions"}))
    source._discover_model_ids = AsyncMock(
        return_value=(["llama-3-8b"], "openai", 131072, frozenset())
    )
    source._probe_capability_facts = AsyncMock(return_value=None)

    dep = _make_deployment("uuid-1")
    models = await source.discover_for_deployment(dep)

    assert list(models.keys()) == ["uuid-1"]
    model = models["uuid-1"]
    assert model.model_id == "llama-3-8b"
    assert model.mode == "chat"
    assert model.provider == "hosted_vllm"
    assert model.max_model_len == 131072
    assert model.token_budgets["max_output_tokens"] == 16384
    assert model.token_budgets["max_input_tokens"] == 131072 - 16384 - 64


@pytest.mark.asyncio
async def test_declared_task_overrides_path_detection_for_chat_shaped_tts():
    """The Drama 3 regression, end to end through discovery.

    sglang-omni mounts /v1/chat/completions alongside /v1/audio/speech, so
    path detection alone classifies the pod chat and the health probe then
    sends a chat completion the pod rejects. OICM declares Text-to-Speech,
    and the task's native surface is mounted, so tier 0 must decide.
    """
    source = LocalDeploymentSource.__new__(LocalDeploymentSource)
    source._get_configmap_field = AsyncMock(return_value=None)
    source._probe_openapi_paths = AsyncMock(
        return_value=frozenset(
            {"/v1/chat/completions", "/v1/audio/speech", "/v1/audio/transcriptions"}
        )
    )
    source._discover_model_ids = AsyncMock(
        return_value=(["fishaudio/drama-3"], "", None, frozenset())
    )
    source._probe_capability_facts = AsyncMock(return_value=None)
    source._task_lookup = lambda uuid: "Text-to-Speech" if uuid == "drama" else None

    dep = _make_deployment("drama")
    models = await source.discover_for_deployment(dep)

    model = models["drama"]
    assert model.mode == "text_to_speech"
    assert model.inference_task == "Text-to-Speech"


@pytest.mark.asyncio
async def test_declared_task_rides_the_row_without_overriding_when_surface_absent():
    """VibeVoice: the task is preserved as a fact, the mode follows the surface.

    The pod declares Automatic Speech Recognition but serves through chat with
    no native transcription path (live openapi.json mounts chat, completions,
    messages, responses only). Tier 0 declines, path detection keeps chat, and
    the declaration still lands on the row as inference_task.
    """
    source = LocalDeploymentSource.__new__(LocalDeploymentSource)
    source._get_configmap_field = AsyncMock(return_value=None)
    source._probe_openapi_paths = AsyncMock(
        return_value=frozenset({"/v1/chat/completions", "/v1/models"})
    )
    source._discover_model_ids = AsyncMock(
        return_value=(["microsoft/VibeVoice-ASR"], "", None, frozenset())
    )
    source._probe_capability_facts = AsyncMock(return_value=None)
    source._task_lookup = lambda uuid: "Automatic Speech Recognition"

    dep = _make_deployment("vibe")
    models = await source.discover_for_deployment(dep)

    model = models["vibe"]
    assert model.mode == "chat"
    assert model.inference_task == "Automatic Speech Recognition"


@pytest.mark.asyncio
async def test_discovery_stamps_declared_image_task_when_probe_is_inconclusive():
    class _InconclusiveProbeClient:
        async def get(self, url):
            return httpx.Response(404, json={}, request=httpx.Request("GET", url))

        async def post(self, url, **_kwargs):
            return httpx.Response(503, json={}, request=httpx.Request("POST", url))

    source = LocalDeploymentSource.__new__(LocalDeploymentSource)
    source._get_configmap_field = AsyncMock(return_value=None)
    source._probe_openapi_paths = AsyncMock(
        return_value=frozenset({"/v1/chat/completions"})
    )
    source._discover_model_ids = AsyncMock(
        return_value=(["deepseek-ai/DeepSeek-V4.1-Flash"], "", 524288, frozenset())
    )
    source._task_lookup = lambda uuid: "Image-Text-to-Text"
    source._synthetic_probe_cache = {}
    source._client = _InconclusiveProbeClient()

    models = await source.discover_for_deployment(_make_deployment("ds41h"))

    model = models["ds41h"]
    assert model.inference_task == "Image-Text-to-Text"
    assert model.capability_stamp == {"supports_vision": True}


_NIM_PATHS = frozenset({"/v1/audio/transcriptions", "/v1/audio/translations"})


def _nim_source(declaration):
    source = LocalDeploymentSource.__new__(LocalDeploymentSource)
    source._get_configmap_field = AsyncMock(return_value=None)
    source._probe_openapi_paths = AsyncMock(return_value=_NIM_PATHS)
    source._discover_model_ids = AsyncMock(
        return_value=(["nvidia/NVIDIA-Nemotron-3.5-Transcribe-30B-A4B"], "nvidia", None, frozenset())
    )
    source._probe_capability_facts = AsyncMock(return_value=None)
    source._declaration_lookup = lambda uuid: declaration
    return source


@pytest.mark.asyncio
async def test_declared_nim_with_both_native_paths_activates_nvidia_nim():
    """The live Nemotron registration, end to end through discovery.

    OICM declares server ``NVIDIA NIM Nemotron Transcribe`` tag ``1.0.0`` and
    the pod mounts both native audio surfaces, so the compound gate fires and
    the row flips to the nvidia_nim provider. owned_by is nvidia here too, so
    this also proves the declaration, not the owner string, carried the flip.
    """
    source = _nim_source(
        InferenceDeclaration(
            inference_task="Automatic Speech Recognition",
            model_server_name="NVIDIA NIM Nemotron Transcribe",
            model_server_tag="1.0.0",
        )
    )

    models = await source.discover_for_deployment(_make_deployment("nim"))

    assert models["nim"].provider == "nvidia_nim"
    assert models["nim"].inference_task == "Automatic Speech Recognition"


@pytest.mark.asyncio
async def test_owned_by_nvidia_without_nim_declaration_stays_hosted_vllm():
    """An owned_by that merely mentions nvidia must never flip the provider.

    KNOWN_PROVIDERS deliberately has no nvidia entry: substring activation
    would catch every NVIDIA-published model served by any stack. Only the
    compound declaration-plus-surfaces contract may activate nvidia_nim.
    """
    source = _nim_source(None)

    models = await source.discover_for_deployment(_make_deployment("nvidia-owner"))

    assert models["nvidia-owner"].provider == "hosted_vllm"


@pytest.mark.asyncio
async def test_nemotron_named_model_on_vllm_server_stays_hosted_vllm():
    """A nemotron-named model served by a vLLM server stays on the generic
    OpenAI-compatible transport, whatever the owner string says.

    This is the negative fixture for the compound identity: the model id and
    owned_by both scream NVIDIA, but the declared server is vLLM, so the NIM
    audio protocol must not activate.
    """
    source = _nim_source(
        InferenceDeclaration(
            inference_task="Automatic Speech Recognition",
            model_server_name="vLLM",
            model_server_tag="0.27.1-cu129",
        )
    )

    models = await source.discover_for_deployment(_make_deployment("vllm-nemotron"))

    assert models["vllm-nemotron"].provider == "hosted_vllm"


@pytest.mark.asyncio
async def test_nim_declaration_missing_tag_stays_hosted_vllm():
    """A NIM-named server with no recorded tag has not met the contract.

    The tag is part of the activation record (it identifies which NIM
    protocol revision the gateway is compiled against), so an untagged
    declaration is not a declaration the gateway can trust.
    """
    source = _nim_source(
        InferenceDeclaration(
            inference_task="Automatic Speech Recognition",
            model_server_name="NVIDIA NIM Nemotron Transcribe",
        )
    )

    models = await source.discover_for_deployment(_make_deployment("untagged"))

    assert models["untagged"].provider == "hosted_vllm"


@pytest.mark.asyncio
async def test_nim_declaration_without_translations_surface_stays_hosted_vllm():
    """A declared NIM server that does not mount both audio surfaces
    half-activates nothing.

    The NIM audio protocol and the generic OpenAI-compatible transport
    differ in SSE vocabulary and per-field contracts, so a NIM server missing
    either surface stays on the generic transport rather than activating a
    protocol whose paths it does not serve.
    """
    source = LocalDeploymentSource.__new__(LocalDeploymentSource)
    source._get_configmap_field = AsyncMock(return_value=None)
    source._probe_openapi_paths = AsyncMock(
        return_value=frozenset({"/v1/audio/transcriptions", "/v1/chat/completions"})
    )
    source._discover_model_ids = AsyncMock(
        return_value=(["nvidia/NVIDIA-Nemotron-3.5-Transcribe-30B-A4B"], "", None, frozenset())
    )
    source._probe_capability_facts = AsyncMock(return_value=None)
    source._declaration_lookup = lambda uuid: InferenceDeclaration(
        inference_task="Automatic Speech Recognition",
        model_server_name="NVIDIA NIM Nemotron Transcribe",
        model_server_tag="1.0.0",
    )

    models = await source.discover_for_deployment(_make_deployment("half-nim"))

    assert models["half-nim"].provider == "hosted_vllm"


@pytest.mark.asyncio
async def test_known_native_provider_is_never_overwritten_by_nim_declaration():
    """A hamsa pod that somehow carries a NIM server declaration keeps hamsa.

    Provider detection is per-file protocol mapping: the independently
    detected native providers own their pods, and a serving-stack declaration
    never reassigns them.
    """
    source = LocalDeploymentSource.__new__(LocalDeploymentSource)
    source._get_configmap_field = AsyncMock(return_value=None)
    source._probe_openapi_paths = AsyncMock(
        return_value=frozenset({"/tts/stream", "/v1/audio/transcriptions", "/v1/audio/translations"})
    )
    source._discover_model_ids = AsyncMock(
        return_value=(["hamsa-tts"], "hamsa", None, frozenset())
    )
    source._probe_capability_facts = AsyncMock(return_value=None)
    source._declaration_lookup = lambda uuid: InferenceDeclaration(
        inference_task="Text-to-Speech",
        model_server_name="NVIDIA NIM Nemotron Transcribe",
        model_server_tag="1.0.0",
    )

    models = await source.discover_for_deployment(_make_deployment("hamsa-nim"))

    assert models["hamsa-nim"].provider == "hamsa"


@pytest.mark.asyncio
async def test_no_task_lookup_leaves_path_detection_unchanged():
    """A controller that predates tier 0 (or a not-yet-polled deployment)
    discovers exactly what path detection says."""
    source = LocalDeploymentSource.__new__(LocalDeploymentSource)
    source._get_configmap_field = AsyncMock(return_value=None)
    source._probe_openapi_paths = AsyncMock(
        return_value=frozenset({"/v1/chat/completions", "/v1/audio/speech"})
    )
    source._discover_model_ids = AsyncMock(
        return_value=(["some-chat-tts"], "", None, frozenset())
    )
    source._probe_capability_facts = AsyncMock(return_value=None)

    dep = _make_deployment("plain")
    models = await source.discover_for_deployment(dep)

    assert models["plain"].mode == "chat"
    assert models["plain"].inference_task is None


@pytest.mark.asyncio
async def test_deployment_advertising_multiple_ids_registers_only_the_first():
    """One deployment is one model, so a multi-id advertisement is truncated.

    Registering the extra ids would create rows the reconciler cannot match to a
    deployment (they share one uuid), so the first id wins and the rest are
    logged. A deployment that genuinely serves several models is out of scope.
    """
    source = LocalDeploymentSource.__new__(LocalDeploymentSource)
    source._get_configmap_field = AsyncMock(return_value=None)
    source._probe_openapi_paths = AsyncMock(
        return_value=frozenset({"/v1/convert/source", "/health"})
    )
    source._discover_model_ids = AsyncMock(
        return_value=(["PP-DocLayoutV3", "PP-StructureV3"], "", None, frozenset())
    )
    source._probe_capability_facts = AsyncMock(return_value=None)

    dep = _make_deployment("doc-uuid")
    models = await source.discover_for_deployment(dep)

    assert set(models.keys()) == {"doc-uuid"}
    model = models["doc-uuid"]
    assert model.model_id == "PP-DocLayoutV3"
    # /v1/convert/* no longer implies a docling provider; falls back to
    # the default hosted_vllm classification.
    assert model.provider == "hosted_vllm"
    assert model.api_base == "http://s-doc-uuid.adeo.svc.cluster.local:8080/v1"


@pytest.mark.asyncio
async def test_ocr_path_deployment_registers_as_paddlex_ocr():
    source = LocalDeploymentSource.__new__(LocalDeploymentSource)
    source._get_configmap_field = AsyncMock(return_value=None)
    source._probe_openapi_paths = AsyncMock(
        return_value=frozenset({"/v1/ocr", "/health"})
    )
    source._discover_model_ids = AsyncMock(
        return_value=(["PP-DocLayoutV3"], "", None, frozenset())
    )
    source._probe_capability_facts = AsyncMock(return_value=None)

    dep = _make_deployment("ocr-uuid")
    models = await source.discover_for_deployment(dep)

    assert set(models.keys()) == {"ocr-uuid"}
    model = models["ocr-uuid"]
    # A /v1/ocr-only model registers as a paddlex OCR model.
    assert model.mode == "ocr"
    assert model.provider == "paddlex"
    assert model.api_base == "http://s-ocr-uuid.adeo.svc.cluster.local:8080/v1"


@pytest.mark.asyncio
async def test_configmap_model_id_wins_and_stays_single():
    source = LocalDeploymentSource.__new__(LocalDeploymentSource)
    source._get_configmap_field = AsyncMock(return_value=None)
    source._probe_openapi_paths = AsyncMock(return_value=frozenset({"/v1/convert/source"}))
    # _discover_model_ids returns a single id when the ConfigMap MODEL_ID wins
    source._discover_model_ids = AsyncMock(return_value=(["PP-DocLayoutV3"], "", None, frozenset()))
    source._probe_capability_facts = AsyncMock(return_value=None)

    dep = _make_deployment("doc-uuid")
    models = await source.discover_for_deployment(dep)

    # A single resolved model id yields a single uuid-keyed record
    assert list(models.keys()) == ["doc-uuid"]
    assert models["doc-uuid"].model_id == "PP-DocLayoutV3"


@pytest.mark.asyncio
async def test_discover_model_ids_configmap_takes_precedence():
    source = LocalDeploymentSource.__new__(LocalDeploymentSource)
    source._get_configmap_field = AsyncMock(return_value="PP-DocLayoutV3")
    source._query_v1_models = AsyncMock(
        return_value=(["PP-DocLayoutV3", "PP-StructureV3"], "", 4096, frozenset())
    )

    model_ids, _, max_model_len, task_types = await source._discover_model_ids("doc-uuid")

    # ConfigMap MODEL_ID overrides the /v1/models fan-out (backward compat),
    # but the backend is still probed for its advertised window so the
    # token-budget stamp can be derived from it. The served task types ride
    # the same probe, so a TI2I server keeps its stamp suppressed.
    assert model_ids == ["PP-DocLayoutV3"]
    assert max_model_len == 4096
    assert task_types == frozenset()
    source._query_v1_models.assert_awaited_once()


@pytest.mark.asyncio
async def test_configmap_id_with_failed_probe_degrades_to_no_window():
    """A ConfigMap-selected id whose backend probe fails must not invent a
    window; no window means no budgets stamped."""
    source = LocalDeploymentSource.__new__(LocalDeploymentSource)
    source._get_configmap_field = AsyncMock(return_value="org/model")

    async def _boom(uuid):
        raise RuntimeError("probe failed")

    source._query_v1_models = AsyncMock(side_effect=_boom)

    model_ids, owned_by, max_model_len, task_types = await source._discover_model_ids("uuid-1")

    assert model_ids == ["org/model"]
    assert owned_by is None
    assert max_model_len is None
    assert task_types == frozenset()


@pytest.mark.asyncio
async def test_query_v1_models_reads_max_model_len():
    """The window the backend advertises is captured for the budget stamp."""
    source = LocalDeploymentSource.__new__(LocalDeploymentSource)
    source._get_configmap_field = AsyncMock(return_value=None)

    class _Client:
        async def get(self, url):
            return httpx.Response(
                200,
                json={
                    "object": "list",
                    "data": [{"id": "org/model", "owned_by": "sglang", "max_model_len": 524288}],
                },
                request=httpx.Request("GET", url),
            )

    source._client = _Client()
    model_ids, owned_by, max_model_len, task_types = await source._query_v1_models("uuid-1")

    assert model_ids == ["org/model"]
    assert owned_by == "sglang"
    assert max_model_len == 524288
    assert task_types == frozenset()


@pytest.mark.asyncio
async def test_no_model_id_falls_back_to_uuid():
    source = LocalDeploymentSource.__new__(LocalDeploymentSource)
    source._get_configmap_field = AsyncMock(return_value=None)
    source._probe_openapi_paths = AsyncMock(return_value=frozenset())
    source._discover_model_ids = AsyncMock(return_value=([], None, None, frozenset()))
    source._probe_capability_facts = AsyncMock(return_value=None)

    dep = _make_deployment("uuid-fallback")
    models = await source.discover_for_deployment(dep)

    assert list(models.keys()) == ["uuid-fallback"]
    assert models["uuid-fallback"].model_id == "uuid-fallback"
    # The uuid is a placeholder, not an id the backend advertised. Marking it
    # is what stops the reconciler from mistaking this for a rename.
    assert models["uuid-fallback"].model_id_is_fallback is True


@pytest.mark.asyncio
async def test_discovered_model_id_is_not_flagged_as_a_fallback():
    """A real probe result must be distinguishable from the uuid placeholder."""
    source = LocalDeploymentSource.__new__(LocalDeploymentSource)
    source._get_configmap_field = AsyncMock(return_value=None)
    source._probe_openapi_paths = AsyncMock(return_value=frozenset())
    source._discover_model_ids = AsyncMock(
        return_value=(["org/model"], None, None, frozenset())
    )
    source._probe_capability_facts = AsyncMock(return_value=None)

    dep = _make_deployment("uuid-real")
    models = await source.discover_for_deployment(dep)

    assert models["uuid-real"].model_id == "org/model"
    assert models["uuid-real"].model_id_is_fallback is False


class TestDiscoverFanOut:
    """``discover()`` fans out across deployments instead of awaiting each in turn."""

    def _source(self, deployments):
        source = LocalDeploymentSource.__new__(LocalDeploymentSource)
        source._synthetic_probe_cache = {}
        apps_api = MagicMock()
        apps_api.list_namespaced_deployment.return_value = MagicMock(items=deployments)
        source.apps_api = apps_api
        return source

    @pytest.mark.asyncio
    async def test_every_deployment_is_discovered_and_keyed_by_uuid(self):
        source = self._source([_make_deployment("uuid-1"), _make_deployment("uuid-2")])
        source._get_configmap_field = AsyncMock(return_value=None)
        source._probe_openapi_paths = AsyncMock(return_value=frozenset())
        source._discover_model_ids = AsyncMock(return_value=(["m"], None, None, frozenset()))
        source._probe_capability_facts = AsyncMock(return_value=None)

        models = await source.discover()

        assert set(models.keys()) == {"uuid-1", "uuid-2"}

    @pytest.mark.asyncio
    async def test_discovery_is_concurrent_not_serial(self):
        """Three deployments whose probes each take 50ms must finish in ~50ms, not 150ms.

        This is the regression guard for the serial fan-out: a per-deployment
        ``await`` in a loop takes the sum of the probe latencies, so a
        deliberately slow probe makes the difference measurable without a clock
        stub.
        """
        source = self._source([_make_deployment(f"uuid-{i}") for i in range(3)])
        source._get_configmap_field = AsyncMock(return_value=None)
        source._probe_openapi_paths = AsyncMock(return_value=frozenset())

        async def slow_discover(uuid):
            await asyncio.sleep(0.05)
            return ([uuid], None, None, frozenset())

        source._discover_model_ids = AsyncMock(side_effect=slow_discover)

        started = time.monotonic()
        models = await source.discover()
        elapsed = time.monotonic() - started

        assert set(models.keys()) == {"uuid-0", "uuid-1", "uuid-2"}
        assert elapsed < 0.12, f"fan-out looks serial: {elapsed:.3f}s for 3 x 50ms"

    @pytest.mark.asyncio
    async def test_deployments_without_a_workload_id_are_skipped(self):
        no_label = MagicMock()
        no_label.metadata.labels = {}
        source = self._source([_make_deployment("uuid-1"), no_label])
        source._get_configmap_field = AsyncMock(return_value=None)
        source._probe_openapi_paths = AsyncMock(return_value=frozenset())
        source._discover_model_ids = AsyncMock(return_value=(["m"], None, None, frozenset()))
        source._probe_capability_facts = AsyncMock(return_value=None)

        models = await source.discover()

        assert set(models.keys()) == {"uuid-1"}


class TestProbeV1Models:
    """The shared /v1/models probe, used by both discovery sources."""

    @pytest.mark.asyncio
    async def test_openai_shape_returns_the_ids(self):
        class _Client:
            async def get(self, url):
                return httpx.Response(
                    200,
                    json={"object": "list", "data": [{"id": "org/model"}]},
                    request=httpx.Request("GET", url),
                )

        details = await probe_v1_models_details(_Client(), "http://x/v1/models")
        assert details[0] == ["org/model"]

    @pytest.mark.asyncio
    async def test_405_means_no_openai_surface_not_a_failure(self):
        """A native-surface pod answers 405, which is a normal result."""

        class _Client:
            async def get(self, url):
                return httpx.Response(
                    405, request=httpx.Request("GET", url)
                )

        details = await probe_v1_models_details(_Client(), "http://x/v1/models")
        assert details == ([], None, None, frozenset())

    @pytest.mark.asyncio
    async def test_server_error_raises_so_the_caller_decides(self):
        """A 500 is a real failure; each source handles it its own way."""

        class _Client:
            async def get(self, url):
                return httpx.Response(
                    500, request=httpx.Request("GET", url)
                )

        with pytest.raises(httpx.HTTPStatusError):
            await probe_v1_models_details(_Client(), "http://x/v1/models")
