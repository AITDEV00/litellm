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
        self.fail_creates = False
        self.fail_deletes = False

    def transport(self, _base: str, _key: str, path: str, *, method: str, body: dict | None) -> dict:
        self.calls.append((method, path))
        if path == "/model/info":
            return {"data": list(self.rows)}
        if path == "/model/new":
            assert body is not None
            if self.fail_creates:
                raise urllib.error.HTTPError("/model/new", 500, "gateway refused", hdrs=None, fp=None)
            self._next_id += 1
            model_id = f"id-{self._next_id}"
            self.rows.append(
                {
                    "model_name": body["model_name"],
                    "litellm_params": body["litellm_params"],
                    "model_info": {"id": model_id, **body["model_info"]},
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
        leaf_ids = {target.model_id for target in reg._route_targets()}
        return sorted(row["model_name"] for row in self.rows if row["model_name"] not in leaf_ids)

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


def _leaf_rows() -> list[dict]:
    """The configured cascade leaves with the fields the aggregate derives from.

    Limits and mode agree exactly, vision mirrors the dev TOML, and every leaf
    advertises tools and reasoning effort. Nothing here pins a vendor number:
    the values are synthetic agreement, not copied limits.
    """

    def leaf(name: str, vision: bool) -> dict:
        return {
            "model_name": name,
            "litellm_params": {"model": f"hosted_vllm/{name}"},
            "model_info": {
                "id": f"leaf-{name}",
                "supports_vision": vision,
                "supports_function_calling": None,
                "supports_reasoning": None,
                "max_input_tokens": 4096,
                "max_output_tokens": 1024,
                "context_length": 5120,
                "mode": "chat",
                "supported_openai_params": [
                    "tools",
                    "tool_choice",
                    "reasoning_effort",
                    "thinking",
                ],
            },
        }

    return [
        leaf(target.model_id, target.supports_images)
        for target in reg._route_targets()
    ]


def _vision_leaves() -> frozenset[str]:
    return frozenset(
        target.model_id for target in reg._route_targets() if target.supports_images
    )


def _gateway(rows: list[dict] | None = None) -> FakeGateway:
    return FakeGateway([*_leaf_rows(), *(rows or [])])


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
        assert params["allowed_openai_params"] == ["reasoning_effort"]
        prod_params = reg.model_payload(model, prod=True)["litellm_params"]
        assert prod_params["api_base"] == (
            f"http://{reg.SWITCHYARD_PROD_SERVICE}.{reg.SWITCHYARD_NAMESPACE}.svc.cluster.local"
            f":{reg.SWITCHYARD_PORT}/v1"
        )


def test_exactly_one_route_group_is_managed() -> None:
    """The dev surface is one public name; a second managed row is a contract break."""
    assert [model.model_name for model in reg.MODELS] == [_AUTO]


def test_the_route_group_is_created() -> None:
    gateway = _gateway()

    _create_managed(gateway.admin())

    assert gateway.names() == [_AUTO]
    row = gateway.row_for(_AUTO)
    assert row["litellm_params"]["input_cost_per_token"] == 0
    assert row["litellm_params"]["output_cost_per_token"] == 0


def test_second_run_is_a_no_op() -> None:
    """Idempotency: re-running the register target must not churn the row."""
    gateway = _gateway()
    admin = gateway.admin()
    _create_managed(admin)
    created_after_first_run = gateway.create_count()

    _create_managed(admin)

    assert gateway.create_count() == created_after_first_run


def test_a_differing_row_is_refused_without_replace() -> None:
    """A stale registration must fail loudly rather than be silently duplicated."""
    gateway = _gateway([_stale_row("http://old", "stale-1")])

    assert reg.sync_model(gateway.admin(), _model(_AUTO), replace=False) == 1

    assert gateway.names() == [_AUTO]
    assert gateway.row_for(_AUTO)["model_info"]["id"] == "stale-1"
    assert gateway.create_count() == 0


def test_replace_rewrites_a_differing_row() -> None:
    gateway = _gateway([_stale_row("http://old", "stale-1")])

    assert reg.sync_model(gateway.admin(), _model(_AUTO), replace=True) == 0

    row = gateway.row_for(_AUTO)
    assert row["model_info"]["id"] != "stale-1"
    assert row["litellm_params"]["api_base"].endswith(f":{reg.SWITCHYARD_PORT}/v1")


def test_duplicate_rows_for_one_group_are_replaced_with_a_single_row() -> None:
    gateway = _gateway([_stale_row("http://a", "dup-1"), _stale_row("http://b", "dup-2")])

    assert reg.sync_model(gateway.admin(), _model(_AUTO), replace=True) == 0

    assert len([row for row in gateway.rows if row["model_name"] == _AUTO]) == 1


def test_an_id_less_matching_row_is_an_error_not_a_silent_skip() -> None:
    """A row without `model_info.id` can neither be deleted nor reported, so it must fail the run."""
    gateway = _gateway([_id_less_row()])

    with pytest.raises(ValueError, match="without a model_info.id"):
        reg.sync_model(gateway.admin(), _model(_AUTO), replace=True)

    # The row was never touched, so the operator still has the original to inspect.
    assert gateway.names() == [_AUTO]
    assert gateway.create_count() == 0


def test_a_failed_deletion_fails_the_run() -> None:
    """A failed cleanup must surface after the replacement was already created."""
    gateway = _gateway([_stale_row("http://old", "stale-1")])
    gateway.fail_deletes = True

    assert reg.sync_model(gateway.admin(), _model(_AUTO), replace=True) == 1

    rows = [row for row in gateway.rows if row["model_name"] == _AUTO]
    assert {row["model_info"]["id"] for row in rows} == {"stale-1", "id-1"}
    assert gateway.create_count() == 1


def test_a_failed_replacement_creation_keeps_the_existing_registration() -> None:
    gateway = _gateway([_stale_row("http://old", "stale-1")])
    gateway.fail_creates = True

    assert reg.sync_model(gateway.admin(), _model(_AUTO), replace=True) == 1

    assert gateway.row_for(_AUTO)["model_info"]["id"] == "stale-1"
    assert gateway.create_count() == 1


def test_delete_removes_the_group() -> None:
    gateway = _gateway()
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
    gateway = _gateway()

    code = reg.main(["--base", "http://gateway.test", "--key", "master"], transport=gateway.transport)

    assert code == 0
    assert gateway.names() == [_AUTO]


def test_main_delete_removes_the_group() -> None:
    """Uninstall must clear the registration."""
    gateway = _gateway()
    _create_managed(gateway.admin())

    code = reg.main(
        ["--base", "http://gateway.test", "--key", "master", "--delete"],
        transport=gateway.transport,
    )

    assert code == 0
    assert gateway.names() == []


# ── Aggregate metadata derives from the live leaf rows ────────────────────────


def _stamped_row() -> dict:
    """A parent row carrying exactly the stamp the current leaf facts imply."""
    facts = reg._leaf_facts(_leaf_rows())
    return {
        "model_name": _AUTO,
        "litellm_params": reg.model_payload(_model(_AUTO), facts)["litellm_params"],
        "model_info": {
            "id": "stamped-1",
            **reg.model_payload(_model(_AUTO), facts)["model_info"],
        },
    }


def test_the_stamped_row_carries_the_leaf_derived_metadata() -> None:
    facts = reg._leaf_facts(_leaf_rows())
    # Limits are agreement, not a minimum: whatever the synthetic leaves say.
    assert facts["max_input_tokens"] == 4096
    assert facts["max_output_tokens"] == 1024
    assert facts["context_length"] == 5120
    assert facts["mode"] == "chat"
    # Vision is availability: one eligible leaf supports it.
    assert facts["supports_vision"] is True
    # Tools and reasoning are required on every leaf.
    assert facts["supports_function_calling"] is True
    assert facts["supports_reasoning"] is True
    assert facts["reasoning_effort_levels"] == ["low", "medium", "high"]
    # The parameter list the parent advertises admits the effort.
    assert "reasoning_effort" in facts["supported_openai_params"]
    # Params are the leaves' shared contract, minus what the facade's own
    # openai_like gate rejects before the router ever sees the request.
    assert facts["supported_openai_params"] == [
        "reasoning_effort",
        "tool_choice",
        "tools",
    ]


def test_a_param_only_one_leaf_supports_is_not_advertised() -> None:
    rows = _leaf_rows()
    rows[0]["model_info"]["supported_openai_params"] = [
        "tools",
        "reasoning_effort",
        "web_search_options",
    ]

    facts = reg._leaf_facts(rows)

    # The cascade may serve a turn on any leaf, so a param a fallback leaf
    # rejects cannot be part of the advertised contract.
    assert "web_search_options" not in facts["supported_openai_params"]
    assert "thinking" not in facts["supported_openai_params"]
    assert "tool_choice" not in facts["supported_openai_params"]
    assert facts["supported_openai_params"] == ["reasoning_effort", "tools"]


def test_a_param_the_facade_gate_rejects_is_not_advertised() -> None:
    rows = _leaf_rows()
    # Every leaf lists `thinking`, yet the facade's openai_like gate rejects a
    # caller's `thinking` before the router ever sees it, so the parent row
    # must not claim it.
    for row in rows:
        assert "thinking" in (row["model_info"]["supported_openai_params"] or [])

    facts = reg._leaf_facts(rows)

    assert "thinking" not in facts["supported_openai_params"]


def test_an_empty_shared_param_list_still_admits_reasoning_effort() -> None:
    rows = _leaf_rows()
    # Only reasoning_effort survives on every leaf, and it is load-bearing:
    # the parent forwards the caller's effort on every turn.
    for row in rows:
        row["model_info"]["supported_openai_params"] = ["reasoning_effort"]

    facts = reg._leaf_facts(rows)

    assert facts["supported_openai_params"] == ["reasoning_effort"]


def test_disagreeing_leaf_limits_refuse_registration() -> None:
    disagreeing = _leaf_rows()
    disagreeing[1]["model_info"]["max_input_tokens"] = 8192

    with pytest.raises(reg.AggregateConflict, match="disagree on max_input_tokens"):
        reg._leaf_facts(disagreeing)


def test_a_missing_leaf_refuses_registration() -> None:
    rows = [row for row in _leaf_rows() if row["model_name"] != "zai-org/GLM-5.3"]

    with pytest.raises(reg.AggregateConflict, match="GLM-5.3"):
        reg._leaf_facts(rows)


def test_a_missing_specialist_leaf_refuses_registration() -> None:
    rows = [row for row in _leaf_rows() if row["model_name"] != "Qwen/Qwen4-35B-A3B"]

    with pytest.raises(reg.AggregateConflict, match="Qwen/Qwen4-35B-A3B"):
        reg._leaf_facts(rows)


def test_route_targets_follow_the_dev_toml_tiers() -> None:
    expected = [
        "deepseek-ai/DeepSeek-V4.1-Flash",
        "zai-org/GLM-5.3",
        "moonshotai/Kimi-K3.1-Pro",
        "Qwen/Qwen4-35B-A3B",
    ]
    assert [target.model_id for target in reg._route_targets()] == expected


def test_a_leaf_without_reasoning_effort_refuses_registration() -> None:
    rows = _leaf_rows()
    params = rows[2]["model_info"]["supported_openai_params"]
    rows[2]["model_info"]["supported_openai_params"] = [name for name in params if name != "reasoning_effort"]

    with pytest.raises(reg.AggregateConflict, match="reasoning_effort"):
        reg._leaf_facts(rows)


def test_vision_is_stamped_false_when_no_eligible_leaf_accepts_images() -> None:
    rows = _leaf_rows()
    for row in rows:
        if row["model_name"] in _vision_leaves():
            row["model_info"]["supports_vision"] = False

    assert reg._leaf_facts(rows)["supports_vision"] is False


def test_an_unstamped_row_is_not_a_match_and_replace_rewrites_it() -> None:
    gateway = _gateway()
    admin = gateway.admin()
    _create_managed(admin)
    stamped_id = gateway.row_for(_AUTO)["model_info"]["id"]
    # Wipe the stamp's capabilities, keeping the litellm params.
    row = gateway.row_for(_AUTO)
    row["model_info"] = {"id": stamped_id, "description": row["model_info"]["description"]}

    assert reg.sync_model(admin, _model(_AUTO), replace=True) == 0

    new_id = gateway.row_for(_AUTO)["model_info"]["id"]
    assert new_id != stamped_id
    assert gateway.row_for(_AUTO)["model_info"]["supports_vision"] is True


def test_a_changed_leaf_reroutes_the_stamp() -> None:
    gateway = _gateway()
    admin = gateway.admin()
    _create_managed(admin)
    # A leaf loses vision and is no longer eligible: nothing eligible accepts
    # images anymore, so the next registration must flip the parent to false
    # rather than keep advertising a capability routing cannot serve.
    for row in gateway.rows:
        if row["model_name"] in _vision_leaves():
            row["model_info"]["supports_vision"] = False

    assert reg.sync_model(admin, _model(_AUTO), replace=True) == 0

    assert gateway.row_for(_AUTO)["model_info"]["supports_vision"] is False


def test_a_stale_orphaned_capability_is_removed_by_replace() -> None:
    gateway = _gateway([_stale_row("http://old", "orphan-1")])
    gateway.rows[-1]["model_info"]["supports_audio_input"] = True

    assert reg.sync_model(gateway.admin(), _model(_AUTO), replace=True) == 0

    assert "supports_audio_input" not in gateway.row_for(_AUTO)["model_info"]


def test_gateway_echoed_none_pricing_fields_do_not_force_a_replace() -> None:
    gateway = _gateway()
    admin = gateway.admin()
    _create_managed(admin)
    # The gateway reads a stored row back with the whole cost-map schema
    # present as explicit nulls. Those are absent values, not stale
    # capability claims, so the row must still match without --replace.
    for field in (
        "max_tokens",
        "cache_read_input_token_cost",
        "input_cost_per_token_flex",
        "cache_creation_input_token_cost_above_272k_tokens",
        "off_peak_pricing",
    ):
        gateway.row_for(_AUTO)["model_info"][field] = None

    assert reg.sync_model(admin, _model(_AUTO), replace=False) == 0
    assert gateway.row_for(_AUTO)["model_info"]["id"] != "rewritten"
