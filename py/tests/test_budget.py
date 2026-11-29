from __future__ import annotations

import asyncio
from typing import Any

import pytest

from deltav import (
    Budget,
    InMemoryBudgetStore,
    InvalidSpendRequest,
    Reservation,
    SpendRequest,
    check,
    check_stack,
    empty_usage,
    release,
    reserve,
    settle,
)
from deltav.core import (
    decision_from_wire,
    decision_to_wire,
    spend_request_from_wire,
    spend_request_to_wire,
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


def _store() -> InMemoryBudgetStore:
    return InMemoryBudgetStore(
        {"default": ([Budget(id="budget_task", layer="task", limits={"cost": 10})], {})}
    )


@pytest.mark.asyncio
async def test_retrying_an_open_reservation_returns_it_without_reserving_twice() -> None:
    store = _store()
    request = SpendRequest(estimate={"cost": 3}, reservation_id="job-42")
    first = await store.try_reserve("default", request)
    retry = await store.try_reserve("default", request)

    assert retry == first
    assert (await store.snapshot("default"))["budget_task"].reserved == {"cost": 3}
    with pytest.raises(InvalidSpendRequest):
        await store.try_reserve(
            "default", SpendRequest(estimate={"cost": 4}, reservation_id="job-42")
        )


@pytest.mark.asyncio
async def test_a_stale_release_does_not_close_a_newer_reservation_with_the_same_id() -> None:
    store = _store()
    first = await store.try_reserve(
        "default", SpendRequest(estimate={"cost": 3}, reservation_id="job")
    )
    assert first.reservation is not None
    await store.release("default", first.reservation)
    second = await store.try_reserve(
        "default", SpendRequest(estimate={"cost": 3}, reservation_id="job")
    )
    assert second.reservation is not None
    assert second.reservation.token != first.reservation.token

    await store.release("default", first.reservation)
    assert (await store.snapshot("default"))["budget_task"].reserved == {"cost": 3}

    await store.settle("default", second.reservation, {"cost": 2})
    usage = (await store.snapshot("default"))["budget_task"]
    assert usage.reserved == {}
    assert usage.cumulative == {"cost": 2}


@pytest.mark.parametrize("estimate", [{"cost": float("nan")}, {"cost": -1}, {"cost": 0.5}])
def test_reserve_and_release_reject_invalid_amounts(estimate: dict) -> None:
    with pytest.raises(InvalidSpendRequest):
        reserve(empty_usage(), SpendRequest(estimate=estimate))
    with pytest.raises(InvalidSpendRequest):
        release(empty_usage(), Reservation(id="r", estimate=estimate))


def test_wire_format_uses_the_shared_camel_case_fields() -> None:
    request = SpendRequest(estimate={"cost": 1}, run_id="run", reservation_id="job")

    assert spend_request_to_wire(request) == {
        "estimate": {"cost": 1},
        "runId": "run",
        "reservationId": "job",
    }
    assert spend_request_from_wire(spend_request_to_wire(request)) == request
    assert (
        spend_request_from_wire({"estimate": {"cost": 1}, "run_id": "run", "reservation_id": "job"})
        == request
    )
    decision = check(Budget(id="b", layer="task", limits={"cost": 0}), empty_usage(), request)
    assert decision_to_wire(decision)["breach"] == {
        "budgetId": "b",
        "layer": "task",
        "dimension": "cost",
        "limit": 0,
        "wouldBe": 1,
    }
    assert decision_from_wire(decision_to_wire(decision)) == decision
