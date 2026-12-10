#!/usr/bin/env bash
source "$(dirname "${BASH_SOURCE[0]}")/../../scripts/lib.sh"
ensure_ready
# Jobs are immutable: replace it so every deploy runs the current image's migrations.
kc -n "$APP_NAMESPACE" delete job db-migrate --ignore-not-found >/dev/null
apply_app_manifest "$(dirname "${BASH_SOURCE[0]}")/manifest.yaml"
if ! kc -n "$APP_NAMESPACE" wait --for=condition=complete job/db-migrate --timeout="${ROLLOUT_TIMEOUT:-300s}"; then
  kc -n "$APP_NAMESPACE" logs job/db-migrate --tail=50 || true
  die "database migration failed"
fi
kc -n "$APP_NAMESPACE" logs job/db-migrate --tail=5
