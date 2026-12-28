import base64
import builtins
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import TYPE_CHECKING, Final, Optional, TypeAlias, TypedDict, cast

from pydantic import BaseModel
from typing_extensions import ReadOnly, Required

import litellm
from litellm._logging import verbose_logger
from litellm.litellm_core_utils.core_helpers import as_str_mapping
from litellm.litellm_core_utils.hidden_params import HIDDEN_PARAMS_ATTR, set_hidden_params
from litellm.litellm_core_utils.llm_cost_calc.guardrail_cost import BEDROCK_TRACE_FIELDS, object_mapping
from litellm.litellm_core_utils.prompt_templates.common_utils import (
    get_content_from_model_response,  # pyright: ignore[reportUnknownVariableType]  # response param accepts an untyped dict
)
from litellm.types.llms.openai import (
    ChatCompletionAssistantContentValue,
    ChatCompletionAudioDelta,
)
from litellm.types.llms.vertex_ai import VERTEX_AI_PROVIDER_METADATA_FIELDS
from litellm.types.utils import (
    CacheCreationTokenDetails,
    ChatCompletionAudioResponse,
    ChatCompletionCustomToolCallPayload,
    ChatCompletionDeltaCustomToolCall,
    ChatCompletionDeltaToolCall,
    ChatCompletionMessageCustomToolCall,
    ChatCompletionMessageToolCall,
    ChatCompletionRedactedThinkingBlock,
    ChatCompletionThinkingBlock,
    Choices,
    CompletionTokensDetails,
    CompletionTokensDetailsWrapper,
    Delta,
    Function,
    FunctionCall,
    LlmProviders,
    ModelResponse,
    ModelResponseStream,
    PromptTokensDetailsWrapper,
    ServerToolUse,
    StreamingChoices,
    TextCompletionResponse,
    UnreportedUsage,
    Usage,
)
from litellm.utils import print_verbose, token_counter

if TYPE_CHECKING:
    from openai.types.completion_usage import CompletionUsage

    from litellm.litellm_core_utils.litellm_logging import Logging
    from litellm.types.litellm_core_utils.streaming_chunk_builder_utils import (
        UsagePerChunk,
    )


class _ThinkingBlockFragment(TypedDict, total=False):
    type: str | None
    data: str | None
    thinking: str | None
    signature: str | None


class _ThinkingDelta(TypedDict, total=False):
    thinking_blocks: Sequence[_ThinkingBlockFragment]


class _ThinkingChoice(TypedDict, total=False):
    delta: _ThinkingDelta


class _ThinkingChunk(TypedDict):
    choices: Sequence[_ThinkingChoice]


class _ContentChoice(TypedDict, total=False):
    delta: Mapping[str, str | None]


class _ContentChunk(TypedDict):
    choices: Sequence[_ContentChoice]


class _FunctionCallDelta(TypedDict):
    function_call: ReadOnly[FunctionCall]


class _FunctionCallChoice(TypedDict):
    delta: ReadOnly[_FunctionCallDelta]


class _FunctionCallChunk(TypedDict):
    choices: ReadOnly[Sequence[_FunctionCallChoice]]


class _AudioDelta(TypedDict, total=False):
    audio: ChatCompletionAudioDelta | None


class _AudioChoice(TypedDict, total=False):
    delta: _AudioDelta


class _AudioChunk(TypedDict):
    choices: Sequence[_AudioChoice]


_ChunkHiddenParams: TypeAlias = dict[str, object]


class _BaseChunk(TypedDict, total=False):
    id: ReadOnly[str]
    object: ReadOnly[str]
    created: ReadOnly[int]
    model: ReadOnly[str]
    system_fingerprint: ReadOnly[str | None]
    provider_specific_fields: ReadOnly[Mapping[str, builtins.object] | None]
    service_tier: ReadOnly[str | None]
    choices: ReadOnly[Required[Sequence[StreamingChoices]]]
    _hidden_params: ReadOnly[_ChunkHiddenParams]


class _ToolCallFunctionFragment(TypedDict, total=False):
    name: ReadOnly[str]
    arguments: ReadOnly[str]
    provider_specific_fields: ReadOnly[dict[str, object]]


class _ToolCallCustomFragment(TypedDict, total=False):
    name: ReadOnly[str]
    input: ReadOnly[str]


class _ToolCallFragment(TypedDict, total=False):
    index: ReadOnly[int]
    id: ReadOnly[str | None]
    type: ReadOnly[str | None]
    function: ReadOnly[_ToolCallFunctionFragment | Function | None]
    custom: ReadOnly[_ToolCallCustomFragment | None]
    provider_specific_fields: ReadOnly[dict[str, object] | None]


class _ToolCallDelta(TypedDict, total=False):
    tool_calls: ReadOnly[Sequence[_ToolCallFragment | ChatCompletionDeltaToolCall | ChatCompletionDeltaCustomToolCall]]


class _ToolCallChoice(TypedDict, total=False):
    index: ReadOnly[int]
    delta: ReadOnly[_ToolCallDelta]


_ToolCallKey: TypeAlias = tuple[int, int]


@dataclass(frozen=True, slots=True)
class _ToolCallAccumulator:
    id: str | None = None
    name: str | None = None
    type: str | None = None
    custom_name: str | None = None
    provider_specific_fields: Mapping[str, object] | None = None


class _ToolCallChunk(TypedDict):
    choices: ReadOnly[Sequence[_ToolCallChoice]]


class _UsageBearingChunk(TypedDict, total=False):
    usage: Usage | None
    _hidden_params: Mapping[str, str]
    choices: ReadOnly[Sequence[StreamingChoices | Mapping[str, object]]]


class _UsageSummary(TypedDict):
    prompt_tokens: int | None
    completion_tokens: int | None
    cache_creation_input_tokens: int | None
    cache_read_input_tokens: int | None
    completion_tokens_details: CompletionTokensDetails | None
    prompt_tokens_details: PromptTokensDetailsWrapper | None
    cost: float | None


def _reports_prompt_side_usage(usage_summary: "_UsageSummary") -> bool:
    return (
        (usage_summary["prompt_tokens"] or 0) > 0
        or (usage_summary["cache_creation_input_tokens"] or 0) > 0
        or (usage_summary["cache_read_input_tokens"] or 0) > 0
    )


def capture_cache_creation_token_details(
    prompt_tokens_details: PromptTokensDetailsWrapper | None,
    current: CacheCreationTokenDetails | None,
) -> CacheCreationTokenDetails | None:
    incoming: Final = cast(
        CacheCreationTokenDetails | None,
        getattr(prompt_tokens_details, "cache_creation_token_details", None),
    )
    if incoming is not None:
        return incoming
    return current


def attach_cache_creation_token_details(
    prompt_tokens_details: PromptTokensDetailsWrapper | None,
    cache_creation_token_details: CacheCreationTokenDetails | None,
) -> PromptTokensDetailsWrapper | None:
    if prompt_tokens_details is None or cache_creation_token_details is None:
        return prompt_tokens_details
    existing: Final = cast(
        CacheCreationTokenDetails | None,
        getattr(prompt_tokens_details, "cache_creation_token_details", None),
    )
    if existing is not None:
        return prompt_tokens_details
    return prompt_tokens_details.model_copy(update={"cache_creation_token_details": cache_creation_token_details})


def apply_grounding_request_counts(
    prompt_tokens_details: PromptTokensDetailsWrapper | None,
    web_search_requests: int | None,
    google_maps_grounding_requests: int | None,
) -> PromptTokensDetailsWrapper | None:
    updates: Final = MappingProxyType(
        {
            field: value
            for field, value in (
                ("web_search_requests", web_search_requests),
                ("google_maps_grounding_requests", google_maps_grounding_requests),
            )
            if value is not None
        }
    )
    if not updates:
        return prompt_tokens_details
    counted: Final = prompt_tokens_details if prompt_tokens_details is not None else PromptTokensDetailsWrapper()
    return counted.model_copy(update=updates)


def _as_string_dict(value: object) -> dict[str, object] | None:
    if isinstance(value, dict):
        return cast(dict[str, object], value)  # cast-ok: runtime dict fields validated at read sites
    return None


_FIELD_MISSING: Final = object()


def _field_of(obj: object, key: str, default: object = None) -> object:
    mapping: Final = as_str_mapping(obj)
    if mapping is not None:
        return mapping.get(key, default)
    if isinstance(obj, BaseModel):
        storage: Final = as_str_mapping(getattr(obj, "__dict__", None))
        if storage is not None:
            stored: Final = storage.get(key, _FIELD_MISSING)
            if stored is not _FIELD_MISSING:
                return stored
        extra: Final = as_str_mapping(getattr(obj, "__pydantic_extra__", None))
        if extra is not None:
            extra_value: Final = extra.get(key, _FIELD_MISSING)
            if extra_value is not _FIELD_MISSING:
                return extra_value
        if key in type(obj).model_fields or hasattr(type(obj), key):
            return getattr(obj, key, default)
        return default
    getter: Final = getattr(type(obj), "get", None)
    if callable(getter):
        try:
            return getter(obj, key, default)
        except TypeError:
            return getattr(obj, key, default)
    return getattr(obj, key, default)


def _chunk_delta(choice: object) -> object:
    delta: Final = _field_of(choice, "delta", None)
    return {} if delta is None else delta


def _chunk_hidden_params(chunk: object) -> object:
    chunk_mapping: Final = as_str_mapping(chunk)
    if chunk_mapping is not None:
        return chunk_mapping.get("_hidden_params", {})
    if isinstance(chunk, BaseModel):
        storage: Final = as_str_mapping(getattr(chunk, "__dict__", None))
        if storage is not None and "_hidden_params" in storage:
            return storage["_hidden_params"]
        private: Final = as_str_mapping(getattr(chunk, "__pydantic_private__", None))
        if private is not None and "_hidden_params" in private:
            return private["_hidden_params"]
        extra: Final = as_str_mapping(getattr(chunk, "__pydantic_extra__", None))
        if extra is not None and "_hidden_params" in extra:
            return extra["_hidden_params"]
        if hasattr(type(chunk), "_hidden_params"):
            return getattr(chunk, "_hidden_params", {}) or {}
        return {}
    return getattr(chunk, "_hidden_params", {}) or {}


def _apply_response_hidden_params(model_response: ModelResponse | None, hidden_params: object) -> None:
    if model_response is None or not hasattr(model_response, "_hidden_params"):
        return
    hidden_dict: Final = _as_string_dict(hidden_params)
    if hidden_dict is not None:
        set_hidden_params(model_response, hidden_dict)
    else:
        setattr(model_response, HIDDEN_PARAMS_ATTR, hidden_params)


def _apply_last_hidden_provider_specific_fields(model_response: ModelResponse, present: bool, fields: object) -> None:
    fields_mapping: Final = as_str_mapping(fields)
    if not present or fields_mapping is None:
        return
    existing: Final = model_response.hidden_params.setdefault("provider_specific_fields", {})
    existing_mapping: Final = _as_string_dict(existing)
    if existing_mapping is not None:
        existing_mapping.update(fields_mapping)


def _apply_bedrock_guardrail_trace_accumulated(
    carried: Mapping[str, object], response: ModelResponse, logging_obj: Optional["Logging"]
) -> None:
    for field, trace in carried.items():
        setattr(response, field, trace)
    if logging_obj is not None:
        logging_obj.record_native_bedrock_guardrail(response)


def _apply_accumulated_vertex_metadata(
    response: ModelResponse,
    vertex_metadata: Mapping[str, list[object]],  # mutable-ok: accepts accumulated per-field values
    logging_obj: Optional["Logging"],
) -> None:
    if not vertex_metadata:
        return
    ChunkProcessor.apply_provider_assembled_streaming_metadata(response, [dict(vertex_metadata)], logging_obj)


def _vertex_stream_chunk_attr(chunk: object, field_name: str) -> object:
    chunk_mapping: Final = as_str_mapping(chunk)
    if chunk_mapping is not None:
        value: Final = chunk_mapping.get(field_name)
        if value is not None:
            return value
        model_extra: Final = _as_string_dict(chunk_mapping.get("model_extra"))
        if model_extra is not None:
            extra_value: Final = model_extra.get(field_name)
            if extra_value is not None:
                return extra_value
        hidden_params: Final = _as_string_dict(chunk_mapping.get("_hidden_params"))
        if hidden_params is not None:
            return hidden_params.get(field_name)
        return None
    return getattr(chunk, field_name, None)


_ANTHROPIC_SERVED_TEXT_EVENT_TYPES: Final = frozenset(
    {
        "message_start",
        "message_delta",
        "message_stop",
        "content_block_start",
        "content_block_delta",
        "content_block_stop",
        "ping",
        "error",
    }
)


class StreamAccumulator:
    """Compact incremental state behind stream_chunk_builder's response assembly.

    Observes each streaming chunk once and keeps only derived state (assembled text,
    merged tool calls/thinking/audio, usage summary, metadata). Nothing here retains
    the per-chunk objects or a duplicate list of chunk text, so retained memory is
    O(output bytes) rather than O(chunk count).
    """

    def __init__(self) -> None:
        self._chunk_count: int = 0
        self._id: object = ""
        self._object: object = None
        self._created: object = None
        self._first_chunk_model: object = None
        self._model: object = None
        self._system_fingerprint: object = None
        self._first_provider_specific_fields: object = None
        self._first_hidden_params: object = {}
        self._role: str = "assistant"
        self._role_seen: bool = False
        self._finish_reason: object = "stop"
        self._service_tier: str | None = None
        self._prm_first: str | None = None
        self._prm_diff: str | None = None
        self._last_hidden_psf_present: bool = False
        self._last_hidden_psf: object = None
        self._bedrock_trace: Mapping[str, object] = MappingProxyType({})
        self._is_text_completion: bool = False
        self._text_completion_parts: list[str] = []  # mutable-ok: incremental accumulation state
        self._text_completion_finish: object = None
        self._text_completion_logprobs: object = None
        self._simple_text: bool = True
        self._simple_parts: list[str] = []  # mutable-ok: incremental accumulation state
        self._content_seen: bool = False
        self._content_parts: list[str] = []  # mutable-ok: incremental accumulation state
        self._reasoning_content_seen: bool = False
        self._reasoning_content_parts: list[str] = []  # mutable-ok: incremental accumulation state
        self._function_call_seen: bool = False
        self._function_call_name: object = None
        self._function_call_name_seen: bool = False
        self._function_call_parts: list[str] = []  # mutable-ok: incremental accumulation state
        self._tool_call_seen: bool = False
        self._tool_call_map: dict[_ToolCallKey, _ToolCallAccumulator] = {}  # mutable-ok: incremental accumulation state
        self._tool_call_fragments: dict[  # mutable-ok: incremental accumulation state
            tuple[_ToolCallKey, str], list[str]
        ] = {}
        self._thinking_seen: bool = False
        self._thinking_blocks: list[  # mutable-ok: incremental accumulation state
            ChatCompletionThinkingBlock | ChatCompletionRedactedThinkingBlock
        ] = []
        self._thinking_parts: list[str] = []  # mutable-ok: incremental accumulation state
        self._thinking_signature: object = None
        self._audio_seen: bool = False
        self._audio_bytes: bytearray = bytearray()
        self._audio_transcript_parts: list[str] = []  # mutable-ok: incremental accumulation state
        self._audio_expires_at: object = None
        self._audio_id: object = None
        self._annotations_seen: bool = False
        self._annotations: list[object] = []  # mutable-ok: incremental accumulation state
        self._images_seen: bool = False
        self._images: list[object] = []  # mutable-ok: incremental accumulation state
        self._provider_fields_combined: dict[str, object] = {}  # mutable-ok: incremental accumulation state
        self._provider_fields_citations: list[object] = []  # mutable-ok: incremental accumulation state
        self._provider_fields_seen: bool = False
        self._reasoning_items: list[object] = []  # mutable-ok: incremental accumulation state
        self._vertex_metadata: dict[str, list[object]] = {}  # mutable-ok: incremental accumulation state
        self._served_parts_by_choice: dict[int, list[str]] = {}  # mutable-ok: incremental served text per choice
        self._max_choice_index: int = -1
        self._saw_usage: bool = False
        self._usage_prompt_tokens: int | None = None
        self._usage_completion_tokens: int | None = None
        self._usage_completion_updates: int = 0
        self._usage_cache_creation_input_tokens: int | None = None
        self._usage_cache_read_input_tokens: int | None = None
        self._usage_server_tool_use: ServerToolUse | None = None
        self._usage_web_search_requests: int | None = None
        self._usage_google_maps_grounding_requests: int | None = None
        self._usage_completion_tokens_details: CompletionTokensDetails | None = None
        self._usage_prompt_tokens_details: PromptTokensDetailsWrapper | None = None
        self._usage_cache_creation_token_details: CacheCreationTokenDetails | None = None
        self._usage_cost: float | None = None
        self._usage_inference_geo: str | None = None
        self._usage_speed: str | None = None
        self._saw_finish_reason: bool = False
        self._saw_anthropic_message_start: bool = False
        self._raw_sse_pending: bytearray = bytearray()
        self._raw_sse_seen: bool = False
        self._raw_sse_is_anthropic: bool = False
        self._raw_sse_has_message_start: bool = False

    def observe(self, chunk: object) -> None:
        self._chunk_count += 1
        if isinstance(chunk, (str, bytes, bytearray)):
            self._observe_raw_sse_chunk(chunk)
            return
        if self._observe_simple_text_chunk(chunk):
            return
        self._observe_metadata(chunk)
        self._observe_text_completion(chunk)
        self._observe_served_text(chunk)
        self._observe_content_fields(chunk)
        self._observe_tool_calls(chunk)
        self._observe_function_call(chunk)
        self._observe_thinking(chunk)
        self._observe_audio(chunk)
        self._observe_annotations_and_images(chunk)
        self._observe_provider_fields(chunk)
        self._observe_reasoning_items(chunk)
        self._observe_vertex_metadata(chunk)
        self._observe_usage(chunk)

    def _observe_simple_text_chunk(self, chunk: object) -> bool:
        if self._is_text_completion:
            return False
        choices: Final = ChunkProcessor.chunk_choices(chunk)
        if len(choices) != 1:
            return False
        choice: Final = choices[0]
        if isinstance(choice, litellm.utils.TextChoices) or _field_of(choice, "text", None) is not None:
            return False
        delta: Final = _chunk_delta(choice)
        if not _delta_is_text_only(delta):
            return False
        content: Final = _field_of(delta, "content", None)
        if not isinstance(content, str):
            return False
        if _field_of(chunk, "provider_specific_fields", None) is not None or not _chunk_lacks_vertex_metadata(chunk):
            return False
        hidden: Final = self._observe_metadata(chunk, choices)
        raw_index: Final = _field_of(choice, "index", 0)
        choice_index: Final = raw_index if isinstance(raw_index, int) else 0
        self._append_served_part(choice_index, content)
        if content:
            self._simple_parts.append(content)
        self._content_seen = True
        self._content_parts.append(content)
        usage: Final = _field_of(chunk, "usage", None)
        if usage is not None:
            self._observe_usage(chunk)
        else:
            if ChunkProcessor.finish_reason_of_choice(choice) is not None:
                self._saw_finish_reason = True
            if not self._saw_anthropic_message_start and _hidden_marks_anthropic_stream(hidden):
                self._saw_anthropic_message_start = True
        return True

    @property
    def is_empty(self) -> bool:
        return self._chunk_count == 0

    @property
    def chunk_count(self) -> int:
        return self._chunk_count

    def served_text_for_choice(self, index: int = 0) -> str:
        parts: Final = self._served_parts_by_choice.get(index)
        return "".join(parts) if parts is not None else ""

    def served_texts(self) -> tuple[str | None, ...] | None:
        self._drain_raw_sse_events(final=True)
        if self._raw_sse_seen and (not self._raw_sse_is_anthropic or not self._raw_sse_has_message_start):
            return None
        if self._max_choice_index < 0:
            return None
        texts: Final = tuple(
            "".join(parts) if (parts := self._served_parts_by_choice.get(index)) is not None else None
            for index in range(self._max_choice_index + 1)
        )
        return texts if any(text is not None for text in texts) else None

    def _append_served_part(self, choice_index: int, text: str) -> None:
        self._max_choice_index = max(self._max_choice_index, choice_index)
        self._served_parts_by_choice.setdefault(choice_index, []).append(text)

    def _observe_served_text(self, chunk: object) -> None:
        for choice in ChunkProcessor.chunk_choices(chunk):
            raw_index = _field_of(choice, "index", 0)
            choice_index = raw_index if isinstance(raw_index, int) else 0
            self._max_choice_index = max(self._max_choice_index, choice_index)
            delta = _chunk_delta(choice)
            content = _field_of(delta, "content", None)
            if isinstance(content, str):
                self._append_served_part(choice_index, content)
            elif isinstance(_field_of(choice, "text", None), str):
                text = cast(str, _field_of(choice, "text", None))  # cast-ok: narrowed by isinstance above
                self._append_served_part(choice_index, text)

    def _observe_raw_sse_chunk(self, chunk: str | bytes | bytearray) -> None:
        self._raw_sse_seen = True
        raw: Final = chunk.encode("utf-8") if isinstance(chunk, str) else bytes(chunk)
        self._raw_sse_pending.extend(raw)
        self._drain_raw_sse_events(final=False)

    def _drain_raw_sse_events(self, *, final: bool) -> None:
        if not self._raw_sse_pending:
            return
        while (boundary := self._raw_sse_pending.find(b"\n\n")) != -1:
            frame = bytes(self._raw_sse_pending[:boundary])
            del self._raw_sse_pending[: boundary + 2]
            self._observe_raw_sse_frame(frame)
        if final and self._raw_sse_pending:
            frame = bytes(self._raw_sse_pending)
            self._raw_sse_pending.clear()
            self._observe_raw_sse_frame(frame)

    def _observe_raw_sse_frame(self, frame: bytes) -> None:
        from litellm.llms.anthropic.pass_through.stream_assembly import extract_sse_data

        try:
            event_text: Final = frame.decode("utf-8")
        except UnicodeDecodeError:
            return
        event_data: Final = as_str_mapping(extract_sse_data(event_text))
        if event_data is None:
            return
        event_type: Final = event_data.get("type")
        if not isinstance(event_type, str):
            return
        if event_type in _ANTHROPIC_SERVED_TEXT_EVENT_TYPES:
            self._raw_sse_is_anthropic = True
        if event_type == "message_start" and as_str_mapping(event_data.get("message")) is not None:
            self._raw_sse_has_message_start = True
            self._max_choice_index = max(self._max_choice_index, 0)
            self._served_parts_by_choice.setdefault(0, [])
        if event_type == "content_block_start":
            block: Final = as_str_mapping(event_data.get("content_block"))
            if block is not None and block.get("type") == "text" and isinstance(block.get("text"), str):
                self._append_served_part(0, cast(str, block.get("text")))  # cast-ok: narrowed by isinstance above
        elif event_type == "content_block_delta":
            delta: Final = as_str_mapping(event_data.get("delta"))
            if delta is not None and delta.get("type") == "text_delta" and isinstance(delta.get("text"), str):
                self._append_served_part(0, cast(str, delta.get("text")))  # cast-ok: narrowed by isinstance above

    # ------------------------------------------------------------------
    # Metadata
    # ------------------------------------------------------------------

    def _observe_metadata(
        self, chunk: object, choices: Sequence[object] | None = None
    ) -> Mapping[str, object] | None:
        if self._chunk_count == 1:
            self._object = _field_of(chunk, "object", None)
            self._created = _field_of(chunk, "created", None)
            self._first_chunk_model = _field_of(chunk, "model", None)
            self._system_fingerprint = _field_of(chunk, "system_fingerprint", None)
            self._first_provider_specific_fields = _field_of(chunk, "provider_specific_fields", None)
            self._first_hidden_params = _chunk_hidden_params(chunk)

        chunk_id: Final = _field_of(chunk, "id", None)
        if not self._id and chunk_id:
            self._id = chunk_id

        chunk_model: Final = _field_of(chunk, "model", None)
        if self._model is None and chunk_model and chunk_model != self._first_chunk_model:
            self._model = chunk_model

        resolved_choices: Final = ChunkProcessor.chunk_choices(chunk) if choices is None else choices
        if resolved_choices:
            if not self._role_seen:
                self._role = ChunkProcessor.role_of_choice(resolved_choices[0])
                self._role_seen = True
            finish_reason: Final = ChunkProcessor.finish_reason_of_choice(resolved_choices[0])
            if finish_reason is not None:
                self._finish_reason = finish_reason

        service_tier: Final = _field_of(chunk, "service_tier", None)
        if isinstance(service_tier, str) and service_tier:
            self._service_tier = service_tier

        hidden: Final = as_str_mapping(_chunk_hidden_params(chunk))
        if hidden is not None:
            provider_response_model: Final = hidden.get("provider_response_model")
            if isinstance(provider_response_model, str) and provider_response_model:
                if self._prm_first is None:
                    self._prm_first = provider_response_model
                if provider_response_model != self._first_chunk_model and self._prm_diff is None:
                    self._prm_diff = provider_response_model
            if _as_string_dict(hidden) is not None and "provider_specific_fields" in hidden:
                self._last_hidden_psf_present = True
                self._last_hidden_psf = hidden["provider_specific_fields"]

        trace: Final = _bedrock_trace_fields(chunk)
        if trace:
            self._bedrock_trace = trace
        return hidden

    # ------------------------------------------------------------------
    # Text completion
    # ------------------------------------------------------------------

    def _observe_text_completion(self, chunk: object) -> None:
        choices: Final = ChunkProcessor.chunk_choices(chunk)
        if not choices:
            return
        if not self._is_text_completion and isinstance(choices[0], litellm.utils.TextChoices):
            self._is_text_completion = True
        if self._is_text_completion:
            for choice in choices:
                if hasattr(choice, "text") and _field_of(choice, "text", None) is not None:
                    self._text_completion_parts.append(
                        cast(str, _field_of(choice, "text"))  # cast-ok: validated non-None above
                    )
            self._text_completion_finish = ChunkProcessor.finish_reason_of_choice(choices[0])
            self._text_completion_logprobs = _field_of(choices[0], "logprobs", None)

    # ------------------------------------------------------------------
    # Content / reasoning text
    # ------------------------------------------------------------------

    @staticmethod
    def text_chunk_parts(chunk: object, delta_key: str) -> tuple[str, ...] | None:
        choices: Final = ChunkProcessor.chunk_choices(chunk)
        if not choices:
            return None
        first_delta: Final = _chunk_delta(choices[0])
        if _field_of(first_delta, delta_key, None) is None:
            return None
        parts: list[str] = []  # mutable-ok: per-chunk text parts joined once at assembly
        for choice in choices:
            delta = _chunk_delta(choice)
            value = _field_of(delta, delta_key, "")
            if value is None:
                continue
            parts.append(cast(str, value))  # cast-ok: validated non-None above
        return tuple(parts)

    def _observe_content_fields(self, chunk: object) -> None:
        simple_choices: Final = ChunkProcessor.chunk_choices(chunk)
        if simple_choices:
            deltas: Final = tuple(_chunk_delta(choice) for choice in simple_choices)
            if any(_delta_carries_more_than_text(delta) for delta in deltas):
                self._simple_text = False
            else:
                content: Final = _field_of(deltas[0], "content", None)
                part: Final = content if isinstance(content, str) else ""
                if part:
                    self._simple_parts.append(part)

        content_parts: Final = self.text_chunk_parts(chunk, "content")
        if content_parts is not None:
            self._content_seen = True
            self._content_parts.extend(content_parts)

        reasoning_parts: Final = self.text_chunk_parts(chunk, "reasoning_content")
        if reasoning_parts is not None:
            self._reasoning_content_seen = True
            self._reasoning_content_parts.extend(reasoning_parts)

    # ------------------------------------------------------------------
    # Tool calls / function calls
    # ------------------------------------------------------------------

    def _observe_tool_calls(self, chunk: object) -> None:  # noqa: C901  # linear provider field merge
        choices: Final = ChunkProcessor.chunk_choices(chunk)
        if not choices:
            return
        for choice in choices:
            delta = _chunk_delta(choice)
            tool_calls = _field_of(delta, "tool_calls", None)
            if tool_calls is not None:
                self._tool_call_seen = True
            raw_choice_index = _field_of(choice, "index", 0)
            choice_index = raw_choice_index if isinstance(raw_choice_index, int) else 0
            for tool_call in cast(Sequence[object], tool_calls or ()):  # cast-ok: validated sequence above
                if not tool_call:
                    continue
                function = _field_of(tool_call, "function", None)
                custom = _field_of(tool_call, "custom", None)
                if function is None and custom is None:
                    continue
                raw_tool_index = _field_of(tool_call, "index", 0)
                tool_index = raw_tool_index if isinstance(raw_tool_index, int) else 0
                key = (choice_index, tool_index)
                entry = self._tool_call_map.get(key, _ToolCallAccumulator())
                if fragment_id := _field_of(tool_call, "id", None):
                    entry = replace(entry, id=cast(str, fragment_id))  # cast-ok: truthy-checked str
                if fragment_type := _field_of(tool_call, "type", None):
                    entry = replace(entry, type=cast(str, fragment_type))  # cast-ok: truthy-checked str
                if fragment_name := _field_of(function, "name", None):
                    entry = replace(entry, name=cast(str, fragment_name))  # cast-ok: truthy-checked str
                if custom_name := _field_of(custom, "name", None):
                    entry = replace(entry, custom_name=cast(str, custom_name))  # cast-ok: truthy-checked str
                provider_fields = _field_of(tool_call, "provider_specific_fields", None) or _field_of(
                    function, "provider_specific_fields", None
                )
                provider_fields_mapping = as_str_mapping(provider_fields)
                if provider_fields_mapping:
                    entry = replace(
                        entry,
                        provider_specific_fields={
                            **(entry.provider_specific_fields or {}),
                            **provider_fields_mapping,
                        },
                    )
                self._tool_call_map[key] = entry

            for tool_call in cast(Sequence[object], tool_calls or ()):  # cast-ok: validated sequence above
                if not tool_call:
                    continue
                raw_tool_index = _field_of(tool_call, "index", 0)
                tool_index = raw_tool_index if isinstance(raw_tool_index, int) else 0
                key = (choice_index, tool_index)
                function = _field_of(tool_call, "function", None)
                if fragment_arguments := _field_of(function, "arguments", None):
                    self._append_tool_fragment(
                        key,
                        "arguments",
                        cast(str, fragment_arguments),  # cast-ok: truthy-checked str
                    )
                custom = _field_of(tool_call, "custom", None)
                if custom_input := _field_of(custom, "input", None):
                    custom_input_text = cast(str, custom_input)  # cast-ok: truthy-checked str
                    self._append_tool_fragment(key, "custom_input", custom_input_text)

    def _append_tool_fragment(self, key: _ToolCallKey, field: str, fragment: str) -> None:
        fragment_key: Final = (key, field)
        existing: Final = self._tool_call_fragments.get(fragment_key)
        if existing is None:
            self._tool_call_fragments[fragment_key] = [fragment]
        else:
            existing.append(fragment)

    def tool_calls(
        self,
    ) -> list[ChatCompletionMessageToolCall | ChatCompletionMessageCustomToolCall]:  # mutable-ok: pydantic list
        joined_fragments: Final = MappingProxyType(
            {key: "".join(parts) for key, parts in self._tool_call_fragments.items()}
        )
        tool_calls_list: list[  # mutable-ok: building return value
            ChatCompletionMessageToolCall | ChatCompletionMessageCustomToolCall
        ] = []
        for index in sorted(self._tool_call_map.keys()):
            tool_call_data = self._tool_call_map[index]
            if tool_call_data.id and tool_call_data.custom_name:
                tool_calls_list.append(
                    ChatCompletionMessageCustomToolCall(
                        id=tool_call_data.id,
                        custom=ChatCompletionCustomToolCallPayload(
                            name=tool_call_data.custom_name,
                            input=joined_fragments.get((index, "custom_input"), ""),
                        ),
                    )
                )
            elif tool_call_data.id and tool_call_data.name:
                combined_arguments = joined_fragments.get((index, "arguments"), "") or "{}"
                function = Function(arguments=combined_arguments, name=tool_call_data.name)
                tool_calls_list.append(
                    ChatCompletionMessageToolCall(
                        id=tool_call_data.id,
                        function=function,
                        type=tool_call_data.type or "function",
                        **(
                            {"provider_specific_fields": dict(tool_call_data.provider_specific_fields)}
                            if tool_call_data.provider_specific_fields
                            else {}
                        ),
                    )
                )
        return tool_calls_list

    def _observe_function_call(self, chunk: object) -> None:
        choices: Final = ChunkProcessor.chunk_choices(chunk)
        if not choices:
            return
        first_delta: Final = _chunk_delta(choices[0])
        first_function_call: Final = _field_of(first_delta, "function_call", None)
        if first_function_call is None:
            return
        self._function_call_seen = True
        if not self._function_call_name_seen:
            self._function_call_name = _field_of(first_function_call, "name", None)
            self._function_call_name_seen = True
        for choice in choices:
            delta = _chunk_delta(choice)
            function_call = _field_of(delta, "function_call", "")
            if function_call:
                arguments = _field_of(function_call, "arguments", None)
                self._function_call_parts.append(cast(str, arguments))  # cast-ok: truthy-checked str

    def function_call(self) -> FunctionCall:
        return FunctionCall(
            name=cast(str | None, self._function_call_name),  # cast-ok: Optional[str] field
            arguments="".join(self._function_call_parts),
        )

    # ------------------------------------------------------------------
    # Thinking / audio / annotations / images / provider fields
    # ------------------------------------------------------------------

    def _flush_thinking_block(self) -> None:
        if self._thinking_signature:
            self._thinking_blocks.append(
                ChatCompletionThinkingBlock(
                    type="thinking",
                    thinking="".join(self._thinking_parts),
                    signature=cast(str | None, self._thinking_signature),  # cast-ok: Optional[str] field
                )
            )
        self._thinking_parts = []
        self._thinking_signature = None

    def _observe_thinking(self, chunk: object) -> None:
        choices: Final = ChunkProcessor.chunk_choices(chunk)
        if not choices:
            return
        first_delta: Final = _chunk_delta(choices[0])
        if _field_of(first_delta, "thinking_blocks", None) is None:
            return
        self._thinking_seen = True
        for choice in choices:
            delta = _chunk_delta(choice)
            thinking = _field_of(delta, "thinking_blocks", None)
            if not thinking or not isinstance(thinking, list):
                continue
            for thinking_block in cast(Sequence[object], thinking):  # cast-ok: validated sequence above
                thinking_type = _field_of(thinking_block, "type", None)
                if thinking_type and thinking_type == "redacted_thinking":
                    self._flush_thinking_block()
                    redacted_data = _field_of(thinking_block, "data", None)
                    if redacted_data:
                        self._thinking_blocks.append(
                            ChatCompletionRedactedThinkingBlock(
                                type="redacted_thinking",
                                data=cast(str, redacted_data),  # cast-ok: isinstance-checked str
                            )
                        )
                    continue
                thinking_text = _field_of(thinking_block, "thinking", None)
                if thinking_text:
                    self._thinking_parts.append(cast(str, thinking_text))  # cast-ok: isinstance-checked str
                signature = _field_of(thinking_block, "signature", None)
                if signature:
                    self._thinking_signature = signature
                    self._flush_thinking_block()

    def thinking_blocks(
        self,
    ) -> list[ChatCompletionThinkingBlock | ChatCompletionRedactedThinkingBlock] | None:  # mutable-ok: pydantic list
        self._flush_thinking_block()
        return self._thinking_blocks if self._thinking_blocks else None

    def _observe_audio(self, chunk: object) -> None:
        choices: Final = ChunkProcessor.chunk_choices(chunk)
        if not choices:
            return
        first_delta: Final = _chunk_delta(choices[0])
        if _field_of(first_delta, "audio", None) is None:
            return
        self._audio_seen = True
        for choice in choices:
            delta = _chunk_delta(choice)
            audio = _field_of(delta, "audio", None)
            audio_mapping = as_str_mapping(audio)
            if audio_mapping is None and isinstance(audio, BaseModel):
                audio_mapping = as_str_mapping(audio.model_dump())
            if audio_mapping is None:
                continue
            for audio_key, audio_value in audio_mapping.items():
                if audio_key == "data" and audio_value is not None and isinstance(audio_value, str):
                    self._audio_bytes.extend(base64.b64decode(audio_value))
                elif audio_key == "transcript" and audio_value is not None and isinstance(audio_value, str):
                    self._audio_transcript_parts.append(audio_value)
                elif audio_key == "expires_at" and audio_value is not None and isinstance(audio_value, int):
                    self._audio_expires_at = audio_value
                elif audio_key == "id" and audio_value is not None and isinstance(audio_value, str):
                    self._audio_id = audio_value

    def audio(self) -> ChatCompletionAudioResponse:
        return ChatCompletionAudioResponse(
            data=base64.b64encode(bytes(self._audio_bytes)).decode("utf-8"),
            expires_at=cast(int, self._audio_expires_at or int(time.time() + 3600)),  # cast-ok: int fallback for expiry
            transcript="".join(self._audio_transcript_parts),
            id=cast(str | None, self._audio_id),  # cast-ok: Optional[str] field
        )

    def _observe_annotations_and_images(self, chunk: object) -> None:
        choices: Final = ChunkProcessor.chunk_choices(chunk)
        if not choices:
            return
        first_delta: Final = _chunk_delta(choices[0])
        annotations: Final = _field_of(first_delta, "annotations", None)
        if annotations is not None:
            self._annotations_seen = True
            if isinstance(annotations, (list, tuple)):
                self._annotations.extend(annotations)
        images: Final = _field_of(first_delta, "images", None)
        if images is not None:
            self._images_seen = True
            if isinstance(images, (list, tuple)):
                self._images.extend(images)

    def _observe_provider_fields(self, chunk: object) -> None:
        choices: Final = ChunkProcessor.chunk_choices(chunk)
        if not choices:
            return
        first_delta: Final = _chunk_delta(choices[0])
        fields: Final = _field_of(first_delta, "provider_specific_fields", None)
        if fields is None:
            return
        self._provider_fields_seen = True
        if isinstance(fields, dict):
            if fields.get("citation") is not None:
                self._provider_fields_citations.append(fields["citation"])
            for key, value in fields.items():
                if key != "citation":
                    self._provider_fields_combined[key] = value

    def combined_provider_specific_fields(self) -> Mapping[str, object]:
        if not self._provider_fields_seen:
            return MappingProxyType({})
        citation_fields: Final = (
            {"citations": _joined_streamed_citations(tuple(self._provider_fields_citations))}
            if self._provider_fields_citations
            else {}
        )
        combined: Final = {
            key: value
            for fields in (citation_fields, self._provider_fields_combined)
            for key, value in fields.items()
            if key != "citation"
        }
        return combined

    def _observe_reasoning_items(self, chunk: object) -> None:
        choices_raw: Final = _field_of(chunk, "choices", None)
        if not isinstance(choices_raw, list) or not choices_raw:
            return
        delta: Final = _chunk_delta(choices_raw[0])
        items: Final = _field_of(delta, "reasoning_items", None)
        if isinstance(items, list):
            self._reasoning_items.extend(items)

    def _observe_vertex_metadata(self, chunk: object) -> None:
        for field_name in VERTEX_AI_PROVIDER_METADATA_FIELDS:
            value = _vertex_stream_chunk_attr(chunk, field_name)
            if not value:
                continue
            merged = self._vertex_metadata.get(field_name)
            if merged is None:
                merged = []
                self._vertex_metadata[field_name] = merged
            if isinstance(value, list):
                merged.extend(value)
            else:
                merged.append(value)

    # ------------------------------------------------------------------
    # Usage
    # ------------------------------------------------------------------

    def observe_unreported_usage(self, chunk: object) -> None:
        if self._saw_usage:
            return
        usage_chunk: Final = ChunkProcessor.extract_usage_chunk(chunk)
        if usage_chunk is None:
            return
        self._saw_usage = True
        self._observe_usage_values(usage_chunk)

    def _observe_usage(self, chunk: object) -> None:
        if ChunkProcessor.saw_finish_reason((chunk,)):
            self._saw_finish_reason = True
        if ChunkProcessor.streamed_anthropic_message_start(chunk):
            self._saw_anthropic_message_start = True

        usage_chunk: Final = ChunkProcessor.extract_usage_chunk(chunk)
        if usage_chunk is None:
            return
        self._saw_usage = True
        self._observe_usage_values(usage_chunk)

    def _observe_usage_values(self, usage_chunk: Usage) -> None:  # noqa: C901  # linear metadata merge
        usage_summary: Final = ChunkProcessor.usage_chunk_calculation_helper(usage_chunk)
        prompt_tokens: Final = usage_summary["prompt_tokens"]
        if prompt_tokens is not None and (prompt_tokens > 0 or self._usage_prompt_tokens is None):
            self._usage_prompt_tokens = prompt_tokens
        completion_tokens: Final = usage_summary["completion_tokens"]
        if completion_tokens is not None and (completion_tokens > 0 or self._usage_completion_tokens is None):
            self._usage_completion_tokens = completion_tokens
        if completion_tokens is not None and completion_tokens > 0:
            self._usage_completion_updates += 1
        cache_creation_input_tokens: Final = usage_summary["cache_creation_input_tokens"]
        if cache_creation_input_tokens is not None and (
            _reports_prompt_side_usage(usage_summary) or self._usage_cache_creation_input_tokens is None
        ):
            self._usage_cache_creation_input_tokens = cache_creation_input_tokens
        cache_read_input_tokens: Final = usage_summary["cache_read_input_tokens"]
        if cache_read_input_tokens is not None and (
            _reports_prompt_side_usage(usage_summary) or self._usage_cache_read_input_tokens is None
        ):
            self._usage_cache_read_input_tokens = cache_read_input_tokens
        if usage_summary["completion_tokens_details"] is not None:
            self._usage_completion_tokens_details = usage_summary["completion_tokens_details"]
        if hasattr(usage_chunk, "server_tool_use") and usage_chunk.server_tool_use is not None:
            if isinstance(usage_chunk.server_tool_use, dict):
                self._usage_server_tool_use = ServerToolUse(**usage_chunk.server_tool_use)
            elif isinstance(usage_chunk.server_tool_use, ServerToolUse):
                self._usage_server_tool_use = usage_chunk.server_tool_use
            else:
                self._usage_server_tool_use = ServerToolUse.model_validate(usage_chunk.server_tool_use)
        if usage_summary["prompt_tokens_details"] is not None:
            chunk_web_search_requests: Final = getattr(
                usage_summary["prompt_tokens_details"], "web_search_requests", None
            )
            if chunk_web_search_requests is not None:
                self._usage_web_search_requests = chunk_web_search_requests
            chunk_google_maps_grounding_requests: Final = getattr(
                usage_summary["prompt_tokens_details"], "google_maps_grounding_requests", None
            )
            if chunk_google_maps_grounding_requests is not None:
                self._usage_google_maps_grounding_requests = chunk_google_maps_grounding_requests
        self._usage_prompt_tokens_details = usage_summary["prompt_tokens_details"] or self._usage_prompt_tokens_details
        self._usage_cache_creation_token_details = capture_cache_creation_token_details(
            self._usage_prompt_tokens_details, self._usage_cache_creation_token_details
        )
        if usage_summary["cost"] is not None:
            self._usage_cost = usage_summary["cost"]
        inference_geo: Final = getattr(usage_chunk, "inference_geo", None)
        if isinstance(inference_geo, str):
            self._usage_inference_geo = inference_geo
        speed: Final = getattr(usage_chunk, "speed", None)
        if isinstance(speed, str):
            self._usage_speed = speed

    def reported_total_usage(self) -> Usage | None:
        if not self._saw_usage:
            return None
        prompt_tokens: Final = self._usage_prompt_tokens or 0
        completion_tokens: Final = self._usage_completion_tokens or 0
        returned_usage: Final = Usage(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
            prompt_tokens_details=attach_cache_creation_token_details(
                self._usage_prompt_tokens_details, self._usage_cache_creation_token_details
            ),
            completion_tokens_details=cast(  # cast-ok: Usage.__init__ accepts CompletionTokensDetails at runtime
                CompletionTokensDetailsWrapper | None, self._usage_completion_tokens_details
            ),
        )
        if self._usage_cost is not None:
            returned_usage.cost = self._usage_cost
        return returned_usage

    def usage_per_chunk(self) -> "UsagePerChunk":
        from litellm.types.litellm_core_utils.streaming_chunk_builder_utils import UsagePerChunk

        prompt_tokens_details: Final = attach_cache_creation_token_details(
            self._usage_prompt_tokens_details, self._usage_cache_creation_token_details
        )
        saw_non_cursor_completion: Final = self._usage_completion_updates >= 2 or self._saw_finish_reason
        recovered_completion_tokens: Final = (
            self._usage_completion_tokens
            if saw_non_cursor_completion or not self._saw_anthropic_message_start
            else None
        )
        cursor_was_reset: Final = recovered_completion_tokens != self._usage_completion_tokens
        return UsagePerChunk(
            prompt_tokens=self._usage_prompt_tokens,
            completion_tokens=recovered_completion_tokens,
            cache_creation_input_tokens=self._usage_cache_creation_input_tokens,
            cache_read_input_tokens=self._usage_cache_read_input_tokens,
            server_tool_use=self._usage_server_tool_use,
            web_search_requests=self._usage_web_search_requests,
            google_maps_grounding_requests=self._usage_google_maps_grounding_requests,
            completion_tokens_details=None if cursor_was_reset else self._usage_completion_tokens_details,
            prompt_tokens_details=prompt_tokens_details,
            cost=self._usage_cost,
            inference_geo=self._usage_inference_geo,
            speed=self._usage_speed,
        )

    def streamed_service_tier(self) -> str | None:
        return self._service_tier

    def content_text(self) -> ChatCompletionAssistantContentValue:
        return "".join(self._content_parts)

    def reasoning_content_text(self) -> ChatCompletionAssistantContentValue:
        return "".join(self._reasoning_content_parts)

    def first_hidden_params(self) -> dict[str, object]:  # mutable-ok: hidden params copy contract
        if isinstance(self._first_hidden_params, Mapping):
            return dict(self._first_hidden_params)
        return {}

    def materialize_chunks(self) -> list[ModelResponseStream]:  # mutable-ok: compatibility chunks list
        if self._chunk_count == 0:
            return []
        response: Final = self.build()
        if not isinstance(response, ModelResponse) or not response.choices:
            return []
        response_service_tier: Final = getattr(response, "service_tier", None)
        first_chunk: Final = ModelResponseStream(
            id=response.id,
            created=response.created,
            model=cast(str | None, self._first_chunk_model),  # cast-ok: Optional[str] stream field
            object=response.object,
            system_fingerprint=response.system_fingerprint,
            service_tier=response_service_tier,
            choices=[
                StreamingChoices(
                    index=0,
                    delta=Delta(role=self._role),
                    finish_reason=None,
                )
            ],
        )
        set_hidden_params(first_chunk, self.first_hidden_params())
        message: Final = response.choices[0].message
        delta_fields: dict[str, object] = {  # mutable-ok: kwargs for Delta constructor
            "role": self._role,
            "content": message.content,
        }
        if message.tool_calls is not None:
            delta_fields["tool_calls"] = [
                {
                    **tool_call.model_dump(exclude_none=True),
                    "index": index,
                }
                for index, tool_call in enumerate(message.tool_calls)
            ]
        if message.function_call is not None:
            delta_fields["function_call"] = message.function_call
        if getattr(message, "reasoning_content", None) is not None:
            delta_fields["reasoning_content"] = getattr(message, "reasoning_content")  # noqa: B009  # optional field
        if getattr(message, "thinking_blocks", None) is not None:
            delta_fields["thinking_blocks"] = getattr(message, "thinking_blocks")  # noqa: B009  # optional field
        if getattr(message, "annotations", None) is not None:
            delta_fields["annotations"] = getattr(message, "annotations")  # noqa: B009  # optional field
        if getattr(message, "provider_specific_fields", None) is not None:
            delta_fields["provider_specific_fields"] = dict(
                cast(  # cast-ok: validated non-None above
                    Mapping[str, object], getattr(message, "provider_specific_fields", None)
                )
            )
        final_chunk: Final = ModelResponseStream(
            id=response.id,
            created=response.created,
            model=response.model,
            object=response.object,
            system_fingerprint=response.system_fingerprint,
            service_tier=response_service_tier,
            choices=[
                StreamingChoices(
                    index=0,
                    delta=Delta(**delta_fields),  # pyright: ignore[reportArgumentType]  # validated response fields
                    finish_reason=response.choices[0].finish_reason if self._saw_finish_reason else None,
                )
            ],
            usage=cast(Usage | None, _field_of(response, "usage", None)),  # cast-ok: built response usage is Usage
        )
        hidden: Final = response.hidden_params if isinstance(response.hidden_params, Mapping) else {}
        set_hidden_params(final_chunk, dict(hidden))
        return [first_chunk, final_chunk]

    # ------------------------------------------------------------------
    # Assembly
    # ------------------------------------------------------------------

    def build(  # noqa: C901  # linear field assembly
        self,
        *,
        messages: Sequence[object] | None = None,
        logging_obj: Optional["Logging"] = None,
        count_prompt_tokens: Callable[[], int] | None = None,
    ) -> ModelResponse | TextCompletionResponse | None:
        if self._chunk_count == 0:
            return None
        if self._is_text_completion:
            return self._build_text_completion(messages=messages)

        model: Final = self._model if self._model is not None else self._first_chunk_model
        service_tier: Final = self._service_tier
        response: Final = ModelResponse(
            **{
                "id": self._id,
                "object": self._object,
                "created": self._created,
                "model": model,
                "system_fingerprint": self._system_fingerprint,
                **(
                    {"provider_specific_fields": self._first_provider_specific_fields}
                    if self._system_fingerprint == "fp_ollama"
                    else {}
                ),
                **(
                    MappingProxyType({"service_tier": service_tier})
                    if service_tier is not None
                    else MappingProxyType({})
                ),
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": self._role, "content": ""},
                        "finish_reason": self._finish_reason,
                    }
                ],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            }
        )

        _apply_response_hidden_params(response, self._first_hidden_params)
        provider_response_model: Final = self._prm_diff if self._prm_diff is not None else self._prm_first
        if provider_response_model is not None:
            response._hidden_params = dict(  # pyright: ignore[reportPrivateUsage]  # ModelResponse exposes no public hidden-params setter
                response._hidden_params,  # pyright: ignore[reportPrivateUsage]  # ModelResponse exposes no public hidden-params getter
                provider_response_model=provider_response_model,
            )

        model_for_usage: Final = self._first_chunk_model
        if self._simple_text:
            if self._simple_parts:
                response["choices"][0]["message"]["content"] = "".join(self._simple_parts)
            simple_completion_output: Final = get_content_from_model_response(response)
            simple_usage: Final = _build_usage(
                calculated_usage_per_chunk=self.usage_per_chunk(),
                model=cast(str, model_for_usage),  # cast-ok: stream model is str
                completion_output=simple_completion_output,
                messages=messages,
                reasoning_tokens=0,
                count_prompt_tokens=count_prompt_tokens,
            )
            setattr(response, "usage", simple_usage)  # noqa: B010  # dynamic response usage field
            _apply_last_hidden_provider_specific_fields(response, self._last_hidden_psf_present, self._last_hidden_psf)
            _apply_bedrock_guardrail_trace_accumulated(self._bedrock_trace, response, logging_obj)
            _stamp_streaming_usage_cost(simple_usage, response, logging_obj)
            _set_stream_builder_response_cost(response, logging_obj)
            _apply_accumulated_vertex_metadata(response, self._vertex_metadata, logging_obj)
            return response

        if self._tool_call_seen:
            tool_calls_list: Final = self.tool_calls()
            tool_choice: Final = response.choices[0]
            tool_choice.message.content = None
            tool_choice.message.tool_calls = tool_calls_list

        if self._function_call_seen:
            function_choice: Final = response.choices[0]
            function_choice.message.content = None
            function_choice.message.function_call = self.function_call()

        if self._content_seen:
            response["choices"][0]["message"]["content"] = "".join(self._content_parts)

        if self._thinking_seen:
            response["choices"][0]["message"]["thinking_blocks"] = self.thinking_blocks()

        if self._reasoning_content_seen:
            response["choices"][0]["message"]["reasoning_content"] = "".join(self._reasoning_content_parts)

        if self._reasoning_items:
            response["choices"][0]["message"]["reasoning_items"] = list(self._reasoning_items)

        if self._annotations_seen:
            response["choices"][0]["message"]["annotations"] = list(self._annotations)

        if self._audio_seen:
            response.choices[0].message.audio = self.audio()

        if self._images_seen:
            response["choices"][0]["message"]["images"] = list(self._images)

        combined_provider_fields: Final = self.combined_provider_specific_fields()
        if combined_provider_fields:
            provider_choice: Final = response.choices[0]
            provider_choice.message.provider_specific_fields = cast(  # cast-ok: combined fields mapping
                dict[str, object], combined_provider_fields
            )

        completion_output = get_content_from_model_response(response)
        reasoning_tokens: Final = ChunkProcessor.count_reasoning_tokens(response)
        usage = _build_usage(
            calculated_usage_per_chunk=self.usage_per_chunk(),
            model=cast(str, model_for_usage),  # cast-ok: stream model is str
            completion_output=completion_output,
            messages=messages,
            reasoning_tokens=reasoning_tokens,
            count_prompt_tokens=count_prompt_tokens,
        )
        setattr(response, "usage", usage)  # noqa: B010  # dynamic response usage field
        _apply_last_hidden_provider_specific_fields(response, self._last_hidden_psf_present, self._last_hidden_psf)
        _stamp_streaming_usage_cost(usage, response, logging_obj)
        _set_stream_builder_response_cost(response, logging_obj)
        _apply_bedrock_guardrail_trace_accumulated(self._bedrock_trace, response, logging_obj)
        _apply_accumulated_vertex_metadata(response, self._vertex_metadata, logging_obj)
        return response

    def _build_text_completion(self, *, messages: Sequence[object] | None) -> TextCompletionResponse:
        combined_content: Final = "".join(self._text_completion_parts)
        prompt_tokens: Final = _count_text_prompt_tokens(self._first_chunk_model, messages)
        completion_tokens: Final = token_counter(
            model=cast(str, self._first_chunk_model),  # cast-ok: Optional[str] stream field
            text=combined_content,
            count_response_tokens=True,
        )
        return TextCompletionResponse(
            id=self._id,
            object=self._object,
            created=self._created,
            model=self._first_chunk_model,
            system_fingerprint=self._system_fingerprint,
            choices=[
                {
                    "text": combined_content,
                    "index": 0,
                    "logprobs": self._text_completion_logprobs,
                    "finish_reason": self._text_completion_finish,
                }
            ],
            usage={
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
            },
        )


def _combined_delta_text(chunks: Sequence[object], delta_key: str) -> str:
    parts: list[str] = []  # mutable-ok: per-chunk text parts joined once
    for chunk in chunks:
        pieces = StreamAccumulator.text_chunk_parts(chunk, delta_key)
        if pieces is None:
            continue
        parts.extend(pieces)
    return "".join(parts)


class ChunkProcessor:
    def __init__(self, chunks: list, messages: Sequence[object] | None = None):
        self.chunks = self._sort_chunks(chunks)
        self.messages = messages
        self.first_chunk = chunks[0]

    def _sort_chunks(self, chunks: list) -> list:
        if not chunks:
            return []

        first_chunk: Final = chunks[0]
        first_hidden_params: dict[str, object] = {}
        if isinstance(first_chunk, dict):
            candidate = first_chunk.get("_hidden_params", {})
            if isinstance(candidate, dict):
                first_hidden_params = candidate
        else:
            candidate = getattr(first_chunk, "_hidden_params", {})
            if isinstance(candidate, dict):
                first_hidden_params = candidate

        if first_hidden_params.get("created_at"):

            def _created_at(chunk: object) -> int | float:
                if isinstance(chunk, dict):
                    params = chunk.get("_hidden_params", {})
                else:
                    params = getattr(chunk, "_hidden_params", {})
                if isinstance(params, dict):
                    return cast(int | float, params.get("created_at", float("inf")))
                return float("inf")

            return sorted(chunks, key=_created_at)
        return chunks

    def update_model_response_with_hidden_params(
        self, model_response: ModelResponse, chunk: "_BaseChunk | None" = None
    ) -> ModelResponse:
        if chunk is None:
            return model_response
        # set hidden params from chunk to model_response
        if model_response is not None and hasattr(model_response, "_hidden_params"):
            chunk_hidden_params: Final = chunk.get("_hidden_params", {})
            if isinstance(chunk_hidden_params, dict):
                set_hidden_params(model_response, chunk_hidden_params)
            else:
                setattr(model_response, HIDDEN_PARAMS_ATTR, chunk_hidden_params)
        return model_response

    @staticmethod
    def _get_provider_response_model(
        chunks: Sequence["_BaseChunk"],
        first_chunk_model: str,
    ) -> str | None:
        models: Final = tuple(
            model
            for chunk in chunks
            if isinstance((hidden_params := chunk.get("_hidden_params")), Mapping)
            if isinstance((model := hidden_params.get("provider_response_model")), str) and model
        )
        return next(
            (model for model in models if model != first_chunk_model),
            models[0] if models else None,
        )

    @staticmethod
    def apply_provider_assembled_streaming_metadata(
        response: ModelResponse,
        chunks: list[object],
        logging_obj: "Logging | None" = None,
    ) -> None:
        if not chunks:
            return

        model: Final[str | None] = getattr(response, "model", None)
        if not model:
            return

        custom_llm_provider = None
        if logging_obj is not None:
            custom_llm_provider = logging_obj.model_call_details.get("custom_llm_provider")

        try:
            from litellm.litellm_core_utils.get_llm_provider_logic import (
                get_llm_provider,
            )
            from litellm.types.utils import LlmProviders
            from litellm.utils import ProviderConfigManager

            if custom_llm_provider:
                provider = LlmProviders(custom_llm_provider)
            else:
                _, provider_str, _, _ = get_llm_provider(model)
                provider = LlmProviders(provider_str)

            provider_config: Final = ProviderConfigManager.get_provider_chat_config(
                model=model,
                provider=provider,
            )
            if provider_config is not None:
                provider_config.apply_assembled_streaming_response_metadata(
                    response=response,
                    chunks=chunks,
                )
        except Exception as e:
            verbose_logger.debug(
                "apply_provider_assembled_streaming_metadata failed for model=%s: %s",
                model,
                e,
            )

    @staticmethod
    def _get_chunk_id(chunks: Sequence["_BaseChunk"]) -> str:
        """
        Chunks:
        [{"id": ""}, {"id": "1"}, {"id": "1"}]
        """
        for chunk in chunks:
            if chunk_id := chunk.get("id"):
                return chunk_id
        return ""

    @staticmethod
    def _get_role_from_chunks(chunks: Sequence["_BaseChunk"]) -> str:
        return ChunkProcessor.role_of_choice(next((c["choices"][0] for c in chunks if c.get("choices")), None))

    @staticmethod
    def role_of_choice(choice: object) -> str:
        match choice:
            case StreamingChoices(delta=Delta(role=str() as role)) | {"delta": {"role": str() as role}} if role:
                return role
            case _:
                return "assistant"

    @staticmethod
    def _get_model_from_chunks(chunks: Sequence["_BaseChunk"], first_chunk_model: str) -> str:
        """
        Get the actual model from chunks, preferring a model that differs from the first chunk.

        For Azure Model Router, the first chunk may have the request model (e.g., 'azure-model-router')
        while subsequent chunks have the actual model (e.g., 'gpt-4.1-nano-2025-04-14').
        This method finds the actual model for accurate cost calculation.
        """
        # Look for a model in chunks that differs from the first chunk's model
        for chunk in chunks:
            chunk_model = chunk.get("model")
            if chunk_model and chunk_model != first_chunk_model:
                return chunk_model
        # Fall back to first chunk's model if no different model found
        return first_chunk_model

    @staticmethod
    def _get_service_tier_from_chunks(chunks: Sequence["_BaseChunk"]) -> str | None:
        return next(
            (tier for chunk in reversed(chunks) if isinstance(tier := chunk.get("service_tier"), str) and tier),
            None,
        )

    def build_base_response(self, chunks: Sequence["_BaseChunk"]) -> ModelResponse:
        chunk = self.first_chunk
        id: Final = ChunkProcessor._get_chunk_id(chunks)
        object: Final = chunk["object"]
        created: Final = chunk["created"]
        first_chunk_model: Final = chunk["model"]
        # Get the actual model - for Azure Model Router, this finds the real model from later chunks
        model: Final = ChunkProcessor._get_model_from_chunks(chunks, first_chunk_model)
        system_fingerprint: Final = chunk.get("system_fingerprint", None)
        service_tier: Final = ChunkProcessor._get_service_tier_from_chunks(chunks)

        role: Final = ChunkProcessor._get_role_from_chunks(chunks)
        finish_reason = "stop"
        for chunk in chunks:
            if "choices" in chunk and len(chunk["choices"]) > 0:
                chunk_finish_reason = None
                if hasattr(chunk["choices"][0], "finish_reason"):
                    chunk_finish_reason = chunk["choices"][0].finish_reason
                elif "finish_reason" in chunk["choices"][0]:
                    chunk_finish_reason = chunk["choices"][0]["finish_reason"]
                if chunk_finish_reason is not None:
                    finish_reason = chunk_finish_reason

        # Initialize the response dictionary
        response = ModelResponse(
            **{
                "id": id,
                "object": object,
                "created": created,
                "model": model,
                "system_fingerprint": system_fingerprint,
                **(
                    {"provider_specific_fields": chunks[0].get("provider_specific_fields")}
                    if system_fingerprint == "fp_ollama"
                    else {}
                ),
                **(
                    MappingProxyType({"service_tier": service_tier})
                    if service_tier is not None
                    else MappingProxyType({})
                ),
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": role, "content": ""},
                        "finish_reason": finish_reason,
                    }
                ],
                "usage": {
                    "prompt_tokens": 0,  # Modify as needed
                    "completion_tokens": 0,  # Modify as needed
                    "total_tokens": 0,  # Modify as needed
                },
            }
        )

        response = self.update_model_response_with_hidden_params(model_response=response, chunk=chunk)
        provider_response_model: Final = self._get_provider_response_model(
            chunks,
            first_chunk_model,
        )
        if provider_response_model is not None:
            response._hidden_params = dict(  # pyright: ignore[reportPrivateUsage]  # ModelResponse exposes no public hidden-params setter
                response._hidden_params,  # pyright: ignore[reportPrivateUsage]  # ModelResponse exposes no public hidden-params getter
                provider_response_model=provider_response_model,
            )
        return response

    def get_combined_tool_content(
        self, tool_call_chunks: Sequence["_ToolCallChunk"]
    ) -> list[ChatCompletionMessageToolCall | ChatCompletionMessageCustomToolCall]:  # mutable-ok: pydantic list field
        accumulator: Final = StreamAccumulator()
        for chunk in tool_call_chunks:
            accumulator.observe(chunk)
        return accumulator.tool_calls()

    def get_combined_function_call_content(self, function_call_chunks: Sequence["_FunctionCallChunk"]) -> FunctionCall:
        accumulator: Final = StreamAccumulator()
        for chunk in function_call_chunks:
            accumulator.observe(chunk)
        return accumulator.function_call()

    def get_combined_content(
        self, chunks: Sequence["_ContentChunk"], delta_key: str = "content"
    ) -> ChatCompletionAssistantContentValue:
        accumulator: Final = StreamAccumulator()
        for chunk in chunks:
            accumulator.observe(chunk)
        if delta_key == "content":
            return accumulator.content_text()
        if delta_key == "reasoning_content":
            return accumulator.reasoning_content_text()
        return _combined_delta_text(chunks, delta_key)

    def get_combined_thinking_content(
        self, chunks: Sequence["_ThinkingChunk"]
    ) -> list[ChatCompletionThinkingBlock | ChatCompletionRedactedThinkingBlock] | None:  # mutable-ok: pydantic list
        accumulator: Final = StreamAccumulator()
        for chunk in chunks:
            accumulator.observe(chunk)
        return accumulator.thinking_blocks()

    def get_combined_reasoning_content(self, chunks: Sequence["_ContentChunk"]) -> ChatCompletionAssistantContentValue:
        return self.get_combined_content(chunks, delta_key="reasoning_content")

    def get_combined_audio_content(self, chunks: Sequence["_AudioChunk"]) -> ChatCompletionAudioResponse:
        accumulator: Final = StreamAccumulator()
        for chunk in chunks:
            accumulator.observe(chunk)
        return accumulator.audio()

    @staticmethod
    def finish_reason_of_choice(choice: object) -> str | None:
        match choice:
            case StreamingChoices(finish_reason=reason) | Choices(finish_reason=reason):
                return reason
            case {"finish_reason": str() as reason}:
                return reason
            case _:
                return None

    @staticmethod
    def chunk_choices(chunk: object) -> Sequence[object]:
        if isinstance(chunk, dict):
            return chunk.get("choices", ())
        return getattr(chunk, "choices", ())

    @staticmethod
    def saw_finish_reason(chunks: Sequence[object]) -> bool:
        return any(
            ChunkProcessor.finish_reason_of_choice(choice) is not None
            for chunk in chunks
            for choice in ChunkProcessor.chunk_choices(chunk)
        )

    @staticmethod
    def usage_chunk_calculation_helper(usage_chunk: Usage) -> "_UsageSummary":
        prompt_tokens = 0
        completion_tokens = 0
        ## anthropic prompt caching information ##
        cache_creation_input_tokens: int | None = None
        cache_read_input_tokens: int | None = None
        completion_tokens_details: CompletionTokensDetails | None = None
        prompt_tokens_details: PromptTokensDetailsWrapper | None = None
        cost: float | None = None

        if "prompt_tokens" in usage_chunk:
            prompt_tokens = usage_chunk.get("prompt_tokens", 0) or 0
        if "completion_tokens" in usage_chunk:
            completion_tokens = usage_chunk.get("completion_tokens", 0) or 0
        if "cache_creation_input_tokens" in usage_chunk:
            cache_creation_input_tokens = usage_chunk.get("cache_creation_input_tokens")
        if "cache_read_input_tokens" in usage_chunk:
            cache_read_input_tokens = usage_chunk.get("cache_read_input_tokens")
        if "cost" in usage_chunk:
            cost = usage_chunk.get("cost")
        if hasattr(usage_chunk, "completion_tokens_details"):
            if isinstance(usage_chunk.completion_tokens_details, dict):
                completion_tokens_details = CompletionTokensDetails(**usage_chunk.completion_tokens_details)
            elif isinstance(usage_chunk.completion_tokens_details, CompletionTokensDetails):
                completion_tokens_details = usage_chunk.completion_tokens_details
        if hasattr(usage_chunk, "prompt_tokens_details"):
            if isinstance(usage_chunk.prompt_tokens_details, dict):
                prompt_tokens_details = PromptTokensDetailsWrapper(**usage_chunk.prompt_tokens_details)
            elif isinstance(usage_chunk.prompt_tokens_details, PromptTokensDetailsWrapper):
                prompt_tokens_details = usage_chunk.prompt_tokens_details

        return {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "cache_creation_input_tokens": cache_creation_input_tokens,
            "cache_read_input_tokens": cache_read_input_tokens,
            "completion_tokens_details": completion_tokens_details,
            "prompt_tokens_details": prompt_tokens_details,
            "cost": cost,
        }

    @staticmethod
    def count_reasoning_tokens(response: ModelResponse) -> int | None:
        reasoning_tokens: int | None = None
        for choice in response.choices:
            if (
                hasattr(cast(Choices, choice).message, "reasoning_content")
                and cast(Choices, choice).message.reasoning_content
            ):
                if reasoning_tokens is None:
                    reasoning_tokens = 0
                reasoning_tokens += token_counter(
                    text=cast(Choices, choice).message.reasoning_content,
                    count_response_tokens=True,
                )

        return reasoning_tokens

    @staticmethod
    def extract_usage_chunk(chunk: object) -> Usage | None:
        usage_chunk: object = None
        chunk_mapping: Final = as_str_mapping(chunk)
        if chunk_mapping is not None:
            usage_chunk = chunk_mapping.get("usage")
        elif hasattr(chunk, "usage"):
            usage_chunk = getattr(chunk, "usage", None)
        elif (isinstance(chunk, ModelResponse) or isinstance(chunk, ModelResponseStream)) and hasattr(
            chunk, "_hidden_params"
        ):
            hidden_params: Final = as_str_mapping(getattr(chunk, "hidden_params", None))
            usage_chunk = hidden_params.get("usage") if hidden_params is not None else None

        if isinstance(usage_chunk, Mapping):
            usage_mapping: Final = as_str_mapping(usage_chunk)
            if usage_mapping is not None:
                return Usage(**usage_mapping)  # pyright: ignore[reportArgumentType]  # provider fields validated by Usage
        if isinstance(usage_chunk, UnreportedUsage):
            return None
        if usage_chunk is None or isinstance(usage_chunk, Usage):
            return usage_chunk
        if isinstance(usage_chunk, BaseModel):
            return Usage(**usage_chunk.model_dump())
        return None

    @staticmethod
    def streamed_anthropic_message_start(chunk: object) -> bool:
        hidden_params: Final = object_mapping(
            chunk.get("_hidden_params") if isinstance(chunk, dict) else getattr(chunk, "_hidden_params", None)
        )
        return _hidden_marks_anthropic_stream(hidden_params)

    def _calculate_usage_per_chunk(
        self,
        chunks: Sequence["_UsageBearingChunk | ModelResponse"],
    ) -> "UsagePerChunk":
        accumulator: Final = StreamAccumulator()
        for chunk in chunks:
            accumulator.observe(chunk)
        return accumulator.usage_per_chunk()

    def calculate_usage(
        self,
        chunks: Sequence["_UsageBearingChunk | ModelResponse"],
        model: str,
        completion_output: str,
        messages: Sequence[object] | None = None,
        reasoning_tokens: int | None = None,
        count_prompt_tokens: Callable[[], int] | None = None,
    ) -> Usage:
        calculated_usage_per_chunk: Final = self._calculate_usage_per_chunk(chunks=chunks)
        return _build_usage(
            calculated_usage_per_chunk=calculated_usage_per_chunk,
            model=model,
            completion_output=completion_output,
            messages=messages,
            reasoning_tokens=reasoning_tokens,
            count_prompt_tokens=count_prompt_tokens,
        )


def _count_text_prompt_tokens(model: object, messages: Sequence[object] | None) -> int:
    try:
        return token_counter(model=cast(str, model), messages=messages)  # cast-ok: stream model is str
    except Exception:  # noqa: BLE001  # token_counter failure must fall back to zero
        print_verbose("token_counter failed, assuming prompt tokens is 0")
        return 0


def _build_usage(
    *,
    calculated_usage_per_chunk: "UsagePerChunk",
    model: str,
    completion_output: str,
    messages: Sequence[object] | None = None,
    reasoning_tokens: int | None = None,
    count_prompt_tokens: Callable[[], int] | None = None,
) -> Usage:
    returned_usage: Final = Usage()
    prompt_tokens: Final = calculated_usage_per_chunk["prompt_tokens"]
    completion_tokens: Final = calculated_usage_per_chunk["completion_tokens"]
    cache_creation_input_tokens: Final[int | None] = calculated_usage_per_chunk["cache_creation_input_tokens"]
    cache_read_input_tokens: Final[int | None] = calculated_usage_per_chunk["cache_read_input_tokens"]
    server_tool_use: Final[ServerToolUse | None] = calculated_usage_per_chunk["server_tool_use"]
    web_search_requests: Final[int | None] = calculated_usage_per_chunk["web_search_requests"]
    google_maps_grounding_requests: Final[int | None] = calculated_usage_per_chunk["google_maps_grounding_requests"]
    completion_tokens_details: Final[CompletionTokensDetails | None] = calculated_usage_per_chunk[
        "completion_tokens_details"
    ]
    prompt_tokens_details: PromptTokensDetailsWrapper | None = calculated_usage_per_chunk["prompt_tokens_details"]
    cost: Final[float | None] = calculated_usage_per_chunk["cost"]

    try:
        returned_usage.prompt_tokens = (
            prompt_tokens
            if prompt_tokens is not None
            else (count_prompt_tokens() if count_prompt_tokens else token_counter(model=model, messages=messages))
        )
    except Exception:
        print_verbose("token_counter failed, assuming prompt tokens is 0")
        returned_usage.prompt_tokens = 0
    returned_usage.completion_tokens = (
        completion_tokens
        if completion_tokens is not None
        else (
            token_counter(
                model=model,
                text=completion_output,
                count_response_tokens=True,
            )
            + (reasoning_tokens or 0)
        )
    )
    returned_usage.total_tokens = returned_usage.prompt_tokens + returned_usage.completion_tokens

    if cache_creation_input_tokens is not None:
        setattr(returned_usage, "_cache_creation_input_tokens", cache_creation_input_tokens)  # noqa: B010  # dynamic cache field
        setattr(returned_usage, "cache_creation_input_tokens", cache_creation_input_tokens)  # noqa: B010  # dynamic cache field
    if cache_read_input_tokens is not None:
        setattr(returned_usage, "_cache_read_input_tokens", cache_read_input_tokens)  # noqa: B010  # dynamic cache field
        setattr(returned_usage, "cache_read_input_tokens", cache_read_input_tokens)  # noqa: B010  # dynamic cache field
    if completion_tokens_details is not None:
        if isinstance(completion_tokens_details, CompletionTokensDetails):
            returned_usage.completion_tokens_details = CompletionTokensDetailsWrapper.model_validate(
                completion_tokens_details.model_dump()
            )
        else:
            returned_usage.completion_tokens_details = completion_tokens_details

    if reasoning_tokens is not None:
        capped_reasoning_tokens: Final = min(max(0, reasoning_tokens), returned_usage.completion_tokens)
        if returned_usage.completion_tokens_details is None:
            returned_usage.completion_tokens_details = CompletionTokensDetailsWrapper(
                reasoning_tokens=capped_reasoning_tokens,
                text_tokens=returned_usage.completion_tokens - capped_reasoning_tokens,
            )
        elif (
            returned_usage.completion_tokens_details is not None
            and returned_usage.completion_tokens_details.reasoning_tokens is None
        ):
            returned_usage.completion_tokens_details.reasoning_tokens = capped_reasoning_tokens
            if returned_usage.completion_tokens_details.text_tokens is None:
                returned_usage.completion_tokens_details.text_tokens = (
                    returned_usage.completion_tokens - capped_reasoning_tokens
                )
    if prompt_tokens_details is not None:
        returned_usage.prompt_tokens_details = prompt_tokens_details

    if server_tool_use is not None:
        returned_usage.server_tool_use = server_tool_use
    returned_usage.prompt_tokens_details = apply_grounding_request_counts(
        returned_usage.prompt_tokens_details,
        web_search_requests,
        google_maps_grounding_requests,
    )

    if cost is not None:
        setattr(returned_usage, "cost", cost)  # noqa: B010  # dynamic provider pricing field

    provider_pricing_fields: Final = {
        field: value
        for field, value in (
            ("inference_geo", calculated_usage_per_chunk["inference_geo"]),
            ("speed", calculated_usage_per_chunk["speed"]),
        )
        if value is not None
    }

    return Usage(**returned_usage.model_dump(), **provider_pricing_fields)  # pyright: ignore[reportArgumentType]  # validated pricing fields


def concatenate_base64_list(base64_strings: list[str]) -> str:
    """
    Concatenates a list of base64-encoded strings.

    Args:
        base64_strings (List[str]): A list of base64 strings to concatenate.

    Returns:
        str: The concatenated result as a base64-encoded string.
    """
    # Decode each base64 string and collect the resulting bytes
    combined_bytes: Final = b"".join(base64.b64decode(b64_str) for b64_str in base64_strings)

    # Encode the concatenated bytes back to base64
    return base64.b64encode(combined_bytes).decode("utf-8")


def stream_chunk_builder_text_completion(
    chunks: list, messages: Sequence[object] | None = None
) -> TextCompletionResponse:
    id: Final = chunks[0]["id"]
    object: Final = chunks[0]["object"]
    created: Final = chunks[0]["created"]
    model: Final = chunks[0]["model"]
    system_fingerprint: Final = chunks[0].get("system_fingerprint", None)
    finish_reason: Final = chunks[-1]["choices"][0]["finish_reason"]
    logprobs: Final = chunks[-1]["choices"][0]["logprobs"]

    content_list: Final = []
    for chunk in chunks:
        choices = chunk["choices"]
        for choice in choices:
            if choice is not None and hasattr(choice, "text") and choice.get("text") is not None:
                _choice = choice.get("text")
                content_list.append(_choice)

    # Combine the "content" strings into a single string || combine the 'function' strings into a single string
    combined_content: Final = "".join(content_list)

    try:
        prompt_tokens = token_counter(model=model, messages=messages)
    except Exception:  # don't allow this failing to block a complete streaming response from being returned
        print_verbose("token_counter failed, assuming prompt tokens is 0")
        prompt_tokens = 0
    completion_tokens: Final = token_counter(
        model=model,
        text=combined_content,
        count_response_tokens=True,  # count_response_tokens is a Flag to tell token counter this is a response, No need to add extra tokens we do for input messages
    )

    response: Final = {
        "id": id,
        "object": object,
        "created": created,
        "model": model,
        "system_fingerprint": system_fingerprint,
        "choices": [
            {
                "text": combined_content,
                "index": 0,
                "logprobs": logprobs,
                "finish_reason": finish_reason,
            }
        ],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
    }
    return TextCompletionResponse(**response)


_CALCULATOR_PRICED_REPORTED_COST_PROVIDERS: Final = frozenset({LlmProviders.XAI.value})


def reported_cost_is_priced_by_calculator(logging_obj: Optional["Logging"]) -> bool:
    if logging_obj is None:
        return False
    provider: Final[object] = logging_obj.model_call_details.get("custom_llm_provider")
    return provider in _CALCULATOR_PRICED_REPORTED_COST_PROVIDERS


def _stream_builder_response_cost(response: ModelResponse, logging_obj: Optional["Logging"]) -> float | None:
    usage_cost: Final = getattr(getattr(response, "usage", None), "cost", None)
    if isinstance(usage_cost, (int, float)) and not reported_cost_is_priced_by_calculator(logging_obj):
        return float(usage_cost)
    if logging_obj is not None:
        return None
    provider_hint: Final = response._hidden_params.get(  # pyright: ignore[reportPrivateUsage]  # no public accessor
        "custom_llm_provider"
    )
    try:
        return litellm.completion_cost(completion_response=response, custom_llm_provider=provider_hint)
    except Exception:
        return _stream_builder_model_map_cost(response)


def _joined_streamed_citations(streamed_citations: "tuple[object, ...]") -> "list[object]":
    if all(isinstance(citation, list) for citation in streamed_citations):
        return list(streamed_citations)
    return [list(streamed_citations)]


def _stream_builder_model_map_cost(response: ModelResponse) -> float | None:
    model_name: Final = response.model
    usage: Final = getattr(response, "usage", None)
    if not model_name or not isinstance(usage, Usage):
        return None
    try:
        prompt_cost, completion_tokens_cost = litellm.cost_per_token(model=model_name, usage_object=usage)
        return prompt_cost + completion_tokens_cost
    except Exception:  # noqa: BLE001  # cost_per_token raises bare Exception for unpriceable models
        return None


def _set_hidden_response_cost(response: ModelResponse, response_cost: float) -> None:
    hidden_params: Final = response._hidden_params  # pyright: ignore[reportPrivateUsage]  # no public accessor
    hidden_params["response_cost"] = response_cost


def _set_stream_builder_response_cost(response: ModelResponse, logging_obj: Optional["Logging"]) -> None:
    response_cost: Final = _stream_builder_response_cost(response, logging_obj)
    if response_cost is None:
        return
    _set_hidden_response_cost(response, response_cost)


def _stamp_streaming_usage_cost(usage: Usage, response: ModelResponse, logging_obj: Optional["Logging"]) -> None:
    if logging_obj is None:
        return
    if isinstance(getattr(usage, "cost", None), (int, float)):
        return
    computed_cost: Final = logging_obj.response_cost_calculator(result=response)
    if not isinstance(computed_cost, (int, float)) or computed_cost <= 0:
        return
    setattr(usage, "cost", computed_cost)
    _set_hidden_response_cost(response, float(computed_cost))


_NON_TEXT_DELTA_FIELDS: Final = (
    "tool_calls",
    "function_call",
    "reasoning_content",
    "reasoning_items",
    "thinking_blocks",
    "annotations",
    "audio",
    "images",
    "provider_specific_fields",
)


def _delta_carries_more_than_text(delta: object) -> bool:
    return any(_field_of(delta, field, None) is not None for field in _NON_TEXT_DELTA_FIELDS)


def _delta_is_text_only(delta: object) -> bool:
    if isinstance(delta, BaseModel):
        declared: Final = as_str_mapping(getattr(delta, "__dict__", None))
        if declared is not None and any(declared.get(field) is not None for field in _NON_TEXT_DELTA_FIELDS):
            return False
        extra: Final = as_str_mapping(getattr(delta, "__pydantic_extra__", None))
        return extra is None or not any(extra.get(field) is not None for field in _NON_TEXT_DELTA_FIELDS)
    delta_mapping: Final = as_str_mapping(delta)
    if delta_mapping is not None:
        return all(field not in delta_mapping or delta_mapping.get(field) is None for field in _NON_TEXT_DELTA_FIELDS)
    return False


def _chunk_lacks_vertex_metadata(chunk: object) -> bool:
    extra: Final = as_str_mapping(getattr(chunk, "__pydantic_extra__", None))
    if extra is not None and any(field in extra for field in VERTEX_AI_PROVIDER_METADATA_FIELDS):
        return False
    chunk_mapping: Final = as_str_mapping(chunk)
    if chunk_mapping is not None:
        if any(field in chunk_mapping for field in VERTEX_AI_PROVIDER_METADATA_FIELDS):
            return False
        model_extra: Final = as_str_mapping(chunk_mapping.get("model_extra"))
        if model_extra is not None and any(field in model_extra for field in VERTEX_AI_PROVIDER_METADATA_FIELDS):
            return False
    hidden: Final = as_str_mapping(_chunk_hidden_params(chunk))
    return hidden is None or not any(field in hidden for field in VERTEX_AI_PROVIDER_METADATA_FIELDS)


def _hidden_marks_anthropic_stream(hidden: Mapping[str, object] | None) -> bool:
    return hidden is not None and (
        hidden.get("custom_llm_provider") == "anthropic" or hidden.get("anthropic_message_start") is True
    )


_NO_TRACE_FIELDS: Final[Mapping[str, object]] = MappingProxyType({})


def _bedrock_trace_fields(chunk: object) -> Mapping[str, object]:
    as_mapping: Final = as_str_mapping(chunk)
    raw: Final = (
        as_mapping.get("provider_specific_fields")
        if as_mapping is not None
        else _field_of(chunk, "provider_specific_fields", None)
    )
    fields: Final = as_str_mapping(raw)
    if not fields:
        return _NO_TRACE_FIELDS
    return {field: fields[field] for field in BEDROCK_TRACE_FIELDS if field in fields}


def stream_chunk_builder(
    chunks: list,
    messages: Sequence[object] | None = None,
    start_time=None,
    end_time=None,
    logging_obj: Optional["Logging"] = None,
    count_prompt_tokens: Callable[[], int] | None = None,
) -> ModelResponse | TextCompletionResponse | None:
    try:
        if chunks is None:
            raise litellm.APIError(
                status_code=500,
                message="Error building chunks for logging/streaming usage calculation",
                llm_provider="",
                model="",
            )
        if not chunks:
            return None

        processor: Final = ChunkProcessor(chunks, messages)
        sorted_chunks: Final = processor.chunks

        if len(sorted_chunks) == 0:
            return None
        first_chunk_with_choices: Final = next((c for c in sorted_chunks if c.get("choices")), None)
        if first_chunk_with_choices is not None and isinstance(
            first_chunk_with_choices["choices"][0], litellm.utils.TextChoices
        ):
            return stream_chunk_builder_text_completion(chunks=sorted_chunks, messages=messages)

        accumulator: Final = StreamAccumulator()
        for chunk in sorted_chunks:
            accumulator.observe(chunk)
        return accumulator.build(
            messages=messages,
            logging_obj=logging_obj,
            count_prompt_tokens=count_prompt_tokens,
        )
    except Exception as e:
        verbose_logger.exception("litellm.main.py::stream_chunk_builder() - Exception occurred - %s", e)
        raise litellm.APIError(
            status_code=500,
            message="Error building chunks for logging/streaming usage calculation",
            llm_provider="",
            model="",
        )
