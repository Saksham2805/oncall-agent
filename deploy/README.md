# Deployment

Every component installs with one script and removes with another. `deploy.sh` runs them
in the right order against whichever cluster you point it at. All scripts are idempotent:
running them twice changes nothing.

## Components

| Component | What it deploys | Namespace | Mechanism |
|---|---|---|---|
| `monitoring` | Prometheus, Alertmanager (routes service alerts to `ingest`), Grafana, kube-state-metrics | `observability` | Helm (kube-prometheus-stack) |
| `loki` | Log store (single binary) | `observability` | Helm |
| `tempo` | Trace store + span metrics + service graph | `observability` | Helm |
| `chaos-mesh` | Fault injection controller | `chaos-mesh` | Helm |
| `alert-rules` | Alert rules for the target system (error rate, latency, traffic spike, crash loops, OOM kills, CPU, Kafka consumer lag) | `observability` | `kubectl apply` |
| `otel-demo` | Target microservice app (bundled backends disabled) | `otel-demo` | Helm |
| `postgres` | Postgres 16 + pgvector, generated password in secret `oncall-db` | `oncall-system` | manifest |
| `elasticmq` | SQS-compatible queues and dead-letter queues ([elasticmq.conf](components/elasticmq/elasticmq.conf)) | `oncall-system` | manifest |
| `db-migrate` | Job: migrations + service catalog seed | `oncall-system` | manifest |
| `tools` | Read-only MCP tools (metrics, logs, traces, Kubernetes, changes, runbooks and past incidents); runbooks and postmortems are searched by meaning with a local embedding model baked into the image (about 330 MB of memory); read-only RBAC on the target namespace | `oncall-system` | manifest |
| `actions` | Write MCP tools (rollback, restart, scale, feature flag); the only identity that may change the target namespace. Feature flags are written live through flagd-ui (`ONCALL_FLAGD_UI_URL`), so flagd notifies its clients; flagd is not restarted | `oncall-system` | manifest |
| `gateway` | MCP gateway: TokenReview authentication, Cedar authorization, redaction, audit | `oncall-system` | manifest |
| `agent` | LangGraph investigation agent on the AgentCore Runtime contract; pauses for an operator's decision and resumes from its Postgres checkpoint; runs as a stub without model credentials; ServiceAccount `agent` is its identity at the gateway | `oncall-system` | manifest |
| `ingest` | Alertmanager webhook receiver (bearer token in secret `oncall-ingest-token`) | `oncall-system` | manifest |
| `correlator` | Alerts to incidents | `oncall-system` | manifest |
| `dispatcher` | Agent tasks to agent invocations | `oncall-system` | manifest |
| `control-api` | Incidents API, live updates (SSE), the approve / reject / ask decision endpoint (mints the approval token), operator UI at `/` | `oncall-system` | manifest |

Install order is the table order. Versions of everything live in
[versions.env](versions.env) and nowhere else. Helm components have `values.yaml`
(all environments) and an optional `values.<profile>.yaml` layered on top. Product
components are plain manifests with two substituted variables, `${ONCALL_IMAGE}` and
`${APP_NAMESPACE}`.

### The product image

All product services run from one image (services + UI + the embedding model, about 650 MB),
built by `deploy/scripts/build-images.sh` (`make images`). The tag is derived from the image
content, recorded in `deploy/local/app-image.env`, and loaded into the kind cluster. The
evaluation package (`evals/`) and its dependencies (DeepEval) are deliberately not in the
image: the Dockerfile syncs only the product packages. For
another cluster, build with `ONCALL_IMAGE_REPO=<registry>/oncall-agent`, push the image,
and deploy with `ONCALL_IMAGE=<registry>/oncall-agent:<tag>`.

### Secrets

Created on first install and never overwritten, so reinstalling keeps them stable:
`oncall-db` (database password and URL), `oncall-ingest-token` (mirrored into
`observability`, where Alertmanager mounts it) and `oncall-approval-key` (signs operator
approvals: control-api mints a token when an operator approves, the gateway and the actions
server verify it). `postgres/uninstall.sh` keeps the data volume and password; its header
shows how to delete them.

The agent's model key is not generated: put it in a local file and run
`deploy/scripts/set-openrouter-key.sh` (secret `oncall-openrouter`), then
`deploy/deploy.sh up agent`. Without it the agent runs as the stub.

## Prerequisites

`kubectl`, `helm`, `envsubst` (gettext), and for the local cluster `docker` (with the
`buildx` plugin, for the image build) and `kind`.
GNU coreutils (`tac`) is needed for `down`. Python tooling (`uv`) is only needed for the injector and tests.

## Local (kind)

```bash
deploy/deploy.sh cluster-up          # own kubeconfig: deploy/local/kubeconfig.yaml
deploy/scripts/build-images.sh       # product image, loaded into kind
deploy/deploy.sh up                  # everything, in order
deploy/deploy.sh status
deploy/scripts/port-forward.sh       # UI :8090, Grafana :3000 (admin/admin), Prometheus :9090, ...
deploy/deploy.sh down                # reverse order
deploy/deploy.sh cluster-down
```

`~/.kube/config` is never read or modified. The node image is pinned to one whose bundled
runc works on older (5.4) host kernels; see the comment in [versions.env](versions.env).

Subsets: `deploy/deploy.sh up loki tempo`, or run a single component directly,
e.g. `deploy/components/loki/install.sh`.

### Slow or metered network

```bash
deploy/scripts/prepull-images.sh --load   # one image at a time, resumable, loads into kind
```

kind nodes use their own container runtime, so images pulled by host Docker must be
loaded into the node; `--load` does that.

## Any other cluster

The scripts only ever talk to a cluster you name explicitly, and require a second
variable repeating the context name so a stale shell variable cannot hit the wrong cluster:

```bash
export ONCALL_KUBECONFIG=/path/to/kubeconfig
export ONCALL_KUBE_CONTEXT=my-context
export ONCALL_CONFIRM_CONTEXT=my-context     # must equal the context
export ONCALL_PROFILE=generic                # optional; default for non-local targets
deploy/deploy.sh up
```

Requirements on the target cluster: a default StorageClass (Prometheus, Loki and Tempo
use persistent volumes), and about 12 GB of free memory for the full stack.

To tune for a particular environment, add `values.<profile>.yaml` next to a component's
`values.yaml`, for example `components/monitoring/values.eks.yaml` and set
`ONCALL_PROFILE=eks`. Profile `local` is reserved for kind.

## Fault injection

```bash
uv run chaos list
uv run chaos baseline-check
uv run chaos inject F01 --wait-alert        # then: uv run chaos revert F01 --wait-clear
```

The injector uses the same target rules as the deploy scripts. `chaos list` shows the 12
catalogued faults; most are feature flags in the demo's flagd, one is a bad deployment
(F10) and one is a Chaos Mesh pod-kill (F13). Reverting a flag fault does not clean up a
process that was left in a bad state: after F02 (checkout keeps leaking connections) restart
checkout before injecting again, or `inject` refuses on the baseline check.

## Evaluation

```bash
deploy/scripts/port-forward.sh              # the runner reads incidents through control-api on :8090
make eval-list
make eval-live SCENARIOS=F01,F09 APPROVE=F01
```

The runner injects each fault, waits for the incident the real pipeline opens, rejects (or,
for `APPROVE`, approves) the agent's proposal, scores it, and reverts the fault. It needs a
clean baseline before each scenario, so a sweep is slow (about 8 minutes per scenario). See
[../evals/README.md](../evals/README.md). To compare agent settings, change them on the
deployment (`kubectl -n oncall-system set env deployment/agent ONCALL_CRITIC_ENABLED=false`)
and unset the override afterwards (`... set env deployment/agent ONCALL_CRITIC_ENABLED-`);
redeploying the component does not remove it.

## Calling tools by hand

```bash
kubectl -n oncall-system port-forward svc/gateway 18082:8080 &
kubectl -n oncall-system create token agent --audience oncall-gateway > /tmp/token
uv run oncall-mcp --token-file /tmp/token list
uv run oncall-mcp --token-file /tmp/token call get_red_metrics '{"service": "payment"}'
```

Writes are previews unless `"dry_run": false` and an approval token are given; see
`oncall-mcp --help` for minting one as an operator.

## Adding a component

1. Create `components/<name>/` with `install.sh`, `uninstall.sh` (copy a sibling) and `values.yaml`.
2. Add the name to `COMPONENTS` in `deploy.sh`, in install order.
3. Pin any chart version in `versions.env`.
4. `make check` runs ShellCheck and tests that every component has both scripts.
