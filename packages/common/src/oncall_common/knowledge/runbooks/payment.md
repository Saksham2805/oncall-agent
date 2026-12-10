---
title: Payment service errors or timeouts
services: payment, checkout
---
Symptoms: checkout fails with "failed to charge card"; ServiceErrorRateHigh on payment
and often on checkout, which calls payment synchronously.

Checks:
- Error ratio and latency of payment server spans; compare with checkout's client spans.
- Payment logs at warn/error level: rejected charges, invalid tokens, unreachable dependency.
- Whether checkout's errors are all payment errors (trace origin), or checkout fails alone.
- Recent rollouts of payment, and feature-flag changes that affect payment behaviour.

Mitigation: revert the triggering change (roll back the deployment, or switch the flag back).
Do not scale payment for error-rate problems; more replicas fail the same way.
