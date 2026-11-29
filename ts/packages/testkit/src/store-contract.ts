import type { Budget, BudgetStore, Decision } from '@delta-v/core';
import { describe, expect, it } from 'vitest';

const STACK = 'contract';

function taskBudget(limit: number): Budget {
  return {
    id: 'budget_task',
    layer: 'task',
    limits: {
      model_cost_usd: limit,
      active_agents: 1,
    },
  };
}

export function runBudgetStoreContract(
  label: string,
  makeStore: () => BudgetStore,
  stackId = STACK,
): void {
  describe(`BudgetStore contract: ${label}`, () => {
    it('atomically admits only available cumulative headroom', async () => {
      const store = makeStore();
      const attempts = await Promise.all(
        Array.from({ length: 5 }, () =>
          store.tryReserve(stackId, { estimate: { model_cost_usd: 1 } }),
        ),
      );

      const allowed = attempts.filter((decision) => decision.ok);
      const denied = attempts.filter((decision) => !decision.ok);
      expect(allowed).toHaveLength(2);
      expect(denied).toHaveLength(3);

      for (const decision of allowed) {
        await store.settle(stackId, decision.reservation, { model_cost_usd: 1 });
      }
      const snapshot = await store.snapshot(stackId);
      expect(snapshot.budget_task?.cumulative.model_cost_usd).toBe(2);
      expect(snapshot.budget_task?.reserved.model_cost_usd).toBeUndefined();
    });

    it('releases an open reservation without recording spend', async () => {
      const store = makeStore();
      const decision = await store.tryReserve(stackId, { estimate: { model_cost_usd: 1 } });
      expect(decision.ok).toBe(true);
      if (!decision.ok) {
        return;
      }

      await store.release(stackId, decision.reservation);
      const snapshot = await store.snapshot(stackId);
      expect(snapshot.budget_task?.cumulative.model_cost_usd).toBeUndefined();
      expect(snapshot.budget_task?.reserved.model_cost_usd).toBeUndefined();
    });

    it('ignores duplicate settlement of the same reservation', async () => {
      const store = makeStore();
      const decision: Decision = await store.tryReserve(stackId, {
        estimate: { model_cost_usd: 2 },
      });
      expect(decision.ok).toBe(true);
      if (!decision.ok) {
        return;
      }

      await store.settle(stackId, decision.reservation, { model_cost_usd: 1 });
      await store.settle(stackId, decision.reservation, { model_cost_usd: 1 });
      const snapshot = await store.snapshot(stackId);
      expect(snapshot.budget_task?.cumulative.model_cost_usd).toBe(1);
    });

    it('replays a retried reservation without counting it twice', async () => {
      const store = makeStore();
      const request = { estimate: { model_cost_usd: 1 }, reservationId: 'job-42/attempt-1' };
      const decision = await store.tryReserve(stackId, request);
      expect(decision.ok && decision.reservation.id).toBe('job-42/attempt-1');
      expect(await store.tryReserve(stackId, request)).toEqual(decision);
      const held = await store.snapshot(stackId);
      expect(held.budget_task?.reserved.model_cost_usd).toBe(1);
      await expect(
        store.tryReserve(stackId, { ...request, estimate: { model_cost_usd: 2 } }),
      ).rejects.toThrow(/already open/);
    });

    it('ignores a replayed release of an earlier reservation with the same id', async () => {
      const store = makeStore();
      const first = await store.tryReserve(stackId, {
        estimate: { model_cost_usd: 2 },
        reservationId: 'job',
      });
      if (!first.ok) {
        throw new Error('first reservation was denied');
      }
      await store.release(stackId, first.reservation);
      const second = await store.tryReserve(stackId, {
        estimate: { model_cost_usd: 1 },
        reservationId: 'job',
      });
      if (!second.ok) {
        throw new Error('second reservation was denied');
      }

      await store.release(stackId, first.reservation);
      await store.settle(stackId, first.reservation, { model_cost_usd: 2 });
      expect((await store.snapshot(stackId)).budget_task?.reserved.model_cost_usd).toBe(1);

      await store.settle(stackId, second.reservation, { model_cost_usd: 1 });
      const settled = await store.snapshot(stackId);
      expect(settled.budget_task?.reserved.model_cost_usd).toBeUndefined();
      expect(settled.budget_task?.cumulative.model_cost_usd).toBe(1);
    });

    it('keeps its own copy of a reservation it returned', async () => {
      const store = makeStore();
      const first = await store.tryReserve(stackId, { estimate: { model_cost_usd: 1 } });
      if (!first.ok) {
        throw new Error('first reservation was denied');
      }
      (first.reservation.estimate as Record<string, number>).model_cost_usd = 2;

      await store.release(stackId, first.reservation);
      expect((await store.snapshot(stackId)).budget_task?.reserved.model_cost_usd).toBeUndefined();
    });

    it('releases the held estimate, not the one the caller sends back', async () => {
      const store = makeStore();
      const first = await store.tryReserve(stackId, {
        estimate: { model_cost_usd: 1 },
        reservationId: 'a',
      });
      await store.tryReserve(stackId, { estimate: { model_cost_usd: 1 }, reservationId: 'b' });
      if (!first.ok) {
        throw new Error('first reservation was denied');
      }

      await store.release(stackId, { ...first.reservation, estimate: { model_cost_usd: 2 } });
      expect((await store.snapshot(stackId)).budget_task?.reserved.model_cost_usd).toBe(1);
      expect((await store.tryReserve(stackId, { estimate: { model_cost_usd: 2 } })).ok).toBe(false);
    });
  });
}

export function contractInitialState(): Record<string, { stack: readonly Budget[] }> {
  return {
    [STACK]: {
      stack: [taskBudget(2)],
    },
  };
}
