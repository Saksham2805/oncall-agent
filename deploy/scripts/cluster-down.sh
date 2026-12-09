#!/usr/bin/env bash
# Delete the local kind cluster and its kubeconfig. Idempotent.
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
require_cmd kind
if kind get clusters 2>/dev/null | grep -qx "$KIND_CLUSTER_NAME"; then
  kind delete cluster --name "$KIND_CLUSTER_NAME" --kubeconfig "$LOCAL_KUBECONFIG"
else
  log "cluster '$KIND_CLUSTER_NAME' does not exist"
fi
rm -f "$LOCAL_KUBECONFIG"
