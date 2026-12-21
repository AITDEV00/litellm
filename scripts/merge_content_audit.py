#!/usr/bin/env python3
"""Post-merge content-reversion audit for the OICM fork.

Compares the pre-merge custom branch with the merge result beyond same-path blob
equality. It covers the loss classes the original blob-only audit missed:

- Class A: files upstream never touched since the base whose result is upstream's
  blob. These are silent reverts of non-conflicted files and always fail.
- Class B: both sides changed a file (or upstream renamed it) and the merge result
  took upstream's blob wholesale. Every entry needs a resolution record.
- Partial loss: the result differs from both sides, but custom added lines or
  symbols are missing from it.
- Deletion: a file changed on the custom side before the merge is absent from the
  result, including files moved by an upstream rename.
- Symbol loss: an added function, class, type, or constant declaration from the
  custom diff no longer exists in the result.

The audit follows renames with ``git diff -M``, compares stable patch IDs, and
checks lockfiles and manifests as ordinary tracked files so a reverted dependency
line fails like any other custom line loss. ``--json`` emits a machine-readable
report for CI and the merge orchestrator.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from typing import Final, Literal, TypeAlias

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter
from typing_extensions import ReadOnly, TypedDict

_SCAN_PREFIXES: Final = (
    "litellm/",
    "litellm-rust/",
    "tests/",
    "ui/",
    "oicm-litellm-layer/",
    "scripts/",
    "db_scripts/",
)
_SCAN_FILES: Final = frozenset({"pyproject.toml", "uv.lock", "Cargo.toml", "Cargo.lock"})
_IGNORED_PREFIXES: Final = ("litellm/proxy/_experimental/out/", "oicm-litellm-layer/downloaded_sources/")
_SYMBOL_SUFFIXES: Final = frozenset({".py", ".rs", ".ts", ".tsx", ".js"})

FindingKind: TypeAlias = Literal[
    "class_a",
    "class_b",
    "partial_loss",
    "deletion",
    "symbol_loss",
]
_FINDING_ORDER: Final[tuple[FindingKind, ...]] = (
    "class_a",
    "class_b",
    "partial_loss",
    "deletion",
    "symbol_loss",
)

_TRIVIAL_LINES: Final = frozenset(
    {
        "",
        "{",
        "}",
        "(",
        ")",
        "[",
        "]",
        ",",
        "};",
        ");",
        "else:",
        "try:",
        "finally:",
    }
)

_SYMBOL_PATTERNS: Final = (
    re.compile(r"^\s*(?:async\s+)?def\s+([A-Za-z_]\w*)\s*\("),
    re.compile(r"^\s*class\s+([A-Za-z_]\w*)\b"),
    re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?fn\s+([A-Za-z_]\w*)\s*\("),
    re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:struct|enum|trait|type)\s+([A-Za-z_]\w*)\b"),
    re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:const|static)\s+([A-Z][A-Z0-9_]{2,})\b"),
)


class AllowedFinding(BaseModel):
    """A reviewed merge finding accepted with a reason in the resolution record."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: FindingKind
    path: str = Field(min_length=1)
    reason: str = Field(min_length=1)


_RECORD_ADAPTER: Final = TypeAdapter(tuple[AllowedFinding, ...])


@dataclass(frozen=True, slots=True)
class ChangedPath:
    status: str
    path: str
    old_path: str | None


@dataclass(frozen=True, slots=True)
class Finding:
    kind: FindingKind
    path: str
    detail: str
    lost_lines: int = 0


@dataclass(frozen=True, slots=True)
class AuditReport:
    base: str
    ours: str
    theirs: str
    result: str
    findings: tuple[Finding, ...]
    checked_files: int
    patch_id_matches: int

    def count(self, kind: FindingKind) -> int:
        return sum(1 for finding in self.findings if finding.kind == kind)

    def to_json(self) -> ReportJson:
        counts: CountsJson = {
            "checked_files": self.checked_files,
            "patch_id_matches": self.patch_id_matches,
            "class_a": self.count("class_a"),
            "class_b": self.count("class_b"),
            "partial_loss": self.count("partial_loss"),
            "deletion": self.count("deletion"),
            "symbol_loss": self.count("symbol_loss"),
        }
        findings: tuple[FindingJson, ...] = tuple(
            {
                "kind": finding.kind,
                "path": finding.path,
                "detail": finding.detail,
                "lost_lines": finding.lost_lines,
            }
            for finding in self.findings
        )
        return {
            "base": self.base,
            "ours": self.ours,
            "theirs": self.theirs,
            "result": self.result,
            "counts": counts,
            "findings": findings,
        }


class FindingJson(TypedDict):
    kind: ReadOnly[FindingKind]
    path: ReadOnly[str]
    detail: ReadOnly[str]
    lost_lines: ReadOnly[int]


class CountsJson(TypedDict):
    checked_files: ReadOnly[int]
    patch_id_matches: ReadOnly[int]
    class_a: ReadOnly[int]
    class_b: ReadOnly[int]
    partial_loss: ReadOnly[int]
    deletion: ReadOnly[int]
    symbol_loss: ReadOnly[int]


class ReportJson(TypedDict):
    base: ReadOnly[str]
    ours: ReadOnly[str]
    theirs: ReadOnly[str]
    result: ReadOnly[str]
    counts: ReadOnly[CountsJson]
    findings: ReadOnly[tuple[FindingJson, ...]]


@dataclass(frozen=True, slots=True)
class _ChangeAudit:
    findings: tuple[Finding, ...]
    checked: int
    patch_id_match: int


def _git_process(
    repo: Path,
    args: Sequence[str],
    *,
    input_bytes: bytes | None = None,
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        input=input_bytes,
        capture_output=True,
        timeout=60,
        check=False,
    )


def _git_text(repo: Path, *args: str) -> str:
    result = _git_process(repo, args)
    if result.returncode != 0:
        stderr = result.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git {' '.join(args)} failed: {stderr}")
    return result.stdout.decode("utf-8", errors="replace")


def _resolve_rev(repo: Path, ref: str) -> str:
    return _git_text(repo, "rev-parse", "--verify", ref).strip()


@lru_cache(maxsize=None)
def _file_bytes(repo: Path, rev: str, path: str) -> bytes | None:
    result = _git_process(repo, ("show", f"{rev}:{path}"))
    return result.stdout if result.returncode == 0 else None


@lru_cache(maxsize=None)
def _tracked_paths(repo: Path, rev: str) -> frozenset[str]:
    listing = _git_process(repo, ("ls-tree", "-r", "--name-only", "-z", rev))
    if listing.returncode != 0:
        stderr = listing.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git ls-tree {rev} failed: {stderr}")
    return frozenset(token.decode("utf-8", errors="replace") for token in listing.stdout.split(b"\0") if token)


def _diff_changes(repo: Path, left: str, right: str) -> tuple[ChangedPath, ...]:
    output = _git_process(repo, ("diff", "--name-status", "-z", "-M", left, right))
    if output.returncode != 0:
        stderr = output.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git diff --name-status {left} {right} failed: {stderr}")
    tokens = output.stdout.decode("utf-8", errors="replace").split("\0")
    changes: list[ChangedPath] = []
    index = 0
    while index < len(tokens):
        status = tokens[index]
        index += 1
        if not status:
            continue
        if status[0] in "RC":
            old_path = tokens[index]
            path = tokens[index + 1]
            index += 2
            changes.append(ChangedPath(status=status, path=path, old_path=old_path))
            continue
        path = tokens[index]
        index += 1
        changes.append(ChangedPath(status=status, path=path, old_path=None))
    return tuple(changes)


def _rename_map(repo: Path, left: str, right: str) -> Mapping[str, str]:
    return {
        change.old_path: change.path
        for change in _diff_changes(repo, left, right)
        if change.old_path is not None and change.status.startswith("R")
    }


def _in_scope(path: str) -> bool:
    if path.startswith(_IGNORED_PREFIXES):
        return False
    return path in _SCAN_FILES or path.startswith(_SCAN_PREFIXES)


def _changed_lines(
    repo: Path,
    base: str,
    ours: str,
    base_path: str,
    ours_path: str,
) -> tuple[str, ...]:
    paths: tuple[str, ...]
    if base_path == ours_path:
        paths = (base_path,)
    else:
        paths = (base_path, ours_path)
    diff = _git_text(
        repo,
        "diff",
        "--no-color",
        "--unified=0",
        "--no-ext-diff",
        "-M",
        base,
        ours,
        "--",
        *paths,
    )
    return tuple(line[1:] for line in diff.splitlines() if line.startswith("+") and not line.startswith("+++"))


def _patch_id(
    repo: Path,
    left: str,
    right: str,
    paths: tuple[str, ...],
) -> str | None:
    diff = _git_text(
        repo,
        "diff",
        "--no-color",
        "--unified=3",
        "--no-ext-diff",
        "-M",
        left,
        right,
        "--",
        *paths,
    )
    if not diff.strip():
        return None
    result = _git_process(repo, ("patch-id", "--stable"), input_bytes=diff.encode("utf-8"))
    if result.returncode != 0:
        return None
    tokens = result.stdout.decode("utf-8", errors="replace").split()
    return tokens[0] if tokens else None


def _significant_lines(lines: Sequence[str]) -> tuple[str, ...]:
    stripped = tuple(line.strip() for line in lines)
    return tuple(
        line
        for line in stripped
        if len(line) >= 4 and line not in _TRIVIAL_LINES and not line.startswith("#") and not line.startswith("//")
    )


def _symbols(lines: Sequence[str]) -> frozenset[str]:
    names: list[str] = []
    for line in lines:
        for pattern in _SYMBOL_PATTERNS:
            match = pattern.match(line)
            if match is not None:
                names.append(match.group(1))
    return frozenset(names)


def _symbol_text(path: str) -> bool:
    return Path(path).suffix in _SYMBOL_SUFFIXES


def _target_result_path(
    change: ChangedPath,
    result_paths: frozenset[str],
    ours_to_result: Mapping[str, str],
    base_to_result: Mapping[str, str],
    base_to_theirs: Mapping[str, str],
) -> str | None:
    if change.path in result_paths:
        return change.path
    if change.path in ours_to_result:
        return ours_to_result[change.path]
    base_path = change.old_path or change.path
    if base_path in base_to_result:
        return base_to_result[base_path]
    if base_path in base_to_theirs:
        candidate = base_to_theirs[base_path]
        if candidate in result_paths:
            return candidate
    return None


def _deletion_detail(
    base_bytes: bytes | None,
    ours_bytes: bytes | None,
) -> str:
    if base_bytes is None:
        return "custom-added file missing from merge result"
    if ours_bytes is not None and ours_bytes != base_bytes:
        return "custom-edited file missing from merge result"
    return "file missing from merge result"


def _audit_change(
    repo: Path,
    change: ChangedPath,
    base: str,
    ours: str,
    theirs: str,
    result: str,
    result_paths: frozenset[str],
    ours_to_result: Mapping[str, str],
    base_to_result: Mapping[str, str],
    base_to_theirs: Mapping[str, str],
) -> _ChangeAudit:
    base_path = change.old_path or change.path
    ours_path = change.path
    result_path = _target_result_path(
        change,
        result_paths,
        ours_to_result,
        base_to_result,
        base_to_theirs,
    )
    base_bytes = _file_bytes(repo, base, base_path)
    ours_bytes = _file_bytes(repo, ours, ours_path)

    if result_path is None:
        return _ChangeAudit(
            findings=(Finding("deletion", ours_path, _deletion_detail(base_bytes, ours_bytes)),),
            checked=1,
            patch_id_match=0,
        )
    result_bytes = _file_bytes(repo, result, result_path)
    if result_bytes is None:
        return _ChangeAudit(
            findings=(Finding("deletion", result_path, _deletion_detail(base_bytes, ours_bytes)),),
            checked=1,
            patch_id_match=0,
        )

    if base_path == ours_path and ours_bytes == base_bytes:
        return _ChangeAudit(findings=(), checked=1, patch_id_match=0)

    theirs_path = base_to_theirs.get(base_path, base_path)
    theirs_bytes = _file_bytes(repo, theirs, theirs_path)
    findings: tuple[Finding, ...] = ()

    if ours_bytes is None:
        findings = (Finding("deletion", ours_path, "custom file is absent from the pre-merge tip"),)
    elif theirs_bytes is not None and theirs_bytes == base_bytes:
        if result_bytes == theirs_bytes and result_bytes != ours_bytes:
            findings = (
                Finding(
                    "class_a",
                    result_path,
                    "upstream did not change this file since the base, but the result uses the upstream/base blob",
                ),
            )
    elif result_bytes == theirs_bytes and result_bytes != ours_bytes:
        findings = (
            Finding(
                "class_b",
                result_path,
                "both sides changed this file (or upstream renamed it), and the result took the upstream blob wholesale",
            ),
        )
    elif result_bytes == base_bytes and base_bytes is not None:
        findings = (
            Finding(
                "class_b",
                result_path,
                "the result reverted this file to the pre-merge base content while upstream had changed it",
            ),
        )
    elif result_bytes != ours_bytes:
        custom_lines = _significant_lines(_changed_lines(repo, base, ours, base_path, ours_path))
        result_text = result_bytes.decode("utf-8", errors="replace")
        result_line_set = {line.strip() for line in result_text.splitlines()}
        missing_lines = tuple(line for line in custom_lines if line not in result_line_set)
        partial_findings: list[Finding] = []
        if missing_lines:
            sample = missing_lines[0][:100]
            partial_findings.append(
                Finding(
                    "partial_loss",
                    result_path,
                    f"{len(missing_lines)} custom added line(s) missing; example: {sample!r}",
                    lost_lines=len(missing_lines),
                )
            )
        if _symbol_text(result_path):
            base_text = "" if base_bytes is None else base_bytes.decode("utf-8", errors="replace")
            added_symbols = _symbols(_changed_lines(repo, base, ours, base_path, ours_path))
            new_symbols = added_symbols - _symbols(tuple(base_text.splitlines()))
            result_symbols = _symbols(tuple(result_text.splitlines()))
            missing_symbols = tuple(sorted(new_symbols - result_symbols))
            if missing_symbols:
                partial_findings.append(
                    Finding(
                        "symbol_loss",
                        result_path,
                        f"custom added symbol(s) missing: {', '.join(missing_symbols)}",
                    )
                )
        findings = tuple(partial_findings)

    custom_pid = _patch_id(
        repo,
        base,
        ours,
        (base_path, ours_path) if base_path != ours_path else (base_path,),
    )
    result_pid = (
        _patch_id(
            repo,
            theirs,
            result,
            (theirs_path, result_path) if theirs_path != result_path else (result_path,),
        )
        if theirs_bytes is not None
        else None
    )
    patch_id_match = 1 if custom_pid is not None and custom_pid == result_pid else 0
    return _ChangeAudit(findings=findings, checked=1, patch_id_match=patch_id_match)


def audit(
    repo: Path,
    base_ref: str,
    ours_ref: str,
    theirs_ref: str,
    result_ref: str,
) -> AuditReport:
    base = _resolve_rev(repo, base_ref)
    ours = _resolve_rev(repo, ours_ref)
    theirs = _resolve_rev(repo, theirs_ref)
    result = _resolve_rev(repo, result_ref)

    result_paths = _tracked_paths(repo, result)
    ours_to_result = _rename_map(repo, ours, result)
    base_to_result = _rename_map(repo, base, result)
    base_to_theirs = _rename_map(repo, base, theirs)

    changes = tuple(
        change
        for change in _diff_changes(repo, base, ours)
        if not change.status.startswith("D")
        and _in_scope(change.path)
        and (change.old_path is None or _in_scope(change.old_path))
    )
    audits = tuple(
        _audit_change(
            repo,
            change,
            base,
            ours,
            theirs,
            result,
            result_paths,
            ours_to_result,
            base_to_result,
            base_to_theirs,
        )
        for change in changes
    )
    findings = tuple(finding for change_audit in audits for finding in change_audit.findings)
    return AuditReport(
        base=base,
        ours=ours,
        theirs=theirs,
        result=result,
        findings=findings,
        checked_files=sum(change_audit.checked for change_audit in audits),
        patch_id_matches=sum(change_audit.patch_id_match for change_audit in audits),
    )


def load_record(path: Path) -> tuple[AllowedFinding, ...]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    return _RECORD_ADAPTER.validate_python(raw)


def filter_record(
    report: AuditReport,
    allowed: tuple[AllowedFinding, ...],
) -> tuple[AuditReport, tuple[AllowedFinding, ...]]:
    allowed_pairs = {(finding.kind, finding.path): finding for finding in allowed}

    def is_allowed(finding: Finding) -> bool:
        return (finding.kind, finding.path) in allowed_pairs

    kept = tuple(finding for finding in report.findings if not is_allowed(finding))
    used = tuple(
        allowed_finding
        for allowed_finding in allowed
        if any(
            finding.kind == allowed_finding.kind and finding.path == allowed_finding.path for finding in report.findings
        )
    )
    return replace(report, findings=kept), used


def _merge_commit_inputs(repo: Path, commit_ref: str) -> tuple[str, str, str, str]:
    result = _resolve_rev(repo, commit_ref)
    parents = _git_text(repo, "rev-list", "--parents", "-n", "1", result).split()
    if len(parents) != 3:
        raise RuntimeError(f"{commit_ref} is not a two-parent merge commit")
    ours = _resolve_rev(repo, parents[1])
    theirs = _resolve_rev(repo, parents[2])
    base = _resolve_rev(repo, _git_text(repo, "merge-base", ours, theirs).strip())
    return base, ours, theirs, result


def print_report(report: AuditReport) -> None:
    class_a = tuple(finding for finding in report.findings if finding.kind == "class_a")
    class_b = tuple(finding for finding in report.findings if finding.kind == "class_b")
    partial = tuple(finding for finding in report.findings if finding.kind == "partial_loss")
    deleted = tuple(finding for finding in report.findings if finding.kind == "deletion")
    symbols = tuple(finding for finding in report.findings if finding.kind == "symbol_loss")

    if class_a:
        sys.stdout.write("CLASS A: non-conflicted files reverted to upstream content (git would have kept ours):\n")
        for finding in class_a:
            sys.stdout.write(f"  {finding.path}: {finding.detail}\n")
    else:
        sys.stdout.write("CLASS A: none (no silent revert of non-conflicted files).\n")

    if class_b:
        sys.stdout.write("CLASS B: both-sides-edited files resolved wholesale to upstream (classify each):\n")
        for finding in class_b:
            sys.stdout.write(f"  {finding.path}: {finding.detail}\n")
    else:
        sys.stdout.write("CLASS B: none (no wholesale upstream takeover with custom lines lost).\n")

    if partial:
        sys.stdout.write("PARTIAL LOSS: result kept some custom changes but dropped custom lines:\n")
        for finding in sorted(partial, key=lambda item: item.lost_lines, reverse=True):
            sys.stdout.write(f"  {finding.lost_lines:5d} lines lost  {finding.path}: {finding.detail}\n")

    if deleted:
        sys.stdout.write("DELETION: files changed on the custom side are absent from the result:\n")
        for finding in deleted:
            sys.stdout.write(f"  {finding.path}: {finding.detail}\n")

    if symbols:
        sys.stdout.write("SYMBOL LOSS: custom-added symbols are absent from the result:\n")
        for finding in symbols:
            sys.stdout.write(f"  {finding.path}: {finding.detail}\n")

    sys.stdout.write(
        f"\nsummary: {len(class_a)} class A, {len(class_b)} class B, "
        f"{len(partial)} partial loss, {len(deleted)} deletion, {len(symbols)} symbol loss; "
        f"{report.checked_files} files checked, {report.patch_id_matches} patch IDs matched.\n"
    )


def main() -> int:
    parser: Final = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", help="merge-base ref between the custom branch and the upstream tag")
    parser.add_argument("--ours", help="pre-merge custom tip (merge commit's first parent)")
    parser.add_argument("--theirs", help="upstream tag merged in (merge commit's second parent)")
    parser.add_argument("--result", help="post-merge ref to audit (the merge commit, or HEAD later)")
    parser.add_argument("--commit", help="audit a two-parent merge commit directly; derives the other refs")
    parser.add_argument("--record", type=Path, help="JSON resolution record of accepted findings")
    parser.add_argument("--json", action="store_true", help="emit the audit as JSON")
    parser.add_argument("--strict", action="store_true", help="fail when any finding remains after the record")
    parser.add_argument("--repo", default=".", type=Path, help="repository root")
    args: Final = parser.parse_args()

    if args.commit is None:
        missing = tuple(name for name in ("base", "ours", "theirs", "result") if getattr(args, name) is None)
        if missing:
            parser.error(
                f"--commit or all of --base/--ours/--theirs/--result are required (missing: {', '.join(missing)})"
            )
        base_ref, ours_ref, theirs_ref, result_ref = args.base, args.ours, args.theirs, args.result
    else:
        base_ref, ours_ref, theirs_ref, result_ref = _merge_commit_inputs(args.repo, args.commit)

    report = audit(args.repo, base_ref, ours_ref, theirs_ref, result_ref)
    if args.record is not None:
        report, _ = filter_record(report, load_record(args.record))

    if args.json:
        sys.stdout.write(json.dumps(report.to_json(), indent=2, sort_keys=True) + "\n")
    else:
        print_report(report)

    if report.count("class_a"):
        return 1
    if args.strict and report.findings:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
