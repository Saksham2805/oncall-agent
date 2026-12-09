#!/usr/bin/env bash
source "$(dirname "${BASH_SOURCE[0]}")/../../scripts/lib.sh"
ensure_ready
helm_component loki grafana/loki "$LOKI_VERSION" observability "$(dirname "${BASH_SOURCE[0]}")"
