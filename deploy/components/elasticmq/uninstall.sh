#!/usr/bin/env bash
source "$(dirname "${BASH_SOURCE[0]}")/../../scripts/lib.sh"
ensure_ready
delete_app_manifest "$(dirname "${BASH_SOURCE[0]}")/manifest.yaml"
kc -n "$APP_NAMESPACE" delete configmap elasticmq-config --ignore-not-found
