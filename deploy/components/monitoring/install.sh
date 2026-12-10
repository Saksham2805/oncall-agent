#!/usr/bin/env bash
source "$(dirname "${BASH_SOURCE[0]}")/../../scripts/lib.sh"
ensure_ready
# Alertmanager mounts the ingest token; it must exist before the pods start.
ensure_ingest_token
helm_component monitoring prometheus-community/kube-prometheus-stack "$KUBE_PROMETHEUS_STACK_VERSION" observability "$(dirname "${BASH_SOURCE[0]}")"
