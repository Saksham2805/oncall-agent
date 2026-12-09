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
