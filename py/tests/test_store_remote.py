from __future__ import annotations

import asyncio
import json
from typing import Any, cast

import pytest

from deltav import (
    Budget,
    InMemoryBudgetStore,
    InvalidSpendRequest,
    RemoteBudgetStore,
    SpendRequest,
)
from deltav.core import (
    decision_to_wire,
    reservation_from_wire,
    spend_request_from_wire,
)


def test_remote_budget_store_delegates_to_http_surface() -> None:
    asyncio.run(_assert_remote_budget_store_delegates_to_http_surface())


async def _assert_remote_budget_store_delegates_to_http_surface() -> None:
    local = InMemoryBudgetStore(
        {
            "default": (
                [Budget(id="budget_task", layer="task", limits={"model_cost_usd": 100})],
                {},
            )
        }
    )

    async def request(method: str, path: str, body: object | None) -> object:
        assert method == "POST"
        body = json.loads(json.dumps(body, allow_nan=False))
        assert isinstance(body, dict)
        body_map = cast(dict[str, object], body)
        stack_id = body_map.get("stackId", "default")
        assert isinstance(stack_id, str)
        if path == "/budget/try-reserve":
            request_value = body_map.get("request")
            assert isinstance(request_value, dict)
            assert set(request_value) <= {"estimate", "runId", "reservationId"}
            wire_request = cast(dict[str, Any], request_value)
            decision = await local.try_reserve(stack_id, spend_request_from_wire(wire_request))
            return json.loads(json.dumps(decision_to_wire(decision)))
        if path == "/budget/settle":
            reservation = reservation_from_wire(body_map.get("reservation"))
            actual = body_map.get("actual")
            assert isinstance(actual, dict)
            actual_map = cast(dict[str, int], actual)
            await local.settle(stack_id, reservation, actual_map)
            return {"ok": True}
        if path == "/budget/snapshot":
            return await local.snapshot(stack_id)
        raise RuntimeError(path)

    remote = RemoteBudgetStore(request=request, default_stack_id="default")

    decision = await remote.try_reserve(
        "default",
        SpendRequest({"model_cost_usd": 50}, run_id="run_remote", reservation_id="job-7"),
    )
    assert decision.ok
    assert decision.reservation is not None

    await remote.settle("default", decision.reservation, {"model_cost_usd": 25})
    usage = await remote.snapshot("default")
    assert usage["budget_task"].cumulative["model_cost_usd"] == 25


def test_remote_budget_store_refuses_invalid_spend_before_sending() -> None:
    sent: list[str] = []

    async def request(method: str, path: str, body: object | None) -> object:
        sent.append(path)
        return {"ok": True}

    remote = RemoteBudgetStore(request=request, default_stack_id="default")

    with pytest.raises(InvalidSpendRequest):
        asyncio.run(remote.try_reserve("default", SpendRequest(cast(Any, {"cost": float("nan")}))))
    assert sent == []
