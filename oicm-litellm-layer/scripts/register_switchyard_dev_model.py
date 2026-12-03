#!/usr/bin/env python3
# ruff: noqa: T201  -- CLI: reports the registrations it created or removed
"""Register or remove the dev Switchyard model group on the gateway.

One model row makes the router reachable: `adeo/auto`, the three-tier stage
cascade. It lives in the database rather than in a manifest, which makes it
the easiest part of the deployment to forget during a rebuild or a rollback,
so it is scripted against the admin API instead of being clicked in the UI.

Three deliberate properties:

* the parent is priced at exactly zero, because the child inference calls it
  causes are the real charge. Switchyard returns a provider cost header, and
  LiteLLM only ignores it when an explicit custom price is configured, which is
  what the zero rates below are for.
* the deployment is `openai_like`, because that handler keeps an existing
  canonical `Authorization` instead of overwriting it. `openai` would replace the
  caller's credential with its own, which would re-key every child call away from
  the caller.
* the row points at the in-cluster Switchyard Service. Switchyard selects the
  route by the model id in the request path.

Usage:
    python3 scripts/register_switchyard_dev_model.py --base http://localhost:14001
    python3 scripts/register_switchyard_dev_model.py --base http://localhost:14001 --delete
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final

SWITCHYARD_DEV_SERVICE: Final = "switchyard-dev"
SWITCHYARD_PROD_SERVICE: Final = "switchyard-prod"
SWITCHYARD_NAMESPACE: Final = "adeo-litellm"
SWITCHYARD_PORT: Final = 8800

_MASTER_KEY_SECRET: Final = "litellm-master-key-dev"
_PROD_MASTER_KEY_SECRET: Final = "litellm-master-key"
_MASTER_KEY_DATA_KEY: Final = "master-key"


@dataclass(frozen=True, slots=True)
class SwitchyardModel:
    """One gateway model row that fronts Switchyard."""

    model_name: str
    description: str


MODELS: Final = (
    SwitchyardModel(
        model_name="adeo/auto",
        description=(
            "Switchyard stage cascade. Zero-priced orchestration facade: "
            "the concrete child completion is what costs money."
        ),
    ),
)


def _api_base(prod: bool = False) -> str:
    service = SWITCHYARD_PROD_SERVICE if prod else SWITCHYARD_DEV_SERVICE
    return f"http://{service}.{SWITCHYARD_NAMESPACE}.svc.cluster.local:{SWITCHYARD_PORT}/v1"


def model_payload(model: SwitchyardModel, *, prod: bool = False) -> dict:
    """The exact `/model/new` body for one route group.

    Zero custom prices are load-bearing, not cosmetic: they are what makes
    LiteLLM ignore the provider cost header Switchyard attaches, so the parent
    row cannot invent a charge that double-bills the child call.
    """
    return {
        "model_name": model.model_name,
        "litellm_params": {
            "model": f"openai_like/{model.model_name}",
            "api_base": _api_base(prod=prod),
            "input_cost_per_token": 0.0,
            "output_cost_per_token": 0.0,
            "stream_timeout": 600,
            "timeout": 600,
        },
        "model_info": {"description": model.description},
    }


def _master_key(secret_name: str = _MASTER_KEY_SECRET) -> str:
    """Read the master key from its Secret without printing it."""
    result = subprocess.run(
        [
            "kubectl",
            "-n",
            SWITCHYARD_NAMESPACE,
            "get",
            "secret",
            secret_name,
            "-o",
            f"jsonpath={{.data.{_MASTER_KEY_DATA_KEY}}}",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return base64.b64decode(result.stdout.strip()).decode()


def _http_json(base: str, key: str, path: str, *, method: str, body: dict | None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(
        f"{base}{path}",
        data=data,
        method=method,
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.loads(response.read().decode())


@dataclass(frozen=True, slots=True)
class GatewayAdmin:
    """Admin-API client, injectable so tests never reach a real gateway."""

    base: str
    key: str
    send: Callable[..., dict]

    def list_models(self) -> list[dict]:
        info = self.send(self.base, self.key, "/model/info", method="GET", body=None)
        return list(info.get("data") or [])

    def create(self, model: SwitchyardModel, *, prod: bool = False) -> str | None:
        created = self.send(self.base, self.key, "/model/new", method="POST", body=model_payload(model, prod=prod))
        return (created.get("model_info") or {}).get("id") or created.get("model_id")

    def delete(self, model_id: str) -> None:
        self.send(self.base, self.key, "/model/delete", method="POST", body={"id": model_id})


def _find_existing(admin: GatewayAdmin, model: SwitchyardModel) -> list[dict]:
    matches = [entry for entry in admin.list_models() if entry.get("model_name") == model.model_name]
    for entry in matches:
        if not (entry.get("model_info") or {}).get("id"):
            # A matching row without an id can neither be deleted through the
            # admin API nor verified afterward, whatever its other fields say,
            # so it is an error rather than a silently skipped or accepted row:
            # the operator must fix the row directly.
            raise ValueError(
                f"{model.model_name} has a matching registration without a model_info.id; "
                "delete it through the admin API before re-registering"
            )
    return matches


def _delete_all(admin: GatewayAdmin, model: SwitchyardModel) -> int:
    removed = 0
    for entry in _find_existing(admin, model):
        model_id = (entry.get("model_info") or {}).get("id")
        try:
            admin.delete(model_id)
        except urllib.error.HTTPError as error:
            print(f"failed to delete {model_id}: {error}", file=sys.stderr)
            raise
        removed += 1
    return removed


def _matches_wanted(entry: dict, model: SwitchyardModel, *, prod: bool = False) -> bool:
    """Whether an existing row already declares the params this script would write."""
    params = entry.get("litellm_params") or {}
    wanted = model_payload(model, prod=prod)["litellm_params"]
    return all(params.get(name) == value for name, value in wanted.items())


def sync_model(admin: GatewayAdmin, model: SwitchyardModel, *, replace: bool, prod: bool = False) -> int:
    """Create, keep, or replace one row; returns the process exit code for it."""
    existing = _find_existing(admin, model)
    if len(existing) == 1 and _matches_wanted(existing[0], model, prod=prod):
        model_id = (existing[0].get("model_info") or {}).get("id")
        print(f"{model.model_name} already registered as wanted (model_id={model_id})")
        return 0
    if existing and not replace:
        model_ids = [(entry.get("model_info") or {}).get("id") for entry in existing]
        print(
            f"{model.model_name} is registered {len(existing)} time(s) with different params "
            f"(model_id={model_ids}); re-run with --replace to rewrite it",
            file=sys.stderr,
        )
        return 1
    if existing:
        try:
            removed = _delete_all(admin, model)
        except urllib.error.HTTPError as error:
            print(
                f"{model.model_name} could not be cleared for replacement ({error}); "
                "the stale registration is still in place",
                file=sys.stderr,
            )
            return 1
        print(f"removed {removed} stale {model.model_name} registration(s)")

    model_id = admin.create(model, prod=prod)
    print(f"created {model.model_name} (model_id={model_id})")
    return 0


def main(
    argv: list[str] | None = None,
    *,
    transport: Callable[..., dict] = _http_json,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True, help="dev gateway base URL")
    parser.add_argument(
        "--delete",
        action="store_true",
        help="remove the registrations instead of creating them",
    )
    parser.add_argument(
        "--replace",
        action="store_true",
        help="delete an existing registration that differs before creating the wanted one",
    )
    parser.add_argument(
        "--prod",
        action="store_true",
        help="register on the prod gateway: reads the prod master-key Secret",
    )
    parser.add_argument(
        "--key",
        default=os.environ.get("LITELLM_MASTER_KEY"),
        help="master key; defaults to reading the dev Secret (prod Secret with --prod)",
    )
    args = parser.parse_args(argv)

    secret = _PROD_MASTER_KEY_SECRET if args.prod else _MASTER_KEY_SECRET
    admin = GatewayAdmin(base=args.base, key=args.key or _master_key(secret), send=transport)

    if args.delete:
        for model in MODELS:
            removed = _delete_all(admin, model)
            print(f"removed {removed} {model.model_name} registration(s)")
        return 0

    # Every row is attempted: a failure on one route must not silently leave the
    # other half-registered and reported as success, so the worst code wins.
    return max(
        (sync_model(admin, model, replace=args.replace, prod=args.prod) for model in MODELS),
        default=0,
    )


if __name__ == "__main__":
    sys.exit(main())
