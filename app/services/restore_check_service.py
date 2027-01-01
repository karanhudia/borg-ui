from __future__ import annotations

import asyncio
import json
import tempfile
import time
from datetime import datetime
from pathlib import Path

import structlog
from fastapi import HTTPException

from app.config import settings
from app.core.borg_errors import is_borg_warning_exit_code
from app.core.borg_router import BorgRouter
from app.database.database import SessionLocal
from app.database.models import AgentJob, AgentMachine, Repository
from app.services.job_admission import (
    TRANSIENT_READ_WAIT_SECONDS,
    refused_by_running_listing,
)
from app.services.notification_service import NotificationService
from app.services.operations.job_facade import resolve_maintenance_job
from app.services.restore_check_probe import (
    compare_restored_probe_paths,
    is_pattern,
    link_sources_to_resolve,
    parse_archive_items,
    source_pattern,
)
from app.services.restore_check_canary import (
    CANARY_MANIFEST,
    get_legacy_restore_canary_archive_paths,
    get_restore_canary_archive_paths,
    get_restore_canary_archive_pattern,
    verify_restored_canary,
)
from app.utils.fs import remove_tree_permission_aware
from app.utils.http_detail import detail_text
from app.utils.borg_env import (
    build_repository_borg_env,
    cleanup_temp_key_file,
    effective_repository_remote_path,
    with_lock_wait,
)

from app.services.process_cancel import (
    terminate_process,
    terminate_tracked_process,
)

logger = structlog.get_logger()

# Hard-link originals named in one listing: a command line has a size limit.
PROBE_SOURCES_PER_LISTING = 200


def get_process_start_time(pid: int) -> int:
    try:
        with open(f"/proc/{pid}/stat", "r") as handle:
            stat_data = handle.read()
        fields = stat_data.split(")")[1].split()
        return int(fields[19])
    except Exception as exc:
        logger.error(
            "Failed to read process start time for restore check",
            pid=pid,
            error=str(exc),
        )
        return 0


def _parse_probe_paths(raw_probe_paths: str | None) -> list[str]:
    if not raw_probe_paths:
        return []
    try:
        parsed = json.loads(raw_probe_paths)
    except json.JSONDecodeError:
        return []
    if not isinstance(parsed, list):
        return []
    return [path for path in parsed if isinstance(path, str) and path.strip()]


def _coerce_archive_timestamp(archive: dict | str) -> str:
    if isinstance(archive, str):
        return archive
    for key in ("start", "time", "end", "ts"):
        value = archive.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def _select_latest_archive(
    archives: list[dict | str],
    name: str | None = None,
    archive_id: str | None = None,
) -> dict | str | None:
    """The newest archive, or the newest one called `name` when given, or
    the one with `archive_id` when given (a plan's post-backup restore check
    targets the archive its backup created; a Borg 2 series shares one
    name, so the newest of the name can be another plan's backup, #1232).
    None when the id is not listed: never a different archive."""
    if archive_id:
        for archive in archives:
            if isinstance(archive, dict) and archive.get("id") == archive_id:
                return archive
        return None
    if name:
        archives = [a for a in archives if _get_archive_name(a) == name]
    if not archives:
        return None
    return max(archives, key=_coerce_archive_timestamp)


def _recorded_archive_missing(archive_id: str) -> str:
    return (
        f"The archive this backup created (id {archive_id}) is not in the "
        "repository, so its restore check cannot run; it may have been deleted "
        "or pruned. No other archive was verified in its place."
    )


def _get_archive_name(archive: dict | str | None) -> str:
    if isinstance(archive, str):
        return archive
    if not isinstance(archive, dict):
        return ""
    for key in ("name", "archive", "id"):
        value = archive.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def _get_archive_selector(archive: dict | str | None, repository) -> str:
    """Selector that resolves to exactly one archive.

    Borg 2 archives in a series share one name and are told apart by id, so
    extract needs the aid: selector - a bare series name matches every
    archive in the series and borg refuses to pick one. Borg 1 names are
    unique and are passed as-is.
    """
    name = _get_archive_name(archive)
    if getattr(repository, "borg_version", 1) != 2:
        return name
    if isinstance(archive, dict):
        archive_id = archive.get("id")
        if isinstance(archive_id, str) and archive_id:
            return f"aid:{archive_id}"
    return name


# Upper bounds so a delegated restore-check cannot wait on the agent forever:
# fail if the job is never claimed (agent offline) or goes silent (agent died).
_AGENT_OP_CLAIM_TIMEOUT_SECONDS = 120
_AGENT_OP_STALL_TIMEOUT_SECONDS = 600
# An agent reports a keepalive while its Borg is silent (0.1.7), which holds
# off the stall timeout; this bounds how long a job may keep doing so without
# any progress, so a hung but live process is not waited on forever.
_AGENT_OP_NO_PROGRESS_MAX_SECONDS = 6 * 3600


_MODE_LABELS = {
    "full_archive": "Full Archive",
    "canary": "Canary",
    "probe_paths": "Probe Paths",
}


# Spec 2026-12-15 phase 4: an agent from before #1753 does not compare.
AGENT_PROBE_NOT_COMPARED = (
    "Probe path contents are not compared with the archive by this agent's "
    "version; this check verifies the extract only"
)


def _agent_compares_probe_paths(db, repository: Repository) -> bool:
    from app.services.repository_executor import RESTORE_PROBE_HASHES_CAPABILITY

    agent = (
        db.get(AgentMachine, repository.agent_machine_id)
        if repository.agent_machine_id is not None
        else None
    )
    capabilities = (agent.capabilities if agent is not None else None) or []
    return RESTORE_PROBE_HASHES_CAPABILITY in capabilities


def _agent_probe_summary(verification) -> dict[str, int] | None:
    """The counts of an agent's comparison, or None when it reports none."""
    summary = verification.get("summary") if isinstance(verification, dict) else None
    if not isinstance(summary, dict):
        return None
    counts = {
        key: summary.get(key)
        for key in ("files", "bytes", "missing", "mismatched", "absent_paths")
    }
    if any(type(value) is not int or value < 0 for value in counts.values()):
        return None
    return counts


def _record_where_it_runs(
    db, job, repository: Repository, on_agent: bool, kept_agent_job_id: int | None
) -> None:
    """Spec 2026-12-15 phase 5: where the check runs, for the evidence. An
    agent run keeps the agent's id and its name as it is now. A check taken
    up again after a restart names the agent of its kept job, keeping the
    name its first process saved when that is the same agent."""
    operation = job.operation
    operation.execution_mode = "agent" if on_agent else "server"
    if not on_agent:
        return
    recorded = (operation.params or {}).get("agent_id")
    if kept_agent_job_id is not None:
        agent_job = db.get(AgentJob, kept_agent_job_id)
        if agent_job is None:
            return
        if agent_job.agent_machine_id != recorded:
            _record_agent(db, operation, agent_job.agent_machine_id)
    elif "agent_id" not in (operation.params or {}):
        _record_agent(db, operation, repository.agent_machine_id)


def _record_agent(db, operation, agent_id: int | None) -> None:
    agent = db.get(AgentMachine, agent_id) if agent_id is not None else None
    params = dict(operation.params or {})
    params["agent_id"] = agent_id
    params["agent_name"] = agent.name if agent is not None else None
    operation.params = params


class RestoreCheckService:
    """Restore latest archive into a disposable temp directory to verify restorability."""

    def __init__(self):
        self.log_dir = Path(settings.data_dir) / "logs"
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.running_processes: dict[int, asyncio.subprocess.Process] = {}
        # Checks whose cancel was requested while they ran: an extract must
        # not start after it (the canary's legacy-path retry included).
        self.cancelled_jobs: set[int] = set()
        self._active_jobs: set[int] = set()

    async def cancel_restore_check(self, job_id: int) -> bool:
        """Cancel a running restore check by terminating its tracked process."""
        if job_id in self._active_jobs:
            # Only a running check is remembered; its run clears the mark.
            self.cancelled_jobs.add(job_id)
        return await terminate_tracked_process(
            self.running_processes, job_id, "restore check"
        )

    def _save_job_logs(self, job, job_id: int, raw_logs: list[str]) -> None:
        if not raw_logs:
            return

        log_file = (
            self.log_dir
            / f"restore_check_job_{job_id}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log"
        )
        try:
            log_file.write_text("\n".join(raw_logs), encoding="utf-8")
            job.log_file_path = str(log_file)
            job.has_logs = True
            job.logs = f"Logs saved to: {log_file.name}"
        except Exception as exc:
            job.has_logs = False
            job.logs = f"Failed to save logs: {exc}"

    async def _send_completion_notification(
        self,
        *,
        db,
        repository: Repository,
        job,
        queued: tuple[str, list[str]] | None = None,
    ) -> None:
        """`queued` is the mode and the restore paths of the agent job that
        ran the check (`_queued_agent_check`)."""
        if job.status not in {
            "completed",
            "completed_with_warnings",
            "failed",
            "needs_backup",
        }:
            return

        try:
            duration_seconds = None
            if job.started_at and job.completed_at:
                duration_seconds = int(
                    (job.completed_at - job.started_at).total_seconds()
                )

            full_archive = bool(job.full_archive)
            probe_paths = _parse_probe_paths(
                job.probe_paths or repository.restore_check_paths
            )
            mode = (
                "full_archive"
                if full_archive
                else "probe_paths"
                if probe_paths
                else "canary"
            )
            if queued is not None:
                mode, queued_paths = queued
                full_archive = mode == "full_archive"
                probe_paths = queued_paths if mode == "probe_paths" else []

            await NotificationService.send_restore_check_completion(
                db=db,
                repository_name=repository.name,
                repository_path=repository.path,
                status=job.status,
                mode=mode,
                archive_name=job.archive_name,
                duration_seconds=duration_seconds,
                error_message=job.error_message,
                check_type="scheduled" if job.scheduled_restore_check else "manual",
                probe_paths=probe_paths,
                full_archive=full_archive,
            )
            logger.info(
                "Restore check notification sent", job_id=job.id, status=job.status
            )
        except Exception as exc:
            logger.error(
                "Failed to send restore check notification",
                job_id=job.id,
                error=str(exc),
            )

    async def execute_restore_check(
        self,
        job_id: int,
        repository_id: int,
        *,
        kept_agent_job_id: int | None = None,
    ):
        """`kept_agent_job_id` is the agent job of a check whose extract the
        agent kept running through a server restart: the check goes on from
        that job's verdict, and nothing is queued a second time."""
        self._active_jobs.add(job_id)
        db = SessionLocal()
        temp_key_file = None
        temp_restore_dir = None
        job = None
        repository: Repository | None = None
        raw_logs: list[str] = []
        logs_saved = False
        use_canary = False

        try:
            job = resolve_maintenance_job(db, job_id, "restore_check")
            if not job:
                logger.error("Restore check job not found", job_id=job_id)
                return

            repository = (
                db.query(Repository).filter(Repository.id == repository_id).first()
            )
            if not repository:
                job.status = "failed"
                job.error_message = f"Repository not found (ID: {repository_id})"
                job.completed_at = datetime.utcnow()
                db.commit()
                return

            from app.services.repository_executor import is_agent_executor

            on_agent = kept_agent_job_id is not None or is_agent_executor(repository)
            _record_where_it_runs(db, job, repository, on_agent, kept_agent_job_id)
            # before any wait: the agent wait expires the session's objects
            db.commit()
            if on_agent:
                # Agent-executor repos verify on the node: the server can't reach
                # the node's filesystem (or, for agent-owned repos, the repo).
                await self._execute_agent_restore_check(
                    db, job, job_id, repository, kept_agent_job_id=kept_agent_job_id
                )
                return

            job.status = "running"
            job.started_at = datetime.utcnow()
            job.progress = 5
            job.progress_message = "Selecting latest archive for restore verification"
            db.commit()

            env, temp_key_file = build_repository_borg_env(
                repository,
                db,
                keepalive=True,
                show_progress=True,
            )
            full_archive = bool(job.full_archive)
            probe_paths = _parse_probe_paths(
                job.probe_paths or repository.restore_check_paths
            )
            use_canary = not full_archive and not probe_paths
            archives = await BorgRouter(repository).list_archives(env=env)
            archive = _select_latest_archive(archives, job.archive_name, job.archive_id)
            archive_name = _get_archive_name(archive)
            archive_selector = _get_archive_selector(archive, repository)
            if not archive_name:
                if job.archive_id:
                    job.status = "failed"
                    job.error_message = _recorded_archive_missing(job.archive_id)
                    job.progress_message = "Recorded archive not found"
                else:
                    job.status = "needs_backup" if use_canary else "failed"
                    job.error_message = (
                        "Canary mode needs a backup that contains the Borg UI canary file. "
                        "Run a backup, then run this restore check again."
                        if use_canary
                        else "No archives available for restore verification. Run a backup, then run this restore check again."
                    )
                    job.progress_message = "Restore verification needs a backup first"
                job.progress = 100
                job.completed_at = datetime.utcnow()
                raw_logs.extend(
                    [
                        f"Restore check started for repository: {repository.name} ({repository.id})",
                        (
                            "Mode: Canary"
                            if use_canary
                            else "Mode: Full Archive"
                            if full_archive
                            else "Mode: Probe Paths"
                        ),
                        job.error_message,
                    ]
                )
                self._save_job_logs(job, job_id, raw_logs)
                logs_saved = True
                db.commit()
                await self._send_completion_notification(
                    db=db, repository=repository, job=job
                )
                return

            job.archive_name = archive_name
            job.progress = 15
            job.progress_message = (
                f"Restoring full archive {archive_name} to temporary directory"
                if full_archive
                else "Restoring managed canary payload to temporary directory"
                if use_canary
                else f"Restoring selected probe paths from {archive_name} to temporary directory"
            )
            db.commit()

            temp_restore_dir = tempfile.mkdtemp(
                prefix=f"restore-check-{repository.id}-",
                dir=settings.data_dir,
            )

            if full_archive:
                restore_paths = []
                restore_mode = "Full Archive"
            elif use_canary:
                restore_paths = get_restore_canary_archive_paths(repository)
                restore_mode = "Canary"
            else:
                restore_paths = probe_paths
                restore_mode = "Probe Paths"

            raw_logs.extend(
                [
                    f"Restore check started for repository: {repository.name} ({repository.id})",
                    f"Archive: {archive_name}",
                    f"Mode: {restore_mode}",
                    f"Restore paths: {', '.join(restore_paths) if restore_paths else 'full archive'}",
                ]
            )

            async def run_extract(paths: list[str]) -> int | None:
                cmd = BorgRouter(repository).build_restore_extract_command(
                    repository_path=repository.path,
                    archive_name=archive_selector,
                    paths=paths,
                    remote_path=effective_repository_remote_path(repository),
                    bypass_lock=repository.bypass_lock,
                )
                returncode, _stdout = await run_borg(cmd)
                return returncode

            async def run_borg(
                cmd: list[str], *, log_stdout: bool = True
            ) -> tuple[int | None, bytes]:
                process = await asyncio.create_subprocess_exec(
                    *with_lock_wait(cmd, env),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    cwd=temp_restore_dir,
                    env=env,
                    start_new_session=True,
                )

                self.running_processes[job_id] = process
                job.process_pid = process.pid
                job.process_start_time = get_process_start_time(process.pid)
                db.commit()

                # Reads the pipes while the process is terminated: its exit
                # is not seen while a full pipe goes unread.
                output = asyncio.ensure_future(process.communicate())
                if job_id in self.cancelled_jobs:
                    # The cancel landed while the process was starting and
                    # found nothing tracked to terminate.
                    await terminate_process(process, job_id, "restore check")

                stdout, stderr = await output
                if stdout and log_stdout:
                    raw_logs.extend(
                        stdout.decode("utf-8", errors="replace").splitlines()
                    )
                if stderr:
                    raw_logs.extend(
                        stderr.decode("utf-8", errors="replace").splitlines()
                    )
                return process.returncode, stdout or b""

            restore_path_attempts = [restore_paths]
            if use_canary:
                legacy_paths = get_legacy_restore_canary_archive_paths(repository)
                if legacy_paths != restore_paths:
                    restore_path_attempts.append(legacy_paths)

            returncode = None
            verification = None
            canary_prerequisite_error = None
            for attempt_index, attempt_paths in enumerate(restore_path_attempts):
                if job_id in self.cancelled_jobs:
                    break
                if attempt_index > 0:
                    raw_logs.append(
                        "Retrying restore canary using legacy archive path: "
                        f"{', '.join(attempt_paths)}"
                    )
                    # Borg 2.0.0b25 refuses to extract into a directory that
                    # is not empty, and the first attempt may have left files.
                    remove_tree_permission_aware(temp_restore_dir)
                    Path(temp_restore_dir).mkdir(parents=True, exist_ok=True)

                returncode = await run_extract(attempt_paths)
                warning_exit = is_borg_warning_exit_code(returncode)

                if not use_canary:
                    break

                if returncode == 0 or warning_exit:
                    try:
                        verification = verify_restored_canary(
                            repository, temp_restore_dir
                        )
                        restore_paths = attempt_paths
                        break
                    except FileNotFoundError as exc:
                        if attempt_index < len(restore_path_attempts) - 1:
                            raw_logs.append(
                                "Canary manifest not found at this archive path; "
                                "trying the legacy path"
                            )
                            continue
                        canary_prerequisite_error = str(exc)
                        raw_logs.append(canary_prerequisite_error)
                        break
                elif attempt_index < len(restore_path_attempts) - 1:
                    raw_logs.append(
                        f"Canary extract failed with exit code {returncode}; "
                        "trying the legacy path"
                    )
                    continue
                break

            warning_exit = is_borg_warning_exit_code(returncode)
            probe_comparison = None
            probe_listing_error = None
            if (
                restore_mode == "Probe Paths"
                and job_id not in self.cancelled_jobs
                and (returncode == 0 or warning_exit)
            ):
                # Spec 2026-12-15 phase 4: the archive's own listing is the
                # manifest the restored files are compared with.
                job.progress = 80
                job.progress_message = "Comparing restored probe paths with the archive"
                db.commit()

                async def list_items(
                    paths: list[str], *, content_hashes: bool = True
                ) -> list[dict] | None:
                    """The listing's items, or None when Borg failed (then
                    `probe_listing_error` says so)."""
                    nonlocal probe_listing_error
                    list_returncode, listing = await run_borg(
                        BorgRouter(repository).build_archive_items_command(
                            repository_path=repository.path,
                            archive_name=archive_selector,
                            paths=paths,
                            remote_path=effective_repository_remote_path(repository),
                            bypass_lock=repository.bypass_lock,
                            content_hashes=content_hashes,
                        ),
                        log_stdout=False,
                    )
                    if list_returncode != 0 and not is_borg_warning_exit_code(
                        list_returncode
                    ):
                        probe_listing_error = (
                            "Could not list the probe paths in the archive "
                            f"(exit code {list_returncode})"
                        )
                        return None
                    return parse_archive_items(
                        listing.decode("utf-8", errors="replace")
                    )

                # Borg 1 gives the restore root the mode of an archived `.`
                # directory; the listings run in it.
                Path(temp_restore_dir).chmod(0o700)
                # A cancel during either listing is decided below, before
                # these.
                items = await list_items(restore_paths)
                masters: list[dict] | None = []
                if items is not None:
                    # Borg 1 hard links whose original is outside the probe
                    # paths: the original carries the size and digest.
                    sources = [
                        source_pattern(p) for p in link_sources_to_resolve(items)
                    ]
                    for start in range(0, len(sources), PROBE_SOURCES_PER_LISTING):
                        if job_id in self.cancelled_jobs:
                            break
                        found = await list_items(
                            sources[start : start + PROBE_SOURCES_PER_LISTING]
                        )
                        if found is None:
                            masters = None
                            break
                        masters += found
                # One listing cannot tell which pattern-style probe matched
                # what: with other probes beside one, it is listed on its own.
                unmatched_patterns: list[str] | None = None
                patterns = [p for p in restore_paths if is_pattern(p)]
                if items is not None and patterns and len(restore_paths) > 1:
                    unmatched_patterns = []
                    for pattern in patterns:
                        found = await list_items([pattern], content_hashes=False)
                        if found is None:
                            items = None
                            break
                        if not found:
                            unmatched_patterns.append(pattern)
                if (
                    items is not None
                    and masters is not None
                    and job_id not in self.cancelled_jobs
                ):
                    # Reading and hashing every restored byte: off the event
                    # loop, which serves the API meanwhile.
                    try:
                        probe_comparison = await asyncio.to_thread(
                            compare_restored_probe_paths,
                            items,
                            restore_paths,
                            temp_restore_dir,
                            masters,
                            unmatched_patterns,
                        )
                    except OSError:
                        # A cancel meanwhile is the verdict, not the read
                        # error it may have caused.
                        if job_id not in self.cancelled_jobs:
                            raise
                if probe_comparison is not None and job_id in self.cancelled_jobs:
                    probe_comparison = None  # cancelled while hashing: no verdict
                if probe_comparison is not None:
                    raw_logs.extend(probe_comparison.log_lines())
                    job.operation.result = {
                        **(job.operation.result or {}),
                        "probe_verification": probe_comparison.summary(),
                    }

            if job_id in self.cancelled_jobs:
                # Before any verdict from the exit code: a cancelled check
                # verified nothing, whatever its last extract returned. Not
                # a failure: no failure notification goes out for it, and the
                # runner keeps the row cancelled.
                job.status = "cancelled"
                job.progress = 100
                job.completed_at = datetime.utcnow()
                job.error_message = "Restore verification cancelled"
                job.progress_message = job.error_message
                raw_logs.append(job.error_message)
            elif canary_prerequisite_error:
                job.status = "needs_backup"
                job.progress = 100
                job.completed_at = datetime.utcnow()
                job.error_message = canary_prerequisite_error
                job.progress_message = "Restore verification needs a backup first"
                raw_logs.append(job.progress_message)
            elif probe_listing_error or (
                probe_comparison is not None and probe_comparison.problems
            ):
                job.status = "failed"
                job.progress = 100
                job.completed_at = datetime.utcnow()
                job.error_message = (
                    probe_listing_error or probe_comparison.failure_message()
                )
                job.progress_message = "Restore verification failed"
                if probe_listing_error:
                    raw_logs.append(probe_listing_error)
            elif returncode == 0 or warning_exit:
                if use_canary and verification:
                    raw_logs.append(
                        f"Verified canary files: {', '.join(verification['verified_files'])}"
                    )
                job.status = "completed_with_warnings" if warning_exit else "completed"
                job.progress = 100
                job.progress_message = (
                    f"Restore verification completed with warnings (exit code {returncode})"
                    if warning_exit
                    else "Restore verification completed successfully"
                )
                raw_logs.append(job.progress_message)
                if warning_exit:
                    job.error_message = f"Restore verification completed with warnings (exit code {returncode})"
                job.completed_at = datetime.utcnow()
                repository.last_restore_check = datetime.utcnow()
            else:
                job.status = "failed"
                job.progress = 100
                job.completed_at = datetime.utcnow()
                job.error_message = (
                    f"Restore verification failed with exit code {returncode}"
                )
                job.progress_message = "Restore verification failed"
                raw_logs.append(job.error_message)

            if not remove_tree_permission_aware(temp_restore_dir):
                raw_logs.append(
                    "Warning: could not fully remove temporary restore directory "
                    f"{temp_restore_dir}; delete it manually to free space"
                )
            temp_restore_dir = None

            if raw_logs:
                self._save_job_logs(job, job_id, raw_logs)
                logs_saved = True

            db.commit()
            await self._send_completion_notification(
                db=db, repository=repository, job=job
            )
        except Exception as exc:
            logger.error(
                "Restore check execution failed", job_id=job_id, error=str(exc)
            )
            raw_logs.append(f"Restore check execution failed: {exc}")
            try:
                db.rollback()
                if job is None:
                    job = resolve_maintenance_job(db, job_id, "restore_check")
                if job:
                    job.status = "failed"
                    job.error_message = str(exc)
                    job.progress = 100
                    job.progress_message = "Restore verification failed"
                    job.completed_at = datetime.utcnow()
                    if raw_logs and not logs_saved:
                        self._save_job_logs(job, job_id, raw_logs)
                    db.commit()
                    if repository:
                        await self._send_completion_notification(
                            db=db, repository=repository, job=job
                        )
            except Exception:
                db.rollback()
        finally:
            self.running_processes.pop(job_id, None)
            self.cancelled_jobs.discard(job_id)
            self._active_jobs.discard(job_id)
            cleanup_temp_key_file(temp_key_file)
            if temp_restore_dir:
                remove_tree_permission_aware(temp_restore_dir)
            db.close()

    async def _execute_agent_restore_check(
        self,
        db,
        job,
        job_id: int,
        repository: Repository,
        *,
        kept_agent_job_id: int | None = None,
    ):
        """Run a restore check by delegating to the repository's managed agent.

        Lists archives on the node, extracts the latest one into a throwaway
        directory the agent owns, and verifies the canary manifest or compares
        the probe paths with the archive on the node. The agent's verdict is
        mapped onto the restore check operation's status.
        """
        from app.services.agent_job_dispatcher import dispatch_agent_job_best_effort
        from app.services.repository_executor import (
            queue_agent_repository_operation_job,
        )

        raw_logs: list[str] = []
        full_archive = bool(job.full_archive)
        probe_paths = _parse_probe_paths(
            job.probe_paths or repository.restore_check_paths
        )
        use_canary = not full_archive and not probe_paths
        mode = (
            "Full Archive"
            if full_archive
            else "Canary"
            if use_canary
            else "Probe Paths"
        )
        raw_logs.append(
            f"Restore check started for repository: {repository.name} ({repository.id})"
        )

        if kept_agent_job_id is not None:
            # The row is as the first process left it: started, with the
            # archive it chose. What the job extracts and verifies is what
            # it was queued with, whatever the repository's defaults are by
            # now.
            queued_mode, restore_paths = self._queued_agent_check(db, kept_agent_job_id)
            mode = _MODE_LABELS[queued_mode]
            raw_logs.append(f"Mode: {mode}")
            raw_logs.append(f"Archive: {job.archive_name}")
            raw_logs.append(
                "Restore paths: "
                + (", ".join(restore_paths) if restore_paths else "full archive")
            )
            raw_logs.append("Taken up again after a server restart")
            await self._finish_agent_restore_check(
                db, job, job_id, repository, kept_agent_job_id, raw_logs
            )
            return

        raw_logs.append(f"Mode: {mode}")
        job.status = "running"
        job.started_at = datetime.utcnow()
        job.progress = 5
        job.progress_message = "Selecting latest archive for restore verification"
        db.commit()

        # 1. List archives on the node and pick the latest.
        try:
            archives = await self._agent_list_archives_in_turn(db, repository, job_id)
        except HTTPException as exc:
            self._finish_agent_restore_check_failure(
                db,
                job,
                job_id,
                raw_logs,
                message=f"Could not list archives on the agent: {detail_text(exc.detail)}",
            )
            await self._send_completion_notification(
                db=db, repository=repository, job=job
            )
            return

        if archives is None:
            self._finish_agent_restore_check_cancelled(db, job, job_id, raw_logs)
            return

        archive = _select_latest_archive(archives, job.archive_name, job.archive_id)
        archive_name = _get_archive_name(archive)
        archive_selector = _get_archive_selector(archive, repository)
        if not archive_name:
            if job.archive_id:
                job.status = "failed"
                job.error_message = _recorded_archive_missing(job.archive_id)
                job.progress_message = "Recorded archive not found"
            else:
                job.status = "needs_backup" if use_canary else "failed"
                job.error_message = (
                    "Canary mode needs a backup that contains the Borg UI canary file. "
                    "Run a backup, then run this restore check again."
                    if use_canary
                    else "No archives available for restore verification. "
                    "Run a backup, then run this restore check again."
                )
                job.progress_message = "Restore verification needs a backup first"
            job.progress = 100
            job.completed_at = datetime.utcnow()
            raw_logs.append(job.error_message)
            self._save_job_logs(job, job_id, raw_logs)
            db.commit()
            await self._send_completion_notification(
                db=db, repository=repository, job=job
            )
            return

        job.archive_name = archive_name
        job.progress = 15
        job.progress_message = (
            f"Restoring {mode.lower()} from {archive_name} on the agent"
        )
        db.commit()

        # 2. Build the restore operation (paths + what the agent verifies).
        if full_archive:
            restore_paths: list[str] = []
            extract_paths = restore_paths
            verify = None
        elif use_canary:
            restore_paths = [
                *get_restore_canary_archive_paths(repository),
                *get_legacy_restore_canary_archive_paths(repository),
            ]
            # Both locations in one pass, and as one pattern: Borg ends with
            # a warning for each path the archive does not hold.
            extract_paths = [get_restore_canary_archive_pattern(repository)]
            verify = {
                "kind": "canary",
                "manifest_candidates": [
                    f"{base}/{CANARY_MANIFEST}" for base in restore_paths
                ],
            }
        else:
            restore_paths = probe_paths
            extract_paths = restore_paths
            if _agent_compares_probe_paths(db, repository):
                verify = {"kind": "probe_hashes", "paths": restore_paths}
            else:
                verify = None

        raw_logs.append(f"Archive: {archive_name}")
        raw_logs.append(
            "Restore paths: "
            + (", ".join(restore_paths) if restore_paths else "full archive")
        )

        operation: dict = {
            "archive": archive_selector,
            "paths": extract_paths,
            "target": {"type": "temp"},
        }
        if verify:
            operation["verify"] = verify

        # 3. Queue + dispatch the restore, then wait for the verdict.
        try:
            agent_job = queue_agent_repository_operation_job(
                db,
                repository,
                job_kind="repository.restore",
                operation=operation,
                maintenance_job_kind="restore_check",
                maintenance_job_id=job_id,
            )
        except HTTPException as exc:
            self._finish_agent_restore_check_failure(
                db,
                job,
                job_id,
                raw_logs,
                message=f"Could not start restore on the agent: {detail_text(exc.detail)}",
            )
            await self._send_completion_notification(
                db=db, repository=repository, job=job
            )
            return

        # The repository may have moved to another agent while the archives
        # were listed: the evidence names the agent the restore is queued on.
        if agent_job.agent_machine_id != (job.operation.params or {}).get("agent_id"):
            _record_agent(db, job.operation, agent_job.agent_machine_id)
            db.commit()
        await dispatch_agent_job_best_effort(
            db, agent_job, repository_id=repository.id, archive=archive_selector
        )
        await self._finish_agent_restore_check(
            db, job, job_id, repository, agent_job.id, raw_logs
        )

    async def _finish_agent_restore_check(
        self,
        db,
        job,
        job_id: int,
        repository: Repository,
        agent_job_id: int,
        raw_logs: list[str],
    ) -> None:
        """Wait for the agent job's verdict and map it onto the restore
        check: for the job this run queued, and for one the agent kept
        running through a server restart (ended since or not)."""
        try:
            result = await self._await_agent_operation(db, agent_job_id, job=job)
        except HTTPException as exc:
            self._append_agent_logs(db, raw_logs, agent_job_id)
            if self._agent_job_was_cancelled(db, agent_job_id):
                # As on the server path: a cancelled check verified nothing
                # and is not a failure, so no notification goes out for it.
                self._finish_agent_restore_check_cancelled(db, job, job_id, raw_logs)
                return
            self._finish_agent_restore_check_failure(
                db,
                job,
                job_id,
                raw_logs,
                message=f"Restore verification failed on the agent: {detail_text(exc.detail)}",
            )
            await self._send_completion_notification(
                db=db,
                repository=repository,
                job=job,
                queued=self._queued_agent_check(db, agent_job_id),
            )
            return

        self._append_agent_logs(db, raw_logs, agent_job_id)
        queued = self._queued_agent_check(db, agent_job_id)
        self._apply_agent_restore_check_result(
            db,
            job,
            job_id,
            repository,
            result,
            raw_logs,
            finished_at=self._agent_job_finished_at(db, agent_job_id),
            probe_paths=queued[0] == "probe_paths",
        )
        await self._send_completion_notification(
            db=db, repository=repository, job=job, queued=queued
        )

    @staticmethod
    def _queued_agent_check(db, agent_job_id: int) -> tuple[str, list[str]]:
        """The mode and the restore paths the agent job was queued with:
        what it extracts and verifies, whatever the repository's defaults
        are by the time its verdict is read."""
        from app.database.models import AgentJob

        agent_job = db.get(AgentJob, agent_job_id)
        payload = agent_job.payload if agent_job is not None else None
        queued = (payload if isinstance(payload, dict) else {}).get("operation")
        queued = queued if isinstance(queued, dict) else {}
        restore_paths = list(queued.get("paths") or [])
        verify = queued.get("verify")
        if isinstance(verify, dict) and verify.get("kind") == "canary":
            # The locations it looks in, not the pattern that covers them.
            return "canary", [
                candidate.removesuffix(f"/{CANARY_MANIFEST}")
                for candidate in verify.get("manifest_candidates") or []
            ]
        if restore_paths:
            return "probe_paths", restore_paths
        return "full_archive", restore_paths

    @staticmethod
    def _agent_job_finished_at(db, agent_job_id: int) -> datetime | None:
        """When the agent job ended: the check's finish time, also when its
        verdict is read later (a job that ended while no task waited)."""
        from app.database.models import AgentJob

        agent_job = db.get(AgentJob, agent_job_id)
        return agent_job.completed_at if agent_job is not None else None

    async def _agent_list_archives_in_turn(
        self,
        db,
        repository: Repository,
        job_id: int,
        *,
        poll_interval_seconds: float = 5.0,
    ) -> list | None:
        """List the archives, waiting out a listing that is already running.

        A backup's index follow-up lists the repository at the moment a plan
        starts its restore check. Every other refusal propagates unchanged,
        and so does the last one after `TRANSIENT_READ_WAIT_SECONDS`. None
        when the check was cancelled meanwhile.
        """
        from app.services.operations.runner import operation_runner

        def cancelled() -> bool:
            return (
                job_id in self.cancelled_jobs
                or job_id in operation_runner.cancel_requested
            )

        # Every try takes the repository's write lock, hence the long pause.
        deadline = None
        while not cancelled():
            try:
                archives = await self._agent_list_archives(db, repository)
                return None if cancelled() else archives
            except HTTPException as exc:
                if cancelled():
                    return None
                if not refused_by_running_listing(exc):
                    raise
                # The refusal rolled back: reading the repository for the log lines
                # would hold a connection during the pause.
                if deadline is None:
                    deadline = time.monotonic() + TRANSIENT_READ_WAIT_SECONDS
                    logger.info(
                        "Restore check waits for the running archive listing",
                        job_id=job_id,
                        timeout_seconds=TRANSIENT_READ_WAIT_SECONDS,
                    )
                elif time.monotonic() >= deadline:
                    logger.warning(
                        "Restore check gave up waiting for the running archive listing",
                        job_id=job_id,
                        timeout_seconds=TRANSIENT_READ_WAIT_SECONDS,
                    )
                    raise
            await asyncio.sleep(poll_interval_seconds)
        return None

    async def _agent_list_archives(self, db, repository: Repository) -> list:
        from app.api.repositories import get_operation_timeouts
        from app.services.agent_job_dispatcher import dispatch_agent_job_best_effort
        from app.services.repository_executor import (
            queue_agent_repository_operation_job,
            wait_for_agent_repository_operation_job,
        )

        list_job = queue_agent_repository_operation_job(
            db, repository, job_kind="repository.list_archives"
        )
        await dispatch_agent_job_best_effort(db, list_job, repository_id=repository.id)
        # The configured list timeout, as for every other archive listing.
        result = await wait_for_agent_repository_operation_job(
            db,
            list_job.id,
            timeout_seconds=get_operation_timeouts(db)["list_timeout"],
        )
        data = result.get("data") if isinstance(result, dict) else None
        archives = (data or {}).get("archives") if isinstance(data, dict) else None
        return archives or []

    async def _await_agent_operation(
        self, db, agent_job_id: int, *, job=None, poll_interval_seconds: float = 1.0
    ) -> dict:
        from app.database.models import AgentJob
        from app.services.repository_executor import (
            SUCCESSFUL_AGENT_STATUSES,
            TERMINAL_AGENT_STATUSES,
            agent_operation_failed_detail,
        )

        started_at = time.monotonic()
        stale_since = started_at
        progress_since = started_at
        last_progress = None
        last_seen = None

        while True:
            db.expire_all()
            agent_job = db.query(AgentJob).filter(AgentJob.id == agent_job_id).first()
            if agent_job is None:
                raise HTTPException(
                    status_code=502,
                    detail={"key": "backend.errors.agents.jobNotFound"},
                )
            if agent_job.status in SUCCESSFUL_AGENT_STATUSES:
                return agent_job.result or {}
            if agent_job.status in TERMINAL_AGENT_STATUSES:
                raise HTTPException(
                    status_code=502,
                    detail=agent_operation_failed_detail(
                        agent_job.error_message or agent_job.status
                    ),
                )
            if job is not None and agent_job.progress_percent is not None:
                job.progress = max(15, min(99, int(agent_job.progress_percent)))
                db.commit()

            # Bound the wait so an unclaimed or dead-agent job can't hang forever.
            now = time.monotonic()
            progress = (
                agent_job.status,
                agent_job.progress_percent,
                agent_job.current_file,
            )
            if progress != last_progress:
                last_progress = progress
                progress_since = now
                stale_since = now
            if agent_job.updated_at != last_seen:
                # Any report, the agent's keepalive (0.1.7) included, shows
                # the agent alive: a silent extract is not a stalled one.
                last_seen = agent_job.updated_at
                stale_since = now
            never_claimed = (
                agent_job.status == "queued"
                and now - started_at > _AGENT_OP_CLAIM_TIMEOUT_SECONDS
            )
            went_silent = (
                now - stale_since > _AGENT_OP_STALL_TIMEOUT_SECONDS
                or now - progress_since > _AGENT_OP_NO_PROGRESS_MAX_SECONDS
            )
            if never_claimed or went_silent:
                from app.services.agent_job_dispatcher import (
                    dispatch_agent_cancel_if_connected,
                )

                # Conditional on the status just read: the agent's reports
                # land concurrently, and a verdict that got there first is the
                # check's result, not a timeout.
                now_utc = datetime.utcnow()
                if agent_job.status in ("claimed", "running", "cancel_requested"):
                    from app.services.operations.executors.maintenance import (
                        AGENT_WAIT_ABANDONED_MESSAGE,
                        agent_machine_stops_on_cancel,
                    )

                    # An agent runs it: ask it to stop, so Borg does not run
                    # on holding the repository after the check was failed.
                    # Only an agent that stops Borg on a cancel is asked: an
                    # older one reports `canceled` at once and lets a silent
                    # Borg run on, so its job stays live (admission keeps
                    # counting it) until it reports or the reaper closes it.
                    if agent_machine_stops_on_cancel(db, agent_job.agent_machine_id):
                        if agent_job.status != "cancel_requested":
                            # The message tells the runner that the agent's
                            # `canceled` answers this stop, not a user's
                            # cancel. A cancel already asked for keeps its
                            # own provenance and is only sent again.
                            changed = (
                                db.query(AgentJob)
                                .filter(
                                    AgentJob.id == agent_job.id,
                                    AgentJob.status.in_(("claimed", "running")),
                                )
                                .update(
                                    {
                                        AgentJob.status: "cancel_requested",
                                        AgentJob.error_message: (
                                            AGENT_WAIT_ABANDONED_MESSAGE
                                        ),
                                        AgentJob.updated_at: now_utc,
                                    },
                                    synchronize_session=False,
                                )
                            )
                            db.commit()
                            if not changed:
                                continue
                            db.refresh(agent_job)
                        await dispatch_agent_cancel_if_connected(agent_job)
                elif agent_job.status == "queued":
                    # Never claimed: close it so it cannot be claimed later.
                    changed = (
                        db.query(AgentJob)
                        .filter(
                            AgentJob.id == agent_job.id, AgentJob.status == "queued"
                        )
                        .update(
                            {
                                AgentJob.status: "failed",
                                AgentJob.error_message: (
                                    "restore check timed out waiting for the agent"
                                ),
                                AgentJob.completed_at: now_utc,
                                AgentJob.updated_at: now_utc,
                            },
                            synchronize_session=False,
                        )
                    )
                    db.commit()
                    if not changed:
                        continue
                raise HTTPException(
                    status_code=504,
                    detail={"key": "backend.errors.agents.repositoryOperationTimeout"},
                )
            await asyncio.sleep(poll_interval_seconds)

    def _append_agent_logs(self, db, raw_logs: list[str], agent_job_id: int) -> None:
        from app.database.models import AgentJobLog

        logs = (
            db.query(AgentJobLog)
            .filter(AgentJobLog.agent_job_id == agent_job_id)
            .order_by(AgentJobLog.sequence.asc(), AgentJobLog.id.asc())
            .all()
        )
        raw_logs.extend(log.message for log in logs)

    def _agent_job_was_cancelled(self, db, agent_job_id: int) -> bool:
        """Whether the agent job ended on a cancel: taken off the queue, or
        stopped by the agent on request. The stop this service asks for when
        its own wait ends is not one; that check has failed."""
        from app.database.models import AgentJob
        from app.services.operations.executors.maintenance import (
            AGENT_WAIT_ABANDONED_MESSAGE,
        )

        db.expire_all()
        agent_job = db.query(AgentJob).filter(AgentJob.id == agent_job_id).first()
        return (
            agent_job is not None
            and agent_job.status == "canceled"
            and agent_job.error_message != AGENT_WAIT_ABANDONED_MESSAGE
        )

    def _finish_agent_restore_check_cancelled(
        self, db, job, job_id: int, raw_logs: list[str]
    ) -> None:
        job.status = "cancelled"
        job.error_message = "Restore verification cancelled"
        job.progress = 100
        job.progress_message = job.error_message
        job.completed_at = datetime.utcnow()
        raw_logs.append(job.error_message)
        self._save_job_logs(job, job_id, raw_logs)
        db.commit()

    def _finish_agent_restore_check_failure(
        self,
        db,
        job,
        job_id: int,
        raw_logs: list[str],
        *,
        message: str,
    ) -> None:
        job.status = "failed"
        job.error_message = message
        job.progress = 100
        job.progress_message = "Restore verification failed"
        job.completed_at = datetime.utcnow()
        raw_logs.append(message)
        self._save_job_logs(job, job_id, raw_logs)
        db.commit()

    def _agent_without_canary_message(self, db, repository: Repository) -> str | None:
        """What to tell the user when the canary is missing and the
        repository's agent does not add it to backups, or may not: another
        backup would not change that."""
        from app.core.borg_major import is_borg2
        from app.database.models import AgentMachine
        from app.services.repository_executor import (
            agent_borg1_archives_staged_canary,
            agent_stages_restore_canary,
        )

        agent = (
            db.get(AgentMachine, repository.agent_machine_id)
            if repository.agent_machine_id is not None
            else None
        )
        if agent is None:
            return None
        if agent_stages_restore_canary(agent, repository):
            if is_borg2(repository) or agent_borg1_archives_staged_canary(agent):
                return None
            # The agent finds out at each backup whether its Borg 1 can
            # archive the canary, and says so only in that backup's log.
            return (
                "The Borg UI canary file was not found in the latest archive. "
                "Run a backup while canary mode is enabled, then run this "
                "restore check again. If the canary is still missing, the "
                "agent left it out and the backup's log says why: on a Borg 1 "
                "repository it needs Borg 1.4 or newer on the agent's host."
            )
        return (
            "The Borg UI canary file was not found in the latest archive, and "
            "this repository's agent does not add it to backups. That takes a "
            "current agent and, for a Borg 1 repository, Borg 1.4 or newer on "
            "the agent's host. Update the agent, run a backup, then run this "
            "restore check again."
        )

    def _apply_agent_restore_check_result(
        self,
        db,
        job,
        job_id: int,
        repository: Repository,
        result: dict,
        raw_logs: list[str],
        *,
        finished_at: datetime | None = None,
        probe_paths: bool = False,
    ) -> None:
        finished_at = finished_at or datetime.utcnow()
        job.completed_at = finished_at
        job.progress = 100
        warning = bool(result.get("warning")) if isinstance(result, dict) else False
        verification = result.get("verification") if isinstance(result, dict) else None
        probe_summary = _agent_probe_summary(verification) if probe_paths else None
        if probe_summary is not None:
            job.operation.result = {
                **(job.operation.result or {}),
                "probe_verification": probe_summary,
            }

        if isinstance(verification, dict):
            vstatus = verification.get("status")
            if vstatus == "verified":
                verified_files = verification.get("verified_files") or []
                if verified_files:
                    raw_logs.append(
                        f"Verified canary files: {', '.join(verified_files)}"
                    )
                if probe_summary is not None:
                    raw_logs.append(
                        f"Verified {probe_summary['files']} file(s), "
                        f"{probe_summary['bytes']} bytes against the archive's SHA-256"
                    )
                elif probe_paths:
                    raw_logs.append(AGENT_PROBE_NOT_COMPARED)
                job.status = "completed_with_warnings" if warning else "completed"
                job.progress_message = (
                    "Restore verification completed with warnings"
                    if warning
                    else "Restore verification completed successfully"
                )
                repository.last_restore_check = finished_at
            elif vstatus == "needs_backup":
                job.status = "needs_backup"
                job.error_message = (
                    self._agent_without_canary_message(db, repository)
                    or verification.get("message")
                    or "Restore verification needs a backup first"
                )
                job.progress_message = "Restore verification needs a backup first"
                raw_logs.append(job.error_message)
            else:
                job.status = "failed"
                job.error_message = (
                    verification.get("message") or "Restore verification failed"
                )
                job.progress_message = "Restore verification failed"
                raw_logs.append(job.error_message)
                if probe_paths:
                    problems = verification.get("problems")
                    raw_logs.extend(
                        line
                        for line in (problems if isinstance(problems, list) else [])
                        if isinstance(line, str)
                    )
        else:
            # Full-archive mode, and probe paths on an agent that does not
            # compare them: success is the extract itself.
            if probe_paths:
                raw_logs.append(AGENT_PROBE_NOT_COMPARED)
            job.status = "completed_with_warnings" if warning else "completed"
            job.progress_message = (
                "Restore verification completed with warnings"
                if warning
                else "Restore verification completed successfully"
            )
            repository.last_restore_check = finished_at

        if warning and not job.error_message:
            job.error_message = "Restore verification completed with warnings"

        self._save_job_logs(job, job_id, raw_logs)
        db.commit()


restore_check_service = RestoreCheckService()
