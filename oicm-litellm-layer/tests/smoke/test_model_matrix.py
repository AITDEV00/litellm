"""Manifest-driven live matrix: every gateway model, every documented surface.

The test cases come from contracts/models.yaml so adding a model model group or
surface is a manifest change, not new test code. A gateway model group in
/model/info that has neither a contract nor a reviewed catalog exception fails
the coverage test, so an unexplained catalog entry cannot hide from the merge
gate.
"""

from __future__ import annotations

import base64
import time
from pathlib import Path
from typing import Any, Final

import httpx
import pytest
import yaml

from .client import Gateway, Success, error_detail

pytestmark = pytest.mark.model_contract

REPO_ROOT: Final = Path(__file__).resolve().parents[3]
MODELS_YAML: Final = REPO_ROOT / "oicm-litellm-layer" / "contracts" / "models.yaml"
EXCEPTIONS_YAML: Final = REPO_ROOT / "oicm-litellm-layer" / "contracts" / "catalog_exceptions.yaml"
WAV_PATH: Final = REPO_ROOT / "tests" / "gettysburg.wav"
IMAGE_PATH: Final = REPO_ROOT / "tests" / "white_100x100.png"
FLOOD_CONTEXT_PATH: Final = (
    REPO_ROOT / "oicm-litellm-layer" / "tests" / "smoke" / "fixtures" / "flood_context.npz"
)
FIXTURE_B64: Final = {
    "audio_wav_b64": base64.b64encode(WAV_PATH.read_bytes()).decode(),
    "image_png_b64": base64.b64encode(IMAGE_PATH.read_bytes()).decode(),
}


def _manifest() -> dict[str, Any]:
    data = yaml.safe_load(MODELS_YAML.read_text(encoding="utf-8"))
    assert isinstance(data, dict), "models.yaml must contain a mapping"
    return data


def _exceptions() -> set[str]:
    data = yaml.safe_load(EXCEPTIONS_YAML.read_text(encoding="utf-8"))
    return {entry["model"] for entry in data.get("exceptions", [])}


def _need_scoped(gw: Gateway) -> str:
    if not gw.scoped_key:
        pytest.fail("KEY not set: export a scoped llm_api key to run the model matrix")
    return gw.scoped_key


def _fixtures() -> dict[str, str]:
    return {
        "audio_wav": str(WAV_PATH),
        "image_png": str(IMAGE_PATH),
        "flood_context": str(FLOOD_CONTEXT_PATH),
    }


def _fixture_b64() -> dict[str, str]:
    return FIXTURE_B64


def _substitute(value: Any, *, model: str, fixtures: dict[str, str], b64: dict[str, str]) -> Any:
    if isinstance(value, str):
        resolved = value.replace("{model}", model)
        for key, replacement in fixtures.items():
            resolved = resolved.replace(f"{{{key}}}", replacement)
        for key, replacement in b64.items():
            resolved = resolved.replace(f"{{{key}}}", replacement)
        return resolved
    if isinstance(value, list):
        return [_substitute(item, model=model, fixtures=fixtures, b64=b64) for item in value]
    if isinstance(value, dict):
        return {
            key: _substitute(item, model=model, fixtures=fixtures, b64=b64)
            for key, item in value.items()
        }
    return value


def _gateway_cases() -> list[tuple[str, str, dict[str, Any], str, Any, dict[str, Any]]]:
    cases: list[tuple[str, str, dict[str, Any], str, Any, dict[str, Any]]] = []
    for model in _manifest().get("models", []):
        if model.get("transport", "gateway") == "direct-service":
            continue
        for surface in model.get("surfaces", []):
            cases.append(
                (
                    model["id"],
                    surface["kind"],
                    model,
                    surface["expect"],
                    surface.get("expected_dims"),
                    surface,
                )
            )
    return cases


GATEWAY_CASES: Final = _gateway_cases()


def _multipart(surface: dict[str, Any], model: str, fixtures: dict[str, str], b64: dict[str, str]) -> dict[str, Any]:
    form = _substitute(surface.get("form", {}), model=model, fixtures=fixtures, b64=b64)
    if "model" not in form:
        form = {"model": model, **form}
    files: dict[str, Any] = {}
    for field, fixture_name in surface.get("files", {}).items():
        path = Path(fixtures[fixture_name])
        if fixture_name == "audio_wav":
            files[field] = (path.name, path.read_bytes(), "audio/wav")
        else:
            files[field] = (path.name, path.read_bytes(), "image/png")
    return {"data": form, "files": files}


def _request_surface(client: httpx.Client, model: str, surface: dict[str, Any]) -> httpx.Response:
    fixtures = _fixtures()
    b64 = _fixture_b64()
    path = _substitute(surface["path"], model=model, fixtures=fixtures, b64=b64)
    if "files" in surface:
        multipart = _multipart(surface, model, fixtures, b64)
        return client.post(path, data=multipart["data"], files=multipart["files"])
    payload = _substitute(surface.get("request", {}), model=model, fixtures=fixtures, b64=b64)
    if isinstance(payload, dict) and "model" not in payload:
        payload = {"model": model, **payload}
    return client.post(path, json=payload)


def _chat_text(body: object, model: str, kind: str) -> None:
    assert isinstance(body, dict), f"{model} {kind} response is not JSON: {body!r}"
    choices = body.get("choices")
    assert isinstance(choices, list) and choices, f"{model} {kind} missing choices: {body!r}"
    message = choices[0].get("message", {}) if isinstance(choices[0], dict) else {}
    content = message.get("content")
    reasoning = message.get("reasoning_content")
    assert (isinstance(content, str) and content.strip()) or (
        isinstance(reasoning, str) and reasoning.strip()
    ), f"{model} {kind} returned neither content nor reasoning_content"


def _chat_text_present(body: object) -> bool:
    if not isinstance(body, dict):
        return False
    choices = body.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return False
    message = choices[0].get("message", {})
    if not isinstance(message, dict):
        return False
    content = message.get("content")
    reasoning = message.get("reasoning_content")
    return (isinstance(content, str) and bool(content.strip())) or (
        isinstance(reasoning, str) and bool(reasoning.strip())
    )


def _assert_result(
    model: str,
    kind: str,
    expect: str,
    expected_dims: Any,
    response: httpx.Response,
) -> None:
    assert response.status_code < 400, f"{model} {kind} returned {response.status_code}: {response.text[:500]}"
    assert response.status_code == 200, f"{model} {kind} expected 200, got {response.status_code}"
    if expect in {"chat_text"}:
        _chat_text(response.json(), model, kind)
        return
    if expect == "embedding":
        body = response.json()
        data = body.get("data") if isinstance(body, dict) else None
        assert isinstance(data, list) and data, f"{model} embedding response missing data: {body!r}"
        embedding = data[0].get("embedding") if isinstance(data[0], dict) else None
        assert isinstance(embedding, list) and embedding, f"{model} embedding vector is empty"
        if expected_dims is not None:
            assert len(embedding) == int(expected_dims), (
                f"{model} embedding dimensions {len(embedding)} != {expected_dims}"
            )
        return
    if expect == "transcription_text":
        try:
            body = response.json()
        except ValueError:
            body = None
        if isinstance(body, dict):
            text = body.get("text")
        else:
            text = response.text
        assert isinstance(text, str) and text.strip(), f"{model} transcription returned empty text: {body!r}"
        return
    if expect in {"audio_wav", "audio_bytes"}:
        assert response.content, f"{model} speech returned empty audio"
        content_type = response.headers.get("content-type", "").lower()
        assert "audio" in content_type or "octet-stream" in content_type, (
            f"{model} speech content-type {content_type!r} is not audio"
        )
        if expect == "audio_wav":
            assert response.content[:4] == b"RIFF", f"{model} speech response is not WAV"
            assert response.content[8:12] == b"WAVE", f"{model} speech WAV missing WAVE marker"
        return
    if expect == "image_b64":
        body = response.json()
        data = body.get("data") if isinstance(body, dict) else None
        assert isinstance(data, list) and data, f"{model} image response missing data: {body!r}"
        b64_payload = data[0].get("b64_json") if isinstance(data[0], dict) else None
        assert isinstance(b64_payload, str) and b64_payload, f"{model} image missing b64_json"
        assert base64.b64decode(b64_payload), f"{model} image b64_json decoded empty"
        return
    if expect == "systemone_answers":
        body = response.json()
        answers = body.get("answers") if isinstance(body, dict) else None
        assert isinstance(answers, dict) and answers, f"{model} systemone response missing answers: {body!r}"
        return
    if expect == "ocr_result":
        body = response.json()
        assert isinstance(body, dict) and body, f"{model} OCR response is empty: {body!r}"
        return
    if expect == "diarization_result":
        body = response.json()
        assert isinstance(body, dict), f"{model} diarization response is not JSON: {body!r}"
        assert body.get("status") == "succeeded", f"{model} diarization status {body.get('status')!r}: {body!r}"
        assert body.get("output"), f"{model} diarization returned no output: {body!r}"
        return
    pytest.fail(f"unknown assertion contract {expect!r} for {model} {kind}")


@pytest.mark.parametrize(
    ("model_id", "kind", "model_doc", "expect", "expected_dims", "surface"),
    GATEWAY_CASES,
    ids=[f"{case[0]}-{case[1]}" for case in GATEWAY_CASES],
)
def test_gateway_model_surface(
    gw: Gateway,
    model_id: str,
    kind: str,
    model_doc: dict[str, Any],
    expect: str,
    expected_dims: Any,
    surface: dict[str, Any],
) -> None:
    key = _need_scoped(gw)
    model = model_doc["model"]
    with httpx.Client(
        base_url=gw.base.rstrip("/"),
        headers={"Authorization": f"Bearer {key}"},
        timeout=180.0,
        verify=False,
    ) as client:
        response = _request_surface(client, model, surface)
        attempts = 1
        while expect == "chat_text" and response.status_code == 200 and not _chat_text_present(response.json()) and attempts < 3:
            attempts += 1
            time.sleep(0.5)
            response = _request_surface(client, model, surface)
    _assert_result(model, kind, expect, expected_dims, response)


def test_live_catalog_is_covered(gw: Gateway) -> None:
    info = gw.get("/model/info")
    assert isinstance(info, Success), f"/model/info failed: {error_detail(info)}"
    live_groups = {
        item["model_name"]
        for item in info.body.get("data", [])
        if isinstance(item, dict) and isinstance(item.get("model_name"), str)
    }
    contracts = {model["model"] for model in _manifest().get("models", [])}
    exceptions = _exceptions()
    unclassified = live_groups - contracts - exceptions
    assert not unclassified, (
        "live model groups have no contract or reviewed catalog exception: " + ", ".join(sorted(unclassified))
    )
