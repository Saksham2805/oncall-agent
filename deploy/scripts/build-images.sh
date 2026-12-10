#!/usr/bin/env bash
# Build the product image (all services + UI) and, if the local kind cluster exists, load it.
# The tag is derived from the image content, so a rebuild with no changes keeps its tag and a
# changed build always gets a new one (kind's nodes never reuse a stale image).
#   deploy/scripts/build-images.sh            build, tag, load into kind
#   ONCALL_IMAGE_REPO=registry/x deploy/...   use another repository name (then push it yourself)
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
require_cmd docker
REPO="${ONCALL_IMAGE_REPO:-oncall-agent/app}"
ROOT="$(cd "$DEPLOY_DIR/.." && pwd)"

log "building $REPO (this includes the UI build)"
DOCKER_BUILDKIT=1 docker build -t "$REPO:build" "$ROOT"
id="$(docker image inspect "$REPO:build" --format '{{.Id}}')"
tag="${id#sha256:}"
image="$REPO:${tag:0:12}"
docker tag "$REPO:build" "$image"
printf 'ONCALL_IMAGE=%s\n' "$image" >"$APP_IMAGE_FILE"
log "image: $image (recorded in ${APP_IMAGE_FILE#"$ROOT"/})"

if command -v kind >/dev/null && kind get clusters 2>/dev/null | grep -qx "$KIND_CLUSTER_NAME"; then
  log "loading into kind cluster '$KIND_CLUSTER_NAME'"
  kind load docker-image "$image" --name "$KIND_CLUSTER_NAME" >/dev/null
fi
