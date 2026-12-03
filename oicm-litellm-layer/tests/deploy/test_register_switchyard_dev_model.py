"""The dev Switchyard model registration must be scripted, idempotent, and exact.

One gateway row makes Switchyard reachable (`adeo/auto`, the three-tier stage
cascade). It is database state, not a manifest, so the only thing that keeps it
correct across rebuilds and rollbacks is this script. These tests drive it
through an injected transport: nothing here opens a socket.

What they pin, and why each one matters:

* the row is created pointing at the shared Switchyard Service with the route
  name in the path
* the row carries zero custom pricing, which is what makes LiteLLM ignore the
  provider cost header Switchyard returns and stops the parent from
  double-billing a child call
* a second run with an already-correct row writes nothing, so `make deploy` is
  safe to repeat
* a differing row is refused without `--replace` and rewritten with it, so an
  operator cannot silently lose a working registration
* a matching row without a `model_info.id` is an error, not a silently skipped
  row: it can neither be deleted through the admin API nor reported as removed
* a failed deletion fails the run, so a stale row cannot be quietly left behind
  while the script reports success
"""

from __future__ import annotations

import sys
import urllib.error
from pathlib import Path
from typing import Final

import pytest

_SCRIPTS: Final = Path(__file__).resolve().parents[2] / "scripts"
sys.path.insert(0, str(_SCRIPTS))

import register_switchyard_dev_model as reg  # noqa: E402  -- needs the sys.path entry above

_AUTO: Final = "adeo/auto"


class FakeGateway:
    """In-memory stand-in for the LiteLLM admin API, recording every call."""

    def __init__(self, rows: list[dict] | None = None) -> None:
        self.rows: list[dict] = list(rows or [])
        self.calls: list[tuple[str, str]] = []
        self._next_id = 0
        self.fail_deletes = False

    def transport(self, _base: str, _key: str, path: str, *, method: str, body: dict | None) -> dict:
        self.calls.append((method, path))
        if path == "/model/info":
            return {"data": list(self.rows)}
        if path == "/model/new":
            assert body is not None
            self._next_id += 1
            model_id = f"id-{self._next_id}"
            self.rows.append(
                {
                    "model_name": body["model_name"],
                    "litellm_params": body["litellm_params"],
                    "model_info": {"id": model_id},
                }
            )
            return {"model_info": {"id": model_id}}
        if path == "/model/delete":
            assert body is not None
            if self.fail_deletes:
                raise urllib.error.HTTPError("/model/delete", 500, "gateway refused", hdrs=None, fp=None)
            self.rows = [row for row in self.rows if (row.get("model_info") or {}).get("id") != body["id"]]
            return {"deleted": body["id"]}
        raise AssertionError(f"unexpected admin path {path}")

    def admin(self) -> reg.GatewayAdmin:
        return reg.GatewayAdmin(base="http://gateway.test", key="master", send=self.transport)

    def names(self) -> list[str]:
        return sorted(row["model_name"] for row in self.rows)

    def row_for(self, name: str) -> dict:
        matches = [row for row in self.rows if row["model_name"] == name]
        assert len(matches) == 1, f"expected exactly one {name} row, got {matches}"
        return matches[0]

    def create_count(self) -> int:
        return sum(1 for method, path in self.calls if path == "/model/new")


def _model(name: str) -> reg.SwitchyardModel:
    matches = [model for model in reg.MODELS if model.model_name == name]
    assert len(matches) == 1, f"{name} is not a managed route group"
    return matches[0]


def _create_managed(admin: reg.GatewayAdmin) -> None:
    for model in reg.MODELS:
        assert reg.sync_model(admin, model, replace=False) == 0


def _stale_row(api_base: str, model_id: str) -> dict:
    """An existing row whose api_base no longer matches what the script wants."""
    return {
        "model_name": _AUTO,
        "litellm_params": {
            "model": f"openai_like/{_AUTO}",
            "api_base": api_base,
        },
        "model_info": {"id": model_id},
    }


def _id_less_row() -> dict:
    """A matching row the gateway never stamped with a model_info.id."""
    return {
        "model_name": _AUTO,
        "litellm_params": {
            "model": f"openai_like/{_AUTO}",
            "api_base": (
                f"http://{reg.SWITCHYARD_DEV_SERVICE}.{reg.SWITCHYARD_NAMESPACE}"
                f".svc.cluster.local:{reg.SWITCHYARD_PORT}/v1"
            ),
            "input_cost_per_token": 0.0,
            "output_cost_per_token": 0.0,
            "stream_timeout": 600,
            "timeout": 600,
        },
        "model_info": {},
    }


def test_the_managed_group_is_priced_at_zero_and_points_at_switchyard() -> None:
    """The two invariants that make a parent row safe to expose."""
    for model in reg.MODELS:
        params = reg.model_payload(model)["litellm_params"]
        assert params["input_cost_per_token"] == 0
        assert params["output_cost_per_token"] == 0
        assert params["model"] == f"openai_like/{model.model_name}"
        assert params["api_base"] == (
            f"http://{reg.SWITCHYARD_DEV_SERVICE}.{reg.SWITCHYARD_NAMESPACE}.svc.cluster.local:{reg.SWITCHYARD_PORT}/v1"
        )
        prod_params = reg.model_payload(model, prod=True)["litellm_params"]
        assert prod_params["api_base"] == (
            f"http://{reg.SWITCHYARD_PROD_SERVICE}.{reg.SWITCHYARD_NAMESPACE}.svc.cluster.local"
            f":{reg.SWITCHYARD_PORT}/v1"
        )


def test_exactly_one_route_group_is_managed() -> None:
    """The dev surface is one public name; a second managed row is a contract break."""
    assert [model.model_name for model in reg.MODELS] == [_AUTO]


def test_the_route_group_is_created() -> None:
    gateway = FakeGateway()

    _create_managed(gateway.admin())

    assert gateway.names() == [_AUTO]
    row = gateway.row_for(_AUTO)
    assert row["litellm_params"]["input_cost_per_token"] == 0
    assert row["litellm_params"]["output_cost_per_token"] == 0


def test_second_run_is_a_no_op() -> None:
    """Idempotency: re-running the register target must not churn the row."""
    gateway = FakeGateway()
    admin = gateway.admin()
    _create_managed(admin)
    created_after_first_run = gateway.create_count()

    _create_managed(admin)

    assert gateway.create_count() == created_after_first_run


def test_a_differing_row_is_refused_without_replace() -> None:
    """A stale registration must fail loudly rather than be silently duplicated."""
    gateway = FakeGateway([_stale_row("http://old", "stale-1")])

    assert reg.sync_model(gateway.admin(), _model(_AUTO), replace=False) == 1

    assert gateway.names() == [_AUTO]
    assert gateway.row_for(_AUTO)["model_info"]["id"] == "stale-1"
    assert gateway.create_count() == 0


def test_replace_rewrites_a_differing_row() -> None:
    gateway = FakeGateway([_stale_row("http://old", "stale-1")])

    assert reg.sync_model(gateway.admin(), _model(_AUTO), replace=True) == 0

    row = gateway.row_for(_AUTO)
    assert row["model_info"]["id"] != "stale-1"
    assert row["litellm_params"]["api_base"].endswith(f":{reg.SWITCHYARD_PORT}/v1")


def test_duplicate_rows_for_one_group_are_replaced_with_a_single_row() -> None:
    gateway = FakeGateway([_stale_row("http://a", "dup-1"), _stale_row("http://b", "dup-2")])

    assert reg.sync_model(gateway.admin(), _model(_AUTO), replace=True) == 0

    assert len([row for row in gateway.rows if row["model_name"] == _AUTO]) == 1


def test_an_id_less_matching_row_is_an_error_not_a_silent_skip() -> None:
    """A row without `model_info.id` can neither be deleted nor reported, so it must fail the run."""
    gateway = FakeGateway([_id_less_row()])

    with pytest.raises(ValueError, match="without a model_info.id"):
        reg.sync_model(gateway.admin(), _model(_AUTO), replace=True)

    # The row was never touched, so the operator still has the original to inspect.
    assert gateway.names() == [_AUTO]
    assert gateway.create_count() == 0


def test_a_failed_deletion_fails_the_run() -> None:
    """A delete the gateway refuses must surface, not leave a stale row behind a success code."""
    gateway = FakeGateway([_stale_row("http://old", "stale-1")])
    gateway.fail_deletes = True

    assert reg.sync_model(gateway.admin(), _model(_AUTO), replace=True) == 1

    # The stale row is still there: nothing was reported removed that was not.
    assert gateway.row_for(_AUTO)["model_info"]["id"] == "stale-1"
    assert gateway.create_count() == 0


def test_delete_removes_the_group() -> None:
    gateway = FakeGateway()
    admin = gateway.admin()
    _create_managed(admin)

    removed = reg._delete_all(admin, _model(_AUTO))

    assert removed == 1
    assert gateway.names() == []


def test_delete_is_idempotent_when_the_group_is_absent() -> None:
    gateway = FakeGateway()

    assert reg._delete_all(gateway.admin(), _model(_AUTO)) == 0
    assert gateway.names() == []


def test_each_group_is_managed() -> None:
    """Guard the list itself: dropping the group from MODELS must fail here."""
    assert _AUTO in {model.model_name for model in reg.MODELS}


def test_main_registers_the_group_in_one_run() -> None:
    """The CLI entry point is what `make deploy` calls; it must cover the row."""
    gateway = FakeGateway()

    code = reg.main(["--base", "http://gateway.test", "--key", "master"], transport=gateway.transport)

    assert code == 0
    assert gateway.names() == [_AUTO]


def test_main_delete_removes_the_group() -> None:
    """Uninstall must clear the registration."""
    gateway = FakeGateway()
    _create_managed(gateway.admin())

    code = reg.main(
        ["--base", "http://gateway.test", "--key", "master", "--delete"],
        transport=gateway.transport,
    )

    assert code == 0
    assert gateway.names() == []
