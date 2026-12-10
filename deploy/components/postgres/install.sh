#!/usr/bin/env bash
source "$(dirname "${BASH_SOURCE[0]}")/../../scripts/lib.sh"
ensure_ready
ensure_namespace "$APP_NAMESPACE"
if ! kc -n "$APP_NAMESPACE" get secret oncall-db >/dev/null 2>&1; then
  password="$(random_secret)"
  ensure_secret "$APP_NAMESPACE" oncall-db "password=$password" \
    "url=postgresql+psycopg://oncall:$password@postgres.$APP_NAMESPACE.svc:5432/oncall"
fi
# The image is pinned in the manifest; no product image needed here.
ONCALL_IMAGE="${ONCALL_IMAGE:-unused}" apply_app_manifest "$(dirname "${BASH_SOURCE[0]}")/manifest.yaml"
wait_rollout statefulset/postgres
