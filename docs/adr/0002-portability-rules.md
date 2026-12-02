# ADR-0002: Local-first with AWS portability

- Status: accepted
- Date: 2026-12-02

## Context
Development happens on a local machine to keep cost and iteration time low. The system will later run on AWS (Bedrock, AgentCore Runtime / Gateway / Policy / Identity / Memory, SQS, RDS, Lambda). Moving should require swapping adapters, not rewriting services.

## Decision
1. **Stateless agent server.** No important state in process memory; everything lives in Postgres (domain tables and LangGraph checkpoints).
2. **Approval pauses end the run.** `interrupt()` persists a checkpoint and the invocation returns; an approval re-invokes with the same `thread_id`.
3. **AgentCore Runtime HTTP contract** for the agent from day one: `POST /invocations`, `GET /ping`, port 8080.
4. **Configuration only through environment** (`pydantic-settings`, `ONCALL_` prefix). No hardcoded endpoints, queue names, model IDs, or secrets.
5. **Thin adapters.** Business logic lives in plain functions; FastAPI routes, MCP tools, and Lambda handlers wrap them.
6. **Interfaces for swappable parts:** `LLMFactory`, `QueueClient`, `MemoryStore`, `SecretsProvider`, telemetry exporter.
7. **Multi-arch container images** (`linux/amd64`, `linux/arm64`).
8. **Cedar policies as files** under `policies/`, loaded by the local gateway and later by AgentCore Policy.
9. **OTLP everywhere** for traces, so only the exporter endpoint changes.

## Consequences
- Slightly more structure up front (interfaces, wrappers) in exchange for a low-risk migration.
- Local-only conveniences (in-memory state, long-held requests) are not allowed even when they would be simpler.
