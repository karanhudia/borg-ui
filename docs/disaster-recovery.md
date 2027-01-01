---
title: Disaster Recovery
nav_order: 9
description: "Recover Borg UI, restore data, and validate backups with restore checks"
---

# Disaster Recovery

A backup is useful only when you can restore it.

::: tip Recovery boundary
Borg UI uses Borg Backup behind the scenes. Your backup data lives in standard Borg repositories, not in a proprietary Borg UI format.

Borg UI does not need to be running for a data recovery. If you have the Borg repository, the required secrets, and access to the storage location, you can restore with the Borg CLI.
:::

Borg UI adds the web interface, schedules, repository checks, restore checks, logs, notifications, and remote-machine management around Borg.

## Recovery Priorities

The minimum needed to recover data is:

| Item | Why it matters |
| --- | --- |
| Borg repository | This is the backup data |
| Repository passphrase or keyfile | Encrypted Borg repositories cannot be restored without it |
| Storage access | Local path, SSH access, or remote repository credentials |
| Restore machine | Any machine or container with Borg installed and enough space to restore |

The extra items needed to rebuild the same Borg UI instance are:

| Item | Why it matters |
| --- | --- |
| Borg UI `/data` volume | Contains the database, generated secret key, logs, SSH material, schedules, and job metadata |
| Compose file and `.env` | Recreates ports, volume mounts, user IDs, path mappings, and deployment settings |
| Same container path mappings | Lets existing repositories, sources, and restore destinations keep working |
| Remote-machine SSH access | Needed for Borg UI-managed SSH repositories and remote sources |

Keep repository passphrases outside Borg UI too. If the only copy of a passphrase was in Borg UI and `/data` is gone, Borg UI cannot recover that encrypted repository for you.

The generated `/data/.secret_key` is part of app state. If it changes, existing sessions are invalidated and stored encrypted app secrets, such as SSH private keys and script secrets, may no longer decrypt.

If an operation reports that a saved SSH private key cannot be decrypted,
restore the original `SECRET_KEY` value or `/data/.secret_key` from the same
app-state backup. If the original app secret is unavailable, re-import the
original SSH private key and select it for the affected connection or repository.
Borg UI cannot recover a saved private key without the app secret that encrypted
it. Archive sync leaves existing archive records and backup metadata intact
while the key is unreadable; its failed operation records the recovery guidance.

## Automated Configuration Export

Back up `/data` for full Borg UI recovery. In addition, keep an automated
configuration export as a script-friendly migration and audit artifact. It uses
the same borgmatic-compatible format as the Settings > Management >
Export/Import page.

Run the command where Borg UI can read its configured database, for example
inside the Borg UI container:

```bash
mkdir -p /data/config-exports
python3 -m app.scripts.export_config --output /data/config-exports/borg-ui-config.export
```

For a pre-backup script, write a timestamped export before the data volume is
captured:

```bash
#!/bin/sh
set -eu

stamp="$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p /data/config-exports
python3 -m app.scripts.export_config \
  --output "/data/config-exports/${stamp}_borg-ui-config.export"
```

Treat these exports as sensitive because they can contain repository paths and
stored repository passphrases. They do not include users, sessions, API tokens,
logs, encrypted SSH key material, rclone config files, or the generated
`/data/.secret_key`.

## Repository Checks vs Restore Checks

Use both.

| Check | What it proves |
| --- | --- |
| Repository check | Borg can verify repository integrity |
| Restore check | Borg UI can extract data from the latest archive into a temporary directory |

A repository check does not prove your restore path works. A restore check does not prove every old archive is good.

## Restore Checks

Restore checks are configured in:

```text
Schedule > Restore Checks
```

Borg UI selects the latest archive, restores into a disposable directory under `/data`, records logs, and deletes the temporary restore directory when the job finishes.

Restore check modes:

| Mode | Use when |
| --- | --- |
| Managed canary payload | You want a fast default check for every repository |
| Selected probe paths | You want to verify important real files or folders |
| Full archive drill | You want to test extracting the whole latest archive |

A probe path check compares what it restored with the archive: every file under each probe path (folders included) must come back with the same size and SHA-256 that `borg list` reports for the archive, and a probe path that is not in the archive fails the check instead of passing with a warning. The log lists each file that is missing or differs. This runs for repositories Borg UI runs itself (local and SSH, Borg 1 and Borg 2) and, on the agent's host, for repositories run by a managed agent. An agent from before this comparison verifies the extract only, and the check's log says so: update the agent. A probe path check reads its paths from the repository twice (restore and listing), so keep probe paths to a sample of important files rather than whole volumes.

### Coverage

The Coverage table at the top of Schedule > Restore Checks lists every repository you can view, scheduled or not:

| Status | Meaning |
| --- | --- |
| Verified | A restore check passed in the last 30 days |
| Failing | The newest restore check failed |
| Stale | A check passed before, but not in the last 30 days |
| Never verified | No restore check has ever passed |

Each row also shows the schedule and check mode, the last verdict, the next scheduled run, and how many checks passed and failed in the last 30 days. If job history is kept for fewer than 30 days, the counts only cover what is still kept; the last pass is always shown.

Under the last verdict, the table says where that check ran: on the Borg UI host, or on a managed agent (by name). An agent repository's check always runs on its agent; when the agent is offline the check fails rather than running on the host. Repositories Borg UI runs itself over SSH run their checks on the Borg UI host; an agent repository with an SSH URL runs them on its agent. Checks from older versions show "Not recorded". The Restore Checks history has the same "Ran on" column, and the scheduled backup report counts where the checks in its window ran.

### Restore Verification Report

Admins can download the same coverage as a CSV file for auditors from Settings > Monitoring & Reports > Download restore verification (CSV). It needs the backup reports feature. One row per repository: status, schedule, check mode, last verdict and where it ran (`ran_on`: host, agent or unknown, plus the agent name), last pass, next run, and passed and failed checks in the last 30 days, with the window, the time the file was made, and the job-history retention. When history is kept for fewer than 30 days, the counts only cover what is still kept, and the file says so on every row.

### Managed Canary

Canary mode is the safest default. Borg UI adds a small managed payload to backups and later restores it to verify file presence, size, and hash.

If the latest archive was created before the canary payload existed, the check can fail with a missing canary message. Run a new backup once, then run the restore check again.

For a repository that runs through a managed agent, the agent writes the canary payload into a temporary directory on its host for each backup and removes it afterwards. This takes a current agent and, for a Borg 1 repository, Borg 1.4 or newer on the agent's host. Otherwise the payload is left out, and the check says so instead of asking for another backup.

### Probe Paths

Probe-path mode restores archive paths you choose.

Use it for representative files such as:

```text
etc/hostname
srv/app/config.yml
var/lib/app/database.sqlite
```

Paths are archive-relative paths. Use the archive browser in the restore-check dialog when you are unsure.

### Full Archive

Full-archive mode extracts the entire latest archive.

Use it only when you have enough temporary space under `/data` and enough time for the job to finish.

## Recommended Routine

For each important repository:

1. Schedule a managed canary restore check weekly.
2. Add probe paths for the files that matter most.
3. Run a full-archive drill occasionally, during a maintenance window.
4. Review the Coverage table and the failed or warning restore-check jobs in the Restore Checks history.
5. Treat stale restore checks as a recovery risk, not cosmetic noise.

The dashboard does not penalize repositories that never configured restore checks. Once restore checks are configured or have run, failed and stale checks affect repository health. Stale checks warn after 14 days without a successful run and become critical after 30 days.

## Manual Restore Drill

Run this before you need it in an incident:

1. Create a restore staging path, for example `/local/restore-drill`.
2. Open Archives.
3. Select the repository and archive.
4. Select a small but meaningful folder or file set.
5. Restore to the staging path, not over the original source.
6. Verify the restored data with the application or tooling that normally uses it.
7. Remove the staging data after verification.

Use a staging path first. Restoring directly over damaged production data makes mistakes harder to undo.

## During an Incident

1. Stop writes to the damaged source system.
2. Pick the archive from before the damage happened.
3. Restore to a clean staging path.
4. Verify files, ownership, permissions, and application-level consistency.
5. Move or promote the restored data using your normal system tools.
6. Run a fresh backup after the system is healthy again.

If the repository reports a lock, do not break it until you have confirmed no Borg process is still running.

## Borg UI Backs Up Itself

The **This machine** backup plan protects the host Borg UI runs on, and Borg
UI's own state with it. Every snapshot of that plan contains:

| Item | What it is |
| --- | --- |
| `borg-ui-db.sqlite` | SQLite installs: a consistent copy of the database, taken with SQLite's backup API. The live `borg.db`, `-wal` and `-shm` files are never backed up. |
| `borg-ui-db.pg/` | PostgreSQL installs: a consistent copy of the database, one file per table, read in a single snapshot |
| `config.export` | A borgmatic-compatible export of repositories and schedules |
| `secret-key` | The secret key in use when the snapshot was taken (`SECRET_KEY` if set, else the `.secret_key` file). It decrypts the SSH keys and script secrets in the database; a restore puts it back as `.secret_key`, or set it as `SECRET_KEY` |
| `ssh_keys/` | The SSH keys Borg UI uses |
| `borg_keys/` | Keyfiles of repositories that use keyfile encryption |
| `manifest.json` | The Borg UI version and database revision that made the snapshot |
| `rebuild/` | Package lists, cron tables, enabled services and container definitions of the host, for rebuilding it later |

They are staged in `/data/self-backup/staging/` just before each run and
removed after it. If staging fails, the run still backs up the machine's files
and ends with a warning that Borg UI's settings were not included.

Self-backup covers SQLite and PostgreSQL installs. On PostgreSQL, Borg UI
reads its tables over its own database connection: it needs no `pg_dump`, no
extra rights beyond owning its tables, and works with any server version. The
copy holds Borg UI's tables only, nothing else in that database or server.

In a container the host is whatever host root is mounted into it (the default
Compose file mounts `/` at `/local`); the container's own filesystem is never
taken for the host. Without such a mount the plan covers only Borg UI's own
state, and the snapshots stay in the data volume. Docker and Kubernetes are
detected; for another container runtime set `RUNNING_IN_CONTAINER=true`.

The plan and its repository, **This machine (local)**, are ordinary: add
another repository or a cloud copy to the plan the usual way. Both carry a
**System** chip in their lists. Deleting either asks for an extra
confirmation, because Borg UI then no longer protects the machine or itself.
Extra repositories on this plan stay free on every plan.

Set `THIS_MACHINE_ENABLED=false` where This machine has nothing to protect.
Borg UI then shows no This machine card, no first-start welcome (an empty
install opens Quick Start, so **Restore from a Borg UI backup** is not offered
either) and no recovery kit under **Settings > Export/Import**. A This machine
plan set up earlier keeps running as an ordinary plan; delete it or its
schedule if it is no longer wanted.

### The This machine card

The **This machine** card at the top of the Dashboard shows whether the machine
is protected, the last and next snapshot, the space used, the last restore
check, and a bar for each of the last 48 snapshots (taller means more changed).
Click a bar to browse that snapshot and restore from it.

The card also says when something needs you:

- **Same disk.** While every copy sits on the disk it protects, the card says
  so and offers **Add a second disk**, **Add a NAS or server** and **Copy to
  cloud**. A repository added from there joins the This machine plan. **Remind
  me in 30 days** hides the note for 30 days.
- **Skipped folders.** Folders Borg UI could not read in the last run. Only
  admins see them. See
  [Reading every file on the host](installation.md#reading-every-file-on-the-host).
- **Moved host.** After restoring Borg UI onto another machine, the plan's
  folders may not exist there. **Re-point This machine to this host** works
  them out again for the new host and creates a new local repository if the old
  one is gone. The old repository record stays. If it used the default folder
  and nothing else backs up to it, its scheduled checks stop and it is renamed
  **This machine (local, previous host)**; otherwise its name and path do not
  change.
  A renamed repository's **Copy to cloud** stops running on its schedule, so
  the old cloud copy stays as it is. Set up **Copy to cloud** again for the new
  repository, with a different cloud folder.
- **Repository not found.** The repository may be on a disk that is not
  connected. Connect it again and the card recovers by itself. Re-point only if
  Borg UI moved to a new host: it sets the plan's folders and excludes back to
  the defaults.
- **Repository deleted.** If This machine's own repository was deleted, an
  admin can choose one of the plan's other repositories on this machine to take
  its place, or create a new one. A plan that backs up only to a NAS, a server
  or the cloud needs neither: the card follows those backups, and
  **Add a local copy** is optional.

### Restoring files root owns

Borg UI runs as an ordinary user, so restoring a This machine snapshot to its
original place cannot overwrite files that belong to root. Those files are
restored next to the originals instead, as `<path>.restored-<date>`, or under
`/var/backups/borg-ui-restored/<date>/` when the folder they sit in is not
writable either. The finished restore job shows one `sudo cp -a` command per
item to put them back. The restored files belong to the Borg UI user until
then. The command copies them back as root and then gives every file and
folder the snapshot says belongs to another user its owner back with
`chown`. If Borg UI could not read the owners from the snapshot, the job says
so: the copy then leaves everything owned by root, so check the owners and fix
any with `chown`. Restores of other plans work as before.

Installs that upgrade from a version without This machine see a **Protect this
machine** prompt on the card, with a size estimate. Admins set it up with one
click.

### Recovery kit

The snapshots hold everything Borg UI needs, but a fresh install cannot open
them without the repository's location and passphrase. The recovery kit holds
those: one file, `borg-ui-recovery-kit-<hostname>-<date>.borgkit`, with every
repository of the This machine plan (copies off this machine first), the
passphrase or keyfile of each, the SSH key or cloud remote settings needed to
reach it, and Borg UI's secret key.

The file is encrypted with a 24-character recovery code shown once, when you
save the kit. Keep the code apart from the file, in a password manager or on
paper. Without the code the file cannot be opened, and Borg UI cannot show it
again.

- **When it is offered.** As soon as the This machine plan has a copy off this
  machine (a second disk, a server, or a cloud copy), the card asks you to save
  a kit. Until one is saved for the current setup, the card keeps asking.
- **Downloading again.** **Settings > Export/Import > Recovery kit** shows when
  the last kit was saved and downloads a new one. Every download has a new
  code. Older kits keep working.
- **When a kit goes out of date.** When a repository on the This machine plan
  moves, or its passphrase, keyfile, SSH connection or cloud remote changes,
  when a repository is added to or removed from the plan, or when Borg UI's
  secret key changes. An older kit still opens the repositories it lists that
  have not changed; the card asks for a new one so every copy is covered.
  Changing the This machine repository's location, passphrase or SSH
  connection from its edit form asks for confirmation and ends with saving a
  new kit. Repositories outside the plan never touch the kit.
- **When a kit is refused.** If Borg UI cannot read something a repository
  needs (a keyfile, or a cloud remote's settings or key file), it does not
  make a kit that would miss it, and says which one to fix.

## Restore Borg UI from a recovery kit

This is the main way back when the machine Borg UI ran on is lost or
reinstalled. It brings back users and passwords, repositories, plans,
schedules, SSH keys, keyfiles and job history from the newest This machine
snapshot.

1. If the old Borg UI still runs anywhere, turn it off, so both don't write to
   the same repositories.
2. Install Borg UI on the new machine and sign in.
3. On the **Welcome to Borg UI** screen, pick **Restore from a Borg UI backup**.
4. Choose the recovery kit file and type its recovery code. Without a kit,
   pick **I don't have a kit, enter a repository instead** and give the path
   of a This machine repository this server can reach, and its passphrase.
5. Pick a snapshot. The newest is selected. Snapshots made by a newer Borg UI
   are listed but can't be picked: update this Borg UI first.
6. Confirm. Borg UI restarts, swaps the restored settings in before it opens
   its database, and the page reloads on its own. Sign in with the restored
   account.

If the swap fails (for example a database upgrade error), Borg UI puts back
exactly what it had before, starts as it was, and the dashboard says what went
wrong. The previous state of the last successful restore is kept in
`restore-rollback/` in the data folder.

A snapshot goes back into the kind of database it was made from: one from a
SQLite install is restored on a SQLite install, one from a PostgreSQL install
on a PostgreSQL install. On PostgreSQL the new Borg UI must already point at
its database (`DATABASE_URL` or `DB_HOST`); the restore replaces Borg UI's
tables there in one transaction, so it applies completely or not at all. The
PostgreSQL server version may differ from the old one. A session that keeps
one of Borg UI's tables locked makes the restore give up after a few seconds;
it then changes nothing. The backup only reads. The restore drops and creates
Borg UI's tables, so its database role has to own them and be allowed to create
tables in their schema, as it is when Borg UI created them itself. Privileges
on these tables that were granted to other roles are not part of a snapshot;
grant them again after a restore.

From a running Borg UI, **Restore Borg UI settings** on the This machine card
does the same from this machine's own repositories, with no kit. It replaces
everything in this Borg UI too. Files on disk are not touched by it; restore
those from a snapshot with **Browse snapshots**.

Notes:

- Docker restarts the container by itself (`restart: unless-stopped`). Native
  installs restart through the service unit.
- If you set `SECRET_KEY` in the environment, it wins over the restored key.
  Set it to the old value, or remove it so the restored `.secret_key` is used.
- Paths of the old machine stay as they were. If this machine's folders
  differ, the card offers **Re-point This machine to this host**.
- If the only copy that survived is a cloud mirror (rclone), copy that
  repository back to storage this server can reach first, for example with
  `rclone copy`. Then choose **I don't have a kit, enter a repository instead**
  and give its local path and passphrase. Restoring straight from the cloud is
  not supported yet.
- Copies in Borg 2 repositories are skipped for now; the This machine
  repository is Borg 1.

## Rebuild Borg UI by hand

Without a This machine backup, if the Borg UI host is lost but the repositories
survive:

1. Recreate the Docker Compose file and `.env`.
2. Restore the Borg UI `/data` volume, including `borg.db` and `.secret_key`.
3. Mount local repositories and restore destinations at the same container paths as before.
4. Restore SSH access for remote repositories and remote machines.
5. Start Borg UI.
6. Confirm login, repositories, schedules, and remote machines.
7. Run restore checks for critical repositories.

If `/data` is not recoverable, install Borg UI fresh and import the existing repositories again. Existing Borg archives are still usable if you still have the repository data, passphrases or keyfiles, and SSH access. Borg UI job history, schedules, users, saved settings, and encrypted app secrets from the old instance are gone.

## Borg CLI Fallback

Borg UI is not required to restore a Borg repository. If the UI is unavailable, use Borg directly from a machine with repository access:

```bash
export BORG_PASSPHRASE='your-repository-passphrase'
borg list /path/to/repository
mkdir -p /tmp/borg-restore
cd /tmp/borg-restore
borg extract /path/to/repository::ARCHIVE_NAME path/in/archive
```

For SSH repositories, use the same Borg repository URL and SSH key that Borg UI uses.

Use this fallback in your recovery drills too. It proves you are not dependent on the web UI being alive.
