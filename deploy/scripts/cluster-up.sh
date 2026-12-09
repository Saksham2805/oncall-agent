#!/usr/bin/env bash
# Create the local kind cluster with its own kubeconfig. Idempotent.
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
require_cmd docker kind kubectl

if kind get clusters 2>/dev/null | grep -qx "$KIND_CLUSTER_NAME"; then
  log "cluster '$KIND_CLUSTER_NAME' already exists"
else
  log "creating kind cluster '$KIND_CLUSTER_NAME' ($KIND_NODE_IMAGE)"
  kind create cluster --name "$KIND_CLUSTER_NAME" --image "$KIND_NODE_IMAGE" \
    --config "$DEPLOY_DIR/local/kind-config.yaml" --kubeconfig "$LOCAL_KUBECONFIG" --wait 180s
fi
# Re-export so the file is correct even if it was deleted.
kind export kubeconfig --name "$KIND_CLUSTER_NAME" --kubeconfig "$LOCAL_KUBECONFIG" >/dev/null
chmod 600 "$LOCAL_KUBECONFIG"
log "kubeconfig: $LOCAL_KUBECONFIG (context kind-$KIND_CLUSTER_NAME); default ~/.kube/config untouched"
KUBECONFIG="$LOCAL_KUBECONFIG" kubectl --context "kind-$KIND_CLUSTER_NAME" get nodes
