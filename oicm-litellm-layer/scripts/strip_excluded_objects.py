#!/usr/bin/env python3
# ruff: noqa: T201  -- CLI: prints what it stripped
"""Strip apply-excluded objects from a rendered multi-document YAML.

The overlays render the rustfs bootstrap Job on every kustomize build, but
the release apply inventory (scripts/release_apply_inventory.py) declares
bootstrap Jobs excluded: their mc:latest pin is unpinned and running bucket
setup is a separate operator decision, never a side effect of a gateway
release apply. This filter makes that rule executable: the scoped apply
targets render the overlay, pipe it through this script, and apply only what
the inventory admits.

Usage:
    python3 scripts/strip_excluded_objects.py rendered.yaml scoped.yaml

Objects are matched by kind plus name, so a renamed Job stops being stripped
loudly (the apply would then create it and the release review sees it in the
diff), rather than silently.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Final

import yaml

# Mirrors the EXCLUDED-lifecycle bootstrap Jobs in release_apply_inventory.py.
# Keep the two lists in sync; test_release_apply_inventory.py asserts the
# inventory side, test_rollback_package.py-adjacent deploy tests assert this.
STRIPPED: Final[frozenset[tuple[str, str]]] = frozenset(
    {
        ("Job", "litellm-rustfs-bootstrap"),
        ("Job", "litellm-rustfs-bootstrap-dev"),
    }
)


def main() -> int:
    if len(sys.argv) != 3:
        print(__doc__, file=sys.stderr)
        return 2
    src: Final = Path(sys.argv[1])
    dst: Final = Path(sys.argv[2])

    docs: list[dict] = []
    stripped: list[str] = []
    for doc in yaml.safe_load_all(src.read_text()):
        if doc is None:
            continue
        key = (str(doc.get("kind")), str(doc.get("metadata", {}).get("name")))
        if key in STRIPPED:
            stripped.append("/".join(key))
            continue
        docs.append(doc)

    parts: list[str] = []
    for doc in docs:
        parts.append("---\n" + yaml.safe_dump(doc, sort_keys=True))
    dst.write_text("".join(parts))

    if stripped:
        print(f"stripped excluded objects: {', '.join(stripped)}", file=sys.stderr)
    else:
        print("no excluded objects present in the render", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
