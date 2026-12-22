#!/usr/bin/env python3
# ruff: noqa: T201  -- CLI: prints the inventory of what it wrote

"""Keep the committed Switchyard config and hook copies in one place.

Three artifacts duplicate a file that also exists on its own:

* ``deploy/dev/switchyard/switchyard.toml`` is the canonical dev routing config,
  and ``deploy/dev/switchyard/configmap.yaml`` embeds the same bytes so the pod
  can mount it. Drift means the running router silently serves a different
  topology from the one the reviews read.
* ``deploy/prod/switchyard/switchyard.toml`` is the canonical prod routing
  config, and ``deploy/prod/switchyard/configmap.yaml`` embeds the same bytes
  for the prod pod. The same drift rule applies.
* ``hooks/switchyard_forward_auth.py`` is the canonical hook source, and
  ``deploy/base/shared/litellm-hooks.yaml`` embeds it under a YAML block scalar.
  Drift means the reviewed hook is not the hook the gateway imports.

Rather than assert two copies stay equal by hand, one side is derived from the
other here, and ``--check`` fails when a committed copy is stale. The copy is
byte-exact: the YAML block scalar is re-indented line for line with no
reformatting, no trailing-whitespace trimming, and no docstring removal, so the
embedded module is character-for-character the reviewed one.

This script does NOT touch the other hooks in that ConfigMap. Their embedded
copies predate this generator and are not byte-equal to their sources; see
``tests/deploy/test_switchyard_dev_config.py`` for the recorded state and the
rule that new drift cannot be added.

Usage:
    python3 scripts/sync_switchyard_dev_config.py            # rewrite the copies
    python3 scripts/sync_switchyard_dev_config.py --check    # fail if stale
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Final

_LAYER_ROOT: Final = Path(__file__).resolve().parents[1]

HOOK_SOURCE: Final = _LAYER_ROOT / "hooks" / "switchyard_forward_auth.py"
HOOKS_CONFIGMAP: Final = _LAYER_ROOT / "deploy" / "base" / "shared" / "litellm-hooks.yaml"
HOOK_KEY: Final = "switchyard_forward_auth.py"

TOML_SOURCE: Final = _LAYER_ROOT / "deploy" / "dev" / "switchyard" / "switchyard.toml"
TOML_CONFIGMAP: Final = _LAYER_ROOT / "deploy" / "dev" / "switchyard" / "configmap.yaml"
TOML_KEY: Final = "switchyard.toml"

PROD_TOML_SOURCE: Final = _LAYER_ROOT / "deploy" / "prod" / "switchyard" / "switchyard.toml"
PROD_TOML_CONFIGMAP: Final = _LAYER_ROOT / "deploy" / "prod" / "switchyard" / "configmap.yaml"

_INDENT: Final = "    "

# YAML's literal block style clips the block to at most one trailing newline, so
# a source file ending in a blank line cannot be expressed with plain `|`. In
# that case the generator switches the header to `|+`, which keeps every trailing
# newline, and otherwise leaves it as `|`. The header is therefore part of what
# the generator owns, not a fixed prefix.
_HEADER_CLIP: Final = "|"
_HEADER_KEEP: Final = "|+"


def _header(source: str) -> str:
    return _HEADER_KEEP if source.endswith("\n\n") else _HEADER_CLIP


def encode_block_scalar(source: str) -> str:
    """Render `source` as the body of a YAML block scalar at four spaces.

    A YAML block scalar preserves text verbatim modulo the indent it strips, so
    re-indenting every non-blank line by four spaces round-trips exactly. Blank
    lines stay empty rather than carrying the indent, which is what the literal
    style expects and what the committed files already do.

    Trailing newlines are the one place the two literal styles differ: `|` clips
    to a single newline and `|+` keeps them all, so the caller must pair this
    body with `_header(source)`.
    """
    rendered: list[str] = []
    for line in source.splitlines(keepends=True):
        body = line.rstrip("\n")
        rendered.append(f"{_INDENT}{body}\n" if body.strip() else "\n")
    return "".join(rendered)


def _block_bounds(text: str, key: str) -> tuple[int, int, int] | None:
    """Return the header start, body start, and body end of one block scalar.

    A block scalar's body runs from the line after its `key: |` header up to the
    next line that is neither indented nor blank, which is where the next YAML
    key starts. Matching that structural boundary, rather than searching for a
    sentinel, keeps the slice correct for any body content.
    """
    for marker in (f"  {key}: {_HEADER_CLIP}\n", f"  {key}: {_HEADER_KEEP}\n"):
        header_start = text.find(marker)
        if header_start >= 0:
            break
    else:
        return None
    body_start = header_start + len(marker)
    cursor = body_start
    while cursor < len(text):
        newline = text.find("\n", cursor)
        if newline < 0:
            return header_start, body_start, len(text)
        line = text[cursor:newline]
        if line.strip() and not line.startswith(" "):
            return header_start, body_start, cursor
        cursor = newline + 1
    return header_start, body_start, len(text)


def embedded_block(text: str, key: str) -> str:
    bounds = _block_bounds(text, key)
    if bounds is None:
        raise SystemExit(f"could not find a `{key}` block scalar")
    _, start, end = bounds
    return text[start:end]


def rewrite_block(text: str, key: str, body: str, header: str) -> str:
    bounds = _block_bounds(text, key)
    if bounds is None:
        raise SystemExit(f"could not find a `{key}` block scalar")
    header_start, start, end = bounds
    return f"{text[:header_start]}  {key}: {header}\n{body}{text[end:]}"


def _expected_block(source: Path) -> tuple[str, str]:
    text = source.read_text()
    return _header(text), encode_block_scalar(text)


def expected_hook_block() -> tuple[str, str]:
    return _expected_block(HOOK_SOURCE)


def expected_toml_block() -> tuple[str, str]:
    return _expected_block(TOML_SOURCE)


def expected_prod_toml_block() -> tuple[str, str]:
    return _expected_block(PROD_TOML_SOURCE)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="report stale copies and exit non-zero instead of rewriting them",
    )
    args = parser.parse_args(argv)

    hook_text = HOOKS_CONFIGMAP.read_text()
    toml_text = TOML_CONFIGMAP.read_text()
    prod_toml_text = PROD_TOML_CONFIGMAP.read_text()

    stale: list[str] = []
    for path, text, (header, body), key in (
        (HOOKS_CONFIGMAP, hook_text, expected_hook_block(), HOOK_KEY),
        (TOML_CONFIGMAP, toml_text, expected_toml_block(), TOML_KEY),
        (PROD_TOML_CONFIGMAP, prod_toml_text, expected_prod_toml_block(), TOML_KEY),
    ):
        # The header is part of the contract, not cosmetic: `|` clips trailing
        # newlines and `|+` keeps them, so a header that does not match the body's
        # need silently truncates the embedded file.
        if embedded_block(text, key) != body or f"  {key}: {header}\n" not in text:
            stale.append(f"{path.relative_to(_LAYER_ROOT)} ({key})")

    if args.check:
        if stale:
            print("Embedded copies are stale; run without --check to regenerate:")
            for entry in stale:
                print(f"  {entry}")
            return 1
        print("Embedded Switchyard config and hook match their sources.")
        return 0

    if not stale:
        print("Already in sync; nothing to write.")
        return 0

    hook_header, hook_body = expected_hook_block()
    toml_header, toml_body = expected_toml_block()
    prod_toml_header, prod_toml_body = expected_prod_toml_block()
    HOOKS_CONFIGMAP.write_text(rewrite_block(hook_text, HOOK_KEY, hook_body, hook_header))
    TOML_CONFIGMAP.write_text(rewrite_block(toml_text, TOML_KEY, toml_body, toml_header))
    PROD_TOML_CONFIGMAP.write_text(rewrite_block(prod_toml_text, TOML_KEY, prod_toml_body, prod_toml_header))
    for entry in stale:
        print(f"rewrote {entry}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
