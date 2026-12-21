from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Final

import pytest
import upstream_merge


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


def _write(repo: Path, relative: str, content: str) -> None:
    path: Final = repo / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _commit(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", message)
    return _git(repo, "rev-parse", "HEAD").strip()


def _write_executable(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


@pytest.fixture()
def fake_weave(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    bin_dir: Final = tmp_path / "bin"
    _write_executable(
        bin_dir / "weave",
        "#!/usr/bin/env bash\n"
        'if [[ "${1:-}" == "--version" ]]; then echo "weave 0.7.1"; exit 0; fi\n'
        'if [[ "${1:-}" == "check" ]]; then exit 0; fi\n'
        "exit 1\n",
    )
    _write_executable(
        bin_dir / "weave-driver",
        "#!/usr/bin/env bash\n"
        'git merge-file -L ours -L base -L theirs "$2" "$1" "$3" >/dev/null 2>&1 || exit 1\n'
        "exit 0\n",
    )
    monkeypatch.setenv("PATH", f"{bin_dir}:{Path('/usr/bin')}:{Path('/bin')}")
    return bin_dir


def _repo(tmp_path: Path) -> Path:
    repo: Final = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "rerere.enabled", "true")
    _git(repo, "config", "merge.conflictstyle", "zdiff3")
    driver: Final = str(tmp_path / "bin" / "weave-driver")
    _git(repo, "config", "merge.weave.driver", f"{driver} %O %A %B %L %P")
    _git(repo, "config", "merge.weave.name", "Entity-level semantic merge")
    _write(repo, ".gitattributes", "*.py merge=weave\n")
    _write(repo, "litellm/a.py", "def value():\n    return 1\n")
    _commit(repo, "base")
    return repo


def _branches(repo: Path) -> tuple[str, str, str]:
    base: Final = _git(repo, "rev-parse", "HEAD").strip()
    _git(repo, "checkout", "-qb", "jya0-test")
    _write(repo, "litellm/a.py", "def value():\n    return 2\n")
    custom: Final = _commit(repo, "custom change")
    _git(repo, "checkout", "-q", "--detach", base)
    _write(repo, "litellm/a.py", "def value():\n    return 3\n")
    upstream: Final = _commit(repo, "upstream change")
    _git(repo, "tag", "v9.9.9", upstream)
    _git(repo, "checkout", "-q", "jya0-test")
    return custom, upstream, _git(repo, "rev-parse", "HEAD").strip()


def _invoke(monkeypatch: pytest.MonkeyPatch, *args: str) -> int:
    # Unit tests use a synthetic git repo with no OICM manifests or cluster.
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "upstream_merge.py",
            "--skip-static-gate",
            "--skip-dev-gate",
            "--skip-dev-gate-reason",
            "unit-test",
            *args,
        ],
    )
    return upstream_merge.main()


def test_preflight_rejects_dirty_tree(
    tmp_path: Path, fake_weave: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo: Final = _repo(tmp_path)
    _branches(repo)
    _write(repo, "litellm/dirty.py", "dirty = True\n")

    status: Final = _invoke(
        monkeypatch,
        "--custom-branch",
        "jya0-test",
        "--upstream-tag",
        "v9.9.9",
        "--repo",
        str(repo),
    )

    assert status == 1
    assert "working tree is dirty" in capsys.readouterr().err


def test_clean_merge_commits_with_custom_first_parent(
    tmp_path: Path,
    fake_weave: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo: Final = _repo(tmp_path)
    base: Final = _git(repo, "rev-parse", "HEAD").strip()
    _git(repo, "checkout", "-qb", "jya0-test")
    _write(repo, "litellm/a.py", "def value():\n    return 2\n")
    custom: Final = _commit(repo, "custom change")
    _git(repo, "checkout", "-q", "--detach", base)
    _write(repo, "litellm/b.py", "def other():\n    return 1\n")
    upstream: Final = _commit(repo, "upstream change")
    _git(repo, "tag", "v9.9.9", upstream)
    _git(repo, "checkout", "-q", "jya0-test")

    status: Final = _invoke(
        monkeypatch,
        "--custom-branch",
        "jya0-test",
        "--upstream-tag",
        "v9.9.9",
        "--repo",
        str(repo),
        "--verify-cmd",
        "true",
    )

    assert status == 0
    parents: Final = _git(repo, "rev-list", "--parents", "-n", "1", "HEAD").split()
    assert parents[1:] == [custom, upstream]
    assert not (repo / ".git" / "upstream-merge-state.json").exists()


def test_conflicted_merge_can_be_completed_with_record(
    tmp_path: Path,
    fake_weave: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo: Final = _repo(tmp_path)
    base: Final = _git(repo, "rev-parse", "HEAD").strip()
    _git(repo, "checkout", "-qb", "jya0-test")
    _write(repo, "litellm/a.py", "def value():\n    return 2\n")
    custom: Final = _commit(repo, "custom change")
    _git(repo, "checkout", "-q", "--detach", base)
    _write(repo, "litellm/a.py", "def value():\n    return 3\n")
    upstream: Final = _commit(repo, "upstream change")
    _git(repo, "tag", "v9.9.9", upstream)
    _git(repo, "checkout", "-q", "jya0-test")

    start_status: Final = _invoke(
        monkeypatch,
        "--custom-branch",
        "jya0-test",
        "--upstream-tag",
        "v9.9.9",
        "--repo",
        str(repo),
    )
    assert start_status == 2
    assert _git(repo, "ls-files", "-u").strip() != ""

    _write(repo, "litellm/a.py", "def value():\n    return 3\n")
    _git(repo, "add", "-A")
    record_path: Final = tmp_path / "record.json"
    record_path.write_text(
        json.dumps(
            [
                {
                    "kind": "class_b",
                    "path": "litellm/a.py",
                    "reason": "upstream change accepted for this merge",
                }
            ]
        ),
        encoding="utf-8",
    )

    continue_status: Final = _invoke(
        monkeypatch,
        "--custom-branch",
        "jya0-test",
        "--upstream-tag",
        "v9.9.9",
        "--repo",
        str(repo),
        "--continue",
        "--record",
        str(record_path),
    )

    assert continue_status == 0
    parents: Final = _git(repo, "rev-list", "--parents", "-n", "1", "HEAD").split()
    assert parents[1:] == [custom, upstream]
    message: Final = _git(repo, "log", "-1", "--format=%B")
    assert "upstream change accepted for this merge" in message


def test_require_dev_gate_requires_passing_report_for_head(tmp_path: Path) -> None:
    repo: Final = _repo(tmp_path)
    head: Final = _git(repo, "rev-parse", "HEAD").strip()
    report_path: Final = repo / ".git" / "upstream-merge-verification.json"
    report_path.write_text(
        json.dumps({"version": 1, "head": head, "status": "passed"}),
        encoding="utf-8",
    )

    upstream_merge.require_dev_gate(repo, skip=False, reason=None)

    with pytest.raises(upstream_merge.VerificationError, match="expected"):
        report_path.write_text(
            json.dumps({"version": 1, "head": "deadbeef", "status": "passed"}),
            encoding="utf-8",
        )
        upstream_merge.require_dev_gate(repo, skip=False, reason=None)


def test_require_dev_gate_rejects_missing_or_failed_report(tmp_path: Path) -> None:
    repo: Final = _repo(tmp_path)
    with pytest.raises(upstream_merge.VerificationError, match="no dev verification report"):
        upstream_merge.require_dev_gate(repo, skip=False, reason=None)

    report_path: Final = repo / ".git" / "upstream-merge-verification.json"
    report_path.write_text(
        json.dumps({"version": 1, "head": _git(repo, "rev-parse", "HEAD").strip(), "status": "failed"}),
        encoding="utf-8",
    )
    with pytest.raises(upstream_merge.VerificationError, match="did not pass"):
        upstream_merge.require_dev_gate(repo, skip=False, reason=None)


def test_require_dev_gate_records_explicit_bypass_reason(tmp_path: Path) -> None:
    repo: Final = _repo(tmp_path)
    with pytest.raises(upstream_merge.VerificationError, match="non-empty"):
        upstream_merge.require_dev_gate(repo, skip=True, reason=" ")

    upstream_merge.require_dev_gate(repo, skip=True, reason="cluster maintenance window")
    bypass: Final = repo / ".git" / "upstream-merge-dev-gate-bypass.json"
    assert bypass.exists()
    text: Final = bypass.read_text(encoding="utf-8")
    assert "reason=cluster maintenance window" in text
    assert f"head={_git(repo, 'rev-parse', 'HEAD').strip()}" in text


def test_ensure_dev_gate_runs_verifier_then_accepts_passing_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo: Final = _repo(tmp_path)
    head: Final = _git(repo, "rev-parse", "HEAD").strip()
    calls: Final[list[list[str]]] = []
    real_run: Final = subprocess.run

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if not any("merge_dev_verify.py" in item for item in argv):
            return real_run(argv, **kwargs)
        calls.append(argv)
        report_path: Final = repo / ".git" / "upstream-merge-verification.json"
        report_path.write_text(
            json.dumps({"version": 1, "head": head, "status": "passed"}),
            encoding="utf-8",
        )
        return subprocess.CompletedProcess(args=argv, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(upstream_merge.subprocess, "run", fake_run)

    upstream_merge._ensure_dev_gate(repo, skip=False, reason=None)

    assert len(calls) == 1
    assert "scripts/merge_dev_verify.py" in calls[0]
