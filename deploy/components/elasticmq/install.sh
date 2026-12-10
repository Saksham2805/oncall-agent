#!/usr/bin/env bash
source "$(dirname "${BASH_SOURCE[0]}")/../../scripts/lib.sh"
ensure_ready
here="$(dirname "${BASH_SOURCE[0]}")"
ensure_namespace "$APP_NAMESPACE"
kc -n "$APP_NAMESPACE" create configmap elasticmq-config --from-file=elasticmq.conf="$here/elasticmq.conf" \
  --dry-run=client -o yaml | kc apply -f -
# Restart the pod when the queue definitions change.
ELASTICMQ_CONFIG_HASH="$(sha256sum "$here/elasticmq.conf" | cut -c1-16)"
export ELASTICMQ_CONFIG_HASH
resolve_target
export APP_NAMESPACE
# shellcheck disable=SC2016
envsubst '${APP_NAMESPACE} ${ELASTICMQ_CONFIG_HASH}' <"$here/manifest.yaml" | kc apply -f -
wait_rollout deployment/elasticmq
