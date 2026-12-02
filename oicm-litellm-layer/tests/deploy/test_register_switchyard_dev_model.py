"""The dev Switchyard model registration must be scripted, idempotent, and exact.

Two gateway rows make Switchyard reachable (`adeo/auto` for Phase 1 and
`adeo/auto-kimi-review` for the Phase 2 canary). They are database state, not
manifests, so the only thing that keeps them correct across rebuilds and
rollbacks is this script. These tests drive it through an injected transport:
nothing here opens a socket.

What they pin, and why each one matters:

* both rows are created, each pointing at the shared Switchyard Service with the
  route name in the path, so the canary is reachable the same way `adeo/auto` is
* both rows carry zero custom pricing, which is what makes LiteLLM ignore the
  provider cost header Switchyard returns and stops the parent from
  double-billing a child call
* a second run with already-correct rows writes nothing, so `make deploy` is safe
  to repeat
* a differing row is refused without `--replace` and rewritten with it, so an
  operator cannot silently lose a working registration
* deleting one group leaves the other group alone
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Final

import pytest

_SCRIPTS: Final = Path(__file__).resolve().parents[2] / "scripts"
sys.path.insert(0, str(_SCRIPTS))

import register_switchyard_dev_model as reg  # noqa: E402  -- needs the sys.path entry above

_AUTO: Final = "adeo/auto"
_CANARY: Final = "adeo/auto-kimi-review"


class FakeGateway:
    """In-memory stand-in for the LiteLLM admin API, recording every call."""

    def __init__(self, rows: list[dict] | None = None) -> None:
        self.rows: list[dict] = list(rows or [])
        self.calls: list[tuple[str, str]] = []
        self._next_id = 0

    def transport(self, base: str, key: str, path: str, *, method: str, body: dict | None) -> dict:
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
            self.rows = [
                row for row in self.rows if (row.get("model_info") or {}).get("id") != body["id"]
            ]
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


def _create_both(admin: reg.GatewayAdmin) -> None:
    for model in reg.MODELS:
        assert reg.sync_model(admin, model, replace=False) == 0


def _stale_row(api_base: str, model_id: str) -> dict:
    """An existing row whose api_base no longer matches what the script wants."""
    return {
        "model_name": _CANARY,
        "litellm_params": {
            "model": f"openai_like/{_CANARY}",
            "api_base": api_base,
        },
        "model_info": {"id": model_id},
    }


def test_every_managed_group_is_priced_at_zero_and_points_at_switchyard() -> None:
    """The two invariants that make a parent row safe to expose."""
    for model in reg.MODELS:
        params = reg.model_payload(model)["litellm_params"]
        assert params["input_cost_per_token"] == 0
        assert params["output_cost_per_token"] == 0
        assert params["model"] == f"openai_like/{model.model_name}"
        assert params["api_base"] == (
            f"http://{reg.SWITCHYARD_SERVICE}.{reg.SWITCHYARD_NAMESPACE}.svc.cluster.local"
            f":{reg.SWITCHYARD_PORT}/v1"
        )


def test_both_route_groups_are_created() -> None:
    gateway = FakeGateway()

    _create_both(gateway.admin())

    assert gateway.names() == [_AUTO, _CANARY]
    for name in (_AUTO, _CANARY):
        row = gateway.row_for(name)
        assert row["litellm_params"]["input_cost_per_token"] == 0
        assert row["litellm_params"]["output_cost_per_token"] == 0


def test_registering_the_canary_does_not_touch_the_existing_phase_one_row() -> None:
    """The canary is added beside `adeo/auto`, never in place of it."""
    gateway = FakeGateway()
    assert reg.sync_model(gateway.admin(), _model(_AUTO), replace=False) == 0
    auto_id = gateway.row_for(_AUTO)["model_info"]["id"]

    assert reg.sync_model(gateway.admin(), _model(_CANARY), replace=False) == 0

    assert gateway.names() == [_AUTO, _CANARY]
    assert gateway.row_for(_AUTO)["model_info"]["id"] == auto_id


def test_second_run_is_a_no_op() -> None:
    """Idempotency: re-running the register target must not churn the rows."""
    gateway = FakeGateway()
    admin = gateway.admin()
    _create_both(admin)
    created_after_first_run = gateway.create_count()

    _create_both(admin)

    assert gateway.create_count() == created_after_first_run


def test_a_differing_row_is_refused_without_replace() -> None:
    """A stale registration must fail loudly rather than be silently duplicated."""
    gateway = FakeGateway([_stale_row("http://old", "stale-1")])

    assert reg.sync_model(gateway.admin(), _model(_CANARY), replace=False) == 1

    assert gateway.names() == [_CANARY]
    assert gateway.row_for(_CANARY)["model_info"]["id"] == "stale-1"
    assert gateway.create_count() == 0


def test_replace_rewrites_a_differing_row() -> None:
    gateway = FakeGateway([_stale_row("http://old", "stale-1")])

    assert reg.sync_model(gateway.admin(), _model(_CANARY), replace=True) == 0

    row = gateway.row_for(_CANARY)
    assert row["model_info"]["id"] != "stale-1"
    assert row["litellm_params"]["api_base"].endswith(f":{reg.SWITCHYARD_PORT}/v1")


def test_duplicate_rows_for_one_group_are_replaced_with_a_single_row() -> None:
    gateway = FakeGateway([_stale_row("http://a", "dup-1"), _stale_row("http://b", "dup-2")])

    assert reg.sync_model(gateway.admin(), _model(_CANARY), replace=True) == 0

    assert len([row for row in gateway.rows if row["model_name"] == _CANARY]) == 1


def test_delete_removes_only_the_target_group() -> None:
    """Unregistering the canary must leave `adeo/auto` serving traffic."""
    gateway = FakeGateway()
    admin = gateway.admin()
    _create_both(admin)

    removed = reg._delete_all(admin, _model(_CANARY))

    assert removed == 1
    assert gateway.names() == [_AUTO]


def test_delete_is_idempotent_when_the_group_is_absent() -> None:
    gateway = FakeGateway()

    assert reg._delete_all(gateway.admin(), _model(_CANARY)) == 0
    assert gateway.names() == []


@pytest.mark.parametrize("name", [_AUTO, _CANARY])
def test_each_group_is_managed(name: str) -> None:
    """Guard the list itself: dropping a group from MODELS must fail here."""
    assert name in {model.model_name for model in reg.MODELS}


def test_main_registers_both_groups_in_one_run() -> None:
    """The CLI entry point is what `make deploy` calls; it must cover both rows."""
    gateway = FakeGateway()

    code = reg.main(["--base", "http://gateway.test", "--key", "master"], transport=gateway.transport)

    assert code == 0
    assert gateway.names() == [_AUTO, _CANARY]


def test_main_flags_a_stale_group_without_replace_and_still_attempts_the_other() -> None:
    """One bad row must not hide the other; the run reports the worst outcome."""
    gateway = FakeGateway([_stale_row("http://old", "stale-1")])

    code = reg.main(["--base", "http://gateway.test", "--key", "master"], transport=gateway.transport)

    assert code == 1
    # The healthy row is still created rather than skipped because of the stale one.
    assert _AUTO in gateway.names()


def test_main_delete_removes_both_groups() -> None:
    """Uninstall must clear both registrations, not only the first one."""
    gateway = FakeGateway()
    _create_both(gateway.admin())

    code = reg.main(
        ["--base", "http://gateway.test", "--key", "master", "--delete"],
        transport=gateway.transport,
    )

    assert code == 0
    assert gateway.names() == []
