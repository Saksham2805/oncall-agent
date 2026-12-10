# ADR-0003: Tool access through an authorizing gateway

- Status: accepted
- Date: 2026-12-10

## Context
The agent's tools read production telemetry, and four of them change the target system.
Model output cannot be trusted to decide on its own what is safe: tool results can carry
prompt-injection text, and a model can propose the wrong action with confidence. Every
tool call therefore needs an identity, an authorization decision made outside the model,
redaction, and an audit record.

## Decision

1. **One gateway in front of all tools.** The agent reaches tools only through the gateway
   (MCP over streamable HTTP). Read-only tools and write actions are separate servers;
   NetworkPolicies allow ingress to them only from the gateway.
2. **Workload identity, no shared secrets.** The agent presents its own projected
   ServiceAccount token (audience `oncall-gateway`); the gateway validates it with a
   Kubernetes TokenReview and maps the account to a Cedar principal. This maps to
   AgentCore Identity on AWS.
3. **Cedar decides.** Tools are actions in a `read` or `write` group (the catalog in
   `services/gateway/src/oncall_gateway/policies/tools.json`; anything not listed is
   denied). Policies: investigators may read and may *preview* writes; executing a write
   needs the executor role and a valid approval; a hard `forbid` caps scaling at 5
   replicas regardless of approval. The policy file is meant to be loaded by AgentCore
   Policy unchanged.
4. **Writes default to dry run.** If a call omits `dry_run`, the gateway sets it to `true`
   before deciding and forwarding, so a preview can never turn into an execution by
   accident.
5. **Approvals are tokens bound to one exact call.** An operator approval is an HS256 token
   carrying the tool name, a hash of the arguments, an expiry and a unique id. The gateway
   and the actions server both verify it. The id is recorded under a unique index in the
   audit log before the call is forwarded, so each approval works once.
6. **No audit, no action.** Every call, allowed or denied, is recorded with principal,
   arguments (redacted, approval tokens replaced by their id), decision, the named policy
   that decided it, latency, and the redacted result. If the audit row cannot be written,
   the call is denied.
7. **Redaction with deterministic patterns** (emails, Luhn-valid card numbers, IBANs, JWTs,
   bearer tokens, cloud keys, `password=`-style secrets) on arguments and results, before
   anything reaches the model or the log. Presidio was considered: tool output here is
   machine-generated telemetry, where patterns are predictable and cheap, and Presidio's
   NLP model would add hundreds of megabytes to the image on a slow link. The `Redactor`
   interface allows adding it later.
8. **Least privilege per server.** The tools ServiceAccount can only `get`/`list` in the
   target namespace; the actions ServiceAccount can only touch deployments, their scale,
   the flagd ConfigMap and create change-log records; the gateway can only create
   TokenReviews. A deploy test fails if any server other than actions can write.

## Consequences
- The agent cannot act without a human, even if its reasoning or its inputs are subverted.
- The audit log doubles as the source of replayable tool-call snapshots for evaluation.
- Adding a tool means adding it to the catalog; a test checks the catalog matches the
  servers and their read-only annotations.
- Change history for feature flags is written as small labelled ConfigMaps (one per
  change, so writers never contend); deployment changes come from ReplicaSet history.
- Runbook search uses Postgres full-text search until embeddings arrive with memory.
