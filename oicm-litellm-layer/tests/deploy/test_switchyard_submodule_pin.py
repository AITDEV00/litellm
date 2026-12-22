"""The pinned Switchyard commit must be fetchable, so the submodule URL is a rule.

`vendor/switchyard` is pinned to a commit that only exists on the AITDEV00
fork's `jya0-switchyard-v1.108.21` branch: NVIDIA upstream has no
`stage_cascade` algorithm at all. The dev deployment configures `adeo/auto` as a
`stage_cascade` or `stage_cascade_tiers` route, so a checkout that resolves the submodule from
upstream can build a router that refuses to load its own config. That failure is
delayed and confusing (a failed `--dry-run` or a CrashLoop after deploy), which
is exactly why it is checked here instead.

The check is derived, not a hardcoded digest: it reads what the committed config
requires and fails if the submodule URL cannot supply it. Changing the route type
back to `stage_router` would legitimately relax it.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Final

import pytest

_LAYER_ROOT: Final = Path(__file__).resolve().parents[2]
_REPO_ROOT: Final = _LAYER_ROOT.parent
_GITMODULES: Final = _REPO_ROOT / ".gitmodules"
_SWITCHYARD_TOML: Final = _LAYER_ROOT / "deploy" / "dev" / "switchyard" / "switchyard.toml"

_SUBMODULE: Final = "vendor/switchyard"
_FORK_URL: Final = "https://github.com/AITDEV00/Switchyard.git"
_UPSTREAM_URL: Final = "https://github.com/NVIDIA-NeMo/Switchyard.git"
_FORK_BRANCH: Final = "jya0-switchyard-v1.108.21"

_ROUTE_TYPE: Final = re.compile(r"^\s*type\s*=\s*\"(\w+)\"\s*$", re.MULTILINE)
_STAGE_CASCADE_ROUTE_TYPES: Final = frozenset({"stage_cascade", "stage_cascade_tiers"})


def _submodule_url() -> str:
    result = subprocess.run(
        ["git", "config", "-f", str(_GITMODULES), f"submodule.{_SUBMODULE}.url"],
        capture_output=True,
        text=True,
        check=True,
        cwd=_REPO_ROOT,
    )
    return result.stdout.strip()


def _configured_route_types() -> set[str]:
    return set(_ROUTE_TYPE.findall(_SWITCHYARD_TOML.read_text()))


def test_submodule_points_at_the_fork_not_upstream() -> None:
    """A fresh clone must fetch the branch that actually carries the pin."""
    assert _submodule_url() == _FORK_URL
    assert _submodule_url() != _UPSTREAM_URL


def test_the_stage_cascade_route_type_forces_the_fork_requirement() -> None:
    """Guard the premise: if this route type ever leaves, the URL rule may relax."""
    route_types = _configured_route_types()

    assert route_types & _STAGE_CASCADE_ROUTE_TYPES, (
        "deploy/dev/switchyard/switchyard.toml no longer configures a "
        "stage_cascade route; the fork-only submodule URL rule and its "
        "rationale need revisiting"
    )


def test_fork_url_serves_the_branch_that_carries_the_pin() -> None:
    """The fork must carry the pinned commit on the reviewed branch.

    The pin does not have to be the branch tip (a fix may land on top of it),
    but it must be reachable from `jya0-switchyard-v1.108.21`, or a fresh
    checkout cannot fetch the commit the committed config requires.

    This is the one network-dependent check in the layer suite. It is skipped
    rather than failed when the fork is unreachable, because an offline CI box
    cannot prove a fetch either way, and a skip is honest about that.
    """
    remote = subprocess.run(
        ["git", "ls-remote", _FORK_URL, f"refs/heads/{_FORK_BRANCH}"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if remote.returncode != 0:
        pytest.skip(f"fork unreachable: {remote.stderr.strip()}")

    tip_sha = remote.stdout.split()[0]
    # The local submodule checkout is at the pinned commit, so the pin is
    # fetchable exactly when the advertised branch tip descends from it.
    ancestry = subprocess.run(
        ["git", "merge-base", "--is-ancestor", "HEAD", tip_sha],
        capture_output=True,
        text=True,
        cwd=_REPO_ROOT / "vendor" / "switchyard",
    )
    assert ancestry.returncode == 0, (
        f"pinned {_SUBMODULE} commit is not reachable from the fork's "
        f"{_FORK_BRANCH} tip {tip_sha}; a fresh checkout could not fetch "
        "the commit the committed config requires"
    )
