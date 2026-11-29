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

function releasesConcurrency(dimensions: readonly Dimension[]): (dimension: string) => boolean {
  return (dimension) => dimensionKind(dimension, dimensions) === 'concurrent';
}

function generatedReservationId(): ReservationId {
  return `reservation_${globalThis.crypto.randomUUID().replaceAll('-', '')}`;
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
    const value = numberAt(next, dimension) + amount;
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
  dimensions: readonly Dimension[] = defaultDimensions,
): Reservation {
  requireUnits(estimate, 'estimate', releasesConcurrency(dimensions));
  return { id: reservationIdOf({ estimate, reservationId: id }), estimate: { ...estimate } };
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
  const id = reservationIdOf(req);
  requireUnits(req.estimate, 'estimate', releasesConcurrency(dimensions));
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
    const wouldBe = base + numberAt(usage.reserved, dimension) + amount;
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
  return { ok: true, reservation: { id, estimate: { ...req.estimate } } };
}

export function reserve(usage: Usage, req: SpendRequest): Usage {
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
  requireUnits(actual, 'actual spend', releasesConcurrency(dimensions));
  const cumulative: Record<string, number> = { ...usage.cumulative };
  const concurrent: Record<string, number> = { ...usage.concurrent };
  const peak: Record<string, number> = { ...usage.peak };

  for (const [dimension, amount] of Object.entries(actual)) {
    const kind = dimensionKind(dimension, dimensions);
    if (kind === 'concurrent') {
      const next = numberAt(concurrent, dimension) + amount;
      setIfNonZero(concurrent, dimension, next);
      if (concurrent[dimension] === 0) {
        delete concurrent[dimension];
      }
      peak[dimension] = Math.max(numberAt(peak, dimension), next);
    } else {
      setIfNonZero(cumulative, dimension, numberAt(cumulative, dimension) + amount);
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
  openReservations: Iterable<ReservationId> = [],
): Decision {
  const id = reservationIdOf(req);
  for (const open of openReservations) {
    if (open === id) {
      throw new InvalidSpendRequestError(`Reservation ${JSON.stringify(id)} is already open`);
    }
  }
  requireUnits(req.estimate, 'estimate', releasesConcurrency(dimensions));
  const pinned: SpendRequest = { ...req, reservationId: id };
  for (const budget of stack) {
    const decision = check(budget, usages[budget.id] ?? emptyUsage(dimensions), pinned, dimensions);
    if (!decision.ok) {
      return decision;
    }
  }
  return { ok: true, reservation: { id, estimate: { ...req.estimate } } };
}

export function reserveStack(stack: BudgetStack, usages: UsageMap, req: SpendRequest): UsageMap {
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
