"""Run declarative behavior specs from contracts/behaviors.yaml against a gateway."""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Final

import httpx

from .client import Gateway
from .manifest import behavior, model_name

WAIT_SECONDS: Final = 30.0
CHAT_PATH: Final = "/v1/chat/completions"
DECISION_ID_HEADER: Final = "x-switchyard-decision-id"
CALL_ID_HEADER: Final = "x-litellm-call-id"
MODEL_ID_HEADER: Final = "x-litellm-model-id"


@dataclass(frozen=True, slots=True)
class TurnResult:
    status: int
    headers: Mapping[str, str]
    body: object
    text: str
    raw_text: str


@dataclass(frozen=True, slots=True)
class BehaviorRun:
    model: str
    request: Mapping[str, object]
    turns: tuple[TurnResult, ...]
    spend_rows: tuple[Mapping[str, object] | None, ...]


def _scoped_key(gw: Gateway) -> str:
    if not gw.scoped_key:
        raise AssertionError("KEY not set: export a scoped llm_api key to run this check")
    return gw.scoped_key


def _render(text: str, *, marker: str, model: str) -> str:
    return text.replace("{marker}", marker).replace("{model}", model)


def _message_text(message: object) -> str:
    if not isinstance(message, Mapping):
        return ""
    parts = [
        value
        for key in ("content", "reasoning_content")
        if isinstance((value := message.get(key)), str) and value
    ]
    return "".join(parts)


def _chat_text(body: object) -> str:
    if not isinstance(body, Mapping):
        return ""
    choices = body.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    choice = choices[0]
    if not isinstance(choice, Mapping):
        return ""
    return _message_text(choice.get("message"))


def _stream_text(raw_text: str) -> str:
    parts: list[str] = []
    for line in raw_text.splitlines():
        if not line.startswith("data:"):
            continue
        payload = line.removeprefix("data:").strip()
        if not payload:
            continue
        try:
            event = json.loads(payload)
        except ValueError:
            continue
        choices = event.get("choices") if isinstance(event, Mapping) else None
        if not isinstance(choices, list):
            continue
        for choice in choices:
            delta = choice.get("delta") if isinstance(choice, Mapping) else None
            parts.append(_message_text(delta))
    return "".join(parts)


def _headers(response: httpx.Response) -> dict[str, str]:
    return {name.lower(): value for name, value in response.headers.items()}


def _send_chat(
    gw: Gateway,
    *,
    key: str,
    model: str,
    messages: Sequence[Mapping[str, str]],
    options: Mapping[str, object],
) -> TurnResult:
    payload = {"model": model, "messages": list(messages), **options}
    stream = options.get("stream") is True
    with httpx.Client(
        base_url=gw.base.rstrip("/"),
        headers={"Authorization": f"Bearer {key}"},
        timeout=180.0,
        verify=False,
    ) as client:
        if stream:
            with client.stream("POST", CHAT_PATH, json=payload) as response:
                raw = b"".join(response.iter_bytes()).decode("utf-8", "replace")
                return TurnResult(
                    status=response.status_code,
                    headers=_headers(response),
                    body=None,
                    text=_stream_text(raw),
                    raw_text=raw,
                )
        response = client.post(CHAT_PATH, json=payload)
        raw = response.text
        try:
            body: object = response.json()
        except ValueError:
            body = None
        return TurnResult(
            status=response.status_code,
            headers=_headers(response),
            body=body,
            text=_chat_text(body),
            raw_text=raw,
        )


def _spend_row(gw: Gateway, call_id: str) -> Mapping[str, object] | None:
    deadline = time.monotonic() + WAIT_SECONDS
    while time.monotonic() < deadline:
        result = gw.get("/spend/logs", params={"request_id": call_id})
        body = result.body if result.status == 200 else None
        if isinstance(body, list):
            for row in body:
                if isinstance(row, Mapping) and row.get("litellm_call_id") == call_id:
                    return row
        time.sleep(1.0)
    return None


def _excerpt(turn: TurnResult) -> str:
    return turn.raw_text[:500]


def _status_ok(run: BehaviorRun) -> None:
    for index, turn in enumerate(run.turns):
        assert turn.status == 200, (
            f"{run.model} turn {index + 1} returned {turn.status}: {_excerpt(turn)}"
        )


def _chat_text_present(run: BehaviorRun) -> None:
    turn = run.turns[0]
    assert turn.text.strip(), f"{run.model} returned no chat text: {turn.status} {_excerpt(turn)}"


def _stream_text_present(run: BehaviorRun) -> None:
    assert run.request.get("stream") is True, "stream_text_present requires stream: true"
    turn = run.turns[0]
    assert turn.text.strip(), f"{run.model} streamed no chat text: {turn.status} {_excerpt(turn)}"


def _switchyard_decision_id_header(run: BehaviorRun) -> None:
    for index, turn in enumerate(run.turns):
        value = turn.headers.get(DECISION_ID_HEADER)
        assert value, f"{run.model} turn {index + 1} missing {DECISION_ID_HEADER}: {turn.headers}"


def _reasoning_tokens_zero_or_absent(run: BehaviorRun) -> None:
    body = run.turns[0].body
    usage = body.get("usage") if isinstance(body, Mapping) else None
    details = usage.get("completion_tokens_details") if isinstance(usage, Mapping) else None
    think = details.get("reasoning_tokens") if isinstance(details, Mapping) else None
    assert think is None or think == 0, f"{run.model} reasoning_effort=none spent {think} think tokens"


def _first_response_has_call_id(run: BehaviorRun) -> None:
    assert run.turns[0].headers.get(CALL_ID_HEADER), (
        f"{run.model} first turn missing {CALL_ID_HEADER}"
    )


def _first_response_has_model_id(run: BehaviorRun) -> None:
    assert run.turns[0].headers.get(MODEL_ID_HEADER), (
        f"{run.model} first turn missing {MODEL_ID_HEADER}"
    )


def _first_spend_row_has_session_id(run: BehaviorRun) -> None:
    row = run.spend_rows[0] if run.spend_rows else None
    assert isinstance(row, Mapping), f"{run.model} first turn has no spend row"
    session_id = row.get("session_id")
    assert isinstance(session_id, str) and session_id, (
        f"resolver did not stamp session_id on the first turn: {row}"
    )


def _continuation_same_session_id(run: BehaviorRun) -> None:
    assert len(run.spend_rows) >= 2, "continuation behavior needs two spend rows"
    first, second = run.spend_rows[0], run.spend_rows[1]
    assert isinstance(first, Mapping), f"{run.model} first turn has no spend row"
    assert isinstance(second, Mapping), f"{run.model} continuation has no spend row"
    assert second.get("session_id") == first.get("session_id"), (
        f"continuation changed session id: {second.get('session_id')!r} != {first.get('session_id')!r}"
    )


def _continuation_same_deployment_id(run: BehaviorRun) -> None:
    assert len(run.turns) >= 2, "continuation behavior needs two responses"
    first = run.turns[0].headers.get(MODEL_ID_HEADER)
    second = run.turns[1].headers.get(MODEL_ID_HEADER)
    assert first and second, f"{run.model} continuation missing {MODEL_ID_HEADER}"
    assert second == first, f"sticky affinity moved deployments: {second!r} != {first!r}"


OBSERVATIONS: Final[dict[str, Callable[[BehaviorRun], None]]] = {
    "status_ok": _status_ok,
    "chat_text_present": _chat_text_present,
    "stream_text_present": _stream_text_present,
    "switchyard_decision_id_header": _switchyard_decision_id_header,
    "reasoning_tokens_zero_or_absent": _reasoning_tokens_zero_or_absent,
    "first_response_has_call_id": _first_response_has_call_id,
    "first_response_has_model_id": _first_response_has_model_id,
    "first_spend_row_has_session_id": _first_spend_row_has_session_id,
    "continuation_same_session_id": _continuation_same_session_id,
    "continuation_same_deployment_id": _continuation_same_deployment_id,
}


def _messages_from_spec(
    spec: Mapping[str, object], *, marker: str, model: str
) -> tuple[list[dict[str, str]], list[dict[str, str]] | None]:
    prompts = spec.get("prompts")
    if isinstance(prompts, Mapping):
        first = _render(str(prompts["first"]), marker=marker, model=model)
        assistant = _render(str(prompts["assistant"]), marker=marker, model=model)
        continuation = _render(str(prompts["continuation"]), marker=marker, model=model)
        first_messages = [{"role": "user", "content": first}]
        second_messages = [
            *first_messages,
            {"role": "assistant", "content": assistant},
            {"role": "user", "content": continuation},
        ]
        return first_messages, second_messages
    prompt = _render(str(spec["prompt"]), marker=marker, model=model)
    return [{"role": "user", "content": prompt}], None


def run_behavior(gw: Gateway, behavior_id: str) -> None:
    spec = behavior(behavior_id)
    model = model_name(str(spec["model_id"]))
    options = spec.get("request")
    request = dict(options) if isinstance(options, Mapping) else {}
    key = _scoped_key(gw)
    marker = uuid.uuid4().hex
    first_messages, second_messages = _messages_from_spec(spec, marker=marker, model=model)
    turns: list[TurnResult] = [
        _send_chat(gw, key=key, model=model, messages=first_messages, options=request)
    ]
    if second_messages is not None:
        turns.append(
            _send_chat(gw, key=key, model=model, messages=second_messages, options=request)
        )
    spend_rows: list[Mapping[str, object] | None] = []
    if second_messages is not None:
        for turn in turns:
            call_id = turn.headers.get(CALL_ID_HEADER)
            spend_rows.append(_spend_row(gw, call_id) if call_id else None)
    run = BehaviorRun(
        model=model,
        request=request,
        turns=tuple(turns),
        spend_rows=tuple(spend_rows),
    )
    observe = spec.get("observe", [])
    assert isinstance(observe, list) and observe, f"{behavior_id} has no observations"
    for observation in observe:
        handler = OBSERVATIONS.get(str(observation))
        assert handler is not None, f"{behavior_id} has unknown observation {observation!r}"
        handler(run)
