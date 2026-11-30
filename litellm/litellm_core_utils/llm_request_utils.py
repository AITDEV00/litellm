from collections.abc import Mapping
from typing import Final, cast

import litellm
from litellm.constants import DEFAULT_MAX_RECURSE_DEPTH


def _form_field_value(value: object) -> str:
    if value is True:
        return "true"
    if value is False:
        return "false"
    return str(value)


def _flatten_form_field(key: str, value: object) -> tuple[tuple[str, str], ...]:
    pending_fields: Final[  # mutable-ok: depth-capped stack walks nested JSON into multipart names
        list[tuple[str, object, int]]
    ] = [(key, value, 0)]
    flat_fields: Final[list[tuple[str, str]]] = []  # mutable-ok: local accumulator
    while pending_fields:
        current_key, current_value, depth = pending_fields.pop()
        if depth > DEFAULT_MAX_RECURSE_DEPTH:
            raise ValueError("form field nesting exceeds max depth")
        if isinstance(current_value, Mapping):
            pending_fields.extend(
                (f"{current_key}[{subkey}]", subvalue, depth + 1)
                for subkey, subvalue in reversed(tuple(current_value.items()))
            )
            continue
        if isinstance(current_value, (list, tuple)):
            pending_fields.extend((f"{current_key}[]", entry, depth + 1) for entry in reversed(tuple(current_value)))
            continue
        if current_value is None:
            continue
        serialized = _form_field_value(current_value)
        if serialized:
            flat_fields.append((current_key, serialized))
    return tuple(flat_fields)


def _is_form_scalar(value: object) -> bool:
    return value is not None and not isinstance(value, (Mapping, list, tuple))


def _flatten_form_data_field(key: str, value: object) -> tuple[tuple[str, str | tuple[str, ...]], ...]:
    pending_fields: Final[  # mutable-ok: depth-capped stack walks nested JSON into multipart names
        list[tuple[str, object, int]]
    ] = [(key, value, 0)]
    flat_fields: Final[list[tuple[str, str | tuple[str, ...]]]] = []  # mutable-ok: local accumulator
    while pending_fields:
        current_key, current_value, depth = pending_fields.pop()
        if depth > DEFAULT_MAX_RECURSE_DEPTH:
            raise ValueError("form field nesting exceeds max depth")
        if isinstance(current_value, Mapping):
            pending_fields.extend(
                (f"{current_key}[{subkey}]", subvalue, depth + 1)
                for subkey, subvalue in reversed(tuple(current_value.items()))
            )
            continue
        if isinstance(current_value, (list, tuple)):
            if all(_is_form_scalar(entry) for entry in current_value):
                serialized_fields = tuple(field for entry in current_value if (field := _form_field_value(entry)))
                if serialized_fields:
                    flat_fields.append((current_key, serialized_fields))
                continue
            pending_fields.extend((f"{current_key}[]", entry, depth + 1) for entry in reversed(tuple(current_value)))
            continue
        if current_value is None:
            continue
        serialized = _form_field_value(current_value)
        if serialized:
            flat_fields.append((current_key, serialized))
    return tuple(flat_fields)


def flatten_form_field_values(*sources: Mapping[str, object] | None) -> tuple[tuple[str, str | tuple[str, ...]], ...]:
    """
    Flatten JSON-shaped bodies into ``(name, value)`` form fields for a ``dict``-backed
    multipart body, applying ``sources`` in order so a later source wins on a key collision
    under ``dict.update``. Nested objects become ``key[subkey]`` fields the way the OpenAI SDK
    serializes them, so provider params reach a multipart request without handing the httpx
    encoder a nested value it rejects with ``Invalid type for value``. A scalar list becomes a
    single field carrying a tuple value, which httpx emits as one repeated part per element, so
    every element survives instead of collapsing to the last under ``dict.update``.
    """
    return tuple(
        pair
        for source in sources
        if source is not None
        for top_key, top_value in source.items()
        for pair in _flatten_form_data_field(top_key, top_value)
    )


def serialize_multipart_form_fields(data: Mapping[str, object]) -> tuple[tuple[str, tuple[None, str]], ...]:
    """
    Encode a JSON-shaped body as OpenAI-SDK-style multipart file-tuples so a file-less
    request is still sent as multipart/form-data, working around httpx downgrading a
    file-less ``data=`` payload to application/x-www-form-urlencoded.
    """
    return tuple(
        (key, (None, serialized))
        for top_key, top_value in data.items()
        for key, serialized in _flatten_form_field(top_key, top_value)
    )


_NATIVE_MPART_SCALAR: Final = (str, int, float, bool)


def native_multipart_fields(
    *sources: Mapping[str, object] | None,
    extra_body: Mapping[str, object] | None = None,
) -> tuple[tuple[str, str | int | float | bool], ...]:
    """Build ordered multipart form fields for a native audio request.

    One conversion contract for every native multipart consumer (transcription
    and translation, hosted-vLLM style servers and NVIDIA NIM): input order is
    preserved, scalar literals pass through as their native type so httpx
    spells booleans correctly, and a list/tuple value repeats the field once
    per element (``timestamp_granularities=["word","segment"]`` becomes two
    ``timestamp_granularities`` parts, not one bracketed blob).

    ``extra_body`` keys are unpacked top-level: a native multipart server owns
    its own form schema, so nesting extensions under a literal ``extra_body``
    form key would change host semantics.

    Two safety filters run at this boundary. LiteLLM-owned dispatch kwargs
    (``is_litellm_owned_kwarg``: router/deployment control flags like
    ``keepalive_seconds``, credentials, logging plumbing) never become form
    fields, and the ``model`` routing key is accepted only from the explicit
    first position where the caller supplies the deployment-resolved value —
    never from ``extra_body``, where it would be unsafe user injection.

    Non-scalar values other than lists of scalars are dropped rather than
    JSON-stringified: a dict or nested upload inside a form field is not a
    shape the native servers define, and silently encoding it would produce a
    request the provider cannot parse but LiteLLM would still have "sent".
    """
    from litellm.types.utils import is_litellm_owned_kwarg

    fields: Final[list[tuple[str, str | int | float | bool]]] = []  # mutable-ok: ordered accumulator
    seen: Final[set[str]] = set()  # mutable-ok: first-wins bookkeeping across sources

    def _emit(key: str, value: object) -> None:
        if key.startswith("_") or is_litellm_owned_kwarg(key):
            return
        if isinstance(value, (list, tuple)):
            for entry in value:
                if isinstance(entry, _NATIVE_MPART_SCALAR):
                    fields.append((key, entry))
            return
        if isinstance(value, _NATIVE_MPART_SCALAR):
            fields.append((key, value))

    for source in sources:
        if source is None:
            continue
        for key, value in source.items():
            if key in seen:
                continue
            seen.add(key)
            _emit(key, value)
    if extra_body is not None:
        for key, value in extra_body.items():
            if key in seen or key == "model":
                continue
            seen.add(key)
            _emit(key, value)
    return tuple(fields)


def native_audio_cache_identity(
    *,
    model: str,
    operation: str,
    custom_llm_provider: str | None,
    api_base: str | None,
    params: Mapping[str, object],
) -> dict[str, object] | None:
    from litellm.litellm_core_utils.get_llm_provider_logic import get_llm_provider
    from litellm.types.utils import LlmProviders
    from litellm.utils import ProviderConfigManager

    _, provider, _, _ = get_llm_provider(
        model=model,
        custom_llm_provider=custom_llm_provider,
        api_base=api_base,
    )
    if operation in ("transcription", "atranscription"):
        config = ProviderConfigManager.get_provider_audio_transcription_config(
            model=model,
            provider=LlmProviders(provider),
        )
    elif operation in ("translation", "atranslation"):
        config = ProviderConfigManager.get_provider_audio_translation_config(
            model=model,
            provider=LlmProviders(provider),
        )
    else:
        return None
    if config is None or not getattr(config, "uses_native_multipart_transport", False):
        return None
    extra_body: Final = params.get("extra_body")
    fields: Final = native_multipart_fields(
        params,
        extra_body=extra_body if isinstance(extra_body, Mapping) else None,
    )
    return {"provider": provider, "fields": fields}


def prepare_native_audio_cache_identity(
    *,
    operation: str,
    model: str | None,
    params: dict,
) -> None:
    provider_hint: Final = params.get("custom_llm_provider")
    base_hint: Final = params.get("api_base") or params.get("base_url")
    # Only genuinely malformed hints (a non-string custom_llm_provider, or a
    # non-string api_base/base_url) must not reach get_llm_provider: it would
    # TypeError before the caller's own 400. An ABSENT hint is the normal
    # router shape (deployment litellm_params carry api_base but not
    # custom_llm_provider), and get_llm_provider then resolves the provider
    # from the "provider/model" string, so skipping it here would silently
    # drop the cache identity on every proxied native audio call and let
    # requests differing only in an extension field (target_language) share
    # one response-cache entry.
    if (provider_hint is not None and not isinstance(provider_hint, str)) or (
        base_hint is not None and not isinstance(base_hint, str)
    ):
        return
    identity: Final = native_audio_cache_identity(
        model=model or "",
        operation=operation,
        custom_llm_provider=provider_hint,
        api_base=base_hint,
        params=params,
    )
    if identity is not None:
        params["_native_multipart_cache_identity"] = identity


def ensure_extra_body_is_safe(extra_body: dict[str, object] | None) -> dict[str, object] | None:
    """
    Ensure that the extra_body sent in the request is safe,  otherwise users will see this error

    "Object of type TextPromptClient is not JSON serializable


    Relevant Issue: https://github.com/BerriAI/litellm/issues/4140
    """
    if extra_body is None:
        return None
    if not isinstance(extra_body, dict):
        return extra_body
    if "metadata" in extra_body and isinstance(extra_body["metadata"], dict):
        if "prompt" in cast(dict[str, object], extra_body["metadata"]):
            prompt: Final = cast(  # cast-ok: request metadata is caller-provided
                dict[str, object], extra_body["metadata"]
            ).get("prompt")
            # users can send Langfuse TextPromptClient objects, so we need to convert them to dicts
            # Langfuse TextPromptClients have .__dict__ attribute
            if prompt is not None and hasattr(prompt, "__dict__"):
                cast(dict[str, object], extra_body["metadata"])["prompt"] = (
                    cast(  # cast-ok: prompt is an external SDK object
                        object, getattr(prompt, "__dict__")
                    )
                )

    return extra_body


_ensure_extra_body_is_safe = ensure_extra_body_is_safe


def pick_cheapest_chat_models_from_llm_provider(custom_llm_provider: str, n=1):
    """
    Pick the n cheapest chat models from the LLM provider.

    Args:
        custom_llm_provider (str): The name of the LLM provider.
        n (int): The number of cheapest models to return.

    Returns:
        list[str]: A list of the n cheapest chat models.
    """
    if custom_llm_provider not in litellm.models_by_provider:
        return []

    known_models: Final = litellm.models_by_provider.get(custom_llm_provider, [])
    model_costs: Final = []

    for model in known_models:
        try:
            model_info = litellm.get_model_info(model=model, custom_llm_provider=custom_llm_provider)
        except Exception:
            continue
        if model_info.get("mode") != "chat":
            continue
        _cost = (model_info.get("input_cost_per_token") or 0.0) + (model_info.get("output_cost_per_token") or 0.0)
        model_costs.append((model, _cost))

    # Sort by cost (ascending)
    model_costs.sort(key=lambda x: x[1])

    # Return the top n cheapest models
    return [model for model, _ in model_costs[:n]]


def get_proxy_server_request_headers(litellm_params: dict | None) -> dict:
    """
    Get the `proxy_server_request` headers from the litellm_params.\

    Use this if you want to access the request headers made to LiteLLM proxy server.
    """
    if litellm_params is None:
        return {}

    proxy_request_headers: Final = (litellm_params.get("proxy_server_request") or {}).get("headers") or {}

    return proxy_request_headers
