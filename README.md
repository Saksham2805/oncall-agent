# oncall-agent

An AI on-call engineer. It receives alerts from a Kubernetes system, groups them into incidents, runs a multi-agent investigation across metrics, logs, traces, cluster state and recent changes, proposes a remediation, executes it only after human approval, verifies recovery, and writes a postmortem that becomes memory for the next incident.

Accuracy is measured with a fault-injection benchmark: every injected fault has a known root cause.

> Status: built and verified on a live cluster: the testbed (a demo microservice app on Kubernetes, its monitoring, and a fault injector), the data plane (alerts become incidents, shown live in a web UI), the agent's 19 tools behind a gateway that authenticates, authorizes with Cedar, redacts and audits every call, with writes requiring a human approval, and the LangGraph investigation agent, which finds the root cause of injected faults and proposes a fix as a dry-run preview. Approval and execution of fixes are next.
>
> - [docs/phase-2.1-system-design.md](docs/phase-2.1-system-design.md): diagrams of the whole system, the end-to-end flow, every component, and what is built so far
> - [docs/plan.md](docs/plan.md): full implementation plan
> - [deploy/README.md](deploy/README.md): deploying to a local kind cluster or any other cluster
> - [docs/adr/](docs/adr/): decision records

## Stack
LangGraph · OpenRouter · MCP · Cedar · Postgres + pgvector · SQS-compatible queues · OpenTelemetry · OpenTelemetry Demo on kind · Chaos Mesh · FastAPI · Next.js. AWS target: Bedrock + AgentCore.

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
services/          ingest, correlator, dispatcher, agent, control_api, tools, actions, gateway
ui/                operator UI (Next.js, static export served by control_api)
chaos/             fault catalog with ground truth, and the chaos CLI
deploy/            deploy.sh, one folder per component, local kind config; later aws (terraform)
evals/snapshots/   audited tool-call recordings for replay in evaluations
docs/              system design, plan, decision records
```

## Future enhancements
Known gaps found while testing on the live cluster, not yet fixed:

- **Spend counters survive a crash.** An investigation's model/tool call counts are written to Postgres only when the run ends. If the agent pod is killed, the resumed run starts counting from the last saved value, so reported spend is too low and the per-investigation budget cap resets with every crash (up to 3 delivery attempts). Fix: save the counters after every model and tool call.
- **Faster retry after an agent crash.** A failed task becomes visible in the queue again only after the visibility timeout (15 minutes). Fix: on failure, shorten the message's visibility to a backoff (about 30s, growing per attempt).
- **Stop flapping investigations mid-step.** The agent checks whether alerts are still firing before each graph step, so an alert that resolves while investigators are running still costs their whole tool loops. Fix: also check before each model call inside a step.
- **F02 ground truth.** F02 is triggered by a feature flag on payment but labelled `dependency_failure`; under the category definitions the agent uses, that reads as `config_or_flag_change`. Settle the label or the root-cause service before benchmarking F02.
