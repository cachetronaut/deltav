import { defaultDimensions, dimensionKind } from './dimensions.js';
import type {
  Budget,
  BudgetStack,
  Decision,
  Dimension,
  Forecast,
  Reservation,
  ReservationId,
  Spend,
  SpendRequest,
  Usage,
  UsageMap,
} from './types.js';

export class InvalidSpendRequestError extends Error {
  override readonly name = 'InvalidSpendRequestError';
}

function requireUnits(
  values: unknown,
  label: string,
  mayDecrease: (dimension: string) => boolean = () => false,
): void {
  if (values === null || typeof values !== 'object' || Array.isArray(values)) {
    throw new InvalidSpendRequestError(`${label} must be a mapping of dimension to amount`);
  }
  for (const [dimension, amount] of Object.entries(values)) {
    if (dimension === '') {
      throw new InvalidSpendRequestError(`${label} has an empty dimension name`);
    }
    if (typeof amount !== 'number' || !Number.isSafeInteger(amount)) {
      throw new InvalidSpendRequestError(
        `${label} ${JSON.stringify(dimension)} must be an integer, got ${String(amount)}`,
      );
    }
    if (amount < 0 && !mayDecrease(dimension)) {
      throw new InvalidSpendRequestError(
        `${label} ${JSON.stringify(dimension)} must not be negative, got ${amount}`,
      );
    }
  }
}

function total(...amounts: number[]): number {
  const sum = amounts.reduce((left, right) => left + right, 0);
  if (!Number.isSafeInteger(sum)) {
    throw new InvalidSpendRequestError(`Spend total ${sum} leaves the safe integer range`);
  }
  return sum;
}

function releasesConcurrency(dimensions: readonly Dimension[]): (dimension: string) => boolean {
  return (dimension) => dimensionKind(dimension, dimensions) === 'concurrent';
}

function randomHex(): string {
  return globalThis.crypto.randomUUID().replaceAll('-', '');
}

function generatedReservationId(): ReservationId {
  return `reservation_${randomHex()}`;
}

function newReservation(id: ReservationId, estimate: Spend): Reservation {
  return { id, estimate: { ...estimate }, token: randomHex() };
}

function sameSpend(left: Spend, right: Spend): boolean {
  const leftKeys = Object.keys(left);
  return (
    leftKeys.length === Object.keys(right).length &&
    leftKeys.every((key) => Object.hasOwn(right, key) && left[key] === right[key])
  );
}

function reservationIdOf(req: SpendRequest): ReservationId {
  const id: unknown = req.reservationId;
  if (id === undefined) {
    return generatedReservationId();
  }
  if (typeof id !== 'string' || id.trim() === '') {
    throw new InvalidSpendRequestError('Reservation id must be a non-empty string');
  }
  return id;
}

function numberAt(values: Readonly<Record<string, number>>, key: string): number {
  return values[key] ?? 0;
}

function setIfNonZero(target: Record<string, number>, key: string, value: number): void {
  if (value !== 0) {
    target[key] = value;
  }
}

function addDelta(values: Readonly<Record<string, number>>, delta: Spend): Record<string, number> {
  const next: Record<string, number> = { ...values };
  for (const [dimension, amount] of Object.entries(delta)) {
    const value = total(numberAt(next, dimension), amount);
    if (value === 0) {
      delete next[dimension];
    } else {
      next[dimension] = value;
    }
  }
  return next;
}

export function makeReservation(
  estimate: Spend,
  id: ReservationId = generatedReservationId(),
): Reservation {
  return newReservation(validateSpendRequest({ estimate, reservationId: id }), estimate);
}

export function validateSpendRequest(req: SpendRequest): ReservationId {
  const id = reservationIdOf(req);
  requireUnits(req.estimate, 'estimate');
  return id;
}

export function validateRelease(reservation: Reservation): void {
  requireUnits(reservation.estimate, 'reservation estimate');
}

export function validateSettlement(
  reservation: Reservation,
  actual: Spend,
  dimensions: readonly Dimension[] = defaultDimensions,
  allowNegativeActual = false,
): void {
  validateRelease(reservation);
  requireUnits(
    actual,
    'actual spend',
    allowNegativeActual ? () => true : releasesConcurrency(dimensions),
  );
}

export function openReservation(value: ReservationId | Reservation): Reservation {
  return typeof value === 'string' ? { id: value, estimate: {} } : value;
}

export function findReplay(
  open: Iterable<ReservationId | Reservation>,
  req: SpendRequest,
): Decision | undefined {
  const id = validateSpendRequest(req);
  for (const value of open) {
    const held = openReservation(value);
    if (held.id !== id) {
      continue;
    }
    if (held.token === undefined || !sameSpend(held.estimate, req.estimate)) {
      throw new InvalidSpendRequestError(
        `Reservation ${JSON.stringify(id)} is already open with a different estimate`,
      );
    }
    return { ok: true, reservation: copyReservation(held) };
  }
  return undefined;
}

export function findOpen(
  open: Iterable<ReservationId | Reservation>,
  reservation: Reservation,
): Reservation | undefined {
  for (const value of open) {
    const held = openReservation(value);
    if (held.id !== reservation.id) {
      continue;
    }
    if (held.token === undefined) {
      return copyReservation(reservation);
    }
    if (held.token === reservation.token) {
      return copyReservation(held);
    }
  }
  return undefined;
}

export function copyReservation(reservation: Reservation): Reservation {
  return reservation.token === undefined
    ? { id: reservation.id, estimate: { ...reservation.estimate } }
    : { id: reservation.id, estimate: { ...reservation.estimate }, token: reservation.token };
}

export function emptyUsage(_dimensions: readonly Dimension[] = defaultDimensions): Usage {
  return {
    cumulative: {},
    concurrent: {},
    peak: {},
    reserved: {},
  };
}

export function check(
  budget: Budget,
  usage: Usage,
  req: SpendRequest,
  dimensions: readonly Dimension[] = defaultDimensions,
): Decision {
  const id = validateSpendRequest(req);
  requireUnits(budget.limits, `limits of budget ${JSON.stringify(budget.id)}`);
  for (const [dimension, amount] of Object.entries(req.estimate)) {
    const limit = budget.limits[dimension];
    if (limit === undefined) {
      continue;
    }
    const kind = dimensionKind(dimension, dimensions);
    const base =
      kind === 'concurrent'
        ? numberAt(usage.concurrent, dimension)
        : numberAt(usage.cumulative, dimension);
    const wouldBe = total(base, numberAt(usage.reserved, dimension), amount);
    if (wouldBe > limit) {
      return {
        ok: false,
        breach: {
          budgetId: budget.id,
          layer: budget.layer,
          dimension,
          limit,
          wouldBe,
        },
      };
    }
    if (wouldBe < 0) {
      return {
        ok: false,
        breach: {
          budgetId: budget.id,
          layer: budget.layer,
          dimension,
          limit: 0,
          wouldBe,
        },
      };
    }
  }
  return { ok: true, reservation: newReservation(id, req.estimate) };
}

export function reserve(usage: Usage, req: SpendRequest): Usage {
  requireUnits(req.estimate, 'estimate');
  return {
    ...usage,
    reserved: addDelta(usage.reserved, req.estimate),
  };
}

export function settle(
  usage: Usage,
  reservation: Reservation,
  actual: Spend,
  dimensions: readonly Dimension[] = defaultDimensions,
): Usage {
  validateSettlement(reservation, actual, dimensions);
  const cumulative: Record<string, number> = { ...usage.cumulative };
  const concurrent: Record<string, number> = { ...usage.concurrent };
  const peak: Record<string, number> = { ...usage.peak };

  for (const [dimension, amount] of Object.entries(actual)) {
    const kind = dimensionKind(dimension, dimensions);
    if (kind === 'concurrent') {
      const next = total(numberAt(concurrent, dimension), amount);
      if (next < 0) {
        throw new InvalidSpendRequestError(
          `actual spend ${JSON.stringify(dimension)} would take concurrency below zero`,
        );
      }
      setIfNonZero(concurrent, dimension, next);
      if (concurrent[dimension] === 0) {
        delete concurrent[dimension];
      }
      peak[dimension] = Math.max(numberAt(peak, dimension), next);
    } else {
      setIfNonZero(cumulative, dimension, total(numberAt(cumulative, dimension), amount));
    }
  }

  return {
    cumulative,
    concurrent,
    peak,
    reserved: addDelta(usage.reserved, negate(reservation.estimate)),
  };
}

export function release(usage: Usage, reservation: Reservation): Usage {
  validateRelease(reservation);
  return {
    ...usage,
    reserved: addDelta(usage.reserved, negate(reservation.estimate)),
  };
}

export function checkStack(
  stack: BudgetStack,
  usages: UsageMap,
  req: SpendRequest,
  dimensions: readonly Dimension[] = defaultDimensions,
): Decision {
  const id = validateSpendRequest(req);
  const pinned: SpendRequest = { ...req, reservationId: id };
  for (const budget of stack) {
    const decision = check(budget, usages[budget.id] ?? emptyUsage(dimensions), pinned, dimensions);
    if (!decision.ok) {
      return decision;
    }
  }
  return { ok: true, reservation: newReservation(id, req.estimate) };
}

export function reserveStack(stack: BudgetStack, usages: UsageMap, req: SpendRequest): UsageMap {
  requireUnits(req.estimate, 'estimate');
  const next: Record<string, Usage> = { ...usages };
  for (const budget of stack) {
    next[budget.id] = reserve(next[budget.id] ?? emptyUsage(), req);
  }
  return next;
}

export function settleStack(
  stack: BudgetStack,
  usages: UsageMap,
  reservation: Reservation,
  actual: Spend,
  dimensions: readonly Dimension[] = defaultDimensions,
): UsageMap {
  validateSettlement(reservation, actual, dimensions);
  const next: Record<string, Usage> = { ...usages };
  for (const budget of stack) {
    next[budget.id] = settle(
      next[budget.id] ?? emptyUsage(dimensions),
      reservation,
      actual,
      dimensions,
    );
  }
  return next;
}

export function releaseStack(
  stack: BudgetStack,
  usages: UsageMap,
  reservation: Reservation,
): UsageMap {
  validateRelease(reservation);
  const next: Record<string, Usage> = { ...usages };
  for (const budget of stack) {
    next[budget.id] = release(next[budget.id] ?? emptyUsage(), reservation);
  }
  return next;
}

export function forecast(stack: BudgetStack, usages: UsageMap, plan: SpendRequest): Forecast {
  return {
    decision: checkStack(stack, usages, plan),
    usages,
  };
}

function negate(spend: Spend): Spend {
  const out: Record<string, number> = {};
  for (const [dimension, amount] of Object.entries(spend)) {
    out[dimension] = -amount;
  }
  return out;
}
