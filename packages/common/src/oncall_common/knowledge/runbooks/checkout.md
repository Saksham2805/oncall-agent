---
title: Checkout failures
services: checkout, frontend
---
Checkout orchestrates cart, currency, payment, shipping, email, product-catalog and Kafka.
Most checkout errors originate in one of those dependencies.

Checks:
- Origin of errors in failing traces: which downstream span fails first.
- Checkout pod status: crash loops after a rollout usually mean bad configuration
  (environment variables, dependency addresses).
- Rollout history: compare the current ReplicaSet's environment with the previous one.

Mitigation: if checkout itself changed, roll back checkout. If a dependency is the origin,
fix the dependency instead.
