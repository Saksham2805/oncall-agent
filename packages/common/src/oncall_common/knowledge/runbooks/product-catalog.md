---
title: Product catalog errors or slowness
services: product-catalog, astronomy-db, frontend, recommendation, checkout
---
Product catalog serves product lookups for frontend, recommendation and checkout, backed by
astronomy-db (Postgres).

Checks: which products fail (one id or all); astronomy-db health; lock contention or slow
queries; DNS or network errors reaching the database; recent rollouts and flags.

Mitigation: revert the change. For database or network faults with no change to revert,
report and monitor.
