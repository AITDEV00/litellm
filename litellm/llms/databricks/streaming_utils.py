import json
from collections.abc import AsyncIterator, Iterator
from typing import Final

import litellm
from litellm import verbose_logger
from litellm.llms.base_llm.base_model_iterator import raise_on_upstream_abort
from litellm.llms.custom_httpx.sse_lines import is_sse_payload_line
from litellm.types.llms.openai import ChatCompletionUsageBlock
from litellm.types.utils import GenericStreamingChunk, ModelResponseStream, Usage


def _usage_block(usage: Usage) -> ChatCompletionUsageBlock:
    return ChatCompletionUsageBlock(
        prompt_tokens=usage.prompt_tokens or 0,
        completion_tokens=usage.completion_tokens or 0,
        total_tokens=usage.total_tokens or 0,
        prompt_tokens_details=usage.prompt_tokens_details.model_dump() if usage.prompt_tokens_details else None,
        completion_tokens_details=(
            usage.completion_tokens_details.model_dump() if usage.completion_tokens_details else None
        ),
    )


class ModelResponseIterator:
    def __init__(self, streaming_response: Iterator[str] | AsyncIterator[str] | None, sync_stream: bool):
        if (
            sync_stream
            and isinstance(streaming_response, AsyncIterator)
            and not isinstance(streaming_response, Iterator)
        ):
            raise TypeError(
                "sync_stream=True needs a sync streaming_response; pass sync_stream=False for async streams"
            )
        self.streaming_response = streaming_response
        self.response_iterator: Iterator[str] | None = None
        self.async_response_iterator: AsyncIterator[str] | None = None

    def chunk_parser(self, chunk: dict[str, object]) -> GenericStreamingChunk | ModelResponseStream:
        processed_chunk: Final[ModelResponseStream] = ModelResponseStream(
            **chunk  # pyright: ignore[reportArgumentType]  # OpenAIObject.__init__ takes untyped kwargs and normalizes each field
        )

        # Usage-only final chunk (OpenAI ``stream_options.include_usage``)
        # arrives with an empty ``choices`` list — return usage without
        # indexing ``choices[0]``.
        if len(processed_chunk.choices) == 0:
            final_usage: Final[Usage | None] = getattr(processed_chunk, "usage", None)
            return GenericStreamingChunk(
                text="",
                tool_use=None,
                is_finished=False,
                finish_reason="",
                usage=_usage_block(final_usage) if final_usage is not None else None,
                index=0,
            )

        # Choice-carrying chunks keep their full parsed shape. Collapsing
        # them into GenericStreamingChunk drops every non-text delta field
        # the upstream sent (reasoning_content on openai_like routes to
        # reasoning-capable backends being the live casualty), while
        # chunk_creator already handles ModelResponseStream natively.
        return processed_chunk

    def _require_sync_iterator(self) -> Iterator[str]:
        if not isinstance(self.streaming_response, Iterator):
            raise TypeError(
                f"sync iteration needs a sync streaming_response, got {type(self.streaming_response).__name__}"
            )
        return self.streaming_response

    # Sync iterator
    def __iter__(self) -> "ModelResponseIterator":
        return self

    def __next__(self) -> GenericStreamingChunk | ModelResponseStream:
        if self.response_iterator is None:
            self.response_iterator = self._require_sync_iterator()
        chunk: Final = self._next_sse_data()
        try:
            json_chunk: Final[dict[str, object]] = json.loads(chunk)  # pyright: ignore[reportAny]  # json.loads returns Any
            raise_on_upstream_abort(json_chunk)
            return self.chunk_parser(chunk=json_chunk)
        except ValueError as e:
            verbose_logger.debug(
                "Error parsing chunk: %s,\nReceived chunk: %s. Defaulting to empty chunk here.", e, chunk
            )
            return _empty_generic_chunk()

    def _next_sse_data(self) -> str:
        if self.response_iterator is None:
            raise StopIteration
        try:
            for raw_chunk in self.response_iterator:
                if sse_data := _sse_data(raw_chunk):
                    return sse_data
        except ValueError as e:
            raise RuntimeError(f"Error receiving chunk from stream: {e}") from e
        raise StopIteration

    def _require_async_iterator(self) -> AsyncIterator[str]:
        if not isinstance(self.streaming_response, AsyncIterator):
            raise TypeError(
                f"async iteration needs an async streaming_response, got {type(self.streaming_response).__name__}"
            )
        return self.streaming_response

    # Async iterator
    def __aiter__(self) -> "ModelResponseIterator":
        return self

    async def __anext__(self) -> GenericStreamingChunk | ModelResponseStream:
        if self.async_response_iterator is None:
            self.async_response_iterator = self._require_async_iterator().__aiter__()
        chunk: Final = await self._anext_sse_data()
        if chunk == "[DONE]":
            raise StopAsyncIteration
        try:
            json_chunk: Final[dict[str, object]] = json.loads(chunk)  # pyright: ignore[reportAny]  # json.loads returns Any
            raise_on_upstream_abort(json_chunk)
            return self.chunk_parser(chunk=json_chunk)
        except ValueError as e:
            verbose_logger.debug(
                "Error parsing chunk: %s,\nReceived chunk: %s. Defaulting to empty chunk here.", e, chunk
            )
            return _empty_generic_chunk()

    async def _anext_sse_data(self) -> str:
        if self.async_response_iterator is None:
            raise StopAsyncIteration
        try:
            async for raw_chunk in self.async_response_iterator:
                if sse_data := _sse_data(raw_chunk):
                    return sse_data
        except Exception as e:
            raise RuntimeError(f"Error receiving chunk from stream: {e}") from e
        raise StopAsyncIteration


def _sse_data(raw_chunk: str) -> str:
    if not is_sse_payload_line(raw_chunk):
        return ""
    return (litellm.CustomStreamWrapper.strip_sse_data_from_chunk(raw_chunk) or "").strip()


def _empty_generic_chunk() -> GenericStreamingChunk:
    return GenericStreamingChunk(
        text="",
        is_finished=False,
        finish_reason="",
        usage=None,
        index=0,
        tool_use=None,
    )
