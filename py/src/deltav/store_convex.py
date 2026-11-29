from __future__ import annotations

from copy import deepcopy
from typing import Any

from dockbay import (
    ConvexOperationContext,
    ConvexOperationDriver,
    ConvexStoreOperation,
    JsonValue,
)

from .core import (
    Budget,
    Decision,
    Reservation,
    Spend,
    SpendRequest,
    Usage,
    UsageMap,
    check_stack,
    decision_from_wire,
    decision_to_wire,
    find_open,
    find_replay,
    release_stack,
    reservation_from_wire,
    reservation_to_wire,
    reserve_stack,
    settle_stack,
    spend_request_from_wire,
    spend_request_to_wire,
    validate_release,
    validate_settlement,
    validate_spend_request,
    whole_units,
)

LOAD = "budget.load"
TRY_RESERVE = "budget.tryReserve"
SETTLE = "budget.settle"
RELEASE = "budget.release"
SNAPSHOT = "budget.snapshot"

InitialState = dict[str, tuple[list[Budget], UsageMap]]
_StackState = dict[str, Any]


class ConvexBudgetStore:
    def __init__(
        self,
        driver: ConvexOperationDriver,
        *,
        operations: dict[str, str] | None = None,
    ) -> None:
        self._driver = driver
        self._operations = {
            "load": LOAD,
            "try_reserve": TRY_RESERVE,
            "settle": SETTLE,
            "release": RELEASE,
            "snapshot": SNAPSHOT,
            **(operations or {}),
        }

    async def load(self, stack_id: str) -> tuple[list[Budget], UsageMap]:
        result = await self._driver.call(self._operations["load"], {"stackId": stack_id})
        assert isinstance(result, dict)
        return _row_to_stack(result), _row_to_usage_map(result["usages"])

    async def try_reserve(self, stack_id: str, req: SpendRequest) -> Decision:
        validate_spend_request(req)
        result = await self._driver.call(
            self._operations["try_reserve"],
            {"stackId": stack_id, "req": spend_request_to_wire(req)},
        )
        assert isinstance(result, dict)
        return decision_from_wire(result)

    async def settle(self, stack_id: str, reservation: Reservation, actual: Spend) -> None:
        validate_settlement(reservation, actual, allow_negative_actual=True)
        await self._driver.call(
            self._operations["settle"],
            {
                "stackId": stack_id,
                "reservation": reservation_to_wire(reservation),
                "actual": actual,
            },
        )

    async def release(self, stack_id: str, reservation: Reservation) -> None:
        validate_release(reservation)
        await self._driver.call(
            self._operations["release"],
            {"stackId": stack_id, "reservation": reservation_to_wire(reservation)},
        )

    async def snapshot(self, stack_id: str) -> UsageMap:
        result = await self._driver.call(self._operations["snapshot"], {"stackId": stack_id})
        return _row_to_usage_map(result)


def create_budget_operations(initial: InitialState) -> list[ConvexStoreOperation]:
    state: dict[str, _StackState] = {
        stack_id: {
            "stack": [_budget_to_row(budget) for budget in stack],
            "usages": _usage_map_to_row(usages),
            "openReservations": [],
        }
        for stack_id, (stack, usages) in initial.items()
    }

    async def load(_ctx: ConvexOperationContext, input_value: JsonValue) -> JsonValue:
        stack_id = _stack_id_from(input_value)
        current = _require_stack(state, stack_id)
        return {
            "stack": deepcopy(current["stack"]),
            "usages": deepcopy(current["usages"]),
        }

    async def try_reserve(_ctx: ConvexOperationContext, input_value: JsonValue) -> JsonValue:
        assert isinstance(input_value, dict)
        stack_id = _stack_id_from(input_value)
        current = _require_stack(state, stack_id)
        req = spend_request_from_wire(input_value["req"])
        replay = find_replay(_open_reservations(current), req)
        if replay is not None:
            return decision_to_wire(replay)
        stack = _row_to_stack(current)
        usages = _row_to_usage_map(current["usages"])
        decision = check_stack(stack, usages, req)
        if not decision.ok or decision.reservation is None:
            return decision_to_wire(decision)
        state[stack_id] = {
            **current,
            "usages": _usage_map_to_row(reserve_stack(stack, usages, req)),
            "openReservations": [
                *current["openReservations"],
                reservation_to_wire(decision.reservation),
            ],
        }
        return decision_to_wire(decision)

    async def settle(_ctx: ConvexOperationContext, input_value: JsonValue) -> JsonValue:
        assert isinstance(input_value, dict)
        stack_id = _stack_id_from(input_value)
        current = _require_stack(state, stack_id)
        reservation = reservation_from_wire(input_value["reservation"])
        held = find_open(_open_reservations(current), reservation)
        if held is None:
            return None
        stack = _row_to_stack(current)
        usages = _row_to_usage_map(current["usages"])
        state[stack_id] = {
            **current,
            "usages": _usage_map_to_row(settle_stack(stack, usages, held, input_value["actual"])),
            "openReservations": _without(current["openReservations"], reservation.id),
        }
        return None

    async def release(_ctx: ConvexOperationContext, input_value: JsonValue) -> JsonValue:
        assert isinstance(input_value, dict)
        stack_id = _stack_id_from(input_value)
        current = _require_stack(state, stack_id)
        reservation = reservation_from_wire(input_value["reservation"])
        held = find_open(_open_reservations(current), reservation)
        if held is None:
            return None
        stack = _row_to_stack(current)
        usages = _row_to_usage_map(current["usages"])
        state[stack_id] = {
            **current,
            "usages": _usage_map_to_row(release_stack(stack, usages, held)),
            "openReservations": _without(current["openReservations"], reservation.id),
        }
        return None

    async def snapshot(_ctx: ConvexOperationContext, input_value: JsonValue) -> JsonValue:
        stack_id = _stack_id_from(input_value)
        return deepcopy(_require_stack(state, stack_id)["usages"])

    return [
        ConvexStoreOperation(name=LOAD, kind="query", run=load),
        ConvexStoreOperation(name=TRY_RESERVE, kind="mutation", run=try_reserve),
        ConvexStoreOperation(name=SETTLE, kind="mutation", run=settle),
        ConvexStoreOperation(name=RELEASE, kind="mutation", run=release),
        ConvexStoreOperation(name=SNAPSHOT, kind="query", run=snapshot),
    ]


def _require_stack(state: dict[str, _StackState], stack_id: str) -> _StackState:
    try:
        return state[stack_id]
    except KeyError as exc:
        raise KeyError(f"Unknown budget stack: {stack_id}") from exc


def _stack_id_from(input_value: JsonValue) -> str:
    assert isinstance(input_value, dict)
    stack_id = input_value.get("stackId")
    if not isinstance(stack_id, str):
        raise ValueError("Convex budget operation requires stackId")
    return stack_id


def _budget_to_row(budget: Budget) -> dict[str, Any]:
    return {"id": budget.id, "layer": budget.layer, "limits": dict(budget.limits)}


def _row_to_budget(row: Any) -> Budget:
    return Budget(id=row["id"], layer=row["layer"], limits=whole_units(row["limits"]))


def _usage_to_row(usage: Usage) -> dict[str, Any]:
    return {
        "cumulative": dict(usage.cumulative),
        "concurrent": dict(usage.concurrent),
        "peak": dict(usage.peak),
        "reserved": dict(usage.reserved),
    }


def _row_to_usage(row: Any) -> Usage:
    return Usage(
        cumulative=whole_units(row["cumulative"]),
        concurrent=whole_units(row["concurrent"]),
        peak=whole_units(row["peak"]),
        reserved=whole_units(row["reserved"]),
    )


def _usage_map_to_row(usages: UsageMap) -> dict[str, Any]:
    return {budget_id: _usage_to_row(usage) for budget_id, usage in usages.items()}


def _row_to_usage_map(row: Any) -> UsageMap:
    return {budget_id: _row_to_usage(usage) for budget_id, usage in deepcopy(row).items()}


def _row_to_stack(row: Any) -> list[Budget]:
    return [_row_to_budget(budget) for budget in deepcopy(row["stack"])]


def _open_reservations(current: _StackState) -> list[Reservation]:
    return [reservation_from_wire(item) for item in current["openReservations"]]


def _without(open_rows: list[Any], reservation_id: str) -> list[Any]:
    return [item for item in open_rows if reservation_from_wire(item).id != reservation_id]
