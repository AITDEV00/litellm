"""Shared serializer/hydrator for transcription responses.

One converter for every final JSON key, used by both the cold provider path
(the config's ``transform_audio_transcription_response`` writing provider
payload fields onto the response object) and the cache read path
(``convert_to_model_response_object`` with ``response_type='audio_transcription'``).

Why this exists: the previous cache-side converter rebuilt only a fixed allowlist
(``text``, ``language``, ``task``, ``duration``, ``words``, ``segments``) plus a
recognized ``usage``. A native provider payload carrying e.g.
``schema_version``, ``diarization_timestamps`` or ``transcript_origin`` survived
the first (cold) HTTP response but was silently narrowed on the second (cached)
response, so two identical requests returned different public JSON.

The round-trip contract:

- every JSON-compatible public value set on a ``TranscriptionResponse`` is
  preserved, including unrecognized native extension fields
- recognized transcription usage objects (``type: duration|tokens``) are
  validated through the existing pydantic models so cost calculation stays typed
- an unrecognized usage shape stays as public metadata rather than rejecting the
  whole cached response; it is explicitly not coerced into a cost object
- internal keys (``_hidden_params``, provider URLs, cache artifacts) never leak
  into the public JSON object
"""

import json
from collections.abc import Mapping
from typing import Final, TypeAlias

from pydantic import ConfigDict, TypeAdapter

from litellm.types.llms.audio_transcription import NativeAudioDocumentResponse
from litellm.types.llms.base import LiteLLMBaseModel
from litellm.types.utils import (
    TranscriptionResponse,
    TranscriptionUsageDurationObject,
    TranscriptionUsageTokensObject,
)

_USAGE_FIELD: Final = "usage"
_AUDIO_DURATION_INTERNAL_KEY: Final = "_audio_transcription_duration"
_AUDIO_DURATION_HIDDEN_KEY: Final = "audio_transcription_duration"
_CACHED_AUDIO_DOCUMENT_KEY: Final = "_cached_audio_document"

_RecognizedUsage: TypeAlias = TranscriptionUsageDurationObject | TranscriptionUsageTokensObject


def _recognized_transcription_usage(value: object) -> _RecognizedUsage | None:
    """Validate a usage mapping through the typed models, or None if unrecognized.

    An unrecognized shape is preserved passthrough by the caller; returning
    None here never rejects the surrounding response.
    """
    if not isinstance(value, Mapping):
        return None
    usage_type: Final = value.get("type")
    try:
        if usage_type == "duration":
            return TranscriptionUsageDurationObject(**dict(value))
        if usage_type == "tokens":
            return TranscriptionUsageTokensObject(**dict(value))
    except Exception:
        return None
    return None


def _json_compatible(value: object) -> bool:
    """Whether the value can survive a cache JSON round-trip unchanged.

    Unknown provider fields ride the response only if they can be serialized
    and restored losslessly; a non-JSON value (e.g. a live file object) is
    dropped rather than crashing the cache write or the public dump.
    """
    try:
        json.dumps(value)
    except (TypeError, ValueError):
        return False
    return True


def transcription_public_payload(response: TranscriptionResponse) -> dict[str, object]:
    """Serialize the public (client-visible) view of a transcription response.

    Includes every dynamic public attribute set by the provider transform, not
    just the declared model fields, so a cold HTTP response and its cached
    copy produce the same public JSON. Internal underscore-prefixed attributes
    are excluded: ``_hidden_params`` and friends are server-side metadata.
    """
    payload: Final[dict[str, object]] = {}
    for key, value in response.model_dump().items():
        if key.startswith("_"):
            continue
        payload[key] = value
    return payload


def hydrate_transcription_response(
    response_object: Mapping[str, object],
    model_response: TranscriptionResponse | None = None,
    hidden_params: Mapping[str, object] | None = None,
    response_headers: Mapping[str, str] | None = None,
) -> TranscriptionResponse:
    """Hydrate a ``TranscriptionResponse`` from a provider/cache payload mapping.

    This is the single shared converter for final JSON keys: the same one that
    reads a cached dict rehydrates the fields a provider response carries, so
    the two paths can never drift apart again.

    ``response_object`` keys:

    - ``text`` and any dynamic public field are copied onto the response
    - ``usage`` is validated through the typed duration/tokens models when it
      matches one; an unrecognized shape is kept as public passthrough metadata
    - ``_audio_transcription_duration`` (an internal-only key) is routed to
      hidden params, never to the public body
    """
    response: Final[TranscriptionResponse] = model_response if model_response is not None else TranscriptionResponse()

    response.text = str(response_object.get("text") or "")

    cache_hit: Final = isinstance(hidden_params, Mapping) and hidden_params.get("cache_hit") is True
    cache_hit_only_keys: Final = frozenset({"request_id", "truncated"})
    for key, value in response_object.items():
        if key in {"text", _USAGE_FIELD, _AUDIO_DURATION_INTERNAL_KEY} or key.startswith("_"):
            continue
        if key in cache_hit_only_keys and not cache_hit:
            continue
        if value is None or not _json_compatible(value):
            continue
        setattr(response, key, value)

    usage_value: Final = response_object.get(_USAGE_FIELD)
    recognized_usage: Final = _recognized_transcription_usage(usage_value)
    if recognized_usage is not None:
        response.usage = recognized_usage
    elif usage_value is not None and _json_compatible(usage_value):
        setattr(response, _USAGE_FIELD, dict(usage_value) if isinstance(usage_value, Mapping) else usage_value)

    if hidden_params is not None:
        response.hidden_params = dict(hidden_params)

    internal_duration: Final = response_object.get(_AUDIO_DURATION_INTERNAL_KEY)
    if internal_duration is not None:
        response.hidden_params[_AUDIO_DURATION_HIDDEN_KEY] = internal_duration

    if response_headers is not None:
        response._response_headers = dict(response_headers)

    return response


class _CachedAudioDocument(LiteLLMBaseModel):
    model_config = ConfigDict(frozen=True)

    body: str
    media_type: str
    charset: str | None


_CACHED_AUDIO_DOCUMENT: Final = TypeAdapter(_CachedAudioDocument)


def serialize_audio_document_response(
    document: NativeAudioDocumentResponse,
) -> dict[str, object]:
    """Serialize a document response for the response cache.

    The public contract (decoded document text + declared media type/charset)
    is preserved; the billed duration rides the same internal key the JSON path uses so a cached
    document still costs like the fresh request that stored it. Private
    transport metadata (provider headers, hidden params) is not cached: it is
    recreated from the current request on the read path.
    """
    cached: Final[dict[str, object]] = {
        _CACHED_AUDIO_DOCUMENT_KEY: {
            "body": document.body,
            "media_type": document.media_type,
            "charset": document.charset,
        }
    }
    duration: Final[object] = document.hidden_params.get(_AUDIO_DURATION_HIDDEN_KEY)
    if duration is not None:
        cached[_AUDIO_DURATION_INTERNAL_KEY] = duration
    return cached


def is_cached_audio_document(cached_result: object) -> bool:
    """Whether a cached payload is a serialized audio document response."""
    return isinstance(cached_result, Mapping) and _CACHED_AUDIO_DOCUMENT_KEY in cached_result


def rehydrate_audio_document_response(
    cached_result: Mapping[str, object],
) -> NativeAudioDocumentResponse:
    """Rebuild a document response from its cached payload.

    Internal fields (cache_hit, duration) are stamped from the current
    request context by the caller, never trusted from the cached prior one.
    """
    record: Final = _CACHED_AUDIO_DOCUMENT.validate_python(cached_result[_CACHED_AUDIO_DOCUMENT_KEY])
    hidden_params: Final[dict[str, object]] = {}
    duration: Final[object] = cached_result.get(_AUDIO_DURATION_INTERNAL_KEY)
    if duration is not None:
        hidden_params[_AUDIO_DURATION_HIDDEN_KEY] = duration
    return NativeAudioDocumentResponse(
        body=record.body,
        media_type=record.media_type,
        charset=record.charset,
        _hidden_params=hidden_params,
    )
