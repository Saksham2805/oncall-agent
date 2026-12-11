#!/usr/bin/env bash
# Shared helpers for all deployment scripts. Source it; do not execute it.
#
# Target selection (the only way a script ever reaches a cluster):
#   default                        -> local kind cluster, dedicated kubeconfig
#   ONCALL_KUBECONFIG + ONCALL_KUBE_CONTEXT + ONCALL_CONFIRM_CONTEXT
#                                  -> any other cluster; the confirm variable must
#                                     repeat the context name exactly
# The user's default ~/.kube/config is never read implicitly.

set -euo pipefail

DEPLOY_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=../versions.env
source "$DEPLOY_DIR/versions.env"

KIND_CLUSTER_NAME="${ONCALL_KIND_CLUSTER:-oncall}"
LOCAL_KUBECONFIG="$DEPLOY_DIR/local/kubeconfig.yaml"
APP_IMAGE_FILE="$DEPLOY_DIR/local/app-image.env"
APP_NAMESPACE="${ONCALL_NAMESPACE:-oncall-system}"
TARGET_NAMESPACE="${ONCALL_TARGET_NAMESPACE:-otel-demo}"

log() { printf '\033[36m[deploy]\033[0m %s\n' "$*" >&2; }
warn() { printf '\033[33m[deploy]\033[0m %s\n' "$*" >&2; }
die() { printf '\033[31m[deploy] error:\033[0m %s\n' "$*" >&2; exit 1; }

require_cmd() {
  local missing=0
  for c in "$@"; do
    command -v "$c" >/dev/null 2>&1 || { warn "missing required command: $c"; missing=1; }
  done
  [ "$missing" -eq 0 ] || die "install the missing tools (see deploy/README.md)"
}

# Resolve KUBECONFIG / KUBE_CONTEXT or abort. Idempotent.
resolve_target() {
  [ -n "${KUBE_CONTEXT:-}" ] && return 0
  if [ -n "${ONCALL_KUBECONFIG:-}" ] || [ -n "${ONCALL_KUBE_CONTEXT:-}" ]; then
    [ -n "${ONCALL_KUBECONFIG:-}" ] || die "set ONCALL_KUBECONFIG together with ONCALL_KUBE_CONTEXT"
    [ -n "${ONCALL_KUBE_CONTEXT:-}" ] || die "set ONCALL_KUBE_CONTEXT together with ONCALL_KUBECONFIG"
    [ -f "$ONCALL_KUBECONFIG" ] || die "kubeconfig not found: $ONCALL_KUBECONFIG"
    [ "${ONCALL_CONFIRM_CONTEXT:-}" = "$ONCALL_KUBE_CONTEXT" ] ||
      die "refusing non-local target; set ONCALL_CONFIRM_CONTEXT=$ONCALL_KUBE_CONTEXT to confirm"
    export KUBECONFIG="$ONCALL_KUBECONFIG"
    KUBE_CONTEXT="$ONCALL_KUBE_CONTEXT"
    PROFILE="${ONCALL_PROFILE:-generic}"
  else
    export KUBECONFIG="$LOCAL_KUBECONFIG"
    KUBE_CONTEXT="kind-$KIND_CLUSTER_NAME"
    PROFILE="local"
    [ -f "$KUBECONFIG" ] || die "local cluster not created yet; run: deploy/deploy.sh cluster-up"
  fi
  kubectl --context "$KUBE_CONTEXT" cluster-info >/dev/null 2>&1 ||
    die "cannot reach cluster (context $KUBE_CONTEXT)"
  log "target: context=$KUBE_CONTEXT profile=$PROFILE"
}

kc() { kubectl --context "$KUBE_CONTEXT" "$@"; }
hm() { helm --kube-context "$KUBE_CONTEXT" "$@"; }

helm_repos_sync() {
  local entry
  for entry in "${HELM_REPOS[@]}"; do
    # shellcheck disable=SC2086
    set -- $entry
    helm repo add "$1" "$2" --force-update >/dev/null
  done
  helm repo update >/dev/null
}

# helm_component <release> <chart> <version> <namespace> <component-dir> [extra helm args...]
# Layers values.yaml, then values.<profile>.yaml if present.
helm_component() {
  local release="$1" chart="$2" version="$3" ns="$4" dir="$5"
  shift 5
  local args=(upgrade --install "$release" "$chart" --version "$version"
    --namespace "$ns" --create-namespace --wait --timeout "${HELM_TIMEOUT:-15m}"
    -f "$dir/values.yaml")
  [ -f "$dir/values.$PROFILE.yaml" ] && args+=(-f "$dir/values.$PROFILE.yaml")
  log "helm $release ($chart $version) -> namespace $ns"
  hm "${args[@]}" "$@"
}

helm_uninstall_component() {
  local release="$1" ns="$2"
  if hm status "$release" -n "$ns" >/dev/null 2>&1; then
    log "uninstalling $release from $ns"
    hm uninstall "$release" -n "$ns" --wait
  else
    log "$release not installed; nothing to do"
  fi
}

# Standalone-friendly preamble for component scripts: resolve target and sync repos once.
ensure_ready() {
  require_cmd kubectl helm
  resolve_target
  export KUBE_CONTEXT PROFILE
  if [ -z "${REPOS_SYNCED:-}" ]; then helm_repos_sync; export REPOS_SYNCED=1; fi
}

# ---------------------------------------------------------------- product components

# The product image: ONCALL_IMAGE if set (e.g. a registry image for a remote cluster),
# otherwise the last local build recorded by scripts/build-images.sh.
resolve_app_image() {
  if [ -z "${ONCALL_IMAGE:-}" ] && [ -f "$APP_IMAGE_FILE" ]; then
    # shellcheck disable=SC1090
    source "$APP_IMAGE_FILE"
  fi
  [ -n "${ONCALL_IMAGE:-}" ] || die "no product image; run deploy/scripts/build-images.sh or set ONCALL_IMAGE"
  export ONCALL_IMAGE
}

ensure_namespace() {
  kc get namespace "$1" >/dev/null 2>&1 || kc create namespace "$1" >/dev/null
}

random_secret() { head -c 32 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 32; }

# ensure_secret <namespace> <name> <key=value>...: create once; never overwrite, so
# re-running an install keeps passwords and tokens stable.
ensure_secret() {
  local ns="$1" name="$2"
  shift 2
  if kc -n "$ns" get secret "$name" >/dev/null 2>&1; then return 0; fi
  local args=()
  for kv in "$@"; do args+=("--from-literal=$kv"); done
  kc -n "$ns" create secret generic "$name" "${args[@]}" >/dev/null
  log "created secret $ns/$name"
}

secret_value() { kc -n "$1" get secret "$2" -o "jsonpath={.data.$3}" | base64 -d; }

# The bearer token Alertmanager presents to ingest. It lives in the product namespace and
# is mirrored into the monitoring namespace, where Alertmanager mounts it as a file.
ensure_ingest_token() {
  ensure_namespace "$APP_NAMESPACE"
  ensure_secret "$APP_NAMESPACE" oncall-ingest-token "token=$(random_secret)"
  local token
  token="$(secret_value "$APP_NAMESPACE" oncall-ingest-token token)"
  ensure_namespace observability
  kc -n observability create secret generic oncall-ingest-token --from-literal="token=$token" \
    --dry-run=client -o yaml | kc apply -f - >/dev/null
}

# The approval key signs operator approvals (control-api) and is verified by the gateway
# and the actions server. Generated once, never overwritten.
ensure_approval_key() {
  ensure_namespace "$APP_NAMESPACE"
  ensure_secret "$APP_NAMESPACE" oncall-approval-key "key=$(random_secret)$(random_secret)"
}

# Variables a product manifest may use; nothing else is substituted.
# shellcheck disable=SC2016
APP_MANIFEST_VARS='${ONCALL_IMAGE} ${APP_NAMESPACE} ${TARGET_NAMESPACE} ${AGENT_MODE} ${LLM_PROVIDER}'

# apply_app_manifest <file>: substitute only the variables above, then apply.
apply_app_manifest() {
  resolve_app_image
  export APP_NAMESPACE TARGET_NAMESPACE AGENT_MODE="${AGENT_MODE:-stub}" LLM_PROVIDER="${LLM_PROVIDER:-openrouter}"
  envsubst "$APP_MANIFEST_VARS" <"$1" | kc apply -f -
}

delete_app_manifest() {
  ONCALL_IMAGE="${ONCALL_IMAGE:-unused}" APP_NAMESPACE="$APP_NAMESPACE" TARGET_NAMESPACE="$TARGET_NAMESPACE" \
    envsubst "$APP_MANIFEST_VARS" <"$1" | kc delete --ignore-not-found -f -
}

wait_rollout() { kc -n "$APP_NAMESPACE" rollout status "$1" --timeout="${ROLLOUT_TIMEOUT:-300s}"; }
