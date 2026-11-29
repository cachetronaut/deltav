from __future__ import annotations

import json
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol, cast

Spend = dict[str, int]


@dataclass(frozen=True)
class Budget:
    id: str
    layer: str
    limits: dict[str, int]


@dataclass(frozen=True)
class Usage:
    cumulative: Spend = field(default_factory=dict)
    concurrent: Spend = field(default_factory=dict)
    peak: Spend = field(default_factory=dict)
    reserved: Spend = field(default_factory=dict)


@dataclass(frozen=True)
class SpendRequest:
    estimate: Spend
    run_id: str | None = None
    reservation_id: str | None = None


@dataclass(frozen=True)
class Reservation:
    id: str
    estimate: Spend
    token: str | None = None


@dataclass(frozen=True)
class Breach:
    budget_id: str
    layer: str
    dimension: str
    limit: int
    would_be: int


@dataclass(frozen=True)
class Decision:
    ok: bool
    reservation: Reservation | None = None
    breach: Breach | None = None


UsageMap = dict[str, Usage]
MAX_UNITS = 2**53 - 1


class InvalidSpendRequest(ValueError):
    pass


class BudgetStore(Protocol):
    async def load(self, stack_id: str) -> tuple[list[Budget], UsageMap]: ...
    async def try_reserve(self, stack_id: str, req: SpendRequest) -> Decision: ...
    async def settle(self, stack_id: str, reservation: Reservation, actual: Spend) -> None: ...
    async def release(self, stack_id: str, reservation: Reservation) -> None: ...
    async def snapshot(self, stack_id: str) -> UsageMap: ...


def empty_usage() -> Usage:
    return Usage()


def validate_spend_request(req: SpendRequest) -> str:
    reservation_id = _reservation_id(req)
    _require_units(req.estimate, "estimate")
    return reservation_id


def validate_release(reservation: Reservation) -> None:
    _require_units(reservation.estimate, "reservation estimate")


def validate_settlement(
    reservation: Reservation,
    actual: Spend,
    *,
    allow_negative_actual: bool = False,
) -> None:
    validate_release(reservation)
    _require_units(actual, "actual spend", allow_negative=allow_negative_actual)


def check(budget: Budget, usage: Usage, req: SpendRequest) -> Decision:
    reservation_id = validate_spend_request(req)
    _require_units(budget.limits, f"limits of budget {budget.id!r}")
    for dimension, amount in req.estimate.items():
        limit = budget.limits.get(dimension)
        if limit is None:
            continue
        would_be = _total(
            usage.cumulative.get(dimension, 0), usage.reserved.get(dimension, 0), amount
        )
        if would_be > limit:
            return Decision(
                ok=False,
                breach=Breach(budget.id, budget.layer, dimension, limit, would_be),
            )
    return Decision(ok=True, reservation=_new_reservation(reservation_id, req.estimate))


def check_stack(stack: list[Budget], usages: UsageMap, req: SpendRequest) -> Decision:
    reservation_id = validate_spend_request(req)
    pinned = SpendRequest(req.estimate, req.run_id, reservation_id)
    for budget in stack:
        decision = check(budget, usages.get(budget.id, empty_usage()), pinned)
        if not decision.ok:
            return decision
    return Decision(ok=True, reservation=_new_reservation(reservation_id, req.estimate))


def find_replay(open_reservations: Iterable[Reservation], req: SpendRequest) -> Decision | None:
    reservation_id = validate_spend_request(req)
    for held in open_reservations:
        if held.id != reservation_id:
            continue
        if held.token is None or dict(held.estimate) != dict(req.estimate):
            raise InvalidSpendRequest(
                f"Reservation {reservation_id!r} is already open with a different estimate"
            )
        return Decision(ok=True, reservation=_copy(held))
    return None


def find_open(
    open_reservations: Iterable[Reservation], reservation: Reservation
) -> Reservation | None:
    for held in open_reservations:
        if held.id != reservation.id:
            continue
        if held.token is None:
            return Reservation(reservation.id, whole_units(reservation.estimate), None)
        if held.token == reservation.token:
            return _copy(held)
    return None


def reserve(usage: Usage, req: SpendRequest) -> Usage:
    _require_units(req.estimate, "estimate")
    return Usage(
        cumulative=dict(usage.cumulative),
        concurrent=dict(usage.concurrent),
        peak=dict(usage.peak),
        reserved=_add_delta(usage.reserved, req.estimate),
    )


def settle(usage: Usage, reservation: Reservation, actual: Spend) -> Usage:
    validate_settlement(reservation, actual)
    cumulative = dict(usage.cumulative)
    for dimension, amount in actual.items():
        cumulative[dimension] = _total(cumulative.get(dimension, 0), amount)
    return Usage(
        cumulative=cumulative,
        concurrent=dict(usage.concurrent),
        peak=dict(usage.peak),
        reserved=_add_delta(usage.reserved, {k: -v for k, v in reservation.estimate.items()}),
    )


def release(usage: Usage, reservation: Reservation) -> Usage:
    validate_release(reservation)
    return Usage(
        cumulative=dict(usage.cumulative),
        concurrent=dict(usage.concurrent),
        peak=dict(usage.peak),
        reserved=_add_delta(usage.reserved, {k: -v for k, v in reservation.estimate.items()}),
    )


def reserve_stack(stack: list[Budget], usages: UsageMap, req: SpendRequest) -> UsageMap:
    _require_units(req.estimate, "estimate")
    next_usages = dict(usages)
    for budget in stack:
        next_usages[budget.id] = reserve(next_usages.get(budget.id, empty_usage()), req)
    return next_usages


def settle_stack(
    stack: list[Budget], usages: UsageMap, reservation: Reservation, actual: Spend
) -> UsageMap:
    validate_settlement(reservation, actual)
    next_usages = dict(usages)
    for budget in stack:
        next_usages[budget.id] = settle(
            next_usages.get(budget.id, empty_usage()), reservation, actual
        )
    return next_usages


def release_stack(stack: list[Budget], usages: UsageMap, reservation: Reservation) -> UsageMap:
    validate_release(reservation)
    next_usages = dict(usages)
    for budget in stack:
        next_usages[budget.id] = release(next_usages.get(budget.id, empty_usage()), reservation)
    return next_usages


def canonicalize(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=_json_default)


def spend_request_to_wire(req: SpendRequest) -> dict[str, Any]:
    row: dict[str, Any] = {"estimate": dict(req.estimate)}
    if req.run_id is not None:
        row["runId"] = req.run_id
    if req.reservation_id is not None:
        row["reservationId"] = req.reservation_id
    return row


def spend_request_from_wire(row: Mapping[str, Any]) -> SpendRequest:
    return SpendRequest(
        estimate=whole_units(row["estimate"]),
        run_id=row.get("runId", row.get("run_id")),
        reservation_id=row.get("reservationId", row.get("reservation_id")),
    )


def reservation_to_wire(reservation: Reservation) -> dict[str, Any]:
    row: dict[str, Any] = {"id": reservation.id, "estimate": dict(reservation.estimate)}
    if reservation.token is not None:
        row["token"] = reservation.token
    return row


def reservation_from_wire(row: object) -> Reservation:
    if isinstance(row, Reservation):
        return row
    if isinstance(row, str):
        return Reservation(id=row, estimate={})
    if not isinstance(row, Mapping):
        raise TypeError("Reservation value must be an object")
    row = cast(Mapping[str, Any], row)
    token = row.get("token")
    return Reservation(
        id=str(row["id"]),
        estimate=whole_units(row["estimate"]),
        token=None if token is None else str(token),
    )


def decision_to_wire(decision: Decision) -> dict[str, Any]:
    if decision.ok:
        assert decision.reservation is not None
        return {"ok": True, "reservation": reservation_to_wire(decision.reservation)}
    assert decision.breach is not None
    breach = decision.breach
    return {
        "ok": False,
        "breach": {
            "budgetId": breach.budget_id,
            "layer": breach.layer,
            "dimension": breach.dimension,
            "limit": breach.limit,
            "wouldBe": breach.would_be,
        },
    }


def decision_from_wire(row: object) -> Decision:
    if isinstance(row, Decision):
        return row
    if not isinstance(row, Mapping):
        raise TypeError("Decision value must be an object")
    row = cast(Mapping[str, Any], row)
    if row.get("ok") is True:
        return Decision(ok=True, reservation=reservation_from_wire(row.get("reservation")))
    breach = row.get("breach")
    if isinstance(breach, Breach):
        return Decision(ok=False, breach=breach)
    if not isinstance(breach, Mapping):
        raise TypeError("Breach value must be an object")
    breach = cast(Mapping[str, Any], breach)
    return Decision(
        ok=False,
        breach=Breach(
            budget_id=str(breach.get("budgetId", breach.get("budget_id"))),
            layer=str(breach["layer"]),
            dimension=str(breach["dimension"]),
            limit=_wire_integer(breach["limit"]),
            would_be=_wire_integer(breach.get("wouldBe", breach.get("would_be"))),
        ),
    )


def _wire_integer(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise TypeError("Value must be an integer")
    if isinstance(value, float) and not value.is_integer():
        raise TypeError("Value must be an integer")
    return int(value)


def _copy(reservation: Reservation) -> Reservation:
    return Reservation(reservation.id, dict(reservation.estimate), reservation.token)


def _new_reservation(reservation_id: str, estimate: Spend) -> Reservation:
    return Reservation(reservation_id, dict(estimate), uuid.uuid4().hex)


def _reservation_id(req: SpendRequest) -> str:
    if req.reservation_id is None:
        return f"reservation_{uuid.uuid4().hex}"
    if not isinstance(req.reservation_id, str) or not req.reservation_id.strip():
        raise InvalidSpendRequest("Reservation id must be a non-empty string")
    return req.reservation_id


def _require_units(
    values: Mapping[str, object], label: str, *, allow_negative: bool = False
) -> None:
    if not isinstance(values, Mapping):
        raise InvalidSpendRequest(f"{label} must be a mapping of dimension to amount")
    for dimension, amount in values.items():
        if not isinstance(dimension, str) or not dimension:
            raise InvalidSpendRequest(f"{label} has a dimension that is not a non-empty string")
        if isinstance(amount, bool) or not isinstance(amount, int):
            raise InvalidSpendRequest(f"{label} {dimension!r} must be an integer, got {amount!r}")
        if abs(amount) > MAX_UNITS:
            raise InvalidSpendRequest(f"{label} {dimension!r} must be at most {MAX_UNITS}")
        if amount < 0 and not allow_negative:
            raise InvalidSpendRequest(f"{label} {dimension!r} must not be negative, got {amount}")


def whole_units(values: Mapping[str, Any]) -> dict[str, Any]:
    return {
        key: int(amount) if isinstance(amount, float) and amount.is_integer() else amount
        for key, amount in values.items()
    }


def _total(*amounts: int) -> int:
    result = sum(amounts)
    if abs(result) > MAX_UNITS:
        raise InvalidSpendRequest(f"Spend total {result} leaves the shared integer range")
    return result


def _add_delta(values: Spend, delta: Spend) -> Spend:
    out = dict(values)
    for dimension, amount in delta.items():
        value = _total(out.get(dimension, 0), amount)
        if value == 0:
            out.pop(dimension, None)
        else:
            out[dimension] = value
    return out


def _json_default(value: object) -> object:
    if hasattr(value, "__dict__"):
        return value.__dict__
    raise TypeError(f"Cannot serialize {type(value)!r}")
