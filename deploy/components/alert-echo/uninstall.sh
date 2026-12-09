#!/usr/bin/env bash
source "$(dirname "${BASH_SOURCE[0]}")/../../scripts/lib.sh"
ensure_ready
kc delete -f "$(dirname "${BASH_SOURCE[0]}")/manifest.yaml" --ignore-not-found
