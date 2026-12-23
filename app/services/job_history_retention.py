"""Retention for job history stored in the database.

Log *files* on disk already have retention (log_manager: age + total-size
caps), but the database side has none: every agent log line becomes an
agent_job_logs row, every finished job keeps its row (and often an inline
`logs` text copy) forever. Measured on real installs, agent_job_logs alone is
~90% of all rows, and on SQLite the file grows without bound.

The log save policy and two windows, all from SystemSettings and all
user-visible:

  log_save_policy         Applies to the database exactly as to the files:
                          log content of outcomes the policy does not keep
                          (e.g. clean successes under failed_and_warnings) is
                          dropped at the next pass regardless of age. What
                          the policy keeps is what log_policy's read side
                          shows, so a success whose output carries a warning
                          marker keeps its log.

  log_retention_days      Log *content* older than this is dropped: agent
                          job log rows are deleted, inline `logs` columns are
                          cleared. Same window the log files use, so the DB
                          copy never outlives the file it mirrors.
  cleanup_retention_days  Job *rows* older than this are deleted — every kind
                          of job record, plan runs and script executions
                          included, regardless of status (see _older_than for
                          why that is safe). Not optional by design: an
                          unbounded job table is never what anyone wants, so
                          only the window moves.

A pruned or deleted archive does not take its backup job with it: the row
is the record that the backup ran (the dashboard timeline and the plan
history are built from it), so it is marked with archive_pruned_at and
falls with cleanup_retention_days like everything else. The log content
follows the two windows above as before.

Deletes are chunked so SQLite never holds a giant transaction;
DB-level FK actions (agent_job_logs CASCADE, script_executions CASCADE,
various SET NULL) handle the children — SQLite connections run with
PRAGMA foreign_keys=ON (see database.py).

Note for SQLite operators: DELETE frees pages for reuse but does not shrink
the file; the manual cleanup endpoint runs VACUUM for that.
"""

from __future__ import annotations

import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.core.borg_major import is_borg2
from app.config import settings as app_config
from typing import Any, Dict, Iterable, Optional

import structlog
from sqlalchemy import case, exists, func, or_, select
from sqlalchemy.orm import Session

from app.services.log_policy import (
    DEFAULT_LOG_SAVE_POLICY,
    LOG_SAVE_POLICIES,
    WARNING_MARKERS,
    job_has_logs_by_policy,
)

from app.database.models import (
    AgentJob,
    AgentJobLog,
    AvailabilityScheduleSkip,
    BackupPlanRun,
    Operation,
    OperationBackupDetails,
    OperationBackupRetryLineage,
    OperationRcloneDetails,
    OperationWipeDetails,
    Repository,
    RepositoryWipeJob,
    ScriptExecution,
    SystemSettings,
    utc_now,
)

logger = structlog.get_logger()

# Rows deleted / updated per transaction. Keeps SQLite write transactions (and
# their locks) short; Postgres does not care either way.
CHUNK_SIZE = 1000

DEFAULT_LOG_RETENTION_DAYS = 30
DEFAULT_CLEANUP_RETENTION_DAYS = 90

# Job-history tables whose rows fall with cleanup_retention_days — every kind
# of job record, including plan runs and script executions. Deleting a plan
# run cascades its run-repository links and hook executions at the DB level.
# (model, inline log columns cleared at log_retention_days)
# `repository_wipe_jobs` holds wipe previews only since phase 9, and a preview
# expires with the rest of the history.
_JOB_TABLES = (
    (AgentJob, ()),
    (RepositoryWipeJob, ("logs",)),
    (ScriptExecution, ("stdout", "stderr")),
    (BackupPlanRun, ()),
    (AvailabilityScheduleSkip, ()),
    (Operation, ()),
)


def _agent_maintenance_job_for(db: Session, payload: Any) -> Any:
    """The maintenance operation an agent job's payload names, as a facade:
    the kinds whose log file holds the agent's lines and nothing else."""
    from app.api.agents import REPOSITORY_OPERATION_JOB_KINDS
    from app.services.operations.job_facade import resolve_agent_maintenance_job

    return resolve_agent_maintenance_job(
        db, payload, kinds=REPOSITORY_OPERATION_JOB_KINDS
    )


def _repair_operation_log(db: Session, operation_job: Any, full_log: str) -> None:
    """Rewrite the operation's log file when it differs from the agent's
    stored lines. An operation keeps only its log file, and the facade's
    setter never overwrites an existing file (that protects a service's
    captured output from a later marker), so the repair writes the file
    itself. Only an existing file is repaired: one that log retention
    removed stays removed."""
    path = operation_job.log_file_path
    if not path:
        return
    # not the name `_complete_finished_operation_log` stages under
    tmp_path = f"{path}.repair.tmp"
    try:
        try:
            # a log cut off inside a character differs, and is repaired
            with open(path, "r", encoding="utf-8", errors="replace") as handle:
                if handle.read() == full_log:
                    return
        except FileNotFoundError:
            return
        # A path is not unique (see `purge_operation_log_files`): a file
        # another operation names too is not this job's to rewrite.
        named = (
            db.query(func.count(Operation.id))
            .filter(Operation.log_file_path == path)
            .scalar()
        )
        if named > 1:
            return
        # staged, so a write that fails leaves the log as it was
        try:
            with open(tmp_path, "w", encoding="utf-8") as handle:
                handle.write(full_log)
            os.replace(tmp_path, path)
        except OSError:
            try:
                os.remove(tmp_path)
            except OSError:
                pass
            raise
    except OSError as exc:
        # a full or read-only data directory loses this repair, not the
        # marking below it or the rest of the retention pass
        logger.warning(
            "Could not repair the operation's log file",
            operation_id=operation_job.id,
            error=str(exc),
        )
        return
    # Log retention forgets the path, commits, then unlinks the file. If
    # it did so meanwhile, the rename brought the file back: remove it.
    db.rollback()
    named = db.query(Operation.id).filter(Operation.log_file_path == path).first()
    if named is None:
        try:
            os.remove(path)
        except OSError:
            pass


def _older_than(model, cutoff):
    """Filter: last known activity older than cutoff — regardless of status.

    Nothing outlives the window by design: a job whose status claims it is
    still in flight but that has not moved for the whole retention period is a
    zombie (e.g. queued for an agent that never returned), not history worth
    keeping. Genuinely live work never looks old, because age is taken from
    the freshest timestamp the table has: completed_at, then updated_at
    (refreshed on every agent log line), then started_at, then created_at.
    """
    columns = []
    for name in (
        "completed_at",
        "occurred_at",
        "updated_at",
        "started_at",
        "created_at",
    ):
        column = getattr(model, name, None)
        if column is not None:
            columns.append(column)
    timestamp = columns[0] if len(columns) == 1 else func.coalesce(*columns)
    return (timestamp < cutoff,)


def _referenced_log_files(db: Session, paths: list[str]) -> set:
    """The subset of paths some surviving row still names.

    log_file_path carries no uniqueness guarantee, so an expired row and a
    retained one can point at the same file - deleting by the expired row
    alone would take the retained row's log with it.
    """
    referenced: set = set()
    if not paths:
        return referenced
    for model, _ in _JOB_TABLES:
        column = getattr(model, "log_file_path", None)
        if column is None:
            continue
        for (path,) in db.query(column).filter(column.in_(paths)):
            referenced.add(path)
    return referenced


def _delete_chunked(db: Session, model, filters) -> int:
    """Delete matching rows in CHUNK_SIZE batches, committing per batch.

    Rows that name a log file take it with them: paths are captured before
    the delete and unlinked only after the commit, so a failed commit never
    leaves a surviving row pointing at a vanished file. Unlink errors are
    tolerated - retention must not fail over a file the filesystem already
    lost.
    """
    log_column = getattr(model, "log_file_path", None)
    total = 0
    while True:
        log_files: list[str] = []
        if log_column is not None:
            rows = (
                db.query(model.id, log_column).filter(*filters).limit(CHUNK_SIZE).all()
            )
            ids = [row[0] for row in rows]
            log_files = [row[1] for row in rows if row[1]]
        else:
            ids = [
                row[0] for row in db.query(model.id).filter(*filters).limit(CHUNK_SIZE)
            ]
        if not ids:
            return total
        db.query(model).filter(model.id.in_(ids)).delete(synchronize_session=False)
        db.commit()
        still_referenced = _referenced_log_files(db, log_files)
        for path in set(log_files) - still_referenced:
            try:
                Path(path).unlink(missing_ok=True)
            except OSError:
                pass
        total += len(ids)


def _hold(db: Session, model, ids) -> list:
    """Lock the given rows against a change until the commit; returns the
    ids of the rows now held.

    A row another session is writing is left out, not waited for: whatever
    read it gets its answer on the next pass, and the pass never waits on a
    lock while it holds others. SQLite has one writer at a time and no row
    locks; there every row is returned.
    """
    return [
        row[0]
        for row in db.query(model.id)
        .filter(model.id.in_(ids))
        .order_by(model.id)
        .with_for_update(read=True, skip_locked=True)
    ]


def purge_agent_job_logs(
    db: Session, filters, hold_jobs=None, hold_operations=None
) -> int:
    """Delete agent_job_logs rows of jobs matching the given AgentJob filters.

    One statement finds a chunk and deletes it, so the filters hold for the
    rows that go: nothing another session commits comes between the two.

    On PostgreSQL a statement reads the rows as they were when it began, and
    a change committed while it runs goes unseen. Filters that an answer
    given earlier depends on therefore name the rows they read, the jobs in
    `hold_jobs` and their operations in `hold_operations`: each chunk holds
    those rows as they are until its commit, and deletes for them only.
    """
    total = 0
    while True:
        held = []
        if hold_jobs is not None:
            held.append(AgentJob.id.in_(_hold(db, AgentJob, hold_jobs)))
        if hold_operations is not None:
            held.append(
                AgentJob.operation_id.in_(_hold(db, Operation, hold_operations))
            )
        chunk = (
            select(AgentJobLog.id)
            .join(AgentJob, AgentJobLog.agent_job_id == AgentJob.id)
            .where(*filters, *held)
            .limit(CHUNK_SIZE)
            .correlate(None)
        )
        deleted = (
            db.query(AgentJobLog)
            .filter(AgentJobLog.id.in_(chunk))
            .delete(synchronize_session=False)
        )
        db.commit()
        if not deleted:
            return total
        total += deleted


# The spec 6.2 extension rows that hold captured output. Their age is their
# operation's, so they cannot ride in _JOB_TABLES (whose age filter needs the
# row's own timestamps); spec 7.8's "rows do not outlive retention" is met for
# them by the ondelete=CASCADE on operations.id, and the log window is applied
# by _clear_operation_detail_logs below.
_OPERATION_DETAIL_LOG_COLUMNS = (
    (OperationRcloneDetails, ("log_text", "error_text")),
    (OperationWipeDetails, ("dry_run_output",)),
)

# The extension rows whose captured output the save policy decides on: a
# cloud sync's `has_logs` is answered from these columns. A wipe's dry-run
# output is part of its preview, not of its log.
_POLICY_READ_DETAIL_MODELS = (OperationRcloneDetails,)


def clear_operation_detail_logs(db: Session, make_filters) -> int:
    """NULL the captured output on operation extension rows whose operation
    matches make_filters(Operation)."""
    total = 0
    for model, log_columns in _OPERATION_DETAIL_LOG_COLUMNS:
        values = {column: None for column in log_columns}
        any_set = or_(*[getattr(model, column).isnot(None) for column in log_columns])
        while True:
            ids = [
                row[0]
                for row in db.query(model.operation_id)
                .join(Operation, Operation.id == model.operation_id)
                .filter(*make_filters(Operation), any_set)
                .limit(CHUNK_SIZE)
            ]
            if not ids:
                break
            db.query(model).filter(model.operation_id.in_(ids)).update(
                values, synchronize_session=False
            )
            db.commit()
            total += len(ids)
    return total


def clear_inline_job_logs(db: Session, make_filters) -> int:
    """NULL the inline `logs`-style columns of jobs matching make_filters(model).

    History, stats and error_message stay; only the bulky captured output goes.
    has_logs is cleared where present so the UI stops advertising logs that no
    longer exist anywhere.
    """
    total = 0
    for model, log_columns in _JOB_TABLES:
        if not log_columns:
            continue
        any_set = or_(*[getattr(model, column).isnot(None) for column in log_columns])
        values = {column: None for column in log_columns}
        if hasattr(model, "has_logs"):
            values["has_logs"] = False
        while True:
            ids = [
                row[0]
                for row in db.query(model.id)
                .filter(*make_filters(model), any_set)
                .limit(CHUNK_SIZE)
            ]
            if not ids:
                break
            db.query(model).filter(model.id.in_(ids)).update(
                values, synchronize_session=False
            )
            db.commit()
            total += len(ids)
    return total


def purge_operation_log_files(db: Session, filters) -> int:
    """Unlink the log files of matching operations and forget their paths.

    Operations write their logs to files, not to an inline column, so the
    inline-column sweep above cannot reach them. Without this the files
    outlive both retention windows and the rows that named them.

    The order (clear the path, commit, unlink) is load-bearing, here and in
    `_delete_chunked`: `_complete_finished_operation_log` rewrites a file
    without a lock and removes it again when no operation names the path
    any more. `test_log_purge_commits_the_cleared_path_before_unlinking`
    and `test_row_purge_commits_the_deleted_row_before_unlinking` pin it.
    """
    total = 0
    while True:
        rows = (
            db.query(Operation.id, Operation.log_file_path)
            .filter(*filters, Operation.log_file_path.isnot(None))
            .limit(CHUNK_SIZE)
            .all()
        )
        if not rows:
            return total
        ids = [row[0] for row in rows]
        # The filters again, in the statement that clears: an operation that
        # changed since the select keeps its path, and so its file below.
        cleared = (
            db.query(Operation)
            .filter(Operation.id.in_(ids), *filters)
            .update({"log_file_path": None}, synchronize_session=False)
        )
        db.commit()
        # Unlinked only once the column is cleared, so a failed commit never
        # leaves a surviving row pointing at a vanished file.
        # A path is not unique: the phase 9 copy preserved whatever file each
        # legacy row named, so two operations can point at one file. Unlink
        # only what no surviving operation still names.
        paths = {path for _id, path in rows}
        still_named = {
            row[0]
            for row in db.query(Operation.log_file_path)
            .filter(Operation.log_file_path.in_(paths))
            .all()
        }
        for path in paths - still_named:
            try:
                Path(path).unlink(missing_ok=True)
            except OSError:
                pass
        total += cleared


def sweep_orphaned_log_files(db: Session, cutoff) -> int:
    """Unlink job-log files that no row references anymore.

    Rows purged before file cleanup existed - and any crash between a
    chunk's commit and its unlink - leave files behind that no DB-driven
    pass can ever find again. Swept here by age (file mtime against the
    row-retention cutoff), restricted to *.log inside the log directory,
    and never touching a file some live row still names.
    """
    log_dir = Path(app_config.data_dir) / "logs"
    if not log_dir.is_dir():
        return 0

    referenced: set = set()
    for model, _ in _JOB_TABLES:
        column = getattr(model, "log_file_path", None)
        if column is None:
            continue
        for (path,) in db.query(column).filter(column.isnot(None)):
            referenced.add(path)

    cutoff_ts = (
        cutoff if cutoff.tzinfo else cutoff.replace(tzinfo=timezone.utc)
    ).timestamp()
    total = 0
    for file in log_dir.glob("*.log"):
        try:
            if str(file) in referenced:
                continue
            if file.stat().st_mtime >= cutoff_ts:
                continue
            file.unlink(missing_ok=True)
            total += 1
        except OSError:
            continue
    return total


# A machine-parsed agent result (a listing, a repository or archive info)
# is reduced by the wait that reads it (repository_executor's
# drop_consumed_agent_job_output). One whose reader gave up before the agent
# finished is nobody's and stays full; this pass reduces those. The grace is
# measured on the server clock (updated_at is set at completion) and covers
# a reader's hand-over, which happens within one poll of the completion.
CONSUMED_RESULT_GRACE = timedelta(hours=1)


def reduce_consumed_agent_job_results(db: Session, cutoff) -> int:
    """Reduce the stored results of machine-parsed agent jobs that completed
    before cutoff and still carry their raw output. Returns the row count.

    Best effort like the hand-over's reduction: a failed chunk is rolled back
    and logged, the committed count is returned, and the rest of the
    retention pass runs; the next pass takes the chunk up again."""
    from app.services.repository_executor import (
        MACHINE_PARSED_JOB_KINDS,
        SUCCESSFUL_AGENT_STATUSES,
        consumed_result,
    )

    # The subscripts compile to json_extract on SQLite and ->> on Postgres.
    # `as_string` matters: the bare subscript wraps SQLite's in JSON_QUOTE,
    # which turns a missing key into the text 'null' and matches every row.
    # A reduced result has neither key and drops out of the filter; the id
    # cursor keeps the loop finite either way.
    filters = (
        AgentJob.job_type == "repository",
        AgentJob.status.in_(SUCCESSFUL_AGENT_STATUSES),
        func.coalesce(AgentJob.updated_at, AgentJob.completed_at, AgentJob.created_at)
        < cutoff,
        AgentJob.payload["job_kind"].as_string().in_(sorted(MACHINE_PARSED_JOB_KINDS)),
        or_(
            AgentJob.result["stdout"].as_string().isnot(None),
            AgentJob.result["data"].as_string().isnot(None),
        ),
    )
    total = 0
    last_id = 0
    while True:
        try:
            ids = [
                row[0]
                for row in db.query(AgentJob.id)
                .filter(*filters, AgentJob.id > last_id)
                .order_by(AgentJob.id)
                .limit(CHUNK_SIZE)
            ]
            if not ids:
                return total
            for job_id in ids:
                # One result in memory at a time: a listing of a large
                # repository is megabytes, and the first pass after the
                # upgrade walks every retained one.
                result = (
                    db.query(AgentJob.result).filter(AgentJob.id == job_id).scalar()
                )
                db.query(AgentJob).filter(AgentJob.id == job_id).update(
                    {AgentJob.result: consumed_result(result)},
                    synchronize_session=False,
                )
            db.commit()
        except Exception as exc:
            db.rollback()
            # the exception text can carry the bound parameters, stderr included
            logger.warning(
                "agent job results could not be reduced",
                reduced=total,
                error_type=type(exc).__name__,
            )
            return total
        total += len(ids)
        last_id = ids[-1]


# A finished agent job is never sent again, so the secrets it carried (kept
# encrypted, see agent_job_secrets) have no further use on the row. The grace
# covers a requeue racing the final report.
FINISHED_JOB_SECRETS_GRACE = timedelta(hours=1)


def strip_finished_agent_job_secrets(db: Session, cutoff) -> int:
    """Remove the secrets of agent jobs that finished before cutoff. Returns
    the row count. Best effort like the result reduction above."""
    from app.api.agents import FINAL_AGENT_JOB_STATUSES
    from app.services.agent_job_secrets import SECRETS_KEY, strip_job_secrets

    # A stripped payload has no `secrets` key and drops out of the filter.
    filters = (
        AgentJob.status.in_(sorted(FINAL_AGENT_JOB_STATUSES)),
        func.coalesce(AgentJob.updated_at, AgentJob.completed_at, AgentJob.created_at)
        < cutoff,
        AgentJob.payload[SECRETS_KEY].as_string().isnot(None),
    )
    total = 0
    last_id = 0
    while True:
        try:
            rows = (
                db.query(AgentJob.id, AgentJob.payload)
                .filter(*filters, AgentJob.id > last_id)
                .order_by(AgentJob.id)
                .limit(CHUNK_SIZE)
                .all()
            )
            if not rows:
                return total
            for job_id, payload in rows:
                db.query(AgentJob).filter(AgentJob.id == job_id).update(
                    {AgentJob.payload: strip_job_secrets(payload)},
                    synchronize_session=False,
                )
            db.commit()
        except Exception as exc:
            db.rollback()
            logger.warning(
                "agent job secrets could not be removed",
                removed=total,
                error_type=type(exc).__name__,
            )
            return total
        total += len(rows)
        last_id = rows[-1][0]


def purge_job_rows(db: Session, cutoff) -> int:
    """Delete finished job rows older than cutoff (all job tables).

    _delete_chunked takes each row's log file with it, uniformly for every
    model that names one - no per-model special case.
    """
    total = 0
    for model, _ in _JOB_TABLES:
        total += _delete_chunked(db, model, _older_than(model, cutoff))
    # Retry lineage rows carry only SET NULL pointers at their jobs; once the
    # jobs of their era are gone the husks serve nothing. Same window.
    total += _delete_chunked(
        db,
        OperationBackupRetryLineage,
        (OperationBackupRetryLineage.requested_at < cutoff,),
    )
    return total


# Borg 1 `prune --list` announces every removed archive on stderr; depending
# on the version the counter sits before or after the colon:
#   Pruning archive (1/3):  <name>     Wed, 2026-07-22 18:33:12 [<id>]
#   Pruning archive: <name>            Wed, 2026-07-22 18:33:12 [<id>] (1/3)
# (dry runs say "Would prune:" instead, so they never match). The line may
# arrive raw or embedded in --log-json / "[stderr] {...}" wrappers; matching
# the message text works for all of them.
_PRUNED_ARCHIVE_LINE = re.compile(
    r"Pruning archive(?: \(\d+/\d+\))?:\s+(?P<name>.+?)\s+"
    r"\w{3}, \d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}"
)


def archive_names_from_prune_output(output: str) -> set:
    """Archive names a (non-dry-run) borg prune reported as removed."""
    if not output:
        return set()
    return {match.group("name") for match in _PRUNED_ARCHIVE_LINE.finditer(output)}


def mark_jobs_of_pruned_archives(
    db: Session,
    repository_id: Optional[int],
    archive_names: Iterable[str],
    *,
    created_before: Optional[datetime] = None,
    pruned_at: Optional[datetime] = None,
) -> int:
    """Record on the backup jobs of `archive_names` that their archive is gone.

    The job row stays: it is the record that the backup ran, which the
    dashboard timeline, the plan history and the activity feed are built
    from. Only `archive_pruned_at` is set (once; a second call for the same
    archive is a no-op), and the row still falls with cleanup_retention_days.
    Log content is untouched here; log_retention_days and the save policy
    handle it like for any other job.

    `created_before` is when the prune or delete
    started, on the server clock, compared with the job's server-set
    `created_at`: Borg 1 lets a name be reused once its archive is gone, so
    a job created once the prune was under way made a different archive and
    is left alone. (`completed_at` would not do for the comparison: an agent
    reports it from its own clock.) `pruned_at` is the time recorded on the
    row, normally when the prune or delete finished; it defaults to now.

    Borg 2 repositories are skipped: an archive *series* shares one name
    across all its archives, so a name match would hit jobs whose archives
    still exist. Lifting that needs the archive id captured per job first.
    """
    names = sorted({name for name in archive_names if name})
    if not names or repository_id is None:
        return 0
    repository = db.get(Repository, repository_id)
    if repository is None or is_borg2(repository):
        return 0

    pruned_at = pruned_at or utc_now()

    marked = 0
    # one transaction per chunk, like the module's deletes
    for start in range(0, len(names), CHUNK_SIZE):
        chunk = names[start : start + CHUNK_SIZE]
        # An operation always carries repository_id, so no path fallback is
        # needed to find the backups of this repository.
        operation_ids = [
            row.operation_id
            for row in db.query(OperationBackupDetails.operation_id)
            .join(Operation, Operation.id == OperationBackupDetails.operation_id)
            .filter(
                Operation.repository_id == repository_id,
                Operation.kind == "backup",
                OperationBackupDetails.archive_pruned_at.is_(None),
                OperationBackupDetails.archive_name.in_(chunk),
                *(
                    [Operation.created_at <= created_before]
                    if created_before is not None
                    else []
                ),
            )
            .all()
        ]
        if operation_ids:
            marked += (
                db.query(OperationBackupDetails)
                .filter(OperationBackupDetails.operation_id.in_(operation_ids))
                .update(
                    {OperationBackupDetails.archive_pruned_at: pruned_at},
                    synchronize_session=False,
                )
            )
        db.commit()
    if marked:
        logger.info(
            "Marked job records of pruned archives",
            repository_id=repository_id,
            archives=names,
            backup_jobs_marked=marked,
        )
    return marked


def _id_batches(query, id_column):
    """The query's rows in id order, one list of up to CHUNK_SIZE per step.
    The query selects the id as `id`."""
    last_id = 0
    while True:
        batch = (
            query.filter(id_column > last_id)
            .order_by(id_column)
            .limit(CHUNK_SIZE)
            .all()
        )
        if not batch:
            return
        yield batch
        last_id = batch[-1].id


def _in_id_batches(query, id_column):
    """The query's rows, read CHUNK_SIZE at a time in id order."""
    for batch in _id_batches(query, id_column):
        yield from batch


# A finished agent job's late log lines reach its log file as they arrive
# (app/api/agents.py), and each one moves the job's updated_at. The log
# repair below leaves a job touched less than this long ago to that path, so
# the two do not write the same line.
LATE_LOG_SETTLE = timedelta(seconds=60)


def sweep_pruned_archive_records(
    db: Session,
    lookback: timedelta = timedelta(days=2),
    repair_lookback: Optional[timedelta] = None,
) -> int:
    """Repair agent maintenance logs and mark any pruned archives' jobs.

    The completion hook in the agents API often runs before the agent's log
    lines have all been ingested (log streaming races the command result), so
    it can miss the 'Pruning archive:' lines entirely, and the write of a
    late line into the log file is best effort. By the time the daily
    retention pass runs the lines are all there: bring the linked
    operation's log file in line with them, whatever the kind and outcome,
    then for a completed prune parse again and mark idempotently.

    `lookback` bounds the marking and `repair_lookback` (default: the same)
    the repair; the daily pass repairs for as long as the lines are kept.
    """
    from app.api.agents import FINAL_AGENT_JOB_STATUSES

    now = utc_now()
    mark_since = now - lookback
    repair_since = now - (lookback if repair_lookback is None else repair_lookback)
    # Only the columns the loop reads, only jobs whose payload names an
    # operation (most repository jobs in the window are reads that link to
    # none), and in batches: the repair window spans the log retention.
    marker = AgentJob.payload[("operation", "maintenance_job", "table")].as_string()
    candidates = db.query(
        AgentJob.id,
        AgentJob.payload,
        AgentJob.status,
        AgentJob.claimed_at,
        AgentJob.completed_at,
        (AgentJob.updated_at <= now - LATE_LOG_SETTLE).label("settled"),
        (AgentJob.completed_at >= mark_since).label("in_mark_window"),
        (AgentJob.completed_at >= repair_since).label("in_repair_window"),
    ).filter(
        AgentJob.job_type == "repository",
        AgentJob.status.in_(FINAL_AGENT_JOB_STATUSES),
        AgentJob.completed_at >= min(mark_since, repair_since),
        marker == Operation.__tablename__,
    )
    marked = 0
    for agent_job in _in_id_batches(candidates, AgentJob.id):
        payload = agent_job.payload if isinstance(agent_job.payload, dict) else {}
        operation_job = _agent_maintenance_job_for(db, payload)
        if operation_job is None:
            continue
        is_completed_prune = (
            operation_job.kind == "prune"
            and agent_job.status == "completed"
            and agent_job.in_mark_window
        )
        repairable = (
            agent_job.settled
            and agent_job.in_repair_window
            and bool(operation_job.log_file_path)
        )
        if not is_completed_prune and not repairable:
            continue

        lines = (
            db.query(AgentJobLog.message)
            .filter(AgentJobLog.agent_job_id == agent_job.id)
            .order_by(AgentJobLog.sequence.asc(), AgentJobLog.id.asc())
            .all()
        )
        full_log = "\n".join(row[0] for row in lines)
        if not full_log:
            continue

        if repairable:
            _repair_operation_log(db, operation_job, full_log)
        if not is_completed_prune:
            continue

        marked += mark_jobs_of_pruned_archives(
            db,
            operation_job.repository_id,
            archive_names_from_prune_output(full_log),
            # claimed_at is the server's clock; the prune cannot have started
            # before the agent claimed the job
            created_before=agent_job.claimed_at or operation_job.started_at,
            pruned_at=operation_job.completed_at or agent_job.completed_at,
        )
    return marked


def _policy_discarded_statuses(policy: str) -> tuple:
    """Job statuses whose log content the save policy may not want kept.

    Under failed_only, success and warning outcomes are candidates; under
    failed_and_warnings only successes are; all_jobs keeps everything until
    the age windows. Failed/cancelled/unknown statuses are never
    policy-discarded. Whether a candidate does lose its log is the read
    side's answer (`_policy_shows`), so the two cannot disagree.
    """
    if policy == "failed_only":
        return ("completed", "completed_with_warnings")
    if policy == "failed_and_warnings":
        return ("completed",)
    return ()


# The read side is asked about a job row. Which one does not matter once the
# status and the exit code are passed along.
_A_JOB = object()


def _policy_shows(policy: str, status: str, output_text, exit_code=None) -> bool:
    """Whether the read side shows a job's log: the rule the list and log
    routes apply, asked about the text they would be given."""
    return job_has_logs_by_policy(
        _A_JOB, policy, output_text=output_text, status=status, exit_code=exit_code
    )


def _policy_reads_text(policy: str, status: str) -> bool:
    """Whether the text can change the read side's answer for a status that
    alone does not show the log."""
    return _policy_shows(policy, status, list(WARNING_MARKERS))


# In place of a text the read side's answer did not depend on.
_NOT_READ = object()


def _operations_with_open_outcome() -> set:
    """The ids of operations whose row may not show their outcome yet. An
    agent backup reads `completed` while its post-backup hooks run, and a
    hook that fails makes it `failed` after all: its logs are not the
    policy's to drop before that is known.

    Asked after a batch's rows are read: an operation the runner does not
    name then has its outcome committed, and the delete, which asks for the
    status again, sees it."""
    from app.services.operations.runner import operation_runner

    return operation_runner.operations_with_open_outcome()


def _marker_in(db: Session, *columns):
    """SQL: a warning marker one of the text columns contains, or NULL. The
    database searches, so the pass does not load every candidate's output.

    SQLite's LIKE reads a text up to its first NUL byte, and the routes that
    serve one log read all of it. A marker behind a NUL must keep the log
    too, so SQLite searches with instr(), which reads the whole value."""
    if db.get_bind().dialect.name == "sqlite":

        def contains(column, marker):
            return func.instr(func.lower(column), marker) > 0
    else:

        def contains(column, marker):
            return func.lower(column).contains(marker)

    return case(
        *(
            (or_(*(contains(column, marker) for column in columns)), marker)
            for marker in WARNING_MARKERS
        )
    )


_LOG_FILE_BLOCK = 1024 * 1024


def _marker_in_log_file(path: str) -> Optional[str]:
    """A warning marker the log file contains, or None; a file that is gone
    has none. Read in blocks, since a backup that lists its files can leave
    a large log. Raises OSError for a file that exists and cannot be read."""
    markers = [marker.encode() for marker in WARNING_MARKERS]
    overlap = max(len(marker) for marker in markers) - 1
    tail = b""
    try:
        with open(path, "rb") as handle:
            while block := handle.read(_LOG_FILE_BLOCK):
                haystack = (tail + block).lower()
                for marker in markers:
                    if marker in haystack:
                        return marker.decode()
                tail = haystack[-overlap:]
    except FileNotFoundError:
        return None
    return None


def purge_policy_agent_job_logs(db: Session, policy: str, discarded: tuple) -> int:
    """Delete the log lines of agent jobs in a discarded status, except where
    the read side still shows them.

    The lines are shown for the job itself and, for a job that ran an
    operation, for that operation, whose status can differ (a backup that
    failed in a hook after its Borg run completed). A job whose lines may
    still be arriving waits for a later pass, so the answer is given on the
    whole transcript. So does a job whose operation's outcome is still open.

    The answer can go stale before the delete: a line arrives, or a hook
    fails the backup. The delete therefore repeats what the answer was given
    on, holds the rows it read meanwhile, and leaves a job that no longer
    matches to the next pass."""
    has_lines = exists().where(AgentJobLog.agent_job_id == AgentJob.id)
    settled = AgentJob.updated_at <= utc_now() - LATE_LOG_SETTLE
    candidates = (
        db.query(
            AgentJob.id,
            AgentJob.status,
            AgentJob.error_message,
            AgentJob.operation_id,
            Operation.status.label("operation_status"),
            Operation.error_message.label("operation_error"),
        )
        .outerjoin(Operation, Operation.id == AgentJob.operation_id)
        .filter(AgentJob.status.in_(discarded), settled, has_lines)
    )
    # Under failed_only no text changes an answer, and no line is searched.
    reads_text = any(_policy_reads_text(policy, status) for status in discarded)
    total = 0
    # A kept job still matches the filter, so the walk moves on by id.
    for jobs in _id_batches(candidates, AgentJob.id):
        markers = {}
        if reads_text:
            markers = dict(
                db.query(
                    AgentJobLog.agent_job_id,
                    func.min(_marker_in(db, AgentJobLog.message)),
                )
                .filter(AgentJobLog.agent_job_id.in_([job.id for job in jobs]))
                .group_by(AgentJobLog.agent_job_id)
                .all()
            )
        open_outcome = _operations_with_open_outcome()
        # The dropped jobs, by what the answer read of their operation.
        dropped: dict = {}
        for job in jobs:
            if job.operation_id in open_outcome:
                continue
            output = [job.error_message, markers.get(job.id)]
            if _policy_shows(policy, job.status, output):
                continue
            operation = None
            if job.operation_status is not None:
                if _policy_shows(
                    policy, job.operation_status, [*output, job.operation_error]
                ):
                    continue
                operation = (job.operation_status, _NOT_READ)
                if _policy_reads_text(policy, job.operation_status):
                    operation = (job.operation_status, job.operation_error)
            dropped.setdefault(operation, []).append(job)
        for operation, group in dropped.items():
            # The status and `settled` again: a job whose outcome changed is
            # no candidate any more, and a line that arrived since the answer
            # moved its updated_at, so it waits for the next pass.
            filters = [AgentJob.status.in_(discarded), settled]
            operation_ids = None
            if operation is not None:
                status, error_message = operation
                as_read = [
                    Operation.id == AgentJob.operation_id,
                    Operation.status == status,
                ]
                if error_message is not _NOT_READ:
                    as_read.append(
                        Operation.error_message.is_not_distinct_from(error_message)
                    )
                filters.append(exists().where(*as_read))
                operation_ids = [job.operation_id for job in group]
            total += purge_agent_job_logs(
                db,
                filters,
                hold_jobs=[job.id for job in group],
                hold_operations=operation_ids,
            )
    return total


def clear_policy_inline_job_logs(db: Session, policy: str, discarded: tuple) -> int:
    """NULL the inline log columns of jobs in a discarded status, except
    where the read side still shows them."""
    total = 0
    for model, log_columns in _JOB_TABLES:
        if not log_columns:
            continue
        columns = [getattr(model, column) for column in log_columns]
        values = {column: None for column in log_columns}
        if hasattr(model, "has_logs"):
            values["has_logs"] = False
        exit_code = getattr(model, "exit_code", None)
        selected = [
            model.id,
            model.status,
            model.error_message,
            _marker_in(db, *columns).label("marker"),
        ]
        if exit_code is not None:
            selected.append(exit_code)
        candidates = db.query(*selected).filter(
            model.status.in_(discarded),
            or_(*[column.isnot(None) for column in columns]),
        )
        for jobs in _id_batches(candidates, model.id):
            dropped = [
                job.id
                for job in jobs
                if not _policy_shows(
                    policy,
                    job.status,
                    [job.error_message, job.marker],
                    exit_code=getattr(job, "exit_code", None),
                )
            ]
            if not dropped:
                continue
            db.query(model).filter(model.id.in_(dropped)).update(
                values, synchronize_session=False
            )
            db.commit()
            total += len(dropped)
    return total


def _operations_receiving_log_lines(db: Session, since) -> set:
    """The ids of operations whose agent job was touched after `since`: its
    late log lines may still be reaching the operation's log file."""
    ids = set()
    recent = db.query(AgentJob.operation_id, AgentJob.payload).filter(
        AgentJob.updated_at > since
    )
    for operation_id, payload in recent.all():
        if operation_id is not None:
            ids.add(operation_id)
        maintenance = _agent_maintenance_job_for(db, payload)
        if maintenance is not None:
            ids.add(maintenance.id)
    return ids


def _backup_agent_output(db: Session, operation_ids: list) -> dict:
    """What the agent job that carried each backup adds to the read side's
    answer, by operation id: its error message and a marker from its log
    lines (`backup_jobs_have_logs` passes both along with the operation's
    own text), so they decide on the backup's log file too."""
    from app.services.repository_executor import BACKUP_AGENT_JOB_TYPE

    if not operation_ids:
        return {}
    # The newest job of a backup wins, as `get_agent_job_for_backup` picks it.
    jobs = {
        operation_id: (job_id, error_message)
        for job_id, operation_id, error_message in (
            db.query(AgentJob.id, AgentJob.operation_id, AgentJob.error_message)
            .filter(
                AgentJob.operation_id.in_(operation_ids),
                AgentJob.job_type == BACKUP_AGENT_JOB_TYPE,
            )
            .order_by(AgentJob.id.asc())
        )
    }
    markers = dict(
        db.query(
            AgentJobLog.agent_job_id,
            func.min(_marker_in(db, AgentJobLog.message)),
        )
        .filter(AgentJobLog.agent_job_id.in_([job_id for job_id, _ in jobs.values()]))
        .group_by(AgentJobLog.agent_job_id)
        .all()
    )
    return {
        operation_id: [error_message, markers.get(job_id)]
        for operation_id, (job_id, error_message) in jobs.items()
    }


def purge_policy_operation_log_files(db: Session, policy: str, discarded: tuple) -> int:
    """Remove the log files of operations in a discarded status, except where
    the read side still shows them.

    The routes that serve such a log read the file to decide, so the file is
    read here too, but only for a status whose answer the text can change:
    under failed_only no file is opened. A file that cannot be read is left
    for a later pass: a failed read says nothing about what the log holds.
    So is the file an agent's late log lines may still be reaching, and the
    file of an operation whose outcome is still open."""
    text_decides = {status: _policy_reads_text(policy, status) for status in discarded}
    candidates = db.query(
        Operation.id,
        Operation.status,
        Operation.error_message,
        Operation.log_file_path,
        Operation.kind,
        Operation.execution_mode,
    ).filter(Operation.status.in_(discarded), Operation.log_file_path.isnot(None))
    total = 0
    for operations in _id_batches(candidates, Operation.id):
        settled_at = utc_now() - LATE_LOG_SETTLE
        agent_output = {}
        if any(text_decides[operation.status] for operation in operations):
            agent_output = _backup_agent_output(
                db,
                [
                    operation.id
                    for operation in operations
                    if operation.kind == "backup"
                    and operation.execution_mode == "agent"
                ],
            )
        # Reading the files can take a while on network storage; do not hold
        # the read transaction open meanwhile.
        db.commit()
        dropped = []
        for operation in operations:
            marker = None
            if text_decides[operation.status]:
                try:
                    marker = _marker_in_log_file(operation.log_file_path)
                except OSError:
                    continue
            output = [
                operation.error_message,
                *agent_output.get(operation.id, ()),
                marker,
            ]
            if not _policy_shows(policy, operation.status, output):
                dropped.append(operation)
        if not dropped:
            continue
        # Asked once the files are read, with the cutoff from before: a line
        # that arrived meanwhile touched its agent job, however long the
        # batch took.
        waiting = _operations_receiving_log_lines(db, settled_at)
        waiting |= _operations_with_open_outcome()
        # The dropped operations, by what the answer read of them.
        as_read: dict = {}
        for operation in dropped:
            if operation.id in waiting:
                continue
            error_message = _NOT_READ
            if text_decides[operation.status]:
                error_message = operation.error_message
            as_read.setdefault((operation.status, error_message), []).append(
                operation.id
            )
        for (status, error_message), ids in as_read.items():
            # What the answer read, again: an operation that changed while
            # the batch was read is left for the next pass.
            filters = [Operation.id.in_(ids), Operation.status == status]
            if error_message is not _NOT_READ:
                filters.append(
                    Operation.error_message.is_not_distinct_from(error_message)
                )
            total += purge_operation_log_files(db, filters)
    return total


def clear_policy_operation_detail_logs(
    db: Session, policy: str, discarded: tuple
) -> int:
    """NULL the captured output on extension rows of operations in a
    discarded status, except where the read side still shows it."""
    total = 0
    for model, log_columns in _OPERATION_DETAIL_LOG_COLUMNS:
        columns = [getattr(model, column) for column in log_columns]
        values = {column: None for column in log_columns}
        selected = [model.operation_id.label("id"), Operation.status]
        if model in _POLICY_READ_DETAIL_MODELS:
            selected.append(_marker_in(db, *columns).label("marker"))
        candidates = (
            db.query(*selected)
            .join(Operation, Operation.id == model.operation_id)
            .filter(
                Operation.status.in_(discarded),
                or_(*[column.isnot(None) for column in columns]),
            )
        )
        for rows in _id_batches(candidates, model.operation_id):
            dropped = [
                row.id
                for row in rows
                if not _policy_shows(policy, row.status, [getattr(row, "marker", None)])
            ]
            if not dropped:
                continue
            db.query(model).filter(model.operation_id.in_(dropped)).update(
                values, synchronize_session=False
            )
            db.commit()
            total += len(dropped)
    return total


def run_retention(db: Session, settings: Optional[SystemSettings] = None) -> Dict:
    """Apply the save policy and both retention windows. Returns per-phase counts."""
    if settings is None:
        settings = db.query(SystemSettings).first()

    log_days = getattr(settings, "log_retention_days", None) or (
        DEFAULT_LOG_RETENTION_DAYS
    )
    row_days = getattr(settings, "cleanup_retention_days", None) or (
        DEFAULT_CLEANUP_RETENTION_DAYS
    )
    policy = getattr(settings, "log_save_policy", None)
    if policy not in LOG_SAVE_POLICIES:
        policy = DEFAULT_LOG_SAVE_POLICY
    discarded = _policy_discarded_statuses(policy)

    now = utc_now()
    log_cutoff = now - timedelta(days=log_days)
    # First: the sweep reads the agent maintenance logs, and the save policy
    # below drops the logs of completed jobs regardless of age (the default
    # policy keeps failures and warnings only). Read before deleting.
    results = {
        "pruned_archive_records_marked": sweep_pruned_archive_records(
            db, repair_lookback=timedelta(days=log_days)
        )
    }
    results |= {
        "agent_log_rows_deleted": purge_agent_job_logs(
            db, _older_than(AgentJob, log_cutoff)
        ),
        "inline_logs_cleared": clear_inline_job_logs(
            db, lambda model: _older_than(model, log_cutoff)
        ),
        "operation_log_files_deleted": purge_operation_log_files(
            db, _older_than(Operation, log_cutoff)
        ),
        "operation_detail_logs_cleared": clear_operation_detail_logs(
            db, lambda model: _older_than(model, log_cutoff)
        ),
        # The log save policy applies to the database exactly as it does to
        # the log files: content the policy does not want is dropped at the
        # next pass, no matter how young.
        "policy_log_rows_deleted": (
            purge_policy_agent_job_logs(db, policy, discarded) if discarded else 0
        ),
        "policy_inline_logs_cleared": (
            clear_policy_inline_job_logs(db, policy, discarded) if discarded else 0
        ),
        "policy_operation_log_files_deleted": (
            purge_policy_operation_log_files(db, policy, discarded) if discarded else 0
        ),
        "policy_operation_detail_logs_cleared": (
            clear_policy_operation_detail_logs(db, policy, discarded)
            if discarded
            else 0
        ),
        "agent_results_reduced": reduce_consumed_agent_job_results(
            db, now - CONSUMED_RESULT_GRACE
        ),
        "agent_job_secrets_removed": strip_finished_agent_job_secrets(
            db, now - FINISHED_JOB_SECRETS_GRACE
        ),
        "job_rows_deleted": purge_job_rows(db, now - timedelta(days=row_days)),
        "orphaned_log_files_deleted": sweep_orphaned_log_files(
            db, now - timedelta(days=row_days)
        ),
    }
    if any(results.values()):
        logger.info(
            "Job history retention applied",
            log_retention_days=log_days,
            cleanup_retention_days=row_days,
            log_save_policy=policy,
            **results,
        )
    return results


def run_retention_once() -> Dict:
    """Session-owning wrapper for the scheduler / endpoint."""
    from app.database.database import SessionLocal

    db = SessionLocal()
    try:
        return run_retention(db)
    finally:
        db.close()


async def start_job_history_retention(
    interval_seconds: float = 24 * 3600.0,
    initial_delay_seconds: float = 300.0,
) -> None:
    """Background loop: apply retention shortly after startup, then daily."""
    import asyncio

    logger.info(
        "Job history retention scheduler started",
        interval_seconds=interval_seconds,
        initial_delay_seconds=initial_delay_seconds,
    )
    delay = initial_delay_seconds
    while True:
        try:
            await asyncio.sleep(delay)
            # Sync DB work off the event loop; the session lives in the thread
            # (SQLite connections are thread-affine).
            await asyncio.to_thread(run_retention_once)
        except asyncio.CancelledError:
            logger.info("Job history retention scheduler stopped")
            raise
        except Exception as exc:  # never let the loop die on a transient error
            logger.warning("Job history retention tick failed", error=str(exc))
        delay = interval_seconds
