#!/usr/bin/env python3
# ruff: noqa: T201  -- CLI: prints the apply plan and guard result
"""Guarded apply entry point for the OICM layer overlays.

Every prod apply must pass the explicit approval guard before any kubectl call
runs. The guard also rejects renders that contain apply-excluded objects, and
the bootstrap target additionally verifies that its ConfigMap and Secret
references resolve in the corresponding main overlay render.

Usage:
    python3 scripts/guarded_apply.py dev
    python3 scripts/guarded_apply.py prod --target gateway
    python3 scripts/guarded_apply.py dev --target bootstrap
    python3 scripts/guarded_apply.py prod --target bootstrap
    python3 scripts/guarded_apply.py prod --check-only
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Final

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))

import release_apply_inventory as inv  # noqa: E402

_LAYER_ROOT: Final = Path(__file__).resolve().parents[1]
_PROD_SERVICEMONITOR: Final = "deploy/prod/litellm-servicemonitor.yaml"
_TARGETS: Final = ("gateway", "bootstrap")


def _render(kubectl: str, overlay: str) -> str:
    result: Final = subprocess.run(
        [kubectl, "kustomize", overlay],
        cwd=_LAYER_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"{kubectl} kustomize {overlay} failed:\n{result.stderr}")
    return result.stdout


def _documents(rendered: str) -> tuple[dict[str, object], ...]:
    return tuple(doc for doc in yaml.safe_load_all(rendered) if isinstance(doc, dict))


def _key(document: Mapping[str, object]) -> tuple[str, str]:
    metadata = document.get("metadata")
    name = metadata.get("name") if isinstance(metadata, dict) else None
    return str(document.get("kind", "")), str(name or "")


def _check_no_excluded(documents: tuple[dict[str, object], ...], env: str) -> None:
    excluded: Final = {(obj.kind, obj.name) for obj in inv.inventory() if obj.lifecycle == inv.EXCLUDED}
    leaked: Final = tuple(sorted(_key(doc) for doc in documents if _key(doc) in excluded))
    if leaked:
        raise RuntimeError(f"{env} gateway render contains apply-excluded objects: {leaked}")


def _bootstrap_configmap_refs(document: Mapping[str, object]) -> tuple[str, ...]:
    pod = (((document.get("spec") or {}).get("template") or {}).get("spec") or {})
    if not isinstance(pod, dict):
        return ()
    return tuple(
        str(volume["configMap"]["name"])
        for volume in pod.get("volumes") or ()
        if isinstance(volume, dict)
        and isinstance(volume.get("configMap"), dict)
        and volume["configMap"].get("name")
    )


def _bootstrap_secret_refs(document: Mapping[str, object]) -> tuple[str, ...]:
    pod = (((document.get("spec") or {}).get("template") or {}).get("spec") or {})
    if not isinstance(pod, dict):
        return ()
    containers = tuple(pod.get("containers") or ()) + tuple(pod.get("initContainers") or ())
    return tuple(
        str(secret_ref["name"])
        for container in containers
        if isinstance(container, dict)
        for entry in container.get("env") or ()
        if isinstance(entry, dict)
        for secret_ref in (((entry.get("valueFrom") or {}).get("secretKeyRef") or {}),)
        if isinstance(secret_ref, dict) and secret_ref.get("name")
    )


def _check_bootstrap_order(
    documents: tuple[dict[str, object], ...], main_documents: tuple[dict[str, object], ...], env: str
) -> None:
    main_configmaps: Final = {_key(doc)[1] for doc in main_documents if _key(doc)[0] == "ConfigMap"}
    main_secrets: Final = {_key(doc)[1] for doc in main_documents if _key(doc)[0] == "Secret"}
    missing: Final = tuple(
        f"ConfigMap/{name} not in {env} main overlay"
        for document in documents
        for name in sorted(set(_bootstrap_configmap_refs(document)) - main_configmaps)
    ) + tuple(
        f"Secret/{name} not in {env} main overlay"
        for document in documents
        for name in sorted(set(_bootstrap_secret_refs(document)) - main_secrets)
    )
    if missing:
        raise RuntimeError(
            "bootstrap Job references objects the main overlay does not render; "
            f"apply deploy/overlays/{env} first: {list(missing)}"
        )


def _check_bootstrap_render(documents: tuple[dict[str, object], ...], env: str) -> None:
    excluded: Final = {(obj.kind, obj.name) for obj in inv.inventory() if obj.lifecycle == inv.EXCLUDED}
    if not documents:
        raise RuntimeError(f"{env} bootstrap overlay rendered no objects")
    unexpected: Final = tuple(sorted(_key(doc) for doc in documents if _key(doc) not in excluded))
    if unexpected:
        raise RuntimeError(f"{env} bootstrap overlay rendered non-excluded objects: {unexpected}")


def _apply_file(kubectl: str, path: str) -> int:
    return subprocess.run([kubectl, "apply", "-f", path], cwd=_LAYER_ROOT, check=False).returncode


def _apply_stdin(kubectl: str, rendered: str) -> int:
    return subprocess.run(
        [kubectl, "apply", "-f", "-"],
        cwd=_LAYER_ROOT,
        input=rendered,
        text=True,
        check=False,
    ).returncode


def main(argv: list[str] | None = None) -> int:
    parser: Final = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("env", choices=("dev", "prod"))
    parser.add_argument("--target", choices=_TARGETS, default="gateway")
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="run the approval guard only and exit before rendering or applying",
    )
    parser.add_argument(
        "--kubectl",
        default=os.environ.get("LITELLM_KUBECTL", "kubectl"),
        help="kubectl binary to invoke (default: $LITELLM_KUBECTL or kubectl)",
    )
    args: Final = parser.parse_args(argv)

    allowed, message = inv.check_apply_guard(args.env, os.environ)
    print(message, file=sys.stdout if allowed else sys.stderr)
    if not allowed:
        return 1
    if args.check_only:
        return 0

    if args.target == "bootstrap":
        try:
            rendered = _render(args.kubectl, f"deploy/overlays/{args.env}/rustfs-bootstrap")
            documents = _documents(rendered)
            _check_bootstrap_render(documents, args.env)
            _check_bootstrap_order(documents, _documents(_render(args.kubectl, f"deploy/overlays/{args.env}")), args.env)
        except RuntimeError as error:
            print(error, file=sys.stderr)
            return 1
        print(f"applying {args.env} rustfs-bootstrap overlay")
        return _apply_stdin(args.kubectl, rendered)

    try:
        rendered = _render(args.kubectl, f"deploy/overlays/{args.env}")
        _check_no_excluded(_documents(rendered), args.env)
    except RuntimeError as error:
        print(error, file=sys.stderr)
        return 1
    print(f"applying {args.env} gateway overlay")
    status: Final = _apply_stdin(args.kubectl, rendered)
    if status != 0:
        return status
    if args.env == "prod":
        print(f"applying {_PROD_SERVICEMONITOR}")
        return _apply_file(args.kubectl, _PROD_SERVICEMONITOR)
    return 0


if __name__ == "__main__":
    sys.exit(main())
