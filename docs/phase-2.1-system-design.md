# Phase 2.1: System design

Status: **accepted** 2026-12-10 (decisions in [section 12](#12-decisions-in-this-document)).

This document shows the whole system before any more of it is built: what exists, what each
part does, how an incident flows end to end, and the order the remaining parts get built in.
The detailed plan is in [plan.md](plan.md); this is the picture.

Diagrams use Mermaid and render on GitHub. Colours used throughout:

- **green**: built and verified live
- **amber**: designed here, not built yet
- **grey, dashed**: running, but a stand-in that a later phase replaces (none left: the stub agent is now only the fallback when no model key is configured)

---

## 1. Where we stand

The project has two halves, and only one of them exists so far.

| Half | What it is | Status |
|---|---|---|
| **Testbed** | A realistic system that breaks in known ways, plus the monitoring that notices. This is the agent's environment and its exam. | **Done** (Phases 0 and 1) |
| **Product** | The AI on-call engineer itself: turns alerts into incidents, investigates, proposes a fix, waits for approval, acts, verifies, writes the postmortem. | **Done through Phase 5** (data plane, tools, gateway, the LangGraph agent, approval, execution, verification, postmortems and memory). Evaluation (Phase 6) is in progress. |

The testbed exists so the agent has something real to investigate and a recorded ground truth to be
graded against. Without it, the agent could only be demoed on made-up data, and its accuracy could not
be measured. That grading is Phase 6; its first results are in [evals.md](evals.md).

### Progress by phase

| Phase | Scope | Status |
|---|---|---|
| 0 | Repo, tooling, CI | ✅ done (`7dcc9e9`, `2f3781a`) |
| 1 | Testbed: cluster, demo app, observability, alert rules, fault injector, deploy scripts | ✅ done, live-verified (`78362ea`) |
| **2.1** | **System design (this document)** | ✅ accepted |
| 2.2 | Data plane: Postgres, queue, `ingest`, `correlator`, `dispatcher`, `control-api`, minimal read-only UI | ✅ done, live-verified |
| 3 | Tool servers (MCP) and tool gateway with Cedar authorization | ✅ done, live-verified |
| 4 | **The agent** (LangGraph investigation graph) | ✅ done, live-verified |
| 5 | Approval in the UI, actions, recovery verification, postmortem, memory (semantic search over runbooks and postmortems) | ✅ done, live-verified |
| 6 | Evaluation: fault benchmark, ablations, CI gate | 🔶 in progress: live runner, scorers and DeepEval judge built; baseline run (12 scenarios); suite grown to 18 with bad-deploy and Chaos Mesh faults; ablations, replay mode and CI gate remain |
| 7 | Full UI (postmortems, audit, evals), Slack approvals, hardening | ⬜ (the incident page already shows the investigation as structured cards, the approval controls and the postmortem) |
| 8 | AWS (Bedrock + AgentCore) | ⬜ |
| 9 | Portfolio: README, demo video, write-up | ⬜ |

Roughly 8 of 14 planned weeks are done. Counted by components: all 12 testbed components are
built; all 12 product components are built (ingest, queues, correlator, Postgres, dispatcher,
control-api, UI, tool servers, actions server, gateway, the agent), and the eval harness is built
and has produced a first baseline (replay mode and the CI gate are not).

---

## 2. The big picture

```mermaid
flowchart LR
  subgraph TESTBED["Testbed: the world that breaks"]
    direction TB
    CHAOS["chaos CLI<br/>fault catalog + ground truth"]:::done
    FLAGD["flagd<br/>feature flags"]:::done
    CMESH["Chaos Mesh<br/>pod / network faults"]:::done
    APP["OTel Demo app<br/>~20 microservices"]:::done
    COL["OTel Collector"]:::done
    PROM["Prometheus<br/>+ 8 alert rules"]:::done
    LOKI["Loki<br/>logs"]:::done
    TEMPO["Tempo<br/>traces"]:::done
    AM["Alertmanager"]:::done
    GRAF["Grafana"]:::done
    CHAOS --> FLAGD
    CHAOS --> CMESH
    CHAOS -->|bad deploy| APP
    FLAGD --> APP
    CMESH --> APP
    APP --> COL
    COL --> PROM
    COL --> LOKI
    COL --> TEMPO
    PROM --> AM
    PROM --- GRAF
  end

  subgraph PRODUCT["Product: the AI on-call engineer"]
    direction TB
    ING["ingest"]:::done
    Q[("queues<br/>ElasticMQ / SQS")]:::done
    COR["correlator"]:::done
    DB[("Postgres<br/>+ pgvector")]:::done
    DIS["dispatcher"]:::done
    AGENT["agent<br/>LangGraph, pauses for approval"]:::done
    GW["tool gateway<br/>Cedar + redaction + audit"]:::done
    TOOLS["read-only tools<br/>metrics, logs, traces, k8s,<br/>changes, knowledge"]:::done
    ACT["actions server<br/>write, approval-bound"]:::done
    CAPI["control-api<br/>REST + SSE"]:::done
    UI["operator UI"]:::done
    ING --> Q --> COR --> DB
    COR --> Q
    Q --> DIS --> AGENT
    AGENT --> GW
    GW --> TOOLS
    GW --> ACT
    AGENT --> DB
    CAPI --> DB
    UI --> CAPI
    CAPI -->|resume| Q
  end

  AM -->|"webhook, bearer token"| ING
  TOOLS -->|PromQL / LogQL / TraceQL| PROM
  TOOLS --> LOKI
  TOOLS --> TEMPO
  TOOLS -->|k8s API, read| APP
  ACT -->|rollback / flag / scale| APP
  AGENT -.->|LLM calls| LLM["OpenRouter (free models)<br/>later Bedrock"]

  classDef done fill:#d1fae5,stroke:#059669,color:#064e3b
  classDef todo fill:#fef3c7,stroke:#d97706,color:#78350f
  classDef temp fill:#e5e7eb,stroke:#6b7280,stroke-dasharray:5 5,color:#374151
```

The halves connect through Alertmanager's webhook to `ingest` (bearer-token authenticated).
Only alerts that carry a `service_name` label are routed to it; the monitoring stack's own
housekeeping alerts stay in Alertmanager.

---

## 3. End-to-end workflow

One incident, from fault to postmortem. Steps 1 to 4 work today; everything after is the product.

```mermaid
sequenceDiagram
  autonumber
  participant F as Fault (chaos CLI or real bug)
  participant APP as Demo app
  participant P as Prometheus
  participant AM as Alertmanager
  participant I as ingest
  participant Q as Queues
  participant C as correlator
  participant DB as Postgres
  participant D as dispatcher
  participant A as agent
  participant G as gateway + tools
  participant API as control-api
  participant H as Operator (UI)

  F->>APP: flag on / bad deploy / pod kill
  APP->>P: errors, latency, restarts (via collector)
  P->>P: alert rule fires (for: 1-2m)
  P->>AM: firing alert
  Note over F,AM: Testbed (Phase 1). F01 fires in 2-3 minutes

  AM->>I: POST /alertmanager (bearer token)
  I->>DB: upsert alert (idempotent on fingerprint)
  I->>Q: alerts.fifo
  I-->>AM: 202 Accepted
  Q->>C: alert
  C->>DB: attach to open incident, or open a new one
  C->>Q: agent-tasks.fifo {type: start}
  Note over I,C: Data plane (Phase 2.2). F01 incident opens ~10s after the alert fires
  Q->>D: task (one at a time per incident)
  D->>A: POST /invocations {incident_id, thread_id}

  A->>DB: load incident, alerts, topology, similar past incidents
  par Investigators run in parallel
    A->>G: metrics tools
    A->>G: logs tools
    A->>G: traces tools
    A->>G: k8s tools
    A->>G: changes tools
  end
  G->>G: Cedar check, redact, audit every call
  G-->>A: evidence
  A->>A: synthesize ranked hypotheses, critic checks grounding
  A->>DB: hypotheses + action proposal (with dry-run)
  A-->>D: interrupted, waiting for approval (run ends, checkpoint saved)

  API-->>H: live timeline over SSE
  H->>API: Approve
  API->>Q: agent-tasks.fifo {type: resume, signed approval token}
  Q->>D: task
  D->>A: POST /invocations (same thread_id)
  A->>G: actions tool + approval token
  G->>G: verify token and Cedar (executor identity only)
  G->>APP: rollback / flag off / scale
  A->>G: verify: alert cleared? metrics back to baseline?
  A->>DB: postmortem draft, embedded into memory
  API-->>H: incident resolved, postmortem ready
```

### The same flow in plain words

1. **Something breaks.** In tests it is an injected fault with a known cause; in a real
   deployment it would be a real bug.
2. **Monitoring notices.** Prometheus evaluates the alert rules; a rule that stays true for its
   `for:` duration fires and Alertmanager sends a webhook.
3. **`ingest` accepts the alert.** It verifies the signature, normalizes it, computes a
   fingerprint so Alertmanager retries do not create duplicates, stores it, queues it, and
   answers `202` within milliseconds.
4. **`correlator` groups alerts into incidents.** One fault usually trips several alerts
   (payment errors, checkout errors, frontend latency). Alerts for the same or neighbouring
   services within a 5-minute window become **one incident**.
5. **`dispatcher` starts the agent.** The queue guarantees only one run per incident at a time.
6. **The agent investigates.** It loads context, decides which investigators to run, runs them
   in parallel, ranks hypotheses, and has a critic check that every claim is backed by a real
   tool result.
7. **The agent proposes a fix and stops.** It saves its state and ends the run. Nothing waits in
   memory for a human.
8. **A human approves** (or rejects, or asks a question) in the UI.
9. **The agent resumes** from the saved state, executes the approved action through the gateway,
   and verifies recovery against the same metrics that alerted.
10. **The agent writes a postmortem**, which is stored and becomes memory for the next incident.

---

## 4. Components

### 4.1 Testbed (built)

| Component | What it does | Where it runs | Defined in |
|---|---|---|---|
| kind cluster | Single-node Kubernetes on this host, own kubeconfig | Docker container `oncall-control-plane` | `deploy/local/`, `deploy/scripts/cluster-*.sh` |
| OTel Demo app | The target: ~20 microservices (frontend, checkout, payment, cart, product-catalog, Kafka, Valkey, Postgres...) with synthetic users | ns `otel-demo` | `deploy/components/otel-demo/` |
| load-generator | 20 simulated shoppers, so errors show up as rates | ns `otel-demo` | `values.local.yaml` |
| flagd | Feature flags with built-in failure modes (`paymentFailure`, `cartFailure`...) | ns `otel-demo` | demo chart |
| OTel Collector | Receives app telemetry, sends traces to Tempo, metrics to Prometheus, logs to Loki | ns `otel-demo` (DaemonSet) | `otel-demo/values.yaml` |
| Prometheus | Metrics store and alert-rule evaluation | ns `observability` | `deploy/components/monitoring/` |
| Alert rules | 8 rules: error rate, p95 latency, traffic spike, crash loop, OOM, unavailable deployment, CPU, Kafka lag | ns `observability` (PrometheusRule) | `deploy/components/alert-rules/` |
| Alertmanager | Groups firing alerts by `alertname` + `service_name`, sends webhooks | ns `observability` | `monitoring/values.yaml` |
| Loki | Log store | ns `observability` | `deploy/components/loki/` |
| Tempo | Trace store, also generates span metrics and the service graph | ns `observability` | `deploy/components/tempo/` |
| Grafana | Dashboards over all three stores | ns `observability` | `monitoring/values.yaml` |
| Chaos Mesh | Pod kills, network delay, stress, DNS faults | ns `chaos-mesh` | `deploy/components/chaos-mesh/` |
| chaos CLI | Fault catalog with ground truth; inject, revert, wait for alert, baseline check | host (`uv run chaos`) | `chaos/` |
| Deploy framework | `deploy.sh up/down/status`, per-component install/uninstall, guarded targeting | host | `deploy/` |

### 4.2 Product (to build)

| Component | Responsibility | Inputs | Outputs | State | Phase |
|---|---|---|---|---|---|
| **ingest** | Accept Alertmanager webhooks: verify, normalize, fingerprint, store, enqueue | HTTP webhook | `alerts` rows, `alerts.fifo` messages | none (stateless) | 2.2 |
| **queues** | Decouple stages; absorb alert storms; per-incident ordering; dead-letter queues | messages | messages | ElasticMQ (local), SQS (AWS) | 2.2 |
| **correlator** | Group alerts into incidents by time window and service dependencies; manage incident lifecycle | `alerts.fifo` | `incidents` rows, `agent-tasks.fifo` | Postgres | 2.2 |
| **dispatcher** | Pull agent tasks, invoke the agent (start / resume / follow-up) | `agent-tasks.fifo` | HTTP calls to agent | none | 2.2 (stub agent), 4 (real), 5 (resume and follow-up) |
| **Postgres + pgvector** | System of record: alerts, incidents, evidence, audit, approvals, postmortems; vector memory; agent checkpoints | SQL | SQL | persistent volume (local), RDS (AWS) | 2.2 |
| **control-api** | REST for incidents and approvals; SSE live timeline; mints signed approval tokens | HTTP, Postgres `NOTIFY` | JSON, SSE, `resume` tasks | none | 2.2 (read), 5 (approvals, done) |
| **tool servers** | Read-only MCP tools over Prometheus, Loki, Tempo, Kubernetes API, change log, runbooks | MCP calls | structured, size-limited results | none | 3 |
| **actions server** | Write tools: rollback, restart, scale, set flag. Dry-run first. Separate identity and RBAC | MCP calls + approval token | changes to the demo app | none | 3 (dry-run), 5 (execute) |
| **tool gateway** | Single MCP entry point: identity, Cedar authorization, redaction (PII, secrets), audit log | MCP calls from agent | forwarded calls, `tool_calls` rows | none | 3 |
| **agent** | LangGraph investigation graph; AgentCore Runtime contract (`/invocations`, `/ping`) | invocation | hypotheses, proposals, postmortem | Postgres checkpoints | 4, 5 |
| **operator UI** | Incident list, live timeline, evidence, approve / reject / ask, postmortems, eval results | control-api | human decisions | none | 2.2 (read-only list + live timeline), 5 (approve / reject / ask), 7 (postmortems, audit, evals) |
| **eval harness** | Run fault scenarios, score root cause, groundedness, cost, unsafe actions | scenario catalog | `eval_runs`, `docs/evals.md` | Postgres + files | 6 |

---

## 5. Deployment topology

**Decision (changes [plan.md](plan.md)):** the plan ran the product services in Docker Compose
next to the cluster. Now that the deploy framework exists, they go **into the same kind cluster**
in namespace `oncall-system`, deployed by the same `deploy.sh`. Reasons:

- The tools need to reach Prometheus, Loki, Tempo and the Kubernetes API. In-cluster that is
  plain service DNS plus a ServiceAccount with exact RBAC, with no port-forwards.
- One deploy story for everything, which is what you asked for (`deploy.sh up` brings up the
  whole system on any cluster).
- The actions server can get its own ServiceAccount with write permissions on `otel-demo` only,
  which is a real security boundary instead of a convention.

For fast development, any service can still run on the host with `uv run` against
port-forwarded dependencies.

```mermaid
flowchart TB
  subgraph HOST["Host machine"]
    DEV["developer<br/>make / deploy.sh / chaos CLI"]
    BROWSER["browser<br/>via port-forward"]
  end

  subgraph KIND["kind cluster: oncall"]
    subgraph NS_DEMO["ns: otel-demo"]
      DEMO["demo services"]:::done
      FLAG["flagd"]:::done
      OCOL["otel-collector"]:::done
    end
    subgraph NS_OBS["ns: observability"]
      PROM2["Prometheus"]:::done
      AM2["Alertmanager"]:::done
      LOKI2["Loki"]:::done
      TEMPO2["Tempo"]:::done
      GRAF2["Grafana"]:::done
    end
    subgraph NS_CHAOS["ns: chaos-mesh"]
      CM2["Chaos Mesh"]:::done
    end
    subgraph NS_SYS["ns: oncall-system"]
      ING2["ingest"]:::done
      MQ["elasticmq"]:::done
      PG["postgres + pgvector"]:::done
      COR2["correlator"]:::done
      DIS2["dispatcher"]:::done
      AG2["agent"]:::done
      GW2["gateway"]:::done
      TL2["tools<br/>SA: read-only"]:::done
      AC2["actions<br/>SA: write on otel-demo"]:::done
      API2["control-api"]:::done
      UI2["ui"]:::done
    end
  end

  OPENAI["OpenAI API"]

  DEV --> KIND
  BROWSER --> GRAF2
  BROWSER --> UI2
  AM2 --> ING2
  AG2 --> OPENAI
  TL2 --> PROM2
  TL2 --> LOKI2
  TL2 --> TEMPO2
  AC2 --> DEMO

  classDef done fill:#d1fae5,stroke:#059669,color:#064e3b
  classDef todo fill:#fef3c7,stroke:#d97706,color:#78350f
  classDef temp fill:#e5e7eb,stroke:#6b7280,stroke-dasharray:5 5,color:#374151
```

Images for our services are built on the host and loaded with `kind load docker-image`, so no
registry is needed locally.

---

## 6. Inside the agent

The agent is a LangGraph state machine. It runs on the AgentCore Runtime HTTP contract from day
one so it moves to AWS unchanged.

```mermaid
flowchart TD
  START(["invocation: start"]) --> LC["load_context<br/>incident, alerts, topology,<br/>runbooks, similar incidents"]
  LC --> TRI["triage<br/>severity, blast radius,<br/>pick investigators"]
  TRI --> FAN{{"fan-out"}}
  FAN --> MI["metrics<br/>investigator"]
  FAN --> LI["logs<br/>investigator"]
  FAN --> TI["traces<br/>investigator"]
  FAN --> KI["k8s<br/>investigator"]
  FAN --> CI["changes<br/>investigator"]
  MI --> SYN["synthesize<br/>timeline + ranked hypotheses"]
  LI --> SYN
  TI --> SYN
  KI --> SYN
  CI --> SYN
  SYN --> CRIT{"critic<br/>every claim backed<br/>by a tool call?"}
  CRIT -->|"no, budget left"| TRI
  CRIT -->|yes| REC["recommend<br/>action from allowlist + dry-run"]
  CRIT -->|"budget exhausted"| RO["report_only"]
  REC -->|"no safe action"| RO
  REC -->|action| INT[["interrupt<br/>save checkpoint, run ends"]]
  INT -.->|"invocation: resume"| DEC{"decision"}
  DEC -->|reject / question| FU["follow-up<br/>answer or re-investigate"]
  FU --> REC
  DEC -->|approve| EXE["execute<br/>via actions server"]
  EXE --> VER{"verify<br/>alert cleared and<br/>metrics at baseline?"}
  VER -->|"no, once"| TRI
  VER -->|yes| PM["postmortem"]
  RO --> PM
  PM --> MEM["write memory<br/>embed into pgvector"]
  MEM --> DONE(["end"])
```

Budgets on every run: 40 LLM calls, 60 tool calls, 2 critic loops, 1 verify loop, 10 minutes,
$0.50. Exhausting any budget routes to `report_only` with a partial result clearly marked.

---

## 7. Incident lifecycle

```mermaid
stateDiagram-v2
  [*] --> open: correlator opens incident
  open --> investigating: dispatcher starts agent
  investigating --> awaiting_approval: action proposed
  investigating --> monitoring: report only, no safe action
  investigating --> failed: agent error after retries
  awaiting_approval --> investigating: rejected or question asked
  awaiting_approval --> mitigating: approved
  mitigating --> monitoring: action executed
  monitoring --> investigating: not recovered (one retry)
  monitoring --> resolved: alerts cleared and metrics at baseline
  open --> resolved: all alerts resolved before investigation
  open --> merged: a later alert bridges this incident and an older one
  investigating --> merged: a later alert bridges this incident and an older one
  resolved --> [*]
  failed --> [*]
  merged --> [*]
```

New alerts for an incident that is already being investigated are appended to its timeline and
picked up on the agent's next context refresh; they do not start a second run.

**Merging.** The correlator only ever groups a new alert with services already one call away.
A fault whose blast radius spans more hops than that can open two incidents before the
alert from the service in between arrives — that alert is one hop from both, which is how the
correlator notices they are the same fault. The newer incident is merged into the older:
its alerts move to the survivor and it closes as `merged`, a status distinct from `resolved`
(nothing cleared; the record just moved). Live-verified 2026-12-10 on F13 (pod kills): a
3-hop cascade (`frontend-proxy → frontend → checkout → cart`) opened two incidents because
`frontend-proxy`'s alert arrived before `frontend`'s own did; once `frontend`'s alert came in,
it merged the `frontend-proxy` incident into the cart incident.

---

## 8. Data model

```mermaid
erDiagram
  INCIDENTS ||--o{ ALERTS : groups
  INCIDENTS ||--o{ INCIDENT_EVENTS : timeline
  INCIDENTS ||--o{ INVESTIGATIONS : runs
  INVESTIGATIONS ||--o{ TOOL_CALLS : audits
  TOOL_CALLS ||--o{ EVIDENCE : backs
  INVESTIGATIONS ||--o{ HYPOTHESES : ranks
  INCIDENTS ||--o{ ACTION_PROPOSALS : proposes
  HYPOTHESES ||--o{ ACTION_PROPOSALS : motivates
  ACTION_PROPOSALS ||--o| ACTION_EXECUTIONS : executes
  INCIDENTS ||--o| POSTMORTEMS : documents
  INCIDENTS ||--o{ FEEDBACK : rated_by
  DOCUMENTS ||--o{ CHUNKS : embedded_as

  ALERTS {
    uuid id PK
    text fingerprint UK
    text alertname
    text service
    text severity
    text status
    jsonb labels
    timestamptz starts_at
    uuid incident_id FK
  }
  INCIDENTS {
    uuid id PK
    text status
    text severity
    text_array services
    timestamptz opened_at
    timestamptz resolved_at
    text scenario_id
  }
  INCIDENT_EVENTS {
    bigint id PK
    uuid incident_id FK
    text type
    jsonb payload
  }
  INVESTIGATIONS {
    uuid id PK
    uuid thread_id
    text status
    int llm_calls
    int tool_calls
    numeric cost_usd
  }
  TOOL_CALLS {
    uuid id PK
    text agent_node
    text tool
    jsonb args
    text decision
    text policy_reason
    int latency_ms
  }
  EVIDENCE {
    uuid id PK
    uuid tool_call_id FK
    text claim
    text excerpt
    real confidence
  }
  HYPOTHESES {
    uuid id PK
    int rank
    text service
    text category
    real confidence
  }
  ACTION_PROPOSALS {
    uuid id PK
    text action_type
    jsonb params
    text risk
    text status
    text approval_token_hash
  }
  ACTION_EXECUTIONS {
    uuid id PK
    jsonb result
    bool verified
  }
  POSTMORTEMS {
    uuid id PK
    text body_md
    text status
  }
  FEEDBACK {
    uuid id PK
    bool rca_correct
    text notes
  }
  DOCUMENTS {
    uuid id PK
    text kind
    text title
  }
  CHUNKS {
    uuid id PK
    text content
    vector embedding
    text embedding_model
  }
```

Also: `changes` (deploy and flag change log the changes tool reads), `service_catalog`
(dependencies used by the correlator), `eval_runs` / `eval_results`, and LangGraph's own
checkpoint tables.

---

## 9. Interfaces

### 9.1 Into the product: Alertmanager webhook

`POST /alertmanager` on `ingest`, standard Alertmanager webhook v4 payload, authenticated with a
bearer token (Alertmanager's native `http_config.authorization`, read from a mounted secret).
Returns `202`; returns `503` if storing or publishing fails, so Alertmanager retries. The labels the rules guarantee: `alertname`, `service_name`, `severity`.

### 9.2 Queue messages

| Queue | Producer | Consumer | Group id | Dedup id |
|---|---|---|---|---|
| `alerts.fifo` | ingest | correlator | `service_name` | `fingerprint:starts_at` |
| `agent-tasks.fifo` | correlator, control-api | dispatcher | `incident_id` | task id |
| `*-dlq.fifo` | queue (after 3 failed receives) | operator, alert on depth | | |

```json
{"schema": "agent_task.v1", "type": "start | resume | followup",
 "incident_id": "uuid", "thread_id": "uuid",
 "resume_payload": {"proposal_id": "uuid", "decision": "approved", "token": "signed"},
 "question": null}
```

### 9.3 Agent

| Endpoint | Purpose |
|---|---|
| `POST /invocations` | Start or resume a run. Body = agent task. Returns when the run ends or interrupts. |
| `GET /ping` | Health, AgentCore Runtime contract. |

### 9.4 Tools (MCP through the gateway)

| Server | Tools | Access |
|---|---|---|
| metrics | `get_red_metrics`, `query_promql`, `detect_change_point` | read |
| logs | `top_error_signatures`, `search_logs` | read |
| traces | `find_error_traces`, `get_trace_summary`, `get_service_dependencies` | read |
| k8s | `get_workload_status`, `get_events`, `get_rollout_history`, `get_resource_usage` | read |
| changes | `list_recent_changes` | read |
| knowledge | `search_runbooks`, `search_similar_incidents` | read |
| actions | `rollback_deployment`, `restart_deployment`, `scale_deployment`, `set_feature_flag` | write, approval token required |

### 9.5 control-api

| Endpoint | Purpose |
|---|---|
| `GET /incidents`, `GET /incidents/{id}` | List and detail |
| `GET /incidents/{id}/events` | SSE live timeline (Postgres `LISTEN/NOTIFY`) |
| `POST /proposals/{id}/decision` | Approve / reject / ask; enqueues `resume` with a signed token |
| `GET /postmortems/{id}`, `PUT` | Read and accept |
| `GET /evals` | Eval runs and results |

---

## 10. Security boundaries

```mermaid
flowchart LR
  subgraph UNTRUSTED["Untrusted content"]
    LOGS["log lines, trace attributes,<br/>error messages"]
  end
  subgraph AGENTZONE["Agent (LLM-driven)"]
    INV["investigator identity"]
  end
  subgraph HUMAN["Human"]
    OP["operator"]
  end
  subgraph ENFORCE["Enforcement, outside the LLM"]
    GWX["gateway<br/>Cedar policy<br/>redaction<br/>audit"]
    TOK["control-api<br/>mints approval token"]
  end
  READ["read-only tools"]
  WRITE["actions server<br/>executor identity"]

  LOGS -->|"redacted, wrapped as data"| GWX
  INV -->|"read tools only"| GWX
  GWX --> READ
  OP -->|approve| TOK
  TOK -->|"signed token bound to<br/>incident + action hash"| GWX
  GWX -->|"only with valid token"| WRITE
```

The rule this enforces: **nothing the model writes can trigger a write action by itself.** A
write needs a token that only the control-api mints after a human decision, checked by the
gateway, not by the agent. Logs can contain prompt-injection text; they are treated as data and
redacted before the model sees them.

---

## 11. Build order from here

```mermaid
flowchart LR
  P0["0 setup"]:::done --> P1["1 testbed"]:::done --> P21["2.1 design"]:::done
  P21 --> P22["2.2 data plane<br/>alerts become incidents"]:::done
  P22 --> P3["3 tools + gateway<br/>the agent's senses and hands"]:::done
  P3 --> P4["4 agent<br/>the brain"]:::now
  P4 --> P5["5 approval, actions,<br/>verify, memory"]:::todo
  P5 --> P6["6 evals"]:::todo
  P6 --> P7["7 UI + hardening"]:::todo
  P7 --> P8["8 AWS"]:::todo
  P8 --> P9["9 portfolio"]:::todo

  classDef done fill:#d1fae5,stroke:#059669,color:#064e3b
  classDef now fill:#dbeafe,stroke:#2563eb,color:#1e3a8a
  classDef todo fill:#fef3c7,stroke:#d97706,color:#78350f
```

Why this order: each step is testable on its own against the live testbed.

- **2.2** is done when a 30-alert storm from one fault becomes exactly one incident row, with
  duplicates dropped and a poison message landing in the dead-letter queue. No LLM involved.
- **3** is done when every tool can be called through the gateway, denied calls are audited, and
  policy tests pass. Still no LLM.
- **4** is where the AI arrives: the agent names the right root cause for F01, F10 and F13 on the
  live cluster, and resumes correctly after being killed mid-run.

### Phase 2.2 work list

1. Components `postgres` (pgvector image, StatefulSet) and `elasticmq` (queues + DLQs from a
   config file) under `deploy/components/`.
2. Alembic migrations for `alerts`, `incidents`, `incident_events`, `service_catalog`, `changes`.
3. `packages/common`: database session, queue client interface (`QueueClient`, SQS-compatible).
4. `ingest`: webhook endpoint, signature check, normalization, fingerprint, idempotent upsert.
5. `correlator`: window + one-hop grouping, lifecycle transitions, emits `start` tasks.
6. `dispatcher`: consumes tasks, calls a stub agent that just records "invoked".
7. `control-api`: incidents list/detail and SSE.
8. Minimal UI (Next.js, TypeScript): incident list and incident detail with alerts and a live
   timeline over SSE. Read-only at first; the approve / reject / ask controls arrived in Phase 5.
9. Dockerfiles for each service, deploy components for each, Alertmanager pointed at `ingest`,
   `alert-echo` removed.
10. Tests: unit, integration with real Postgres and ElasticMQ (testcontainers), alert-storm load
    test, poison-message test, and a live check with F01 that ends with the incident visible in
    the UI.

---

## 11a. Phase 2.2 as built

Verified on the live cluster on 2026-12-10:

| Check | Result |
|---|---|
| F01 injected: alert fires | after 121 s |
| Alert to incident | ~10 s (Alertmanager `group_wait`); one incident covering `payment` and `checkout` |
| Stub agent run | `open` → `investigating` → `monitoring` within the same second |
| F01 reverted: alert clears | after 91 s; incident `resolved` and streamed live to an open SSE connection |
| 30-alert storm + 30 repeats through the real webhook | 30 messages published, **1 incident** with 30 alerts |
| Dead-letter queues after all runs | empty |
| Poison message, publish failure, redelivery, SSE replay | covered by integration tests on real Postgres and ElasticMQ |

Where the build differs from the design above:

- **Webhook auth** is a bearer token, not an HMAC signature. Alertmanager supports bearer
  tokens natively; HMAC would have needed a relay.
- **Alertmanager routing**: only alerts with a `service_name` label reach `ingest`.
- **One image** for all product services and the UI (243 MB). Each Deployment picks its command.
- **Correlation** is serialized by a Postgres advisory lock, so even concurrent correlators
  cannot open two incidents for one fault.
- **Publishing is retry-safe**: `ingest` records what it last published per alert and
  republishes on Alertmanager's retry after a failure; the correlator enqueues each
  incident's start task exactly once.
- **ElasticMQ keeps messages in memory.** A restart loses in-flight messages; alerts stay in
  Postgres and Alertmanager re-sends, and durable SQS replaces it on AWS.
- **Known cosmetic quirk**: when several alerts of an incident clear in the same webhook, the
  timeline can show `resolved` between their `alert_resolved` events, because the database
  already had all of them resolved when the first was processed.

## 11b. Phase 3 as built

Verified on the live cluster on 2026-12-10, calling the gateway with the agent's own
ServiceAccount token while F01 was active:

| Check | Result |
|---|---|
| Tools listed through the gateway | 15 read, 4 write |
| `get_red_metrics payment` | error ratio 47% (failing operation `PaymentService/Charge`) |
| `list_recent_changes` | `paymentFailure off -> 50%` two minutes before the errors |
| `get_trace_summary` | single error origin: `payment / charge`, "Invalid token" |
| `detect_change_point payment` | shift at 09:01:59, score 0.85 |
| Write without `dry_run` | preview only, plan returned |
| Write without approval | denied (`no policy permits this call`) |
| Write with an operator approval | executed; payment recovered; incident resolved 2 minutes later |
| Same approval replayed | denied (`approval token has already been used`) |
| Agent pod calling tools/actions directly | blocked by NetworkPolicy (connect timeout) |
| Audit log | every call, with the Cedar policy that decided it |

Design decisions are recorded in [ADR-0003](adr/0003-tool-access-through-an-authorizing-gateway.md).
Two findings from the live run were fixed: trace error origins now ignore failing ancestors
across non-failing spans (an HTTP 4xx fails the client span but not the server span), and
Tempo's metrics generator needed its service-graph processor enabled per tenant.

---

## 12. Decisions in this document

| # | Decision | Why | Status |
|---|---|---|---|
| D1 | Product services run in kind namespace `oncall-system`, deployed by `deploy.sh` (supersedes Docker Compose in the plan) | Tools need in-cluster access with real RBAC; one deploy story | accepted |
| D2 | Service images built locally and loaded into kind; no registry | Slow network, single node | accepted with D1 |
| D3 | Postgres as a plain StatefulSet with the `pgvector/pgvector:pg16` image, not an operator | Smallest footprint locally; RDS replaces it on AWS | accepted with D1 |
| D4 | One `tools` Deployment hosting all read-only MCP servers; `actions` is a separate Deployment with its own ServiceAccount | Saves memory; keeps the write boundary real | accepted with D1 |
| D5 | `alert-echo` removed once `ingest` receives the webhook | It was only a stand-in | done |
| D6 | A minimal, read-only UI ships in Phase 2.2 (incident list, live timeline), built in Next.js so it grows into the full UI instead of being replaced | Incidents are visible as soon as they exist | accepted |
| D7 | Approvals happen in the UI only. Slack is added later as a second client of the same `POST /proposals/{id}/decision` endpoint, so it needs no change to the agent or the token flow | Keep Phase 5 small; Slack becomes a thin adapter | accepted |

### Open questions

1. **Disk.** The host has 29 GB free. Every cluster image is stored twice: about 12 GB in host
   Docker and about 19 GB unpacked inside the kind node. Deleting the host copies frees roughly
   11 GB, but recreating the cluster would then mean re-downloading them over the slow link.
   Product images (including a Node build for the UI) add an estimated 3-5 GB more.

---

## 13. Resource budget (measured 2026-12-10)

| Item | Value |
|---|---|
| kind node memory | 7.3 GB in use (41 pods) |
| Host memory available | ~23 GB of 32 GB |
| Host disk free | 29 GB of 245 GB |
| Product services, estimated | +1.5 to 2.5 GB memory |
