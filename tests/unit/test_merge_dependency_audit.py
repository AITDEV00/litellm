from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Final

import pytest

import merge_dependency_audit


def _contracts_repo(tmp_path: Path, *, code_paths: list[str], image_imports: list[str] | None = None) -> Path:
    repo: Final = tmp_path
    contracts: Final = repo / "oicm-litellm-layer" / "contracts"
    contracts.mkdir(parents=True)
    features = [
        {
            "id": "sample",
            "code_paths": code_paths,
            "image_imports": image_imports or [],
        }
    ]
    (contracts / "features.yaml").write_text(
        "version: 1\nfeatures:\n"
        + "".join(
            f"  - id: {feature['id']}\n"
            f"    code_paths: {json.dumps(feature['code_paths'])}\n"
            f"    image_imports: {json.dumps(feature['image_imports'])}\n"
            for feature in features
        ),
        encoding="utf-8",
    )
    return repo


def test_unguarded_import_of_removed_dependency_is_flagged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo: Final = _contracts_repo(tmp_path, code_paths=["litellm/custom.py"])
    source: Final = repo / "litellm" / "custom.py"
    source.parent.mkdir(parents=True)
    source.write_text("import orjson\n", encoding="utf-8")

    monkeypatch.setattr(
        merge_dependency_audit,
        "_runtime_distributions",
        lambda _repo: frozenset({"meteorjson"}),
    )

    violations: Final = merge_dependency_audit._audit_static(repo)
    assert any("orjson" in violation for violation in violations)


def test_guarded_import_of_removed_dependency_is_not_flagged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo: Final = _contracts_repo(tmp_path, code_paths=["litellm/custom.py"])
    source: Final = repo / "litellm" / "custom.py"
    source.parent.mkdir(parents=True)
    source.write_text("try:\n    import orjson\nexcept ImportError:\n    orjson = None\n", encoding="utf-8")

    monkeypatch.setattr(
        merge_dependency_audit,
        "_runtime_distributions",
        lambda _repo: frozenset({"meteorjson"}),
    )

    assert merge_dependency_audit._audit_static(repo) == []


def test_built_image_import_failure_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo: Final = _contracts_repo(tmp_path, code_paths=[], image_imports=["litellm_hooks.custom"])
    hooks: Final = repo / "oicm-litellm-layer" / "hooks"
    hooks.mkdir(parents=True)
    (hooks / "custom.py").write_text("VALUE = 1\n", encoding="utf-8")

    def fake_run(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=[],
            returncode=1,
            stdout=json.dumps(["litellm_hooks.custom: ModuleNotFoundError: meteorjson"]),
            stderr="",
        )

    monkeypatch.setattr(merge_dependency_audit.subprocess, "run", fake_run)
    violations: Final = merge_dependency_audit._check_image_imports(repo, "registry/gateway:tag")
    assert len(violations) == 1
    assert "litellm_hooks.custom" in violations[0]
    assert "registry/gateway:tag" in violations[0]
