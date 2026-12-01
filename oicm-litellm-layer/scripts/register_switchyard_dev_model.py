#!/usr/bin/env python3
# ruff: noqa: T201  -- CLI: reports the registration it created or removed
"""Register or remove the dev `adeo/auto` model that fronts Switchyard.

The gateway model row is the only thing that makes the router reachable, and it
lives in the database rather than in a manifest. That makes it the easiest part
of the deployment to forget during a rebuild or a rollback, so it is scripted
against the admin API instead of being clicked in the UI.

Two deliberate properties:

* the parent is priced at exactly zero, because the child inference calls it
  causes are the real charge. Switchyard returns a provider cost header, and
  LiteLLM only ignores it when an explicit custom price is configured, which is
  what the zero rates below are for.
* the deployment is `openai_like`, because that handler keeps an existing
  canonical `Authorization` instead of overwriting it. `openai` would replace the
  caller's credential with its own, which would re-key every child call away from
  the caller.

Usage:
    python3 scripts/register_switchyard_dev_model.py --base http://localhost:14001
    python3 scripts/register_switchyard_dev_model.py --base http://localhost:14001 --delete
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from typing import Final

MODEL_NAME: Final = "adeo/auto"
UPSTREAM_MODEL: Final = "openai_like/adeo/auto"
SWITCHYARD_SERVICE: Final = "switchyard-dev"
SWITCHYARD_NAMESPACE: Final = "adeo-litellm"
SWITCHYARD_PORT: Final = 8800

_MASTER_KEY_SECRET: Final = "litellm-master-key-dev"
_MASTER_KEY_DATA_KEY: Final = "master-key"


def _master_key() -> str:
    """Read the dev master key from its Secret without printing it."""
    result = subprocess.run(
        [
            "kubectl",
            "-n",
            SWITCHYARD_NAMESPACE,
            "get",
            "secret",
            _MASTER_KEY_SECRET,
            "-o",
            f"jsonpath={{.data.{_MASTER_KEY_DATA_KEY}}}",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    import base64

    return base64.b64decode(result.stdout.strip()).decode()


def _request(base: str, path: str, key: str, *, method: str, body: dict | None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(
        f"{base}{path}",
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.loads(response.read().decode())


def _model_payload() -> dict:
    return {
        "model_name": MODEL_NAME,
        "litellm_params": {
            "model": UPSTREAM_MODEL,
            "api_base": (
                f"http://{SWITCHYARD_SERVICE}.{SWITCHYARD_NAMESPACE}.svc.cluster.local"
                f":{SWITCHYARD_PORT}/v1"
            ),
            "input_cost_per_token": 0.0,
            "output_cost_per_token": 0.0,
            "stream_timeout": 600,
            "timeout": 600,
        },
        "model_info": {
            "description": (
                "Dev-only Switchyard router. Zero-priced orchestration facade: the "
                "concrete child completion is what costs money."
            ),
        },
    }


def _find_existing(base: str, key: str) -> list[dict]:
    info = _request(base, "/model/info", key, method="GET", body=None)
    return [
        entry
        for entry in info.get("data", [])
        if entry.get("model_name") == MODEL_NAME
    ]


def _delete_all(base: str, key: str) -> int:
    removed = 0
    for entry in _find_existing(base, key):
        model_id = (entry.get("model_info") or {}).get("id")
        if not model_id:
            continue
        try:
            _request(base, "/model/delete", key, method="POST", body={"id": model_id})
        except urllib.error.HTTPError as error:
            print(f"failed to delete {model_id}: {error}", file=sys.stderr)
            continue
        removed += 1
    return removed


def _create(base: str, key: str) -> str | None:
    created = _request(base, "/model/new", key, method="POST", body=_model_payload())
    return (created.get("model_info") or {}).get("id") or created.get("model_id")


def _matches_wanted(entry: dict) -> bool:
    """Whether an existing row already declares the params this script would write."""
    params = entry.get("litellm_params") or {}
    wanted = _model_payload()["litellm_params"]
    return all(params.get(name) == value for name, value in wanted.items())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True, help="dev gateway base URL")
    parser.add_argument(
        "--delete",
        action="store_true",
        help="remove the registration instead of creating it",
    )
    parser.add_argument(
        "--replace",
        action="store_true",
        help="delete an existing registration that differs before creating the wanted one",
    )
    parser.add_argument(
        "--key",
        default=os.environ.get("LITELLM_MASTER_KEY"),
        help="master key; defaults to reading the dev Secret",
    )
    args = parser.parse_args(argv)

    key = args.key or _master_key()

    if args.delete:
        removed = _delete_all(args.base, key)
        print(f"removed {removed} {MODEL_NAME} registration(s)")
        return 0

    existing = _find_existing(args.base, key)
    if len(existing) == 1 and _matches_wanted(existing[0]):
        model_id = (existing[0].get("model_info") or {}).get("id")
        print(f"{MODEL_NAME} already registered as wanted (model_id={model_id})")
        return 0
    if existing and not args.replace:
        model_ids = [(e.get("model_info") or {}).get("id") for e in existing]
        print(
            f"{MODEL_NAME} is registered {len(existing)} time(s) with different params "
            f"(model_id={model_ids}); re-run with --replace to rewrite it",
            file=sys.stderr,
        )
        return 1
    if existing:
        removed = _delete_all(args.base, key)
        print(f"removed {removed} stale {MODEL_NAME} registration(s)")

    model_id = _create(args.base, key)
    print(f"created {MODEL_NAME} (model_id={model_id})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
