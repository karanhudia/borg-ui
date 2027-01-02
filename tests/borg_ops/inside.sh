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

# The SSH user reads the shims, the sshd's files and the instructions the
# tests write: whatever umask the caller has, they are made readable.
umask 022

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
# The server's user and the SSH user pass through the work dir; the server's
# data (database, keys, licence) stays closed to the SSH user.
chmod 0711 "$WORK"
chmod 0700 "$WORK/data"

# The server runs as the user the image's entrypoint runs it as, not as this
# script's root: what it may read, write and mount is then what an install may.
as_server=()
server_user="$(id -un)"
if [ "${BORG_OPS_E2E_IN_CONTAINER:-}" = 1 ] && [ "$(id -u)" = 0 ]; then
  server_user=borg
  as_server=(gosu "$server_user")
  if ! "${as_server[@]}" true; then
    echo "✗ the server's user $server_user cannot be used in this container" >&2
    exit 1
  fi
  if ! "${as_server[@]}" test -r "$SRC/app/main.py"; then
    echo "✗ the server's user $server_user cannot read the checkout $SRC;" \
      "use a clone made with umask 022" >&2
    exit 1
  fi
  chown "$server_user" "$WORK/data" "$WORK/control"
fi
export BORG_OPS_E2E_SERVER_USER="$server_user"

# borg and borg2 shims first on the server's PATH: each runs the real binary
# with tests/borg_ops/borg_shim on PYTHONPATH, which lets a test hold a Borg
# command open or change its exit code (borg_shim/sitecustomize.py). A copy in
# the work dir, so the SSH user loads it too, whatever the checkout's modes.
cp -R "$SRC/tests/borg_ops/borg_shim" "$WORK/borg_shim"
chmod -R a+rX "$WORK/borg_shim"
for name in borg borg2; do
  real="$(command -v "$name" || true)"
  [ -n "$real" ] || continue
  cat >"$WORK/shim/$name" <<EOF
#!/bin/sh
BORG_OPS_E2E_CONTROL="$WORK/control" PYTHONPATH="$WORK/borg_shim\${PYTHONPATH:+:\$PYTHONPATH}" exec "$real" "\$@"
EOF
  chmod +x "$WORK/shim/$name"
done

# The archive mount cases need FUSE. Without it they would only report what
# the environment lacks, so a missing FUSE stops the run here, as a harness
# failure: a real mount of an empty repository as the server's user, with the
# options the server uses, then its unmount.
fuse_problem() {
  echo "✗ FUSE is not usable here: $1" >&2
  echo "  The suite needs /dev/fuse and CAP_SYS_ADMIN (run.sh passes" >&2
  echo "  --device /dev/fuse --cap-add SYS_ADMIN --security-opt apparmor=unconfined;" >&2
  echo "  the CI job sets the same container options)." >&2
  exit 1
}
check_fuse() {
  [ -c /dev/fuse ] || fuse_problem "/dev/fuse is no character device"
  local dir="$WORK/fuse-probe" log
  mkdir -p "$dir/mnt"
  [ "$(id -u)" != 0 ] || chown -R "$server_user" "$dir"
  log="$dir/mount.log"
  if ! BORG_BASE_DIR="$dir/base" BORG_UNKNOWN_UNENCRYPTED_REPO_ACCESS_IS_OK=yes \
    timeout 60 ${as_server[@]+"${as_server[@]}"} \
    sh -c 'borg init -e none "$1/repo" && borg mount -o allow_other "$1/repo" "$1/mnt"' \
    _ "$dir" >"$log" 2>&1; then
    fuse_problem "a probe mount failed: $(tail -n 3 "$log" | tr '\n' ' ')"
  fi
  if ! mountpoint -q "$dir/mnt"; then
    fuse_problem "the probe mount did not appear at $dir/mnt"
  fi
  if ! ${as_server[@]+"${as_server[@]}"} borg umount "$dir/mnt"; then
    ${as_server[@]+"${as_server[@]}"} fusermount3 -uz "$dir/mnt" || true
    fuse_problem "the probe mount could not be unmounted"
  fi
  rm -rf "$dir"
}
# In a subshell without the licence values: they are for pytest alone.
(unset BORG_UI_E2E_INSTANCE_ID BORG_UI_E2E_ENTITLEMENT; check_fuse)
echo "▶ FUSE usable (probe mount and unmount)"

server_pid=""
sshd_pid=""
finish() {
  for pid in $server_pid $sshd_pid; do
    kill "$pid" 2>/dev/null || true
    wait "$pid" 2>/dev/null || true
  done
  # It holds the imported licence; the rest of the work dir stays for a look.
  rm -f "$WORK/data/borg-ui.db"*
  if [ -n "${BORG_OPS_E2E_ARTIFACTS:-}" ]; then
    mkdir -p "$BORG_OPS_E2E_ARTIFACTS"
    cp "$WORK/backend.log" "$WORK/sshd.log" "$BORG_OPS_E2E_ARTIFACTS/" 2>/dev/null || true
  fi
}
trap finish EXIT

# The SSH target: an sshd beside the server, in this container, for the
# repositories reached over SSH. Its user, host key, authorized_keys and
# configuration live in the work dir; nothing of the machine's own SSH setup
# is read or changed. It changes the system (a user, a package, /run/sshd),
# so it is set up only where BORG_OPS_E2E_IN_CONTAINER says this is the
# suite's own container (run.sh, the CI job). Without it the SSH cases fail
# with the reason in BORG_OPS_E2E_SSH_PROBLEM.
SSH_PORT="${BORG_OPS_E2E_SSH_PORT:-2222}"
SSH_USER=borgops
setup_ssh_target() {
  if [ "${BORG_OPS_E2E_IN_CONTAINER:-}" != 1 ]; then
    ssh_problem="the SSH target is set up only in the suite's container (run.sh or the CI job)"
    return
  fi
  if [ "$(id -u)" != 0 ]; then
    ssh_problem="setting up the SSH target needs root in the container"
    return
  fi
  if [ ! -x /usr/sbin/sshd ]; then
    echo "▶ installing openssh-server" >&2
    if ! { apt-get update -qq && DEBIAN_FRONTEND=noninteractive \
      apt-get install -y -qq --no-install-recommends openssh-server; } >"$WORK/apt.log" 2>&1; then
      ssh_problem="installing openssh-server failed (see $WORK/apt.log)"
      return
    fi
  fi
  local dir="$WORK/sshd" remote="$WORK/remote"
  mkdir -p "$dir" /run/sshd
  # Its home is in the work dir, so Borg's config, cache and security dirs
  # on the remote side go with the run. "*": no password, but not locked.
  if ! id "$SSH_USER" >/dev/null 2>&1; then
    useradd -M -d "$remote" -s /bin/bash -p '*' "$SSH_USER" || {
      ssh_problem="creating the SSH user failed"
      return
    }
  fi
  install -d -o "$SSH_USER" -g "$SSH_USER" -m 0755 "$remote" "$remote/repos"
  # The remote Borg is shimmed too, and writes its markers in a directory of
  # its own: the instructions and the server side's markers stay root's.
  install -d -o "$SSH_USER" -g "$SSH_USER" -m 0755 "$WORK/control/serve"
  ssh-keygen -q -t ed25519 -N '' -C borg-ops-e2e-host -f "$dir/host_ed25519" || {
    ssh_problem="generating the sshd host key failed"
    return
  }
  install -m 0644 /dev/null "$dir/authorized_keys"
  cat >"$dir/sshd_config" <<EOF
ListenAddress 127.0.0.1
Port $SSH_PORT
HostKey $dir/host_ed25519
PidFile $dir/sshd.pid
AuthorizedKeysFile $dir/authorized_keys
# The work dir lies under /tmp, which no path check accepts.
StrictModes no
AllowUsers $SSH_USER
PermitRootLogin no
PubkeyAuthentication yes
PasswordAuthentication no
KbdInteractiveAuthentication no
UsePAM no
X11Forwarding no
AllowTcpForwarding no
PermitTTY no
# The remote Borg runs through the same shims as the server's.
SetEnv PATH=$WORK/shim:/usr/local/bin:/usr/bin:/bin
AcceptEnv BORG_OPS_E2E_INSTRUCTION
EOF
  # Something else on the port would answer the readiness probe below.
  if (exec 3<>"/dev/tcp/127.0.0.1/$SSH_PORT") 2>/dev/null; then
    ssh_problem="port 127.0.0.1:$SSH_PORT is already in use (BORG_OPS_E2E_SSH_PORT)"
    return
  fi
  /usr/sbin/sshd -D -e -f "$dir/sshd_config" >"$WORK/sshd.log" 2>&1 &
  sshd_pid=$!
  for _ in $(seq 1 50); do
    if ! kill -0 "$sshd_pid" 2>/dev/null; then
      sshd_pid=""
      ssh_problem="sshd exited during start-up: $(tail -n 3 "$WORK/sshd.log" | tr '\n' ' ')"
      return
    fi
    if (exec 3<>"/dev/tcp/127.0.0.1/$SSH_PORT") 2>/dev/null; then
      export BORG_OPS_E2E_SSH_HOST=127.0.0.1
      export BORG_OPS_E2E_SSH_PORT="$SSH_PORT"
      export BORG_OPS_E2E_SSH_USER="$SSH_USER"
      export BORG_OPS_E2E_SSH_AUTHORIZED_KEYS="$dir/authorized_keys"
      export BORG_OPS_E2E_SSH_ROOT="$remote/repos"
      return
    fi
    sleep 0.1
  done
  ssh_problem="sshd did not listen on 127.0.0.1:$SSH_PORT within 5 s"
}
ssh_problem=""
setup_ssh_target
if [ -n "$ssh_problem" ]; then
  export BORG_OPS_E2E_SSH_PROBLEM="$ssh_problem"
  echo "▶ no SSH target: $ssh_problem"
else
  echo "▶ sshd for the SSH cases on 127.0.0.1:$SSH_PORT, user $SSH_USER"
fi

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

echo "▶ starting Borg UI on $BORG_OPS_E2E_URL as $server_user (work dir $WORK)"
# The licence values are for pytest alone: the server, and the Borg and hook
# processes it starts, never have them in their environment. Redis is the
# one named by REDIS_HOST and REDIS_PORT, never an inherited REDIS_URL.
env -u BORG_UI_E2E_INSTANCE_ID -u BORG_UI_E2E_ENTITLEMENT -u REDIS_URL \
  PATH="$WORK/shim:$PATH" \
  DATA_DIR="$WORK/data" \
  DATABASE_URL="sqlite:///$BORG_OPS_E2E_DATABASE" \
  SECRET_KEY="borg-ops-e2e-secret-key" \
  INITIAL_ADMIN_PASSWORD="borg-ops-admin" \
  REDIS_HOST="${REDIS_HOST:-localhost}" \
  REDIS_PORT="${REDIS_PORT:-6379}" \
  ACTIVATION_SERVICE_URL="" \
  ENABLE_STARTUP_LICENSE_SYNC=false \
  ERROR_REPORTING_ENABLED=false \
  PYTHONDONTWRITEBYTECODE=1 \
  ${as_server[@]+"${as_server[@]}"} \
  python3 -m uvicorn app.main:app --host 127.0.0.1 --port "$PORT" \
  >"$WORK/backend.log" 2>&1 &
server_pid=$!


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
