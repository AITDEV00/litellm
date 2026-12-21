#!/usr/bin/env python3
"""Deterministic orchestrator for merging an upstream tag into a custom branch.

The merge keeps the custom branch as the first parent and the upstream tag as the
second parent. Preflight refuses a dirty tree, wrong branch, missing or stale weave
driver, and rerere/zdiff3 misconfiguration. The merge is invoked without a pipe and
left in progress when conflicts remain. ``--continue`` verifies the merge direction,
runs ``weave check`` against the unresolved stages, audits the staged result with
``merge_content_audit``, applies the reviewed resolution record, and creates the
merge commit only when the gate is clean.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import merge_content_audit
from pydantic import BaseModel, ConfigDict

_WEAVE_VERSION: str = "weave 0.7.1"
_STATE_NAME: str = "upstream-merge-state.json"
_MESSAGE_NAME: str = "upstream-merge-message.txt"
_DEV_REPORT_NAME: str = "upstream-merge-verification.json"
_DEV_BYPASS_NAME: str = "upstream-merge-dev-gate-bypass.json"


class MergeState(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    custom_branch: str
    upstream_tag: str
    ours: str
    theirs: str
    base: str


class PreflightError(RuntimeError):
    pass


class VerificationError(RuntimeError):
    pass


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if result.returncode != 0:
        stderr = result.stderr.strip()
        raise PreflightError(f"git {' '.join(args)} failed: {stderr}")
    return result.stdout


def _git_dir(repo: Path) -> Path:
    git_dir = _git(repo, "rev-parse", "--git-dir").strip()
    path = Path(git_dir)
    return path if path.is_absolute() else repo / path


def _state_path(repo: Path) -> Path:
    return _git_dir(repo) / _STATE_NAME


def _message_path(repo: Path) -> Path:
    return _git_dir(repo) / _MESSAGE_NAME


def _resolve(repo: Path, ref: str) -> str:
    return _git(repo, "rev-parse", "--verify", ref).strip()


def _repo_python(repo: Path) -> str:
    venv_python = repo / ".venv" / "bin" / "python"
    return str(venv_python) if venv_python.exists() else sys.executable


def _ensure_clean(repo: Path) -> None:
    status = _git(repo, "status", "--porcelain")
    if status.strip():
        raise PreflightError("working tree is dirty; commit, stash, or move unrelated changes before merging")


def _ensure_branch(repo: Path, custom_branch: str) -> None:
    branch = _git(repo, "symbolic-ref", "--short", "HEAD").strip()
    if branch != custom_branch:
        raise PreflightError(f"expected branch {custom_branch}, found {branch}")


def _ensure_weave(repo: Path) -> None:
    if shutil.which("weave") is None or shutil.which("weave-driver") is None:
        raise PreflightError("weave and weave-driver must be on PATH; run scripts/install_weave.sh and weave setup")
    version = subprocess.run(
        ["weave", "--version"],
        cwd=repo,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if version.returncode != 0 or version.stdout.strip() != _WEAVE_VERSION:
        found = version.stdout.strip() or version.stderr.strip()
        raise PreflightError(f"expected {_WEAVE_VERSION}, found {found!r}")
    driver = _git(repo, "config", "--get", "merge.weave.driver")
    if "weave-driver" not in driver:
        raise PreflightError("git merge.weave.driver is not configured; run weave setup")
    tracked = _git(repo, "ls-files").splitlines()
    python_file = next((path for path in tracked if path.endswith(".py")), None)
    if python_file is None:
        raise PreflightError("no tracked Python file available to verify weave attributes")
    attributes = _git(repo, "check-attr", "merge", "--", python_file)
    if "merge: weave" not in attributes:
        raise PreflightError(f"{python_file} is not assigned merge=weave in .gitattributes")
    rerere = _git(repo, "config", "--bool", "--get", "rerere.enabled")
    if rerere.strip() != "true":
        raise PreflightError("rerere.enabled must be true for this workflow")
    conflict_style = _git(repo, "config", "--get", "merge.conflictstyle")
    if conflict_style.strip() != "zdiff3":
        raise PreflightError("merge.conflictstyle must be zdiff3 for this workflow")


def preflight(repo: Path, custom_branch: str, upstream_tag: str) -> MergeState:
    _ensure_clean(repo)
    _ensure_branch(repo, custom_branch)
    _ensure_weave(repo)
    ours = _resolve(repo, f"refs/heads/{custom_branch}")
    theirs = _resolve(repo, f"{upstream_tag}^{{commit}}")
    base = _git(repo, "merge-base", ours, theirs).strip()
    if base == theirs:
        raise PreflightError(f"{upstream_tag} is already an ancestor of {custom_branch}")
    return MergeState(
        custom_branch=custom_branch,
        upstream_tag=upstream_tag,
        ours=ours,
        theirs=theirs,
        base=base,
    )


def _merge_in_progress(repo: Path) -> tuple[str, str]:
    head = _resolve(repo, "HEAD")
    merge_head = _resolve(repo, "MERGE_HEAD")
    return head, merge_head


def _completed_merge_commit(repo: Path, state: MergeState) -> bool:
    head = _resolve(repo, "HEAD")
    if head == state.ours:
        return False
    parents = _git(repo, "rev-list", "--parents", "-n", "1", "HEAD").split()
    if parents[1:] != [state.ours, state.theirs]:
        raise VerificationError(
            f"HEAD {head} is not the expected merge commit of {state.ours} and {state.theirs}"
        )
    return True


def _verify_direction(repo: Path, state: MergeState) -> None:
    head, merge_head = _merge_in_progress(repo)
    if head != state.ours or merge_head != state.theirs:
        raise VerificationError(
            f"merge direction changed: HEAD={head} MERGE_HEAD={merge_head}, "
            f"expected ours={state.ours} theirs={state.theirs}"
        )


def _unmerged(repo: Path) -> tuple[str, ...]:
    output = _git(repo, "ls-files", "-u")
    return tuple(path for path in output.splitlines() if path)


def _run_weave_check(repo: Path) -> None:
    result = subprocess.run(
        ["weave", "check"],
        cwd=repo,
        check=False,
    )
    if result.returncode == 1:
        raise VerificationError("weave check reported findings; resolve them before committing")
    if result.returncode != 0:
        raise VerificationError(f"weave check could not verify the resolution (exit {result.returncode})")


def _run_verify_cmd(repo: Path, command: str) -> None:
    result = subprocess.run(["sh", "-c", command], cwd=repo, check=False)
    if result.returncode != 0:
        raise VerificationError(f"verify command failed with exit {result.returncode}: {command}")


def _run_static_gate(repo: Path) -> None:
    """Run the required static merge gates on the staged tree.

    The hosted CI workflow runs these gates on merge commits without a cluster;
    local merges run them here before the merge commit is created. The live dev
    matrix is a separate post-commit requirement.
    """
    python = _repo_python(repo)
    commands: tuple[tuple[tuple[str, ...], str], ...] = (
        ((python, "scripts/merge_dependency_audit.py", "--repo", "."), "dependency audit"),
        (
            (python, "-m", "pytest", "tests/unit/proxy/test_oicm_drop_detection.py", "-q"),
            "Python drop detection",
        ),
        (
            (python, "-m", "pytest", "oicm-litellm-layer/tests/contracts/test_contract_registry.py", "-q"),
            "contract registry",
        ),
        (
            (python, "-m", "pytest", "oicm-litellm-layer/tests/controller/test_models.py", "-q"),
            "controller model detection",
        ),
    )
    for argv, label in commands:
        result = subprocess.run(argv, cwd=repo, check=False)
        if result.returncode != 0:
            raise VerificationError(f"{label} failed with exit {result.returncode}")
    if shutil.which("npm") is not None:
        ui_dir = repo / "ui" / "litellm-dashboard"
        if not (ui_dir / "node_modules").is_dir():
            raise VerificationError(
                "UI drop detection needs ui/litellm-dashboard/node_modules; run npm ci in that directory"
            )
        result = subprocess.run(
            ["npm", "--prefix", str(ui_dir), "run", "test:drop-detection"],
            cwd=repo,
            check=False,
        )
        if result.returncode != 0:
            raise VerificationError(f"UI drop detection failed with exit {result.returncode}")
    else:
        raise VerificationError("npm is required for UI drop detection")


def require_dev_gate(repo: Path, *, skip: bool, reason: str | None) -> None:
    """Require a passing dev verification report for the commit just created.

    The live dev gate cannot run on hosted CI runners (no cluster kubeconfig).
    An emergency bypass is explicit, reason-bearing, and recorded next to the
    merge state so the omission stays auditable.
    """
    head = _git(repo, "rev-parse", "HEAD").strip()
    if skip:
        if not reason or not reason.strip():
            raise VerificationError("--skip-dev-gate requires a non-empty --skip-dev-gate-reason")
        bypass_path = _git_dir(repo) / _DEV_BYPASS_NAME
        bypass_path.write_text(
            f"head={head}\nreason={reason.strip()}\nrecorded_at={datetime.now(timezone.utc).isoformat()}\n",
            encoding="utf-8",
        )
        return
    report_path = _git_dir(repo) / _DEV_REPORT_NAME
    if not report_path.exists():
        raise VerificationError(
            f"no dev verification report for {head}; run `make merge-verify-dev` in oicm-litellm-layer, then retry"
        )
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise VerificationError(f"dev verification report is not valid JSON: {exc}") from exc
    if not isinstance(report, dict) or report.get("head") != head:
        raise VerificationError(
            f"dev verification report is for {report.get('head') if isinstance(report, dict) else None!r}, expected {head!r}"
        )
    if report.get("status") != "passed":
        raise VerificationError(f"dev verification did not pass: {report.get('error', report.get('status'))}")


def _ensure_dev_gate(repo: Path, *, skip: bool, reason: str | None) -> None:
    if skip:
        require_dev_gate(repo, skip=True, reason=reason)
        return
    try:
        require_dev_gate(repo, skip=False, reason=None)
        return
    except VerificationError as missing_or_failed:
        sys.stdout.write(f"{missing_or_failed}; running live dev verification now...\n")
    result = subprocess.run(
        [_repo_python(repo), "scripts/merge_dev_verify.py", "--repo", "."],
        cwd=repo,
        check=False,
    )
    if result.returncode != 0:
        require_dev_gate(repo, skip=False, reason=None)
    require_dev_gate(repo, skip=False, reason=None)


def _resolution_record(path: Path | None) -> tuple[merge_content_audit.AllowedFinding, ...]:
    if path is None:
        return ()
    return merge_content_audit.load_record(path)


def _commit_message(
    state: MergeState,
    accepted: tuple[merge_content_audit.AllowedFinding, ...],
) -> str:
    lines = [
        f"chore: merge upstream {state.upstream_tag} into {state.custom_branch}",
        "",
        f"Upstream tag: {state.upstream_tag}",
        f"Merge base: {state.base}",
        f"Custom tip: {state.ours}",
    ]
    if accepted:
        lines.extend(("", "Accepted merge audit findings:"))
        lines.extend(f"- {item.kind} {item.path}: {item.reason}" for item in accepted)
    lines.extend(("", "Co-authored-by: Copilot <223556219+Copilot@users.noreply.github.com>", ""))
    return "\n".join(lines)


def finalize(
    repo: Path,
    record_path: Path | None,
    verify_cmd: str | None,
    *,
    skip_static_gate: bool = False,
    skip_dev_gate: bool = False,
    skip_dev_gate_reason: str | None = None,
) -> int:
    state = MergeState.model_validate_json(_state_path(repo).read_text(encoding="utf-8"))
    _ensure_branch(repo, state.custom_branch)
    if _completed_merge_commit(repo, state):
        _ensure_dev_gate(repo, skip=skip_dev_gate, reason=skip_dev_gate_reason)
        _state_path(repo).unlink(missing_ok=True)
        return 0
    _verify_direction(repo, state)

    unmerged = _unmerged(repo)
    if unmerged:
        sys.stdout.write(f"unresolved conflicts remain ({len(unmerged)} paths):\n")
        for path in unmerged:
            sys.stdout.write(f"  {path}\n")
        return 2

    _run_weave_check(repo)
    _git(repo, "add", "-A")
    if not skip_static_gate:
        _run_static_gate(repo)
    if verify_cmd is not None:
        _run_verify_cmd(repo, verify_cmd)

    result_tree = _git(repo, "write-tree").strip()
    report = merge_content_audit.audit(
        repo,
        state.base,
        state.ours,
        state.theirs,
        result_tree,
    )
    filtered, accepted = merge_content_audit.filter_record(report, _resolution_record(record_path))
    if filtered.findings:
        merge_content_audit.print_report(filtered)
        sys.stdout.write("\nFAIL: merge audit found unclassified issues; resolve or record them before committing.\n")
        return 1

    message_path = _message_path(repo)
    message_path.write_text(_commit_message(state, accepted), encoding="utf-8")
    try:
        _git(repo, "commit", "-F", str(message_path))
    finally:
        message_path.unlink(missing_ok=True)

    parents = _git(repo, "rev-list", "--parents", "-n", "1", "HEAD").split()
    if parents[1:] != [state.ours, state.theirs]:
        raise VerificationError(f"merge commit parents are {parents[1:]}, expected {[state.ours, state.theirs]}")
    _ensure_dev_gate(repo, skip=skip_dev_gate, reason=skip_dev_gate_reason)
    _state_path(repo).unlink(missing_ok=True)
    return 0


def start(repo: Path, custom_branch: str, upstream_tag: str) -> int:
    state = preflight(repo, custom_branch, upstream_tag)
    _state_path(repo).write_text(state.model_dump_json(indent=2), encoding="utf-8")

    result = subprocess.run(
        ["git", "merge", "--no-commit", "--no-ff", state.theirs],
        cwd=repo,
        check=False,
    )
    head, merge_head = _merge_in_progress(repo)
    if head != state.ours or merge_head != state.theirs:
        raise VerificationError(
            f"merge direction changed: HEAD={head} MERGE_HEAD={merge_head}, "
            f"expected ours={state.ours} theirs={state.theirs}"
        )
    unmerged = _unmerged(repo)
    if unmerged or result.returncode != 0:
        sys.stdout.write(
            f"merge stopped with {len(unmerged)} conflicted path(s); resolve them, then re-run with --continue\n"
        )
        return 2
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--custom-branch", required=True, help="checked-out custom branch to merge into")
    parser.add_argument("--upstream-tag", required=True, help="upstream tag or ref to merge")
    parser.add_argument("--continue", dest="continue_merge", action="store_true", help="finalize an in-progress merge")
    parser.add_argument("--record", type=Path, help="JSON resolution record for accepted audit findings")
    parser.add_argument("--verify-cmd", help="command to run on the staged merged tree before commit")
    parser.add_argument("--skip-static-gate", action="store_true", help="skip the static gate (tests only)")
    parser.add_argument("--skip-dev-gate", action="store_true", help="bypass the post-commit dev verification gate")
    parser.add_argument("--skip-dev-gate-reason", help="reason recorded for a dev gate bypass")
    parser.add_argument("--repo", default=".", type=Path, help="repository root")
    args = parser.parse_args()

    try:
        if args.continue_merge:
            return finalize(
                args.repo,
                args.record,
                args.verify_cmd,
                skip_static_gate=args.skip_static_gate,
                skip_dev_gate=args.skip_dev_gate,
                skip_dev_gate_reason=args.skip_dev_gate_reason,
            )
        status = start(args.repo, args.custom_branch, args.upstream_tag)
        if status == 0:
            return finalize(
                args.repo,
                args.record,
                args.verify_cmd,
                skip_static_gate=args.skip_static_gate,
                skip_dev_gate=args.skip_dev_gate,
                skip_dev_gate_reason=args.skip_dev_gate_reason,
            )
        return status
    except (PreflightError, VerificationError) as error:
        sys.stderr.write(f"ERROR: {error}\n")
        return 1


if __name__ == "__main__":
    sys.exit(main())
