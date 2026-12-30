#!/usr/bin/env bash
#
# Run the Borg operations suite locally, in the runtime base image the way the
# CI smoke jobs run: one container with the server and the tests, one Redis
# beside it. Needs only Docker; the checkout is mounted read-only.
#
#   tests/borg_ops/run.sh                 # both Borg majors, every case
#   tests/borg_ops/run.sh 1               # Borg 1 only
#   tests/borg_ops/run.sh 2 -k cancel     # Borg 2, the cases whose name has "cancel"
#
# Leading 1 / 2 select Borg majors (both by default); everything after them
# goes to pytest. Borg 2 is a Pro feature: its cases run when
# BORG_UI_E2E_INSTANCE_ID and BORG_UI_E2E_ENTITLEMENT are set (see README),
# and are reported as skipped otherwise.
#
#   BORG_OPS_E2E_IMAGE=<image>   another image (default: the runtime base the
#                                Dockerfile pins)
#   BORG_OPS_E2E_ARTIFACTS=<dir> keep the backend log there
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/../.."
ROOT="$(pwd)"

if ! docker info >/dev/null 2>&1; then
  echo "✗ docker is not available — start Docker and retry" >&2
  exit 1
fi

IMAGE="${BORG_OPS_E2E_IMAGE:-docker.io/ainullcode/borg-ui-runtime-base:$(bash docker/runtime-base-tag.sh)}"
id="borgops-e2e-$$"

cleanup() {
  # -v: the Redis image declares a volume, and rm -f would leave it behind.
  docker rm -fv "$id" "$id-redis" >/dev/null 2>&1 || true
  docker network rm "$id" >/dev/null 2>&1 || true
}
trap cleanup EXIT

docker network create "$id" >/dev/null
docker run -d --rm --name "$id-redis" --network "$id" redis:7-alpine >/dev/null

artifacts=()
if [ -n "${BORG_OPS_E2E_ARTIFACTS:-}" ]; then
  mkdir -p "$BORG_OPS_E2E_ARTIFACTS"
  artifacts=(-v "$(cd "$BORG_OPS_E2E_ARTIFACTS" && pwd):/artifacts" -e BORG_OPS_E2E_ARTIFACTS=/artifacts)
fi

# The licence variables are passed by name, so their values never appear on a
# command line. FUSE for the archive mounts: the narrow rights the
# installation docs name instead of --privileged.
docker run --rm --name "$id" --network "$id" \
  --device /dev/fuse --cap-add SYS_ADMIN --security-opt apparmor=unconfined \
  -v "$ROOT:/src:ro" \
  -v borgops-e2e-pip-cache:/root/.cache/pip \
  -e REDIS_HOST="$id-redis" \
  -e BORG_OPS_E2E_IN_CONTAINER=1 \
  -e BORG_UI_E2E_INSTANCE_ID \
  -e BORG_UI_E2E_ENTITLEMENT \
  ${artifacts[@]+"${artifacts[@]}"} \
  --entrypoint bash "$IMAGE" /src/tests/borg_ops/inside.sh "$@"
