# oncall-agent

An AI on-call engineer. It receives alerts from a Kubernetes system, groups them into incidents, runs a multi-agent investigation across metrics, logs, traces, cluster state and recent changes, proposes a remediation, executes it only after human approval, verifies recovery, and writes a postmortem that becomes memory for the next incident.

Accuracy is measured with a fault-injection benchmark: every injected fault has a known root cause.

> Status: Phase 0 (project setup). See [docs/plan.md](docs/plan.md) for the full implementation plan and [docs/adr/](docs/adr/) for decisions.

## Stack
LangGraph · OpenAI · MCP · Cedar · Postgres + pgvector · SQS-compatible queues · OpenTelemetry · OpenTelemetry Demo on kind · Chaos Mesh · FastAPI · Next.js. AWS target: Bedrock + AgentCore.

## Development

Requirements: [uv](https://docs.astral.sh/uv/), Docker, kind, helm, kubectl.

```bash
make setup     # install Python 3.12 env, all packages, git hooks
make check     # lint + typecheck + tests (same as CI)
make help      # all targets
```

## Repository layout
```
packages/common/   shared settings, logging, telemetry
services/          ingest, correlator, dispatcher, agent, gateway, tools, control_api
deploy/            local (kind, helm, compose) and aws (terraform)
docs/              plan and architecture decision records
```
