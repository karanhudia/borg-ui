#!/usr/bin/env bash
#
# Start a Borg UI server and run the Borg operations suite against it, inside
# the runtime base image (or any machine with borg, the app's requirements and
# a Redis). run.sh calls this in a container; a CI job that already runs in
# the image calls it directly.
#
#   tests/borg_ops/inside.sh [1|2]... [pytest arguments]
#
# Environment:
#   REDIS_HOST, REDIS_PORT           Redis for the server (default localhost:6379)
#   BORG_UI_E2E_INSTANCE_ID          licence instance id   } both set: the Borg 2
#   BORG_UI_E2E_ENTITLEMENT          entitlement document  } cases run (README)
#   BORG_OPS_E2E_SKIP_PIP=1          the requirements are installed already
#   BORG_OPS_E2E_ARTIFACTS=<dir>     copy the backend log there at the end
#
# The server runs offline: no activation service, no start-up licence sync,
# so it never asks the licence server for a trial.
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$SRC"

majors=()
while [ "$#" -gt 0 ]; do
  case "$1" in
    1|2) majors+=("$1"); shift ;;
    *) break ;;
  esac
done
[ "${#majors[@]}" -gt 0 ] || majors=(1 2)

# The shell this runs from may export a passphrase or a repository for its
# own Borg use; neither belongs to the server or to the suite.
unset BORG_PASSPHRASE BORG_REPO

if [ -z "${BORG_OPS_E2E_SKIP_PIP:-}" ]; then
  echo "▶ installing requirements-dev.txt"
  python3 -m pip install -q --root-user-action=ignore -r requirements-dev.txt
fi

WORK="$(mktemp -d /tmp/borg-ops-e2e.XXXXXX)"
mkdir -p "$WORK/data" "$WORK/control" "$WORK/shim" "$WORK/scratch"

# borg and borg2 shims first on the server's PATH: each runs the real binary
# with tests/borg_ops/borg_shim on PYTHONPATH, which lets a test hold a Borg
# command open or change its exit code (borg_shim/sitecustomize.py).
for name in borg borg2; do
  real="$(command -v "$name" || true)"
  [ -n "$real" ] || continue
  cat >"$WORK/shim/$name" <<EOF
#!/bin/sh
BORG_OPS_E2E_CONTROL="$WORK/control" PYTHONPATH="$SRC/tests/borg_ops/borg_shim\${PYTHONPATH:+:\$PYTHONPATH}" exec "$real" "\$@"
EOF
  chmod +x "$WORK/shim/$name"
done

PORT="${BORG_OPS_E2E_PORT:-8082}"
export BORG_OPS_E2E_URL="http://127.0.0.1:$PORT"
export BORG_OPS_E2E_DATABASE="$WORK/data/borg-ui.db"
export BORG_OPS_E2E_CONTROL="$WORK/control"
export BORG_OPS_E2E_SCRATCH="$WORK/scratch"

# A server that already answers there would take the suite's requests while
# the one started here fails to bind.
if curl -sS --max-time 5 -o /dev/null "$BORG_OPS_E2E_URL/" 2>/dev/null; then
  echo "✗ something already listens on $BORG_OPS_E2E_URL; set BORG_OPS_E2E_PORT" >&2
  exit 1
fi

echo "▶ starting Borg UI on $BORG_OPS_E2E_URL (work dir $WORK)"
# The licence values are for pytest alone: the server, and the Borg and hook
# processes it starts, never have them in their environment. Redis is the
# one named by REDIS_HOST and REDIS_PORT, never an inherited REDIS_URL.
env -u BORG_UI_E2E_INSTANCE_ID -u BORG_UI_E2E_ENTITLEMENT -u REDIS_URL \
  PATH="$WORK/shim:$PATH" \
  DATA_DIR="$WORK/data" \
  DATABASE_URL="sqlite:///$BORG_OPS_E2E_DATABASE" \
  SECRET_KEY="borg-ops-e2e-secret-key" \
  INITIAL_ADMIN_PASSWORD="admin123" \
  REDIS_HOST="${REDIS_HOST:-localhost}" \
  REDIS_PORT="${REDIS_PORT:-6379}" \
  ACTIVATION_SERVICE_URL="" \
  ENABLE_STARTUP_LICENSE_SYNC=false \
  ERROR_REPORTING_ENABLED=false \
  PYTHONDONTWRITEBYTECODE=1 \
  python3 -m uvicorn app.main:app --host 127.0.0.1 --port "$PORT" \
  >"$WORK/backend.log" 2>&1 &
server_pid=$!

finish() {
  kill "$server_pid" 2>/dev/null || true
  wait "$server_pid" 2>/dev/null || true
  # It holds the imported licence; the rest of the work dir stays for a look.
  rm -f "$BORG_OPS_E2E_DATABASE"*
  if [ -n "${BORG_OPS_E2E_ARTIFACTS:-}" ]; then
    mkdir -p "$BORG_OPS_E2E_ARTIFACTS"
    cp "$WORK/backend.log" "$BORG_OPS_E2E_ARTIFACTS/" 2>/dev/null || true
  fi
}
trap finish EXIT

for _ in $(seq 1 90); do
  if curl -fsS --max-time 5 "$BORG_OPS_E2E_URL/api/docs" >/dev/null 2>&1; then
    break
  fi
  if ! kill -0 "$server_pid" 2>/dev/null; then
    echo "✗ the server exited during start-up:" >&2
    tail -n 50 "$WORK/backend.log" >&2
    exit 1
  fi
  sleep 1
done
if ! kill -0 "$server_pid" 2>/dev/null ||
  ! curl -fsS --max-time 5 "$BORG_OPS_E2E_URL/api/docs" >/dev/null; then
  echo "✗ the server did not come up within 90 s" >&2
  tail -n 50 "$WORK/backend.log" >&2
  exit 1
fi

major_args=()
for m in "${majors[@]}"; do major_args+=(--borg-major "$m"); done

rc=0
PYTHONDONTWRITEBYTECODE=1 python3 -m pytest tests/borg_ops \
  --confcutdir=tests/borg_ops -p no:cacheprovider \
  -p no:asyncio -W ignore::pytest.PytestConfigWarning \
  -o addopts="" -v -rfEs \
  "${major_args[@]}" "$@" || rc=$?
exit "$rc"
