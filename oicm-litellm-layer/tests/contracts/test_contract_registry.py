"""Static validation and coverage for the OICM contract registry."""

from __future__ import annotations

import ast
import re
import sys
from datetime import date
from pathlib import Path
from typing import Any, Final

import pytest
import yaml

REPO_ROOT: Final = Path(__file__).resolve().parents[3]
CONTRACTS_DIR: Final = REPO_ROOT / "oicm-litellm-layer" / "contracts"
MODELS_YAML: Final = CONTRACTS_DIR / "models.yaml"
FEATURES_YAML: Final = CONTRACTS_DIR / "features.yaml"
BEHAVIORS_YAML: Final = CONTRACTS_DIR / "behaviors.yaml"
EXCEPTIONS_YAML: Final = CONTRACTS_DIR / "catalog_exceptions.yaml"
BEHAVIOR_RUNNER: Final = REPO_ROOT / "oicm-litellm-layer" / "tests" / "smoke" / "behavior_runner.py"
ORIGIN_DOC: Final = REPO_ROOT / "oicm-litellm-layer" / "docs" / "platform" / "additional-features-origin.md"
MODEL_GUIDES_DIR: Final = REPO_ROOT / "oicm-litellm-layer" / "docs" / "guides" / "models-and-voice"


def _load(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict), f"{path} must contain a mapping"
    assert data.get("version") == 1, f"{path} must declare version 1"
    return data


def _require_string_list(value: object, label: str) -> list[str]:
    assert isinstance(value, list), f"{label} must be a list"
    assert all(isinstance(item, str) and item.strip() for item in value), f"{label} contains an empty entry"
    return value


def _check_repo_path(raw: str) -> None:
    path = raw.split("::", 1)[0]
    assert not path.startswith("/"), f"{raw} must be repo-root relative"
    assert (REPO_ROOT / path).exists(), f"missing path referenced by contract: {raw}"


def _check_smoke_target(raw: str) -> None:
    path_part, *selectors = raw.split("::")
    path = REPO_ROOT / path_part
    assert not path_part.startswith("/"), f"{raw} must be repo-root relative"
    assert path.exists(), f"missing path referenced by smoke contract: {raw}"
    if not selectors:
        return
    node: ast.AST = ast.parse(path.read_text(encoding="utf-8"))
    for selector in selectors:
        body = getattr(node, "body", ())
        match = next(
            (
                child
                for child in body
                if isinstance(child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                and child.name == selector
            ),
            None,
        )
        assert match is not None, f"smoke contract {raw} references missing {selector!r}"
        node = match


def _module_path(module: str) -> Path:
    if module.startswith("litellm_hooks."):
        rel = module.removeprefix("litellm_hooks.").replace(".", "/")
        return REPO_ROOT / "oicm-litellm-layer" / "hooks" / f"{rel}.py"
    rel = module.replace(".", "/")
    package_file = REPO_ROOT / f"{rel}.py"
    if package_file.exists():
        return package_file
    return REPO_ROOT / rel / "__init__.py"


def _load_models() -> dict[str, Any]:
    return _load(MODELS_YAML)


def _load_features() -> dict[str, Any]:
    return _load(FEATURES_YAML)


def _load_behaviors() -> dict[str, Any]:
    return _load(BEHAVIORS_YAML)


def _load_exceptions() -> dict[str, Any]:
    return _load(EXCEPTIONS_YAML)


def _behavior_observations() -> set[str]:
    tree = ast.parse(BEHAVIOR_RUNNER.read_text(encoding="utf-8"))
    for node in tree.body:
        if (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "OBSERVATIONS"
            and isinstance(node.value, ast.Dict)
        ):
            return {
                key.value
                for key in node.value.keys
                if isinstance(key, ast.Constant) and isinstance(key.value, str)
            }
    raise AssertionError("behavior_runner.py does not declare OBSERVATIONS")


def test_model_guides_are_all_covered() -> None:
    models_doc = _load_models()
    referenced = {str((REPO_ROOT / guide).resolve()) for guide in _require_string_list(models_doc.get("shared_guides", []), "shared_guides")}
    for model in models_doc.get("models", []):
        referenced.update(
            str((REPO_ROOT / guide).resolve())
            for guide in _require_string_list(model.get("guides", []), f"{model.get('id')}.guides")
        )
    actual = {str(path.resolve()) for path in MODEL_GUIDES_DIR.glob("*.md")}
    assert actual <= referenced, f"model guides not referenced by models.yaml: {sorted(actual - referenced)}"
    assert referenced <= actual, f"models.yaml references unknown model guides: {sorted(referenced - actual)}"


def test_models_registry_shape() -> None:
    models_doc = _load_models()
    for guide in _require_string_list(models_doc.get("shared_guides", []), "shared_guides"):
        _check_repo_path(guide)
    models = models_doc.get("models")
    assert isinstance(models, list) and models, "models.yaml has no models"
    ids = [model.get("id") for model in models]
    names = [model.get("model") for model in models]
    assert len(ids) == len(set(ids)), "duplicate model contract id"
    assert len(names) == len(set(names)), "duplicate model contract model name"
    for model in models:
        assert isinstance(model.get("id"), str) and model["id"], "model id is required"
        assert isinstance(model.get("model"), str) and model["model"], "model name is required"
        for guide in _require_string_list(model.get("guides", []), f"{model['id']}.guides"):
            _check_repo_path(guide)
        surfaces = model.get("surfaces")
        assert isinstance(surfaces, list) and surfaces, f"{model['id']} has no surfaces"
        for surface in surfaces:
            assert isinstance(surface.get("kind"), str), f"{model['id']} surface missing kind"
            assert isinstance(surface.get("expect"), str), f"{model['id']} surface missing expect"
        if model.get("transport", "gateway") == "direct-service":
            assert model.get("service"), f"{model['id']} direct-service contract missing service"
            assert model.get("namespace"), f"{model['id']} direct-service contract missing namespace"


def test_feature_registry_shape() -> None:
    features_doc = _load_features()
    features = features_doc.get("features")
    assert isinstance(features, list) and features, "features.yaml has no features"
    ids = [feature.get("id") for feature in features]
    assert len(ids) == len(set(ids)), "duplicate feature id"
    for feature in features:
        fid = feature.get("id")
        assert isinstance(fid, str) and fid, "feature id is required"
        assert isinstance(feature.get("title"), str) and feature["title"], f"{fid} missing title"
        code_paths = _require_string_list(feature.get("code_paths", []), f"{fid}.code_paths")
        assert code_paths, f"{fid} has no code_paths"
        for raw in code_paths:
            _check_repo_path(raw)
        for module in _require_string_list(feature.get("image_imports", []), f"{fid}.image_imports"):
            path = _module_path(module)
            assert path.exists(), f"{fid} image import {module} maps to missing {path}"
        _check_repo_path(_require_string_list([feature.get("owner_doc", "")], f"{fid}.owner_doc")[0])
        for guide in _require_string_list(feature.get("guides", []), f"{fid}.guides"):
            _check_repo_path(guide)
        for raw in _require_string_list(feature.get("drop_tests", []), f"{fid}.drop_tests"):
            _check_repo_path(raw)
        smoke_contracts = _require_string_list(feature.get("smoke_contracts", []), f"{fid}.smoke_contracts")
        assert smoke_contracts, f"{fid} has no smoke_contracts"
        for raw in smoke_contracts:
            _check_smoke_target(raw)


def test_feature_registry_covers_origin_headings() -> None:
    doc = ORIGIN_DOC.read_text(encoding="utf-8")
    slice_map = doc.split("## Drop-detection tests", 1)[0]
    origin_headings = {
        line.strip()
        for line in slice_map.splitlines()
        if line.startswith("### ") or line.startswith("## Frontend slice")
    }
    features_doc = _load_features()
    claimed = {
        heading
        for feature in features_doc.get("features", [])
        for heading in feature.get("origin_headings", [])
    }
    assert origin_headings <= claimed, f"origin headings absent from features.yaml: {sorted(origin_headings - claimed)}"
    assert claimed <= origin_headings, f"features.yaml lists unknown origin headings: {sorted(claimed - origin_headings)}"


def test_catalog_exceptions_shape() -> None:
    exceptions_doc = _load_exceptions()
    exceptions = exceptions_doc.get("exceptions")
    assert isinstance(exceptions, list), "catalog_exceptions.yaml must list exceptions"
    models = {model["model"] for model in _load_models().get("models", [])}
    seen: set[str] = set()
    for exception in exceptions:
        model = exception.get("model")
        assert isinstance(model, str) and model, "exception model is required"
        assert model not in seen, f"duplicate exception for {model}"
        assert model not in models, f"{model} is both a model contract and an exception"
        seen.add(model)
        assert isinstance(exception.get("owner"), str) and exception["owner"], f"{model} missing owner"
        assert isinstance(exception.get("reason"), str) and exception["reason"], f"{model} missing reason"
        assert isinstance(exception.get("issue"), str), f"{model} missing issue field"
        review_date = exception.get("review_date")
        assert isinstance(review_date, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", review_date), (
            f"{model} review_date must be YYYY-MM-DD"
        )
        date.fromisoformat(review_date)
        for raw in _require_string_list(exception.get("related_paths", []), f"{model}.related_paths"):
            _check_repo_path(raw)


def _minimal_model() -> dict[str, Any]:
    return {
        "id": "sample",
        "model": "sample/model",
        "guides": [],
        "surfaces": [{"kind": "chat", "expect": "chat_text"}],
    }


def test_models_registry_rejects_duplicate_model(monkeypatch: pytest.MonkeyPatch) -> None:
    duplicate: Final = _minimal_model()
    bad_doc: Final = {"version": 1, "shared_guides": [], "models": [duplicate, duplicate]}
    monkeypatch.setattr(sys.modules[__name__], "_load_models", lambda: bad_doc)
    with pytest.raises(AssertionError, match="duplicate model contract"):
        test_models_registry_shape()


def test_models_registry_rejects_missing_surfaces(monkeypatch: pytest.MonkeyPatch) -> None:
    bad_model: Final = {**_minimal_model(), "surfaces": []}
    bad_doc: Final = {"version": 1, "shared_guides": [], "models": [bad_model]}
    monkeypatch.setattr(sys.modules[__name__], "_load_models", lambda: bad_doc)
    with pytest.raises(AssertionError, match="has no surfaces"):
        test_models_registry_shape()


def test_catalog_exceptions_require_reviewed_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys.modules[__name__], "_load_models", lambda: {"version": 1, "models": []})
    monkeypatch.setattr(
        sys.modules[__name__],
        "_load_exceptions",
        lambda: {"version": 1, "exceptions": [{"model": "unavailable/model"}]},
    )
    with pytest.raises(AssertionError, match="missing owner"):
        test_catalog_exceptions_shape()


def test_feature_registry_requires_smoke_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    bad_feature: Final = {
        "id": "sample",
        "title": "Sample feature",
        "code_paths": ["pyproject.toml"],
        "image_imports": [],
        "owner_doc": "pyproject.toml",
        "guides": [],
        "drop_tests": [],
        "smoke_contracts": [],
        "origin_headings": [],
    }
    monkeypatch.setattr(
        sys.modules[__name__],
        "_load_features",
        lambda: {"version": 1, "features": [bad_feature]},
    )
    with pytest.raises(AssertionError, match="no smoke_contracts"):
        test_feature_registry_shape()


def test_behaviors_registry_shape() -> None:
    behavior_doc = _load_behaviors()
    entries = behavior_doc.get("behaviors")
    assert isinstance(entries, list) and entries, "behaviors.yaml has no behaviors"
    model_ids = {str(model["id"]) for model in _load_models().get("models", [])}
    feature_ids = {str(feature["id"]) for feature in _load_features().get("features", [])}
    known_observations = _behavior_observations()
    ids = [entry.get("id") for entry in entries]
    assert len(ids) == len(set(ids)), "duplicate behavior id"
    for entry in entries:
        behavior_id = entry.get("id")
        assert isinstance(behavior_id, str) and behavior_id, "behavior id is required"
        assert isinstance(entry.get("title"), str) and entry["title"], f"{behavior_id} missing title"
        model_id = entry.get("model_id")
        assert model_id in model_ids, f"{behavior_id} references unknown model contract {model_id!r}"
        refs = _require_string_list(entry.get("feature_ids", []), f"{behavior_id}.feature_ids")
        assert refs, f"{behavior_id} has no feature_ids"
        unknown_features = sorted(set(refs) - feature_ids)
        assert not unknown_features, f"{behavior_id} references unknown features: {unknown_features}"
        request = entry.get("request")
        assert isinstance(request, dict), f"{behavior_id} request must be a mapping"
        prompt = entry.get("prompt")
        prompts = entry.get("prompts")
        has_prompt = isinstance(prompt, str) and bool(prompt.strip())
        has_turns = isinstance(prompts, dict) and all(
            isinstance(prompts.get(key), str) and prompts[key].strip()
            for key in ("first", "assistant", "continuation")
        )
        assert has_prompt or has_turns, (
            f"{behavior_id} must declare either prompt or first/assistant/continuation prompts"
        )
        observe = _require_string_list(entry.get("observe", []), f"{behavior_id}.observe")
        assert observe, f"{behavior_id} has no observe list"
        unknown = sorted(set(observe) - known_observations)
        assert not unknown, f"{behavior_id} references unknown observations: {unknown}"


def test_behaviors_registry_rejects_unknown_model(monkeypatch: pytest.MonkeyPatch) -> None:
    bad_behavior: Final = {
        "id": "sample",
        "title": "Sample behavior",
        "feature_ids": ["gateway-hooks"],
        "model_id": "missing-model",
        "request": {},
        "prompt": "hello",
        "observe": ["status_ok"],
    }
    monkeypatch.setattr(
        sys.modules[__name__],
        "_load_behaviors",
        lambda: {"version": 1, "behaviors": [bad_behavior]},
    )
    with pytest.raises(AssertionError, match="unknown model contract"):
        test_behaviors_registry_shape()


def test_smoke_contract_rejects_missing_method() -> None:
    with pytest.raises(AssertionError, match="missing 'NoSuchMethod'"):
        _check_smoke_target(
            "oicm-litellm-layer/tests/smoke/test_behavior_contract.py::TestBehaviorContracts::NoSuchMethod"
        )
