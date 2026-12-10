#!/usr/bin/env bash
# Print every container image the Helm components deploy (one per line, sorted).
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
require_cmd helm
PROFILE="${PROFILE:-local}"
helm_repos_sync
emit() { # name chart version
  local dir="$DEPLOY_DIR/components/$1" args=(-f "$DEPLOY_DIR/components/$1/values.yaml")
  [ -f "$dir/values.$PROFILE.yaml" ] && args+=(-f "$dir/values.$PROFILE.yaml")
  helm template "$1" "$2" --version "$3" "${args[@]}" 2>/dev/null
}
{
  emit monitoring prometheus-community/kube-prometheus-stack "$KUBE_PROMETHEUS_STACK_VERSION"
  emit loki grafana/loki "$LOKI_VERSION"
  emit tempo grafana/tempo "$TEMPO_VERSION"
  emit chaos-mesh chaos-mesh/chaos-mesh "$CHAOS_MESH_VERSION"
  emit otel-demo open-telemetry/opentelemetry-demo "$OTEL_DEMO_VERSION"
  cat "$DEPLOY_DIR"/components/*/*.yaml 2>/dev/null
} | grep -E '^\s+(- )?image:' | sed -E 's/.*image:\s*//; s/["'"'"']//g' | grep -v '\$' | sort -u
# Lines with $ are the locally built product image (see build-images.sh), never pulled.
