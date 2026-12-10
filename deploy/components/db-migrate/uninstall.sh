#!/usr/bin/env bash
source "$(dirname "${BASH_SOURCE[0]}")/../../scripts/lib.sh"
ensure_ready
kc -n "$APP_NAMESPACE" delete job db-migrate --ignore-not-found
