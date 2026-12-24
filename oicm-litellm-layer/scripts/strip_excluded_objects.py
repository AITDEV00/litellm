#!/usr/bin/env python3
# ruff: noqa: T201  -- CLI: prints the render guard result
"""Assert a rendered overlay contains no apply-excluded objects.

The rustfs bootstrap Job lives in its own per-environment kustomization, not the
main overlays. The apply inventory (scripts/release_apply_inventory.py) still
declares bootstrap Jobs excluded, so this gate makes that rule executable: it
renders the main overlay, rejects any apply-excluded object with a non-zero
exit, and otherwise writes the unchanged render to the scoped output file.

Usage:
    python3 scripts/strip_excluded_objects.py rendered.yaml scoped.yaml
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Final

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))

import release_apply_inventory as inv  # noqa: E402


def _excluded_keys() -> frozenset[tuple[str, str]]:
    return frozenset((obj.kind, obj.name) for obj in inv.inventory() if obj.lifecycle == inv.EXCLUDED)


def main() -> int:
    if len(sys.argv) != 3:
        print(__doc__, file=sys.stderr)
        return 2
    src: Final = Path(sys.argv[1])
    dst: Final = Path(sys.argv[2])

    documents: Final = tuple(doc for doc in yaml.safe_load_all(src.read_text()) if isinstance(doc, dict))
    excluded: Final = _excluded_keys()
    leaked: Final = tuple(
        sorted(
            (str(doc.get("kind")), str((doc.get("metadata") or {}).get("name")))
            for doc in documents
            if (str(doc.get("kind")), str((doc.get("metadata") or {}).get("name"))) in excluded
        )
    )
    if leaked:
        names: Final = ", ".join(f"{kind}/{name}" for kind, name in leaked)
        print(f"ERROR: rendered overlay contains apply-excluded objects: {names}", file=sys.stderr)
        return 1

    parts: Final = ("---\n" + yaml.safe_dump(doc, sort_keys=True) for doc in documents)
    dst.write_text("".join(parts))
    print("render contains no apply-excluded objects", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
