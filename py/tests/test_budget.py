from __future__ import annotations

import asyncio
from typing import Any

import pytest

from deltav import (
    Budget,
    InMemoryBudgetStore,
    InvalidSpendRequest,
    SpendRequest,
    check,
    check_stack,
    empty_usage,
    settle,
)


def test_check_denies_over_budget() -> None:
    decision = check(
        Budget(id="budget_task", layer="task", limits={"model_cost_usd": 1}),
        empty_usage(),
        SpendRequest(estimate={"model_cost_usd": 2}),
    )

    assert not decision.ok
    assert decision.breach is not None
    assert decision.breach.dimension == "model_cost_usd"


@pytest.mark.asyncio
async def test_in_memory_store_allows_only_available_headroom() -> None:
    store = InMemoryBudgetStore(
        {"default": ([Budget(id="budget_task", layer="task", limits={"model_cost_usd": 2})], {})}
    )

    decisions = await asyncio.gather(
        *(store.try_reserve("default", SpendRequest({"model_cost_usd": 1})) for _ in range(5))
    )

    assert len([decision for decision in decisions if decision.ok]) == 2
    assert len([decision for decision in decisions if not decision.ok]) == 3


@pytest.mark.parametrize(
    "estimate",
    [
        {"cost": float("nan")},
        {"cost": float("inf")},
        {"cost": True},
        {"cost": 0.5},
        {"cost": 2.0},
        {"cost": "3"},
        {"cost": -1},
        {"unlimited": -5},
        {"": 1},
    ],
)
def test_check_rejects_spend_that_is_not_a_non_negative_integer(estimate: dict) -> None:
    with pytest.raises(InvalidSpendRequest):
        check(
            Budget(id="budget_task", layer="task", limits={"cost": 10}),
            empty_usage(),
            SpendRequest(estimate=estimate),
        )


@pytest.mark.parametrize("limit", [float("nan"), 0.5, True, -1])
def test_check_rejects_limits_that_are_not_non_negative_integers(limit: Any) -> None:
    with pytest.raises(InvalidSpendRequest):
        check(
            Budget(id="budget_task", layer="task", limits={"cost": limit}),
            empty_usage(),
            SpendRequest(estimate={"cost": 1}),
        )


@pytest.mark.parametrize("actual", [{"cost": float("nan")}, {"cost": 0.5}, {"cost": -1}])
def test_settle_rejects_actual_spend_that_is_not_a_non_negative_integer(actual: dict) -> None:
    decision = check(
        Budget(id="budget_task", layer="task", limits={"cost": 10}),
        empty_usage(),
        SpendRequest(estimate={"cost": 1}),
    )
    assert decision.reservation is not None
    with pytest.raises(InvalidSpendRequest):
        settle(empty_usage(), decision.reservation, actual)


@pytest.mark.parametrize("reservation_id", ["", "   ", 7])
def test_check_rejects_blank_reservation_ids(reservation_id: Any) -> None:
    with pytest.raises(InvalidSpendRequest):
        check(
            Budget(id="budget_task", layer="task", limits={"cost": 10}),
            empty_usage(),
            SpendRequest(estimate={"cost": 1}, reservation_id=reservation_id),
        )


def test_check_uses_the_caller_reservation_id() -> None:
    decision = check_stack(
        [
            Budget(id="budget_org", layer="org", limits={"cost": 10}),
            Budget(id="budget_task", layer="task", limits={"cost": 10}),
        ],
        {},
        SpendRequest(estimate={"cost": 1}, reservation_id="job-42/attempt-1"),
    )

    assert decision.reservation is not None
    assert decision.reservation.id == "job-42/attempt-1"


def test_generated_reservation_ids_are_unique_across_calls() -> None:
    budget = Budget(id="budget_task", layer="task", limits={"cost": 10})
    ids = set()
    for _ in range(100):
        decision = check(budget, empty_usage(), SpendRequest(estimate={"cost": 1}))
        assert decision.reservation is not None
        ids.add(decision.reservation.id)

    assert len(ids) == 100
    assert all(len(item) == len("reservation_") + 32 for item in ids)


@pytest.mark.asyncio
async def test_in_memory_store_refuses_a_reservation_id_that_is_already_open() -> None:
    store = InMemoryBudgetStore(
        {"default": ([Budget(id="budget_task", layer="task", limits={"cost": 10})], {})}
    )
    request = SpendRequest(estimate={"cost": 1}, reservation_id="job-42")
    first = await store.try_reserve("default", request)
    assert first.reservation is not None

    with pytest.raises(InvalidSpendRequest):
        await store.try_reserve("default", request)

    assert (await store.snapshot("default"))["budget_task"].reserved == {"cost": 1}
    await store.settle("default", first.reservation, {"cost": 1})
    again = await store.try_reserve("default", request)
    assert again.ok
