#!/usr/bin/env bash
# Single entry point for deploying oncall-agent components.
#
#   deploy/deploy.sh list
#   deploy/deploy.sh cluster-up | cluster-down        (local kind cluster only)
#   deploy/deploy.sh up [component...]                (default: all, in order)
#   deploy/deploy.sh down [component...]              (default: all, reverse order)
#   deploy/deploy.sh status
#
# Each component lives in deploy/components/<name>/ with install.sh and uninstall.sh
# and can also be run on its own. See deploy/README.md for deploying to any cluster.

set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$HERE/scripts/lib.sh"

# Install order matters: stores before producers, CRD providers before their users, the
# database before the migration, the agent before the dispatcher that calls it.
COMPONENTS=(
  monitoring loki tempo chaos-mesh alert-rules otel-demo                  # testbed
  postgres elasticmq db-migrate tools actions gateway agent                     # product
  ingest correlator dispatcher control-api
)

usage() { sed -n '2,12p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; }

known_component() {
  local c
  for c in "${COMPONENTS[@]}"; do [ "$c" = "$1" ] && return 0; done
  return 1
}

select_components() {
  if [ "$#" -eq 0 ]; then printf '%s\n' "${COMPONENTS[@]}"; return; fi
  local c
  for c in "$@"; do known_component "$c" || die "unknown component: $c (see: deploy.sh list)"; done
  printf '%s\n' "$@"
}

cmd="${1:-}"
[ -n "$cmd" ] && shift || true

case "$cmd" in
  list)
    printf '%s\n' "${COMPONENTS[@]}"
    ;;
  cluster-up)
    "$HERE/scripts/cluster-up.sh"
    ;;
  cluster-down)
    "$HERE/scripts/cluster-down.sh"
    ;;
  up)
    require_cmd kubectl helm
    resolve_target
    helm_repos_sync
    export KUBE_CONTEXT PROFILE REPOS_SYNCED=1
    # A plain `done < <(select_components ...)` hides a failure in the process substitution
    # from `set -e`: an unknown component would just silently install nothing and exit 0.
    # Capturing to a variable first routes the failure through the normal $? / set -e path.
    comps="$(select_components "$@")"
    while read -r c; do
      log "=== up: $c"
      "$HERE/components/$c/install.sh"
    done <<< "$comps"
    ;;
  down)
    require_cmd kubectl helm
    resolve_target
    export KUBE_CONTEXT PROFILE
    comps="$(select_components "$@" | tac)"
    while read -r c; do
      log "=== down: $c"
      "$HERE/components/$c/uninstall.sh"
    done <<< "$comps"
    ;;
  status)
    require_cmd kubectl helm
    resolve_target
    hm list -A
    kc get pods -A --no-headers 2>/dev/null | awk '{c[$4]++} END {for (s in c) print "pods " s ": " c[s]}'
    ;;
  -h | --help | help | "")
    usage
    ;;
  *)
    usage
    die "unknown command: $cmd"
    ;;
esac
