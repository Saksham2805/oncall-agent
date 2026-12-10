#!/usr/bin/env bash
source "$(dirname "${BASH_SOURCE[0]}")/../../scripts/lib.sh"
ensure_ready
apply_app_manifest "$(dirname "${BASH_SOURCE[0]}")/manifest.yaml"
wait_rollout deployment/control-api
