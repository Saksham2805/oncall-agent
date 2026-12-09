#!/usr/bin/env bash
source "$(dirname "${BASH_SOURCE[0]}")/../../scripts/lib.sh"
ensure_ready
kc apply -f "$(dirname "${BASH_SOURCE[0]}")/manifest.yaml"
kc -n oncall-system rollout status deploy/alert-echo --timeout=300s
