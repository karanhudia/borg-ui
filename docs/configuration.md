---
title: Configuration
nav_order: 3
description: "Environment variables, volumes, settings, and runtime defaults"
---

# Configuration

Most configuration is available in the UI under Settings. Use environment variables for deployment-time defaults and settings that must exist before the app starts.

## Core Environment Variables

| Variable | Default | Purpose |
| --- | --- | --- |
| `PORT` | `8081` | HTTP port inside the container and usually on the host |
| `ENVIRONMENT` | `production` | Runtime mode |
| `PUID` | `1001` | Host user ID for file ownership |
| `PGID` | `1001` | Host group ID for file ownership |
| `TZ` | host/default | Timezone used for logs and schedules |
| `DATA_DIR` | `/data` | App database, logs, SSH material, generated secret |
| `BORG_CACHE_DIR` | `/home/borg/.cache/borg` | Borg files/chunks cache directory. Keep the matching volume persistent for backup performance |
| `SECRET_KEY` | generated | JWT/session signing key. Auto-generated into `/data/.secret_key` if omitted |
| `ACCESS_TOKEN_EXPIRE_MINUTES` | `1440` | Lifetime of a login's access token; refreshing renews it |
| `SESSION_MAX_LIFETIME_MINUTES` | `10080` | A login session ends this long after the sign-in, however often its token is refreshed; the user signs in again |
| `INITIAL_ADMIN_PASSWORD` | `admin123` | Password for the first `admin` user, used on first start only. The default has to be replaced at the first login. Empty or whitespace-only counts as unset; surrounding whitespace is dropped |
| `LOG_LEVEL` | `INFO` | Backend log level |
| `LOCAL_MOUNT_POINTS` | `/local` | Comma-separated container paths shown as local mounts in the file browser. Limits non-admin local browsing, server restore destinations, and newly selected server backup sources and pattern roots; admins are not limited |
| `RUNNING_IN_CONTAINER` | detected | Whether Borg UI runs in a container. Docker and Kubernetes are detected; set `true` for a container runtime that is not, or `false` to treat the install as native. Decides what [This machine](disaster-recovery#borg-ui-backs-up-itself) takes for the host |
| `BASE_PATH` | empty | Sub-path deployment, for example `/borg-ui` |
| `THIS_MACHINE_ENABLED` | `true` | Whether [This machine](disaster-recovery#borg-ui-backs-up-itself) is offered. `false` hides the Dashboard card, the first-start welcome (an empty install opens Quick Start) and the recovery kit in Settings. An existing This machine plan stays an ordinary plan |

`PUID` and `PGID` set the Borg UI process's primary identity. If a source is
readable through an additional host group, add that group's numeric GID with
Docker Compose `group_add`; see [Permission denied](troubleshooting#permission-denied).

## Volumes

Required:

```yaml
volumes:
  - borg_data:/data
  - borg_cache:/home/borg/.cache/borg
  - /host/path:/local:rw
```

What they mean:

- `/data`: Borg UI application state. Back this up.
- `/home/borg/.cache/borg`: Borg cache. This matches the default `BORG_CACHE_DIR`; keep it for backup performance.
- `/local`: host data exposed to Borg UI for local backups and repositories.

Borg UI may update ownership for app-managed paths such as `/data`, `/backups`,
`/home/borg`, and `BORG_CACHE_DIR`. It does not chown source bind mounts such as
`/local`; make sure the configured runtime user can read the host source path
before starting backups.

If you mount a different container path, update `LOCAL_MOUNT_POINTS`.

New non-admin backup sources and `--pattern` roots must be absolute, have no
`..` segment, and resolve inside one of these container paths. They must neither
contain nor be inside `/app` or `DATA_DIR`, even if a mount point includes those
directories. Select narrower subdirectories when necessary. New dump, export,
and btrfs staging metadata paths must avoid the same reserved directories but
do not need to be inside a mount point.

This setting does not define allowed roots on managed agents. New agent source
paths, agent pattern roots, and restores from agent repositories require an
administrator. Non-admin Borg archive mount targets must resolve strictly below
`DATA_DIR/mounts`.

Existing backup plans are preserved without automatic migration or runtime
revalidation. After upgrading, follow the
[administrator audit guidance](security#operator-path-restriction-upgrades).

Example:

```yaml
volumes:
  - /mnt/photos:/photos:ro
  - /mnt/backups:/backups:rw
environment:
  - LOCAL_MOUNT_POINTS=/photos,/backups
```

## Local Path Mapping

Container paths are what Borg UI can see.

If this is your volume:

```yaml
- /mnt/usb-drive:/local:rw
```

Then use this in Borg UI:

```text
/local/some-folder
```

not:

```text
/mnt/usb-drive/some-folder
```

## Redis Cache

Redis settings:

| Variable | Default | Purpose |
| --- | --- | --- |
| `REDIS_HOST` | `localhost` | Redis hostname |
| `REDIS_PORT` | `6379` | Redis port |
| `REDIS_DB` | `0` | Redis database number |
| `REDIS_PASSWORD` | empty | Redis password |
| `REDIS_URL` | empty | Full Redis URL. Takes precedence over host/port/db |
| `CACHE_TTL_SECONDS` | `7200` | Archive cache TTL |
| `CACHE_MAX_SIZE_MB` | `2048` | Cache size target |

`REDIS_URL` accepts `redis://`, `rediss://`, and `unix://` URLs.

Example Unix socket URL:

```yaml
environment:
  - REDIS_URL=unix:///run/redis/redis.sock?db=0
```

Mount the socket into the container at the same path when using `unix://`.

Settings > System > Cache can update Redis URL, cache TTL, and max cache size at runtime.

To run without Redis, set:

```yaml
environment:
  - REDIS_HOST=disabled
```

That forces the in-memory cache backend. Backups and restores still work.

Runtime Redis connection priority:

1. saved Redis URL from the Cache settings, when present
2. `REDIS_URL`
3. `REDIS_HOST` / `REDIS_PORT` / `REDIS_DB`
4. in-memory fallback

Use environment variables for startup defaults that must be reproducible from Compose or `.env`.

## Operation Timeouts

Timeout settings can be changed in Settings > System > Operation Timeouts.

Environment defaults:

| Variable | Default | Used for |
| --- | --- | --- |
| `BORG_MOUNT_TIMEOUT` | `120` | `borg mount` |
| `BORG_INFO_TIMEOUT` | `600` | repository info and stats |
| `BORG_LIST_TIMEOUT` | `600` | archive and file listing |
| `BORG_INIT_TIMEOUT` | `300` | repository initialization |
| `BACKUP_TIMEOUT` | `3600` | backup and restore commands |
| `SOURCE_SIZE_TIMEOUT` | `3600` | source size calculation |
| `SCRIPT_TIMEOUT` | `120` | pre/post-backup scripts |

Priority for UI-managed timeout settings:

1. saved UI value, when changed from the default or environment value
2. environment variable
3. built-in default

## Operations Index

| Variable | Default | Used for |
| --- | --- | --- |
| `INDEX_ARCHIVE_INFO_PER_RUN` | `20` | Per-archive `borg info` calls one archive listing run may make for newly seen archives; the rest are picked up by later runs |
| `INDEX_HISTORY_MAX_ROWS` | `200000` | Change rows stored per archive by the history index; changes past the cap collapse into per-subtree summary rows and the archive is marked truncated |
| `INDEX_HISTORY_SECONDS_PER_RUN` | `900` | Wall-clock budget for one history index run; archives past it stay pending for the next run, so a long backfill cannot hold an index worker. `0` disables the budget |

The reconcile interval (`stats_refresh_interval_minutes`) and the
`index_workers` and `paused_stages` (the stages paused on the Background work tab) runner controls are system settings
managed in the UI and through `/api/operations`, not environment variables.

## Archive Browsing Limits

Admins can change archive browsing safety limits in
Settings > System > Archive Browsing Limits, or by opening `/settings/system`
directly.

Use these settings when browsing a very large archive fails with an archive
size or line-limit error. `Max Files to Load` controls how many archive entries
Borg UI will read before stopping the `borg list` process. `Max Memory (MB)`
limits the estimated memory used while building the archive browser response.

Defaults and allowed ranges:

| Setting | Default | Allowed range |
| --- | --- | --- |
| Max Files to Load | `1,000,000` | `100,000` to `50,000,000` |
| Max Memory (MB) | `1,024` | `100` to `16,384` |

Raise these values only when the server has enough RAM for the archive being
browsed. Very high limits can make Borg UI use much more memory while it builds
the file tree.

## System Packages

Admins can install extra system packages from Settings > System > Packages.

Use this when scripts need tools that are not in the base container, for example the Docker CLI for Docker hook scripts.

The image ships the tools Borg UI itself uses, plus `curl`, `wget`, `sudo`, `ping` and `pip`. `cron`, `gnupg`, `htop`, `ncdu`, `net-tools` and `tree` are no longer included; a script that calls one of them needs it added here, for example `sudo apt-get update && sudo apt-get install -y gnupg`.

Packages are stored in Borg UI state and reinstalled when the container is recreated. The reinstall runs in the background a few seconds after the container starts, so a script scheduled right after a restart can run before its packages are back. Only install packages and commands you trust.

## Authentication

Default mode is local username/password auth.

Related settings:

| Variable | Default | Purpose |
| --- | --- | --- |
| `DISABLE_AUTHENTICATION` | `false` | Trust a reverse proxy auth header |
| `ALLOW_INSECURE_NO_AUTH` | `false` | Disable auth entirely. Use only for local development |
| `PROXY_AUTH_HEADER` | `X-Forwarded-User` | Username header for trusted-header auth |
| `PROXY_AUTH_ROLE_HEADER` | empty | Optional global role header |
| `PROXY_AUTH_ALL_REPOSITORIES_ROLE_HEADER` | empty | Optional default repository role header |
| `PROXY_AUTH_EMAIL_HEADER` | empty | Optional email header |
| `PROXY_AUTH_FULL_NAME_HEADER` | empty | Optional display-name header |
| `PUBLIC_BASE_URL` | empty | Public URL used by auth flows when needed |
| `TRUSTED_PROXIES` | `127.0.0.1,::1` | Proxy addresses or networks (`10.0.0.0/8`) whose forwarded headers are used. Setting it also makes trusted-header auth accept identity headers only from these proxies. A blank value counts as not set |
| `OIDC_ALLOWED_RETURN_ORIGINS` | empty | Extra safe return origins for OIDC login redirects |
| `CORS_ORIGINS` | `http://localhost:7879,http://localhost:8000` | Origins allowed to call the API from another origin |

Built-in OIDC is configured in the UI, not through a long list of environment variables.

Use trusted-header auth only when the Borg UI container is reachable exclusively through the trusted proxy. Otherwise anyone who reaches the app directly can spoof identity headers.

See [Authentication and SSO](authentication).

## Cloud Storage OAuth Callbacks

Google Drive and Microsoft OneDrive can use Borg UI-owned OAuth callbacks
instead of rclone's local loopback callback. This is the recommended mode for
Docker, remote-server, and reverse-proxy deployments where a user's browser
cannot reach `127.0.0.1` inside the Borg UI container.

`PUBLIC_BASE_URL` is configured on the backend/container. Provider OAuth app
credentials are saved by an admin from the Cloud Storage add/edit remote dialog;
Borg UI no longer reads Google Drive or OneDrive OAuth client credentials from
environment variables.

| Variable | Default | Purpose |
| --- | --- | --- |
| `PUBLIC_BASE_URL` | empty | Public browser URL for Borg UI, including `BASE_PATH` when served under a sub-path |

Borg UI stores UI-saved client secrets encrypted in the backend database and
returns only credential status metadata to the frontend.

`PUBLIC_BASE_URL` must be the normal browser URL for the deployment and must
use HTTPS, except for localhost development URLs. If Borg UI is served from a
sub-path, include it:

```yaml
environment:
  - BASE_PATH=/borg-ui
  - PUBLIC_BASE_URL=https://example.com/borg-ui
```

Register these redirect URLs with the provider OAuth app:

```text
https://example.com/api/rclone/oauth/callback/drive
https://example.com/api/rclone/oauth/callback/onedrive
```

For a sub-path deployment, include the sub-path in the redirect URL:

```text
https://example.com/borg-ui/api/rclone/oauth/callback/drive
https://example.com/borg-ui/api/rclone/oauth/callback/onedrive
```

For local development with `./scripts/dev.sh`, the browser opens the Vite dev
server at `http://localhost:7879` and Vite proxies `/api` to the backend
container. Use `localhost` as the public base URL and register the matching
localhost callback:

```dotenv
PUBLIC_BASE_URL=http://localhost:7879
```

```text
http://localhost:7879/api/rclone/oauth/callback/drive
http://localhost:7879/api/rclone/oauth/callback/onedrive
```

Place those values in the repository root `.env` file before starting
`./scripts/dev.sh`, or export them in the shell that starts the dev script. The
dev compose file passes them only to the backend container. For a
production-style local `docker compose up` run, use the actual browser URL and
port for that compose stack, for example `PUBLIC_BASE_URL=http://localhost:8081`
when `PORT=8081`.

Keep provider client secrets in Compose secrets, an `.env` file that is not
committed, or your orchestrator's secret store. They are never needed by the
frontend. Borg UI returns only OAuth setup state and callback URLs to the
browser, and stores completed tokens in the server-managed rclone config. In
the default Borg UI-owned path, the callback page tells the user to return to
Borg UI and the setup dialog saves a server-side session marker instead of
displaying raw access or refresh token JSON.

Google and Microsoft control access-token expiry and refresh-token issuance.
Borg UI shows token status, expiry, and whether a refresh token is stored, but
does not make expiry configurable. rclone refreshes access when the provider
issued a usable refresh token.

OneDrive app registrations need delegated Microsoft Graph permissions matching
the scopes Borg UI requests, including `offline_access`, `User.Read`,
`Files.Read`, `Files.ReadWrite`, `Files.Read.All`, and `Files.ReadWrite.All`.
Add `Sites.Read.All` and configure the rclone `access_scopes` field when using
SharePoint site discovery or document libraries.

When provider credentials or `PUBLIC_BASE_URL` are missing, Cloud Storage keeps
Google Drive and OneDrive available through the existing rclone loopback/manual
authorization path.

Google Drive and Microsoft OneDrive are the supported Borg UI-owned OAuth
providers. Other OAuth-backed rclone providers, including Dropbox and Box, keep
using rclone loopback/manual authorization until Borg UI implements their
provider-specific redirect registration, token exchange, and rclone config
requirements.

## Licensing and Activation

| Variable | Default | Purpose |
| --- | --- | --- |
| `ACTIVATION_SERVICE_URL` | `https://license.borgui.com` | License activation endpoint |
| `ACTIVATION_TIMEOUT_SECONDS` | `10` | Activation request timeout |
| `ENABLE_STARTUP_LICENSE_SYNC` | `true` in production | Sync license/full-access state at startup and hourly |
| `BORG_UI_INSTANCE_ID` | unset | Pin this install's licence instance id (a UUID) |

Set `ENABLE_STARTUP_LICENSE_SYNC=false` to stop all automatic contact with the activation service, both at startup and on the hourly refresh. Admin-initiated activation, deactivation, and refresh from Settings still contact it.

Each install has an instance id, shown in Settings > License. A license seat and any offline entitlement belong to that id. It is stored in the database, so a fresh database (for example a Kubernetes pod without a persistent volume) normally gets a new id and takes a new seat. Set `BORG_UI_INSTANCE_ID` to a UUID, for example from a Kubernetes Secret, to keep the id across rebuilds and empty databases:

- Use a different value for every install. Two installs with the same id share one seat and one entitlement.
- To keep a running license when you start pinning, set it to the id already shown in Settings > License.
- Setting a different id removes the entitlement issued for the old id. Activate again, or import an entitlement issued for the new id.
- A value that is not a UUID stops Borg UI from starting.

## Reverse Proxy Sub-Path

Set `BASE_PATH` only when serving under a sub-path:

```yaml
environment:
  - BASE_PATH=/borg-ui
```

Your proxy must strip `/borg-ui` before forwarding requests to the container. See [Reverse Proxy](reverse-proxy).

## Related

- [Installation](installation)
- [Cache](cache)
- [Security](security)
- [Authentication and SSO](authentication)
- [Remote Machines](ssh-keys)
