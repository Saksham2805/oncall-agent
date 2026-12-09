#!/usr/bin/env bash
source "$(dirname "${BASH_SOURCE[0]}")/../../scripts/lib.sh"
ensure_ready
kc delete -f "$(dirname "${BASH_SOURCE[0]}")/rules.yaml" --ignore-not-found
