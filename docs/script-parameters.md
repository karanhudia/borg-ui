# Script Parameters

Script parameters let one script be reused across repositories without hard-coding every value.

Borg UI detects Bash-style placeholders:

```bash
${PARAM}
${PARAM:-default}
```

Parameter names must be uppercase snake case:

```text
DB_HOST
DB_PASSWORD
API_TOKEN
BACKUP_DIR
```

## Required vs Optional

Required:

```bash
pg_dump -h "${DB_HOST}" -U "${DB_USER}" "${DB_NAME}"
```

Optional with default:

```bash
BACKUP_DIR="${BACKUP_DIR:-/tmp/borg-ui-dumps}"
```

If a default exists, Borg UI treats the parameter as optional.

## Secret Detection

Parameters with these suffixes are treated as password fields:

- `_PASSWORD`
- `_TOKEN`
- `_SECRET`
- `_KEY`
- `_API_KEY`
- `_PASSPHRASE`
- `_APIKEY`
- `_AUTH`
- `_CREDENTIAL`
- `_CREDENTIALS`

Example:

```bash
curl -H "Authorization: Bearer ${API_TOKEN}" "${ENDPOINT_URL}"
```

`API_TOKEN` is shown as a secret field.

## Reserved Variables

Variables starting with `BORG_UI_` are reserved and injected by Borg UI at runtime.

Do not define parameters with this prefix.

Injected variables include:

| Variable | Meaning |
| --- | --- |
| `BORG_UI_HOOK_TYPE` | `pre-backup`, `post-backup`, `pre-restore` or `post-restore` |
| `BORG_UI_BACKUP_STATUS` | post-backup result |
| `BORG_UI_RESTORE_STATUS` | post-restore result: `success`, `failure` or `warning` |
| `BORG_UI_ARCHIVE_NAME` | archive being restored (restore hooks) |
| `BORG_UI_RESTORE_DESTINATION` | restore destination path (restore hooks) |
| `BORG_UI_REPOSITORY_ID` | repository ID |
| `BORG_UI_REPOSITORY_NAME` | repository name |
| `BORG_UI_REPOSITORY_PATH` | repository path |
| `BORG_UI_JOB_ID` | backup job ID |
| `BORG_UI_REMOTE_HOST` | remote source host for script library execution and script tests, when available |
| `BORG_UI_REMOTE_PORT` | remote source SSH port for script library execution and script tests |
| `BORG_UI_REMOTE_USERNAME` | remote source username for script library execution and script tests |
| `BORG_UI_SOURCE_HOST` | remote source host for legacy inline repository hooks, when available |
| `BORG_UI_SOURCE_PORT` | remote source SSH port for legacy inline repository hooks |
| `BORG_UI_SOURCE_USERNAME` | remote source username for legacy inline repository hooks |
| `BORG_UI_DB_TEMPLATE_ID` | selected database template ID for backup-plan database sources |
| `BORG_UI_DB_ENGINE` | selected database engine label |
| `BORG_UI_DB_CAPTURE_MODE` | `dump` or `original` |
| `BORG_UI_DB_SOURCE_PATH` | detected live database path, when a scan found one |
| `BORG_UI_DB_DUMP_DIR` | staging directory the database script should populate in dump mode |
| `BORG_UI_DB_BACKUP_PATHS` | JSON array of final source paths Borg will back up |
| `BORG_UI_DB_SCRIPT_EXECUTION_TARGET` | where the generated database script is expected to run |

Generated scripts for multiple selected databases run as one plan-level
pre/post pair. Borg UI scopes the database variables inside each generated
database block so every block sees its own `BORG_UI_DB_DUMP_DIR`,
`BORG_UI_DB_SOURCE_PATH`, and backup paths.

If a script must work in both paths, read `REMOTE` first and fall back to `SOURCE`:

```bash
remote_host="${BORG_UI_REMOTE_HOST:-${BORG_UI_SOURCE_HOST:-}}"
remote_port="${BORG_UI_REMOTE_PORT:-${BORG_UI_SOURCE_PORT:-22}}"
remote_user="${BORG_UI_REMOTE_USERNAME:-${BORG_UI_SOURCE_USERNAME:-}}"
```

## Where Scripts Run

Backup plan scripts run on the Borg UI server (inside the container) by default.

When a plan backs up a remote SSH source, each library script in the plan's
**Scripts** step has a **Run on** choice: the Borg UI server or that source host.
Choosing the source host runs the script over the plan's saved SSH connection,
with the same key and host-key checks Borg UI uses for the backup. Use it to stop
a service, flush a cache, or clean up on the machine being backed up.

- The choice is offered when every remote source in the plan is on the same SSH
  host. A plan whose sources span several hosts offers the host its database or
  container source runs scripts on, if it has one. Otherwise a script set to the
  source host is flagged and the plan can't be saved until it moves to the server.
- Agent scripts already run on the agent machine and have no **Run on** choice.
- Parameters and the `BORG_UI_*` variables above are passed either way. On the
  source host the script gets only those, not the Borg UI server's own
  environment.
- If the source host can no longer be resolved when the plan runs, the script
  fails instead of running on the server.

## Example

```bash
#!/usr/bin/env bash
set -euo pipefail

dump_dir="${DUMP_DIR:-/local/db-dumps}"
mkdir -p "$dump_dir"

mysqldump \
  -h "${DB_HOST}" \
  -P "${DB_PORT:-3306}" \
  -u "${DB_USER}" \
  -p"${DB_PASSWORD}" \
  "${DB_NAME}" > "$dump_dir/${DB_NAME}.sql"
```

Detected parameters:

| Parameter | Required | Type |
| --- | --- | --- |
| `DB_HOST` | yes | text |
| `DB_PORT` | no | text |
| `DB_USER` | yes | text |
| `DB_PASSWORD` | yes | password |
| `DB_NAME` | yes | text |
| `DUMP_DIR` | no | text |

## Safety

Parameter values are passed as environment variables to the script process. They are not interpolated into a shell command by Borg UI.

Your script is still responsible for quoting variables correctly:

```bash
"${DB_NAME}"
```

not:

```bash
$DB_NAME
```

## Related

- [Docker Hooks](docker-hooks)
