"""Live behavior contracts driven by contracts/behaviors.yaml."""

from __future__ import annotations

from typing import Final

import pytest

from .behavior_runner import run_behavior
from .client import Gateway
from .manifest import behaviors

pytestmark = pytest.mark.model_contract

GATEWAY_BEHAVIORS: Final = tuple(
    entry for entry in behaviors() if "gateway-hooks" in entry.get("feature_ids", [])
)


class TestBehaviorContracts:
    @pytest.mark.parametrize(
        "behavior_id",
        [entry["id"] for entry in GATEWAY_BEHAVIORS],
        ids=[entry["id"] for entry in GATEWAY_BEHAVIORS],
    )
    def test_behavior_contract(self, gw: Gateway, behavior_id: str) -> None:
        run_behavior(gw, behavior_id)
