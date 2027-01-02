---
title: Installation
nav_order: 2
description: "Install Borg UI with Docker, or directly on a Debian, Ubuntu or openSUSE host"
---

# Installation

There are two supported ways to install Borg UI:

- **[Docker](#option-1-no-redis-simple)** is the recommended path. It is the
  fastest to set up, and it is what most installs run.
- **[Directly on a Linux host](#install-without-docker)**, with no container
  layer, for bare metal, a VM (KVM, Proxmox, or any hypervisor), or an LXC
  container. Debian, Ubuntu and openSUSE.

The rest of this page covers Docker first. Jump to
[Install without Docker](#install-without-docker) for the native installer.

## Docker

Use Docker Compose unless you only need a quick local test.

Pick one Compose workflow:

- [No Redis](#option-1-no-redis-simple): simplest setup. Uses in-memory archive cache.
- [With Redis](#option-2-with-redis-recommended): recommended for normal installs.
- [External Redis](#option-3-external-redis): use Redis from another host, stack, or managed service.

For Portainer, Unraid, or Easypanel, use the same settings and see the platform notes below.

## Option 1: No Redis (Simple)

Use this for small installs or occasional archive browsing. Backups and restores work normally. Archive browsing cache is kept in memory and is lost when the app restarts.

Create `docker-compose.yml`:

```yaml
services:
  app:
    image: ainullcode/borg-ui:latest
    container_name: borg-web-ui
    restart: unless-stopped
    ports:
      - "${PORT:-8081}:${PORT:-8081}"
    volumes:
      - borg_data:/data
      - borg_cache:/home/borg/.cache/borg
      - /etc/localtime:/etc/localtime:ro
      - ${LOCAL_STORAGE_PATH:-/home/youruser}:/local:rw
    environment:
      - PORT=${PORT:-8081}
      - PUID=${PUID:-1001}
      - PGID=${PGID:-1001}
      - TZ=${TZ:-UTC}
      - LOCAL_MOUNT_POINTS=${LOCAL_MOUNT_POINTS:-/local}
      - REDIS_HOST=disabled

volumes:
  borg_data:
  borg_cache:
```

## Option 2: With Redis (Recommended)

Use this for normal deployments. Redis makes repeated archive browsing faster and keeps cache across app container restarts.

Create `docker-compose.yml`:

```yaml
services:
  app:
    image: ainullcode/borg-ui:latest
    container_name: borg-web-ui
    restart: unless-stopped
    ports:
      - "${PORT:-8081}:${PORT:-8081}"
    volumes:
      - borg_data:/data
      - borg_cache:/home/borg/.cache/borg
      - /etc/localtime:/etc/localtime:ro
      - ${LOCAL_STORAGE_PATH:-/home/youruser}:/local:rw
    environment:
      - PORT=${PORT:-8081}
      - PUID=${PUID:-1001}
      - PGID=${PGID:-1001}
      - TZ=${TZ:-UTC}
      - LOCAL_MOUNT_POINTS=${LOCAL_MOUNT_POINTS:-/local}
      - REDIS_HOST=redis
      - REDIS_PORT=6379
      - REDIS_DB=0
    depends_on:
      redis:
        condition: service_healthy

  redis:
    image: redis:7-alpine
    container_name: borg-redis
    restart: unless-stopped
    command: >
      redis-server
      --maxmemory 2gb
      --maxmemory-policy allkeys-lru
      --save ""
      --appendonly no
    healthcheck:
      test: ["CMD", "redis-cli", "ping"]
      interval: 10s
      timeout: 3s
      retries: 3

volumes:
  borg_data:
  borg_cache:
```

## Option 3: External Redis

Use this when Redis already runs somewhere else.

Create `docker-compose.yml` on the Borg UI host:

```yaml
services:
  app:
    image: ainullcode/borg-ui:latest
    container_name: borg-web-ui
    restart: unless-stopped
    ports:
      - "${PORT:-8081}:${PORT:-8081}"
    volumes:
      - borg_data:/data
      - borg_cache:/home/borg/.cache/borg
      - /etc/localtime:/etc/localtime:ro
      - ${LOCAL_STORAGE_PATH:-/home/youruser}:/local:rw
    environment:
      - PORT=${PORT:-8081}
      - PUID=${PUID:-1001}
      - PGID=${PGID:-1001}
      - TZ=${TZ:-UTC}
      - LOCAL_MOUNT_POINTS=${LOCAL_MOUNT_POINTS:-/local}
      - REDIS_URL=redis://redis.example.com:6379/0
      - REDIS_HOST=disabled

volumes:
  borg_data:
  borg_cache:
```

Replace `redis.example.com` with your Redis host.

Examples:

```text
redis://redis.example.com:6379/0
redis://:password@redis.example.com:6379/0
rediss://:password@redis.example.com:6379/0
unix:///run/redis/redis.sock?db=0
unix:///run/redis/redis.sock?db=0&password=password
```

`REDIS_URL` takes precedence over `REDIS_HOST`. Keeping `REDIS_HOST=disabled` prevents Borg UI from trying `localhost:6379` if the external URL is unavailable.

For `unix://` Redis URLs, mount the Redis socket into the Borg UI container at the same path used in `REDIS_URL`.

If you need to create the external Redis instance too, run Redis on that host with a small Compose file:

```yaml
services:
  redis:
    image: redis:7-alpine
    container_name: borg-redis
    restart: unless-stopped
    ports:
      - "6379:6379"
    command: >
      redis-server
      --maxmemory 2gb
      --maxmemory-policy allkeys-lru
      --save ""
      --appendonly no
    healthcheck:
      test: ["CMD", "redis-cli", "ping"]
      interval: 10s
      timeout: 3s
      retries: 3
```

Only expose Redis to trusted networks. If Redis is reachable across a network, use firewall rules, a private network, or Redis authentication.

## Start Borg UI

From the directory containing `docker-compose.yml`:

```bash
docker compose up -d
```

Open:

```text
http://localhost:8081
```

Default login:

```text
username: admin
password: admin123
```

You have to choose a new password at the first login. Set a different first password with `INITIAL_ADMIN_PASSWORD` if others can reach the port before you sign in.

## Portainer

Borg UI ships an app template. In Portainer, go to Settings > App Templates and set the URL to:

```text
https://raw.githubusercontent.com/karanhudia/borg-ui/main/distribution/portainer/templates.json
```

Two templates appear under App Templates:

- **Borg UI**: one container, no Redis (in-memory archive cache). Edit the bind mounts before deploying; the defaults are placeholders.
- **Borg UI + Redis**: a Compose stack with a bundled Redis, pulled from this repository. Set `LOCAL_STORAGE_PATH` to the host folder you want to back up.

You can also create a Stack by hand and paste one of the Compose files above.

Use real host paths for volumes. Paths are evaluated on the Docker host, not on your laptop or browser session.

Recommended checks before deploying:

- keep `/data` persistent with `borg_data` or a host bind mount
- set `PUID` and `PGID` for the host user that should own restored files
- set `LOCAL_STORAGE_PATH` to the host path that contains repositories or backup sources
- keep `LOCAL_MOUNT_POINTS=/local` unless you change the container mount path
- use the Redis Compose option, external Redis, or `REDIS_HOST=disabled`

If you mount the Docker socket for hooks, remember that the container may still need the Docker CLI installed. See [Docker Hooks](docker-hooks).

## Unraid

Search for **Borg UI** in Community Applications and install the template from the Borg UI repository (the one by karanhudia). If it is not listed yet, add the template by hand: Docker > Add Container > Template repositories, and paste:

```text
https://raw.githubusercontent.com/karanhudia/borg-ui/main/distribution/unraid/borg-ui.xml
```

The template runs the container non-privileged, uses `PUID=99` / `PGID=100`, stores data under `/mnt/user/appdata/borg-ui`, and mounts `/mnt/user/` at `/local`. Narrow that last mapping to the shares you actually back up.

Redis is optional and off by default (`REDIS_HOST=disabled`, in-memory cache). For a persistent cache, install any Redis or Valkey container from Community Applications and set `REDIS_URL`.

Archive mounting, SSHFS pull backups, SSH restore destinations and cloud mirrors of SSH repositories need FUSE. Only if you use those, add `--cap-add=SYS_ADMIN --device=/dev/fuse --security-opt apparmor=unconfined` to Extra Parameters and keep `BORG_FUSE_IMPL=pyfuse3`. See [Optional FUSE Access](#optional-fuse-access).

There is an older third-party template called "Borg-Web-UI" in Community Applications. It runs the container privileged and requires an external Redis; prefer the official one.

If you use Docker Compose Manager instead, the Compose files above work as-is with the path mappings from the template.

## Easypanel

Borg UI has an official one-click template on [Easypanel](https://easypanel.io/), a Docker-based hosting platform:

[![Deploy on Easypanel][easypanel-btn]][easypanel-deploy]

[easypanel-btn]: https://easypanel.io/img/deploy-on-easypanel-40.svg
[easypanel-deploy]: https://easypanel.io/templates/borgui

The template runs the container without a FUSE device, so archive mounting, SSHFS pull backups, SSH restore destinations and cloud mirrors of SSH repositories are not available there; other backups and restores, and browsing archives, work normally.

## Pick the Right Host Path

The `LOCAL_STORAGE_PATH` host path is mounted into the container at `/local`.

Example:

```yaml
volumes:
  - /mnt/usb-drive:/local:rw
```

Then this host path:

```text
/mnt/usb-drive/borg-backups/laptop
```

is this container path in Borg UI:

```text
/local/borg-backups/laptop
```

Do not add the host prefix again inside the UI.

## Permissions

Set `PUID` and `PGID` to the host user that should own restored files and write backup repositories.

Find them with:

```bash
id -u
id -g
```

Example `.env`:

```bash
PORT=8081
PUID=1000
PGID=1000
LOCAL_STORAGE_PATH=/mnt/usb-drive
TZ=America/Chicago
```

### Reading every file on the host

To protect the whole machine, Borg needs to read files only root can read,
such as `/etc/shadow`, other users' home folders and many container volumes.
Borg UI keeps running as `PUID`, and only the backups of the **This machine**
plan get that one permission. Every other plan, restore and browse keeps the
access `PUID` has. Only admins can change what the This machine plan backs up.
The default compose file asks for it:

```yaml
cap_add:
  - DAC_READ_SEARCH
```

`privileged: true` already includes it. Without either, Borg UI starts as
before and backs up what `PUID` can read; the startup log says
`This machine backups read host files as the app user only`. With it, the log says
`This machine backups can read every host file`. The permission lets those backups read any
file. It does not let Borg UI write anywhere `PUID` cannot.

Borg UI also prepares `/var/backups/borg-ui` on the host (through the `/`
mount at `/local`) for the snapshots of this machine, outside its own data
volume, so removing the volume does not take the snapshots with it.

That needs the host's `/` mounted (the default `LOCAL_STORAGE_PATH`) and
writable there. With a partial mount such as `LOCAL_STORAGE_PATH=/mnt/usb-drive`,
or a read-only one, Borg UI keeps the snapshots in `/data/this-machine` inside
its data volume instead, and removing the volume removes them too. Add a copy
on another disk, a NAS or the cloud to cover that.

### Rootless Podman

Rootless Podman maps container users differently from Docker. In a typical
rootless Podman container, UID 0 inside the container maps to the host user
running `podman`, while non-root container users map to a subordinate UID/GID
range. If a bind-mounted source such as `/local` appears as `root:nogroup` in
the container and the default `borg` user cannot read it, run Borg UI as
container root:

```bash
podman run -d \
  --name borg-web-ui \
  -p 8081:8081 \
  -e PUID=0 \
  -e PGID=0 \
  -e REDIS_HOST=disabled \
  -v borg_data:/data \
  -v borg_cache:/home/borg/.cache/borg \
  -v "$HOME/ofl-w:/local:ro,Z" \
  -v "$HOME/bk:/backups:rw,Z" \
  ainullcode/borg-ui:latest
```

With rootless Podman, `PUID=0` and `PGID=0` mean container root, not host root.
That container root is mapped back to the user that started Podman, so it can
read that user's bind-mounted files without giving the container host-root
privileges.

Use `:Z` for private SELinux labels, or `:z` if the same host path is shared
with multiple containers. Omit the label option on hosts that do not use
SELinux.

Do not fix source path access by changing ownership of `/local` from inside
the container. Borg UI does not chown source bind mounts such as `/local`
because they are user data, may be read-only, and may be shared with other host
processes. It only adjusts ownership for app-managed paths such as `/data`,
`/backups`, `/home/borg`, and Borg's cache.

## Redis

Redis is used as an archive-browsing cache. It is not required for backups or restores.

The Compose example uses Redis without disk persistence:

```text
--save ""
--appendonly no
```

That means cached archive listings survive app container restarts while Redis keeps running, but they do not survive a Redis container restart. This is fine because Borg UI can rebuild the cache.

Set `REDIS_HOST=disabled` when you intentionally run without Redis. Otherwise the app tries the configured Redis host first and falls back to in-memory cache if it cannot connect.

## Optional Docker Socket

Only mount the Docker socket if you use script hooks to stop or start containers during backups:

```yaml
volumes:
  - /var/run/docker.sock:/var/run/docker.sock:rw
```

This grants powerful host access to the Borg UI container. You can avoid mounting the socket into the app container by running a Docker socket proxy and setting `DOCKER_HOST=tcp://docker-socket-proxy:2375` for Borg UI instead. See [Docker Hooks](docker-hooks).

## Optional FUSE Access

Archive mounting uses `borg mount` and requires FUSE access.

Remote source backups in SSHFS pull mode, SSH restore destinations and cloud
mirrors of SSH repositories also use FUSE (through SSHFS); Remote Direct Backups
do not.

```yaml
cap_add:
  - SYS_ADMIN
devices:
  - /dev/fuse:/dev/fuse
security_opt:
  - apparmor:unconfined
environment:
  - BORG_FUSE_IMPL=pyfuse3
```

Add this only if you need archive mounts, SSHFS remote source backups, SSH
restore destinations, or cloud mirrors of SSH repositories. These three settings
are the narrow replacement for `privileged: true`: the repository's own `docker-compose.yml` runs the
container privileged for the same reason, which grants this access and a great
deal more. Use one or the other, not both. The host also needs FUSE itself: `/dev/fuse` must exist
there (`ls -l /dev/fuse`; if it is missing, `modprobe fuse`). Without it, and
without the lines above, SSHFS pull-mode backups fail with
`fuse: device not found` before they read a single file. `SYS_ADMIN` plus `apparmor:unconfined` widens the
container's privileges noticeably - Remote Direct Backups need neither. See
[Mounting Archives](mounting) and
[Remote Machines](ssh-keys#remote-source-backups).

On Ubuntu 25.04 and newer, `apparmor:unconfined` on the container is not the
whole story: the host ships an enforced AppArmor profile attached to the setuid
`fusermount3` binary itself, which only permits FUSE mount targets under a few
roots (`/tmp`, `/mnt`, `/media`, the user's home). Borg UI mounts SSHFS sources
under `/tmp/borg-ui/sshfs-cache/`, which is allowed. If you mount archives or
SSHFS sources somewhere else and see
`fusermount3: mount failed: Permission denied` with
`apparmor="DENIED" ... info="failed mntpnt match"` in the host's kernel log, add
a drop-in for your path instead of editing the shipped profile:

```text
# /etc/apparmor.d/local/fusermount3
mount fstype={fuse,fuse.*} options=(nosuid,nodev) options in (ro,rw,noatime,dirsync,nodiratime,noexec,sync) -> /your/mount/base/**/,
umount /your/mount/base/**/,
```

Then reload it with `sudo apparmor_parser -r /etc/apparmor.d/fusermount3`. The
drop-in survives package updates. `sudo aa-complain fusermount3` is the quicker
alternative, at the cost of dropping enforcement for all FUSE mounts.

## Docker Run

For a quick test:

```bash
docker run -d \
  --name borg-web-ui \
  -p 8081:8081 \
  -e REDIS_HOST=disabled \
  -v borg_data:/data \
  -v borg_cache:/home/borg/.cache/borg \
  -v /home/youruser:/local:rw \
  ainullcode/borg-ui:latest
```

This does not include Redis. Use Compose for normal deployments.

## Install without Docker

Borg UI installs directly onto a Debian, Ubuntu or openSUSE host with no
container layer.
Bare metal, a VM under KVM or Proxmox, and an LXC container are all the same
thing to the installer: a Linux host with systemd.

Docker remains the recommended path. Install natively when the host does not run
Docker, or when you want Borg UI to see the host's filesystem without bind
mounts.

### Requirements

- Debian 12 or newer, Ubuntu 22.04 or newer, or openSUSE Tumbleweed or Slowroll
- systemd running as PID 1 (a system container or VM, not a chroot)
- x86_64 or aarch64
- Root access

### Install

```bash
curl -fsSLO https://github.com/karanhudia/borg-ui/releases/latest/download/install.sh
curl -fsSL https://github.com/karanhudia/borg-ui/releases/latest/download/install.sh.sha256 | sha256sum -c - \
  && sudo bash install.sh
```

That installs the latest release and starts it on port 8081. The installer
prints the URL when it finishes.

The installer is published as an asset of each release, alongside its SHA-256,
so those commands name a fixed artifact rather than a branch. `sha256sum -c`
prints `install.sh: OK` and exits non-zero on a mismatch, which is what stops
the third line from running something other than what was published. Reading
the script before running it as root is worth the minute it takes:

```bash
less install.sh
```

### Unverified one-liner

This skips the checksum and pipes the script straight into a root shell, so
whatever the URL returns is what runs as root. Use the verified commands above
unless you have a reason not to.

```bash
# Unverified: no checksum is checked before this runs as root.
curl -fsSL https://github.com/karanhudia/borg-ui/releases/latest/download/install.sh | sudo bash
```

To install a specific release instead of the newest, take the installer from
that release and pass the matching version. Every release's notes carry these
lines filled in:

```bash
curl -fsSLO https://github.com/karanhudia/borg-ui/releases/download/v2.3.0/install.sh
curl -fsSL https://github.com/karanhudia/borg-ui/releases/download/v2.3.0/install.sh.sha256 | sha256sum -c - \
  && sudo bash install.sh --version 2.3.0
```

The release archive the installer then downloads is verified against its own
published SHA-256 before anything is unpacked.

Options:

| Option | Default | What it does |
| --- | --- | --- |
| `--version <v>` | latest release | Install a specific release |
| `--port <n>` | `8081` | Port to serve on |
| `--data-dir <path>` | `/var/lib/borg-ui` | Where the database, keys and logs live |
| `--service-user <u>` | `root` | User the service runs as |
| `--skip-borg2` | off | Do not install Borg 2 |
| `--no-start` | off | Install and enable the service, but do not start it |

### What it installs

| Path | Contents |
| --- | --- |
| `/opt/borg-ui/current` | The running release (a symlink into `releases/<version>`) |
| `/opt/borg-ui/current/venv` | The application's Python environment, one per release |
| `/var/lib/borg-ui` | Database, SSH keys, Borg keyfiles, cache, logs |
| `/etc/borg-ui/borg-ui.env` | Configuration |
| `/etc/systemd/system/borg-ui.service` | The systemd unit |
| `/opt/borg-ui/bin` | The pinned `borg`, `borg2` and `rclone` this release runs |
| `/usr/local/bin/borg`, `/usr/local/bin/borg2` | Links to the above, so your shell finds them too |

Borg and rclone are pinned to exactly the versions the Docker image ships, and
every download is verified against a published SHA-256 checksum.

An existing `borg` on the host is left alone if it is not a symlink, and the
installer says so when that happens. The service is unaffected either way: its
unit puts `/opt/borg-ui/bin` first on `PATH`, so Borg UI always runs the Borg
this release was built against, whatever your shell resolves `borg` to.

### Service user

The service runs as `root` by default. A host backup tool has to read files it
does not own, such as `/etc`, other users' home directories, and database
directories, so an unprivileged default would silently skip most of the host.

Pass `--service-user borg` for a restricted install. Borg UI will then only be
able to back up what that user can read, which is the right trade when the host
only backs up one application's data.

With `--service-user`, the installer gives a copy of the pinned Borg 1 binary
permission to read every file (`CAP_DAC_READ_SEARCH`), used only for This
machine backups, and keeps it only if the service user can run it. The service
itself stays unprivileged. Borg 2 and the distribution's `borgbackup` package
do not get it.

### Configuration

Everything lives in `/etc/borg-ui/borg-ui.env`. Edit it and restart:

```bash
sudo systemctl restart borg-ui
```

Redis is optional and off by default, exactly as in
[Option 1](#option-1-no-redis-simple): the archive cache is kept in memory and
lost on restart. To use one, install `redis-server` and set `REDIS_HOST` and
`REDIS_PORT` in that file.

On openSUSE the package is `redis`, and it starts no server on its own: set up
an instance as its package README describes (a config under `/etc/redis` and
the `redis@<name>` service) before pointing Borg UI at it.

The installer never overwrites this file on an upgrade.

### Managing the service

```bash
sudo systemctl status borg-ui
sudo systemctl restart borg-ui
sudo journalctl -u borg-ui -f
```

### Upgrading

Re-run the installer. It unpacks the new release beside the current one and
builds that release's Python environment while the running one keeps serving,
then stops the service, moves the `current` symlink, and starts it again. The
data directory, database and configuration file are never touched.

Anything that fails before the switch leaves the old release running. If the new
one does not come up, the installer points `current` back at the previous
release and starts that instead, then reports the failure. The previous release
is kept for exactly this reason; older ones are removed.

```bash
curl -fsSLO https://github.com/karanhudia/borg-ui/releases/latest/download/install.sh
curl -fsSL https://github.com/karanhudia/borg-ui/releases/latest/download/install.sh.sha256 | sha256sum -c - \
  && sudo bash install.sh
```

The Borg 2 repository-format warning under [Docker upgrade](#docker-upgrade)
applies here too.

### Borg 2 on older releases

Borg 2 is a beta with no distribution package. Where the host's glibc is new
enough, the installer uses the same static binary the image uses. Otherwise it
builds Borg 2 from source, which needs OpenSSL 3.2 or newer because Borg 2
takes argon2 from OpenSSL.

Debian 12 (bookworm) ships OpenSSL 3.0, so Borg 2 cannot be installed there. The
installer says so and continues. Borg 1 repositories are unaffected, and Borg 1
is what almost every install uses. Debian 13 (trixie), Ubuntu 25.04 or newer
and openSUSE Tumbleweed and Slowroll carry a new enough OpenSSL.

### LXC notes

Borg UI runs in an LXC container, including on Proxmox, with two caveats.

**Mounting archives needs FUSE.** The Mount action, SSHFS remote source backups,
SSH restore destinations and cloud mirrors of SSH repositories mount over FUSE,
which an unprivileged container cannot do unless the host allows it. On Proxmox,
add to `/etc/pve/lxc/<vmid>.conf`:

```
features: nesting=1,fuse=1
```

Then restart the container. Without this, everything else works normally,
including browsing an archive in the UI and restoring from it: neither mounts it.

**Backing up the host itself is not possible from inside a container.** An LXC
container sees its own filesystem. To back up the Proxmox host, either install
Borg UI on the host directly, or add the host as a remote machine over SSH.

### openSUSE notes

The same commands install Borg UI on openSUSE Tumbleweed and Slowroll. The
installer sees `zypper` and uses openSUSE's package names. Thanks to [@noyannus](https://github.com/noyannus), whose port of the
installer this support is based on. Leap has not been tested.

**SELinux.** New Tumbleweed and Slowroll installs run SELinux. When SELinux is
enabled and `restorecon` is present, the installer restores the default labels
on `/opt/borg-ui` and `/etc/borg-ui`. It leaves the data directory's labels as
they are. If the service still
fails to start, or archive browsing fails, look for denials:

```bash
sudo ausearch -m AVC -ts recent
```

**FUSE settings.** openSUSE reads `/etc/fuse3.conf` rather than
`/etc/fuse.conf`. The installer uncomments `user_allow_other` in whichever one
exists. If archive browsing fails and that file has no `user_allow_other` line
at all, add one.

**Settings > System > Packages.** Borg UI detects `zypper` and suggests
`sudo zypper --non-interactive install <name>` instead of `apt-get`.

### VM notes

A VM needs nothing special. Give it enough disk for the Borg cache, which grows
with the number of archives, and make sure the port you chose is reachable.

### Uninstalling

```bash
sudo systemctl disable --now borg-ui
sudo rm -f /etc/systemd/system/borg-ui.service
sudo systemctl daemon-reload

# Remove the borg, borg2 and rclone links, but only where they still point
# into the install; a link you put there yourself is left alone.
for cmd in borg borg2 rclone; do
  case "$(readlink -f "/usr/local/bin/$cmd" 2>/dev/null)" in
    /opt/borg-ui/*) sudo rm -f "/usr/local/bin/$cmd" ;;
  esac
done

sudo rm -rf /opt/borg-ui /etc/borg-ui
```

That leaves `/var/lib/borg-ui` in place, and with it the database and your SSH
and Borg keys. Delete it only when you are certain you no longer need them.
Removing Borg UI never touches your repositories.

## Docker upgrade

> **Existing Borg 2 repositories do not survive this upgrade.** This image
> carries Borg 2.0.0b25, which changed the repository format (repository
> version 5) and cannot read a repository written by any earlier Borg 2 beta,
> 2.0.0b22 to 2.0.0b24 included. Opening one fails with
> `... is not a valid repository. Check the repository config.` There is no
> in-place conversion and `borg transfer` does not read the old format
> either. It is the second such break (2.0.0b22 was the first, with
> `repository version 3 is not supported by this borg version`), and Borg 2
> may break its format again before 2.0.0. Borg UI follows each Borg 2 beta,
> so **any upgrade of Borg UI can make existing Borg 2 repositories
> unreadable. A Borg 2 repository is a test bed, not a backup to rely on.**
>
> Before you upgrade:
>
> 1. Restore whatever you still need from your Borg 2 repositories. After the
>    upgrade nothing in this image can read them.
> 2. Keep the image you are upgrading from available. It is the only thing
>    that can still read the old repositories.
> 3. Move the old Borg 2 repositories aside (rename the directory, or point
>    the repository at a fresh path) rather than deleting them.
>
> After the upgrade:
>
> 1. Create new repositories. A repository written by an earlier beta can
>    still be deleted with the new Borg: it cannot read that repository, so
>    `repo-delete --force` removes it without asking for its key or
>    passphrase. Do it only once the new repository holds backups you have
>    verified.
> 2. Change repository paths that start with `rest://` to `ssh://`, keeping
>    the rest of the URL: `ssh://user@host:port/relative/path`, or
>    `ssh://user@host:port//absolute/path`. 2.0.0b25 dropped `rest://` and
>    would read such a URL as a local directory, so Borg UI refuses to run
>    Borg on one. The host must run Borg 2.0.0b25 as well (`borg serve
>    --rest`); if its Borg 2 is not called `borg`, set the repository's
>    remote path. An absolute path takes a second slash in Borg 2; with
>    one slash the path is relative to the login directory.
> 3. Choose an encrypted mode for repositories that were unencrypted
>    (`none`): 2.0.0b25 has no unencrypted mode. The API also accepts
>    `authenticated`, which stores the data unencrypted but protects it with
>    a key and its passphrase.
> 4. Restore Borg 2 archives into an empty directory, or choose to write
>    into existing files. 2.0.0b25 refuses to extract into a directory that
>    holds anything, the original location included. The restore dialog
>    therefore starts a Borg 2 restore on a custom path with an exact
>    restore, which Borg UI refuses with a message before Borg runs when the
>    directory is not empty. "Restore into existing files" (Borg's
>    `--continue`) writes into such a directory, the original location
>    included, but has to be chosen: it skips a file that has the archived
>    type, mode, size and modification time, so a file damaged in place
>    is not replaced. A managed agent does this from 0.1.17.
> 5. Upgrade the managed agents. An agent upgrade installs the server's
>    Borg 2 along with the agent, and from then on that machine cannot read
>    its old Borg 2 repositories either. Borg UI runs no Borg 2 job on an
>    endpoint whose Borg 2 is older than the server's: the agent list marks
>    such an endpoint, and each Borg 2 backup, restore or maintenance run
>    on it is refused with both versions named. A machine that manages its
>    own Borg (`--skip-borg-install`) keeps its binary across an upgrade;
>    replace its Borg 2 yourself and restart the agent, or run the installer
>    on it with `--reinstall --borg-version both --borg-source server` (`2`
>    instead of `both` where it has no Borg 1).
>
> On a repository created with 2.0.0b25, every command needs the passphrase,
> `break-lock` and deleting the repository included, because the lock is
> protected by the repository key. A `keyfile` repository of this format
> whose key file is lost can no longer be unlocked or deleted through Borg.
>
> Borg 2 has no upload limit of its own (2.0.0b22 removed
> `--upload-ratelimit`). A Borg 2 repository behind rclone (an `rclone:`
> URL) takes the repository's, the plan's or the scheduled upload limit as
> rclone's bandwidth limit (`RCLONE_BWLIMIT`) for the backup; restores and
> checks run at full speed. Other Borg 2 repositories have no upload limit.
> A managed agent does this from 0.1.18.
>
> Borg 1 repositories are unaffected.

Then pull and start the new image:

```bash
docker compose pull
docker compose up -d
```

Do not delete `borg_data` or `borg_cache` unless you intentionally want to remove application state or Borg cache data.

If the first backup after an image pull or container recreate is slower than later backups, see [Slow first backup after a pull or restart](troubleshooting#slow-first-backup-after-a-pull-or-restart).

## Next

- [Usage Guide](usage-guide)
- [Configuration](configuration)
- [Troubleshooting](troubleshooting)
- [Security](security)
