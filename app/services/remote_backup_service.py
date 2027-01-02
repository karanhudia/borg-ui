"""
Remote Backup Service

Executes Borg backups on remote hosts via SSH, allowing the Borg UI to orchestrate
backups from remote machines without pulling data over the network.
"""

import asyncio
import os
import json
import re
import shlex
from datetime import datetime
from pathlib import Path
from typing import List, Dict
from urllib.parse import urlparse
import structlog
from sqlalchemy.orm import Session

from app.utils.ssh_host_validation import ssh_destination
from app.database.models import Repository, SSHConnection, SSHKey
from app.utils.borg_env import effective_repository_remote_path
from app.utils.borg_flags import parse_borg_flags
from app.database.database import (
    TURN_MISSED,
    JobLiveValues,
    JobSessionTurns,
    SessionLocal,
)
from app.config import settings
from app.core.borg_errors import is_borg_warning_exit_code
from app.services.log_policy import get_log_save_policy, job_has_logs_by_policy
from app.services.operations.backup_facade import resolve_backup_job
from app.services.notification_service import notification_service
from app.services.process_cancel import terminate_process
from app.services.restore_check_canary import remote_restore_canary_staging
from app.utils.ssh_host_keys import host_key_ssh_opts
from app.utils.ssh_utils import (
    resolve_repository_ssh_connection,
    ssh_key_auth_args,
    write_ssh_key_to_tempfile,
)
from app.utils.borg_arguments import (
    validate_operand,
    validate_repository_location,
    validate_source,
)

logger = structlog.get_logger()

# What a remote backup's progress sets while Borg runs on the remote host, in
# the order it is put on the job: `progress` after `progress_percent`.
_LIVE_REMOTE_PROGRESS = (
    "original_size",
    "compressed_size",
    "deduplicated_size",
    "nfiles",
    "progress_percent",
    "progress",
)

# BORG_PASSPHRASE=<value> as _build_remote_command emits it: shlex.quote yields
# either a bare word or a single-quoted string with '"'"' for embedded quotes.
# The unquoted branch refuses our own mask, which makes redaction IDEMPOTENT:
# output is redacted at capture and again at transcript assembly, and without
# the lookahead the second pass would re-match `***` and eat what follows it
# (e.g. the colon in "BORG_PASSPHRASE=***: command not found"). A real value
# can never look like the mask here - shlex.quote single-quotes anything
# containing `*`, so it lands in the quoted branch.
_PASSPHRASE_ASSIGNMENT = re.compile(
    r"""BORG_PASSPHRASE=(?:'(?:[^']|'"'"')*'|(?!\*\*\*)[^\s']+)"""
)


def _redact_command(text: str) -> str:
    """Mask passphrase assignments wherever they appear in text bound for logs.

    Applied to the built command, and defensively to borg's output and the
    error message too - a shell that chokes on the command line echoes it.
    Idempotent, so capture-time and assembly-time redaction can overlap.
    """
    return _PASSPHRASE_ASSIGNMENT.sub("BORG_PASSPHRASE=***", text)


def _collapse_carriage_returns(line: str) -> str:
    """Keep what a terminal would show of a \\r-overwritten line.

    Text progress is written to stderr terminated by \\r, so one line holds
    the whole progress history up to the next newline. Only the final state
    is worth keeping.
    """
    segments = [segment for segment in line.split("\r") if segment.strip()]
    return segments[-1].strip() if segments else ""


# How much of a stream is read at once, and how long a line may get: output
# without any newline must not grow without bound. A longer line is left out
# as a whole and named by a note in its place; a part of it could hold a part
# of a passphrase assignment, which the redaction would not recognise.
_READ_SIZE = 64 * 1024
_MAX_LINE_SIZE = 1024 * 1024
_LINE_LEFT_OUT = b"[a line of more than 1 MiB was left out]"

# How long a failed command waits for its process to end: the grace before
# SIGKILL and as long again. The wait for the exit also waits for both pipes,
# which may have no reader; the caller's post-backup hooks must not wait on it.
_END_SECONDS = 10.0


# What ssh runs on the remote host; the command itself follows on stdin, its
# length in bytes first (it may hold newlines), so it never shows in the
# host's process list. It runs only once all those bytes arrived, since a
# part of it could still be a valid command; a final "." keeps any trailing
# newline of it. Without a PTY the host sends no signal when the connection
# closes, and a Borg that prints nothing for a while would keep running with
# the repository locked. stdin stays open until the local ssh ends; `cat`
# then sees EOF and the remote process group is hung up. `cat`
# rather than `read`, which a shell TMOUT would end early; it holds no
# output, so it never keeps the channel open. The command starts with SIGHUP
# ignored: Borg sets its own handler and releases its lock, while a wrapper
# script around Borg lives on to undo what it did before Borg started.
_REMOTE_SHELL = (
    "sh -c 'read -r n && c=$(dd bs=1 count=$n 2>/dev/null) && "
    '[ $(printf %s "$c" | wc -c) -eq $n ] || '
    '{ echo "Could not read the remote command" >&2; exit 2; }; c=${c%.}; '
    "exec 3<&0 </dev/null; { cat <&3 >/dev/null; kill -HUP 0; } >/dev/null 2>&1 & "
    'exec 3<&-; trap "" HUP; eval "$c"\''
)


def _keep_final_state(unfinished: bytes) -> bytes:
    """Of a line that is still overwritten with \\r, the last state that
    shows something and what follows it: what `_collapse_carriage_returns`
    keeps once the line has ended. A line with a passphrase assignment is
    held as it is: the redaction needs the assignment whole, and the value
    may itself hold a carriage return."""
    if b"\r" not in unfinished or b"BORG_PASSPHRASE=" in unfinished:
        return unfinished
    *states, tail = unfinished.split(b"\r")
    shown = next((state for state in reversed(states) if state.strip()), b"")
    return shown + b"\r" + tail if shown else tail


async def _lines(stream, *, overwritten: bool = False):
    """The lines of a process's output, whatever their length.

    The stream is read in chunks: `readline()` fails once 64 KiB have come
    without a newline, which progress that ends in carriage returns reaches
    after some hundred updates. With `overwritten`, the stream's lines are
    collapsed by the caller, and of an unfinished one only what that keeps
    is held.
    """
    unfinished = b""
    too_long = False
    while True:
        chunk = await stream.read(_READ_SIZE)
        if not chunk:
            break
        *lines, unfinished = (unfinished + chunk).split(b"\n")
        for line in lines:
            too_long = too_long or len(line) > _MAX_LINE_SIZE
            yield _LINE_LEFT_OUT if too_long else line
            too_long = False
        if overwritten:
            unfinished = _keep_final_state(unfinished)
        if too_long or len(unfinished) > _MAX_LINE_SIZE:
            too_long = True
            unfinished = b""
    if too_long:
        yield _LINE_LEFT_OUT
    elif unfinished:
        yield unfinished


# The records of `--log-json` that report progress and are not kept.
_PROGRESS_RECORDS = frozenset(
    {"archive_progress", "progress_message", "progress_percent"}
)


def _logged_text(record: dict, line: str) -> str:
    """What a `--log-json` record adds to the backup's output, as the text
    Borg prints without that flag: a log message, or a file's status as
    `--list` reports it. Progress adds nothing; any other record is kept as
    the line it came in. JSON can name a character that cannot be written
    or stored, as Borg does for a path that is not UTF-8: such a one becomes
    `?`."""
    if record["type"] in _PROGRESS_RECORDS:
        return ""
    text = line
    if record["type"] == "log_message":
        message = record.get("message")
        if isinstance(message, str):
            text = message
    if record["type"] == "file_status":
        status, path = record.get("status"), record.get("path")
        if isinstance(status, str) and isinstance(path, str):
            text = f"{status} {path}"
    text = text.encode("utf-8", errors="replace").decode("utf-8")
    return text.replace("\x00", "?")


def _borg_log_record(line: str) -> dict | None:
    """The object of a line Borg wrote with `--log-json`, None for any other
    line."""
    if not line.startswith("{"):
        return None
    try:
        record = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if isinstance(record, dict) and isinstance(record.get("type"), str):
        return record
    return None


def _created_archive(stdout) -> dict | None:
    """The archive in the result document of ``borg create --json``, None
    when the output is absent or is not such a document."""
    if not stdout or not stdout.strip():
        return None
    try:
        data = json.loads(stdout)
    except (ValueError, RecursionError):
        return None
    archive = data.get("archive") if isinstance(data, dict) else None
    return archive if isinstance(archive, dict) else None


def _parse_created_archive_name(stdout) -> str | None:
    """Extract the resolved archive name from ``borg create --json`` stdout.

    borg expands placeholders such as ``{hostname}-{now}`` when it creates the
    archive and reports the resolved name as ``archive.name`` in the JSON
    result document. Returns None when the output is absent or unparseable so
    the caller can fall back to the requested (template) name.
    """
    archive = _created_archive(stdout)
    name = archive.get("name") if archive else None
    if isinstance(name, str) and name.strip():
        return name.strip()
    return None


# The counters Borg reports and the largest value the column of each one
# takes.
_COUNTERS = {
    "original_size": 2**63 - 1,
    "compressed_size": 2**63 - 1,
    "deduplicated_size": 2**63 - 1,
    "nfiles": 2**31 - 1,
}


def _counters(reported: dict) -> dict:
    """The counters among what Borg reported that their columns can take.
    Writing the backup's progress and its final record does not depend on
    any of them: one that is no number, negative or too large is left out."""
    return {
        key: value
        for key, largest in _COUNTERS.items()
        if isinstance(value := reported.get(key), int)
        and not isinstance(value, bool)
        and 0 <= value <= largest
    }


def _apply_created_archive_stats(job, stdout) -> None:
    """Put the final counters of the archive ``borg create --json`` reported
    on the backup, as the local backup does: the progress ends before Borg's
    last files. A counter the document lacks, or one its column cannot take,
    keeps the backup's value: the backup's final record does not depend on
    them."""
    archive = _created_archive(stdout)
    stats = archive.get("stats") if archive else None
    if not isinstance(stats, dict):
        return
    for key, value in _counters(stats).items():
        setattr(job, key, value)


class RemoteBackupService:
    """Execute Borg backups on remote hosts via SSH"""

    def __init__(self):
        self.log_dir = Path(settings.data_dir) / "logs"
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.running_processes = {}  # Track running SSH processes by job_id

    async def execute_remote_backup(
        self,
        job_id: int,
        source_ssh_connection_id: int,
        repository_id: int,
        source_paths: List[str],
        exclude_patterns: List[str] = None,
        compression: str = "lz4",
        custom_flags: str = None,
        upload_ratelimit_kib: int = None,
        skip_hooks: bool = False,
    ) -> dict:
        """
        Main method to execute backup on remote host

        Process:
        1. Validate SSH connection and repository
        2. Build borg create command
        3. Execute via SSH on remote host
        4. Stream output and parse progress
        5. Update job status
        """
        # Reuse the same library/inline executor and cleanup policy as local backups.
        from app.services.backup_service import backup_service

        db = SessionLocal()
        repository = None
        pre_hooks_started = False
        post_hooks_ran = False
        pre_hook_logs = []
        post_hook_logs = []

        async def finish_hooks(outcome):
            nonlocal post_hooks_ran
            if skip_hooks or post_hooks_ran:
                return ""
            post_hooks_ran = True
            return await backup_service._run_post_hooks_after_early_exit(
                db, repository, job_id, post_hook_logs, backup_result=outcome
            )

        try:
            # Update job status
            job = resolve_backup_job(db, job_id)
            if not job:
                raise Exception(f"Backup job {job_id} not found")

            job.status = "running"
            job.started_at = datetime.utcnow()
            db.commit()

            logger.info(
                "Starting remote backup",
                job_id=job_id,
                source_connection_id=source_ssh_connection_id,
                repository_id=repository_id,
            )

            # Load SSH connection
            ssh_connection = (
                db.query(SSHConnection)
                .filter(SSHConnection.id == source_ssh_connection_id)
                .first()
            )
            if not ssh_connection:
                raise Exception(f"SSH connection {source_ssh_connection_id} not found")

            # Load repository
            repository = (
                db.query(Repository).filter(Repository.id == repository_id).first()
            )
            if not repository:
                raise Exception(f"Repository {repository_id} not found")

            repository_connection = resolve_repository_ssh_connection(repository, db)
            if not repository_connection:
                raise Exception(
                    "Remote backups currently only support SSH repositories. "
                    "Local repositories will be supported in a future update."
                )
            if repository_connection.id != ssh_connection.id:
                raise Exception(
                    "Remote direct backups require the source and repository "
                    "to use the same SSH connection"
                )

            # Store remote hostname for reference
            job.remote_hostname = ssh_connection.host
            db.commit()

            result = None
            borg_command = ""
            if not skip_hooks:
                pre_hooks_started = True
                hooks = await backup_service._execute_hooks(
                    db, repository, "pre-backup", job_id=job_id
                )
                pre_hooks_started = hooks["scripts_executed"] > 0
                pre_hook_logs.extend(hooks.get("execution_logs") or [])
                if not hooks["success"]:
                    should_skip = hooks.get("should_skip") or (
                        not hooks.get("using_library")
                        and repository.skip_on_hook_failure
                    )
                    if should_skip or not repository.continue_on_hook_failure:
                        # a hard failure before a library skip is not hidden
                        # by it (#1645): the backup still does not run, and
                        # its post-backup hooks still hear "skipped", but it
                        # fails
                        graceful = bool(should_skip) and not (
                            hooks.get("should_skip") and hooks["scripts_failed"]
                        )
                        result = {
                            "success": False,
                            "skipped": graceful,
                            "hooks_skipped": bool(should_skip),
                            "error": (
                                "Skipped by pre-backup script"
                                if graceful
                                else json.dumps(
                                    {
                                        "key": "backend.errors.service.preBackupHooksFailed",
                                        "params": {
                                            "failed": hooks["scripts_failed"],
                                            "total": hooks["scripts_executed"],
                                        },
                                    }
                                )
                            ),
                        }

            archive_name = f"{{hostname}}-{{now}}"
            if result is None:
                # Stage the managed restore canary on the remote host too:
                # Borg runs there, so it can only archive the canary if the
                # payload exists under a remote path (#1490).
                canary_staging = remote_restore_canary_staging(repository)

                # Build borg command
                borg_command = await self._build_remote_command(
                    repository=repository,
                    source_ssh_connection=ssh_connection,
                    archive_name=archive_name,
                    source_paths=source_paths or [],
                    exclude_patterns=exclude_patterns or [],
                    compression=compression,
                    custom_flags=custom_flags,
                    upload_ratelimit_kib=upload_ratelimit_kib,
                    borg_binary_path=ssh_connection.borg_binary_path or "borg",
                    use_sudo=ssh_connection.use_sudo,
                    canary_staging=canary_staging,
                )

                logger.info(
                    "Built borg command for remote execution",
                    job_id=job_id,
                    command=_redact_command(borg_command),
                )

                # Execute command on remote host
                result = await self._execute_ssh_command(
                    ssh_connection=ssh_connection,
                    command=borg_command,
                    job_id=job_id,
                    db=db,
                )

            # borg expanded the {hostname}-{now} placeholders on the remote
            # host and reports the resolved name in its --json result document.
            resolved_name = _parse_created_archive_name(result.get("stdout"))

            # A warning exit code only counts as a warning when borg proves it
            # wrote an archive (the result document above). An exit in the
            # warning range without it is the remote shell speaking - 127 for
            # a missing borg binary, 126 for a non-executable one - and means
            # the backup never ran.
            warning = (
                is_borg_warning_exit_code(result.get("returncode"))
                and resolved_name is not None
            )
            if warning:
                result = {**result, "success": True, "warning": True, "error": None}

            outcome = (
                "skipped"
                if result.get("hooks_skipped")
                else "warning"
                if warning
                else "success"
                if result["success"]
                else "failure"
            )
            post_error = await finish_hooks(outcome)
            if post_error:
                result = {
                    **result,
                    "success": False,
                    "skipped": False,
                    "error": (result.get("error") or "") + post_error,
                }

            # Update final job status, only after hooks settle.
            job = resolve_backup_job(db, job_id)
            # Preserve the created archive even when its post-hook fails.
            if resolved_name:
                archive_name = resolved_name
                job.archive_name = resolved_name
                _apply_created_archive_stats(job, result.get("stdout"))
            if result.get("skipped"):
                job.status = "skipped"
                job.error_message = result["error"]
            elif result["success"]:
                job.archive_name = archive_name
                job.progress = 100
                job.progress_percent = 100.0
                if warning:
                    job.status = "completed_with_warnings"
                    job.error_message = json.dumps(
                        {
                            "key": "backend.errors.service.backupCompletedWithWarning",
                            "params": {"exitCode": result["returncode"]},
                        }
                    )
                    logger.warning(
                        "Remote backup completed with warnings",
                        job_id=job_id,
                        exit_code=result["returncode"],
                    )
                else:
                    job.status = "completed"
                    logger.info("Remote backup completed successfully", job_id=job_id)
            else:
                job.status = "failed"
                job.error_message = _redact_command(
                    result.get("error") or "Remote backup failed"
                )
                logger.error(
                    "Remote backup failed", job_id=job_id, error=job.error_message
                )

            job.completed_at = datetime.utcnow()
            self._store_job_logs(
                db, job, borg_command, result, pre_hook_logs, post_hook_logs
            )
            db.commit()

            if job.status != "skipped":
                await self._send_completion_notification(
                    db=db,
                    job=job,
                    repository=repository,
                    archive_name=archive_name,
                )

            return result

        except (Exception, asyncio.CancelledError) as e:
            # A database error leaves the session in a failed transaction,
            # which would fail the post-backup hooks and the write below too.
            # The hooks run also when the rollback fails.
            try:
                db.rollback()
            except Exception as rollback_error:
                logger.warning(
                    "Rollback after a failed remote backup failed",
                    job_id=job_id,
                    error=str(rollback_error),
                )
            post_error = ""
            if pre_hooks_started:
                post_error = await finish_hooks("failure")
            logger.error(
                "Remote backup execution failed",
                job_id=job_id,
                error=str(e),
                exc_info=True,
            )

            # Update job status
            job = resolve_backup_job(db, job_id)
            if job:
                job.status = "failed"
                job.error_message = (str(e) or "Backup cancelled") + post_error
                job.completed_at = datetime.utcnow()
                if pre_hook_logs or post_hook_logs:
                    self._store_job_logs(db, job, "", {}, pre_hook_logs, post_hook_logs)
                db.commit()

            raise
        finally:
            db.close()

    def _store_job_logs(
        self,
        db: Session,
        job,
        command: str,
        result: dict,
        pre_hook_logs: list[str] = None,
        post_hook_logs: list[str] = None,
    ) -> None:
        """Keep the remote borg output the way the local path keeps its own.

        The transcript is the redacted command, borg's stderr and its --json
        result. Per the log save policy it goes to a per-job file (so the
        Activity view can stream it) or, when the policy says not to keep a
        file, into the job row like local backups do.
        """
        parts = [*(pre_hook_logs or []), f"$ {command}"]
        for stream in ("stderr", "stdout"):
            text = (result.get(stream) or "").strip()
            if text:
                parts.append(text)
        parts.extend(post_hook_logs or [])
        transcript = _redact_command("\n".join(parts))

        try:
            should_save = job_has_logs_by_policy(
                job,
                get_log_save_policy(db),
                output_text=transcript,
                status=job.status,
                exit_code=result.get("returncode"),
            )
            if should_save:
                log_file = (
                    self.log_dir
                    / f"backup_job_{job.id}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log"
                )
                log_file.write_text(transcript + "\n")
                job.log_file_path = str(log_file)
                job.logs = f"Logs saved to: {log_file.name}"
            else:
                job.logs = transcript
        except Exception as e:
            job.logs = transcript
            logger.warning(
                "Failed to save remote backup log file, kept transcript in DB",
                job_id=job.id,
                error=str(e),
            )

    async def _send_completion_notification(
        self,
        db: Session,
        job,
        repository: Repository,
        archive_name: str,
    ) -> None:
        try:
            stats = {
                "original_size": job.original_size,
                "compressed_size": job.compressed_size,
                "deduplicated_size": job.deduplicated_size,
            }
            if job.status == "completed":
                await notification_service.send_backup_success(
                    db,
                    repository.name,
                    archive_name,
                    stats=stats,
                    completion_time=job.completed_at,
                    started_at=job.started_at,
                    nfiles=job.nfiles,
                )
            elif job.status == "completed_with_warnings":
                await notification_service.send_backup_warning(
                    db,
                    repository.name,
                    archive_name,
                    job.error_message,
                    stats=stats,
                    completion_time=job.completed_at,
                    started_at=job.started_at,
                    nfiles=job.nfiles,
                )
            else:
                await notification_service.send_backup_failure(
                    db,
                    repository.name,
                    job.error_message,
                    job_id=job.id,
                )
        except Exception as e:
            logger.warning(
                "Remote backup notification failed",
                job_id=job.id,
                status=job.status,
                error=str(e),
                exc_info=True,
            )

    async def _build_remote_command(
        self,
        repository: Repository,
        archive_name: str,
        source_paths: List[str],
        exclude_patterns: List[str],
        compression: str = "lz4",
        custom_flags: str = None,
        upload_ratelimit_kib: int = None,
        borg_binary_path: str = "/usr/bin/borg",
        use_sudo: bool = False,
        source_ssh_connection: SSHConnection | None = None,
        canary_staging: tuple[str, str, str] | None = None,
    ) -> str:
        """
        Build the borg create command for remote execution

        Returns command like:
        BORG_PASSPHRASE='secret' borg create \
          --progress --stats --json --log-json \
          --compression lz4 \
          ssh://user@repo-host:/path::{hostname}-{now} \
          /data /etc

        With use_sudo, the sudoers ``env_keep`` allowlist preserves the Borg
        variables required by the command without granting arbitrary environment
        control through ``SETENV``.

        With canary_staging, the command first writes the managed restore
        canary on the remote host and then runs borg from the staging root, so
        the canary archives under the same hidden .borg-ui/restore-canaries
        namespace a local backup produces and the restore check can extract
        it (#1490). Staging runs as the SSH user ahead of any sudo: the
        generated payload is world-readable, so root can archive it, and every
        other source is absolute, so the changed cwd only shapes the canary.
        """
        validate_operand(archive_name, "archive name")
        canary_root = None
        if canary_staging is not None:
            staging_script, canary_root, archive_source_path = canary_staging
            source_paths = [*source_paths, archive_source_path]
        for source in source_paths:
            validate_source(source)

        # Get DB session for connection lookup
        db = SessionLocal()
        try:
            repo_url = self._get_repository_url(
                repository, db, source_ssh_connection=source_ssh_connection
            )
            remote_path = effective_repository_remote_path(repository, db)
        finally:
            db.close()

        # Environment for borg, as shell assignments in front of the command.
        # No BORG_EXIT_CODES here, unlike every environment we build for a borg
        # we run ourselves: with use_sudo these pass through the sudoers
        # env_keep allowlist, which the operator maintains on the remote host
        # and which docs/ssh-keys.md documents as exactly four variables. A
        # fifth would be dropped by sudo until every remote host is edited, so
        # a sudo backup would keep the legacy codes while a non-sudo one moved
        # to the modern set. Remote-direct stays on legacy until that
        # allowlist can change with it.
        env_assignments = [
            "BORG_UNKNOWN_UNENCRYPTED_REPO_ACCESS_IS_OK=yes",
            "BORG_RELOCATED_REPO_ACCESS_IS_OK=yes",
        ]

        # Add passphrase environment variable if needed
        if (
            repository.encryption
            and repository.encryption != "none"
            and repository.passphrase
        ):
            # Use shlex.quote to safely escape the passphrase
            escaped_passphrase = shlex.quote(repository.passphrase)
            env_assignments.append(f"BORG_PASSPHRASE={escaped_passphrase}")

        # The effective path applies the repository connection's sudo policy.
        # For remote-direct backups this makes Borg use the same privileged
        # identity when it contacts the repository as other repository actions.
        if remote_path:
            env_assignments.append(f"BORG_REMOTE_PATH={shlex.quote(remote_path)}")

        cmd_parts = list(env_assignments)

        # Borg binary path (optionally prefixed with sudo)
        borg_command = shlex.quote(borg_binary_path)
        if use_sudo:
            # sudoers preserves only the documented Borg variables through its
            # env_keep allowlist. -n fails fast instead of waiting for a password
            # and -H keeps Borg's root cache out of the SSH user's home.
            if borg_binary_path == "borg":
                # Resolve Borg with the SSH user's PATH before sudo applies its
                # secure_path. The documented sudoers env_keep allowlist keeps
                # the required Borg variables while NOSETENV prevents arbitrary
                # environment changes.
                cmd_parts = [
                    "export",
                    *env_assignments,
                    "&&",
                    "borg_path=$(command -v borg)",
                    "&&",
                ]
                borg_command = '"$borg_path"'
            cmd_parts.extend(["sudo", "-n", "-H"])
        cmd_parts.append(borg_command)

        # Create command
        cmd_parts.append("create")

        # Flags. --log-json puts the progress on stderr as one JSON object
        # per line, as the local backup reads it; --json prints the result
        # document on stdout once the archive is written.
        cmd_parts.extend(["--progress", "--stats", "--json", "--log-json"])
        if upload_ratelimit_kib:
            cmd_parts.extend(["--upload-ratelimit", str(upload_ratelimit_kib)])

        # Compression
        if compression:
            cmd_parts.extend(["--compression", shlex.quote(compression)])

        # Custom flags: allowlisted and re-quoted, since this is a shell string
        custom_flag_list = parse_borg_flags(
            custom_flags, "create", 1, local_paths=False
        )
        if custom_flag_list:
            cmd_parts.append(shlex.join(custom_flag_list))

        # Exclude patterns
        for pattern in exclude_patterns:
            cmd_parts.extend(["--exclude", shlex.quote(pattern)])

        # Repository and archive name
        archive_path = f"{repo_url}::{archive_name}"
        cmd_parts.extend(["--", shlex.quote(archive_path)])

        # Source paths
        for path in source_paths:
            cmd_parts.append(shlex.quote(path))

        command = " ".join(cmd_parts)
        if canary_staging is not None:
            command = f'{staging_script} && cd "{canary_root}" && {command}'
        return command

    def _extract_remote_repository_path(self, repository_path: str) -> str:
        """Return the path part of a repository location as seen from the SSH host."""
        if repository_path.startswith("ssh://"):
            parsed = urlparse(repository_path)
            return parsed.path or "/"

        scp_match = re.match(r"^[^@]+@[^:]+:(.+)$", repository_path)
        if scp_match:
            return scp_match.group(1)

        return repository_path

    def _get_repository_url(
        self,
        repository: Repository,
        db: Session,
        source_ssh_connection: SSHConnection | None = None,
    ) -> str:
        """
        Get the repository URL that a remote host should use

        Examples:
        - SSH repo: ssh://backup@repo-host:22/path
        """
        connection = resolve_repository_ssh_connection(repository, db)
        if connection:
            if (
                source_ssh_connection is not None
                and connection.id == source_ssh_connection.id
            ):
                return self._extract_remote_repository_path(repository.path)

            if repository.path.startswith("ssh://") or re.match(
                r"^[^@]+@[^:]+:.+", repository.path
            ):
                return validate_repository_location(repository.path)

            # Get SSH connection details
            return validate_repository_location(
                f"ssh://{connection.username}@{connection.host}:{connection.port}{repository.path}"
            )
        else:
            raise NotImplementedError(
                "Local repositories are not yet supported for remote backups. "
                "Please use an SSH repository."
            )

    async def _execute_ssh_command(
        self, ssh_connection: SSHConnection, command: str, job_id: int, db: Session
    ) -> dict:
        """
        Execute command on remote host via SSH
        Stream stdout/stderr; the progress is parsed from stderr
        """
        process = None
        try:
            # Load SSH key
            ssh_key = (
                db.query(SSHKey).filter(SSHKey.id == ssh_connection.ssh_key_id).first()
            )
            if not ssh_key:
                raise Exception(f"SSH key {ssh_connection.ssh_key_id} not found")

            # Decrypt and write SSH key to temp file
            key_file_path = write_ssh_key_to_tempfile(ssh_key)

            try:
                # Build SSH command
                ssh_cmd = [
                    "ssh",
                    *ssh_key_auth_args(key_file_path),
                    *host_key_ssh_opts(ssh_connection, db),
                    "-o",
                    "ServerAliveInterval=60",
                    "-o",
                    "ServerAliveCountMax=3",
                    # No terminal, whatever the ssh config says: the command
                    # arrives on stdin byte for byte.
                    "-T",
                    "-p",
                    str(ssh_connection.port),
                    "--",
                    ssh_destination(ssh_connection.username, ssh_connection.host),
                    _REMOTE_SHELL,
                ]

                logger.info(
                    "Executing SSH command", job_id=job_id, host=ssh_connection.host
                )

                # Execute command
                process = await asyncio.create_subprocess_exec(
                    *ssh_cmd,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                # Left open: it closes when ssh or this process ends.
                script = command.encode() + b"."
                process.stdin.write(b"%d\n" % len(script) + script)

                self.running_processes[job_id] = process

                # Track PID on remote host (if possible to extract from output)
                job = resolve_backup_job(db, job_id)
                live = None
                if job:
                    live = JobLiveValues(job, *_LIVE_REMOTE_PROGRESS)
                    # written elsewhere: read only
                    live.total_expected_size = job.total_expected_size
                if job and process.pid:
                    job.remote_process_pid = process.pid
                    db.commit()

                # While Borg runs, the session and the job's rows are used in
                # threads only, one turn at a time; the loop keeps plain
                # values. The session's read ends here, and with it its hold
                # on a pooled connection.
                turns = JobSessionTurns(db, job_id=job_id, job_type="remote_backup")
                db.rollback()

                def write_progress_turn(snapshot):
                    snapshot.apply_to(job)
                    db.commit()
                    return job.total_expected_size

                async def write_progress(snapshot):
                    expected = await turns.attempt(write_progress_turn, snapshot)
                    if expected is not TURN_MISSED:
                        live.total_expected_size = expected

                # Read output and parse progress
                stdout_lines = []
                stderr_lines = []

                async def read_stdout():
                    async for line in _lines(process.stdout):
                        # Redact at capture, like stderr below: a remote shell
                        # error can echo the whole command line — with its
                        # BORG_PASSPHRASE assignment — on either stream, and
                        # stdout_lines is returned and stored. Redaction never
                        # alters borg's own JSON, so the result document is
                        # still read unchanged.
                        stdout_lines.append(
                            _redact_command(
                                line.decode("utf-8", errors="replace").strip()
                            )
                        )

                async def read_stderr():
                    async for line in _lines(process.stderr, overwritten=True):
                        text = line.decode("utf-8", errors="replace")
                        line_str = _collapse_carriage_returns(text)
                        record = _borg_log_record(line_str)
                        if record is None:
                            # Redact before collapsing: the redaction needs
                            # the assignment whole, and a quoted value may
                            # itself hold a carriage return.
                            line_str = _collapse_carriage_returns(_redact_command(text))
                        else:
                            # Every progress report begins a write in a turn
                            # of its own; while one is under way the newest
                            # values follow it. Borg's last report carries no
                            # counters.
                            if record["type"] == "archive_progress":
                                if live is not None and not record.get("finished"):
                                    self._apply_progress_json(job_id, record, live)
                                    turns.start(lambda: write_progress(live.copy()))
                                continue
                            line_str = _logged_text(record, line_str)
                        # Redact at capture: a remote shell can echo the
                        # BORG_PASSPHRASE assignment back on stderr, and every
                        # downstream path (debug log, transcript, result) reads
                        # from stderr_lines. A record's text is redacted here,
                        # once it is read out of the JSON.
                        line_str = _redact_command(line_str)
                        if not line_str:
                            continue
                        stderr_lines.append(line_str)
                        logger.debug(
                            "Remote backup stderr", job_id=job_id, line=line_str
                        )

                # Read both streams concurrently. The progress write still
                # under way ends first, also when a stream fails or the task
                # is cancelled; no turn is made after that, and the rows are
                # the loop's again.
                try:
                    await turns.follow(read_stdout(), read_stderr(), strict=True)
                finally:
                    if live is not None:
                        live.apply_to(job)

                # Wait for process to complete
                returncode = await process.wait()

                # Clean up
                self.running_processes.pop(job_id, None)

                # Return transport facts only; whether a non-zero exit is a
                # borg warning or a failure is decided by the caller, which
                # knows what command ran and what output to expect. On failure,
                # borg's last line on stderr names the cause; surface it next
                # to the exit code. stderr_lines is already redacted at
                # capture, and redaction must precede this truncation (a
                # cut-off quoted assignment would no longer match the
                # redaction pattern).
                success = returncode == 0
                error = None
                if not success:
                    error = f"Remote backup failed with exit code {returncode}"
                    if stderr_lines:
                        cause = stderr_lines[-1][:300]
                        error = f"{error}: {cause}"
                return {
                    "success": success,
                    "returncode": returncode,
                    "stdout": "\n".join(stdout_lines),
                    "stderr": "\n".join(stderr_lines),
                    "error": error,
                }

            finally:
                # Clean up temporary key file
                try:
                    os.unlink(key_file_path)
                except Exception as e:
                    logger.warning(
                        "Failed to delete temporary key file",
                        path=key_file_path,
                        error=str(e),
                    )

        except Exception as e:
            logger.error(
                "SSH command execution failed",
                job_id=job_id,
                error=str(e),
                exc_info=True,
            )
            try:
                # The caller goes on with the session; a database error would
                # have left it in a failed transaction. Released before the
                # wait for the process below.
                db.rollback()
            finally:
                if process is not None and process.returncode is None:
                    # Borg would run on, holding the repository's lock, behind
                    # a job that has failed.
                    try:
                        await asyncio.wait_for(
                            terminate_process(process, job_id, "remote backup"),
                            _END_SECONDS,
                        )
                    except asyncio.TimeoutError:
                        logger.warning(
                            "Remote backup process did not end", job_id=job_id
                        )
                if process is None or process.returncode is not None:
                    # Still tracked otherwise, so that a cancel can end it.
                    self.running_processes.pop(job_id, None)
            return {
                "success": False,
                "returncode": -1,
                "stdout": "",
                "stderr": "",
                "error": str(e),
            }

    @staticmethod
    def _apply_progress_json(job_id: int, data: dict, live) -> None:
        """Update the job's live progress values from Borg JSON output"""
        try:
            # Extract progress information
            for key, value in _counters(data).items():
                setattr(live, key, value)

            # Update progress percentage (estimate based on original size)
            if live.total_expected_size and live.total_expected_size > 0:
                progress = min(
                    100.0, (live.original_size / live.total_expected_size) * 100
                )
                live.progress_percent = progress
                live.progress = int(progress)

        except Exception as e:
            logger.error(
                "Failed to update progress from JSON", job_id=job_id, error=str(e)
            )

    async def verify_remote_borg(self, ssh_connection_id: int) -> Dict:
        """
        Check if Borg is installed on remote host
        Returns: {installed: bool, version: str, path: str}
        """
        db = SessionLocal()
        try:
            ssh_connection = (
                db.query(SSHConnection)
                .filter(SSHConnection.id == ssh_connection_id)
                .first()
            )
            if not ssh_connection:
                raise Exception(f"SSH connection {ssh_connection_id} not found")

            # Load SSH key
            ssh_key = (
                db.query(SSHKey).filter(SSHKey.id == ssh_connection.ssh_key_id).first()
            )
            if not ssh_key:
                raise Exception(f"SSH key {ssh_connection.ssh_key_id} not found")

            # Decrypt and write SSH key to temp file
            key_file_path = write_ssh_key_to_tempfile(ssh_key)

            try:
                # Try to find borg binary
                borg_path = ssh_connection.borg_binary_path or "borg"

                if ssh_connection.use_sudo and borg_path == "borg":
                    remote_command = (
                        "borg_path=$(command -v borg) && "
                        'exec sudo -n -H "$borg_path" --version'
                    )
                elif ssh_connection.use_sudo:
                    remote_command = f"sudo -n -H {shlex.quote(borg_path)} --version"
                else:
                    remote_command = f"{shlex.quote(borg_path)} --version"

                # Build SSH command to check borg
                ssh_cmd = [
                    "ssh",
                    *ssh_key_auth_args(key_file_path),
                    *host_key_ssh_opts(ssh_connection, db),
                    "-p",
                    str(ssh_connection.port),
                    "--",
                    ssh_destination(ssh_connection.username, ssh_connection.host),
                    remote_command,
                ]

                logger.info(
                    "Checking for Borg on remote host",
                    connection_id=ssh_connection_id,
                    host=ssh_connection.host,
                )

                process = await asyncio.create_subprocess_exec(
                    *ssh_cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )

                stdout, stderr = await process.communicate()
                returncode = process.returncode

                if returncode == 0:
                    version_output = stdout.decode("utf-8", errors="replace").strip()
                    # Parse version from output like "borg 1.2.4"
                    version_match = re.search(
                        r"borg\s+([\d.]+)", version_output, re.IGNORECASE
                    )
                    version = version_match.group(1) if version_match else "unknown"

                    logger.info(
                        "Borg found on remote host",
                        connection_id=ssh_connection_id,
                        version=version,
                        path=borg_path,
                    )

                    return {"installed": True, "version": version, "path": borg_path}
                else:
                    # No passphrase is involved in a --version probe, but the
                    # stream is redacted anyway: every stderr that leaves this
                    # service is, so no future caller has to re-check.
                    stderr_text = _redact_command(
                        stderr.decode("utf-8", errors="replace")
                    )
                    logger.warning(
                        "Borg not found on remote host",
                        connection_id=ssh_connection_id,
                        stderr=stderr_text,
                    )
                    return {
                        "installed": False,
                        "version": None,
                        "path": None,
                        "error": stderr_text,
                    }

            finally:
                try:
                    os.unlink(key_file_path)
                except Exception as e:
                    logger.warning(
                        "Failed to delete temporary key file",
                        path=key_file_path,
                        error=str(e),
                    )

        except Exception as e:
            logger.error(
                "Failed to verify remote borg",
                connection_id=ssh_connection_id,
                error=str(e),
                exc_info=True,
            )
            return {"installed": False, "version": None, "path": None, "error": str(e)}
        finally:
            db.close()

    async def cancel_remote_backup(self, job_id: int) -> bool:
        """
        Cancel running remote backup by terminating SSH process
        """
        try:
            process = self.running_processes.get(job_id)
            if process:
                logger.info("Cancelling remote backup", job_id=job_id)
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    logger.warning(
                        "Remote backup did not terminate, killing", job_id=job_id
                    )
                    process.kill()
                    await process.wait()

                # The command may have ended and stopped tracking it meanwhile.
                self.running_processes.pop(job_id, None)

                # Update job status
                db = SessionLocal()
                try:
                    job = resolve_backup_job(db, job_id)
                    if job:
                        job.status = "failed"
                        job.error_message = "Backup cancelled by user"
                        job.completed_at = datetime.utcnow()
                        db.commit()
                finally:
                    db.close()

                return True
            else:
                logger.warning("No running process found for job", job_id=job_id)
                return False

        except Exception as e:
            logger.error(
                "Failed to cancel remote backup",
                job_id=job_id,
                error=str(e),
                exc_info=True,
            )
            return False


# Global instance
remote_backup_service = RemoteBackupService()
