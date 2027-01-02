# Borg operations end-to-end suite

Runs backup, check, compact, prune, delete and restore through the HTTP API of
a live Borg UI server with real Borg, on Borg 1 and Borg 2, on local
repositories and on repositories reached over SSH, and checks what the job,
the repository and, for a restore, its destination look like afterwards. It
covers the server-side process handling of these operations: how a job ends
when Borg succeeds, warns or fails, and what a cancel leaves behind. It also
mounts archives and unmounts them, and runs the restore check.

## Run it

```bash
tests/borg_ops/run.sh                # both Borg majors, every case
tests/borg_ops/run.sh 1              # Borg 1 only
tests/borg_ops/run.sh 2 -k cancel    # Borg 2, cases with "cancel" in their name
tests/borg_ops/run.sh -k "borg1-prune-warning or pre-cancel"
```

Only Docker is needed. `run.sh` starts the runtime base image the `Dockerfile`
pins, with the checkout mounted read-only and a Redis beside it, the way the CI
smoke jobs run. Inside, `inside.sh` installs `requirements-dev.txt`, starts an
sshd for the SSH cases (below), starts the server with `uvicorn` on SQLite, and
runs pytest.

Leading `1` / `2` select the Borg majors; everything after them goes to pytest.
A full run of both majors takes a good half hour.

The server runs offline (`ACTIVATION_SERVICE_URL=""`, no start-up licence
sync): it never contacts the licence server and never starts a trial.

### Borg 2

Borg 2 is a Pro feature, so its cases need a plan. The suite takes one from two
environment variables and imports it offline:

| Variable | Content |
|---|---|
| `BORG_UI_E2E_INSTANCE_ID` | the instance id the entitlement was issued for |
| `BORG_UI_E2E_ENTITLEMENT` | the signed entitlement document, as JSON (`payload`, `signature`, `key_id`) |

Both come from an instance that was activated once with a licence key: the
instance id is in its `licensing_state` table, the document is what the licence
server returned. An entitlement is bound to its instance id, and a fresh
database has a random one, so the suite writes the given id into the test
server's database and then posts the document to
`POST /api/system/licensing/import`. Nothing is activated, refreshed or
released at the licence server, the values are never printed, and the test
database that holds them is deleted when the run ends.

Without the variables the Borg 2 cases are reported as skipped, with that
reason. With variables that do not give Borg 2, they fail; so does any major
whose Borg binary the server does not find.

### The SSH target

The repositories reached over SSH lie on an sshd that `inside.sh` starts in the
same container, on `127.0.0.1:2222` (`BORG_OPS_E2E_SSH_PORT`):

- The image has `ssh` but no `sshd`; `inside.sh` installs `openssh-server`
  (a few seconds).
- It logs in as a user `borgops` whose home is in the run's work dir, so Borg's
  config, cache and security dirs on the remote side go with the run. The
  repositories lie under that home: same machine, other path and owner.
- Host key, `sshd_config` and `authorized_keys` are the run's own, in the work
  dir. Keys only; the server's SSH key is made through its API, authorised
  there, and the server pins the host key in its own data dir. Nothing of the
  machine's SSH setup (`~/.ssh`, `/etc/ssh`) is read or changed.
- The remote `borg serve` runs through the same shims as the server's Borg
  (`SetEnv PATH` in the sshd's configuration), so a case can steer it too (see
  "How it is built").
- A user, a package and `/run/sshd` change the system, so this happens only
  where `BORG_OPS_E2E_IN_CONTAINER=1` says the machine is the suite's own
  container: `run.sh` and the CI job set it. Anywhere else, and when the sshd
  does not come up, the SSH cases fail with the reason; they are never skipped.

Two runs on one machine do not meet: each `run.sh` has its own container and
network, so the server's port and the sshd's are its own.

### FUSE

Archive mounts need `/dev/fuse` and `CAP_SYS_ADMIN`. `run.sh` gives the
container the narrow rights `docs/installation.md` names (`--device /dev/fuse
--cap-add SYS_ADMIN --security-opt apparmor=unconfined`), not `--privileged`;
the CI job sets the same. `inside.sh` mounts and unmounts an empty repository
as the server's user before it starts the server, and ends the run with the
reason when that does not work: a missing FUSE is a failure, never a skip.

### The server's user

In the container the server runs as `borg`, as the image's entrypoint starts it,
while `inside.sh` and pytest are root. So Borg runs without root too, and a
mount goes through the setuid `fusermount3`. Anywhere else the server runs as
the user who called `inside.sh`.

### CI

The job `E2E / Borg operations` in `.github/workflows/tests.yml` runs
`inside.sh` in the runtime base image, with `BORG_OPS_E2E_IN_CONTAINER=1` for
the sshd and the FUSE rights as container options. Borg 1 always runs. Borg 2 runs when the
repository has the two secrets `BORG_UI_E2E_INSTANCE_ID` and
`BORG_UI_E2E_ENTITLEMENT` (same content as the variables above); without them,
and on pull requests from forks, which never see secrets, its cases are
reported as skipped and the job stays green. The backend log is uploaded as an
artifact, with the sshd's log.

## What a run reports

Every case is named `<major>-<operation>-<course>`, and
`<major>-ssh-<operation>-<course>` on a repository reached over SSH (or
`<major>-<hook>-<course>` for the backup hooks, `<major>-<hook>-restore-<course>`
for the restore hooks, `<major>-notify-check-<course>` for the notifications of a
check, `<major>-delete-cancel_finished` for the delete cancel,
`<major>-prune-preview` for the preview of a prune,
`<major>-restore_check-<mode>-<course>` for the restore check, `<major>-mount-<course>` and
`<major>-ssh-mount-<course>` for the archive mounts), for example
`borg2-prune-warning`. The run ends with a table of all cases per major and pytest's summary line, which counts passed,
failed and skipped separately. No case passes without having run: Borg 2
without a licence is a counted skip with its reason; a major whose Borg binary
the server does not find fails, and so does a cancel case whose cancel window
does not open.

| Axis | Values |
|---|---|
| Repository | local; over SSH: `success`, `failure`, `cancel_mid_run`, `second_cancel` of every operation but restore, and the backup's `cancel_finished` and `cancel_dense_output`; every mount case but `unknown_id`; the restore check's `success` and cancels |
| Operation | backup, check, compact, prune, delete, restore (the whole archive into a new local directory) |
| Course | `success`, `warning` (Borg exit code 1), `failure` (exit code 2), `early_cancel` (while Borg is starting), `cancel_mid_run` (while Borg holds the repository lock), `second_cancel` (two cancels in a row) |
| Backup hooks | pre and post hook from the script library: `success`, `failure`, `cancel` while the script runs (a pre hook: the backup is cancelled; a post hook: the backup is done, the cancel is refused and the hook ends by itself) |
| Skipping hooks | `pre-skip`: a pre hook marked as skip fails, the job reads `skipped`; `pre-failure_then_skip`: a hook that does not allow a failure failed before it, the job reads `failed`. Borg never starts, and a post hook hears `skipped` |
| Backup cancels | `cancel_finished` and `cancel_finished_warning` (Borg has written the archive: the job keeps the verdict of Borg's exit code), `cancel_operation_route` (through `/api/operations/{id}/cancel`), `cancel_dense_output` (Borg writes without a pause and goes on while it stops), `cancel_before_borg` (the run waits for its turn on the repository and has not started Borg) |
| Restore hooks | pre and post hook from the script library: `success`, `failure` (a pre hook: Borg never starts, the job reads `failed`; a post hook: the files stay, the job reads `failed`); `pre-restore-cancel`: a cancel while the pre hook runs, Borg never starts and the job reads `cancelled`. A post hook hears how the restore went |
| Restore | `encrypted`: from a repokey repository with a passphrase. Cancels: `cancel_finished`: Borg has written every file when the cancel arrives; the job ends `cancelled` and the files stay. `cancel_operation_route` (through `/api/operations/{id}/cancel`) and `cancel_restore_route` (through `/api/restore/cancel/{id}`) while Borg holds the repository, `cancel_dense_output` (Borg writes without a pause and goes on while it stops). `dense_output`: Borg writes without a pause, then extracts and ends with exit code 0; the job completes and the server answers within five seconds all along |
| Delete cancel | `cancel_finished`: Borg has removed the archive when the cancel arrives. The job ends `cancelled`, the archive is gone and its backup job is marked (Borg 1), and on Borg 2 the compact that would free its space is not started |
| Mount | `archive` (one of two) and `repository` (both): what each archive holds is readable through the mount, the mount is listed, and it belongs to the server's user. `second`: the same archive mounted twice gets two mount points, and the first unmount leaves the other readable. `busy_unmount` and `busy_forced_unmount`: a file below the mount is open; both go through. `failure`: an archive Borg does not find. `timeout`: Borg waits at its start for longer than the mount timeout; `timeout_repository_open`: it has the repository open and locked by then. `unknown_id`: the unmount answers 404 |
| Restore check | `canary`, `probe_paths` and `full_archive`, each with `success` and `cancel_extract` (a cancel while Borg extracts). `canary-success`: an archive without the canary asks for a backup, the next backup's archive completes. `probe_paths`: the counts of the comparison are on the job; `absent` (one probe path is not in the archive), `listing_failure` and `cancel_listing` (the listing after the extract fails, or is cancelled), `hard_link` (a hard link to a file outside the probe paths, both with names that are not UTF-8). `full_archive`: every file of the archive was restored before the check removed it; `warning` and `failure` |
| Prune preview | what Borg's dry run says about every archive is in the answer, and no archive is removed |
| Check notifications | `failure`: a check that failed sends one notification (Borg 1; a Borg 2 check sends none); `cancel`: a check the user cancelled sends none |

A restore that ended well has written every file of the source into its
destination, under its full path, with its content, and nothing else. After a
failure or a cancel the suite asserts nothing about the destination: the
server does not clean it up, and what is there is what Borg had written.

A prune or delete that ended well has marked the backup jobs of the archives it
removed, and no others (Borg 1; on Borg 2 the archives of a series share a name,
so none is marked).

After every restore check, whichever way it ended, the temporary directory it
restored into is gone.

After every unmount, and every mount that failed, nothing is mounted or listed,
the mount directory is gone, no process of the mount is left (over SSH: on
neither side), no lock of an ended process is left, and a check on the
repository succeeds.

After every cancel that stops a job before Borg has changed the archives a case
checks the same things: the job ends `cancelled`, no
process of the job is left (over SSH: no Borg and no `ssh` on the server, and
the remote `borg serve` ends by itself once its call is done), no lock of an ended process is left, the repository
does not report the job as running, the archives are as before and no
backup job is marked as without its archive, and a check on the repository
succeeds.

## How it is built

```
drivers.py            BorgDriver, Borg1Driver, Borg2Driver
client.py             HTTP client; what both majors share (job status, cancel)
scenarios.py          the operations table and the steps the cases share
test_operations.py    operation × course
test_backup_hooks.py  hook × course, hooks that skip the backup
test_backup_cancel.py  the cancels only a backup has
test_delete_cancel.py  a cancel that reaches a delete which has done its work
test_restore.py       a restore from an encrypted repository, the cancels only a restore has
test_restore_check.py  the restore check: its three modes, and its cancels
test_restore_hooks.py  pre- and post-restore hook × course
test_mount.py         archive mounts: read, unmount, busy, refused, timed out
test_check_notifications.py  who hears of a check that failed or was cancelled
test_prune_preview.py  the preview of a prune lists every archive
notifications.py      a webhook that receives the server's notifications
control.py            tells a Borg command to hold or to end with an exit code
borg_shim/            the part of that which runs inside Borg
conftest.py           fixtures (repository local or over SSH), licence import, result table
```

**One suite, one driver per Borg major.** The cases are written once against
`BorgDriver` and run once per major. A driver holds only what differs: the
routes (`/api/repositories/…`, `/api/backup/…`, `/api/archives/…` against
`/api/v2/…`), how an archive is addressed (name against id; in a restore, name
against the `aid:` selector), where a mount shows an archive's files, the Borg command
that lists the archives, where Borg keeps its locks, whether a failed check sends
a notification, whether a backup job is marked when its archive is removed, and
whether the server can run the major. Do not add a second test file or a `_v2`
helper for a major: add to the driver interface, or add a case.

**A cancel window that does not depend on speed.** The server gets `borg` and
`borg2` shims first on its `PATH`. They run the real Borg with
`borg_shim/sitecustomize.py` loaded, which reads instructions a case writes for
one command on one repository:

- `hold`: wait once the repository is open and locked, before the command does
  its work. The case cancels while Borg holds the lock. The lock is taken
  0.2–2 s after the job starts; the hold is 600 s, so a cancel that does not
  end Borg shows as a job that never ends.
- `dense_output`: during that wait write log lines without a pause, and a
  megabyte more once the cancel's signal has ended it. That is more than the
  pipe and the server's buffer hold, so Borg can only shut down in time if the
  server reads on.
- `hold_at_start`: wait before Borg has loaded, for a cancel right after the
  start.
- `hold_at_end`: run the command for real, then wait before the process exits.
  The cancel's signal only ends the wait, and Borg ends with its own exit code.
- `exit_code`: run the command for real, then end with this exit code, for the
  warning and failure courses.

`cancel_before_borg` needs no hold inside the server: an archive listing whose
Borg is held has the repository's turn, the backup waits for it, and the case
ends the listing once the server has taken the cancel.

A `hold` also ends when the case releases its instruction.

**Over SSH** Borg 1 opens and locks the repository in the `borg serve` on the
other side, so that is where a `hold` has to happen. The shim of the client
names its instruction in the environment of its `ssh`
(`-o SetEnv=BORG_OPS_E2E_INSTRUCTION=…`, the one variable the suite's sshd
accepts), and the shim of that `borg serve` applies the hold and records its
PID. The name on the `ssh` command line is also how a case finds the job's
`ssh` on the server. `exit_code`, `hold_at_start` and `hold_at_end` act on the
client, whose exit code the server sees. Borg 2 opens the repository in the
client, so its hold happens there as for a local repository.

In a `hold`, Borg handles the server's signal as it would during real work and
releases its lock itself. The shim also records the PIDs of the Borg processes it matched,
which is how a case knows that none is left.

This needs a Borg that runs as a Python script (the runtime image, a pip or
distribution package). With a single-file binary the shim has no effect, and
the cases that need it fail saying so.

## Limits

- The suite reads the repositories, the server's database and its processes
  directly, so it runs on the same machine as the server (in the container).
  It is not collected by a bare `pytest`; `inside.sh` sets what it needs.
- Not covered: a server that runs as root (`PUID=0`), SSHFS mounts,
  mounts that outlive a server restart, restore to or from SSH, restore of selected paths,
  backups of a remote source, This machine, managed agents. Repositories over
  SSH only with key logins, on the suite's own sshd.
- On Borg 1 a repository over SSH stays locked after a cancelled check or
  compact until the remote `borg serve` has finished its current call: it
  notices that its client has gone only then. Borg 2 is not affected. The
  cases release their hold and wait for that end.
