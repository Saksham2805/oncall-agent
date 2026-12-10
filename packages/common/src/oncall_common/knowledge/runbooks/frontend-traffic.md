---
title: Frontend latency during traffic spikes
services: frontend, frontend-proxy, load-generator
---
Symptoms: request rate several times its baseline, p95 latency up, few errors.

Checks: request rate at frontend-proxy against the previous 30 minutes; CPU saturation of
frontend; whether the extra load comes from a single client or route.

Mitigation: scale out frontend within limits; find and stop the source of abnormal traffic.
