# Deployment

Every component installs with one script and removes with another. `deploy.sh` runs them
in the right order against whichever cluster you point it at. All scripts are idempotent:
running them twice changes nothing.

## Components

| Component | What it deploys | Namespace | Mechanism |
|---|---|---|---|
| `monitoring` | Prometheus, Alertmanager, Grafana, kube-state-metrics | `observability` | Helm (kube-prometheus-stack) |
| `loki` | Log store (single binary) | `observability` | Helm |
| `tempo` | Trace store + span metrics + service graph | `observability` | Helm |
| `chaos-mesh` | Fault injection controller | `chaos-mesh` | Helm |
| `alert-rules` | Alert rules for the target system | `observability` | `kubectl apply` |
| `otel-demo` | Target microservice app (bundled backends disabled) | `otel-demo` | Helm |
| `alert-echo` | Temporary Alertmanager webhook receiver | `oncall-system` | `kubectl apply` |

Install order is the table order. Versions of everything live in
[versions.env](versions.env) and nowhere else. Each component has `values.yaml`
(all environments) and an optional `values.<profile>.yaml` layered on top.

## Prerequisites

`kubectl`, `helm`, and for the local cluster `docker` and `kind`. GNU coreutils
(`tac`) is needed for `down`. Python tooling (`uv`) is only needed for the injector and tests.

## Local (kind)

```bash
deploy/deploy.sh cluster-up          # own kubeconfig: deploy/local/kubeconfig.yaml
deploy/deploy.sh up                  # everything, in order
deploy/deploy.sh status
deploy/scripts/port-forward.sh       # Grafana :3000 (admin/admin), Prometheus :9090, ...
deploy/deploy.sh down                # reverse order
deploy/deploy.sh cluster-down
```

`~/.kube/config` is never read or modified. The node image is pinned to Kubernetes 1.34
because newer kind images need cgroup v2.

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

## Adding a component

1. Create `components/<name>/` with `install.sh`, `uninstall.sh` (copy a sibling) and `values.yaml`.
2. Add the name to `COMPONENTS` in `deploy.sh`, in install order.
3. Pin any chart version in `versions.env`.
4. `make check` runs ShellCheck and tests that every component has both scripts.
