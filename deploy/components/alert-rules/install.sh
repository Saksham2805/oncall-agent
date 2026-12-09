#!/usr/bin/env bash
source "$(dirname "${BASH_SOURCE[0]}")/../../scripts/lib.sh"
ensure_ready
log "applying alert rules"
kc apply -f "$(dirname "${BASH_SOURCE[0]}")/rules.yaml"
