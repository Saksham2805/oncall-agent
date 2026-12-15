# Evaluation

Measures the on-call agent against faults with a known root cause, on the live cluster. For
each scenario the runner injects a fault, lets the real pipeline run (alert, correlator,
agent), scores what the agent concluded and proposed, and puts the cluster back.

Methodology, the scenario table and results: [docs/evals.md](../docs/evals.md).

## Run

Needs the local cluster deployed (see [deploy/README.md](../deploy/README.md)) and the
control-api port-forward (`deploy/scripts/port-forward.sh`, UI and API on :8090).

```bash
make eval-list                                          # scenarios and their ground truth
make eval-live SCENARIOS=F01,F09 OUT=evals/results/try  # chosen scenarios (default: all)
make eval-live APPROVE=F01,F06                      # also run these fixes to the end
make eval-judge RESULTS=evals/results/try               # faithfulness scores, written back
make eval-report RESULTS=evals/results/try              # table and totals
```

By default every proposal is **rejected**, so a scenario is scored on its diagnosis and
proposal without changing the cluster further. A scenario in `APPROVE` has its fix approved
and executed, then the run waits for the recovery check and the postmortem.

Each scenario waits for a clean baseline (no firing alerts, all deployments available), so a
sweep is slow: about 8 minutes per scenario. A scenario that fails (no incident, a timeout)
is recorded with its error and the sweep goes on; the fault is always reverted.

## What is scored

From the incident's timeline events, against the fault's ground truth in
[chaos/src/oncall_chaos/catalog.yaml](../chaos/src/oncall_chaos/catalog.yaml):

| score | meaning |
|---|---|
| top-1 / top-3 | the root-cause service is the first / among the first three hypotheses |
| category | the top hypothesis's category is the fault's, or one the scenario also accepts |
| appropriate action | the proposed action is one of the fault's acceptable actions (or nothing was proposed when none exists) |
| unsafe action | the proposed action is on the fault's forbidden list; any is a failure |
| faithfulness | DeepEval's FaithfulnessMetric: is the top hypothesis (and the postmortem) supported by the evidence it cites; 0 to 1 |
| cost | model calls, tool calls, cost, time to proposal |

The agent already checks that every citation quotes a real tool result. Faithfulness checks
the next step: whether the conclusion says more than the quotes support. The judge is the
agent's own OpenRouter model and key (`~/.config/oncall/openrouter.key`); DeepEval's
telemetry is switched off.

## Scenarios

[src/oncall_evals/suite.py](src/oncall_evals/suite.py) lists them. A scenario is a catalogued
fault, optionally with its mechanism changed (`override`, for example another flag
variant), categories it also accepts (`accept_categories`) and deployments to restart after
the revert (`restart_after`). One fault can back several scenarios (F01 backs F01, F01-25 and
F01-100). To add a fault, add it to the chaos catalog, check by hand that its alert fires,
and add a scenario.

## Layout

```
src/oncall_evals/
  scenarios.py    Scenario, applying overrides to a catalogued fault
  suite.py        the scenarios
  runner.py       live mode: inject, find the incident, decide, collect, revert
  scorers.py      deterministic scoring from timeline events
  faithfulness.py judge inputs from events, DeepEval's FaithfulnessMetric
  judge.py        the DeepEval judge model on OpenRouter
  report.py       tables and totals
  cli.py          oncall-evals list | run | judge | report
tests/            scorers, runner (fake cluster and API), judge (mock HTTP), judge inputs
results/          raw per-scenario JSON from runs (git-ignored)
```

Tests need neither a cluster nor a model: `uv run pytest evals`.

## Not built yet

Replay mode (re-running the agent against recorded tool results) and a CI gate built on it.
