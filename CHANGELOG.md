# Changelog

## Unreleased

- Spend estimates, actual spend and budget limits must be finite, non-negative integers. NaN, infinity, booleans, fractions and negative amounts now raise `InvalidSpendRequest` (Python) or `InvalidSpendRequestError` (TypeScript) instead of passing a check. In TypeScript, a concurrent dimension may still release with a negative integer. Express money in integer minor units, such as micro-dollars.
- `SpendRequest` takes an optional caller-supplied `reservation_id` / `reservationId`, which becomes the reservation id at every layer of a stack. Ids that are not supplied are random UUIDs instead of a per-process counter that restarted with every process. Stores refuse to reserve an id that is still open.
- Consolidated TypeScript and Python implementations into one primitive repository.
