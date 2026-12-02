# ADR-0001: Technology stack

- Status: accepted
- Date: 2026-12-02

## Context
The project is an alert-driven incident investigation agent that must be built locally first and later deployed to AWS. It needs durable multi-step agent state, a queue between ingestion and investigation, a relational system of record with vector search, authorization on tool calls, and reproducible evaluation.

## Decision

| Concern | Choice |
|---|---|
| Language | Python 3.12 for services; TypeScript only for the UI |
| Packaging | `uv` workspace (`packages/*`, `services/*`), single lockfile |
| Agent framework | LangGraph with the Postgres checkpointer |
| LLM | OpenAI models, configured per graph node behind an `LLMFactory` |
| Tool protocol | MCP over streamable HTTP |
| Authorization | Cedar policies (`cedarpy` locally, AgentCore Policy on AWS) |
| Database | Postgres 16 + pgvector |
| Queue | SQS-compatible FIFO queues (ElasticMQ locally, SQS on AWS) |
| Target system | OpenTelemetry Demo on kind, faults via flagd and Chaos Mesh |
| Target observability | kube-prometheus-stack, Loki, Tempo |
| Agent observability | OpenTelemetry over OTLP (Phoenix locally) |
| Quality | ruff, pyright, pytest, pre-commit, GitHub Actions |

## Consequences
- One framework (LangGraph) carries the core logic; a second framework is only considered as an isolated A2A sub-agent.
- Postgres doubles as vector store, which keeps operations simple; a dedicated vector database is adopted only if benchmarks justify it.
- SQS-compatible queues locally mean no queue code changes on AWS, at the cost of not using Kafka.
- Python 3.12 is installed through `uv` (the host system Python is 3.8).
