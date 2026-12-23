#!/bin/bash
set -e

# Default values
PUID=${PUID:-1001}
PGID=${PGID:-1001}

echo "[$(date)] Borg UI Entrypoint"
echo "[$(date)] PUID: $PUID | PGID: $PGID"

# Get current borg user UID/GID
CURRENT_PUID=$(id -u borg)
CURRENT_PGID=$(id -g borg)

# Check if UID/GID needs to be changed
if [ "$PUID" != "$CURRENT_PUID" ] || [ "$PGID" != "$CURRENT_PGID" ]; then
    echo "[$(date)] Updating borg user UID:GID from ${CURRENT_PUID}:${CURRENT_PGID} to ${PUID}:${PGID}"

    # Change group ID if needed
    if [ "$PGID" != "$CURRENT_PGID" ]; then
        groupmod -o -g "$PGID" borg
    fi

    # Change user ID if needed
    if [ "$PUID" != "$CURRENT_PUID" ]; then
        usermod -o -u "$PUID" borg
    fi

    # Update ownership of key directories
    echo "[$(date)] Updating ownership of /data, /backups, /home/borg..."
    chown -R borg:borg /data /backups /home/borg /var/log/borg /etc/borg 2>/dev/null || true

    # Re-add borg user to fuse group after UID/GID change
    # This is needed for SSHFS mounting in remote-to-remote backups
    if getent group fuse > /dev/null 2>&1; then
        usermod -a -G fuse borg 2>/dev/null || true
        echo "[$(date)] Re-added borg user to fuse group for SSHFS support"
    fi

    echo "[$(date)] UID/GID update complete"
else
    echo "[$(date)] UID/GID already correct, skipping update"

    # Ensure borg user is in fuse group (even when UID/GID hasn't changed)
    if getent group fuse > /dev/null 2>&1; then
        usermod -a -G fuse borg 2>/dev/null || true
        echo "[$(date)] Ensured borg user is in fuse group for SSHFS support"
    fi
fi

# Setup Borg cache directory to persist across container restarts.
# Borg defaults to $HOME/.cache/borg, but we keep the path explicit so it
# matches the documented Docker volume even when HOME changes.
BORG_CACHE_DIR=${BORG_CACHE_DIR:-/home/borg/.cache/borg}
export BORG_CACHE_DIR

echo "[$(date)] Setting up Borg cache directory at ${BORG_CACHE_DIR}..."
mkdir -p "$BORG_CACHE_DIR"
if ! chown -R borg:borg "$BORG_CACHE_DIR" 2>/dev/null; then
    echo "[$(date)] Warning: Could not change ownership of Borg cache directory; continuing with existing permissions"
fi
if ! chmod 700 "$BORG_CACHE_DIR" 2>/dev/null; then
    echo "[$(date)] Warning: Could not chmod Borg cache directory; continuing with existing permissions"
fi
echo "[$(date)] Borg cache directory setup complete"

# Setup SSH home directory to persist across container updates.
# Plain ssh commands in pre/post-backup hooks use ~/.ssh/known_hosts by default.
# Exported: app.config reads SSH_HOME_DIR as the directory the system key is
# deployed to (deploy_ssh_key.py, key deletion cleanup). Without it the app
# falls back to $DATA_DIR/ssh_keys, which is the same directory here unless
# the user bind-mounted /home/borg/.ssh.
export SSH_HOME_DIR=/home/borg/.ssh
PERSISTENT_SSH_DIR=/data/ssh_keys

is_mountpoint() {
    local path="$1"

    if command -v mountpoint >/dev/null 2>&1; then
        mountpoint -q "$path"
        return $?
    fi

    if [ -r /proc/self/mountinfo ]; then
        awk -v path="$path" '$5 == path { found = 1 } END { exit found ? 0 : 1 }' /proc/self/mountinfo
        return $?
    fi

    return 1
}

echo "[$(date)] Setting up persistent SSH directory at ${PERSISTENT_SSH_DIR}..."
mkdir -p "$PERSISTENT_SSH_DIR"

SSH_HOME_IS_MOUNT=false
if [ -d "$SSH_HOME_DIR" ] && [ ! -L "$SSH_HOME_DIR" ]; then
    if is_mountpoint "$SSH_HOME_DIR"; then
        SSH_HOME_IS_MOUNT=true
        echo "[$(date)] Detected mounted SSH directory at ${SSH_HOME_DIR}; preserving mounted SSH directory"
    fi

    if [ "$SSH_HOME_IS_MOUNT" != "true" ] && [ "$(ls -A "$SSH_HOME_DIR" 2>/dev/null)" ]; then
        echo "[$(date)] Migrating existing SSH files to persistent storage..."
        cp -a "$SSH_HOME_DIR"/. "$PERSISTENT_SSH_DIR"/
    fi

    if [ "$SSH_HOME_IS_MOUNT" = "true" ]; then
        echo "[$(date)] Preserving mounted SSH directory at ${SSH_HOME_DIR}; not replacing it with a symlink"
    else
        rm -rf "$SSH_HOME_DIR"
    fi
fi

if [ "$SSH_HOME_IS_MOUNT" != "true" ]; then
    ln -sfn "$PERSISTENT_SSH_DIR" "$SSH_HOME_DIR"
fi

if ! chown -R borg:borg "$PERSISTENT_SSH_DIR" 2>/dev/null; then
    echo "[$(date)] Warning: Could not change ownership of persistent SSH directory; continuing with existing permissions"
fi
if ! chmod 700 "$PERSISTENT_SSH_DIR" 2>/dev/null; then
    echo "[$(date)] Warning: Could not chmod persistent SSH directory; continuing with existing permissions"
fi
chmod 600 "$PERSISTENT_SSH_DIR"/id_* 2>/dev/null || true
chmod 644 "$PERSISTENT_SSH_DIR"/*.pub "$PERSISTENT_SSH_DIR"/known_hosts 2>/dev/null || true
echo "[$(date)] Persistent SSH directory setup complete"

# Setup SSH key symlink for root user (when PUID=0)
# When borg user runs as root (UID 0), SSH looks for keys in /root/.ssh
# but we deploy them to /home/borg/.ssh. Create symlink to handle this.
if [ "$PUID" = "0" ]; then
    echo "[$(date)] PUID is 0 (root), creating symlink /root/.ssh -> /home/borg/.ssh"
    # Remove existing /root/.ssh if it's a directory or symlink
    if [ -L /root/.ssh ]; then
        rm /root/.ssh
        echo "[$(date)] Removed existing /root/.ssh symlink"
    elif [ -d /root/.ssh ] && [ ! -L /root/.ssh ]; then
        # If it's a real directory, back it up before removing
        if [ "$(ls -A /root/.ssh 2>/dev/null)" ]; then
            echo "[$(date)] Backing up existing /root/.ssh to /root/.ssh.backup"
            mv /root/.ssh /root/.ssh.backup
        else
            rm -rf /root/.ssh
        fi
    fi
    # Create symlink
    ln -sf /home/borg/.ssh /root/.ssh
    echo "[$(date)] Created symlink /root/.ssh -> /home/borg/.ssh"
fi

# Setup Docker socket access if mounted
if [ -S /var/run/docker.sock ]; then
    DOCKER_SOCK_GID=$(stat -c '%g' /var/run/docker.sock)
    echo "[$(date)] Docker socket detected (GID: ${DOCKER_SOCK_GID})"

    # Check if docker group exists
    if getent group docker > /dev/null 2>&1; then
        # Docker group exists, update its GID if needed
        CURRENT_DOCKER_GID=$(getent group docker | cut -d: -f3)
        if [ "$CURRENT_DOCKER_GID" != "$DOCKER_SOCK_GID" ]; then
            groupmod -o -g "${DOCKER_SOCK_GID}" docker
            echo "[$(date)] Updated docker group GID from ${CURRENT_DOCKER_GID} to ${DOCKER_SOCK_GID}"
        else
            echo "[$(date)] Docker group already has correct GID ${DOCKER_SOCK_GID}"
        fi
        # Add borg user to docker group
        usermod -a -G docker borg
        echo "[$(date)] Added borg user to docker group - docker commands will work in scripts"
    else
        # Docker group doesn't exist, try to create it
        # Use -o flag to allow duplicate GID (in case another group has this GID)
        if groupadd -o -g "${DOCKER_SOCK_GID}" docker 2>/dev/null; then
            echo "[$(date)] Created docker group with GID ${DOCKER_SOCK_GID}"
            # Add borg user to docker group
            usermod -a -G docker borg
            echo "[$(date)] Added borg user to docker group - docker commands will work in scripts"
        else
            # Group creation failed, likely because GID is taken by another group
            # Find the group that has this GID and add borg to it
            EXISTING_GROUP=$(getent group "${DOCKER_SOCK_GID}" | cut -d: -f1)
            if [ -n "$EXISTING_GROUP" ]; then
                echo "[$(date)] GID ${DOCKER_SOCK_GID} already used by group '${EXISTING_GROUP}', adding borg to it"
                usermod -a -G "${EXISTING_GROUP}" borg
                echo "[$(date)] Added borg user to ${EXISTING_GROUP} group - docker commands will work in scripts"
            else
                echo "[$(date)] Warning: Could not create docker group or find existing group with GID ${DOCKER_SOCK_GID}"
            fi
        fi
    fi
else
    echo "[$(date)] Docker socket not mounted, skipping docker group setup"
fi

# "This machine": the host folder its snapshots go to, outside the Borg UI data
# volume so removing the volume does not take the snapshots with it. The host
# root is the first LOCAL_MOUNT_POINTS entry that looks like a Linux root (the
# same rule the app uses); entries are comma-separated and may contain spaces.
HOST_ROOT=""
OLD_IFS="$IFS"
IFS=','
for mount in ${LOCAL_MOUNT_POINTS:-/local}; do
    mount="$(echo "$mount" | sed 's/^ *//; s/ *$//')"
    if [ -n "$mount" ] && [ "$mount" != "/" ] && [ -f "$mount/etc/os-release" ]; then
        HOST_ROOT="$mount"
        break
    fi
done
IFS="$OLD_IFS"
if [ -n "$HOST_ROOT" ]; then
    # borg-ui holds the snapshots; borg-ui-restored takes root's files that a
    # restore could not put back in place.
    for dir in borg-ui borg-ui-restored; do
        if mkdir -p "$HOST_ROOT/var/backups/$dir" 2>/dev/null \
            && chown "$PUID:$PGID" "$HOST_ROOT/var/backups/$dir" 2>/dev/null \
            && chmod 700 "$HOST_ROOT/var/backups/$dir" 2>/dev/null; then
            echo "[$(date)] Folder ready at $HOST_ROOT/var/backups/$dir"
        else
            echo "[$(date)] WARNING: could not prepare $HOST_ROOT/var/backups/$dir"
        fi
    done
fi

# Let This machine backups read every host file when the container may grant
# it (compose `cap_add: DAC_READ_SEARCH`). Proven by reading, as the app user
# through the read-all interpreter, a root-only file on the host itself
# (/etc/shadow): a capability that only works inside the container, under a
# remapped user namespace or a nosuid mount, does not count. A stale marker
# from an earlier start is dropped first, because the bounding set can change
# between starts and the borg wrapper must never pick an interpreter that
# cannot run.
mkdir -p /run/borg-ui
rm -f /run/borg-ui/read-all
if [ -x /opt/borg1-read/bin/python3 ] && [ -n "$HOST_ROOT" ] && [ -f "$HOST_ROOT/etc/shadow" ]; then
    PROBE_FILE="$HOST_ROOT/etc/shadow"
    read_probe() {
        if [ "$PUID" = "0" ]; then
            /opt/borg1-read/bin/python3 -I -c "open('$PROBE_FILE','rb').read(1)"
        else
            gosu borg /opt/borg1-read/bin/python3 -I -c "open('$PROBE_FILE','rb').read(1)"
        fi
    }
    if read_probe 2>/dev/null; then
        touch /run/borg-ui/read-all
        echo "[$(date)] This machine backups can read every host file (DAC_READ_SEARCH)"
    else
        echo "[$(date)] This machine backups read host files as the app user only. Add cap_add: [DAC_READ_SEARCH] to protect the whole machine."
    fi
fi

# Bring the database up to date BEFORE anything reads it -- deploy_ssh_key below
# reads the SSH keys from it. On a first migration into an empty Postgres the
# tables do not exist until this runs, so reading keys first fails with
# "relation ssh_keys does not exist" and no key is deployed until the next boot.
#
# Runs once here, not inside the app: gunicorn forks workers that would each run
# it and race over the same database. As the user that will own the database
# afterwards (an upgrade may replace the file; one written by root would be
# unwritable for the app), mirroring the PUID=0 branch used to start the server.
#
# A failure here stops the boot on purpose -- serving from a database in an
# unknown state is worse than not starting.
# The database is created in DATA_DIR as the borg user. A bind mount Docker
# created for a fresh install is root-owned, and the ownership update above runs
# only when PUID/PGID change, so the database could not be created ("unable to
# open database file", dashboard 827fb9588a967d8c).
DATA_DIR=${DATA_DIR:-/data}
mkdir -p "$DATA_DIR"
if [ "$PUID" != "0" ] && ! gosu borg test -w "$DATA_DIR"; then
    echo "[$(date)] $DATA_DIR is not writable by borg (${PUID}:${PGID}); taking ownership of it"
    chown borg:borg "$DATA_DIR" 2>/dev/null || true
    if ! gosu borg test -w "$DATA_DIR"; then
        echo "[$(date)] ERROR: $DATA_DIR is not writable by ${PUID}:${PGID}. On the host, run chown ${PUID}:${PGID} on the folder mounted at $DATA_DIR, or set PUID/PGID to its owner."
        exit 1
    fi
fi

echo "[$(date)] Checking database..."
if [ "$PUID" = "0" ]; then
    DB_UPGRADE_CMD="python3 -m app.database.db_upgrade"
else
    DB_UPGRADE_CMD="gosu borg python3 -m app.database.db_upgrade"
fi
if ! $DB_UPGRADE_CMD; then
    echo "[$(date)] ERROR: database upgrade failed -- refusing to start"
    exit 1
fi

# Deploy SSH keys from database to filesystem (now populated by the upgrade above)
echo "[$(date)] Deploying SSH keys..."
python3 /app/app/scripts/deploy_ssh_key.py || echo "[$(date)] Warning: SSH key deployment failed"

# Setup Borg keyfiles directory to persist across container restarts
# Borg stores keyfiles at ~/.config/borg/keys/ by default, but this is not persistent
# We symlink it to /data/borg_keys/ which is mounted as a Docker volume
echo "[$(date)] Setting up Borg keyfiles directory..."
mkdir -p /data/borg_keys
mkdir -p /home/borg/.config/borg

# If .config/borg/keys exists as a real directory, migrate keys to persistent storage
if [ -d /home/borg/.config/borg/keys ] && [ ! -L /home/borg/.config/borg/keys ]; then
    echo "[$(date)] Migrating existing keyfiles to persistent storage..."
    cp -a /home/borg/.config/borg/keys/* /data/borg_keys/ 2>/dev/null || true
    rm -rf /home/borg/.config/borg/keys
fi

# Create symlink to persistent storage
if [ ! -L /home/borg/.config/borg/keys ]; then
    ln -sf /data/borg_keys /home/borg/.config/borg/keys
    echo "[$(date)] Created symlink /home/borg/.config/borg/keys -> /data/borg_keys"
fi

# Set proper permissions
if ! chown -R borg:borg /data/borg_keys /home/borg/.config/borg 2>/dev/null; then
    echo "[$(date)] Warning: Could not change ownership of Borg key directories; continuing with existing permissions"
fi
if ! chmod 700 /data/borg_keys 2>/dev/null; then
    echo "[$(date)] Warning: Could not chmod /data/borg_keys; continuing with existing permissions"
fi
chmod 600 /data/borg_keys/* 2>/dev/null || true
echo "[$(date)] Borg keyfiles directory setup complete"

# Preserve supplementary groups added via --group-add
# gosu reinitializes the process's supplementary groups from /etc/group when
# switching to borg — it does NOT inherit the current (root) process's groups.
# Any GID passed via `docker run --group-add` is available to root here but
# will be silently dropped by gosu unless borg is a member of that group in
# /etc/group. We fix this by iterating over all current supplementary GIDs,
# creating a group entry for any that are missing, and adding borg to them.
BORG_GIDS_CURRENT=$(id -G borg)
for GID in $(id -G); do
    # Skip if borg is already a member of this GID
    if echo "$BORG_GIDS_CURRENT" | tr ' ' '\n' | grep -q "^${GID}$"; then
        continue
    fi

    GROUP_NAME=$(getent group "$GID" | cut -d: -f1)
    if [ -z "$GROUP_NAME" ]; then
        # GID not in /etc/group (e.g. a host group like www-data, postgres).
        # Create a placeholder group so gosu can pass it through.
        GROUP_NAME="extgroup${GID}"
        groupadd -o -g "$GID" "$GROUP_NAME" 2>/dev/null || true
        GROUP_NAME=$(getent group "$GID" | cut -d: -f1)
    fi

    if [ -n "$GROUP_NAME" ]; then
        usermod -a -G "$GROUP_NAME" borg 2>/dev/null || true
        echo "[$(date)] Preserved supplementary group '${GROUP_NAME}' (GID: ${GID}) for borg (--group-add)"
    fi
done

cd /app

# Switch to borg user and start the application
echo "[$(date)] Starting Borg UI as user borg (${PUID}:${PGID})..."
PORT=${PORT:-8081}

# Start package installation in background (non-blocking)
# This runs after a delay to ensure API is ready
(
    sleep 5  # Give the API time to fully start
    echo "[$(date)] Starting package installation jobs..."
    python3 /app/app/scripts/startup_packages.py || echo "[$(date)] Warning: Package startup failed"
) &

# Note: Access logs disabled (/dev/null) because FastAPI middleware already logs all requests
# with structured logging. This prevents duplicate log entries.
#
# Development reload mode still needs the full entrypoint setup above. Keep the
# process launch switch here so dev and prod share the same runtime prep.
if [ "${ENABLE_RELOAD:-false}" = "true" ]; then
    echo "[$(date)] ENABLE_RELOAD=true, starting uvicorn with auto-reload..."
    exec python -m uvicorn app.main:app \
        --reload \
        --reload-dir /app/app \
        --host 0.0.0.0 \
        --port "${PORT}" \
        --no-proxy-headers \
        --no-access-log
fi
#
# When PUID=0, the borg user's UID has been changed to 0 (root). gosu is a privilege-reduction
# tool designed to DROP root privileges — using it to switch to a user that is also UID=0 causes
# gunicorn workers to fail intermittently. Bypass gosu and run gunicorn directly as root instead.
if [ "$PUID" = "0" ]; then
    echo "[$(date)] Running as root (PUID=0), starting gunicorn directly without gosu..."
    exec gunicorn app.main:app \
        --bind 0.0.0.0:${PORT} \
        --workers 1 \
        --worker-class app.gunicorn_worker.BorgUIWorker \
        --timeout 0 \
        --graceful-timeout 30 \
        --worker-tmp-dir /dev/shm \
        --access-logfile /dev/null \
        --error-logfile -
else
    exec gosu borg gunicorn app.main:app \
        --bind 0.0.0.0:${PORT} \
        --workers 1 \
        --worker-class app.gunicorn_worker.BorgUIWorker \
        --timeout 0 \
        --graceful-timeout 30 \
        --worker-tmp-dir /dev/shm \
        --access-logfile /dev/null \
        --error-logfile -
fi
