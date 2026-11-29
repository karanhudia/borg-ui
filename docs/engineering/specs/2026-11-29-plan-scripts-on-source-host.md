# Plan scripts on the source host

Issue: https://github.com/karanhudia/borg-ui/issues/1590

## Intent

A backup plan whose source is a remote SSH machine needs pre/post steps on
that machine (stop a service, flush a cache, clean up afterwards). Plan-level
scripts always run inside the Borg UI container today, so users write their
own SSH wrapper and bypass Borg UI's stored keys and host-key checks.

## Goals

- A plan-level pre/post script can run on the plan's remote source host,
  over the SSH connection Borg UI already stores.
- The Scripts step shows where each script will run.
- Docs state the default (Borg UI server) and how to switch.

## Non-goals

- Plans whose remote sources span several SSH connections. The option is not
  offered there.
- Agent plans. Agent hooks already run on the agent's machine.
- Repository-level hooks and legacy `pre_backup_script_id` fields.
- Per-source scripts on plain remote file sources (approach B below).

## Anti-goals

- A script silently running in the container when the user chose the source
  host. If the host cannot be resolved at run time, the hook fails with a
  clear message.

## Approaches

- **A. "Run on" toggle on plan-level scripts (picked).** One column on
  `backup_plan_scripts`, a control in the Scripts step, reuses
  `_execute_remote_source_script`. Limited to single-host plans.
- **B. Scripts per remote file source.** Copies the database/container/app
  `script_execution_target` pattern into the source dialog. Handles multi-host
  plans but adds a second place for scripts and grows a 2,100-line dialog.

Picked A: smaller, matches what the reporter asked for, and keeps scripts in
one place.

## Design

- **Model:** `backup_plan_scripts.execution_target`, string, not null,
  default `"server"`; values `"server" | "source"`. Alembic migration.
- **API:** plan create/update accepts and returns `execution_target` per
  script hook. Validation rejects `"source"` unless the plan's sources include
  at least one `remote` location and all remote locations share one
  `source_ssh_connection_id`, and rejects it on agent hooks.
- **Execution:** in the plan hook runner, a hook with `"source"` resolves the
  plan's single remote SSH connection and runs through
  `_execute_remote_source_script` with the same env (including
  `BORG_UI_SOURCE_*`) and parameters. If the connection is gone, the hook
  fails with a message naming the problem; `continue_on_error` /
  `skip_on_failure` apply as usual.
- **UI (Scripts step):** each assigned script gets a compact "Run on" select
  (Borg UI server / `<connection name>`), shown only when the plan has a
  single remote SSH host. Changing the plan's sources so the condition breaks
  resets targets to server. The Review step shows the target. Storybook story
  covers the single-host state.
- **Docs:** `docs/script-parameters.md` (or the scripts doc it links to) gains
  a short "Where scripts run" section.

## Left to the builder

- Exact placement and copy of the select within the script row.
- Whether the run-time "connection gone" path is reached via the existing
  resolver helpers or a small new one.
