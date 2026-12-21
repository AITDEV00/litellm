"""Regression tests for the audio pod URL builder.

The custom voice routes forward to an audio deployment's ``api_base``, which is
registered as ``http://host:8080/v1`` while the forwarded paths also start with
``/v1``. Naive concatenation produced ``/v1/v1/models``, which the pod answers
with 404, so ``GET /v1/audio/models`` and ``GET /v1/audio/health`` were broken
even though the routes were registered.
"""

from __future__ import annotations

import copy
from collections.abc import AsyncIterator
from typing import Any, Final
from unittest.mock import AsyncMock, MagicMock

import httpx
import litellm
import pytest
from fastapi import HTTPException
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import JSONResponse

from litellm import Router
from litellm.proxy import proxy_server, voice_routes
from litellm.proxy.auth.user_api_key_auth import UserAPIKeyAuth
from litellm.proxy.common_utils.http_parsing_utils import read_request_body
from litellm.proxy.litellm_pre_call_utils import LiteLLMProxyRequestSetup
from litellm.proxy.voice_routes import (
    _audio_speech_chunk_generator,
    _join_audio_url,
    _reject_unsupported_explicit_action,
    _resolve_audio_api_base,
    _resolve_audio_model,
    _resolve_audio_target_url,
    _resolve_voice_model,
)


class _FakeRouter:
    """The router surface the voice seam reads, with the real expansion semantics
    for model_name, deployment-id, alias, and team-public-name lookups, so tests
    exercise the same resolution the production router applies."""

    def __init__(self, model_list: list[dict]) -> None:
        self.model_list = model_list
        self.model_group_alias: dict[str, str] = {}

    def get_routable_deployments(
        self,
        model: str,
        request_kwargs: dict[str, object] | None = None,
    ) -> tuple[dict, ...]:
        """Mirror Router._common_checks_available_deployment's identity arms:
        exact model_name, a deployment id (exactly that deployment), a
        model_group_alias (the target group), then the team-public name for the
        caller's team, or across teams for a teamless proxy admin."""
        kwargs: Final[dict] = request_kwargs or {}
        metadata: Final[dict] = kwargs.get("metadata") or {}  # type: ignore[assignment]
        team_id: Final[str | None] = metadata.get("user_api_key_team_id")  # type: ignore[union-attr]
        is_admin: Final[bool] = (
            kwargs.get("litellm_metadata", {}).get("user_api_key_auth") is not None  # type: ignore[union-attr]
            if isinstance(kwargs.get("litellm_metadata"), dict)
            else False
        )
        by_name: Final[list[dict]] = [d for d in self.model_list if d.get("model_name") == model]
        if by_name:
            return tuple(by_name)
        by_id: Final[list[dict]] = [
            d for d in self.model_list if (d.get("model_info") or {}).get("id") == model
        ]
        if by_id:
            return tuple(by_id)
        alias_target: Final[str | None] = self.model_group_alias.get(model)
        if alias_target is not None:
            by_alias: Final[list[dict]] = [d for d in self.model_list if d.get("model_name") == alias_target]
            if by_alias:
                return tuple(by_alias)
        if team_id is not None:
            by_team: Final[list[dict]] = [
                d
                for d in self.model_list
                if (team_id, model)
                == (
                    (d.get("model_info") or {}).get("team_id"),
                    (d.get("model_info") or {}).get("team_public_model_name"),
                )
            ]
            if by_team:
                return tuple(by_team)
        if team_id is None and is_admin:
            across_teams: Final[list[dict]] = [
                d
                for d in self.model_list
                if (d.get("model_info") or {}).get("team_public_model_name") == model
            ]
            if across_teams:
                return tuple(across_teams)
        return ()


@pytest.mark.parametrize(
    ("api_base", "path", "expected"),
    [
        ("http://host:8080/v1", "/v1/models", "http://host:8080/v1/models"),
        ("http://host:8080/v1/", "/v1/models", "http://host:8080/v1/models"),
        ("http://host:8080", "/v1/models", "http://host:8080/v1/models"),
        ("http://host:8080/v1", "/v1/models/abc", "http://host:8080/v1/models/abc"),
        ("http://host:8080/v1", "/health", "http://host:8080/health"),
        ("http://host:8080", "/health", "http://host:8080/health"),
        ("http://host:8080/v1", "/metrics", "http://host:8080/metrics"),
    ],
)
def test_pod_path_is_anchored_at_the_host_root(api_base: str, path: str, expected: str) -> None:
    assert _join_audio_url(api_base, path) == expected


def test_target_url_uses_the_registered_deployment_api_base() -> None:
    router = _FakeRouter(
        [{"litellm_params": {"model": "omnivoice/omnivoice", "api_base": "http://pod:8080/v1"}}]
    )

    assert _resolve_audio_target_url(router, "omnivoice", "/v1/models") == (
        "http://pod:8080/v1/models"
    )


def test_target_url_is_none_when_the_provider_is_not_registered() -> None:
    router = _FakeRouter(
        [{"litellm_params": {"model": "hamsa/hamsa-tts", "api_base": "http://pod:8080/v1"}}]
    )

    assert _resolve_audio_target_url(router, "omnivoice", "/v1/models") is None


class _FakeBinaryResponse:
    """Minimal stand-in for ``HttpxBinaryResponseContent``.

    ``aiter_bytes`` is a coroutine that returns an async iterator, matching the
    openai SDK. A caller that forgets to await it gets a coroutine, and
    ``async for`` over that raises TypeError.
    """

    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = chunks
        self.closed = False

    async def aiter_bytes(self, chunk_size: int | None = None) -> AsyncIterator[bytes]:
        async def _gen() -> AsyncIterator[bytes]:
            for chunk in self.chunks:
                yield chunk

        return _gen()

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_chunk_generator_relays_audio_bytes() -> None:
    response = _FakeBinaryResponse([b"aaa", b"bbb"])

    relayed = [chunk async for chunk in _audio_speech_chunk_generator(response)]

    assert relayed == [b"aaa", b"bbb"]
    assert response.closed is True


def test_audio_model_resolution_prefers_a_speech_deployment() -> None:
    router = _FakeRouter(
        [
            {"model_name": "hamsa-stt", "litellm_params": {"model": "hamsa/hamsa-stt", "mode": "audio_transcription"}},
            {"model_name": "omnivoice", "litellm_params": {"model": "omnivoice/omnivoice", "mode": "audio_speech"}},
        ]
    )

    assert _resolve_audio_model(router) == "omnivoice"


def test_audio_model_resolution_ignores_deployments_without_the_speech_mode() -> None:
    router = _FakeRouter(
        [
            {"model_name": "hamsa-stt", "litellm_params": {"model": "hamsa/hamsa-stt", "mode": "audio_transcription"}},
        ]
    )

    assert _resolve_audio_model(router) is None


def test_audio_model_resolution_reads_mode_from_model_info() -> None:
    """Mode lives in litellm_params for config-file deployments and in
    model_info for API-created ones; both must be recognised."""
    router = _FakeRouter(
        [
            {
                "model_name": "hamsa-tts",
                "litellm_params": {"model": "hamsa/hamsa-tts", "mode": "audio_speech"},
            },
            {
                "model_name": "omnivoice",
                "litellm_params": {"model": "omnivoice/omnivoice"},
                "model_info": {"mode": "audio_speech"},
            },
        ]
    )

    assert _resolve_audio_model(router) == "hamsa-tts"


def test_audio_model_resolution_finds_api_created_deployments_alone() -> None:
    router = _FakeRouter(
        [
            {"model_name": "hamsa-stt", "litellm_params": {"model": "hamsa/hamsa-stt"}},
            {
                "model_name": "omnivoice",
                "litellm_params": {"model": "omnivoice/omnivoice"},
                "model_info": {"mode": "audio_speech"},
            },
        ]
    )

    assert _resolve_audio_model(router) == "omnivoice"


def test_provider_qualified_match_outranks_mode_match() -> None:
    """An explicitly requested provider must never be shadowed by a deployment
    that merely declares audio_speech and happens to be listed first."""
    router = _FakeRouter(
        [
            {
                "model_name": "inception-tts",
                "litellm_params": {"model": "inception/inception-tts", "api_base": "http://inc:8080/v1"},
                "model_info": {"mode": "audio_speech"},
            },
            {
                "model_name": "omnivoice",
                "litellm_params": {"model": "omnivoice/omnivoice", "api_base": "http://omni:8080/v1"},
                "model_info": {"mode": "audio_speech"},
            },
        ]
    )

    assert _resolve_audio_model(router, "omnivoice") == "omnivoice"
    assert _resolve_audio_api_base(router, "omnivoice") == "http://omni:8080/v1"


def test_api_base_falls_through_to_the_next_deployment_when_unset() -> None:
    """A mode match with no api_base must not end the search."""
    router = _FakeRouter(
        [
            {"model_name": "no-base", "model_info": {"mode": "audio_speech"}},
            {
                "model_name": "has-base",
                "litellm_params": {"model": "omnivoice/omnivoice", "api_base": "http://pod:8080/v1"},
                "model_info": {"mode": "audio_speech"},
            },
        ]
    )

    assert _resolve_audio_api_base(router) == "http://pod:8080/v1"


def test_provider_scoped_lookup_does_not_fall_through_to_another_provider() -> None:
    """An explicitly requested provider must never resolve to a different one.

    The health, models and metrics routes forward to a named provider's pod. If
    no deployment of that provider exists, returning another provider's api_base
    forwards the request to a server that cannot answer it, which is worse than
    reporting that the provider is unregistered.
    """
    router = _FakeRouter(
        [
            {
                "model_name": "hamsa-tts",
                "litellm_params": {
                    "model": "hamsa/hamsa-tts",
                    "mode": "audio_speech",
                    "api_base": "http://hamsa:8080/v1",
                },
            },
            {
                "model_name": "omnivoice",
                "litellm_params": {
                    "model": "omnivoice/omnivoice",
                    "mode": "audio_speech",
                    "api_base": "http://omnivoice:8080/v1",
                },
            },
        ]
    )

    assert _resolve_audio_api_base(router, provider="omnivoice") == "http://omnivoice:8080/v1"
    assert _resolve_audio_api_base(router, provider="inception") is None


def test_voice_management_fallback_skips_providers_without_voice_support() -> None:
    """A no-model voice-management request must resolve to a provider that
    supports voice actions, not whichever audio deployment registered first.

    The gateway registers inception-tts before the voice-capable providers, so
    the generic audio fallback sent every no-model /v1/voices request to a
    provider that rejects voice management outright.
    """
    router: Final = _FakeRouter(
        [
            {
                "model_name": "inception-tts",
                "litellm_params": {"model": "inception/inception-tts", "mode": "audio_speech"},
            },
            {
                "model_name": "hamsa-tts-new",
                "litellm_params": {"model": "hamsa/hamsa-tts-new", "mode": "audio_speech"},
            },
        ]
    )

    assert _resolve_audio_model(router) == "inception-tts"
    assert _resolve_voice_model(router, action="register") == "hamsa-tts-new"


def test_voice_list_skips_providers_without_a_read_api() -> None:
    """A read action must only resolve to a provider that serves it.

    Hamsa implements voice registration and loading but has no list
    endpoint, so a no-model list request routed there failed Hamsa's
    register validation. The read actions must skip it and land on the
    one deployment that serves them.
    """
    router: Final = _FakeRouter(
        [
            {
                "model_name": "hamsa-tts-new",
                "litellm_params": {"model": "hamsa/hamsa-tts-new", "mode": "audio_speech"},
            },
            {
                "model_name": "omnivoice",
                "litellm_params": {"model": "omnivoice/omnivoice", "mode": "audio_speech"},
            },
        ]
    )

    assert _resolve_voice_model(router, action="register") == "hamsa-tts-new"
    assert _resolve_voice_model(router, action="list") == "omnivoice"
    assert _resolve_voice_model(router, action="list_profiles") == "omnivoice"
    assert _resolve_voice_model(router, action="get_profile") == "omnivoice"


def test_voice_management_falls_back_to_none_when_no_provider_supports_voice() -> None:
    router: Final = _FakeRouter(
        [
            {
                "model_name": "inception-tts",
                "litellm_params": {"model": "inception/inception-tts", "mode": "audio_speech"},
            },
        ]
    )

    assert _resolve_voice_model(router, action="register") is None


_HIDDEN: Final = {
    "_hidden_params": {
        "model_id": "9cf166e2-02b5-497e-8ec6-4dcd48a58b4e",
        "litellm_call_id": "call-abc",
        "additional_headers": {"x-litellm-model-group": "fishaudio/drama-3"},
    }
}


def _mnemonic_request(path: str, payload: bytes = b"", query_string: bytes = b"") -> Request:
    """A request with the shape _route_voice_management actually reads.

    The route resolves model from body or form, then from the query string, so a
    regression test that mirrors only the body cannot catch a scope bug. This
    helper exposes the query string the same way Starlette does.
    """
    request = Request(
        {
            "type": "http",
            "method": "POST" if payload else "GET",
            "path": path,
            "headers": Headers({"content-type": "application/json"}).raw,
            "query_string": query_string,
        }
    )

    async def _receive() -> dict:
        return {"type": "http.request", "body": payload, "more_body": False}

    request._receive = _receive  # pyright: ignore[reportPrivateUsage]  # starlette offers no public body-injection hook
    return request


@pytest.mark.asyncio
async def test_create_voice_consumed_multipart_reaches_missing_audio_validation():
    encoded: Final = httpx.Request(
        "POST",
        "http://test/v1/audio/voices",
        data={"name": "GuideTest", "consent": "Test only", "ref_text": "Sample"},
        files={"ref_audio": ("empty.wav", b"", "application/octet-stream")},
    )
    body: Final = encoded.read()
    messages: Final = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive() -> dict[str, Any]:
        return messages.pop(0)

    request: Final = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/v1/audio/voices",
            "headers": [(b"content-type", encoded.headers["content-type"].encode())],
            "query_string": b"model=fishaudio/drama-3",
        },
        receive=receive,
    )
    form = await request.form()
    parsed = await read_request_body(request)
    assert parsed["name"] == "GuideTest"
    assert parsed["consent"] == "Test only"
    assert parsed["ref_text"] == "Sample"
    assert await form["ref_audio"].read() == b""
    assert parsed == await read_request_body(request)


@pytest.mark.asyncio
async def test_create_voice_urlencoded_body_reaches_missing_audio_validation():
    """An x-www-form-urlencoded upload must hit the same 400 as multipart.

    Auth's pre-read consumes the form stream via request.form(); a route that
    then calls request.body() for urlencoded bodies raises "Stream consumed"
    and the client sees a 500 instead of the guide's ref_audio 400. The route
    must read form bodies through request.form(), which re-serves the cached
    parse.
    """
    encoded: Final = httpx.Request(
        "POST",
        "http://test/v1/audio/voices",
        data={"name": "GuideMissingAudio", "consent": "test only", "ref_text": "sample"},
    )
    body: Final = encoded.read()
    messages: Final = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive() -> dict[str, Any]:
        return messages.pop(0)

    request: Final = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/v1/audio/voices",
            "headers": [(b"content-type", b"application/x-www-form-urlencoded")],
            "query_string": b"model=fishaudio/drama-3",
        },
        receive=receive,
    )

    async def _ref_audio_required(**kwargs: Any) -> Any:
        raise HTTPException(status_code=400, detail="'ref_audio' is required for Drama 3 voice registration.")

    async def _identity(**kwargs: Any) -> Any:
        return kwargs["data"]

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(voice_routes, "route_request", _ref_audio_required)
    monkeypatch.setattr(voice_routes, "add_litellm_data_to_request", _identity)
    logging_obj = MagicMock()
    logging_obj.pre_call_hook = AsyncMock(side_effect=lambda **kwargs: kwargs["data"])
    logging_obj.update_request_status = AsyncMock()
    logging_obj.post_call_failure_hook = AsyncMock()
    logging_obj.post_call_response_headers_hook = AsyncMock(return_value={})
    monkeypatch.setattr(proxy_server, "proxy_logging_obj", logging_obj)
    monkeypatch.setattr(proxy_server, "user_model", None, raising=False)
    monkeypatch.setattr(proxy_server, "llm_router", None, raising=False)
    monkeypatch.setattr(proxy_server, "general_settings", {}, raising=False)
    monkeypatch.setattr(proxy_server, "version", "0.0.0-test", raising=False)
    monkeypatch.setattr(proxy_server, "proxy_config", None, raising=False)
    try:
        # Auth's pre-read: consume the stream exactly like user_api_key_auth does
        await request.form()

        with pytest.raises(HTTPException) as raised:
            await voice_routes.create_voice(
                request=request,
                fastapi_response=MagicMock(),
                user_api_key_dict=MagicMock(user_id=None, allowed_model_region=""),
            )
        assert raised.value.status_code == 400
        assert "ref_audio" in raised.value.detail
    finally:
        monkeypatch.undo()


class TestVoiceManagementModelScoping:
    """A no-model voice call must be scopable with ?model=, not silently fall
    through to the first voice-capable deployment.

    Without the fix the resolver ignores the query string, so a GET /v1/voices
    returns whatever provider _resolve_voice_model picks first (OmniVoice on a
    multi-provider gateway), and the caller's intent is lost.
    """

    def _patch_router(self, monkeypatch: pytest.MonkeyPatch, models: list[dict]) -> Any:
        # keep a live deployment list; the scoping assertions only mean anything
        # if _resolve_voice_model could have picked the OTHER deployment
        router: Final = _FakeRouter(models)
        return router

    def _route_ready(
        self, monkeypatch: pytest.MonkeyPatch, router: Any, resolved: dict[str, Any]
    ) -> None:
        async def _route(**kwargs: Any) -> Any:
            resolved["model"] = kwargs["data"]["model"]

            async def _done() -> dict:
                return {"voices": []}

            return _done()

        async def _add_data(**kwargs: Any) -> Any:
            return kwargs["data"]

        monkeypatch.setattr(voice_routes, "route_request", _route)
        monkeypatch.setattr(voice_routes, "add_litellm_data_to_request", _add_data)
        monkeypatch.setattr("litellm.proxy.proxy_server.llm_router", router, raising=False)
        monkeypatch.setattr("litellm.proxy.proxy_server.user_model", None, raising=False)

        logging_obj = MagicMock()
        logging_obj.pre_call_hook = AsyncMock(side_effect=lambda **kw: kw["data"])
        logging_obj.update_request_status = AsyncMock()
        logging_obj.post_call_failure_hook = AsyncMock()
        logging_obj.post_call_response_headers_hook = AsyncMock(return_value={})
        monkeypatch.setattr("litellm.proxy.proxy_server.proxy_logging_obj", logging_obj)
        monkeypatch.setattr("litellm.proxy.proxy_server.general_settings", {}, raising=False)
        monkeypatch.setattr("litellm.proxy.proxy_server.version", "0.0.0-test", raising=False)
        monkeypatch.setattr("litellm.proxy.proxy_server.proxy_config", None, raising=False)

    @pytest.mark.asyncio
    async def test_list_voices_honors_the_query_model(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        models: Final = [
            {"model_name": "omnivoice", "litellm_params": {"model": "omnivoice/omnivoice", "mode": "audio_speech"}},
            {"model_name": "drama3", "litellm_params": {"model": "drama3/drama-3", "mode": "audio_speech"}},
        ]
        router: Final = self._patch_router(monkeypatch, models)
        resolved: dict[str, Any] = {}
        self._route_ready(monkeypatch, router, resolved)

        # omnivoice is registered first, so a query-less request would pick it.
        # With ?model=drama3 the caller's explicit scope must win.
        request = _mnemonic_request("/v1/voices", query_string=b"model=drama3")
        await voice_routes.list_voices(
            request=request,
            fastapi_response=MagicMock(),
            user_api_key_dict=MagicMock(user_id=None, allowed_model_region="", models=None, team_models=None),
        )

        assert resolved.get("model") == "drama3"

    @pytest.mark.asyncio
    async def test_create_voice_honors_the_query_model(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        models: Final = [
            {"model_name": "omnivoice", "litellm_params": {"model": "omnivoice/omnivoice", "mode": "audio_speech"}},
            {"model_name": "drama3", "litellm_params": {"model": "drama3/drama-3", "mode": "audio_speech"}},
        ]
        router: Final = self._patch_router(monkeypatch, models)
        resolved: dict[str, Any] = {}
        self._route_ready(monkeypatch, router, resolved)

        request = _mnemonic_request("/v1/audio/voices", query_string=b"model=drama3")
        await voice_routes.create_voice(
            request=request,
            fastapi_response=MagicMock(),
            user_api_key_dict=MagicMock(user_id=None, allowed_model_region="", models=None, team_models=None),
        )

        assert resolved.get("model") == "drama3"

    @pytest.mark.asyncio
    async def test_list_voices_without_a_scope_still_falls_back(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # the convenience path must keep working or we break unscoped callers
        _patched_route(monkeypatch, {"voices": []})
        resolved: dict[str, Any] = {}

        async def _route(**kwargs: Any) -> Any:
            resolved["model"] = kwargs["data"]["model"]

            async def _done() -> dict:
                return {"voices": []}

            return _done()

        monkeypatch.setattr(voice_routes, "route_request", _route)
        monkeypatch.setattr("litellm.proxy.proxy_server.llm_router", None, raising=False)

        request = _mnemonic_request("/v1/voices")
        await voice_routes.list_voices(
            request=request,
            fastapi_response=MagicMock(),
            user_api_key_dict=MagicMock(user_id=None, allowed_model_region="", models=None, team_models=None),
        )

        # model=py_server.user_model is None -> _resolve_voice_model with no router -> None
        assert resolved.get("model") is None


class TestExplicitModelRejectsUnsupportedAction:
    """An explicitly scoped voice-management action the chosen provider does
    not support must be refused with a 400 at the route seam.

    The live bug: GET /v1/voices/profiles/{id}?model=fishaudio/drama-3 was
    accepted because the explicit model skipped the capability filter in
    _resolve_voice_model, then the Drama 3 transformation fell into its
    register branch and answered a profile read with a name/ref_audio
    validation error. A scoped request must never be re-routed to another
    provider either: the caller named a pod, so the answer comes from that
    pod or not at all."""

    MODELS: Final = [
        {"model_name": "omnivoice", "litellm_params": {"model": "omnivoice/omnivoice", "mode": "audio_speech"}},
        {"model_name": "drama3", "litellm_params": {"model": "drama3/drama-3", "mode": "audio_speech"}},
    ]

    def _patch(
        self, monkeypatch: pytest.MonkeyPatch, forwarded: dict[str, Any]
    ) -> None:
        self._patch_router(monkeypatch, forwarded, self.MODELS)

    def _patch_router(
        self,
        monkeypatch: pytest.MonkeyPatch,
        forwarded: dict[str, Any],
        models: list[dict],
    ) -> None:
        """Wire the routing path to record whether the request reached it."""

        async def _route(**kwargs: Any) -> Any:
            forwarded["data"] = kwargs["data"]

            async def _done() -> dict:
                return {"should never be returned": True}

            return _done()

        async def _add_data(**kwargs: Any) -> Any:
            return kwargs["data"]

        monkeypatch.setattr(voice_routes, "route_request", _route)
        monkeypatch.setattr(voice_routes, "add_litellm_data_to_request", _add_data)
        monkeypatch.setattr(
            "litellm.proxy.proxy_server.llm_router",
            _FakeRouter(models),
            raising=False,
        )
        monkeypatch.setattr("litellm.proxy.proxy_server.user_model", None, raising=False)

        logging_obj = MagicMock()
        logging_obj.pre_call_hook = AsyncMock(side_effect=lambda **kw: kw["data"])
        logging_obj.update_request_status = AsyncMock()
        logging_obj.post_call_failure_hook = AsyncMock()
        logging_obj.post_call_response_headers_hook = AsyncMock(return_value={})
        monkeypatch.setattr("litellm.proxy.proxy_server.proxy_logging_obj", logging_obj)
        monkeypatch.setattr("litellm.proxy.proxy_server.general_settings", {}, raising=False)
        monkeypatch.setattr("litellm.proxy.proxy_server.version", "0.0.0-test", raising=False)
        monkeypatch.setattr("litellm.proxy.proxy_server.proxy_config", None, raising=False)

    @staticmethod
    def _key(team_id: str | None = None) -> Any:
        return MagicMock(
            user_id=None,
            allowed_model_region="",
            models=None,
            team_models=None,
            team_id=team_id,
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("path", "route_fn", "action"),
        [
            ("/v1/voices/profiles/x", "get_voice_profile", "get_profile"),
            ("/v1/voices/profiles", "list_voice_profiles", "list_profiles"),
            ("/v1/voices/profiles/x", "update_voice_profile", "update_profile"),
        ],
    )
    async def test_scoped_unsupported_action_is_rejected_before_routing(
        self, monkeypatch: pytest.MonkeyPatch, path: str, route_fn: str, action: str
    ) -> None:
        forwarded: dict[str, Any] = {}
        self._patch(monkeypatch, forwarded)

        route_kwargs: Final[dict[str, Any]] = (
            {"profile_id": "x"} if action != "list_profiles" else {}
        )
        with pytest.raises(HTTPException) as raised:
            await getattr(voice_routes, route_fn)(
                request=_mnemonic_request(path, query_string=b"model=drama3"),
                fastapi_response=MagicMock(),
                user_api_key_dict=MagicMock(user_id=None, allowed_model_region="", models=None, team_models=None),
                **route_kwargs,
            )

        assert raised.value.status_code == 400
        assert "does not support" in str(raised.value.detail)
        assert action in str(raised.value.detail)
        assert "drama3" in str(raised.value.detail)
        # the action must never reach the routing path, let alone the
        # transformation's register branch
        assert forwarded == {}

    @pytest.mark.asyncio
    async def test_scoped_supported_action_still_routes(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        forwarded: dict[str, Any] = {}
        self._patch(monkeypatch, forwarded)

        await voice_routes.delete_voice_profile(
            request=_mnemonic_request("/v1/voices/profiles/x", query_string=b"model=drama3"),
            fastapi_response=MagicMock(),
            profile_id="x",
            user_api_key_dict=MagicMock(user_id=None, allowed_model_region="", models=None, team_models=None),
        )

        assert forwarded["data"]["model"] == "drama3"
        assert forwarded["data"]["voice_data"]["action"] == "delete_profile"

    @pytest.mark.asyncio
    async def test_scoped_action_on_unrelated_provider_still_routes(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        forwarded: dict[str, Any] = {}
        self._patch(monkeypatch, forwarded)

        await voice_routes.get_voice_profile(
            request=_mnemonic_request("/v1/voices/profiles/x", query_string=b"model=omnivoice"),
            fastapi_response=MagicMock(),
            profile_id="x",
            user_api_key_dict=MagicMock(user_id=None, allowed_model_region="", models=None, team_models=None),
        )

        assert forwarded["data"]["model"] == "omnivoice"
        assert forwarded["data"]["voice_data"]["action"] == "get_profile"

    @pytest.mark.asyncio
    async def test_unscoped_unsupported_action_still_resolves_to_a_capable_provider(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        forwarded: dict[str, Any] = {}
        self._patch(monkeypatch, forwarded)

        await voice_routes.get_voice_profile(
            request=_mnemonic_request("/v1/voices/profiles/x"),
            fastapi_response=MagicMock(),
            profile_id="x",
            user_api_key_dict=self._key(),
        )

        assert forwarded["data"]["model"] == "omnivoice"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("upstream_model", "expected_provider"),
        [
            ("drama3/fishaudio/drama-3", "drama3"),
            ("hosted_vllm/fishaudio/drama-3", "hosted_vllm"),
        ],
    )
    async def test_scoped_get_profile_rejects_for_both_upstream_spellings(
        self,
        monkeypatch: pytest.MonkeyPatch,
        upstream_model: str,
        expected_provider: str,
    ) -> None:
        """The provider must come from the same resolver the downstream voice
        call uses, never from the public name's slash prefix. A public
        fishaudio/drama-3 row whose upstream transport spelling is
        hosted_vllm/fishaudio/drama-3 is an ordinary hosted_vllm deployment
        with no voice config, and a read scoped to it must name hosted_vllm,
        not silently pass because the prefix split said something else."""
        forwarded: dict[str, Any] = {}
        models: Final = [
            {"model_name": "fishaudio/drama-3", "litellm_params": {"model": upstream_model, "mode": "audio_speech"}},
        ]
        self._patch_router(monkeypatch, forwarded, models)

        with pytest.raises(HTTPException) as raised:
            await voice_routes.get_voice_profile(
                request=_mnemonic_request("/v1/voices/profiles/x", query_string=b"model=fishaudio/drama-3"),
                fastapi_response=MagicMock(),
                profile_id="x",
                user_api_key_dict=self._key(),
            )

        assert raised.value.status_code == 400
        assert f"(provider '{expected_provider}')" in str(raised.value.detail)
        assert "get_profile" in str(raised.value.detail)
        assert forwarded == {}

    @pytest.mark.asyncio
    async def test_ordinary_hosted_vllm_model_is_not_misidentified_as_drama3(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A hosted_vllm deployment that has nothing to do with voice
        management must resolve to hosted_vllm (which declares no voice
        actions at all), so a profile read scoped to it is refused without
        any provider confusion, rather than matching Drama 3's action set."""
        forwarded: dict[str, Any] = {}
        models: Final = [
            {"model_name": "somecorp/qwen3", "litellm_params": {"model": "hosted_vllm/somecorp/qwen3", "mode": "audio_speech"}},
        ]
        self._patch_router(monkeypatch, forwarded, models)

        with pytest.raises(HTTPException) as raised:
            await voice_routes.get_voice_profile(
                request=_mnemonic_request("/v1/voices/profiles/x", query_string=b"model=somecorp/qwen3"),
                fastapi_response=MagicMock(),
                profile_id="x",
                user_api_key_dict=self._key(),
            )

        assert raised.value.status_code == 400
        assert "(provider 'hosted_vllm')" in str(raised.value.detail)
        assert forwarded == {}

    @pytest.mark.asyncio
    async def test_scoped_by_deployment_id_rejects_unsupported_action(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        forwarded: dict[str, Any] = {}
        models: Final = [
            {
                "model_name": "drama3",
                "litellm_params": {"model": "drama3/drama-3", "mode": "audio_speech"},
                "model_info": {"id": "dep-uuid-1"},
            },
        ]
        self._patch_router(monkeypatch, forwarded, models)

        with pytest.raises(HTTPException) as raised:
            await voice_routes.get_voice_profile(
                request=_mnemonic_request("/v1/voices/profiles/x", query_string=b"model=dep-uuid-1"),
                fastapi_response=MagicMock(),
                profile_id="x",
                user_api_key_dict=self._key(),
            )

        assert raised.value.status_code == 400
        assert "(provider 'drama3')" in str(raised.value.detail)
        assert forwarded == {}

    @pytest.mark.asyncio
    async def test_scoped_by_model_group_alias_rejects_unsupported_action(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        forwarded: dict[str, Any] = {}
        models: Final = [
            {
                "model_name": "hamsa-tts-new",
                "litellm_params": {"model": "hamsa/hamsa-tts-new", "mode": "audio_speech"},
            },
        ]
        self._patch_router(monkeypatch, forwarded, models)

        def _alias_router(models: list[dict]) -> _FakeRouter:
            router: Final = _FakeRouter(models)
            router.model_group_alias = {"hamsa-alias": "hamsa-tts-new"}
            return router

        async def _route(**kwargs: Any) -> Any:
            forwarded["data"] = kwargs["data"]

            async def _done() -> dict:
                return {"should never be returned": True}

            return _done()

        async def _add_data(**kwargs: Any) -> Any:
            return kwargs["data"]

        monkeypatch.setattr(voice_routes, "route_request", _route)
        monkeypatch.setattr(voice_routes, "add_litellm_data_to_request", _add_data)
        monkeypatch.setattr(
            "litellm.proxy.proxy_server.llm_router",
            _alias_router(models),
            raising=False,
        )
        monkeypatch.setattr("litellm.proxy.proxy_server.user_model", None, raising=False)
        logging_obj = MagicMock()
        logging_obj.pre_call_hook = AsyncMock(side_effect=lambda **kw: kw["data"])
        logging_obj.update_request_status = AsyncMock()
        logging_obj.post_call_failure_hook = AsyncMock()
        logging_obj.post_call_response_headers_hook = AsyncMock(return_value={})
        monkeypatch.setattr("litellm.proxy.proxy_server.proxy_logging_obj", logging_obj)
        monkeypatch.setattr("litellm.proxy.proxy_server.general_settings", {}, raising=False)
        monkeypatch.setattr("litellm.proxy.proxy_server.version", "0.0.0-test", raising=False)
        monkeypatch.setattr("litellm.proxy.proxy_server.proxy_config", None, raising=False)

        with pytest.raises(HTTPException) as raised:
            await voice_routes.get_voice_profile(
                request=_mnemonic_request("/v1/voices/profiles/x", query_string=b"model=hamsa-alias"),
                fastapi_response=MagicMock(),
                profile_id="x",
                user_api_key_dict=self._key(),
            )

        # Hamsa supports register/load only, so a profile read scoped through
        # its alias must be refused here, never forwarded to Hamsa's clone
        # transformation (which treats any non-load action as register).
        assert raised.value.status_code == 400
        assert "(provider 'hamsa')" in str(raised.value.detail)
        assert forwarded == {}

    @pytest.mark.asyncio
    async def test_scoped_by_team_public_name_rejects_unsupported_action(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        forwarded: dict[str, Any] = {}
        models: Final = [
            {
                "model_name": "team-internal-hamsa",
                "litellm_params": {"model": "hamsa/hamsa-tts-new", "mode": "audio_speech"},
                "model_info": {
                    "id": "dep-uuid-2",
                    "team_id": "team-1",
                    "team_public_model_name": "team-hamsa",
                },
            },
        ]
        self._patch_router(monkeypatch, forwarded, models)

        with pytest.raises(HTTPException) as raised:
            await voice_routes.get_voice_profile(
                request=_mnemonic_request("/v1/voices/profiles/x", query_string=b"model=team-hamsa"),
                fastapi_response=MagicMock(),
                profile_id="x",
                user_api_key_dict=self._key(team_id="team-1"),
            )

        assert raised.value.status_code == 400
        assert "(provider 'hamsa')" in str(raised.value.detail)
        assert forwarded == {}

    @pytest.mark.asyncio
    async def test_team_public_name_without_team_context_does_not_match(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A team-public name reached without the team context must not expand
        to the team's deployment: the guard steps aside and the router's own
        unknown-model error answers, never a provider fallback."""
        forwarded: dict[str, Any] = {}
        models: Final = [
            {
                "model_name": "team-internal-hamsa",
                "litellm_params": {"model": "hamsa/hamsa-tts-new", "mode": "audio_speech"},
                "model_info": {
                    "id": "dep-uuid-2",
                    "team_id": "team-1",
                    "team_public_model_name": "team-hamsa",
                },
            },
        ]
        self._patch_router(monkeypatch, forwarded, models)

        await voice_routes.get_voice_profile(
            request=_mnemonic_request("/v1/voices/profiles/x", query_string=b"model=team-hamsa"),
            fastapi_response=MagicMock(),
            profile_id="x",
            user_api_key_dict=self._key(team_id=None),
        )

        # No candidates resolved, so the guard permits and routing answers with
        # the ordinary unknown-model behavior, exactly as before the guard.
        assert forwarded["data"]["model"] == "team-hamsa"

    @pytest.mark.asyncio
    async def test_unknown_model_keeps_the_ordinary_error_contract(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A name the router does not recognize at all is not this seam's to
        answer: the guard stays silent and the request proceeds to routing,
        which rejects it with the standard unknown-model error."""
        forwarded: dict[str, Any] = {}
        self._patch(monkeypatch, forwarded)

        await voice_routes.get_voice_profile(
            request=_mnemonic_request("/v1/voices/profiles/x", query_string=b"model=no-such-model-anywhere"),
            fastapi_response=MagicMock(),
            profile_id="x",
            user_api_key_dict=self._key(),
        )

        assert forwarded["data"]["model"] == "no-such-model-anywhere"

    @pytest.mark.asyncio
    async def test_supported_route_through_alias_still_forwards_exactly(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        forwarded: dict[str, Any] = {}
        models: Final = [
            {
                "model_name": "drama3",
                "litellm_params": {"model": "drama3/drama-3", "mode": "audio_speech"},
            },
        ]
        self._patch_router(monkeypatch, forwarded, models)
        router: Final = _FakeRouter(models)
        monkeypatch.setattr(
            "litellm.proxy.proxy_server.llm_router",
            router,
            raising=False,
        )
        monkeypatch.setattr(
            router, "model_group_alias", {"drama-alias": "drama3"}, raising=False
        )

        await voice_routes.delete_voice_profile(
            request=_mnemonic_request("/v1/voices/profiles/x", query_string=b"model=drama-alias"),
            fastapi_response=MagicMock(),
            profile_id="x",
            user_api_key_dict=self._key(),
        )

        assert forwarded["data"]["model"] == "drama-alias"
        assert forwarded["data"]["voice_data"]["action"] == "delete_profile"

    @pytest.mark.asyncio
    async def test_create_voice_rejects_unsupported_explicit_model(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The create_voice upload route shares the guard: register is the
        only action it drives, so a model whose provider lacks register must
        be refused before the multipart body reaches any transformation."""
        forwarded: dict[str, Any] = {}
        models: Final = [
            {"model_name": "fishaudio/drama-3", "litellm_params": {"model": "hosted_vllm/fishaudio/drama-3", "mode": "audio_speech"}},
        ]
        self._patch_router(monkeypatch, forwarded, models)

        with pytest.raises(HTTPException) as raised:
            await voice_routes.create_voice(
                request=_mnemonic_request("/v1/audio/voices", query_string=b"model=fishaudio/drama-3"),
                fastapi_response=MagicMock(),
                user_api_key_dict=self._key(),
            )

        assert raised.value.status_code == 400
        assert "'register'" in str(raised.value.detail)
        assert "(provider 'hosted_vllm')" in str(raised.value.detail)
        assert forwarded == {}


class TestVoiceResolutionHeaders:
    """Unscoped voice calls must surface that they fell back and which model
    actually served them, in headers, so callers do not have to read the
    response body shape to find out which pod answered."""

    def _patch_full(
        self, monkeypatch: pytest.MonkeyPatch, router: Any, body: dict[str, Any]
    ) -> None:
        """Wire a route that returns the given pod body."""

        async def _route(**kwargs: Any) -> Any:
            async def _done() -> dict:
                return body

            return _done()

        async def _add_data(**kwargs: Any) -> Any:
            return kwargs["data"]

        monkeypatch.setattr(voice_routes, "route_request", _route)
        monkeypatch.setattr(voice_routes, "add_litellm_data_to_request", _add_data)
        monkeypatch.setattr("litellm.proxy.proxy_server.llm_router", router, raising=False)
        monkeypatch.setattr("litellm.proxy.proxy_server.user_model", None, raising=False)

        logging_obj = MagicMock()
        logging_obj.pre_call_hook = AsyncMock(side_effect=lambda **kw: kw["data"])
        logging_obj.update_request_status = AsyncMock()
        logging_obj.post_call_failure_hook = AsyncMock()
        logging_obj.post_call_response_headers_hook = AsyncMock(return_value={})
        monkeypatch.setattr("litellm.proxy.proxy_server.proxy_logging_obj", logging_obj)
        monkeypatch.setattr("litellm.proxy.proxy_server.general_settings", {}, raising=False)
        monkeypatch.setattr("litellm.proxy.proxy_server.version", "0.0.0-test", raising=False)
        monkeypatch.setattr("litellm.proxy.proxy_server.proxy_config", None, raising=False)

    @pytest.mark.asyncio
    async def test_unscoped_list_voices_marks_fallback_and_names_model(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        models: Final = [
            {"model_name": "omnivoice", "litellm_params": {"model": "omnivoice/omnivoice", "mode": "audio_speech"}},
        ]
        self._patch_full(monkeypatch, _FakeRouter(models), {"voices": ["default"]})

        result = await voice_routes.list_voices(
            request=_mnemonic_request("/v1/voices"),
            fastapi_response=MagicMock(),
            user_api_key_dict=MagicMock(user_id=None, allowed_model_region="", models=None, team_models=None),
        )

        assert isinstance(result, JSONResponse)
        headers: Final = dict(result.headers)
        assert headers.get(voice_routes.VOICE_RESOLUTION_HEADER) == "fallback"
        assert headers.get(voice_routes.VOICE_RESOLVED_MODEL_HEADER) == "omnivoice"

    @pytest.mark.asyncio
    async def test_scoped_list_voices_marks_explicit(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        models: Final = [
            {"model_name": "drama3", "litellm_params": {"model": "drama3/drama-3", "mode": "audio_speech"}},
        ]
        self._patch_full(monkeypatch, _FakeRouter(models), {"voices": ["default"]})

        result = await voice_routes.list_voices(
            request=_mnemonic_request("/v1/voices", query_string=b"model=drama3"),
            fastapi_response=MagicMock(),
            user_api_key_dict=MagicMock(user_id=None, allowed_model_region="", models=None, team_models=None),
        )

        assert isinstance(result, JSONResponse)
        headers: Final = dict(result.headers)
        assert headers.get(voice_routes.VOICE_RESOLUTION_HEADER) == "explicit"
        assert headers.get(voice_routes.VOICE_RESOLVED_MODEL_HEADER) == "drama3"

    @pytest.mark.asyncio
    async def test_unscoped_delete_profile_marks_fallback(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        models: Final = [
            {"model_name": "omnivoice", "litellm_params": {"model": "omnivoice/omnivoice", "mode": "audio_speech"}},
        ]
        self._patch_full(
            monkeypatch, _FakeRouter(models), {"success": True, "message": "deleted"}
        )

        result = await voice_routes.delete_voice_profile(
            request=_mnemonic_request("/v1/voices/profiles/x"),
            fastapi_response=MagicMock(),
            profile_id="x",
            user_api_key_dict=MagicMock(user_id=None, allowed_model_region="", models=None, team_models=None),
        )

        assert isinstance(result, JSONResponse)
        headers: Final = dict(result.headers)
        assert headers.get(voice_routes.VOICE_RESOLUTION_HEADER) == "fallback"
        assert headers.get(voice_routes.VOICE_RESOLVED_MODEL_HEADER) == "omnivoice"

    @pytest.mark.asyncio
    async def test_no_resolvable_model_omits_both_headers(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # no router + no explicit model -> nothing to advertise
        self._patch_full(monkeypatch, None, {"voices": []})

        result = await voice_routes.list_voices(
            request=_mnemonic_request("/v1/voices"),
            fastapi_response=MagicMock(),
            user_api_key_dict=MagicMock(user_id=None, allowed_model_region="", models=None, team_models=None),
        )

        assert isinstance(result, JSONResponse)
        headers: Final = dict(result.headers)
        assert voice_routes.VOICE_RESOLUTION_HEADER not in headers
        assert voice_routes.VOICE_RESOLVED_MODEL_HEADER not in headers


class TestAudioModelsProviderScopeHeaders:
    """The same signal must reach callers of /v1/audio/models et al, which
    proxy raw pod responses, so the header rides on the Response object."""

    def _patch(self, monkeypatch: pytest.MonkeyPatch, models: list[dict]) -> None:
        monkeypatch.setattr(
            "litellm.proxy.proxy_server.llm_router",
            _FakeRouter(models),
            raising=False,
        )
        import httpx as _httpx

        class _Resp:
            def __init__(self) -> None:
                self.content = b"{}"
                self.status_code = 200
                self.headers: dict[str, str] = {"content-type": "application/json"}

        class _Client:
            def __init__(self, **kwargs: Any) -> None:
                pass

            async def __aenter__(self) -> Any:
                return self

            async def __aexit__(self, *_: Any) -> None:
                pass

            async def get(self, *args: Any, **kwargs: Any) -> Any:
                return _Resp()

        monkeypatch.setattr(_httpx, "AsyncClient", _Client)

    @pytest.mark.asyncio
    async def test_unscoped_audio_models_marks_fallback(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        models: Final = [
            {"model_name": "omnivoice", "litellm_params": {"model": "omnivoice/omnivoice", "mode": "audio_speech", "api_base": "http://omni:8080/v1"}},
        ]
        self._patch(monkeypatch, models)

        request: Final = Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/v1/audio/models",
                "headers": Headers({}).raw,
                "query_string": b"",
            }
        )
        result = await voice_routes.audio_models(
            request=request,
            fastapi_response=MagicMock(),
            user_api_key_dict=MagicMock(user_id=None),
        )

        headers: Final = dict(result.headers)
        assert headers.get(voice_routes.VOICE_RESOLUTION_HEADER) == "fallback"
        assert headers.get(voice_routes.VOICE_RESOLVED_MODEL_HEADER) == "omnivoice"

    @pytest.mark.asyncio
    async def test_scoped_audio_models_marks_explicit(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        models: Final = [
            {"model_name": "drama3", "litellm_params": {"model": "drama3/drama-3", "mode": "audio_speech", "api_base": "http://drama:8080/v1"}},
        ]
        self._patch(monkeypatch, models)

        request: Final = Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/v1/audio/models",
                "headers": Headers({}).raw,
                "query_string": b"provider=drama3",
            }
        )
        result = await voice_routes.audio_models(
            request=request,
            fastapi_response=MagicMock(),
            user_api_key_dict=MagicMock(user_id=None),
        )

        headers: Final = dict(result.headers)
        assert headers.get(voice_routes.VOICE_RESOLUTION_HEADER) == "explicit"
        assert headers.get(voice_routes.VOICE_RESOLVED_MODEL_HEADER) == "drama3"


class TestAudioModelsProviderScope:
    """?provider= on /v1/audio/models must scope the pod and must not leak the
    selection key back to the pod as a query parameter it cannot understand."""

    def _request(self, query: bytes = b"provider=drama3") -> Request:
        return Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/v1/audio/models",
                "headers": Headers({}).raw,
                "query_string": query,
            }
        )

    def _patch(
        self, monkeypatch: pytest.MonkeyPatch, models: list[dict], captured: dict[str, Any]
    ) -> None:
        monkeypatch.setattr(
            "litellm.proxy.proxy_server.llm_router",
            _FakeRouter(models),
            raising=False,
        )
        import httpx as _httpx

        class _Resp:
            def __init__(self, content: bytes = b"{}", code: int = 200) -> None:
                self.content = content
                self.status_code = code
                self.headers: dict[str, str] = {"content-type": "application/json"}

        class _Client:
            def __init__(self, **kwargs: Any) -> None:
                captured["init_kwargs"] = kwargs

            async def __aenter__(self) -> Any:
                return self

            async def __aexit__(self, *_: Any) -> None:
                pass

            async def get(self, *args: Any, **kwargs: Any) -> Any:
                captured["get_args"] = args
                captured["get_kwargs"] = kwargs
                return _Resp()

        monkeypatch.setattr(_httpx, "AsyncClient", _Client)

    @pytest.mark.asyncio
    async def test_provider_scopes_the_target_url(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        models: Final = [
            {"model_name": "omnivoice", "litellm_params": {"model": "omnivoice/omnivoice", "mode": "audio_speech", "api_base": "http://omni:8080/v1"}},
            {"model_name": "drama3", "litellm_params": {"model": "drama3/drama-3", "mode": "audio_speech", "api_base": "http://drama:8080/v1"}},
        ]
        captured: dict[str, Any] = {}
        self._patch(monkeypatch, models, captured)

        await voice_routes.audio_models(
            request=self._request(),
            fastapi_response=MagicMock(),
            user_api_key_dict=MagicMock(user_id=None),
        )

        # The request was scoped to drama3, so it must have hit drama3's base.
        assert captured["get_args"][0] == "http://drama:8080/v1/models"

    @pytest.mark.asyncio
    async def test_provider_is_not_forwarded_as_a_query_param(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        models: Final = [
            {"model_name": "drama3", "litellm_params": {"model": "drama3/drama-3", "mode": "audio_speech", "api_base": "http://drama:8080/v1"}},
        ]
        captured: dict[str, Any] = {}
        self._patch(monkeypatch, models, captured)

        await voice_routes.audio_models(
            request=self._request(),
            fastapi_response=MagicMock(),
            user_api_key_dict=MagicMock(user_id=None),
        )

        forwarded: Final = captured["get_kwargs"].get("params") or {}
        assert "provider" not in forwarded


def _patched_route(monkeypatch: pytest.MonkeyPatch, pod_response: dict) -> None:
    """Replace the network edges of a voice route; the router-injected metadata stays on the dict."""

    async def _route_request(**kwargs: Any) -> Any:
        async def _completed() -> dict:
            pod_response.setdefault("_hidden_params", _HIDDEN["_hidden_params"])
            return pod_response

        return _completed()

    async def _identity(**kwargs: Any) -> Any:
        return kwargs["data"]

    monkeypatch.setattr(voice_routes, "route_request", _route_request)
    monkeypatch.setattr(voice_routes, "add_litellm_data_to_request", _identity)

    logging_obj = MagicMock()
    logging_obj.pre_call_hook = AsyncMock(side_effect=lambda **kwargs: kwargs["data"])
    logging_obj.update_request_status = AsyncMock()
    logging_obj.post_call_failure_hook = AsyncMock()
    logging_obj.post_call_response_headers_hook = AsyncMock(return_value={})
    monkeypatch.setattr(proxy_server, "proxy_logging_obj", logging_obj)
    monkeypatch.setattr(proxy_server, "user_model", None, raising=False)
    monkeypatch.setattr(proxy_server, "llm_router", None, raising=False)
    monkeypatch.setattr(proxy_server, "general_settings", {}, raising=False)
    monkeypatch.setattr(proxy_server, "version", "0.0.0-test", raising=False)
    monkeypatch.setattr(proxy_server, "proxy_config", None, raising=False)


def _body_of(result: object) -> dict:
    import meteorjson

    assert isinstance(result, JSONResponse)
    return meteorjson.loads(bytes(result.body))


class TestHiddenParamsNeverReachVoiceClients:
    """The router attaches ``_hidden_params`` (model ids, call ids, routing
    headers) to every dict response via ``set_response_headers``. The voice
    routes return those dicts verbatim, so the metadata leaked to clients in
    list, upload and delete responses."""

    @pytest.mark.asyncio
    async def test_list_voices_strips_hidden_params(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patched_route(monkeypatch, {"voices": ["default"], "uploaded_voices": []})

        result = await voice_routes.list_voices(
            request=_mnemonic_request("/v1/voices"),
            fastapi_response=MagicMock(),
            user_api_key_dict=MagicMock(user_id=None, allowed_model_region=""),
        )

        body = _body_of(result)
        assert "_hidden_params" not in body
        assert body["voices"] == ["default"]

    @pytest.mark.asyncio
    async def test_voice_profile_actions_strip_hidden_params(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patched_route(monkeypatch, {"voices": []})

        result = await voice_routes.list_voice_profiles(
            request=_mnemonic_request("/v1/voices/profiles"),
            fastapi_response=MagicMock(),
            user_api_key_dict=MagicMock(user_id=None, allowed_model_region=""),
        )

        assert "_hidden_params" not in _body_of(result)

    @pytest.mark.asyncio
    async def test_delete_profile_strips_hidden_params(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patched_route(monkeypatch, {"success": True, "message": "Voice 'x' deleted successfully"})

        result = await voice_routes.delete_voice_profile(
            request=_mnemonic_request("/v1/voices/profiles/x"),
            fastapi_response=MagicMock(),
            profile_id="x",
            user_api_key_dict=MagicMock(user_id=None, allowed_model_region=""),
        )

        assert "_hidden_params" not in _body_of(result)

    @pytest.mark.asyncio
    async def test_create_voice_upload_strips_hidden_params(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patched_route(monkeypatch, {"name": "Narrator_01", "consent": "ok"})

        result = await voice_routes.create_voice(
            request=_mnemonic_request("/v1/audio/voices"),
            fastapi_response=MagicMock(),
            user_api_key_dict=MagicMock(user_id=None, allowed_model_region=""),
        )

        body = _body_of(result)
        assert "_hidden_params" not in body
        assert body["name"] == "Narrator_01"

    @pytest.mark.asyncio
    async def test_audio_script_dict_branch_strips_hidden_params(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patched_route(monkeypatch, {"script": []})
        payload: Final = b'{"model": "omnivoice", "script": []}'

        result = await voice_routes.audio_script(
            request=_mnemonic_request("/v1/audio/script", payload),
            fastapi_response=MagicMock(),
            user_api_key_dict=MagicMock(user_id=None, allowed_model_region=""),
        )

        assert isinstance(result, JSONResponse)
        assert "_hidden_params" not in _body_of(result)


_MIXED_GROUP_MODELS: Final = [
    {
        "model_name": "omni-hamsa-group",
        "litellm_params": {"model": "omnivoice/omnivoice", "api_base": "http://localhost:5999", "api_key": "t"},
        "model_info": {"id": "omni-uuid-1", "mode": "audio_speech"},
    },
    {
        "model_name": "omni-hamsa-group",
        "litellm_params": {"model": "hamsa/hamsa-tts-new", "api_base": "http://localhost:5998", "api_key": "t"},
        "model_info": {"id": "hamsa-uuid-2", "mode": "audio_speech"},
    },
    {
        "model_name": "fishaudio/drama-3",
        "litellm_params": {"model": "drama3/fishaudio/drama-3", "api_base": "http://localhost:5997", "api_key": "t"},
        "model_info": {"id": "drama-uuid-3", "mode": "audio_speech"},
    },
]

_TEAM_PUBLIC_MODELS: Final = [
    {
        "model_name": "internal-omni-name",
        "litellm_params": {"model": "omnivoice/omnivoice", "api_key": "t"},
        "model_info": {"id": "team-omni-1", "team_id": "team-1", "team_public_model_name": "team-voice"},
    },
    {
        "model_name": "internal-hamsa-name",
        "litellm_params": {"model": "hamsa/hamsa-tts-new", "api_key": "t"},
        "model_info": {"id": "team-hamsa-1", "team_id": "team-2", "team_public_model_name": "team-hamsa-voice"},
    },
]


def _admin_key() -> UserAPIKeyAuth:
    return UserAPIKeyAuth(user_role="proxy_admin")


def _team_key(team_id: str) -> UserAPIKeyAuth:
    return UserAPIKeyAuth(user_role="internal_user", team_id=team_id)


def _teamless_key() -> UserAPIKeyAuth:
    return UserAPIKeyAuth(user_role="internal_user")


def _admin_request_kwargs() -> dict[str, object]:
    """The request kwargs the guard builds for _admin_key(), for asserting the
    router's own behavior on the same context the guard passes."""
    request_kwargs: dict[str, object] = {"metadata": {}}
    LiteLLMProxyRequestSetup.add_user_api_key_auth_to_request_metadata(
        data=request_kwargs,
        user_api_key_dict=_admin_key(),
        _metadata_variable_name="metadata",
    )
    return request_kwargs


class TestRealRouterExplicitSelection:
    """The explicit-selection guard on a real Router, not a stand-in: the
    candidate set must come from the router's own expansion, so a deployment
    UUID resolves to exactly that deployment and a mixed-provider group never
    rejects a request the router is allowed to serve. The caller's typed
    UserAPIKeyAuth rides the same request-metadata helper the ordinary route
    path uses, so the teamless-admin across-teams arm resolves through the
    guard itself, not just around it."""

    @staticmethod
    def _router() -> Router:
        return Router(model_list=copy.deepcopy(_MIXED_GROUP_MODELS), routing_strategy="simple-shuffle")

    def test_supported_deployment_uuid_with_unsupported_sibling_is_not_rejected(self) -> None:
        """The review's reproduction: one OmniVoice and one Hamsa deployment
        share a model_name; the supported OmniVoice UUID must not 400 naming
        Hamsa, and real routing keeps selecting the requested deployment."""
        router: Final = self._router()

        _reject_unsupported_explicit_action(router, "omni-uuid-1", "get_profile", _teamless_key())

        picked: Final = router.get_available_deployment(model="omni-uuid-1")
        assert picked["model_info"]["id"] == "omni-uuid-1"

    def test_unsupported_deployment_uuid_rejects_without_register_fallback(self) -> None:
        router: Final = self._router()

        with pytest.raises(HTTPException) as raised:
            _reject_unsupported_explicit_action(router, "hamsa-uuid-2", "get_profile", _teamless_key())

        assert raised.value.status_code == 400
        assert "(provider 'hamsa')" in str(raised.value.detail)
        assert "'get_profile'" in str(raised.value.detail)
        assert "register" in str(raised.value.detail)

    async def test_mixed_group_supported_action_routes_and_unsupported_uuid_cannot_slip_through(
        self,
    ) -> None:
        """A group-scoped request the router may serve passes the guard, while
        the group's own unsupported UUID still 400s: sibling capability never
        converts an explicit selection into a register transformation."""
        router: Final = self._router()

        _reject_unsupported_explicit_action(router, "omni-hamsa-group", "get_profile", _teamless_key())

        with pytest.raises(HTTPException) as raised:
            _reject_unsupported_explicit_action(router, "hamsa-uuid-2", "get_profile", _teamless_key())
        assert raised.value.status_code == 400

    def test_model_group_alias_redirects_relative_to_exact_names_with_team_id(self) -> None:
        router: Final = Router(
            model_list=[
                {
                    "model_name": "target-group",
                    "litellm_params": {"model": "drama3/fishaudio/drama-3", "api_key": "t"},
                    "model_info": {"id": "alias-target-1"},
                },
            ],
            model_group_alias={"drama-alias": "target-group"},
            routing_strategy="simple-shuffle",
        )

        routable: Final = router.get_routable_deployments(
            "drama-alias", {"metadata": {"user_api_key_team_id": "team-1"}}
        )
        assert tuple(d["model_info"]["id"] for d in routable) == ("alias-target-1",)

        with pytest.raises(HTTPException) as raised:
            _reject_unsupported_explicit_action(router, "drama-alias", "get_profile", _team_key("team-1"))
        assert "(provider 'drama3')" in str(raised.value.detail)

        _reject_unsupported_explicit_action(router, "drama-alias", "register", _team_key("team-1"))

    def test_team_public_name_resolves_for_member_team(self) -> None:
        router: Final = Router(
            model_list=copy.deepcopy(_TEAM_PUBLIC_MODELS), routing_strategy="simple-shuffle"
        )

        routable: Final = router.get_routable_deployments(
            "team-voice", {"metadata": {"user_api_key_team_id": "team-1"}}
        )
        assert tuple(d["model_info"]["id"] for d in routable) == ("team-omni-1",)

        _reject_unsupported_explicit_action(router, "team-voice", "get_profile", _team_key("team-1"))

    def test_admin_public_name_unsupported_provider_rejects_with_400(self) -> None:
        """A teamless proxy admin expands the public name through the guard's
        own metadata (the auth object rides the helper), and when the
        admin-selected public model is an unsupported Hamsa deployment the
        guard must emit the 400, not step aside as unknown and not let a
        register transformation attempt anything."""
        router: Final = Router(
            model_list=copy.deepcopy(_TEAM_PUBLIC_MODELS), routing_strategy="simple-shuffle"
        )

        with pytest.raises(HTTPException) as raised:
            _reject_unsupported_explicit_action(router, "team-hamsa-voice", "get_profile", _admin_key())

        assert raised.value.status_code == 400
        assert "(provider 'hamsa')" in str(raised.value.detail)
        assert "'get_profile'" in str(raised.value.detail)
        assert "register" in str(raised.value.detail)

    def test_admin_public_name_supported_provider_stays_allowed(self) -> None:
        router: Final = Router(
            model_list=copy.deepcopy(_TEAM_PUBLIC_MODELS), routing_strategy="simple-shuffle"
        )

        assert (
            _reject_unsupported_explicit_action(router, "team-voice", "get_profile", _admin_key())
            is None
        )
        assert "team-voice" in router.get_routable_deployments(
            "team-voice", _admin_request_kwargs()
        )[0]["model_info"]["team_public_model_name"]

    def test_admin_public_name_from_multiple_teams_keeps_the_router_ambiguity_error(self) -> None:
        models: Final = [
            {
                "model_name": "internal-a",
                "litellm_params": {"model": "omnivoice/omnivoice", "api_key": "t"},
                "model_info": {"id": "team-a-1", "team_id": "team-a", "team_public_model_name": "team-voice"},
            },
            {
                "model_name": "internal-b",
                "litellm_params": {"model": "omnivoice/omnivoice", "api_key": "t"},
                "model_info": {"id": "team-b-1", "team_id": "team-b", "team_public_model_name": "team-voice"},
            },
        ]
        router: Final = Router(model_list=models, routing_strategy="simple-shuffle")

        # The router's own ambiguity error is the contract: the expansion
        # returns no candidates and the real routing call raises.
        assert router.get_routable_deployments("team-voice", _admin_request_kwargs()) == ()

        _reject_unsupported_explicit_action(router, "team-voice", "get_profile", _admin_key())

        with pytest.raises(litellm.BadRequestError):
            router._common_checks_available_deployment(model="team-voice", request_kwargs=_admin_request_kwargs())

    def test_unknown_model_keeps_the_ordinary_router_error(self) -> None:
        router: Final = self._router()

        _reject_unsupported_explicit_action(router, "no-such-model-anywhere", "get_profile", _teamless_key())

        with pytest.raises(litellm.BadRequestError):
            router.get_available_deployment(model="no-such-model-anywhere")

    def test_create_voice_shares_the_same_supported_decision(self) -> None:
        """The register seam reaches the same verdict as _route_voice_management
        for the same explicit selection: a UUID naming a register-capable
        deployment passes, and an action the deployment lacks still 400s."""
        router: Final = self._router()

        _reject_unsupported_explicit_action(router, "drama-uuid-3", "register", _teamless_key())
        _reject_unsupported_explicit_action(router, "omni-uuid-1", "register", _teamless_key())

        with pytest.raises(HTTPException):
            _reject_unsupported_explicit_action(router, "omni-uuid-1", "no_such_voice_action", _teamless_key())


class TestRealRouterVoiceExecution:
    """The downstream action check in endpoints/voice/main.py, driven through a
    real Router.acreate_voice call. The pre-route guard admits a mixed group
    whenever one candidate supports the action, so the guard alone cannot stop
    a call that routing lands on an incompatible sibling: the SDK boundary must
    reject it before any provider transformation or vendor HTTP. The Hamsa
    deployment carries weight 1.0 and the OmniVoice sibling none, so
    simple-shuffle deterministically selects Hamsa for every call."""

    @staticmethod
    def _mixed_group() -> Router:
        """One group with an OmniVoice candidate (supports get_profile) and a
        Hamsa candidate (only register/load), pinned by weight to Hamsa."""
        return Router(
            model_list=[
                {
                    "model_name": "omni-hamsa-group",
                    "litellm_params": {
                        "model": "omnivoice/omnivoice",
                        "api_key": "t",
                    },
                    "model_info": {"id": "mixed-omni-1"},
                },
                {
                    "model_name": "omni-hamsa-group",
                    "litellm_params": {
                        "model": "hamsa/hamsa-tts-new",
                        "api_key": "t",
                        "api_base": "https://hamsa.internal.example",
                        "weight": 1.0,
                    },
                    "model_info": {"id": "mixed-hamsa-1"},
                },
            ],
            routing_strategy="simple-shuffle",
        )

    @pytest.mark.asyncio
    async def test_incompatible_selection_fails_before_transformation_or_http(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        router: Final = self._mixed_group()

        # The pre-route guard admits this mixed group: one candidate supports
        # get_profile. Passing the guard is what makes the downstream check
        # the only thing standing between this call and the wrong provider.
        _reject_unsupported_explicit_action(router, "omni-hamsa-group", "get_profile", _teamless_key())

        transform_attempts: list[str] = []

        def fail_transform(**_kwargs: object) -> dict[str, Any]:
            transform_attempts.append("hamsa transform ran")
            return {}

        monkeypatch.setattr(
            "litellm.llms.hamsa.voice.transformation.HamsaVoiceConfig.transform_create_voice_request",
            fail_transform,
        )

        with pytest.raises(litellm.BadRequestError) as raised:
            await router.acreate_voice(
                model="omni-hamsa-group",
                voice_data={"action": "get_profile", "profile_id": "x"},
            )

        message: Final = str(raised.value)
        assert "(provider 'hamsa')" in message
        assert "'get_profile'" in message
        assert "Supported actions:" in message
        assert "register" in message
        assert transform_attempts == []

    @pytest.mark.asyncio
    async def test_supported_action_reaches_the_provider_transform(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """register is in Hamsa's SUPPORTED_VOICE_ACTIONS, so the same pinned
        Hamsa selection passes the SDK check and reaches the real Hamsa
        transform. The HTTP send seam is stubbed, so the request build is the
        real code: reaching vendor HTTP with the real Hamsa register body
        proves the check is selective, not a blanket rejection."""
        router: Final = self._mixed_group()
        http_attempts: list[dict[str, Any]] = []

        async def record_http(
            client: object, url: str, headers: dict, request_data: dict[str, Any], timeout: object
        ) -> httpx.Response:
            http_attempts.append(
                {"url": url, "headers": headers, "request_data": request_data}
            )
            return httpx.Response(
                200,
                json={"voice_id": "v", "status": "registered"},
            )

        monkeypatch.setattr(
            "litellm.llms.custom_httpx.llm_http_handler._send_voice_request_async",
            record_http,
        )

        response: Final = await router.acreate_voice(
            model="omni-hamsa-group",
            voice_data={
                "action": "register",
                "voice_id": "v",
                "audio_url": "https://example.com/a.wav",
                "prompt_text": "hello",
            },
        )

        assert response["voice_id"] == "v"
        assert len(http_attempts) == 1
        sent_body: Final = http_attempts[0]["request_data"]["dict_body"]
        assert sent_body["audio_url"] == "https://example.com/a.wav"
        assert sent_body["prompt_text"] == "hello"
        assert sent_body["speaker"] == "v"

    @pytest.mark.asyncio
    async def test_no_provider_config_error_is_preserved(self) -> None:
        """A provider with no voice config at all keeps the existing
        no-config error, not the new action wording."""
        router: Final = Router(
            model_list=[
                {
                    "model_name": "plain-group",
                    "litellm_params": {"model": "hosted_vllm/fishaudio/drama-3", "api_key": "t"},
                    "model_info": {"id": "hosted-1"},
                },
            ],
            routing_strategy="simple-shuffle",
        )

        with pytest.raises(litellm.BadRequestError) as raised:
            await router.acreate_voice(
                model="plain-group",
                voice_data={"action": "register", "voice_id": "v"},
            )

        assert "Voice management is not supported for provider=hosted_vllm" in str(raised.value)


class TestSdkBoundaryActionCheck:
    """The create_voice seam in endpoints/voice/main.py must reject an action
    the selected deployment's provider cannot serve before voice_handler runs.
    These tests drive the real create_voice with a stub config, so a pass
    proves the ordering, not just the guard's verdict."""

    @staticmethod
    def _stub_config(supported: tuple[str, ...]) -> MagicMock:
        config: Final = MagicMock()
        config.SUPPORTED_VOICE_ACTIONS = supported
        return config

    def test_unsupported_action_never_reaches_voice_handler(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stub_config: Final = self._stub_config(supported=("register", "load"))
        monkeypatch.setattr(
            "litellm.endpoints.voice.main.get_provider_voice_config",
            lambda provider: stub_config if provider == litellm.LlmProviders.HAMSA else None,
        )
        handler_calls: Final = []
        monkeypatch.setattr(
            "litellm.endpoints.voice.main.BaseLLMHTTPHandler.voice_handler",
            lambda self, **kwargs: handler_calls.append(kwargs) or {},
        )

        with pytest.raises(litellm.BadRequestError) as raised:
            litellm.create_voice(
                model="hamsa/hamsa-tts-new",
                voice_data={"action": "get_profile", "profile_id": "x"},
            )

        assert "(provider 'hamsa')" in str(raised.value)
        assert "does not support the 'get_profile' voice action" in str(raised.value)
        assert "Supported actions: load, register." in str(raised.value)
        assert handler_calls == []

    def test_supported_action_passes_the_check_to_voice_handler(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stub_config: Final = self._stub_config(supported=("register", "load"))
        monkeypatch.setattr(
            "litellm.endpoints.voice.main.get_provider_voice_config",
            lambda provider: stub_config if provider == litellm.LlmProviders.HAMSA else None,
        )
        handler_calls: Final = []
        monkeypatch.setattr(
            "litellm.endpoints.voice.main.BaseLLMHTTPHandler.voice_handler",
            lambda self, **kwargs: handler_calls.append(kwargs) or {},
        )

        response: Final = litellm.create_voice(
            model="hamsa/hamsa-tts-new",
            voice_data={"action": "register", "voice_id": "v", "name": "n"},
        )

        assert response == {}
        assert len(handler_calls) == 1
        assert handler_calls[0]["voice_provider_config"] is stub_config
        assert handler_calls[0]["voice_data"]["action"] == "register"
