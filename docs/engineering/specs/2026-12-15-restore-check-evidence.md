# Restore checks as compliance evidence

Issue: #1174. Date: 2026-12-15. Status: phase 1 in progress.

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
| 1 | Restore-check section in the scheduled backup report, with its own toggle | In progress |
| 2 | Fleet restore-check page: every repository, schedule, last verdict, next run, 30-day coverage | Not started |
| 3 | Exportable restore verification report (CSV first, PDF after), next to `backup_reports` | Not started |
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
