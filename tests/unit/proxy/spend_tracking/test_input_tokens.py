"""Tests for input-token counting shared across the reservation path's models."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import Final

import pytest

from litellm.proxy.spend_tracking.input_tokens import (
    TOKENIZE_OFF_EVENT_LOOP_MIN_CHARS,
    count_input_tokens,
    count_input_tokens_for_model,
)

CL100K_MODEL: Final = "gpt-4"


@pytest.mark.asyncio
async def test_large_input_is_still_counted() -> None:
    request_body: Final = {
        "model": CL100K_MODEL,
        "messages": [{"role": "user", "content": "x" * (TOKENIZE_OFF_EVENT_LOOP_MIN_CHARS + 1)}],
    }

    counts: Final = await count_input_tokens(request_body=request_body, raw_body=None, models=(CL100K_MODEL,))

    assert counts[CL100K_MODEL] == count_input_tokens_for_model(request_body=request_body, model=CL100K_MODEL)
    assert isinstance(counts, MappingProxyType)


@pytest.mark.asyncio
async def test_large_input_concurrency_is_bounded_by_token_offload_limiter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from litellm.constants import TOKEN_COUNTER_MAX_CONCURRENT_COUNTS
    from litellm.proxy.spend_tracking import input_tokens as input_tokens_module

    request_body: Final = {
        "model": CL100K_MODEL,
        "messages": [{"role": "user", "content": "x" * (TOKENIZE_OFF_EVENT_LOOP_MIN_CHARS + 1)}],
    }
    raw_body: Final = b"x" * (TOKENIZE_OFF_EVENT_LOOP_MIN_CHARS + 1)
    active = 0
    peak = 0
    lock = threading.Lock()

    def slow_count(*, request_body: Mapping[str, object], models: Sequence[str]) -> MappingProxyType[str, int]:
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.05)
        with lock:
            active -= 1
        return MappingProxyType({model: 1 for model in models})

    monkeypatch.setattr(input_tokens_module, "rust_tokenizer", lambda model: None)
    monkeypatch.setattr(input_tokens_module, "_count_input_tokens_for_models", slow_count)
    burst: Final = TOKEN_COUNTER_MAX_CONCURRENT_COUNTS * 2
    results: Final = await asyncio.gather(
        *(
            input_tokens_module.count_input_tokens(request_body=request_body, raw_body=raw_body, models=(CL100K_MODEL,))
            for _ in range(burst)
        )
    )

    assert all(counts[CL100K_MODEL] == 1 for counts in results)
    assert 1 < peak <= TOKEN_COUNTER_MAX_CONCURRENT_COUNTS


@pytest.mark.asyncio
async def test_raw_body_size_determines_whether_counting_is_offloaded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from litellm.proxy.spend_tracking import input_tokens as input_tokens_module

    request_body: Final = {
        "model": CL100K_MODEL,
        "messages": [{"role": "user", "content": "x" * (TOKENIZE_OFF_EVENT_LOOP_MIN_CHARS + 1)}],
    }

    def fail_offload(function: object) -> object:
        raise AssertionError("small raw body should be counted inline")

    monkeypatch.setattr(input_tokens_module, "rust_tokenizer", lambda model: None)
    monkeypatch.setattr(
        input_tokens_module,
        "_count_input_tokens_for_models",
        lambda *, request_body, models: MappingProxyType({model: 1 for model in models}),
    )
    monkeypatch.setattr(input_tokens_module, "offload_token_count", fail_offload)

    counts: Final = await count_input_tokens(request_body=request_body, raw_body=b"{}", models=(CL100K_MODEL,))

    assert counts[CL100K_MODEL] == 1


@pytest.mark.asyncio
async def test_large_raw_body_offloads_counting_even_when_the_parsed_body_is_small(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from litellm.proxy.spend_tracking import input_tokens as input_tokens_module

    request_body: Final = {"model": CL100K_MODEL, "messages": [{"role": "user", "content": "hi"}]}

    def count_inline(*, request_body: Mapping[str, object], models: Sequence[str]) -> MappingProxyType[str, int]:
        raise AssertionError("large raw body should be counted off the event loop")

    def offload(function: object) -> object:
        async def counted(*, request_body: Mapping[str, object], models: Sequence[str]) -> MappingProxyType[str, int]:
            return MappingProxyType({model: 1 for model in models})

        return counted

    monkeypatch.setattr(input_tokens_module, "rust_tokenizer", lambda model: None)
    monkeypatch.setattr(input_tokens_module, "_count_input_tokens_for_models", count_inline)
    monkeypatch.setattr(input_tokens_module, "offload_token_count", offload)

    counts: Final = await count_input_tokens(
        request_body=request_body,
        raw_body=b"x" * (TOKENIZE_OFF_EVENT_LOOP_MIN_CHARS + 1),
        models=(CL100K_MODEL,),
    )

    assert counts[CL100K_MODEL] == 1
