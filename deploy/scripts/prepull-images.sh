#!/usr/bin/env bash
# Pre-pull all images one at a time (friendly to slow links; resumable) and, if the
# local kind cluster exists, load them into it so the node never downloads them again.
#   deploy/scripts/prepull-images.sh            pull everything
#   deploy/scripts/prepull-images.sh --load     also load into the kind cluster
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
require_cmd docker
LOAD=0; [ "${1:-}" = "--load" ] && LOAD=1

# Never run two pulls at once; they only slow each other down.
while pgrep -f "docker pull" >/dev/null 2>&1; do sleep 10; done

images=("$KIND_NODE_IMAGE")
while read -r img; do [ -n "$img" ] && images+=("$img"); done < <("$DEPLOY_DIR/scripts/list-images.sh")
log "${#images[@]} images to ensure"

for img in "${images[@]}"; do
  if docker image inspect "$img" >/dev/null 2>&1; then
    log "have   $img"
  else
    log "pull   $img"
    until docker pull "$img" >/dev/null 2>&1; do warn "retrying $img"; sleep 15; done
  fi
  if [ "$LOAD" -eq 1 ] && [ "$img" != "$KIND_NODE_IMAGE" ] &&
    kind get clusters 2>/dev/null | grep -qx "$KIND_CLUSTER_NAME"; then
    kind load docker-image "$img" --name "$KIND_CLUSTER_NAME" >/dev/null 2>&1 || warn "load failed: $img"
  fi
done
log "all images present"
