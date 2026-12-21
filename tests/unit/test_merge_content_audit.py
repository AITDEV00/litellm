from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Final

import merge_content_audit


def _git(repo: Path, *args: str) -> str:
    result: Final = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, f"git {' '.join(args)} failed: {result.stderr}"
    return result.stdout


def _merge(repo: Path, ref: str) -> None:
    result: Final = subprocess.run(
        ["git", "merge", "--no-commit", "--no-ff", ref],
        cwd=repo,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode in (0, 1), f"git merge {ref} failed: {result.stderr}"


def _commit(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", message)
    return _git(repo, "rev-parse", "HEAD").strip()


def _repo(tmp_path: Path) -> Path:
    repo: Final = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    return repo


def _write(repo: Path, relative: str, content: str) -> None:
    path: Final = repo / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def test_flags_class_a_revert_of_non_conflicted_file(tmp_path: Path) -> None:
    repo: Final = _repo(tmp_path)
    _write(repo, "litellm/a.py", "def value():\n    return 1\n")
    base: Final = _commit(repo, "base")
    _git(repo, "checkout", "-qb", "ours")
    _write(repo, "litellm/a.py", "def value():\n    return 2\n")
    ours: Final = _commit(repo, "ours")
    _git(repo, "checkout", "-qb", "theirs", base)
    _write(repo, "tests/test_b.py", "def test_b():\n    assert True\n")
    theirs: Final = _commit(repo, "theirs")
    _git(repo, "checkout", "-q", "ours")
    _merge(repo, "theirs")
    _write(repo, "litellm/a.py", "def value():\n    return 1\n")
    result: Final = _commit(repo, "merge result with class A revert")

    report: Final = merge_content_audit.audit(repo, base, ours, theirs, result)

    assert report.count("class_a") == 1
    assert report.findings[0].path == "litellm/a.py"


def test_flags_class_b_wholesale_upstream_takeover(tmp_path: Path) -> None:
    repo: Final = _repo(tmp_path)
    _write(repo, "litellm/a.py", "def value():\n    return 1\n")
    base: Final = _commit(repo, "base")
    _git(repo, "checkout", "-qb", "ours")
    _write(repo, "litellm/a.py", "def value():\n    return 2\n")
    ours: Final = _commit(repo, "ours")
    _git(repo, "checkout", "-qb", "theirs", base)
    _write(repo, "litellm/a.py", "def value():\n    return 3\n")
    theirs: Final = _commit(repo, "theirs")
    _git(repo, "checkout", "-q", "ours")
    _merge(repo, "theirs")
    _write(repo, "litellm/a.py", "def value():\n    return 3\n")
    result: Final = _commit(repo, "merge result taking theirs")

    report: Final = merge_content_audit.audit(repo, base, ours, theirs, result)

    assert report.count("class_b") == 1
    assert report.findings[0].path == "litellm/a.py"


def test_follows_upstream_rename_takeover(tmp_path: Path) -> None:
    repo: Final = _repo(tmp_path)
    _write(repo, "tests/test_a.py", "def first():\n    return 1\n\ndef second():\n    return 2\n")
    base: Final = _commit(repo, "base")
    _git(repo, "checkout", "-qb", "ours")
    _write(
        repo,
        "tests/test_a.py",
        "def first():\n    return 1\n\ndef second():\n    return 2\n\ndef custom():\n    return 3\n",
    )
    ours: Final = _commit(repo, "ours")
    _git(repo, "checkout", "-qb", "theirs", base)
    (repo / "tests/unit").mkdir()
    _git(repo, "mv", "tests/test_a.py", "tests/unit/test_a.py")
    _write(repo, "tests/unit/test_a.py", "def first():\n    return 10\n\ndef second():\n    return 2\n")
    theirs: Final = _commit(repo, "theirs rename")
    _git(repo, "checkout", "-q", "ours")
    _merge(repo, "theirs")
    _write(repo, "tests/unit/test_a.py", "def first():\n    return 10\n\ndef second():\n    return 2\n")
    result: Final = _commit(repo, "merge result with renamed takeover")

    report: Final = merge_content_audit.audit(repo, base, ours, theirs, result)

    assert report.count("class_b") == 1
    assert report.findings[0].path == "tests/unit/test_a.py"


def test_flags_partial_custom_line_loss_and_missing_symbol(tmp_path: Path) -> None:
    repo: Final = _repo(tmp_path)
    _write(repo, "litellm/a.py", "def keep():\n    return 1\n")
    base: Final = _commit(repo, "base")
    _git(repo, "checkout", "-qb", "ours")
    _write(
        repo,
        "litellm/a.py",
        "def keep():\n    return 2\n\ndef custom_one():\n    return 1\n\ndef custom_two():\n    return 2\n",
    )
    ours: Final = _commit(repo, "ours")
    _git(repo, "checkout", "-qb", "theirs", base)
    _write(repo, "litellm/a.py", "def keep():\n    return 2\n")
    theirs: Final = _commit(repo, "theirs")
    _git(repo, "checkout", "-q", "ours")
    _merge(repo, "theirs")
    _write(repo, "litellm/a.py", "def keep():\n    return 2\n\ndef custom_one():\n    return 1\n")
    result: Final = _commit(repo, "merge result dropping custom_two")

    report: Final = merge_content_audit.audit(repo, base, ours, theirs, result)

    assert report.count("partial_loss") == 1
    assert report.count("symbol_loss") == 1
    assert any("custom_two" in finding.detail for finding in report.findings if finding.kind == "symbol_loss")


def test_flags_deleted_custom_file_and_lockfile_line(tmp_path: Path) -> None:
    repo: Final = _repo(tmp_path)
    _write(repo, "litellm/a.py", "def value():\n    return 1\n")
    _write(repo, "uv.lock", 'version = 1\n# base dependency\n"base-pkg==1.0"\n')
    base: Final = _commit(repo, "base")
    _git(repo, "checkout", "-qb", "ours")
    _write(repo, "uv.lock", 'version = 1\n# base dependency\n"base-pkg==1.0"\n"openrouter>=1.2.0"\n')
    _write(repo, "litellm/custom.py", "def custom():\n    return 1\n")
    ours: Final = _commit(repo, "ours")
    _git(repo, "checkout", "-qb", "theirs", base)
    _write(repo, "litellm/a.py", "def value():\n    return 2\n")
    theirs: Final = _commit(repo, "theirs")
    _git(repo, "checkout", "-q", "ours")
    _merge(repo, "theirs")
    _write(repo, "litellm/a.py", "def value():\n    return 2\n")
    _write(repo, "uv.lock", 'version = 1\n# base dependency\n"base-pkg==1.0"\n')
    _git(repo, "rm", "-q", "litellm/custom.py")
    result: Final = _commit(repo, "merge result losing custom file and lock line")

    report: Final = merge_content_audit.audit(repo, base, ours, theirs, result)

    assert report.count("deletion") == 1
    assert any(finding.path == "litellm/custom.py" for finding in report.findings if finding.kind == "deletion")
    assert any(finding.path == "uv.lock" for finding in report.findings if finding.kind == "class_a")


def test_record_filters_only_matching_findings(tmp_path: Path) -> None:
    record_path: Final = tmp_path / "record.json"
    record_path.write_text(
        json.dumps([{"kind": "class_b", "path": "tests/test_a.py", "reason": "upstream renamed and superseded"}]),
        encoding="utf-8",
    )
    allowed: Final = merge_content_audit.load_record(record_path)
    report: Final = merge_content_audit.AuditReport(
        base="b",
        ours="o",
        theirs="t",
        result="r",
        findings=(
            merge_content_audit.Finding("class_b", "tests/test_a.py", "renamed"),
            merge_content_audit.Finding("class_a", "litellm/a.py", "reverted"),
        ),
        checked_files=2,
        patch_id_matches=0,
    )

    filtered, used = merge_content_audit.filter_record(report, allowed)

    assert [finding.kind for finding in filtered.findings] == ["class_a"]
    assert [finding.path for finding in used] == ["tests/test_a.py"]
