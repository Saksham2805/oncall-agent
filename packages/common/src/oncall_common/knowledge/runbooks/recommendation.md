---
title: Recommendation service memory growth or OOM kills
services: recommendation, product-catalog, frontend
---
Symptoms: rising memory, OOMKilled restarts, slow recommendations.

Checks: memory working set against the container limit over the last hour; restart reasons;
recent rollouts that changed resource limits; cache-related feature flags.

Mitigation: if a change reduced limits or enabled a leaking code path, revert it. A restart
only buys time when memory grows without bound.
