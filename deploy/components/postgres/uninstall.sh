#!/usr/bin/env bash
# Removes the database but keeps its volume and password secret, so data survives a
# reinstall. Delete them explicitly to start from scratch:
#   kubectl -n oncall-system delete pvc data-postgres-0 secret/oncall-db
source "$(dirname "${BASH_SOURCE[0]}")/../../scripts/lib.sh"
ensure_ready
delete_app_manifest "$(dirname "${BASH_SOURCE[0]}")/manifest.yaml"
