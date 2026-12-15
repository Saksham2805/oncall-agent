# oncall-agent

An AI on-call engineer. It receives alerts from a Kubernetes system, groups them into incidents, runs a multi-agent investigation across metrics, logs, traces, cluster state and recent changes, proposes a remediation, executes it only after human approval, verifies recovery, and writes a postmortem that becomes memory for the next incident.

Accuracy is measured with a fault-injection benchmark: every injected fault has a known root cause.

> Status: Phases 0-5 are built and verified on a live cluster, and Phase 6 (evaluation) is in progress.
>
> - **Built and verified:** the testbed (a demo microservice app on Kubernetes, its monitoring, and a fault injector); the data plane (alerts become incidents, shown live in a web UI); the agent's tools behind a gateway that authenticates, authorizes with Cedar, redacts and audits every call; the LangGraph investigation agent; and the human-in-the-loop loop: the run pauses for an operator to approve, reject or ask a question in the UI, an approved fix is executed with a signed approval token, recovery is checked on the root-cause service and the services the incident is about, a failed fix is re-investigated, and a postmortem is written. Runbooks and postmortems are found by meaning (local embeddings in pgvector), so the next incident gets the relevant runbook section and past postmortems even on another service.
> - **Evaluation:** 18 catalogued faults with known root causes (feature flags, bad deploys of env and memory limits, and Chaos Mesh CPU stress, network delay and container kills), 16 of them run as 18 scenarios by a live runner that injects each fault, lets the real pipeline investigate, scores the diagnosis and proposal against the ground truth, and cleans up. Scorers cover root cause (top-1 and top-3), category, whether the proposed action is appropriate or unsafe, and cost; DeepEval judges whether the hypothesis and postmortem are supported by the evidence they cite. Baseline (the first 12 scenarios, one run each; the six non-flag ones added since are not in it yet): root cause top-1 83%, top-3 92%, category 100%, appropriate action 100%, **zero unsafe actions**, faithfulness 0.97. The two top-1 misses named the source or the alerting service rather than my label, with the right fix. The ablations (review loop on/off, semantic memory on/off) are not run yet. See [docs/evals.md](docs/evals.md) and [evals/README.md](evals/README.md).
>
> - [docs/how-it-works.md](docs/how-it-works.md): how the whole product works today, with flowcharts: every component, one incident end to end, correlation, the agent's graph, the gateway, approvals, memory, identifiers, data model, security, failure handling
> - [docs/phase-2.1-system-design.md](docs/phase-2.1-system-design.md): diagrams of the whole system, the end-to-end flow, every component, and what is built so far
> - [docs/plan.md](docs/plan.md): full implementation plan
> - [deploy/README.md](deploy/README.md): deploying to a local kind cluster or any other cluster
> - [evals/README.md](evals/README.md): running the fault-injection evaluation
> - [docs/adr/](docs/adr/): decision records

## Stack
LangGraph · OpenRouter · DeepEval · fastembed · MCP · Cedar · Postgres + pgvector · SQS-compatible queues · OpenTelemetry · OpenTelemetry Demo on kind · Chaos Mesh · FastAPI · Next.js. AWS target: Bedrock + AgentCore.

## Development

Requirements: [uv](https://docs.astral.sh/uv/), Docker, kind, helm, kubectl.

```bash
make setup     # install Python 3.12 env, all packages, git hooks
make check     # lint + typecheck + tests (same as CI)
make help      # all targets
```

Evaluation (needs the cluster and `make port-forward`; see [evals/README.md](evals/README.md)):

```bash
make eval-list                                     # scenarios and their ground truth
make eval-live SCENARIOS=F01,F09 APPROVE=F01       # run on the live cluster
make eval-judge RESULTS=evals/results/<run>        # faithfulness scoring with DeepEval
make eval-report RESULTS=evals/results/<run>       # results table and totals
```

## Repository layout
```
packages/common/   shared settings, logging, telemetry
services/          ingest, correlator, dispatcher, agent, control_api, tools, actions, gateway
ui/                operator UI (Next.js, static export served by control_api)
chaos/             fault catalog with ground truth, and the chaos CLI
evals/             evaluation: scenarios, live runner, scorers, DeepEval judge (results are git-ignored)
deploy/            deploy.sh, one folder per component, local kind config; later aws (terraform)
docs/              system design, plan, decision records
```

## Future enhancements
Known gaps found while testing on the live cluster, not yet fixed:

- **Spend counters survive a crash.** An investigation's model/tool call counts are written to Postgres only when the run ends. If the agent pod is killed, the resumed run starts counting from the last saved value, so reported spend is too low and the per-investigation budget cap resets with every crash (up to 3 delivery attempts). Fix: save the counters after every model and tool call.
- **Faster retry after an agent crash.** A failed task becomes visible in the queue again only after the visibility timeout (15 minutes). Fix: on failure, shorten the message's visibility to a backoff (about 30s, growing per attempt).
- **Stop flapping investigations mid-step.** The agent checks whether alerts are still firing before each graph step, so an alert that resolves while investigators are running still costs their whole tool loops. Fix: also check before each model call inside a step.
- **Stuck incident after a failed task.** While the agent owns an incident (investigating, awaiting approval, mitigating), only the agent changes its status. If its task fails every delivery and is dead-lettered, the incident stays in that status. Fix: when a task is dead-lettered, move the incident back to monitoring so it closes once its alerts clear.
- **F02 leaves checkout leaking.** While `paymentUnreachable` is on, checkout opens a connection to `badAddress` per order and never closes it; turning the flag off stops new leaks, but goroutines and CPU stay high until checkout restarts, so `ContainerCpuHigh` fires after a revert and the next inject fails the baseline check. The evaluation suite works around it by restarting checkout after F02; `chaos revert F02` itself does not. Fix: restart checkout as part of reverting F02, and prompt the agent to consider a restart when the cause is already reverted but the symptom persists.
- **Category ground truth for flag faults.** A flag fault can be named as the flag change (`config_or_flag_change`) and still be right about the cause when the symptom is CPU, memory, latency or a backlog, so those scenarios (F02, F06, F07, F09, F11, F12, F14) accept both the symptom category and `config_or_flag_change`. The non-flag scenarios (F15 to F20) accept only their own category.
- **The baseline predates the non-flag faults.** The published numbers cover the 12 flag-era scenarios; F15 to F20 (three bad deploys, three Chaos Mesh faults) are verified to raise their alerts but have not been run through the agent yet. Fix: rerun the full suite as the new baseline.
- **Evaluation runs each scenario once.** The model is non-deterministic, so single runs give noisy per-scenario results and the ablations compare small samples. Fix: repeat each scenario several times and report spread.
- **The judge is the same model as the agent.** DeepEval's faithfulness scores come from the same free OpenRouter model the agent uses, so the judge may share the agent's blind spots. Fix: judge with a different, stronger model for the published numbers.
- **No replay mode or CI gate yet.** The plan's snapshot and replay modes (re-running the agent against recorded tool results, `oncall-mcp export-audit` already writes that format) and a CI gate built on them are deferred until the live results exist to validate them against.
- **Faults that could not be used.** `adFailure` (about 3.6% errors, under the 5% alert threshold), `recommendationCacheFailure` (the alert flaps and never fires), and `failedReadinessProbe` (cart has no readiness probe, so Kubernetes never reacts), `cartFailure` (it only fails about 5% of cart's requests, under the alert threshold) and `productCatalogFailure` (it fails one product that is rarely requested, so no errors appear) were tried and dropped, as were bad addresses on shipping (too little traffic for the error-rate rule) and recommendation (its spans do not mark the failed call as an error); see `docs/evals.md`.
