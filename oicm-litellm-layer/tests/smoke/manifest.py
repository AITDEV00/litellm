"""Load the declarative smoke contracts once for the test modules."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any, Final

import yaml

REPO_ROOT: Final = Path(__file__).resolve().parents[3]
CONTRACTS_DIR: Final = REPO_ROOT / "oicm-litellm-layer" / "contracts"
MODELS_YAML: Final = CONTRACTS_DIR / "models.yaml"
BEHAVIORS_YAML: Final = CONTRACTS_DIR / "behaviors.yaml"


def _load_yaml(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict), f"{path} must contain a mapping"
    return data


@lru_cache(maxsize=1)
def models() -> tuple[dict[str, Any], ...]:
    entries = _load_yaml(MODELS_YAML).get("models", [])
    assert isinstance(entries, list), "models.yaml models must be a list"
    return tuple(entries)


@lru_cache(maxsize=1)
def models_by_id() -> dict[str, dict[str, Any]]:
    return {str(entry["id"]): entry for entry in models()}


def model_name(model_id: str) -> str:
    entry = models_by_id().get(model_id)
    assert entry is not None, f"unknown model contract id: {model_id}"
    return str(entry["model"])


def models_with_surface(expect: str) -> tuple[dict[str, Any], ...]:
    return tuple(
        entry
        for entry in models()
        if any(surface.get("expect") == expect for surface in entry.get("surfaces", []))
    )


@lru_cache(maxsize=1)
def behaviors() -> tuple[dict[str, Any], ...]:
    entries = _load_yaml(BEHAVIORS_YAML).get("behaviors", [])
    assert isinstance(entries, list), "behaviors.yaml behaviors must be a list"
    return tuple(entries)


def behavior(behavior_id: str) -> dict[str, Any]:
    for entry in behaviors():
        if entry.get("id") == behavior_id:
            return entry
    raise KeyError(f"unknown behavior contract id: {behavior_id}")
