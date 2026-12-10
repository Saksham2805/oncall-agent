---
title: General triage for a new incident
services: all
---
1. Establish scope: which services alert, since when, and is the error rate or the latency
   affected. Compare with the same window before the incident.
2. Find the origin: in failing traces, the deepest failing span usually belongs to the
   service that causes the errors; callers only propagate them.
3. Look for change: deployments (new ReplicaSets), configuration and feature-flag changes in
   the hour before the first alert. Most incidents follow a change.
4. Check the runtime: pod restarts, OOM kills, unready replicas, CPU or memory near limits.
5. Prefer the smallest reversible mitigation: revert the change (rollback, flag off) before
   restarting or scaling. Restarts hide evidence.
