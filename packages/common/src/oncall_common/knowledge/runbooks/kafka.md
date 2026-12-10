---
title: Kafka consumer lag
services: kafka, accounting, fraud-detection, checkout
---
Checkout publishes orders to Kafka; accounting and fraud-detection consume them.

Checks: consumer-group lag per topic; consumer pod health; producer errors in checkout;
broker health and restarts.

Mitigation: revert the triggering change; restart stuck consumers only after capturing
their state.
