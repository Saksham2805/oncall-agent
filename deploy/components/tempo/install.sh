#!/usr/bin/env bash
source "$(dirname "${BASH_SOURCE[0]}")/../../scripts/lib.sh"
ensure_ready
helm_component tempo grafana/tempo "$TEMPO_VERSION" observability "$(dirname "${BASH_SOURCE[0]}")"
