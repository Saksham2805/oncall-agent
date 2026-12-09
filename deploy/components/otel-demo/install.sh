#!/usr/bin/env bash
source "$(dirname "${BASH_SOURCE[0]}")/../../scripts/lib.sh"
ensure_ready
helm_component otel-demo open-telemetry/opentelemetry-demo "$OTEL_DEMO_VERSION" otel-demo "$(dirname "${BASH_SOURCE[0]}")"
