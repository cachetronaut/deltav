import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { describe, expect, it } from 'vitest';
import type { Budget, SpendRequest, UsageMap } from '../src/index';
import {
  canonicalize,
  check,
  checkStack,
  emptyUsage,
  findOpen,
  findReplay,
  forecast,
  InvalidSpendRequestError,
  makeReservation,
  release,
  releaseStack,
  reserve,
  reserveStack,
  settle,
  settleStack,
} from '../src/index';

const spendFixturePath = join(import.meta.dirname, 'conformance', 'spend', 'basic', 'request.json');
const sharedSpendFixturePath = join(
  import.meta.dirname,
  '..',
  '..',
  '..',
  '..',
  'fixtures',
  'conformance',
  'spend',
  'basic',
  'request.json',
);

function budget(id: string, layer: string, limits: Record<string, number>): Budget {
  return { id, layer, limits };
}

describe('check', () => {
  it('allows a request with enough cumulative headroom', () => {
    const decision = check(budget('budget_task', 'task', { model_cost_usd: 2 }), emptyUsage(), {
      estimate: { model_cost_usd: 1 },
    });

    expect(decision.ok).toBe(true);
  });

  it('denies the binding layer and dimension when a stack overflows', () => {
    const usages: UsageMap = {
      budget_org: emptyUsage(),
      budget_task: {
        ...emptyUsage(),
        cumulative: { model_cost_usd: 15 },
      },
    };
    const decision = checkStack(
      [
        budget('budget_org', 'org', { model_cost_usd: 100 }),
        budget('budget_task', 'task', { model_cost_usd: 20 }),
      ],
      usages,
      { estimate: { model_cost_usd: 10 } },
    );

    expect(decision).toEqual({
      ok: false,
      breach: {
        budgetId: 'budget_task',
        layer: 'task',
        dimension: 'model_cost_usd',
        limit: 20,
        wouldBe: 25,
      },
    });
  });

  it.each([
    { cost: Number.NaN },
    { cost: Number.POSITIVE_INFINITY },
    { cost: 0.5 },
    { cost: 2 ** 53 },
    { cost: -1 },
    { unlimited: -5 },
    { cost: true },
    { cost: '3' },
    { '': 1 },
  ])('rejects spend that is not a non-negative integer: %o', (estimate) => {
    expect(() =>
      check(budget('budget_task', 'task', { cost: 10 }), emptyUsage(), {
        estimate: estimate as unknown as Record<string, number>,
      }),
    ).toThrow(InvalidSpendRequestError);
  });

  it.each([Number.NaN, 0.5, -1])('rejects a budget limit of %d', (limit) => {
    expect(() =>
      check(budget('budget_task', 'task', { cost: limit }), emptyUsage(), {
        estimate: { cost: 1 },
      }),
    ).toThrow(InvalidSpendRequestError);
  });

  it('rejects a negative estimate even on a concurrent dimension', () => {
    const usage = { ...emptyUsage(), concurrent: { active_agents: 1 } };
    expect(() =>
      check(budget('budget_task', 'task', { active_agents: 1 }), usage, {
        estimate: { active_agents: -1 },
      }),
    ).toThrow(InvalidSpendRequestError);
  });

  it('lets a concurrent dimension go down through a negative actual at settle', () => {
    const reservation = makeReservation({ active_agents: 0 }, 'leave');
    const usage = { ...emptyUsage(), concurrent: { active_agents: 2 }, peak: { active_agents: 2 } };
    expect(settle(usage, reservation, { active_agents: -1 }).concurrent.active_agents).toBe(1);
    expect(() => settle(usage, reservation, { active_agents: -0.5 })).toThrow(
      InvalidSpendRequestError,
    );
  });

  it('rejects actual spend that is fractional or a negative cumulative amount', () => {
    const reservation = makeReservation({ cost: 1 }, 'job-1');
    expect(() => settle(emptyUsage(), reservation, { cost: 0.5 })).toThrow(
      InvalidSpendRequestError,
    );
    expect(() => settle(emptyUsage(), reservation, { cost: -1 })).toThrow(InvalidSpendRequestError);
  });
});

describe('reservation ids', () => {
  it('keeps the caller id across every layer of a stack', () => {
    const decision = checkStack(
      [budget('budget_org', 'org', { cost: 10 }), budget('budget_task', 'task', { cost: 10 })],
      {},
      { estimate: { cost: 1 }, reservationId: 'job-42/attempt-1' },
    );

    expect(decision).toEqual({
      ok: true,
      reservation: { id: 'job-42/attempt-1', estimate: { cost: 1 }, token: expect.any(String) },
    });
  });

  it('generates ids that do not repeat', () => {
    const ids = new Set(Array.from({ length: 100 }, () => makeReservation({ cost: 1 }).id));
    expect(ids.size).toBe(100);
    for (const id of ids) {
      expect(id).toMatch(/^reservation_[0-9a-f]{32}$/);
    }
  });

  it.each(['', '   ', 7])('rejects the reservation id %o', (reservationId) => {
    expect(() =>
      check(budget('budget_task', 'task', { cost: 10 }), emptyUsage(), {
        estimate: { cost: 1 },
        reservationId: reservationId as string,
      }),
    ).toThrow(InvalidSpendRequestError);
  });

  it('replays an open reservation and refuses the id with a different estimate', () => {
    const held = makeReservation({ cost: 1 }, 'job-42');
    const replay = findReplay(['other', held], { estimate: { cost: 1 }, reservationId: 'job-42' });
    expect(replay).toEqual({ ok: true, reservation: held });
    expect(() => findReplay([held], { estimate: { cost: 2 }, reservationId: 'job-42' })).toThrow(
      InvalidSpendRequestError,
    );
    expect(() =>
      findReplay(['job-42'], { estimate: { cost: 1 }, reservationId: 'job-42' }),
    ).toThrow(InvalidSpendRequestError);
    expect(findReplay([held], { estimate: { cost: 1 }, reservationId: 'job-43' })).toBeUndefined();
  });

  it('matches settlement to the held reservation by token', () => {
    const first = makeReservation({ cost: 3 }, 'job');
    const second = makeReservation({ cost: 1 }, 'job');
    expect(first.token).not.toBe(second.token);
    expect(findOpen([second], first)).toBeUndefined();
    const inflated = { ...second, estimate: { cost: 10 } };
    expect(findOpen([second], inflated)).toEqual(second);
    expect(findOpen(['job'], first)).toEqual(first);
  });

  it('frees the last concurrent slot when it settles back to zero', () => {
    const join = makeReservation({ active_agents: 1 }, 'join');
    const leave = makeReservation({ active_agents: 0 }, 'leave');
    const busy = settle(reserve(emptyUsage(), { estimate: join.estimate }), join, {
      active_agents: 1,
    });
    const idle = settle(busy, leave, { active_agents: -1 });
    expect(idle.concurrent.active_agents).toBeUndefined();
    expect(
      check(budget('budget_task', 'task', { active_agents: 1 }), idle, {
        estimate: { active_agents: 1 },
      }).ok,
    ).toBe(true);
  });

  it('keeps totals inside the safe integer range', () => {
    const big = { estimate: { cost: Number.MAX_SAFE_INTEGER } };
    const usage = reserve(emptyUsage(), big);
    expect(() => reserve(usage, { estimate: { cost: 2 } })).toThrow(InvalidSpendRequestError);
    const leave = makeReservation({ active_agents: 0 }, 'leave');
    const crowded = settle(emptyUsage(), leave, { active_agents: Number.MAX_SAFE_INTEGER });
    expect(() => settle(crowded, leave, { active_agents: 2 })).toThrow(InvalidSpendRequestError);
  });

  it('requires actual spend and keeps concurrency at or above zero', () => {
    const reservation = makeReservation({ active_agents: 0 }, 'leave');
    expect(() =>
      settleStack([], {}, reservation, undefined as unknown as Record<string, number>),
    ).toThrow(InvalidSpendRequestError);
    expect(() => settle(emptyUsage(), reservation, { active_agents: -2 })).toThrow(
      InvalidSpendRequestError,
    );
  });

  it('validates a settlement before an empty stack would skip it', () => {
    const reservation = makeReservation({ cost: 1 }, 'job');
    expect(() => settleStack([], {}, reservation, { cost: Number.NaN })).toThrow(
      InvalidSpendRequestError,
    );
    expect(() => releaseStack([], {}, { id: 'r', estimate: { cost: 0.5 } })).toThrow(
      InvalidSpendRequestError,
    );
    expect(() => reserveStack([], {}, { estimate: { cost: -1 } })).toThrow(
      InvalidSpendRequestError,
    );
  });

  it('rejects invalid amounts in reserve and release', () => {
    expect(() => reserve(emptyUsage(), { estimate: { cost: Number.NaN } })).toThrow(
      InvalidSpendRequestError,
    );
    expect(() => release(emptyUsage(), { id: 'r', estimate: { cost: 0.5 } })).toThrow(
      InvalidSpendRequestError,
    );
  });
});

describe('reservation lifecycle', () => {
  it('reserves an estimate and settles the actual spend', () => {
    const usage = emptyUsage();
    const decision = check(budget('budget_task', 'task', { model_cost_usd: 2 }), usage, {
      estimate: { model_cost_usd: 2 },
    });
    expect(decision.ok).toBe(true);
    if (!decision.ok) {
      return;
    }

    const reserved = reserve(usage, { estimate: decision.reservation.estimate });
    expect(reserved.reserved.model_cost_usd).toBe(2);
    const settled = settle(reserved, decision.reservation, { model_cost_usd: 1 });
    expect(settled.cumulative.model_cost_usd).toBe(1);
    expect(settled.reserved.model_cost_usd).toBeUndefined();
  });

  it('releases a reservation without recording spend', () => {
    const usage = reserve(emptyUsage(), { estimate: { model_cost_usd: 1 } });
    const decision = check(budget('budget_task', 'task', { model_cost_usd: 2 }), emptyUsage(), {
      estimate: { model_cost_usd: 1 },
    });
    expect(decision.ok).toBe(true);
    if (!decision.ok) {
      return;
    }

    expect(release(usage, decision.reservation)).toEqual(emptyUsage());
  });

  it('tracks concurrent high-water marks', () => {
    const decision = check(budget('budget_task', 'task', { active_agents: 2 }), emptyUsage(), {
      estimate: { active_agents: 1 },
    });
    expect(decision.ok).toBe(true);
    if (!decision.ok) {
      return;
    }

    const usage = settle(
      reserve(emptyUsage(), { estimate: decision.reservation.estimate }),
      decision.reservation,
      { active_agents: 1 },
    );
    expect(usage.concurrent.active_agents).toBe(1);
    expect(usage.peak.active_agents).toBe(1);
  });

  it('forecasts without mutating usage', () => {
    const usages: UsageMap = { budget_task: emptyUsage() };
    const result = forecast([budget('budget_task', 'task', { model_cost_usd: 1 })], usages, {
      estimate: { model_cost_usd: 1 },
    });

    expect(result.decision.ok).toBe(true);
    expect(result.usages).toBe(usages);
  });
});

describe('spend conformance', () => {
  it('vendors the shared spend request fixture unchanged', () => {
    expect(readFileSync(spendFixturePath, 'utf8')).toBe(
      readFileSync(sharedSpendFixturePath, 'utf8'),
    );
  });

  it('accepts the frozen spend request shape', () => {
    const request = JSON.parse(readFileSync(spendFixturePath, 'utf8')) as SpendRequest;
    expect(canonicalize(request)).toBe(
      '{"estimate":{"tokens":1200,"usd_micros":50000},"runId":"run_demo_01"}',
    );
    expect(
      check(
        budget('budget_task', 'task', { tokens: 2000, usd_micros: 100000 }),
        emptyUsage(),
        request,
      ).ok,
    ).toBe(true);
  });
});
