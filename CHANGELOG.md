# Changelog

## Unreleased

- Spend estimates, actual spend and budget limits must be finite, non-negative integers. NaN, infinity, booleans, fractions and negative amounts now raise `InvalidSpendRequest` (Python) or `InvalidSpendRequestError` (TypeScript) instead of passing a check. Estimates are never negative. In TypeScript, a concurrent dimension goes down through a negative integer in the actual spend passed to `settle`. Express money in integer minor units, such as micro-dollars.
- `SpendRequest` takes an optional caller-supplied `reservation_id` / `reservationId`, which becomes the reservation id at every layer of a stack. Ids that are not supplied are random UUIDs instead of a per-process counter that restarted with every process. Every reservation also carries a fresh `token`. A store returns the open reservation when a request with the same id and estimate is retried, refuses the id with a different estimate, and ignores a settle or release whose token does not match the open reservation, so a replayed release cannot close a newer reservation that reuses the id. Settle and release use the estimate the store holds, not the one the caller sends back.
- `validate_spend_request` / `validateSpendRequest` and `validate_settlement` / `validateSettlement` are exported. The remote stores use them before sending. `reserve` and `release` validate their amounts too.
- Clients (Convex and remote) validate a request before sending it; the store enforces the sign of actual spend.
- Close open reservations with fractional or negative amounts before upgrading: they no longer validate.
- The Python Convex and remote stores send the shared camelCase wire fields (`runId`, `reservationId`, `budgetId`, `wouldBe`) and accept either spelling.
- Consolidated TypeScript and Python implementations into one primitive repository.
