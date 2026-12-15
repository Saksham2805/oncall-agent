# How it works

A walkthrough of the whole product as it is built today: every component, how a single alert
becomes an investigated, fixed and written-up incident, how the pieces find each other, and how
they talk. The diagrams are Mermaid and render on GitHub.

For the design rationale and the original plan see [phase-2.1-system-design.md](phase-2.1-system-design.md)
and [plan.md](plan.md); for measured accuracy see [evals.md](evals.md).

**Contents**
1. [The product in one picture](#1-the-product-in-one-picture)
2. [How the parts talk: protocols (and why no A2A)](#2-how-the-parts-talk-protocols-and-why-no-a2a)
3. [One incident, end to end](#3-one-incident-end-to-end)
4. [Detection: from a metric to an alert message](#4-detection-from-a-metric-to-an-alert-message)
5. [Correlation: from alerts to incidents](#5-correlation-from-alerts-to-incidents)
6. [Dispatch: queues and delivery guarantees](#6-dispatch-queues-and-delivery-guarantees)
7. [The agent: how an investigation runs](#7-the-agent-how-an-investigation-runs)
8. [Tool access: the gateway, tools and actions](#8-tool-access-the-gateway-tools-and-actions)
9. [Human in the loop: approve, reject, ask](#9-human-in-the-loop-approve-reject-ask)
10. [Memory: runbooks and past incidents](#10-memory-runbooks-and-past-incidents)
11. [The live UI](#11-the-live-ui)
12. [How everything is linked: identifiers](#12-how-everything-is-linked-identifiers)
13. [Data model](#13-data-model)
14. [Security model](#14-security-model)
15. [What happens when things fail](#15-what-happens-when-things-fail)
16. [Not built, or built differently from the plan](#16-not-built-or-built-differently-from-the-plan)

---

## 1. The product in one picture

The system has two halves. The **testbed** is a real microservice application (the OpenTelemetry
Demo, about 20 services) with its monitoring and a fault injector; it is what breaks. The
**product** is the AI on-call engineer: it notices, groups, investigates, proposes a fix, waits for
a human, acts, checks that it worked, and writes the postmortem.

```mermaid
flowchart LR
  subgraph TESTBED["Testbed (namespaces otel-demo, observability, chaos-mesh)"]
    CHAOS["chaos CLI<br/>fault catalog"]
    APP["OTel Demo app<br/>~20 services + flagd"]
    OBS["Prometheus · Loki · Tempo<br/>8 alert rules"]
    AM["Alertmanager"]
    CHAOS -- "inject / revert" --> APP
    APP -- "metrics, logs, traces" --> OBS
    OBS --> AM
  end

  subgraph PRODUCT["Product (namespace oncall-system)"]
    ING["ingest"]
    AQ[("alerts.fifo")]
    COR["correlator"]
    TQ[("agent-tasks.fifo")]
    DIS["dispatcher"]
    AGENT["agent<br/>LangGraph"]
    GW["gateway<br/>auth · Cedar · redaction · audit"]
    TOOLS["tools<br/>15 read-only tools"]
    ACT["actions<br/>4 write tools"]
    CAPI["control-api<br/>REST · SSE · decisions"]
    UI["operator UI"]
    DB[("Postgres + pgvector")]
  end

  LLM(["OpenRouter<br/>LLM"])
  OP(["operator"])

  AM -- "webhook" --> ING --> AQ --> COR --> TQ --> DIS -- "HTTP" --> AGENT
  AGENT -- "MCP" --> GW
  GW -- "MCP" --> TOOLS
  GW -- "MCP" --> ACT
  TOOLS -- "query" --> OBS
  TOOLS -- "read" --> APP
  ACT -- "change" --> APP
  AGENT -- "HTTPS" --> LLM
  ING & COR & AGENT & GW & CAPI --- DB
  CAPI --> UI --> OP
  OP -- "approve / reject / ask" --> CAPI -- "task" --> TQ
```

| Component | Job | Code |
|---|---|---|
| ingest | receive Alertmanager webhooks, store alerts, publish changes | `services/ingest` |
| correlator | group alerts into incidents, open and close incidents, start investigations | `services/correlator` |
| dispatcher | deliver agent tasks to the agent over HTTP | `services/dispatcher` |
| agent | run the investigation graph, pause for approval, act, verify, write the postmortem | `services/agent` |
| gateway | the only door to tools: authenticate, authorize, redact, audit | `services/gateway` |
| tools | 15 read-only MCP tools over metrics, logs, traces, Kubernetes, changes, knowledge | `services/tools` |
| actions | 4 write MCP tools (rollback, restart, scale, feature flag), approval-bound | `services/actions` |
| control-api | incidents API, live updates, the decision endpoint, serves the UI | `services/control_api` |
| UI | incident list and incident page (Next.js static export) | `ui/` |
| chaos | fault catalog with ground truth; inject, revert, baseline check | `chaos/` |
| evals | scenario runner and scorers | `evals/` |

---

## 2. How the parts talk: protocols (and why no A2A)

**There is no agent-to-agent (A2A) protocol in the system.** A2A was in the plan only as an optional
stretch goal (an extra investigator written in a second agent framework, deferred until after
evaluation) and was never built. The "multiple agents" of the investigation, the triage step, the
five domain investigators, the synthesizer, the critic and the recommender, are **nodes of one
LangGraph graph in one process**. They share the graph's state; the investigators run in parallel
as branches of that graph. Nothing about them goes over a network protocol.

The protocol that matters is **MCP** (Model Context Protocol): every tool call the agent makes is an
MCP call to the gateway, which itself is an MCP proxy in front of two MCP servers. Everything else
is plain HTTP, SQS-style queues, and Postgres.

| From → To | Protocol | Authentication | Carries |
|---|---|---|---|
| Alertmanager → ingest | HTTP webhook (`POST /alertmanager`) | bearer token, secret `oncall-ingest-token` | batches of alerts |
| ingest → correlator | queue `alerts.fifo` (SQS API, ElasticMQ locally) | in-cluster | one `alert.v1` message per alert state change |
| correlator, control-api → dispatcher | queue `agent-tasks.fifo` | in-cluster | `agent_task.v1`: start, resume, follow-up |
| dispatcher → agent | HTTP `POST /invocations` (AgentCore Runtime contract) | in-cluster | the task |
| agent → gateway | **MCP** over streamable HTTP, `/mcp` | Kubernetes ServiceAccount token, audience `oncall-gateway`, checked by TokenReview | tool calls, with incident and investigation ids in headers |
| gateway → tools, actions | **MCP** over streamable HTTP | NetworkPolicy: only the gateway may connect | the authorized call |
| agent → OpenRouter | HTTPS, OpenAI-compatible chat completions | API key, secret `oncall-openrouter` | prompts, tool definitions, replies |
| tools → Prometheus, Loki, Tempo | HTTP APIs (PromQL, LogQL, TraceQL) | in-cluster | queries |
| tools, actions → Kubernetes | Kubernetes API | own ServiceAccounts, read-only vs write RBAC | reads, writes |
| actions → flagd-ui | HTTP `POST /api/write` | in-cluster | the full flag document |
| everything → Postgres | SQL | `oncall-db` secret | the system of record |
| Postgres → control-api | `LISTEN/NOTIFY` on channel `oncall_events` | — | "something changed for incident X" |
| control-api → browser | HTTP REST and Server-Sent Events | none (single-operator local deployment) | incidents, live timeline |

The agent's HTTP contract (`POST /invocations`, `GET /ping`, port 8080) is the Amazon Bedrock
AgentCore Runtime contract, so the same agent can later run on AgentCore unchanged. MCP uses
`fastmcp` 4.2.8 / `mcp` 2.3.0.

---

## 3. One incident, end to end

What happens from the moment something breaks to the incident being closed, using a real case: the
`paymentFailure` feature flag is turned on, so payment fails half of its charges.

```mermaid
sequenceDiagram
  autonumber
  participant App as payment (otel-demo)
  participant Prom as Prometheus + Alertmanager
  participant Ing as ingest
  participant Cor as correlator
  participant Dis as dispatcher
  participant Ag as agent
  participant GW as gateway
  participant Tools as tools / actions
  participant API as control-api
  participant Op as operator (UI)

  App->>Prom: error spans (span metrics)
  Note over Prom: error ratio over 5% for 1 minute
  Prom->>Ing: webhook: ServiceErrorRateHigh payment
  Ing->>Ing: upsert alert, publish on state change
  Ing->>Cor: alerts.fifo
  Cor->>Cor: no related open incident, so open one
  Cor->>Dis: agent-tasks.fifo: start (once per incident)
  Dis->>Ag: POST /invocations
  Ag->>GW: MCP: load context, then investigators' tool calls
  GW->>Tools: authorized, audited calls
  Tools-->>Ag: redacted results
  Ag->>Ag: triage, investigate, synthesize, critic, recommend
  Ag->>GW: set_feature_flag dry run (preview)
  Ag-->>Op: action_proposed, status awaiting_approval (via Postgres, SSE)
  Note over Ag: run pauses, checkpoint saved, nothing left running
  Op->>API: Approve
  API->>API: mint approval token bound to tool and arguments
  API->>Dis: agent-tasks.fifo: resume with token
  Dis->>Ag: POST /invocations
  Ag->>GW: set_feature_flag dry_run false + token
  GW->>Tools: token checked, Cedar allows, audited
  Tools->>App: flag written live, flagd notifies clients
  Ag->>Ag: verify: alerts clear and error ratio under 2%
  Ag->>Ag: write postmortem (stored for future incidents)
  Ag-->>API: investigation_finished, status monitoring
  Prom->>Ing: alert resolved
  Ing->>Cor: alerts.fifo
  Cor->>Cor: nothing firing, so incident resolved
```

Typical timings on the local cluster (from the evaluation baseline): 110 to 230 seconds from
injection to the incident opening (the alert rules need a minute or two of sustained signal), and 33
to 115 seconds from the incident opening to a proposal (median 84), much of it the free model's rate
limit of 18 requests a minute.

---

## 4. Detection: from a metric to an alert message

The demo services export traces through an OpenTelemetry Collector whose span-metrics connector
turns spans into Prometheus metrics (`traces_span_metrics_calls_total`, durations). Prometheus
evaluates eight alert rules every 15 seconds
([deploy/components/alert-rules/rules.yaml](../deploy/components/alert-rules/rules.yaml)):

| Rule | Fires when | Hold |
|---|---|---|
| ServiceErrorRateHigh | a service's server-span error ratio is over 5% (with some traffic) | 1 min |
| ServiceLatencyP95High | a service's p95 server-span latency is over 1 s | 2 min |
| FrontendTrafficSpike | frontend-proxy's request rate is over 3x its 30-minute baseline | 1 min |
| PodCrashLooping | a container restarted twice in 5 minutes | 0 |
| ContainerOOMKilled | a container was OOM-killed and restarted | 0 |
| DeploymentUnavailable | a deployment has fewer available replicas than desired | 2 min |
| ContainerCpuHigh | a container uses over 0.8 cores | 2 min |
| KafkaConsumerLagHigh | a consumer group's lag on a topic is over 100 messages | 2 min |

Every alert carries a `service_name` label, which is what the product groups by.

Alertmanager posts firing and resolved alerts to **ingest** (`POST /alertmanager`, bearer token).
For each alert ingest:

1. **normalises** it: the service is the first of the labels `service_name`, `service`, `job`; the
   fingerprint is Alertmanager's, or a hash of the label set;
2. **upserts** it into `alerts`, keyed by (fingerprint, starts_at), so Alertmanager's repeats are
   harmless;
3. **publishes only state changes** to `alerts.fifo`: the row remembers the last published status,
   so a re-sent firing alert is not published again. If publishing fails, ingest returns 503,
   Alertmanager retries, and the retry publishes.

---

## 5. Correlation: from alerts to incidents

The correlator turns a stream of alert messages into incidents: one incident per underlying problem,
even when the problem shows up as several alerts on several services. Every message is handled
inside one transaction under a Postgres advisory lock, so two messages never correlate at once.

```mermaid
flowchart TD
  M["alert message"] --> S{"status?"}
  S -- firing --> A{"already attached to<br/>an open incident?"}
  A -- yes --> T["refresh last_alert_at"]
  A -- no --> R["related services =<br/>the service + its direct callers and callees<br/>(service catalog)"]
  R --> C{"open incidents that overlap the related services,<br/>and either contain this service<br/>or had an alert in the last 5 minutes?"}
  C -- none --> N["open a new incident<br/>status open, new thread_id<br/>event incident_opened"]
  C -- one or more --> J["attach to the oldest<br/>union services, keep the highest severity<br/>event alert_attached"]
  J --> MG{"more than one candidate?"}
  MG -- yes --> MERGE["merge the others into the oldest<br/>alerts move over, status merged<br/>events incident_merged / merged_into_incident"]
  N --> ST["send a start task,<br/>at most once per incident"]
  J --> ST
  S -- resolved --> RS["event alert_resolved"]
  RS --> AR{"status open or monitoring,<br/>and nothing firing?"}
  AR -- yes --> CLOSE["status resolved"]
  AR -- "no: the agent owns it" --> LOG["event all_alerts_resolved<br/>(the agent decides)"]
```

**Why "neighbours" matter.** When payment fails, checkout (which calls payment) fails too and alerts
on its own. Because checkout and payment are one call apart in the service catalog
(`packages/common/.../service_catalog.yaml`, 19 services), the second alert joins the first
incident instead of opening a second one. The window (300 s) keeps an unrelated failure an hour
later from joining an old incident.

**Merging.** An alert can relate to two incidents that were opened separately, for example a
frontend alert bridging a cart incident and a frontend-proxy incident. Then the newer incidents are
merged into the oldest: one investigation, not two.

**Start exactly once.** The start task is sent with the deduplication id `{incident_id}:start`, and
the incident is stamped `start_enqueued_at`, so redelivered alerts never start a second
investigation.

### Incident lifecycle

```mermaid
stateDiagram-v2
  [*] --> open: first alert (correlator)
  open --> investigating: agent starts
  investigating --> awaiting_approval: fix proposed
  awaiting_approval --> mitigating: operator approves
  awaiting_approval --> investigating: operator asks a question
  awaiting_approval --> monitoring: operator rejects
  mitigating --> investigating: fix did not work, retry
  mitigating --> monitoring: run finished
  investigating --> monitoring: run finished (no fix, partial, or timed out)
  monitoring --> resolved: all alerts clear (correlator)
  open --> resolved: all alerts clear before the agent starts
  open --> merged: absorbed into an older incident
  investigating --> merged: absorbed into an older incident
  resolved --> [*]
  merged --> [*]
```

Who may change the status is split on purpose: the **correlator** owns `open`, `monitoring` and the
automatic close; the **agent** owns everything in between. While the agent is mid-decision, alerts
clearing do not close the incident under it, so it can finish verifying and write the postmortem.

---

## 6. Dispatch: queues and delivery guarantees

| Queue | Visibility timeout | Dead letter after | Group (ordering) | Deduplication |
|---|---|---|---|---|
| `alerts.fifo` | 30 s | 3 receives → `alerts-dlq.fifo` | service | fingerprint + starts_at + status |
| `agent-tasks.fifo` | 900 s | 3 receives → `agent-tasks-dlq.fifo` | incident | `{incident}:start`, or the task id |

Both are FIFO queues (ElasticMQ locally; the same names and settings map one-to-one to Amazon SQS).
Consumers delete a message only after handling it successfully; on an exception it reappears after
the visibility timeout. So delivery is **at least once**, and every handler is idempotent: the
alert upsert, the correlator's "already attached" check, the start-once stamp, and the agent's
checkpoints. Grouping by incident means one incident's tasks are handled in order.

The **dispatcher** is deliberately thin: it takes a task and `POST`s it to the agent's
`/invocations` (timeout 900 s). A failure leaves the message on the queue, so the task is retried,
and the agent resumes from its last checkpoint rather than starting over. The W3C `traceparent`
travels in a message attribute across both queues and the HTTP hop.

---

## 7. The agent: how an investigation runs

### 7.1 From task to graph

The agent is a FastAPI app on the AgentCore Runtime contract. On a task it:

1. opens (or reopens) the **investigation** row for the pair (incident, thread) and snapshots the
   incident: title, severity, services, alerts;
2. asks LangGraph for the saved state of the incident's thread (`thread_id` is stored on the
   incident). If the graph stopped mid-way, this is a resume; if a report already exists, it is
   done and returns;
3. invokes the graph, bounded by a 600 s wall clock:
   - **start**: from the beginning, or continuing from the checkpoint after a crash;
   - **resume** (approve / reject) and **follow-up** (ask): `Command(resume=decision)` delivered to
     the paused node.

The graph's state is **checkpointed in Postgres after every step** (`AsyncPostgresSaver`, its own
tables). A crash, a redeploy or a timeout loses at most the step in flight; the redelivered task
continues from the last checkpoint and does not repeat finished steps.

### 7.2 The graph

```mermaid
flowchart TD
  START(["task"]) --> LC["load_context<br/>runbooks, similar past incidents,<br/>service dependencies"]
  LC --> TR["triage<br/>LLM: plan which domains to investigate"]
  TR --> FAN{{"fan out: one branch per domain"}}
  FAN --> IM["metrics"] & IL["logs"] & IT["traces"] & IK["kubernetes"] & IC["changes"]
  IM & IL & IT & IK & IC --> SY["synthesize<br/>LLM: number the verified evidence E1..En,<br/>rank hypotheses citing it"]
  SY --> CR{"critic<br/>LLM: is the top hypothesis supported?"}
  CR -- "gaps (first review only)" --> GAP{{"targeted follow-up:<br/>one branch per gap"}}
  GAP --> SY
  CR -- accepted --> RE["recommend<br/>LLM: pick one action, then<br/>preview it as a dry run"]
  RE -- "nothing to do,<br/>invalid, or already set" --> FIN
  RE -- proposed --> AW[["await_decision<br/>PAUSE for the operator"]]
  AW -- reject --> FIN
  AW -- ask --> ASK{{"every domain answers<br/>the operator's question"}}
  ASK --> SY
  AW -- approve --> EX["execute<br/>the action for real,<br/>with the approval token"]
  EX -- failed --> FIN
  EX --> VE{"verify<br/>poll up to 3 min: no alerts firing<br/>and error ratio at most 2%"}
  VE -- recovered --> PM["postmortem<br/>LLM: summary, root cause,<br/>what fixed it, prevention"]
  VE -- "not recovered,<br/>attempts and budget left" --> RT{{"re-investigate:<br/>every domain, told the fix failed"}}
  RT --> SY
  VE -- "not recovered,<br/>no attempts or budget left" --> FIN
  PM --> FIN["finalize<br/>report: root cause, confidence,<br/>action outcome, postmortem, spend"]
  FIN --> END(["done"])
```

Before every step that would spend model calls (triage, each investigator, synthesize, critic,
recommend, execute) the graph asks: **does this incident still need investigating?** If the incident
was closed or merged, or all its alerts cleared (a flapping alert), the run stops there with a
clearly marked partial report, so a brief blip costs about one step.

| Node | What it does | Model output (submit tool) |
|---|---|---|
| load_context | calls `search_runbooks`, `search_similar_incidents` and `get_service_dependencies` itself; no model call | — |
| triage | reads the incident and the context; picks the domains and the services to focus on. The `changes` domain is always added; if triage fails, all domains run | `TriagePlan` (`submit_plan`) |
| investigate ×N | one per domain, in parallel; the model calls up to 6 of its domain's tools and returns evidence, each item quoting a tool result | `Findings` (`submit_findings`) |
| synthesize | numbers all verified evidence E1..En; the model ranks hypotheses, each naming a root-cause service, a category and the evidence it rests on | `Synthesis` (`submit_synthesis`) |
| critic | reviews the top hypothesis against its evidence; the first time it may send up to 3 targeted questions back to investigators. After that follow-up round it runs a **final review** that can only accept or raise concerns; concerns do not block the proposal but are shown to the operator with it. Each verdict records what happened (`accepted`, `gaps`, `concerns`, `skipped`, `disabled`), so a review that did not run is never shown as accepted | `CriticVerdict`, then `FinalVerdict` (`submit_verdict`) |
| recommend | the model picks one remediation from the write tools; the graph previews it as a dry run through the gateway | `ActionChoice` (`submit_action`) |
| await_decision | sets `awaiting_approval` and pauses (LangGraph `interrupt`) | — |
| execute | runs the approved action with `dry_run: false` and the approval token | — |
| verify | polls recovery; decides retry or give up | — |
| postmortem | writes the postmortem; stores it as a document for future searches | `Postmortem` (`submit_postmortem`) |
| finalize | builds the report and the `investigation_finished` event | — |

The five investigation domains and their tools:

| Domain | Tools |
|---|---|
| metrics | `get_red_metrics`, `detect_change_point`, `get_service_dependencies`, `query_promql` |
| logs | `top_error_signatures`, `search_logs` |
| traces | `find_error_traces`, `get_trace_summary`, `get_service_dependencies` |
| kubernetes | `get_workload_status`, `get_events`, `get_resource_usage`, `get_rollout_history` |
| changes | `list_recent_changes`, `get_rollout_history` |

Root-cause categories the agent must choose from: `bad_deploy`, `config_or_flag_change`,
`dependency_failure`, `resource_exhaustion`, `crashloop`, `network_degradation`, `traffic_spike`,
`queue_backlog`, `unknown`.

### 7.3 One model step

Every model step runs the same loop (`loop.py`). The model is offered the tools it may use plus one
local **submit tool** whose input schema is the step's output model; the step ends only when the
model submits something that validates.

```mermaid
flowchart TD
  P["prompt + allowed tools + submit tool"] --> L["model call"]
  L --> K{"what did it do?"}
  K -- "tool calls" --> G["run them through the gateway, in parallel<br/>(over the step's cap: refused)"]
  G --> LBL["label each result R1, R2, ...<br/>and show it to the model"]
  LBL --> L
  K -- "submit" --> V{"valid against the schema?"}
  V -- yes --> OUT["step output"]
  V -- "no (up to 3 tries)" --> FIX["send the validation error back"] --> L
  K -- "stopped without submitting<br/>(up to 2 nudges)" --> NUDGE["'call submit now'"] --> L
```

### 7.4 Grounding: why the agent cannot cite what it did not see

Each piece of evidence an investigator submits names a source (`R2`) and quotes an **excerpt**. The
graph accepts it only if the quote, normalised for whitespace, case and escaping, **actually appears
in a tool result from that step** (first the cited one, then any). Quotes under 8 characters are
rejected. Rejected evidence is dropped and counted (the UI shows "N rejected"). Synthesis then
drops citations of evidence ids that do not exist, and drops hypotheses left with no support; if
none remain, the run stops with "no hypothesis was supported by cited evidence".

So a claim in the report traces back to an exact line of a real tool result, which traces back to
an audited call in `tool_calls`. Whether the *conclusion* drawn from verified quotes overreaches is
measured separately, by the evaluation's faithfulness judge.

### 7.5 Budgets and limits

| Limit | Default | When reached |
|---|---|---|
| model calls per investigation | 40 | the current step stops; the run ends as partial |
| tool calls per investigation | 60 | same (recovery checks do not count) |
| cost per investigation | $0.50 | same |
| tool calls per investigator | 6 | further calls in that step are refused |
| critic follow-up rounds | 1 | the next review is a final review: accept or raise concerns, no more rounds |
| wall time per invocation | 600 s | run marked timed out, incident to monitoring |
| verify | 180 s, polled every 20 s, error ratio at most 2% | not recovered |
| fix attempts | 2 | no more retries |
| model rate limit | 18 requests / min (free tier) | requests wait |

The model is `meta/muse-ember-1.1:free` on OpenRouter for every step by default, configurable per
step (`ONCALL_MODELS_JSON`), with lower reasoning effort for triage, investigators and the
postmortem. Without a model key the agent runs as a stub that only records the incident.

### 7.6 Everything the agent writes

The agent never talks to the UI directly; it writes **timeline events** to `incident_events`, which
the UI streams. Events, in run order: `investigation_started`, `context_loaded`, `triage_completed`,
`investigator_finished` / `investigator_failed`, `hypotheses_ranked` (with the evidence it cites),
`critic_verdict`, `action_proposed`, `action_executed` / `action_execution_failed`,
`verify_completed`, `postmortem_written`, `investigation_finished`; plus `status_changed` on every
status transition. Spend counters go to the `investigations` row; postmortems to `documents`.

---

## 8. Tool access: the gateway, tools and actions

The agent holds **no credentials for any backend**. It can only reach the gateway, and the gateway
decides, per call, whether the agent may do what it asks.

### 8.1 What happens to every tool call

```mermaid
flowchart TD
  C["MCP call from the agent<br/>bearer: ServiceAccount token"] --> AU{"authenticate<br/>TokenReview, audience oncall-gateway<br/>(cached 60 s)"}
  AU -- invalid --> DENY1["reject: unauthenticated"]
  AU -- ok --> PR["principal Agent::oncall-agent<br/>roles investigator, executor"]
  PR --> GRP{"tool listed?<br/>read or write group"}
  GRP -- no --> DENY2["deny + audit"]
  GRP -- write --> DRY["dry_run defaults to true"]
  DRY --> TOK{"dry_run false?"}
  TOK -- yes --> VT{"approval token valid<br/>for this tool and these arguments?"}
  VT -- no --> DENY3["deny + audit"]
  TOK -- no --> CED
  VT -- yes --> CED
  GRP -- read --> CED{"Cedar policy decision"}
  CED -- deny --> DENY4["deny + audit, error to the model"]
  CED -- allow --> AUD["audit row first<br/>(approval jti unique: single use)<br/>no audit row, no call"]
  AUD --> BE["forward to the tools or actions server"]
  BE --> RED["redact secrets and personal data<br/>in the result"]
  RED --> FIN["finish the audit row<br/>latency, result, redaction counts"] --> RES["result to the agent"]
```

**Cedar policies** (`services/gateway/.../policies/oncall.cedar`), deny by default:

| Policy | Allows |
|---|---|
| investigators-read | role `investigator` may call any read tool |
| investigators-preview-writes | role `investigator` may call a write tool **only as a dry run** |
| executors-approved-writes | role `executor` may run a write for real **only with a valid approval** |
| scale-ceiling (forbid) | never scale above 5 replicas, approved or not |

**Redaction** runs on arguments and results before anything reaches the model or the audit log:
private keys, JWTs, bearer tokens, AWS keys, secret assignments (the name is kept, the value
masked), emails, IBANs, card numbers (Luhn-checked).

**Audit.** Every call, allowed or denied, is a `tool_calls` row: who, which tool, the redacted
arguments and result, the decision and why ("permitted by investigators-read"), latency, the
approval's id, and the incident and investigation it belongs to (sent by the agent as
`x-oncall-incident-id` and `x-oncall-investigation-id` headers). The row is written before the call
goes out; if it cannot be written, the call is denied.

### 8.2 The read-only tools (tools server)

| Domain | Tool | Answers |
|---|---|---|
| metrics | `get_red_metrics` | rate, error ratio and p95 now vs the previous hour, plus failing operations |
| | `detect_change_point` | when a signal shifted, and by how much |
| | `query_promql` | an arbitrary PromQL range query (at most 10 series) |
| logs | `top_error_signatures` | warning and error log lines grouped into templates, with counts |
| | `search_logs` | log lines containing some text |
| traces | `find_error_traces` | recent traces with failing spans |
| | `get_trace_summary` | for one trace: per-service errors and where the error started |
| | `get_service_dependencies` | callers and callees with their rates and failure ratios |
| kubernetes | `get_workload_status` | replicas, rollout conditions, pods, restarts |
| | `get_events` | recent warning events |
| | `get_rollout_history` | a deployment's revisions and what changed in each, dated by when they went live |
| | `get_resource_usage` | CPU and memory against limits |
| changes | `list_recent_changes` | deployments, restarts and feature-flag changes, newest first |
| knowledge | `search_runbooks` | runbook sections relevant to the symptoms (semantic search) |
| | `search_similar_incidents` | past incidents whose postmortem matches the symptoms |

The tools server reaches Prometheus, Loki and Tempo over their HTTP APIs and Kubernetes with a
**read-only** ServiceAccount (get and list on pods, events, configmaps, deployments, replicasets in
the target namespace).

**Where "recent changes" come from.** Deployment changes come from each deployment's ReplicaSet
history. Feature-flag changes are **change records**: small labelled ConfigMaps
(`oncall-agent/change-record=true`) written by whoever changes a flag, the chaos tool (actor
`feature-flag-console`) or the actions server (actor `oncall-agent (approved by <name>)`). This is
how the agent can see "flag paymentFailure changed off → 50% two minutes before the alert".

### 8.3 The write tools (actions server)

| Tool | Does |
|---|---|
| `rollback_deployment` | restore an earlier revision's pod template (the plan shows the diff) |
| `restart_deployment` | rolling restart |
| `scale_deployment` | set replicas, 1 to 5 |
| `set_feature_flag` | set a flag's default variant: written live through flagd-ui so flagd notifies its clients, then persisted in the ConfigMap |

Every write computes a **plan** from live state first; a dry run returns only the plan (that is the
preview the operator sees). A real write verifies the approval token **again** (so the actions
server is safe even if reached directly) and fails closed if no approval key is configured. Its
ServiceAccount is the only identity that may change the target namespace.

---

## 9. Human in the loop: approve, reject, ask

When `recommend` produces a valid proposal, the run **pauses** (LangGraph `interrupt`): the
checkpoint is saved, the invocation returns, and nothing stays running while the operator decides,
whether that takes seconds or hours.

```mermaid
sequenceDiagram
  participant Op as operator (UI)
  participant API as control-api
  participant Q as agent-tasks.fifo
  participant Ag as agent
  participant GW as gateway
  participant Act as actions

  Op->>API: POST /api/incidents/{id}/decision {approve, name}
  API->>API: incident awaiting_approval? latest action_proposed?
  API->>API: event decision_recorded
  API->>API: mint approval token (signed, 10 min, single use)<br/>bound to tool + sha256 of arguments + incident + proposal
  API->>Q: task resume {approve, token, approved_by}
  Q->>Ag: (via dispatcher) POST /invocations
  Ag->>Ag: resume the paused node with the decision
  Ag->>GW: set_feature_flag(flag, variant, dry_run false, token)
  GW->>GW: verify token, Cedar: executor + approval, audit (jti used up)
  GW->>Act: forward
  Act->>Act: verify token again, write the flag
  Act-->>Ag: applied
  Ag->>Ag: verify, then postmortem or retry
```

| Decision | Effect on the agent |
|---|---|
| **approve** | executes the exact previewed action with the token, then verifies recovery |
| **reject** | ends the run; the proposal is marked rejected with the reason |
| **ask** | every planned domain investigates the operator's question (a new round), then synthesis, review and a new proposal; the run pauses again |

**The approval token** (`packages/common/.../approvals.py`) is a JWT signed with the
`oncall-approval-key` secret. It names the approver, the tool, a hash of the exact arguments, the
incident and the proposal (the `action_proposed` event id), expires in 10 minutes, and has a unique
id that the gateway's audit log accepts once. The agent only carries it; it cannot mint or alter
one. A token for `paymentFailure=off` cannot be used for `cartFailure=off`, or twice.

**Verify** polls every 20 s for up to 3 minutes: no alert of the incident still firing, and the error
ratio of the root-cause service and the incident's services at most 2% over the last 2 minutes. The
callers are checked too because an unreachable dependency serves no traffic and so has no error
ratio, while its callers keep failing. If recovery fails and attempts (2) and budget allow, every
domain re-investigates, told that the fix did not work, and a new proposal comes back for approval.

---

## 10. Memory: runbooks and past incidents

Runbooks (shipped with the product) and postmortems (written by the agent) are rows in `documents`.
They are searched **by meaning**, with a local embedding model, so "orders fail, DNS lookup for the
payment address fails" finds the payment runbook and the postmortem of an earlier
`paymentUnreachable` incident even though the words differ.

```mermaid
flowchart LR
  subgraph WRITE["written as plain documents"]
    RB["runbooks<br/>(oncall-db seed)"]
    PMW["postmortem node<br/>(agent)"]
  end
  RB & PMW --> DOC[("documents")]
  Q["search_runbooks / search_similar_incidents<br/>(query = incident title + alert summaries)"] --> SYNC["index on read:<br/>re-chunk and re-embed documents that are<br/>new, changed, or from another model"]
  DOC --> SYNC --> CH[("chunks<br/>vector(384), HNSW cosine index")]
  Q --> EMB["embed the query<br/>bge-small-en-v1.5, ONNX on CPU, offline"]
  EMB --> NN["nearest chunks"]
  CH --> NN
  NN --> RANK["rank documents by their best chunk,<br/>then keyword-only matches"]
  RANK --> OUT["best matching section + similarity<br/>(+ for incidents: the postmortem excerpt)"]
```

- **Who embeds:** only the tools service. Writers store plain documents and never load a model;
  before each search the tools service embeds whatever changed (by content hash and model name).
- **Ranking:** by semantic similarity; documents found only by keywords follow. Mixing keyword
  ranking in more strongly was measured and was worse on this corpus (see
  [evals.md](evals.md) and `tests/integration/test_retrieval_quality.py`).
- **Where it is used:** `load_context` runs both searches before triage, with the incident's title
  and alert summaries as the query, so the agent starts from "here is what fixed something like this
  last time". Past incidents on **other** services can match, which is what makes a checkout alert
  find the earlier payment postmortem.

---

## 11. The live UI

The UI is a Next.js static export served by control-api at `/`: an incident list and an incident page
(summary card, approval controls while paused, the investigation as structured cards, alerts).

```mermaid
flowchart LR
  W["any write to incidents<br/>or incident_events"] --> TRG["Postgres triggers<br/>pg_notify('oncall_events', {kind, incident_id})"]
  TRG --> LIS["control-api: one LISTEN connection<br/>fan-out to each browser's queue"]
  LIS --> SSE["Server-Sent Events<br/>/api/stream, /api/incidents/{id}/stream"]
  SSE --> BR["browser re-reads the new events<br/>from Postgres and renders them"]
```

The notification only says "incident X changed"; the browser's stream then reads the new rows from
Postgres, so nothing is lost if a notification is. A reconnecting browser sends the last event id it
saw and gets the rest replayed. If the LISTEN connection drops, control-api reconnects and tells
every client to resync.

---

## 12. How everything is linked: identifiers

Many components touch one incident; these identifiers are how their records join up.

```mermaid
flowchart TD
  FP["alert fingerprint + starts_at"] -- "upsert key of" --> AL["alerts row"]
  AL -- "incident_id" --> INC["incident<br/>id, thread_id"]
  INC -- "thread_id = LangGraph thread" --> CK["agent checkpoints"]
  INC -- "(incident_id, thread_id)" --> INV["investigation<br/>id, spend"]
  INC -- "incident_id" --> EV["incident_events<br/>(the timeline)"]
  INV -- "x-oncall-investigation-id header" --> TC["tool_calls audit rows"]
  INC -- "x-oncall-incident-id header" --> TC
  EV -- "action_proposed event id = proposal_id" --> TOKEN["approval token<br/>jti, incident_id, proposal_id,<br/>tool, args hash"]
  TOKEN -- "jti, unique" --> TC
  INC -- "slug incident-{id}" --> DOCPM["postmortem document"] --> CHK["chunks"]
  TP["traceparent"] -.->|"queues and HTTP hops"| INC
```

| Identifier | Created by | Used to |
|---|---|---|
| fingerprint + starts_at | Alertmanager / ingest | recognise a repeated alert |
| `incident.id` | correlator | key of everything about the incident; FIFO group of its agent tasks |
| `incident.thread_id` | correlator | the agent's LangGraph thread: resume and crash recovery |
| `investigation.id` | agent | spend counters; the audit rows of the run |
| `incident_events.id` | Postgres | SSE resume point; the `action_proposed` id doubles as the proposal id |
| approval `jti` | control-api | single use, enforced by a unique index on the audit log |
| `{incident_id}:start` | correlator | queue deduplication: start each incident once |
| `incident-{id}` (document slug) | agent | the incident's postmortem, found again by later searches |
| `traceparent` | first producer | one trace across queues and services (when tracing is enabled) |

---

## 13. Data model

All state is in one Postgres database (with pgvector). The schema is owned by the Alembic
migrations in `packages/common/.../migrations` (0001 to 0004); LangGraph creates its own
checkpoint tables when the agent starts.

```mermaid
erDiagram
  incidents ||--o{ alerts : groups
  incidents ||--o{ incident_events : "timeline of"
  incidents ||--o{ investigations : "investigated by"
  investigations ||--o{ tool_calls : "audited calls"
  documents ||--o{ chunks : "split into"
  incidents {
    uuid id PK
    text status
    text severity
    text_array services
    uuid thread_id
    timestamptz start_enqueued_at
    timestamptz last_alert_at
  }
  alerts {
    uuid id PK
    text fingerprint
    timestamptz starts_at
    text service
    text status
    text published_status
    uuid incident_id FK
  }
  incident_events {
    bigint id PK
    uuid incident_id FK
    text type
    jsonb payload
  }
  investigations {
    uuid id PK
    uuid incident_id FK
    uuid thread_id
    text status
    int llm_calls
    int tool_calls
    numeric cost_usd
  }
  tool_calls {
    bigint id PK
    text principal
    text tool
    jsonb arguments
    text decision
    jsonb result
    text approval_jti
    uuid incident_id
    uuid investigation_id
  }
  documents {
    uuid id PK
    text kind
    text slug
    text body
    tsvector search
  }
  chunks {
    uuid id PK
    uuid document_id FK
    vector embedding
    text embedding_model
  }
```

Plus `service_catalog` (the dependency graph the correlator uses) and LangGraph's `checkpoints`,
`checkpoint_writes` and `checkpoint_blobs`. Evidence, hypotheses, proposals and decisions are not
separate tables: they are the JSON payloads of the timeline events and the agent's checkpointed state.

---

## 14. Security model

| Concern | How it is handled |
|---|---|
| Agent credentials | none for any backend; only a ServiceAccount token valid for the gateway (projected, 1 h, audience `oncall-gateway`) |
| Reaching backends directly | NetworkPolicies: the tools and actions servers accept connections only from the gateway |
| Reads vs writes | separate servers with separate ServiceAccounts: tools has read-only RBAC, actions is the only identity that may change the target namespace |
| A write without a human | Cedar allows real writes only with a valid approval; writes default to dry run; the approval is checked by the gateway and again by the actions server |
| Reusing or retargeting an approval | the token is bound to the tool and a hash of the exact arguments, expires in 10 minutes, and is single use |
| Runaway actions | scale is capped at 5 replicas by policy; budgets cap model and tool calls |
| Secrets reaching the model | redaction of arguments and results at the gateway |
| Accountability | every call, allowed or denied, in `tool_calls` with its reason; every change to a flag leaves a change record naming who approved it |
| The model inventing evidence | grounding: evidence must quote a real tool result of the same step |

---

## 15. What happens when things fail

| Failure | Behaviour |
|---|---|
| Alertmanager re-sends an alert | upsert by fingerprint; nothing republished unless the status changed |
| ingest cannot publish | returns 503; Alertmanager retries |
| correlator crashes mid-message | the transaction rolls back; the message is redelivered after 30 s |
| the same incident's start task is sent twice | deduplicated by `{incident}:start` and the `start_enqueued_at` stamp |
| agent pod dies mid-investigation | the task is redelivered (after the 900 s visibility timeout) and the run resumes from its last checkpoint |
| a task keeps failing | after 3 deliveries it goes to the dead-letter queue (and the incident stays in its status: a known gap) |
| the model refuses or returns invalid output | the step retries; if it still fails, triage falls back to all domains, an investigator is skipped, the review is marked skipped (not accepted), or the run ends as partial |
| budget, rate limit or daily quota exhausted | the run ends with a partial report saying which |
| alerts clear while investigating | the run stops at the next step boundary (flapping alerts cost about one step) |
| the incident is merged mid-run | same: the run stops |
| the incident closes or its alerts clear while awaiting approval | `execute` checks first and skips the action |
| the proposed fix would change nothing (flag already set) | it is not offered for approval |
| the fix does not work | re-investigation, up to 2 attempts, then the run ends "not resolved" |
| the gateway cannot write the audit row | the call is denied |
| the LISTEN connection drops | control-api reconnects; clients resync |

---

## 16. Not built, or built differently from the plan

- **No A2A** and no second agent framework (see [section 2](#2-how-the-parts-talk-protocols-and-why-no-a2a)).
- **Change history** comes from labelled ConfigMaps and ReplicaSet history, not from the `changes`
  table, which exists but is never written.
- **Several planned tables were never created** (`evidence`, `hypotheses`, `action_proposals`,
  `action_executions`, `postmortems`, `feedback`, `eval_runs`, `eval_results`): that data lives in
  timeline event payloads, the agent's checkpoints and `documents`. `incidents.scenario_id` is never
  written.
- **Tracing of the product** is in the code (OpenTelemetry, trace context across queues and HTTP,
  trace ids in logs) but is not enabled in any deployment.
- **Approvals are UI-only**; Slack is planned as a second client of the same decision endpoint.
- **No login for the UI**: the operator's name is typed in, which suits a single-operator local
  deployment only.
- **Evaluation** is live mode only; replay mode and a CI gate are not built. See [evals.md](evals.md).
- Known operational gaps are listed in the [README](../README.md#future-enhancements).
