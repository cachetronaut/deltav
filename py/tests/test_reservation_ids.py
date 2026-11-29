from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any, cast

import pytest
from dockbay import InMemoryConvexOperationHost, create_in_memory_driver

from deltav import (
    Budget,
    BudgetStore,
    ConvexBudgetStore,
    DriverBudgetStore,
    InMemoryBudgetStore,
    InvalidSpendRequest,
    Reservation,
    SpendRequest,
    Usage,
    check,
    create_budget_operations,
)
from deltav.core import reservation_from_wire


def _initial() -> dict[str, tuple[list[Budget], dict]]:
    return {"default": ([Budget(id="budget_task", layer="task", limits={"cost": 10})], {})}


STORES: dict[str, Callable[[], BudgetStore]] = {
    "in-memory": lambda: InMemoryBudgetStore(_initial()),
    "driver": lambda: DriverBudgetStore(create_in_memory_driver(), _initial()),
    "convex": lambda: ConvexBudgetStore(
        InMemoryConvexOperationHost(create_budget_operations(_initial())).create_driver()
    ),
}


@pytest.fixture(params=sorted(STORES))
def store(request: pytest.FixtureRequest) -> BudgetStore:
    return STORES[request.param]()


@pytest.mark.asyncio
async def test_retry_of_an_open_reservation_is_not_counted_twice(store: BudgetStore) -> None:
    request = SpendRequest(estimate={"cost": 3}, reservation_id="job-42")
    first = await store.try_reserve("default", request)
    retry = await store.try_reserve("default", request)

    assert first.reservation is not None
    assert retry == first
    assert first.reservation.id == "job-42"
    assert (await store.snapshot("default"))["budget_task"].reserved == {"cost": 3}
    with pytest.raises(InvalidSpendRequest):
        await store.try_reserve(
            "default", SpendRequest(estimate={"cost": 4}, reservation_id="job-42")
        )


@pytest.mark.asyncio
async def test_a_replayed_release_leaves_a_newer_reservation_open(store: BudgetStore) -> None:
    first = await store.try_reserve(
        "default", SpendRequest(estimate={"cost": 3}, reservation_id="job")
    )
    assert first.reservation is not None
    await store.release("default", first.reservation)
    second = await store.try_reserve(
        "default", SpendRequest(estimate={"cost": 1}, reservation_id="job")
    )
    assert second.reservation is not None

    await store.release("default", first.reservation)
    await store.settle("default", first.reservation, {"cost": 9})
    assert (await store.snapshot("default"))["budget_task"].reserved == {"cost": 1}

    await store.settle("default", second.reservation, {"cost": 1})
    usage = (await store.snapshot("default"))["budget_task"]
    assert usage.reserved == {}
    assert usage.cumulative == {"cost": 1}


@pytest.mark.asyncio
async def test_release_uses_the_held_estimate_not_the_callers(store: BudgetStore) -> None:
    first = await store.try_reserve("default", SpendRequest({"cost": 4}, reservation_id="a"))
    await store.try_reserve("default", SpendRequest({"cost": 6}, reservation_id="b"))
    assert first.reservation is not None
    inflated = Reservation(first.reservation.id, {"cost": 10}, first.reservation.token)

    await store.release("default", inflated)

    assert (await store.snapshot("default"))["budget_task"].reserved == {"cost": 6}
    denied = await store.try_reserve("default", SpendRequest({"cost": 10}))
    assert not denied.ok


@pytest.mark.asyncio
async def test_mutating_a_returned_reservation_does_not_change_the_held_one(
    store: BudgetStore,
) -> None:
    request = SpendRequest({"cost": 2}, reservation_id="job")
    first = await store.try_reserve("default", request)
    assert first.reservation is not None
    first.reservation.estimate["cost"] = 9

    retry = await store.try_reserve("default", request)
    assert retry.reservation is not None
    assert retry.reservation.estimate == {"cost": 2}


@pytest.mark.asyncio
async def test_invalid_actual_spend_leaves_the_reservation_open_on_an_empty_stack() -> None:
    store = InMemoryBudgetStore({"empty": ([], {})})
    request = SpendRequest({"cost": 1}, reservation_id="job")
    decision = await store.try_reserve("empty", request)
    assert decision.reservation is not None

    with pytest.raises(InvalidSpendRequest):
        await store.settle("empty", decision.reservation, cast(Any, {"cost": float("nan")}))

    assert await store.try_reserve("empty", request) == decision


@pytest.mark.parametrize(
    "client",
    [
        lambda driver: ConvexBudgetStore(driver),
    ],
)
def test_convex_client_validates_before_calling_the_driver(client: Any) -> None:
    calls: list[str] = []

    class RecordingDriver:
        async def call(self, name: str, value: object) -> object:
            calls.append(name)
            return {"ok": True}

    store = client(RecordingDriver())
    with pytest.raises(InvalidSpendRequest):
        asyncio.run(store.try_reserve("default", SpendRequest(cast(Any, {"cost": 0.5}))))
    with pytest.raises(InvalidSpendRequest):
        asyncio.run(store.release("default", Reservation("r", cast(Any, {"cost": -1}))))
    assert calls == []


@pytest.mark.asyncio
async def test_missing_actual_spend_leaves_the_reservation_open_on_an_empty_stack() -> None:
    store = InMemoryBudgetStore({"empty": ([], {})})
    request = SpendRequest({"cost": 1}, reservation_id="job")
    decision = await store.try_reserve("empty", request)
    assert decision.reservation is not None

    with pytest.raises(InvalidSpendRequest):
        await store.settle("empty", decision.reservation, cast(Any, None))

    assert await store.try_reserve("empty", request) == decision


def test_amounts_beyond_the_shared_integer_range_are_rejected() -> None:
    with pytest.raises(InvalidSpendRequest):
        check(
            Budget(id="b", layer="task", limits={"cost": 10}),
            Usage(),
            SpendRequest({"cost": 2**53}),
        )


@pytest.mark.asyncio
async def test_stored_whole_number_floats_still_reserve() -> None:
    driver = create_in_memory_driver()
    store = DriverBudgetStore(
        driver,
        {
            "default": (
                [Budget(id="budget_task", layer="task", limits=cast(Any, {"cost": 10.0}))],
                {},
            )
        },
    )

    decision = await store.try_reserve("default", SpendRequest({"cost": 1}))

    assert decision.ok


def test_totals_beyond_the_shared_integer_range_are_rejected() -> None:
    from deltav import release, reserve

    big = SpendRequest({"cost": 2**53 - 1})
    usage = reserve(Usage(), big)
    with pytest.raises(InvalidSpendRequest):
        reserve(usage, SpendRequest({"cost": 2}))
    assert release(usage, Reservation("r", {"cost": 2**53 - 1})).reserved == {}


def test_a_legacy_handle_with_whole_number_floats_still_releases() -> None:
    from deltav import find_open

    held = find_open([Reservation("reservation_1", {})], Reservation("r", {}))
    assert held is None
    legacy = find_open(
        [reservation_from_wire("reservation_1")],
        Reservation("reservation_1", cast(Any, {"cost": 10.0})),
    )
    assert legacy is not None
    assert legacy.estimate == {"cost": 10}
    assert type(legacy.estimate["cost"]) is int
