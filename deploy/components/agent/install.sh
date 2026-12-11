#!/usr/bin/env bash
source "$(dirname "${BASH_SOURCE[0]}")/../../scripts/lib.sh"
ensure_ready
# The LangGraph agent needs model credentials; without them it runs as the stub.
#   secret oncall-openrouter (scripts/set-openrouter-key.sh) -> OpenRouter
if kc -n "$APP_NAMESPACE" get secret oncall-openrouter >/dev/null 2>&1; then
  export AGENT_MODE=langgraph LLM_PROVIDER=openrouter
else
  export AGENT_MODE=stub LLM_PROVIDER=openrouter
  warn "no model credentials found: agent runs as the stub (see scripts/set-openrouter-key.sh)"
fi
log "agent mode: $AGENT_MODE (provider $LLM_PROVIDER)"
apply_app_manifest "$(dirname "${BASH_SOURCE[0]}")/manifest.yaml"
# Secrets are read at start: restart so the mode and credentials apply.
kc -n "$APP_NAMESPACE" rollout restart deployment/agent >/dev/null
wait_rollout deployment/agent
