from collections.abc import AsyncIterator, Mapping, Sequence
from types import MappingProxyType
from typing import TYPE_CHECKING, Final, cast

import litellm
from litellm._logging import verbose_logger
from litellm.caching.caching import record_cache_write_skip
from litellm.caching.caching_handler import create_cache_write_task, is_response_without_output
from litellm.llms.anthropic.pass_through.messages.streaming_iterator import (
    AnthropicMessagesStreamingResponse,
    BaseAnthropicMessagesStreamingIterator,
    aclose_if_supported,
    inner_litellm_logging_obj,
    is_message_stop_chunk,
    is_provider_error_chunk,
)
from litellm.responses.streaming_iterator import partial_responses_incomplete_event_on_disconnect
from litellm.types.caching import CACHED_STREAM_EVENTS_KEY

if TYPE_CHECKING:
    from litellm.caching.caching_handler import LLMCachingHandler
    from litellm.litellm_core_utils.litellm_logging import Logging as LiteLLMLoggingObj
    from litellm.types.llms.openai import AllMessageValues, ResponseIncompleteEvent
    from litellm.types.utils import ModelResponseStream

_EMPTY_MAPPING: Final[Mapping[str, object]] = MappingProxyType({})


def _decode(chunk: bytes | str) -> str:
    return chunk.decode("utf-8") if isinstance(chunk, bytes) else chunk


class AnthropicMessagesStreamCacheWriter:
    def __init__(
        self,
        stream: AsyncIterator[bytes | str],
        caching_handler: "LLMCachingHandler",
    ) -> None:
        self.stream = stream
        self.caching_handler = caching_handler
        self._collected_stream: bytearray = bytearray()
        self._collected_events: list[str] = []
        self._collected_byte_size: int = 0
        self._buffer_limit_exceeded: bool = False
        self._saw_message_stop: bool = False
        self._saw_provider_error: bool = False
        self._decode_error: UnicodeDecodeError | None = None
        self.persisted = False
        self._hidden_params: dict[str, object] = dict(  # mutable-ok: callers stamp cache_key in here
            stream.hidden_params if isinstance(stream, AnthropicMessagesStreamingResponse) else _EMPTY_MAPPING
        )

    @property
    def has_buffered_provider_output(self) -> bool:
        return getattr(self.stream, "has_buffered_provider_output", False) is True

    @property
    def litellm_logging_obj(self) -> "LiteLLMLoggingObj | None":
        return inner_litellm_logging_obj(self.stream)

    @property
    def chunks(self) -> "list[ModelResponseStream] | None":
        return cast(  # cast-ok: chunks is a list of ModelResponseStream on the inner stream
            "list[ModelResponseStream] | None", getattr(self.stream, "chunks", None)
        )

    @property
    def messages(self) -> "list[AllMessageValues] | None":
        return cast(  # cast-ok: messages is a list of AllMessageValues on the inner stream
            "list[AllMessageValues] | None", getattr(self.stream, "messages", None)
        )

    @property
    def model(self) -> str | None:
        return cast(  # cast-ok: model is a str on the inner stream
            "str | None", getattr(self.stream, "model", None)
        )

    def partial_response_on_disconnect(self) -> "ResponseIncompleteEvent | None":
        return partial_responses_incomplete_event_on_disconnect(self.stream)

    def __aiter__(self) -> "AnthropicMessagesStreamCacheWriter":
        return self

    async def __anext__(self) -> bytes | str:
        try:
            chunk: Final = await self.stream.__anext__()
        except StopAsyncIteration:
            self._persist()
            raise
        chunk_bytes: Final = chunk.encode("utf-8") if isinstance(chunk, str) else bytes(chunk)
        if not self._buffer_limit_exceeded:
            max_response_bytes: Final = getattr(litellm.cache, "max_response_bytes", None)
            if max_response_bytes is not None and self._collected_byte_size + len(chunk_bytes) > max_response_bytes:
                self._buffer_limit_exceeded = True
                self._collected_stream.clear()
                self._collected_events.clear()
                self._collected_byte_size = 0
                self._saw_message_stop = False
                self._saw_provider_error = False
                self._decode_error = None
            else:
                self._collected_byte_size += len(chunk_bytes)
                self._buffer_stream_bytes(chunk_bytes)
        return chunk

    async def aclose(self) -> None:
        try:
            await aclose_if_supported(self.stream)
        finally:
            if not self.persisted:
                self._collected_stream.clear()
                self._collected_events.clear()

    def _buffer_stream_bytes(self, chunk_bytes: bytes) -> None:
        self._collected_stream.extend(chunk_bytes)
        while (boundary := self._collected_stream.find(b"\n\n")) != -1:
            frame = bytes(self._collected_stream[: boundary + 2])
            del self._collected_stream[: boundary + 2]
            self._observe_stream_frame(frame)

    def _observe_stream_frame(self, frame: bytes) -> None:
        if b"message_stop" in frame and is_message_stop_chunk(frame):
            self._saw_message_stop = True
        if b"error" in frame and is_provider_error_chunk(frame):
            self._saw_provider_error = True
        if self._decode_error is not None:
            return
        try:
            self._collected_events.append(frame.decode("utf-8"))
        except UnicodeDecodeError as e:
            self._decode_error = e

    def _flush_pending_frame(self) -> None:
        if not self._collected_stream:
            return
        frame: Final = bytes(self._collected_stream)
        self._collected_stream.clear()
        self._observe_stream_frame(frame)

    def _persist(self) -> None:
        cache: Final = litellm.cache
        if self.persisted or cache is None:
            return
        self._flush_pending_frame()
        if not self._buffer_limit_exceeded and (not self._saw_message_stop or self._saw_provider_error):
            self._collected_events.clear()
            return
        self.persisted = True

        if not self.caching_handler.should_store_result_in_cache(
            original_function=self.caching_handler.original_function,
            kwargs=self.caching_handler.request_kwargs,
        ):
            self._collected_events.clear()
            return
        if self._buffer_limit_exceeded:
            self._collected_events.clear()
            record_cache_write_skip("max_response_bytes")
            verbose_logger.debug("LiteLLM Cache: skipping response larger than max_response_bytes")
            return
        if self._decode_error is not None:
            self._collected_events.clear()
            verbose_logger.exception("Anthropic Messages stream cache write failed: %s", self._decode_error)
            return
        preset_cache_key: Final = self.caching_handler.preset_cache_key
        cache_key_override: Final[Mapping[str, object]] = (
            MappingProxyType({"cache_key": preset_cache_key}) if preset_cache_key is not None else _EMPTY_MAPPING
        )
        request_kwargs: Final[Mapping[str, object]] = MappingProxyType(
            {**self.caching_handler.request_kwargs, **cache_key_override}
        )

        events: Final = tuple(self._collected_events)
        self._collected_events.clear()
        cached_payload: Final = {CACHED_STREAM_EVENTS_KEY: events}
        if is_response_without_output(cached_payload):
            verbose_logger.debug("LiteLLM Cache: not caching a stream with no content blocks")
            return
        dual_cache: Final = self.caching_handler.dual_cache

        async def _write() -> None:
            try:
                await cache.async_add_cache(cached_payload, dynamic_cache_object=dual_cache, **request_kwargs)
            except Exception as e:  # noqa: BLE001  # a cache write must never surface as a client-visible stream error
                verbose_logger.exception("Anthropic Messages stream cache write failed: %s", e)

        create_cache_write_task(_write)


class CachedAnthropicMessagesStreamIterator(BaseAnthropicMessagesStreamingIterator):
    def __init__(
        self,
        events: Sequence[str],
        litellm_logging_obj: "LiteLLMLoggingObj",
        request_body: Mapping[str, object],
    ) -> None:
        body: Final = dict(request_body)
        super().__init__(litellm_logging_obj=litellm_logging_obj, request_body=body)
        self.chunks: Final[tuple[bytes, ...]] = tuple(event.encode("utf-8") for event in events)
        self.current_index = 0
        self.logged = False
        self._hidden_params: dict[str, object] = {"cache_hit": True}  # mutable-ok: callers stamp cache_key in here
        litellm_logging_obj.model_call_details["cache_hit"] = True

    def __aiter__(self) -> "CachedAnthropicMessagesStreamIterator":
        return self

    async def __anext__(self) -> bytes:
        if self.current_index >= len(self.chunks):
            if not self.logged:
                self.logged = True
                chunks: Final = list(self.chunks)
                await self._handle_streaming_logging(chunks)
            raise StopAsyncIteration
        chunk: Final = self.chunks[self.current_index]
        self.current_index += 1
        return chunk


def get_cached_stream_events(cached_result: Mapping[str, object]) -> tuple[str, ...] | None:
    events: Final = cached_result.get(CACHED_STREAM_EVENTS_KEY)
    if isinstance(events, (list, tuple)):
        return tuple(_decode(event) for event in events if isinstance(event, (bytes, str)))
    return None


def convert_cached_anthropic_messages_result(
    cached_result: Mapping[str, object],
    logging_obj: "LiteLLMLoggingObj",
    kwargs: Mapping[str, object],
) -> Mapping[str, object] | CachedAnthropicMessagesStreamIterator:
    events: Final = get_cached_stream_events(cached_result)
    if events is None:
        return cached_result
    return CachedAnthropicMessagesStreamIterator(
        events=events,
        litellm_logging_obj=logging_obj,
        request_body=kwargs,
    )
