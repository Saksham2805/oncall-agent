#!/usr/bin/env bash
# Copy the OpenRouter API key from a local file into the cluster (secret oncall-openrouter,
# read by the agent). The key is read from the file through a file descriptor; it never
# appears in command-line arguments or output.
#   deploy/scripts/set-openrouter-key.sh                       ~/.config/oncall/openrouter.key
#   deploy/scripts/set-openrouter-key.sh /path/to/key-file
# Then redeploy the agent: deploy/deploy.sh up agent
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
require_cmd kubectl
KEY_FILE="${1:-$HOME/.config/oncall/openrouter.key}"
[ -s "$KEY_FILE" ] || die "key file not found or empty: $KEY_FILE"
resolve_target
ensure_namespace "$APP_NAMESPACE"
kc -n "$APP_NAMESPACE" create secret generic oncall-openrouter --dry-run=client -o yaml \
  --from-env-file=<(printf 'ONCALL_OPENROUTER_API_KEY=%s\n' "$(tr -d '[:space:]' <"$KEY_FILE")") |
  kc apply -f - >/dev/null
log "secret $APP_NAMESPACE/oncall-openrouter updated from $KEY_FILE"
