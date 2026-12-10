---
title: Cart service errors
services: cart, valkey-cart, frontend
---
Cart stores carts in Valkey (valkey-cart). Errors appear on frontend add-to-cart and
get-cart calls.

Checks: cart error ratio and logs; valkey-cart pod health and restarts; recent cart rollouts
and cart-related feature flags; container kills or restarts of cart.

Mitigation: revert the change; if pods are being killed externally there is no rollback, so
report it and monitor.
