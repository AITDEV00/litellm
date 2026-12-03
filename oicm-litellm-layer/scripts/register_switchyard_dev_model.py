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

#: The three leaves the cascade routes between, in tier order. The aggregate
#: metadata is derived from these rows through the same admin API transport
#: the registration uses, so a leaf change surfaces at the next registration
#: run instead of surviving as a stale stamp on the parent row.
CASCADE_LEAVES: Final = (
    "deepseek-ai/DeepSeek-V4.1-Flash",
    "zai-org/GLM-5.3",
    "moonshotai/Kimi-K3.1-Pro",
)

#: Which leaves may serve image-carrying requests, mirroring the
#: `supports_images` declarations in the deployed switchyard.toml. The parent
#: advertises vision only when routing keeps such requests off every
#: image-disabled leaf, so this tuple is the eligibility contract, not a
#: capability guess: it must match the TOML or the stamp is a lie.
VISION_ELIGIBLE_LEAVES: Final = frozenset(
    {
        "deepseek-ai/DeepSeek-V4.1-Flash",
        "moonshotai/Kimi-K3.1-Pro",
    }
)

#: Efforts every cascade leaf accepts. Values outside this set stay out of the
#: public contract until live validation proves all three leaves take them.
SHARED_REASONING_EFFORTS: Final = ("low", "medium", "high")

#: OpenAI params the openai_like facade itself cannot accept: the gateway's
#: param gate rejects them before the request ever reaches the router, so
#: advertising them on the parent row would be a claim no caller can exercise.
#: `thinking` is in every leaf row because each leaf's provider integration
#: lists it, but the facade's own gate (OpenAIGPTConfig's base list plus
#: `allowed_openai_params`) does not include it; the effort field is the
#: facade's only reasoning control.
FACADE_REJECTED_PARAMS: Final = frozenset({"thinking"})

#: model_info fields the gateway owns, so the stamp neither writes nor flags
#: them. Rows read back from the gateway carry all of these plus the cost-map
#: schema's nullable pricing fields, which only ever hold None on this
#: zero-priced facade: an absent value is not a stale capability claim, so
#: only a non-None value outside the stamp counts as an orphaned field.
_GATEWAY_MANAGED_INFO_FIELDS: Final = frozenset(
    {
        "id",
        "db_model",
        "created_at",
        "created_by",
        "updated_at",
        "updated_by",
        "key",
        "litellm_provider",
        "member_auto_router",
        "blocked",
        "input_cost_per_token",
        "output_cost_per_token",
        "pricing_overrides",
        "direct_access",
        "access_via_team_ids",
    }
)


class AggregateConflict(ValueError):
    """Leaves disagree on a value the aggregate cannot truthfully combine."""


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
            "the concrete child completion is what costs money. "
            "Free router; billed per selected child model."
        ),
    ),
)


def _api_base(prod: bool = False) -> str:
    service = SWITCHYARD_PROD_SERVICE if prod else SWITCHYARD_DEV_SERVICE
    return f"http://{service}.{SWITCHYARD_NAMESPACE}.svc.cluster.local:{SWITCHYARD_PORT}/v1"


def _leaf_facts(rows: list[dict]) -> dict:
    """Derive the cascade's public metadata from the live leaf rows.

    Scalars are combined by exact agreement: a minimum over disagreeing
    leaves would advertise a window no leaf actually serves, so a conflict
    refuses registration rather than manufacturing a number. Vision is the one
    availability rule: the cascade routes image-carrying requests only among
    the leaves declared eligible, so the parent advertises it as soon as one
    eligible leaf accepts images. Efforts are the shared vocabulary every
    leaf must accept for the picker to be honest. Supported params are the
    intersection of the leaves' own lists: the cascade may serve any turn on
    any leaf, so a param only one leaf takes would be a claim the next
    fallback turn could violate.
    """
    leaves: dict[str, dict] = {}
    for row in rows:
        name = row.get("model_name")
        if name in CASCADE_LEAVES:
            leaves[name] = row.get("model_info") or {}
    missing = [name for name in CASCADE_LEAVES if name not in leaves]
    if missing:
        raise AggregateConflict(
            f"cannot derive {', '.join(missing)} capabilities: leaf rows are missing "
            "from /model/info; register or restore the leaves first"
        )

    def agreeing(field: str) -> object:
        values = {name: leaves[name].get(field) for name in CASCADE_LEAVES}
        distinct = set(values.values())
        if len(distinct) != 1:
            shown = ", ".join(f"{name}={value!r}" for name, value in values.items())
            raise AggregateConflict(
                f"cascade leaves disagree on {field}: {shown}; refusing to stamp a "
                "misleading aggregate onto the parent row"
            )
        return next(iter(distinct))

    limits = {
        "max_input_tokens": agreeing("max_input_tokens"),
        "max_output_tokens": agreeing("max_output_tokens"),
        "context_length": agreeing("context_length"),
        "mode": agreeing("mode"),
    }
    for name in CASCADE_LEAVES:
        if leaves[name].get("supports_function_calling") is False:
            raise AggregateConflict(
                f"leaf {name} disables function calling, which the cascade advertises "
                "on every turn; refusing to stamp tools support on the parent row"
            )
    if any(leaves[name].get("supports_reasoning") is False for name in CASCADE_LEAVES):
        raise AggregateConflict(
            "a cascade leaf disables reasoning, which the parent row advertises; refusing to stamp reasoning support"
        )
    for name in CASCADE_LEAVES:
        params = leaves[name].get("supported_openai_params") or []
        if "reasoning_effort" not in params:
            raise AggregateConflict(
                f"leaf {name} does not list reasoning_effort among its supported "
                "params, so the parent cannot forward the caller's effort to it"
            )
    vision = any(leaves[name].get("supports_vision") is True for name in VISION_ELIGIBLE_LEAVES)
    shared_params = (
        set.intersection(*(set(leaves[name].get("supported_openai_params") or []) for name in CASCADE_LEAVES))
        - FACADE_REJECTED_PARAMS
    )
    return {
        **limits,
        "supports_vision": vision,
        "supports_function_calling": True,
        "supports_reasoning": True,
        "reasoning_effort_levels": list(SHARED_REASONING_EFFORTS),
        "supported_openai_params": sorted(
            {"reasoning_effort", *(param for param in shared_params if param != "reasoning_effort")}
        ),
    }


def model_payload(
    model: SwitchyardModel,
    leaf_facts: dict | None = None,
    *,
    prod: bool = False,
) -> dict:
    """The exact `/model/new` body for one route group.

    Zero custom prices are load-bearing, not cosmetic: they are what makes
    LiteLLM ignore the provider cost header Switchyard attaches, so the parent
    row cannot invent a charge that double-bills the child call.

    `leaf_facts` derives the aggregate metadata block from the live leaf rows
    through the caller's transport; `None` builds the payload without it for
    tests of the static fields. The `allowed_openai_params` litellm param is
    the documented per-deployment admission for `reasoning_effort`, which the
    openai_like handler otherwise rejects before the request leaves the
    gateway.
    """
    model_info: dict = {"description": model.description}
    if leaf_facts is not None:
        model_info.update(leaf_facts)
    return {
        "model_name": model.model_name,
        "litellm_params": {
            "model": f"openai_like/{model.model_name}",
            "api_base": _api_base(prod=prod),
            "input_cost_per_token": 0.0,
            "output_cost_per_token": 0.0,
            "stream_timeout": 600,
            "timeout": 600,
            "allowed_openai_params": ["reasoning_effort"],
        },
        "model_info": model_info,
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

    def create(
        self,
        model: SwitchyardModel,
        leaf_facts: dict | None,
        *,
        prod: bool = False,
    ) -> str | None:
        created = self.send(
            self.base,
            self.key,
            "/model/new",
            method="POST",
            body=model_payload(model, leaf_facts, prod=prod),
        )
        return (created.get("model_info") or {}).get("id") or created.get("model_id")

    def delete(self, model_id: str) -> None:
        self.send(self.base, self.key, "/model/delete", method="POST", body={"id": model_id})


def _managed_rows(admin: GatewayAdmin, model_name: str) -> list[dict]:
    matches = [entry for entry in admin.list_models() if entry.get("model_name") == model_name]
    for entry in matches:
        if not (entry.get("model_info") or {}).get("id"):
            # A matching row without an id can neither be deleted through the
            # admin API nor verified afterward, whatever its other fields say,
            # so it is an error rather than a silently skipped or accepted row:
            # the operator must fix the row directly.
            raise ValueError(
                f"{model_name} has a matching registration without a model_info.id; "
                "delete it through the admin API before re-registering"
            )
    return matches


def _delete_all(admin: GatewayAdmin, model: SwitchyardModel) -> int:
    return _delete_all_rows(admin, _managed_rows(admin, model.model_name))


def _delete_all_rows(admin: GatewayAdmin, rows: list[dict]) -> int:
    removed = 0
    for entry in rows:
        model_id = (entry.get("model_info") or {}).get("id")
        try:
            admin.delete(model_id)
        except urllib.error.HTTPError as error:
            print(f"failed to delete {model_id}: {error}", file=sys.stderr)
            raise
        removed += 1
    return removed


def _matches_wanted(
    entry: dict,
    model: SwitchyardModel,
    leaf_facts: dict,
    *,
    prod: bool = False,
) -> bool:
    """Whether an existing row already declares what this script would write.

    The full metadata stamp is compared alongside litellm_params so a
    removed or changed capability cannot survive `--replace` as an orphaned
    value on an otherwise matching row: what the stamp no longer carries must
    be gone from the row too.
    """
    payload = model_payload(model, leaf_facts, prod=prod)
    params = entry.get("litellm_params") or {}
    if not all(params.get(name) == value for name, value in payload["litellm_params"].items()):
        return False
    stored_info = entry.get("model_info") or {}
    for field, value in payload["model_info"].items():
        if stored_info.get(field) != value:
            return False
    stale = (
        field
        for field, value in stored_info.items()
        if value is not None and field not in payload["model_info"] and field not in _GATEWAY_MANAGED_INFO_FIELDS
    )
    return next(iter(stale), None) is None


def sync_model(
    admin: GatewayAdmin,
    model: SwitchyardModel,
    *,
    replace: bool,
    prod: bool = False,
) -> int:
    """Create, keep, or replace one row; returns the process exit code for it."""
    rows = admin.list_models()
    leaf_facts = _leaf_facts(rows)
    existing = [entry for entry in rows if entry.get("model_name") == model.model_name]
    for entry in existing:
        if not (entry.get("model_info") or {}).get("id"):
            raise ValueError(
                f"{model.model_name} has a matching registration without a model_info.id; "
                "delete it through the admin API before re-registering"
            )
    if len(existing) == 1 and _matches_wanted(existing[0], model, leaf_facts, prod=prod):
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
            removed = _delete_all_rows(admin, existing)
        except urllib.error.HTTPError as error:
            print(
                f"{model.model_name} could not be cleared for replacement ({error}); "
                "the stale registration is still in place",
                file=sys.stderr,
            )
            return 1
        print(f"removed {removed} stale {model.model_name} registration(s)")

    model_id = admin.create(model, leaf_facts, prod=prod)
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
