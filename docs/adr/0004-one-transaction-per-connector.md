# 0004. An erasure runs in one transaction per connector, for now

- Status: accepted
- Date: 2026-11-17

## Context

`vilopa erase` changes rows in several tables that reference each other. A run that stops
halfway leaves a person half-erased, and a later run may no longer find the rest: once
`orders.customer_id` is nulled, the payments found through those orders are unreachable.

The design calls for batches of 1,000 rows, one transaction per batch, with progress
checkpoints, so a person with 200,000 event rows does not hold locks for a long time. Those
checkpoints need somewhere durable to live: the job queue, planned for week 7.

## Decision

Until the job queue exists, each connector's part of an erasure runs in a single
transaction:

1. Read every target set, locking rows that will change (`SELECT ... FOR UPDATE`).
2. Re-check the blast radius on the real counts.
3. Run every step. Each delete or update must change exactly the rows it locked.
4. Verify by resolving the principal again, then commit. Any failed check rolls back.

Statements are still batched (1,000 keys each), so parameter arrays stay bounded.

## Consequences

- A crash or failed check leaves the database exactly as it was. Retrying is always safe.
- Locks are held for the whole run. Fine for typical customers (hundreds of rows); not for
  very large principals on busy tables. The 200k-row target waits for checkpoints.
- With more than one connector, commits are sequential, not atomic: if the second commit
  fails, the first stays committed. A re-run finishes the job, because every step is
  idempotent, but the evidence of the first run records an incomplete erasure.

## Revisit when

The job queue lands (week 7): move to batch-per-transaction with checkpoints recorded per
task, keeping the target snapshot in vilopa's own database.
