# Restore checks as compliance evidence

Issue: #1174. Date: 2026-12-15. Status: phases 1 to 5 done, agent support for phase 4 included (#1753).

## Problem

Borg UI already runs scheduled restore checks (canary, probe paths, full
archive), keeps their history and alerts on failures. What it lacks is the
part an auditor (ISO 27001, TISAX, SOC 2) asks for: proof, outside the app,
that restore testing exists, runs on a schedule and passes. Today that proof
means opening each repository and taking screenshots.

## Goals

- Restore-check results reach the people who read the scheduled backup report.
- One place shows restore-check coverage across all repositories.
- An exportable report an admin can hand to an auditor.
- Probe-path checks verify content, not only that extraction ran.
- The report says where each restore ran (Borg UI host or agent).

## Non-goals

- Application-level restore tests (bringing up an app and its dependencies).
- Database dump verification. Possible later step, not designed here.

## Phases

| Phase | Scope | Status |
| --- | --- | --- |
| 1 | Restore-check section in the scheduled backup report, with its own toggle | Done (#1741) |
| 2 | Fleet restore-check page: every repository, schedule, last verdict, next run, 30-day coverage | Done (#1742) |
| 3 | Exportable restore verification report (CSV first, PDF after), next to `backup_reports` | Done (#1749) |
| 4 | Verified probe paths: compare restored probe files with the archive's hashes | Done (Borg UI host; agent repositories: #1753) |
| 5 | Where the restore ran: surface agent vs Borg UI host in UI and report | Done (#1752) |

Order follows the issue: (2) report section, (3) fleet page, (1) export.
Phases 4 and 5 need a design pass before they get a plan.

## Phase 1: restore checks in the backup report

### Behaviour

The report built by `build_backup_report` gains a "Restore checks" section,
after "Recent backup activity", when `backup_reports_include_restore_checks`
is on (default on, existing installs included).

Within the report's activity window (the same window "Recent backup
activity" uses):

- **Passed**: restore-check operations that completed in the window with a
  success status (`completed`, `completed_with_warnings`).
- **Failed**: restore-check operations that completed in the window with
  status `failed`. Cancelled and skipped runs are not verdicts and are not
  counted.
- **Never verified**: repositories with no passing restore check ever
  (`Repository.last_restore_check` is empty). A repository whose checks only
  ever failed counts here too.

Then one line per failed run in the window, newest first, with the repository
name and when it finished, and one line per never-verified repository name.
Each list is capped at 10 lines with an "and N more" line, so a large install
does not produce a wall of text.

Example:

```
Restore checks
Window: 2026-12-08T08:00:00+00:00 to 2026-12-15T08:00:00+00:00
- Passed: 12, failed: 1, never verified: 2 repositories
- Failed: Accounting at 2026-12-14T03:10:00
- Never verified: Laptop
- Never verified: Media
```

### Decisions

- **Own toggle, not part of Summary.** The other three sections each have a
  toggle in Monitoring & Reports; a section that cannot be turned off would be
  the odd one out. Default on, so the evidence shows up without setup.
- **All repositories count toward "never verified"**, observe repositories
  included: a restore check reads archives, which observe repositories have.
  The stale-repository toggle for observe repos is about backups, not reads.
- **Window counts come from `operations` rows** (`kind = "restore_check"`),
  by `completed_at`: the window needs every verdict, not only the last pass.
- **"Never verified" comes from `Repository.last_restore_check`**, not from
  `operations`. Job-history retention prunes old operations, so a scan of
  them would call a repository whose last pass is older than the retention
  window "never checked" (CodeRabbit on #1741). `last_restore_check` is set
  only by a passing check and is never pruned. Counting failed-only
  repositories as "never verified" is deliberate: for audit evidence a
  repository that never passed is not verified, and its failures in the
  window are listed above. No new column was needed.
- **The section states its own window**, so it reads correctly with Recent
  backup activity turned off. When `cleanup_retention_days` is shorter than
  the window, a note says older checks are not counted: retention deletes
  operations by age, and keeping restore checks longer would make retention
  kind-specific for one report (CodeRabbit on #1741).
- **No new counts in the API response** of "send report now". The UI shows
  the stale count only; adding fields nobody reads is not needed yet.

### Changes

- `SystemSettings.backup_reports_include_restore_checks` (Boolean, default
  true) plus an Alembic migration.
- Settings API: read, update, and the MCP settings tool's allowed fields.
- `build_backup_report`: the section.
- `MonitoringReportsTab`: a fourth toggle, i18n in every locale, the card
  description names restore checks, and a dark-theme Storybook story.

### Tests

- Unit: the section counts passed/failed in the window, ignores runs outside
  it and cancelled runs, lists never-checked repositories, and is absent when
  the toggle is off.
- Frontend: the toggle loads and saves the new setting.
- Migration: upgrading from every tagged release leaves the toggle on.

## Phase 2: restore-check coverage across the fleet

### Behaviour

Schedule > Restore checks gains a "Coverage" section above the schedule
cards. It lists every repository the user can view, one row each:

- **Status**: `verified` (a passing check in the last 30 days), `failing`
  (the latest verdict is a failure), `stale` (passed before, not in the last
  30 days) or `never_verified` (never passed). A failing latest verdict wins
  over an older pass: the evidence an auditor wants is the current state.
- **Schedule**: the restore-check cron and its timezone, "Paused" when the
  schedule exists but is off, "Not scheduled" when there is none, and the
  check mode (canary, probe paths, full archive).
- **Last verdict**: the status and finish time of the newest
  restore-check operation that reached a verdict (`completed`,
  `completed_with_warnings`, `failed`), and the last pass
  (`Repository.last_restore_check`).
- **Next run**: `next_scheduled_restore_check` while the schedule is on.
- **30 days**: passed and failed verdicts finished in the last 30 days.

Above the table, one line: "N of M repositories verified in the last 30
days", with failing and never-verified counts as chips. When job-history
retention is shorter than 30 days the section says so, as the report does.

### Decisions

- **A section in the existing Restore checks tab, not a new page.** The tab
  already lists the schedules and the run history; a second page for the
  same thing would split it. The tab shows only scheduled repositories today,
  so the coverage table is what shows the unscheduled ones. No sidebar or
  navigation change. Viewers see the table; editing stays with the
  maintenance permission it needs today.
- **One endpoint, `GET /api/repositories/restore-check-coverage`**, scoped to
  the repositories the user can view, instead of one request per repository
  as the tab does for schedules. The rows come from
  `app/services/restore_check_coverage.py`, which phase 3 reuses for the CSV.
- **"Verified" reads `last_restore_check`**, like "never verified" in phase 1:
  a pass pruned by retention is still a pass. The 30-day counts come from
  `operations` and say so in the retention note.
- **A failure pruned by retention is not seen** (CodeRabbit on #1742). With
  `cleanup_retention_days` under 30, a failed check can be deleted while an
  older pass inside the window remains, and the row reads `verified`. Keeping
  the newest verdict on `Repository` would close it but needs a column and a
  migration for a setup the table already flags: the retention note says
  older failures are not seen. Revisit with phase 5, which records more on
  each check anyway.
- **The last pass is the newer of `last_restore_check` and the newest
  passing operation** (CodeRabbit on #1742): a check finishing between the
  two reads updates the row, not the copy in memory. `failing` needs a
  failure newer than that last pass, so a pass whose operation was deleted
  still beats an older failure.
- **Fixed 30-day window.** The issue asks for 30-day coverage; a picker is
  not needed until someone asks for another window.

### Tests

- Unit: each status, the 30-day counts ignore older and cancelled runs, the
  latest verdict is the newest by finish time, a viewer sees only permitted
  repositories, a non-viewer sees none.
- Frontend: the section renders rows and the summary line; a dark-theme
  Storybook story.

## Phase 3: restore verification report (CSV)

### Behaviour

Settings > Monitoring & Reports gains "Download restore verification (CSV)"
next to "Send report now". It downloads
`restore-verification-YYYY-MM-DD.csv` from
`GET /api/settings/backup-reports/restore-checks.csv`: one row per
repository, sorted by name, with the phase 2 coverage fields:

```
repository,repository_path,status,schedule,schedule_timezone,schedule_enabled,check_mode,last_verdict,last_verdict_at,last_passed_at,next_run,passed_30d,failed_30d,history_retention_days,history_shorter_than_window,window_start,generated_at
```

### Decisions

- **Same gate as "Send report now"**: admin only, `backup_reports` plan
  feature. The file covers every repository, which only admins can see
  whole.
- **One row per repository, not per run.** The phase 2 rows already carry
  the verdicts an auditor asks about; a per-run log can follow if one asks.
  The window and generation time sit on every row, so the file stands alone
  in a spreadsheet.
- **Cells that start with `=`, `+`, `-`, `@`, tab or carriage return get a
  leading `'`** (OWASP CSV injection): repository names are user input.
- **Every row states the job-history retention** and whether it is shorter
  than the 30-day window (CodeRabbit on #1749): with short retention the
  counts miss pruned checks, failures included, and the file must say so as
  the coverage table does.
- **RFC 4180 output:** CRLF records, and cells holding a delimiter, quote or
  line break are quoted.
- **PDF later**, as the spec order says.

### Tests

- Unit: columns and values per status, formula cells escaped, content type
  and filename, admin only, plan gate.
- Frontend: the button downloads the file under the server's filename, and
  is disabled without the plan.

## Phase 4: verified probe paths

### Background

Today a probe-path check passes when `borg extract` of the selected paths
exits cleanly. Nothing compares the restored bytes with what was backed up,
so a check can pass on a path that came back empty or was excluded from the
archive. The canary mode already does what an auditor wants (a manifest of
sizes and SHA-256 hashes written at backup time, compared after restore, in
`app/services/restore_check_canary.py`); probe paths need the same for real
data.

Options to weigh in the design pass:

1. **Hash at backup time.** Before `borg create`, hash the selected paths on
   the source and store the manifest next to the backup run. Exact, but it
   reads every probe file twice per backup, needs agent support for agent
   repositories (the agent reads the source, not Borg UI), and a file that
   changes between hashing and Borg reading it gives a false failure.
2. **Hash from the archive.** After a backup, hash the probe paths with
   `borg extract --stdout` (or the archive index, if it keeps chunk ids) and
   compare at restore-check time. No source access, works for every
   repository kind, but it proves Borg returns the same bytes twice, not
   that the archive matches the source.
3. **Compare with Borg's own metadata.** `borg list --format` gives size and
   mtime per item (Borg 2 can give a content hash); the check compares the
   restored files against them. Cheapest, no second read, but size and mtime
   are weak evidence.

Leaning in the design note: option 2 for every repository, since Borg's
chunk hashes already cover source fidelity at backup time.

### Behaviour

After a probe-path check's extract succeeds (exit 0 or a warning), Borg UI
lists the same probe paths in the same archive with
`borg list --json-lines --format {size}{sha256}{isoctime}` (Borg 1 and Borg 2 give the
same keys) and compares every listed item with the restored copy:

- An item with a content hash (a regular file) must exist in the restore
  directory with the same size and SHA-256.
- Any other item (directory, symlink, device) must exist.
- Every probe path must match at least one item in the archive.

Any mismatch, missing file or probe path absent from the archive fails the
check, with the message `Probe path verification failed: ...` and one log
line per problem (the first 20, then a count). A pass logs
`Verified N file(s), B bytes against the archive's SHA-256`, and the
operation's `result.probe_verification` keeps `files`, `bytes`, `missing`,
`mismatched` and `absent_paths` counts.

### Decisions

- **Option 2, with the manifest read at check time, not stored after the
  backup.** Both read the hashes from the archive. Hashing after every
  backup would add a second read of the probe paths to every backup and a
  table for the manifest, and would detect nothing more: Borg verifies each
  chunk's id when it reads it, so an archive that changed between the two
  reads fails the read either way. What the check lacked is the comparison of
  the restored bytes with the archive and a probe path that is not in the
  archive, and the check-time listing gives both. Like option 2, it does not
  prove the archive matches the source; Borg's chunking covers that.
- **No manifest table.** Nothing is stored between backup and check; the
  per-run summary sits in `operations.result`.
- **No limit on probe paths or bytes.** Probe paths are a sample the user
  chose, and the extract already reads them; the listing reads them once
  more from the repository and the hash pass once more from local disk. A
  probe path on a large directory makes the check about twice as long. A
  byte budget can follow if someone hits it.
- **Directories recurse.** `borg list` with a path lists everything under
  it, and every file found is compared. A directory probe path whose files
  all come back intact passes.
- **A probe path not in the archive fails the check**, instead of today's
  warning exit (Borg's "never matched" warning): a check that verified
  nothing is not evidence. The log names the path.
- **Borg UI host only in the first slice.** Local and SSH repositories, Borg 1 and
  Borg 2, through `BorgRouter.build_archive_items_command(content_hashes=True)`
  (Borg 2 keeps its own builder). Agent repositories keep today's
  extract-only check and their log says so: the restored files are on the
  agent, so the comparison needs an agent verify kind (`probe_hashes`, like
  `canary`) and a managed agent release. That is the follow-up below.
- **Every listed item is compared** (CodeRabbit on #1754). The listing is
  Borg's own selection for the same paths the extract used, so a
  pattern-style probe (`sh:`, `re:`, `pp:` ...) needs no matching here. A
  literal probe is normalized as Borg reads it (`./etc`, `etc//x/` and a
  leading `/` name `etc`) and is "not in the archive" when nothing lies
  under it. A pattern probe beside other probes gets a listing of its own
  (no hashes, metadata only) and is "not in the archive" when that is
  empty; alone, the combined listing is its own.
- **Restored files are made readable first.** Extract keeps the archived
  modes; the disposable restore directory is opened (`u+rwx` directories,
  `u+r` files) so a mode-000 file is still compared, not reported missing.
  The restore root itself is reset to `0700` before the listings, which
  run in it (Borg 1 applies an archived `.` directory's mode to it).
- **A cancel wins over a read error** raised while hashing: the check ends
  cancelled, with no failure notification.
- **Borg 1 hard links** list with no digest and the original's path in
  `source`: they are compared with the original's size and digest, which a
  second listing fetches when the original is outside the probe paths
  (named `pf:<path>`, so a name starting with `-` is no option). A link
  whose original is not found fails.
- **Names that are not UTF-8**: Borg 2 gives the exact bytes in `path_b64`,
  which is read instead of `path`. Borg 1 only writes `?` for each byte it
  cannot show: the restored tree is searched for the names that read so, and
  each listed item takes one of them. Equal items share one, because Borg lists
  a file once for each source that holds it; two files that read alike
  and share content and change time therefore count as one.
- **Hashing runs in a worker thread**, so a large probe does not stall the
  API on the event loop.
- **Full-archive mode is not hashed**: it already reads every item, and a
  second full read would double the check for no new evidence.

### Agent repositories (#1753, done)

The agent restores into a directory only it can read, so the comparison
has to run there. Shape: the restore job's `verify` gains
`{"kind": "probe_hashes", "paths": [...]}`; the agent runs the same
`borg list --json-lines --format {size}{sha256}{isoctime}` after its extract, compares
with the code in `app/services/restore_check_probe.py` (copied into the
agent package, which does not import the server), and reports the summary
and problem lines in its result. `_apply_agent_restore_check_result` maps a
reported problem to `failed`. The server sends the kind only to agents that
advertise it in their capabilities (`repository.restore.probe_hashes`), so
older agents keep the extract-only check. Needs a managed agent release.

- **A verdict without counts is an extract-only check.** An older agent
  answers "verified" to a kind it does not know, so a result without the
  summary is logged as not compared and stores no `probe_verification`.
- **The agent reads nothing outside its restore directory:** an item reached
  through a restored symlink or `..` counts as missing.
- **Listing and hashing report a keepalive and stop on a cancel**, as the
  extract does.

### Tests

- Unit: the comparison passes on an intact restore; fails on a changed
  byte, a missing file, a missing directory and a probe path absent from the
  archive; recurses into directories.
- Service: a probe check runs the listing after the extract, fails on a
  mismatch, records the summary; a canary or full-archive check does not
  list; an agent probe check logs that content is not compared.
- Router: the Borg 1 and Borg 2 commands carry the format keys.

## Phase 5: where the restore ran

### Behaviour

When a restore check starts, its operation records where it runs:
`execution_mode` is `agent` when the check is delegated to a managed agent
and `server` when the Borg UI host runs Borg, and an agent run also keeps
`params.agent_id` and `params.agent_name` (the name as it was then: an
agent can be renamed or deleted later). Every reader maps that to one word,
`ran_on`: `host`, `agent` or `unknown`, plus the agent name.

- **Coverage rows** (`last_verdict`) gain `ran_on` and `agent`; the table
  shows it under the verdict's time.
- **CSV** gains `ran_on` and `agent` after `last_verdict_at`; the agent
  name is escaped like a repository name (user input).
- **History table** (Schedule > Restore checks) gains a "Ran on" column.
- **Scheduled report**: a "Ran on" count line after the passed/failed line
  (`- Ran on: Borg UI host 9, agent 3, not recorded 1`), and each failed
  line names where it ran.

### Decisions

- **Option 1, recorded on the operation; no migration.** `operations`
  already has `execution_mode` and a `params` JSON column, so the agent id
  and name sit in `params` next to the check's other inputs.
- **No fallback to the host when the agent is offline.** The service never
  falls back today: an unclaimed agent job times out and the check fails,
  recorded as an agent run. A silent host run would be the wrong evidence
  for a repository whose real restore happens on the agent. Kept as is.
- **SSH repositories read `host`.** Borg runs on the Borg UI host and the
  restored files land there; the data coming over SSH is the repository's
  location, which the row already shows. `remote_ssh` is not used.
  An agent repository with an SSH URL reads `agent`: the agent runs Borg.
- **The agent recorded is the one the restore is queued on** (CodeRabbit on
  #1752). The start records the repository's agent; when the repository
  moved to another agent while the archives were listed, the queued restore
  job's agent replaces it. Each record is committed before the agent wait,
  which expires the session's objects.
- **Old rows read `unknown`, no backfill.** Rows copied from the legacy job
  tables carry `execution_mode = server` whatever ran them, so `ran_on`
  ignores the column on rows with `params.legacy_id`. Manual and scheduled
  checks from before this phase carry none and read `unknown`. Post-backup
  checks have recorded the executor at creation since September
  (`start_inline_maintenance`, for the runtime reaper): they read `host` or
  `agent`, the agent without a name. A backfill from `agent_jobs` would be
  exact only for agent jobs still kept: they are pruned with job history,
  and a missing one cannot prove a host run. Unknown ages out with
  retention.
- **A check taken up again after a restart** names the agent of its kept
  restore job: the first process may have stopped between queueing that job
  and saving its agent. The name saved then stays when the ids match.

### Tests

- Unit: an agent check records `agent` with the agent's id and name; a local
  and an SSH check record `server`; legacy and unrecorded rows read
  `unknown`; coverage rows, CSV and report section carry the words.
- API: the history endpoint returns `ran_on` and `agent`.
- Frontend: the history column and the coverage caption render each value;
  a Storybook story shows host, agent and unknown in light and dark.
