from __future__ import annotations

from collections.abc import Callable

import pytest
from dockbay import InMemoryConvexOperationHost, create_in_memory_driver

from deltav import (
    Budget,
    BudgetStore,
    ConvexBudgetStore,
    DriverBudgetStore,
    InMemoryBudgetStore,
    InvalidSpendRequest,
    SpendRequest,
    create_budget_operations,
)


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
