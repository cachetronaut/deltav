from __future__ import annotations

import json
import uuid
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from typing import Protocol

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


def check(budget: Budget, usage: Usage, req: SpendRequest) -> Decision:
    reservation_id = _reservation_id(req)
    _require_units(req.estimate, "estimate")
    _require_units(budget.limits, f"limits of budget {budget.id!r}")
    for dimension, amount in req.estimate.items():
        limit = budget.limits.get(dimension)
        if limit is None:
            continue
        would_be = usage.cumulative.get(dimension, 0) + usage.reserved.get(dimension, 0) + amount
        if would_be > limit:
            return Decision(
                ok=False,
                breach=Breach(budget.id, budget.layer, dimension, limit, would_be),
            )
    return Decision(ok=True, reservation=Reservation(reservation_id, dict(req.estimate)))


def check_stack(
    stack: list[Budget],
    usages: UsageMap,
    req: SpendRequest,
    open_reservations: Collection[str] = (),
) -> Decision:
    reservation_id = _reservation_id(req)
    if reservation_id in open_reservations:
        raise InvalidSpendRequest(f"Reservation {reservation_id!r} is already open")
    _require_units(req.estimate, "estimate")
    pinned = SpendRequest(req.estimate, req.run_id, reservation_id)
    for budget in stack:
        decision = check(budget, usages.get(budget.id, empty_usage()), pinned)
        if not decision.ok:
            return decision
    return Decision(ok=True, reservation=Reservation(reservation_id, dict(req.estimate)))


def reserve(usage: Usage, req: SpendRequest) -> Usage:
    return Usage(
        cumulative=dict(usage.cumulative),
        concurrent=dict(usage.concurrent),
        peak=dict(usage.peak),
        reserved=_add_delta(usage.reserved, req.estimate),
    )


def settle(usage: Usage, reservation: Reservation, actual: Spend) -> Usage:
    _require_units(actual, "actual spend")
    cumulative = dict(usage.cumulative)
    for dimension, amount in actual.items():
        cumulative[dimension] = cumulative.get(dimension, 0) + amount
    return Usage(
        cumulative=cumulative,
        concurrent=dict(usage.concurrent),
        peak=dict(usage.peak),
        reserved=_add_delta(usage.reserved, {k: -v for k, v in reservation.estimate.items()}),
    )


def release(usage: Usage, reservation: Reservation) -> Usage:
    return Usage(
        cumulative=dict(usage.cumulative),
        concurrent=dict(usage.concurrent),
        peak=dict(usage.peak),
        reserved=_add_delta(usage.reserved, {k: -v for k, v in reservation.estimate.items()}),
    )


def reserve_stack(stack: list[Budget], usages: UsageMap, req: SpendRequest) -> UsageMap:
    next_usages = dict(usages)
    for budget in stack:
        next_usages[budget.id] = reserve(next_usages.get(budget.id, empty_usage()), req)
    return next_usages


def settle_stack(
    stack: list[Budget], usages: UsageMap, reservation: Reservation, actual: Spend
) -> UsageMap:
    next_usages = dict(usages)
    for budget in stack:
        next_usages[budget.id] = settle(
            next_usages.get(budget.id, empty_usage()), reservation, actual
        )
    return next_usages


def release_stack(stack: list[Budget], usages: UsageMap, reservation: Reservation) -> UsageMap:
    next_usages = dict(usages)
    for budget in stack:
        next_usages[budget.id] = release(next_usages.get(budget.id, empty_usage()), reservation)
    return next_usages


def canonicalize(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=_json_default)


def _reservation_id(req: SpendRequest) -> str:
    if req.reservation_id is None:
        return f"reservation_{uuid.uuid4().hex}"
    if not isinstance(req.reservation_id, str) or not req.reservation_id.strip():
        raise InvalidSpendRequest("Reservation id must be a non-empty string")
    return req.reservation_id


def _require_units(values: Mapping[str, object], label: str) -> None:
    if not isinstance(values, Mapping):
        raise InvalidSpendRequest(f"{label} must be a mapping of dimension to amount")
    for dimension, amount in values.items():
        if not isinstance(dimension, str) or not dimension:
            raise InvalidSpendRequest(f"{label} has a dimension that is not a non-empty string")
        if isinstance(amount, bool) or not isinstance(amount, int):
            raise InvalidSpendRequest(f"{label} {dimension!r} must be an integer, got {amount!r}")
        if amount < 0:
            raise InvalidSpendRequest(f"{label} {dimension!r} must not be negative, got {amount}")


def _add_delta(values: Spend, delta: Spend) -> Spend:
    out = dict(values)
    for dimension, amount in delta.items():
        value = out.get(dimension, 0) + amount
        if value == 0:
            out.pop(dimension, None)
        else:
            out[dimension] = value
    return out


def _json_default(value: object) -> object:
    if hasattr(value, "__dict__"):
        return value.__dict__
    raise TypeError(f"Cannot serialize {type(value)!r}")
