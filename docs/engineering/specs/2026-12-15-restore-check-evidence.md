# Restore checks as compliance evidence

Issue: #1174. Date: 2026-12-15. Status: phases 1 to 3 done; phases 4 and 5 need design.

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
| 3 | Exportable restore verification report (CSV first, PDF after), next to `backup_reports` | Done |
| 4 | Verified probe paths: hash selected paths at backup time, compare after restore | Needs design |
| 5 | Where the restore ran: surface agent vs Borg UI host in UI and report | Needs design |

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

## Phase 4: verified probe paths (design note, not designed)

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

Leaning: option 2 for every repository, since Borg's chunk hashes already
cover source fidelity at backup time and option 1's agent and race costs are
high. Open questions: where the manifest lives (a details row on the backup
operation, a new table), how many probe paths and bytes are allowed before
the hashing cost matters, whether directories hash recursively, and how a
path missing from the archive is reported (failure or warning).

## Phase 5: where the restore ran (design note, not designed)

An auditor reading the report cannot tell whether a restore check exercised
the Borg UI host or the machine that would really restore (a managed
agent). The service already branches on this
(`RestoreCheckService._execute_agent_restore_check` versus the local path),
and `operations.execution_mode` has the vocabulary (`server`, `remote_ssh`,
`agent`, `rclone`), but restore-check operations do not record it, and the
agent's name is not kept on the operation.

Options to weigh in the design pass:

1. **Record it on the operation.** Set `execution_mode` (and the agent id,
   through the agent job the check already queues) when the check starts;
   the coverage rows and the CSV gain `ran_on` and `agent` columns, the
   history table a column. Historical rows stay unknown.
2. **Derive it from the repository.** Read `is_agent_executor(repository)`
   when building the report. No schema change, but it describes where the
   next check would run, not where a past one did, which is the wrong
   evidence once a repository moves between host and agent.

Leaning: option 1. Open questions: whether a check that falls back to the
host when the agent is offline is a failure or a host run, how SSH
repositories read (the Borg UI host runs Borg, the data comes over SSH), and
whether old rows show "unknown" or are backfilled from the agent job table.
