#!/usr/bin/env bash
# Forward the main UIs to localhost. Ctrl-C stops all of them.
#   Grafana 3000 | Prometheus 9090 | Alertmanager 9093 | Demo frontend 8080
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
require_cmd kubectl
resolve_target
trap 'kill 0' EXIT INT TERM
kc -n observability port-forward svc/monitoring-grafana 3000:80 &
kc -n observability port-forward svc/monitoring-kube-prometheus-prometheus 9090:9090 &
kc -n observability port-forward svc/monitoring-kube-prometheus-alertmanager 9093:9093 &
kc -n otel-demo port-forward svc/frontend-proxy 8080:8080 &
log "Grafana http://localhost:3000  Prometheus :9090  Alertmanager :9093  Demo :8080"
wait
