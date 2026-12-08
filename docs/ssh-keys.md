---
title: Remote Machines
nav_order: 6
description: "Configure remote machines and the system SSH key"
---

# Remote Machines

Borg UI uses a system SSH key for remote machine access.

Use Remote Machines to:

- connect to NAS or Linux servers
- deploy the Borg UI public key
- test SSH access
- use remote paths in repositories and backup sources

The old `/ssh-keys` route redirects to Remote Machines.

## Key Model

Borg UI has one system SSH key, and every remote connection uses it unless you
pick another key for that connection.

Supported key types:

- ED25519, recommended
- RSA, for older systems
- ECDSA, for compatibility

Generate the key in the UI unless you have a reason to import an existing key.

## Additional Keys

Give a remote machine its own key when the server needs one per machine or per
repository, for example a borgserver that maps each public key to its own
repository path, or a provider that issues restricted keys.

1. In Remote Machines, open **Additional SSH Keys** and choose **Add Key**.
2. Generate a key, import one from a path on the Borg UI host (for example a
   mounted `.ssh` folder from a borgmatic setup), or paste a private key.
   Keys protected with a passphrase are not supported.
3. Deploy the new public key to the server, or add it to the server's
   `authorized_keys` yourself.
4. Pick the key in the connection dialog when you deploy, add a manual
   connection, or edit a connection. The picker only appears once there is more
   than one key.

Changing a connection's key marks it as untested, because the new key may not be
authorised on the server yet. Deploy the key, then test the connection.

Redeploying a key to a connection uses that connection's own key. A key that
connections still use cannot be deleted: switch those connections to another key
first. Deleting the system key keeps the connections but marks them as failed.
Additional keys are stored encrypted like the system key, and are never written
to the `~/.ssh` folder.

## Add a Remote Machine

1. Go to Remote Machines.
2. Generate or import the system key.
3. Choose **Deploy to Server** at the top of the page to install the key with
   the server password, or **Add Manual Connection** if you already added the
   public key to the server's `authorized_keys`.
4. Enter host, port, username, and optional default path.
5. Test the connection.

Example:

```text
Host: backup.example.com
Port: 22
Username: backup
Default path: /backups
```

## Setup Presets

The deploy dialog includes setup presets for Linux servers, Windows PCs,
BorgBase, Hetzner Storage Box, rsync.net, and NAS targets such as Synology and
Unraid. Presets prefill provider-aware placeholders and editable defaults like
port, deployment mode, default path, SSH path prefix, and mount point. They do
not fill passwords or private account IDs. Review provider-specific path
details in [Provider Guides](provider-guides) before saving.

Windows hosts need the built-in OpenSSH Server enabled. Borg UI detects Windows
from the SSH server's banner and installs the key with PowerShell. For
administrator accounts it also writes
`C:\ProgramData\ssh\administrators_authorized_keys`, the only file Windows
reads for admins by default. Drives appear as `/C:/`, `/D:/` when browsing.

## Connection Options

Common options:

| Option | Use when |
| --- | --- |
| Default path | File browsing should start from a specific remote directory |
| SFTP deployment mode | Key deployment needs SFTP mode, for example Hetzner Storage Box |
| SSH path prefix | SSH commands need a prefix that SFTP browsing does not, for example some NAS paths |
| Logical mount point | You want a friendly name for the remote machine in path pickers |
| Use sudo | Remote source files or a remote repository need root access; see the sudo requirements below |

SFTP deployment mode can break some older SSH servers or NAS devices. Disable it when key deployment fails on those systems.

Remote Machines can also refresh storage usage by running `df` on the remote host.

## Connection Diagnostics

Use the diagnostics action on a configured remote machine when a connection test
passes but backups or remote services still feel slow or unreliable.

Diagnostics report:

- SSH session health and elapsed time
- latency for a simple remote command
- optional TCP reachability from the remote machine to a host and port
- bounded SSH download throughput with clear units

The TCP target is optional and lives under **Advanced: test another service**.
Leave it blank for a basic SSH and speed check, or enter a service host and port
such as `postgres.internal:5432` to verify whether the remote machine can reach a
dependency from its own network. Optionally adjust the timeout in seconds to
control how long the remote TCP check waits before reporting a timeout.

## Manual Public Key Install

On the remote server:

```bash
mkdir -p ~/.ssh
chmod 700 ~/.ssh
echo "ssh-ed25519 AAAA... borg-ui" >> ~/.ssh/authorized_keys
chmod 600 ~/.ssh/authorized_keys
```

Use a dedicated remote user where possible.

## Repository Paths

When creating or importing SSH repositories, use paths that Borg can access through the selected remote connection.

Examples:

```text
backup@example.com:/backups/laptop
ssh://backup@example.com:22/backups/laptop
```

For Hetzner Storage Box-style paths, keep the provider-specific path syntax:

```text
ssh://u123456@u123456.your-storagebox.de:23/./backup-repo
```

Use `/home` as the Remote Machine default path for Storage Box browsing and
key deployment. Keep `/./backup-repo` or `/./borg-repository` as the repository
path syntax when creating or importing the Borg repository.

For BorgBase, repository URLs commonly use `/./repo`:

```text
ssh://abcd@abcd.repo.borgbase.com/./repo
```

Use `/./repo` as the Remote Machine default path and repository path. Do not
shorten it to `/repo`. Add Borg UI's full public key in BorgBase SSH Keys and
grant that key access to the repository; BorgBase SFTP Access is not required
for Borg UI's Borg-over-SSH repository setup. See
[Provider Guides](provider-guides) for BorgBase, Hetzner Storage Box, Synology,
Unraid, and other hosted or NAS examples.

## Remote Source Backups

A backup plan can use a Remote Machine as its *source*. Borg UI runs that
backup in one of two ways:

- **SSHFS pull mode** (when Remote Direct Backup does not apply): the container mounts the remote
  filesystem with SSHFS and runs `borg create` itself. This needs FUSE access
  from the Docker host - `/dev/fuse`, the `SYS_ADMIN` capability and an
  AppArmor exception - which the Compose examples in
  [Installation](installation) do not grant. See
  [Optional FUSE Access](installation#optional-fuse-access) for the exact
  lines; `privileged: true`, as the repository's own `docker-compose.yml`
  uses, is the broader way to get the same access - use one or the other,
  not both. Without either the job fails before it reads a single file (see
  [Troubleshooting](#sshfs-mount-fails-with-fuse-device-not-found)).
- **Remote Direct Backup**: `borg create` runs on the remote machine itself,
  see below. It needs no FUSE access and no extra container privileges.

`SYS_ADMIN` plus `apparmor:unconfined` is a real widening of the container's
privileges, and `privileged: true` more so. If you would rather not grant
either, put source and repository on the same SSH connection and use Remote
Direct Backup mode instead.

## Remote Direct Backups

When a backup plan uses an SSH source and an SSH repository on the same SSH
connection, Borg UI runs `borg create` on that remote machine and sends data
directly to the repository. This avoids SSHFS pull mode and keeps high-I/O
source reads on the remote/source host where the data resides instead of the
Borg UI Docker host.

Use the connection's Borg binary path when the source host needs a wrapper
script, for example to pause Docker containers before Borg starts and resume
them after Borg exits. The repository `remote_path` setting is different: it is
passed to Borg as the repository-side remote Borg path.

When **Use sudo** is enabled on the repository connection, Borg UI runs the
remote Borg server with `sudo -n -H` for every repository operation. Do not
grant sudo directly to the Borg binary. On Borg 1, a user who can choose Borg
arguments could use `--rsh` to run another command as root.

Instead, set the repository `remote_path` to a root-owned wrapper that accepts
only Borg's `serve` operation and restricts it to the exact repository path.
For example, create `/usr/local/sbin/borg-serve` with this content, replacing
both paths for your host:

```bash
#!/usr/bin/env bash
set -euo pipefail

if [[ "${1:-}" != "serve" ]]; then
    echo "Only borg serve is permitted" >&2
    exit 64
fi

shift
for argument in "$@"; do
    case "$argument" in
        --verbose|--info|--debug|--error|--critical|--log-json|--show-version|--help|\
        --umask=077|--lock-wait=*|--debug-topic=*|--log-level=*|--storage-quota=*) ;;
        *)
            echo "Unsupported borg serve argument: $argument" >&2
            exit 64
            ;;
    esac
done

exec /usr/bin/borg serve --umask=077 --restrict-to-repository /srv/borg "$@"
```

Make the wrapper, `/srv`, `/srv/borg`, and every parent directory in both paths
owned by root and not writable by the SSH user. Borg resolves the repository
path before serving it, so a writable path component could otherwise be
replaced. Then configure passwordless sudo with `NOSETENV` and an exact
`env_keep` allowlist. Borg UI uses only
`BORG_UNKNOWN_UNENCRYPTED_REPO_ACCESS_IS_OK`,
`BORG_RELOCATED_REPO_ACCESS_IS_OK`, `BORG_PASSPHRASE`, and `BORG_REMOTE_PATH`
for a remote-direct backup. Add a root-owned file with `visudo`:

```sudoers
Defaults:<ssh-user> env_keep += "BORG_UNKNOWN_UNENCRYPTED_REPO_ACCESS_IS_OK BORG_RELOCATED_REPO_ACCESS_IS_OK BORG_PASSPHRASE BORG_REMOTE_PATH"
<ssh-user> ALL=(root) NOPASSWD: NOSETENV: /usr/local/sbin/borg-serve
```

Do not add `BORG_PASSCOMMAND` to this allowlist. Borg executes that helper, so
a user-controlled helper must never run as root. If your setup needs a helper,
use a fixed root-owned wrapper that supplies only the required values. Keep the
connection's Borg binary path for source-side backups. The sudo wrapper above
belongs in the repository `remote_path` setting.

Before creating a plan, verify that the restricted sudo command works on the
remote host:

```bash
sudo -n -H /usr/local/sbin/borg-serve serve --help
```

`-H` keeps root's Borg cache and configuration under `/root` instead of the SSH
user's home.

## Synology and NAS Path Prefixes

Some NAS devices expose different paths over SFTP and SSH. Synology DSM is a
common example. For provider-level mapping notes, see
[Provider Guides](provider-guides#synology-unraid-and-other-nas-targets).

```text
SFTP path shown while browsing: /playbackup/borguitest
Path Borg needs over SSH:       /volume1/playbackup/borguitest
```

In this setup, configure the remote machine like this:

```text
Default path: /playbackup
SSH path prefix: /volume1
```

Then select or enter repository paths using the SFTP-visible path, such as
`/playbackup/borguitest`. Borg UI keeps SFTP browsing in that namespace and
prepends the SSH path prefix only when it builds SSH/Borg commands.

If repository initialization fails with an error like `The parent path of the
repo directory [...] does not exist`, compare the path shown by SFTP browsing
with the full path needed by Borg over SSH. Put only the missing leading
segment, such as `/volume1`, in SSH path prefix. Do not include that prefix
again in the repository path, or the generated SSH path may be wrong.

Cloud sync mounts the repository over SSHFS, which sees the same chrooted
namespace as SFTP browsing. With `SSH path prefix` set as above, the stored
repository path is already the SFTP-visible one, so the mount works as is. If
a repository was instead stored with the full `/volume1/...` path, Borg UI
retries a failed SSHFS mount relative to the login directory and then without
the `/volumeN` prefix, so cloud sync works there too.

## Import an Existing Key

If you import from the host filesystem, mount the key read-only into the container first:

```bash
docker run -d \
  --name borg-web-ui \
  -p 8081:8081 \
  -e REDIS_HOST=disabled \
  -v borg_data:/data \
  -v ~/.ssh:/host-ssh:ro \
  ainullcode/borg-ui:latest
```

Then import from a path such as:

```text
/host-ssh/id_ed25519
```

Passphrase-protected keys are not suitable for unattended scheduled backups unless the UI flow explicitly supports your setup.

## Restrict Remote Access

For backup-only remote users, restrict the public key in `authorized_keys` so
it can only run Borg:

```text
command="borg serve --restrict-to-path /backups",restrict ssh-ed25519 AAAA... borg-ui
```

Adjust the path for your server. Borg UI detects such keys: the connection
test reports "SSH connection works, remote shell restricted" and stays green,
because the key authenticated even though the probe command was refused.
Everything that needs a shell on the repository host is unavailable with a
restricted key and degrades without failing the connection:

| Feature | Remote command | With a restricted key |
|---|---|---|
| Connection test, diagnostics latency | `pwd` | connected (restricted) |
| Storage information | `df -k <path>` | hidden |
| Path browsing, repository detection | `ls`, `stat`, SFTP | enter paths manually |
| Mount connection | SFTP subsystem | unavailable |
| Borg operations | `<remote_path> serve …` | work |

Do not widen the key's allowlist to make those features work; a backup key
should stay Borg-only.

If you use a wrapper script instead of a fixed `borg serve` command, match
`$SSH_ORIGINAL_COMMAND` against what Borg UI actually sends: the repository's
**Remote Borg path** (default `borg`) followed by `serve` and flags, for example
`borg serve --umask=077 --info`. With **Use sudo** enabled it is
`sudo -n -H <remote_path> serve …`. The repository wizard's command preview
shows the exact remote command for your settings. Match on the prefix rather
than the full string, since Borg adds flags such as `--info` or `--debug`.
Note that for a subsystem request `SSH_ORIGINAL_COMMAND` arrives with one
trailing ASCII space; shell-quoted it is `'/usr/lib/openssh/sftp-server '`.

## Troubleshooting

### Connection test fails

- verify host and port
- verify the public key is installed for the correct user
- check remote file permissions on `~/.ssh` and `authorized_keys`
- check that the container can reach the host

### Permission denied during backup

The remote user needs read access to source paths and write access to repository paths.

### Host key changed

Verify the host change first. Then update known-hosts through the UI or by reconnecting as appropriate.

### SSHFS mount fails with `fuse: device not found`

A remote-source backup in SSHFS pull mode fails immediately with
`backend.errors.service.failedPrepareSourcePaths`, and the container log shows
`SSHFS mount failed: fuse: device not found, try 'modprobe fuse' first` or
`fusermount3: mount failed: Operation not permitted`.

The container has no FUSE access. Add `/dev/fuse`, `SYS_ADMIN` and the AppArmor
exception from [Optional FUSE Access](installation#optional-fuse-access) to the
Borg UI service (or run it with `privileged: true`, which includes all three),
make sure `/dev/fuse` exists on the host (`ls -l /dev/fuse`; if it is missing,
`modprobe fuse`), and recreate the container.
On Ubuntu the AppArmor line is the one that matters: the `docker-default`
profile denies `fusermount3` even when the device and capability are present.
If you would rather not widen the container's privileges, use
[Remote Direct Backup](#remote-direct-backups) mode, which needs none of this.
