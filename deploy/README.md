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
| `alert-rules` | Alert rules for the target system | `observability` | `kubectl apply` |
| `otel-demo` | Target microservice app (bundled backends disabled) | `otel-demo` | Helm |
| `postgres` | Postgres 16 + pgvector, generated password in secret `oncall-db` | `oncall-system` | manifest |
| `elasticmq` | SQS-compatible queues and dead-letter queues ([elasticmq.conf](components/elasticmq/elasticmq.conf)) | `oncall-system` | manifest |
| `db-migrate` | Job: migrations + service catalog seed | `oncall-system` | manifest |
| `tools` | Read-only MCP tools (metrics, logs, traces, Kubernetes, changes, runbooks); read-only RBAC on the target namespace | `oncall-system` | manifest |
| `actions` | Write MCP tools (rollback, restart, scale, feature flag); the only identity that may change the target namespace | `oncall-system` | manifest |
| `gateway` | MCP gateway: TokenReview authentication, Cedar authorization, redaction, audit | `oncall-system` | manifest |
| `agent` | Agent on the AgentCore Runtime contract (stub until Phase 4); ServiceAccount `agent` is its identity at the gateway | `oncall-system` | manifest |
| `ingest` | Alertmanager webhook receiver (bearer token in secret `oncall-ingest-token`) | `oncall-system` | manifest |
| `correlator` | Alerts to incidents | `oncall-system` | manifest |
| `dispatcher` | Agent tasks to agent invocations | `oncall-system` | manifest |
| `control-api` | Incidents API, live updates (SSE), operator UI at `/` | `oncall-system` | manifest |

Install order is the table order. Versions of everything live in
[versions.env](versions.env) and nowhere else. Helm components have `values.yaml`
(all environments) and an optional `values.<profile>.yaml` layered on top. Product
components are plain manifests with two substituted variables, `${ONCALL_IMAGE}` and
`${APP_NAMESPACE}`.

### The product image

All product services run from one image (services + UI), built by
`deploy/scripts/build-images.sh` (`make images`). The tag is derived from the image
content, recorded in `deploy/local/app-image.env`, and loaded into the kind cluster. For
another cluster, build with `ONCALL_IMAGE_REPO=<registry>/oncall-agent`, push the image,
and deploy with `ONCALL_IMAGE=<registry>/oncall-agent:<tag>`.

### Secrets

Created on first install and never overwritten, so reinstalling keeps them stable:
`oncall-db` (database password and URL), `oncall-ingest-token` (mirrored into
`observability`, where Alertmanager mounts it) and `oncall-approval-key` (signs operator
approvals; verified by the gateway and the actions server). `postgres/uninstall.sh` keeps the data
volume and password; its header shows how to delete them.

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

The injector uses the same target rules as the deploy scripts.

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
