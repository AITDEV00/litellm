"""Regression tests for LiteLLMClient per-op error resilience.

The per-op helpers (_delete_one, _register_one, _patch_one) must gracefully
degrade on ANY error (not just httpx.HTTPStatusError). Because batch() fans out
with asyncio.gather (no return_exceptions=True), a bare ConnectError/Timeout
in one model op would otherwise propagate and abort the entire reconcile,
dropping the remaining deletes/registers/patches.
"""

from dataclasses import replace
from unittest.mock import AsyncMock

import httpx
import pytest

from controller.capabilities import CapabilityFacts
from controller.litellm_client import LiteLLMClient, _register_payload
from controller.models import OicmModel


def _make_model(model_id="test-model", provider="hosted_vllm", mode="chat", api_surface=None):
    return OicmModel(
        uuid="uuid-1",
        model_id=model_id,
        model_name=model_id,
        namespace="adeo",
        ready_replicas=1,
        total_replicas=1,
        mode=mode,
        provider=provider,
        api_surface=api_surface,
    )


class _RaisingClient:
    """An httpx.AsyncClient stand-in that raises a transient network error."""

    def __init__(self, exc: Exception):
        self._exc = exc

    async def post(self, *args, **kwargs):
        raise self._exc

    async def patch(self, *args, **kwargs):
        raise self._exc


@pytest.mark.asyncio
async def test_delete_one_degrades_on_connect_error():
    client = LiteLLMClient(read_only=False, client=_RaisingClient(httpx.ConnectError("boom")))
    result = await client._delete_one("mid-1")
    assert result is False


@pytest.mark.asyncio
async def test_register_one_degrades_on_timeout():
    client = LiteLLMClient(read_only=False, client=_RaisingClient(httpx.ReadTimeout("timed out")))
    result = await client._register_one(_make_model())
    assert result is None


@pytest.mark.asyncio
async def test_patch_one_degrades_on_connect_error():
    client = LiteLLMClient(read_only=False, client=_RaisingClient(httpx.ConnectError("boom")))
    result = await client._patch_one("litellm-id", {"model": "m"})
    assert result is False


class _RecordingClient:
    """An httpx.AsyncClient stand-in that records the PATCH body it was sent."""

    def __init__(self):
        self.calls = []

    async def patch(self, url, json=None, **kwargs):
        self.calls.append((url, json))
        return httpx.Response(200, json={"ok": True}, request=httpx.Request("PATCH", url))


@pytest.mark.asyncio
async def test_rename_sends_the_name_and_params_in_one_patch():
    """A rename is one PATCH, so the row is retitled without being rebuilt.

    The params ride along because the gateway merges them; sending only the name
    would leave a stale api_base behind after a redeploy.
    """
    recording = _RecordingClient()
    client = LiteLLMClient(read_only=False, client=recording)
    params = {"model": "hosted_vllm/org/model", "api_base": "http://s:8080/v1"}

    result = await client._rename_one("litellm-id-1", "hosted_vllm/org/model", params)

    assert result is True
    assert len(recording.calls) == 1
    url, body = recording.calls[0]
    assert url.endswith("/model/litellm-id-1/update")
    assert body["model_name"] == "hosted_vllm/org/model"
    assert body["litellm_params"] == params
    # The rename lane must never carry a wholesale params rewrite: the gateway
    # merges, so an omitted operator key (reasoning_effort) survives.
    assert "reasoning_effort" not in body["litellm_params"]


@pytest.mark.asyncio
async def test_rename_degrades_on_connect_error():
    client = LiteLLMClient(read_only=False, client=_RaisingClient(httpx.ConnectError("boom")))
    result = await client._rename_one("litellm-id", "name", {"model": "m"})
    assert result is False


@pytest.mark.asyncio
async def test_register_payload_stamps_api_surface_for_hamsa_v1():
    """A hamsa pod sniffed as the v1 surface must register litellm_params with
    api_surface=v1 so the gateway builds /v1/speech URLs."""
    captured = {}

    class _CaptureClient:
        async def post(self, url, **kwargs):
            captured["json"] = kwargs["json"]
            return httpx.Response(200, json={"model_id": "mid-1"}, request=httpx.Request("POST", url))

    client = LiteLLMClient(read_only=False, client=_CaptureClient())
    model = _make_model(model_id="hamsa-tts-new", provider="hamsa", api_surface="v1")

    result = await client._register_one(model)
    assert result == "mid-1"
    assert captured["json"]["litellm_params"]["api_surface"] == "v1"
    # And the hamsa api_base stays bare (no /v1) regardless of surface.
    assert captured["json"]["litellm_params"]["api_base"].endswith(":8080")


def test_register_payload_does_not_inject_an_empty_provider_api_key():
    payload = _register_payload(_make_model(provider="hamsa", mode="audio_transcription"), None)

    assert "api_key" not in payload["litellm_params"]


@pytest.mark.asyncio
async def test_register_payload_omits_api_surface_when_unset():
    captured = {}

    class _CaptureClient:
        async def post(self, url, **kwargs):
            captured["json"] = kwargs["json"]
            return httpx.Response(200, json={"model_id": "mid-2"}, request=httpx.Request("POST", url))

    client = LiteLLMClient(read_only=False, client=_CaptureClient())
    await client._register_one(_make_model(model_id="llama-3"))
    assert "api_surface" not in captured["json"]["litellm_params"]


@pytest.mark.asyncio
async def test_register_payload_stamps_the_token_budget_split():
    """A probed chat model must register a usable budget split.

    The gateway's own /v1/models discovery fills unset token fields with the
    raw context window, which makes clients send max_tokens == window and 400
    on every request. A stored key wins per-key, so the payload must stamp the
    split, including max_tokens (the legacy field the discovery refresh would
    otherwise re-poison).
    """
    captured = {}

    class _CaptureClient:
        async def post(self, url, **kwargs):
            captured["json"] = kwargs["json"]
            return httpx.Response(200, json={"model_id": "mid-3"}, request=httpx.Request("POST", url))

    client = LiteLLMClient(read_only=False, client=_CaptureClient())
    model = replace(_make_model(), max_model_len=524288)

    await client._register_one(model)

    info = captured["json"]["model_info"]
    assert info["max_output_tokens"] == 64000
    assert info["max_input_tokens"] == 524288 - 64000 - 64
    assert info["context_length"] == 524288
    assert info["max_tokens"] == 64000


@pytest.mark.asyncio
async def test_register_payload_claims_no_budget_for_unprobed_model():
    """No advertised window means no token claims; the payload keeps only
    the provenance fields, leaving the gateway's discovery in charge."""
    payload = _register_payload(_make_model(), None)
    for key in ("max_tokens", "max_input_tokens", "max_output_tokens", "context_length"):
        assert key not in payload["model_info"]


@pytest.mark.asyncio
async def test_register_payload_stamps_capability_flags():
    """A probed vision model must register supports_vision true (and the
    audio flag): the litellm extension derives its image-input gate from that
    flag alone and silently drops attached images when it is not exactly
    true."""
    captured = {}

    class _CaptureClient:
        async def post(self, url, **kwargs):
            captured["json"] = kwargs["json"]
            return httpx.Response(200, json={"model_id": "mid-4"}, request=httpx.Request("POST", url))

    client = LiteLLMClient(read_only=False, client=_CaptureClient())
    model = replace(
        _make_model(),
        capability_facts=CapabilityFacts(accepts_image=True, accepts_audio=False),
    )

    await client._register_one(model)

    info = captured["json"]["model_info"]
    assert info["supports_vision"] is True
    assert info["supports_audio_input"] is False
    assert "architecture" not in info


@pytest.mark.asyncio
async def test_register_payload_claims_no_capability_for_unprobed_model():
    """No probe verdict means no capability claims; the payload must not
    invent a false any more than a true."""
    payload = _register_payload(_make_model(), None)
    for key in ("supports_vision", "supports_audio_input", "architecture"):
        assert key not in payload["model_info"]


@pytest.mark.asyncio
async def test_batch_preserves_none_placeholders_for_failed_registers():
    """batch() must keep None for a failed register so callers can align ids to
    inputs by position.

    Regression: batch() used to do `registered_ids = [r for r in reg_results if r]`,
    dropping the failed register's None. execute() then zipped the shorter list
    against ALL registers, shifting ids onto the wrong models after a failure.
    """
    client = LiteLLMClient(read_only=False)

    async def _reg_success(*args, **kwargs):
        return "id-1"

    async def _reg_fail(*args, **kwargs):
        return None  # e.g. _register_one caught a network error

    async def _reg_success2(*args, **kwargs):
        return "id-3"

    client._delete_one = AsyncMock(return_value=True)
    client._patch_one = AsyncMock(return_value=True)

    # Override _register_one with per-call behavior via a side-effect list.
    calls = [_reg_success, _reg_fail, _reg_success2]
    call_iter = iter(calls)

    async def _register_one(*args, **kwargs):
        return await next(call_iter)()

    client._register_one = _register_one

    _, registered, _, _ = await client.batch(
        deletes=["del-1"],
        registers=[(_make_model("m-a"), None), (_make_model("m-b"), None), (_make_model("m-c"), None)],
        patches=[],
    )

    # Position-preserving: the failed register (None) stays at index 1.
    assert registered == ["id-1", None, "id-3"]


@pytest.mark.asyncio
async def test_list_all_models_groups_by_uuid_alone():
    """The gateway join key must be the deployment uuid, not `{uuid}::{name}`.

    OICM's `model_name` is the deployment's GUI label, which can differ from the
    id the server serves. The gateway row is matched by uuid, so grouping on a
    composite that includes the name would break the join for every renamed
    deployment.
    """
    payload = {
        "data": [
            {
                "model_id": "gw-1",
                "model_name": "zai-org/GLM-5.3",
                "model_info": {"id": "gw-1", "oicm_uuid": "9dcd9568"},
            },
            {
                # Same uuid, but the gateway name differs from OICM's label.
                "model_name": "Qwen/Qwen3.6-35B-A3B-FP8",
                "model_info": {"id": "gw-2", "oicm_uuid": "894cea22"},
            },
            {
                # No oicm_uuid: not controller-managed, so it is not grouped.
                "model_name": "admin-added",
                "model_info": {"id": "gw-3"},
            },
        ]
    }

    class _InfoClient:
        async def get(self, url, **kwargs):
            return httpx.Response(200, json=payload, request=httpx.Request("GET", url))

    client = LiteLLMClient(read_only=False, client=_InfoClient())
    grouped = await client.list_all_models_by_key()

    assert set(grouped.keys()) == {"9dcd9568", "894cea22"}
    assert grouped["9dcd9568"][0]["model_id"] == "gw-1"
    assert grouped["894cea22"][0]["model_id"] == "gw-2"


@pytest.mark.asyncio
async def test_list_all_models_strips_the_submariner_prefix_when_grouping():
    """A cross-cluster row must group under the uuid its own OICM reports.

    A Submariner import stores `submariner:abudhabi:<uuid>` while Abu Dhabi's
    OICM returns the bare uuid. Grouping on the namespaced value would mean the
    row could never find its status, because the poller keys snapshots by the
    bare uuid.
    """
    payload = {
        "data": [
            {
                "model_name": "zai-org/GLM-5.2-FP8",
                "model_info": {
                    "id": "gw-ad",
                    "oicm_uuid": "submariner:abudhabi:766b1720",
                },
            },
            {
                "model_name": "Qwen/Qwen3.6-35B-A3B-FP8",
                "model_info": {"id": "gw-local", "oicm_uuid": "894cea22"},
            },
        ]
    }

    class _InfoClient:
        async def get(self, url, **kwargs):
            return httpx.Response(200, json=payload, request=httpx.Request("GET", url))

    client = LiteLLMClient(read_only=False, client=_InfoClient())
    grouped = await client.list_all_models_by_key()

    assert set(grouped.keys()) == {"766b1720", "894cea22"}
    assert grouped["766b1720"][0]["model_id"] == "gw-ad"


@pytest.mark.asyncio
async def test_patch_status_sends_blocked_cluster_and_the_block_in_one_body():
    """A status change must be one write carrying both owners' keys.

    `blocked` is a top-level column and the rest is a nested `model_info`
    object; sending them separately would be two reloads for one fact change.
    The cluster and source name ride along so a row registered before either
    field existed gains them on its first status write.
    """
    seen = {}

    class _PatchClient:
        async def patch(self, url, json=None, **kwargs):
            seen["url"] = url
            seen["json"] = json
            return httpx.Response(200, json={"message": "ok"}, request=httpx.Request("PATCH", url))

    client = LiteLLMClient(read_only=False, client=_PatchClient())
    ok = await client.patch_status(
        "mid-1",
        True,
        "abudhabi",
        "abudhabi-oicm",
        oicm_task="Text-to-Speech",
        oicm_block={"v": 1, "status": "Stopped"},
    )

    assert ok is True
    assert seen["url"].endswith("/model/mid-1/update")
    assert seen["json"]["blocked"] is True
    assert seen["json"]["model_info"]["oicm_cluster"] == "abudhabi"
    assert seen["json"]["model_info"]["oicm_source_name"] == "abudhabi-oicm"
    assert seen["json"]["model_info"]["oicm_task"] == "Text-to-Speech"
    assert seen["json"]["model_info"]["oicm"] == {"v": 1, "status": "Stopped"}


@pytest.mark.asyncio
async def test_register_payload_stamps_the_cluster():
    """A registered row must say which cluster its deployment is in.

    The uuid alone cannot answer that once a cross-cluster import shares a model
    name with a local deployment, so the cluster is stored alongside it.
    """
    model = _make_model()
    model = replace(model, cluster="abudhabi")

    payload = _register_payload(model, None)

    assert payload["model_info"]["oicm_cluster"] == "abudhabi"


def test_register_payload_stamps_the_declared_task():
    """The declared task is a row fact, independent of the serving mode.

    A VibeVoice-ASR row is mode=chat but task=Automatic Speech Recognition;
    losing the task would leave the /endpoints surface inferring from mode.
    """
    model = replace(_make_model(), inference_task="Automatic Speech Recognition")

    payload = _register_payload(model, None)

    assert payload["model_info"]["oicm_task"] == "Automatic Speech Recognition"


def test_register_payload_omits_the_task_when_undeclared():
    # No declaration, no key: a source that predates the field must not gain
    # a null stamp.
    payload = _register_payload(_make_model(), None)
    assert "oicm_task" not in payload["model_info"]


def test_register_payload_gives_tts_a_pod_accepted_health_voice():
    """The audio_speech health probe must not send an OpenAI voice name.

    The gateway defaults the probe voice to "alloy"; a task-declared TTS pod on
    this platform rejects unknown voices with a 400 (Drama 3 accepts only
    "default", "" or a registered voice), so without this stamp the row flips
    health-red forever.
    """
    model = replace(
        _make_model(model_id="fishaudio/drama-3"),
        mode="text_to_speech",
        inference_task="Text-to-Speech",
    )

    payload = _register_payload(model, None)

    assert payload["model_info"]["health_check_voice"] == "default"


def test_register_payload_keeps_other_tts_voice_contracts():
    """A path-detected TTS pod keeps the gateway's default probe voice.

    hamsa requires a real speaker name and would 400 on "default"; inception and
    omnivoice accept "alloy". The stamp is only for task-declared TTS, where the
    rejection was verified live.
    """
    model = replace(_make_model(model_id="hamsa-tts-new"), mode="text_to_speech")

    payload = _register_payload(model, None)

    assert "health_check_voice" not in payload["model_info"]


def test_register_payload_never_stamps_a_voice_the_provider_rejects():
    """A hamsa pod that OICM declares Text-to-Speech must not gain "default".

    The task declaration says TTS, but the provider's voice contract is what the
    probe must satisfy: hamsa resolves voice to a speaker name and rejects one it
    does not know. The stamp is scoped to the OpenAI-compatible family, where the
    rejection of "alloy" and the acceptance of "default" were verified live.
    """
    model = replace(
        _make_model(model_id="hamsa-tts-new", provider="hamsa"),
        mode="text_to_speech",
        inference_task="Text-to-Speech",
    )

    payload = _register_payload(model, None)

    assert "health_check_voice" not in payload["model_info"]


def test_register_payload_does_not_stamp_health_voice_for_chat():
    # The stamp is scoped to TTS; a chat row keeps its probe body unchanged.
    payload = _register_payload(_make_model(), None)
    assert "health_check_voice" not in payload["model_info"]


@pytest.mark.asyncio
async def test_report_status_posts_one_batch_and_requires_full_save():
    """The whole cycle's reports ride one POST, and a short save is a failure.

    Treating a partial save as success would let the controller skip rows it
    believes were written, so the loop's refresh bookkeeping would go silent for
    models the gateway never stored.
    """
    seen = {}

    class _PostClient:
        async def post(self, url, json=None, **kwargs):
            seen["url"] = url
            seen["json"] = json
            return httpx.Response(
                200,
                json={"saved": len(json["reports"]), "received": len(json["reports"])},
                request=httpx.Request("POST", url),
            )

    client = LiteLLMClient(read_only=False, client=_PostClient())
    ok = await client.report_status([{"model_name": "m1", "litellm_model_id": "id-1", "healthy": True}])

    assert ok is True
    assert seen["url"].endswith("/oicm/v1/status-reports")
    assert seen["json"]["reporter"] == "oicm-controller"
    assert len(seen["json"]["reports"]) == 1


@pytest.mark.asyncio
async def test_report_status_empty_batch_writes_nothing():
    client = LiteLLMClient(read_only=False, client=_RaisingClient(httpx.ConnectError("boom")))
    assert await client.report_status([]) is True


@pytest.mark.asyncio
async def test_report_heartbeats_maps_per_cluster_results():
    """One POST carries every source; the answer must stay keyed per cluster."""
    seen = {}

    class _PostClient:
        async def post(self, url, json=None, **kwargs):
            seen["url"] = url
            seen["json"] = json
            return httpx.Response(
                200,
                json={"saved": len(json["heartbeats"]), "received": len(json["heartbeats"])},
                request=httpx.Request("POST", url),
            )

    client = LiteLLMClient(read_only=False, client=_PostClient())
    result = await client.report_heartbeats(["alain", "abudhabi"])

    assert seen["url"].endswith("/oicm/v1/heartbeats")
    assert [h["cluster"] for h in seen["json"]["heartbeats"]] == ["alain", "abudhabi"]
    assert result == {"alain": True, "abudhabi": True}


@pytest.mark.asyncio
async def test_report_heartbeats_failure_returns_empty_not_false():
    """A refused heartbeat must read as 'not recorded', never as 'alive'."""
    client = LiteLLMClient(read_only=False, client=_RaisingClient(httpx.ConnectError("boom")))
    assert await client.report_heartbeats(["alain"]) == {}


@pytest.mark.asyncio
async def test_a_failed_model_info_read_raises_instead_of_looking_empty():
    """An unreadable registry must not be reported as an empty one.

    The reconciler treats an empty map as "nothing is registered yet" and
    registers every deployment again, and /model/new mints a fresh model_id
    rather than replacing, so swallowing the error would double every row.
    """

    class _FailingClient:
        async def get(self, url, **kwargs):
            return httpx.Response(500, json={"error": "boom"}, request=httpx.Request("GET", url))

    client = LiteLLMClient(read_only=False, client=_FailingClient())

    with pytest.raises(httpx.HTTPStatusError):
        await client.list_all_models_by_key()
