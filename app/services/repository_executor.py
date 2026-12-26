from __future__ import annotations

import asyncio
import json
import re
import shlex
import time
from datetime import datetime
from typing import Any, Callable, Mapping, Optional

import structlog
from fastapi import HTTPException, status
from sqlalchemy import update
from sqlalchemy.orm import Session
from sqlalchemy.pool import SingletonThreadPool, StaticPool

from app.core.borg_major import borg_major, is_borg2
from app.core.agent_versions import agent_borg2_version, agent_borg_version_for_major
from app.core.borg2 import borg2_below_minimum, borg2_minimum_version
from app.core.borg_router import BorgRouter
from app.core.borg_errors import (
    LOCK_CONTENTION_DETAIL_KEY,
    is_lock_contention_exit_code,
    is_repository_exists_failure,
    repository_failure_status,
)
from app.database.models import AgentJob, AgentJobLog, AgentMachine, Repository
from app.services.agent_job_dispatcher import dispatch_agent_cancel_if_connected
from app.services.job_admission import (
    ACTIVE_AGENT_STATUSES,
    BACKUP_AGENT_JOB_TYPE,
    OPERATION_BACKUP,
    ensure_repository_admission,
    ignore_active_job,
    operation_for_agent_job_kind,
)
from app.services.operations.backup_facade import (
    admission_ignore_for,
    backup_job_link_columns,
    record_agent_outcome_applied,
    resolve_backup_job,
)
from app.services.restore_check_canary import agent_restore_canary_payload
from app.utils.borg_arguments import (
    validate_operand,
    validate_repository_location,
    validate_source,
)
from app.utils.borg_flags import parse_borg_flags
from app.utils.redaction import redact_secrets

logger = structlog.get_logger()

EXECUTOR_SERVER = "server"
EXECUTOR_AGENT = "agent"
# `completed_with_warnings`: the agent ran the command through and the
# server classified its Borg warning exit code (`_complete_agent_job`).
TERMINAL_AGENT_STATUSES = {"completed", "completed_with_warnings", "failed", "canceled"}
SUCCESSFUL_AGENT_STATUSES = {"completed", "completed_with_warnings"}
REPOSITORY_OPERATION_CAPABILITIES = {
    "repository.init",
    "repository.info",
    "repository.rinfo",
    "repository.archive_info",
    "repository.list_archives",
    "repository.delete_archive",
    "repository.delete_archives",
    "repository.break_lock",
    "repository.list_archive_contents",
    "repository.extract_archive_file",
    "repository.export_archive_tar",
    "repository.restore",
    "repository.restore_dry_run",
    "repository.key_export",
    "repository.check",
    "repository.prune",
    "repository.compact",
    "repository.rclone_sync",
    "repository.disk_usage",
    "repository.storage_usage",
    "repository.diff",
}
# Repository jobs that run no Borg on the endpoint (an rclone copy, a `du`),
# so the endpoint's Borg 2 is no condition for them.
BORGLESS_REPOSITORY_JOB_KINDS = frozenset(
    {"repository.rclone_sync", "repository.disk_usage"}
)
# Kinds whose output the server parses. The agent reports the raw JSON as
# `stdout` and its own parse of it as `data` (its MACHINE_PARSED_JOB_KINDS;
# the two packages share no imports, so the set is stated twice). The reader
# takes the result once, from the wait below, and nothing reads the stored
# copy back, so the row keeps only what still describes the run.
MACHINE_PARSED_JOB_KINDS = frozenset(
    {
        "repository.info",
        "repository.rinfo",
        "repository.archive_info",
        "repository.list_archives",
    }
)
CONSUMED_RESULT_KEYS = ("return_code", "command", "stderr")


def normalize_executor_type(
    value: Optional[str], *, execution_target: Optional[str] = None
) -> str:
    executor_type = (value or "").strip().lower()
    if not executor_type:
        legacy_target = (execution_target or "local").strip().lower()
        executor_type = EXECUTOR_AGENT if legacy_target == "agent" else EXECUTOR_SERVER
    if executor_type not in {EXECUTOR_SERVER, EXECUTOR_AGENT}:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"key": "backend.errors.repo.invalidExecutorType"},
        )
    return executor_type


def repository_executor_type(repository: Repository) -> str:
    return normalize_executor_type(
        getattr(repository, "executor_type", None),
        execution_target=getattr(repository, "execution_target", None),
    )


def is_agent_executor(repository: Repository) -> bool:
    return repository_executor_type(repository) == EXECUTOR_AGENT


# The agent job that produces an archive's change listing for the history
# index (agents from 0.1.6).
AGENT_DIFF_JOB_KIND = "repository.diff"
# The restore preview's extract dry run, the repository key's export and the
# delete of a wipe's archives in one job (#1425). Agents from before them
# get the refusals and the per-archive wipe of #1393.
AGENT_RESTORE_DRY_RUN_JOB_KIND = "repository.restore_dry_run"
AGENT_KEY_EXPORT_JOB_KIND = "repository.key_export"
AGENT_DELETE_ARCHIVES_JOB_KIND = "repository.delete_archives"


def agent_advertises_job(agent: Any, job_kind: str) -> bool:
    """`agent_supports_job` on an agent row already loaded (a page's
    machines, or the columns the query below selects)."""
    if agent is None or agent.deleted_at is not None:
        return False
    if agent.status in ("disabled", "revoked", "deleted"):
        return False
    return isinstance(agent.capabilities, list) and job_kind in agent.capabilities


def agent_supports_job(
    db: Session,
    repository: Repository,
    job_kind: str,
    *,
    agents: Optional[Mapping[int, AgentMachine]] = None,
) -> bool:
    """True when the repository's agent advertises `job_kind`.

    `agents` is a page's machines by id, loaded once (the repositories hub
    asks per repository on every poll): rows with `capabilities`,
    `deleted_at` and `status`; single-repository callers leave it out and
    query.

    Agents report their capabilities on hello and heartbeat, so an agent
    from before a job kind existed answers False until it is updated; so
    does a repository with no agent assigned, and one whose agent is
    disabled, revoked or deleted, which the admission refuses every job
    (`validate_agent_repository_operation`): the job it once advertised is
    not on offer. Whether the agent is online is a question for the moment
    the job is queued, not for this one.
    """
    if not repository.agent_machine_id:
        return False
    if agents is not None:
        return agent_advertises_job(agents.get(repository.agent_machine_id), job_kind)
    row = (
        db.query(
            AgentMachine.capabilities, AgentMachine.deleted_at, AgentMachine.status
        )
        .filter(AgentMachine.id == repository.agent_machine_id)
        .one_or_none()
    )
    return agent_advertises_job(row, job_kind)


def agent_timezone_for_repository(db: Session, repository: Repository) -> Optional[str]:
    """The IANA zone the repository's agent reported, if any.

    Borg renders archive times in the local zone of the process that produced
    the listing; for an agent-executed repository that is the agent, so its
    reported (current) zone is the one to interpret those times with. None for
    non-agent repositories and for agents that never reported a zone.
    """
    if not is_agent_executor(repository) or not repository.agent_machine_id:
        return None
    agent = (
        db.query(AgentMachine)
        .filter(AgentMachine.id == repository.agent_machine_id)
        .first()
    )
    return agent.timezone if agent else None


def legacy_execution_target(
    *, executor_type: str, repository_location: Optional[str] = None
) -> str:
    if executor_type == EXECUTOR_AGENT:
        return "agent"
    location = (repository_location or "local").strip().lower()
    return "ssh" if location == "ssh" else "local"


def decode_json_list(value: Any) -> list:
    if not value:
        return []
    if isinstance(value, list):
        return value
    try:
        decoded = json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return []
    return decoded if isinstance(decoded, list) else []


def _agent_source_paths(
    *,
    source_directories: Optional[list[str]],
    source_locations: Optional[list[dict[str, Any]]],
    repository: Repository,
) -> list[str]:
    if source_locations:
        paths: list[str] = []
        for location in source_locations:
            if not isinstance(location, dict):
                continue
            source_type = location.get("source_type", "local")
            if source_type == "agent":
                if int(location.get("agent_machine_id") or 0) != int(
                    repository.agent_machine_id or 0
                ):
                    raise ValueError("Agent execution requires same-agent source paths")
            elif source_type != "local":
                raise ValueError("Agent execution requires local source paths")
            paths.extend(
                path
                for path in location.get("paths") or []
                if isinstance(path, str) and path.strip()
            )
        return paths
    if source_directories is not None:
        return source_directories
    return decode_json_list(repository.source_directories)


# Advertised by an agent that stages the managed restore canary a backup
# job carries and archives it with the sources. An older one ignores the
# key, so it is sent only to an agent that reads it.
RESTORE_CANARY_CAPABILITY = "backup.restore_canary"

# Advertised by an agent that compares restored probe paths with the archive
# (#1753). An older one answers "verified" without looking, so it is not asked.
RESTORE_PROBE_HASHES_CAPABILITY = "repository.restore.probe_hashes"

# Advertised by an agent whose prune applies an operation's `match_archives`
# (issue #1549). An older one ignores the key and prunes every archive, so a
# scoped prune is refused for it rather than sent.
PRUNE_MATCH_CAPABILITY = "repository.prune.match_archives"


def agent_stages_restore_canary(
    agent: Optional[AgentMachine], repository: Repository
) -> bool:
    """Whether the agent adds the managed restore canary to this
    repository's backups: it stages the canary, and its Borg archives the
    staged files under the canary's own path, which every Borg 2 does and
    Borg 1 from 1.4 on. A Borg 1 version the agent does not report readably
    is left to the agent, which asks the Borg it runs."""
    if agent is None or RESTORE_CANARY_CAPABILITY not in (agent.capabilities or []):
        return False
    return (
        is_borg2(repository) or agent_borg1_archives_staged_canary(agent) is not False
    )


def agent_borg1_archives_staged_canary(agent: AgentMachine) -> Optional[bool]:
    """Whether the agent's Borg 1 is 1.4 or newer; None when the agent does
    not report a version that can be read."""
    reported = re.match(
        r"(\d+)\.(\d+)", agent_borg_version_for_major(agent.borg_versions, 1) or ""
    )
    if reported is None:
        return None
    return (int(reported[1]), int(reported[2])) >= (1, 4)


def build_agent_backup_payload(
    repository: Repository,
    archive_name: str,
    *,
    source_directories: Optional[list[str]] = None,
    source_locations: Optional[list[dict[str, Any]]] = None,
    exclude_patterns: Optional[list[str]] = None,
    compression: Optional[str] = None,
    custom_flags: Optional[str] = None,
    upload_ratelimit_kib: Optional[int] = None,
    include_restore_canary: bool = False,
) -> dict[str, Any]:
    source_paths = _agent_source_paths(
        source_directories=source_directories,
        source_locations=source_locations,
        repository=repository,
    )
    validate_operand(archive_name, "archive name")
    for source in source_paths:
        validate_source(source)
    repository_payload = {
        "id": repository.id,
        "path": validate_repository_location(repository.path),
        "borg_version": borg_major(repository),
    }
    if repository.remote_path:
        repository_payload["remote_path"] = repository.remote_path

    backup_payload: dict[str, Any] = {
        "archive_name": archive_name,
        "source_paths": source_paths,
        "compression": compression or repository.compression or "lz4",
        "exclude_patterns": exclude_patterns
        if exclude_patterns is not None
        else decode_json_list(repository.exclude_patterns),
        "custom_flags": shlex.join(
            parse_borg_flags(
                custom_flags if custom_flags is not None else repository.custom_flags,
                "create",
                borg_major(repository),
                local_paths=False,
            )
        ),
    }
    effective_upload_ratelimit_kib = BorgRouter(repository).upload_ratelimit(
        upload_ratelimit_kib
        if upload_ratelimit_kib is not None
        else getattr(repository, "upload_ratelimit_kib", None)
    )
    if effective_upload_ratelimit_kib:
        backup_payload["upload_ratelimit_kib"] = effective_upload_ratelimit_kib
    restore_canary = (
        agent_restore_canary_payload(repository) if include_restore_canary else None
    )
    if restore_canary:
        backup_payload["restore_canary"] = restore_canary

    secrets = {}
    if repository.passphrase:
        secrets["BORG_PASSPHRASE"] = {"value": repository.passphrase}

    return {
        "schema_version": 1,
        "job_kind": "backup.create",
        "repository": repository_payload,
        "backup": backup_payload,
        "secrets": secrets,
    }


def build_agent_repository_operation_payload(
    repository: Repository,
    job_kind: str,
    *,
    operation: Optional[dict[str, Any]] = None,
    maintenance_job_kind: Optional[str] = None,
    maintenance_job_id: Optional[int] = None,
) -> dict[str, Any]:
    if job_kind not in REPOSITORY_OPERATION_CAPABILITIES:
        raise ValueError(f"Unsupported repository operation: {job_kind}")

    repository_payload = {
        "id": repository.id,
        "path": validate_repository_location(repository.path),
        "borg_version": borg_major(repository),
    }
    if repository.remote_path:
        repository_payload["remote_path"] = repository.remote_path

    operation_payload = dict(operation or {})
    if maintenance_job_kind and maintenance_job_id:
        # Since phase 5 every maintenance job is an `operations` row. The
        # legacy `*_jobs` ids are an independent sequence, so the table is
        # named: a payload without it was written before the upgrade and
        # names a legacy row.
        operation_payload["maintenance_job"] = {
            "kind": maintenance_job_kind,
            "id": maintenance_job_id,
            "table": "operations",
        }

    secrets = {}
    if repository.passphrase:
        secrets["BORG_PASSPHRASE"] = {"value": repository.passphrase}

    return {
        "schema_version": 1,
        "job_kind": job_kind,
        "repository": repository_payload,
        "operation": operation_payload,
        "secrets": secrets,
    }


def agent_borg2_reinstall_flags(agent: AgentMachine) -> str:
    """The installer flags that put this server's Borg 2 on the endpoint,
    keeping a Borg 1 it reports."""
    borg_version = (
        "both"
        if agent_borg_version_for_major(agent.borg_versions, 1) is not None
        else "2"
    )
    return f"--reinstall --borg-version {borg_version} --borg-source server"


def require_agent_borg2(agent: AgentMachine, binary: Optional[str] = None) -> None:
    """Refuse Borg 2 work on an endpoint whose Borg 2 cannot do it (#1306).

    The endpoint must run at least the Borg 2 this server ships: Borg 2
    betas change the repository format and the command line at short
    intervals, so an older one fails on the endpoint with an exit code that
    does not name the problem, or misreads a repository. No `borg2` at all
    is "No such file or directory" there. The agent reports its binaries
    when it registers and at every session start, so the answer is known
    here, before anything is queued; a Borg 2 replaced by hand counts from
    the agent's next start. `binary` is the one a job names instead of
    `borg2` (the raw backup route); the agent reports only `borg` and
    `borg2`, so a named binary it did not report is not checked: an unknown
    version is not evidence of an old one.
    """
    if binary == "borg2":
        binary = None  # the default, named
    version = agent_borg2_version(agent.borg_versions, binary)
    if version is None and binary:
        return
    if version is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"key": "backend.errors.repo.agentBorg2Unavailable"},
        )
    if borg2_below_minimum(version):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "key": "backend.errors.repo.agentBorg2TooOld",
                "params": {
                    "version": version,
                    "minimum": borg2_minimum_version(),
                    "flags": agent_borg2_reinstall_flags(agent),
                },
            },
        )


def validate_agent_backup_repository(
    db: Session, repository: Repository, *, source_paths: Optional[list[str]] = None
) -> AgentMachine:
    if repository.mode == "observe":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"key": "backend.errors.repo.cannotBackupObserveRepository"},
        )
    if not repository.agent_machine_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"key": "backend.errors.agents.agentRequired"},
        )

    agent = (
        db.query(AgentMachine)
        .filter(AgentMachine.id == repository.agent_machine_id)
        .first()
    )
    if not agent:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"key": "backend.errors.agents.agentNotFound"},
        )
    if agent.deleted_at is not None or agent.status in (
        "disabled",
        "revoked",
        "deleted",
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"key": "backend.errors.agents.agentNotQueueable"},
        )
    if is_borg2(repository):
        require_agent_borg2(agent)
    using_repository_sources = source_paths is None
    if using_repository_sources:
        source_paths = decode_json_list(repository.source_directories)
    if not source_paths:
        detail_key = (
            "backend.errors.repo.agentManualBackupRequiresPlanSources"
            if using_repository_sources
            else "backend.errors.repo.atLeastOneSourceDirRequired"
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"key": detail_key},
        )
    return agent


def validate_agent_repository_operation(
    db: Session, repository: Repository, *, job_kind: str
) -> AgentMachine:
    if not is_agent_executor(repository):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"key": "backend.errors.repo.agentRepositoryRequired"},
        )
    if job_kind not in REPOSITORY_OPERATION_CAPABILITIES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"key": "backend.errors.agents.unsupportedJobKind"},
        )
    if not repository.agent_machine_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"key": "backend.errors.agents.agentRequired"},
        )

    agent = (
        db.query(AgentMachine)
        .filter(AgentMachine.id == repository.agent_machine_id)
        .first()
    )
    if not agent:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"key": "backend.errors.agents.agentNotFound"},
        )
    if agent.deleted_at is not None or agent.status in (
        "disabled",
        "revoked",
        "deleted",
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"key": "backend.errors.agents.agentNotQueueable"},
        )
    capabilities = agent.capabilities or []
    if job_kind not in capabilities:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "key": "backend.errors.agents.capabilityMissing",
                "params": {"capability": job_kind},
            },
        )
    if (borg_major(repository)) == 2 and job_kind not in BORGLESS_REPOSITORY_JOB_KINDS:
        require_agent_borg2(agent)
    return agent


def _require_repository_lane(
    db: Session, repository: Repository, maintenance_job_id: Optional[int]
) -> None:
    """Refuse to leave queued operations out of admission unless the caller's
    maintenance row holds the repository lane: a running operation of an
    exclusive kind on this repository. While it runs, no queued exclusive
    operation of the repository can start (`lanes.lane_free`), and any other
    queued operation that starts goes through admission itself. From
    anywhere else a queued prune would simply stop being counted, so this
    is a programming error and fails loudly."""
    from app.database.models import Operation
    from app.services.operations.vocab import is_exclusive

    row = db.get(Operation, maintenance_job_id) if maintenance_job_id else None
    if (
        row is None
        or row.repository_id != repository.id
        or row.status != "running"
        or not is_exclusive(row.kind)
    ):
        raise RuntimeError(
            "ignore_queued_operations is only valid for a running exclusive "
            "operation of the repository (the runner's repository lane)"
        )


def queue_agent_repository_operation_job(
    db: Session,
    repository: Repository,
    *,
    job_kind: str,
    operation: Optional[dict[str, Any]] = None,
    maintenance_job_kind: Optional[str] = None,
    maintenance_job_id: Optional[int] = None,
    ignore_queued_operations: bool = False,
    check_admission: bool = True,
) -> AgentJob:
    """`ignore_queued_operations` (see `list_active_repository_work`) is only
    valid from the runner's repository lane, and is refused anywhere else:
    see `_require_repository_lane`.

    `check_admission=False` queues without asking admission, for a job that
    opens a location the repository's active work does not use: the check
    of a changed path. The job still counts as active work for others."""
    if ignore_queued_operations:
        _require_repository_lane(db, repository, maintenance_job_id)
    agent = validate_agent_repository_operation(db, repository, job_kind=job_kind)
    operation_payload = operation
    if check_admission:
        admission_operation = operation_for_agent_job_kind(job_kind)
        # Phase 5 moved every maintenance kind to `operations`. The value is
        # the table admission should ignore, so the row this caller just
        # created cannot block its own admission.
        ensure_repository_admission(
            db,
            repository,
            admission_operation,
            ignore=ignore_active_job(
                "operations" if maintenance_job_kind else None,
                maintenance_job_id,
            ),
            ignore_queued_operations=ignore_queued_operations,
        )
    now = datetime.utcnow()
    payload = build_agent_repository_operation_payload(
        repository,
        job_kind,
        operation=operation_payload,
        maintenance_job_kind=maintenance_job_kind,
        maintenance_job_id=maintenance_job_id,
    )
    if ignore_queued_operations:
        # The same caller defers a run that Borg gave up on a foreign lock:
        # the failure report leaves its maintenance row open for that (see
        # `lock_contention_defers`).
        payload[LOCK_CONTENTION_DEFERS_KEY] = True
    agent_job = AgentJob(
        agent_machine_id=agent.id,
        job_type="repository",
        status="queued",
        payload=payload,
        created_at=now,
        updated_at=now,
    )
    db.add(agent_job)
    db.commit()
    db.refresh(agent_job)
    return agent_job


def get_agent_archive_browse_job(
    db: Session,
    repository: Repository,
    agent_job_id: int,
    archive_name: str,
) -> Optional[AgentJob]:
    """Return a previously-queued ``list_archive_contents`` job iff it belongs to
    this repository and archive.

    Archive browsing is asynchronous: the first request queues the job and the
    client then polls with the returned job id. This validates that a polled job
    id really is this repository's browse job for this archive, so one viewer
    cannot poll another repository's listing by guessing an id.
    """
    agent_job = db.query(AgentJob).filter(AgentJob.id == agent_job_id).first()
    if agent_job is None:
        return None
    payload = agent_job.payload if isinstance(agent_job.payload, dict) else {}
    repository_matches = (payload.get("repository") or {}).get("id") == repository.id
    kind_matches = payload.get("job_kind") == "repository.list_archive_contents"
    archive_matches = (payload.get("operation") or {}).get("archive") == archive_name
    return (
        agent_job if repository_matches and kind_matches and archive_matches else None
    )


# How many of a failed job's last log rows to read for its reason. Borg prints
# a usage block before the line that says what was actually wrong, and each
# line arrives as its own row.
FAILURE_LOG_TAIL = 40

# The agent's failure report (agent 0.1.10): the last lines Borg wrote and
# whether a lock another process holds ended the run. Kept in the job's
# `result` next to the return code; an older agent sends neither.
FAILURE_KIND_LOCK_CONTENTION = "lock_contention"
FAILURE_KIND_OTHER = "other"
FAILURE_TAIL_MAX_CHARS = 4096
# Payload key of an agent job whose caller defers a lock another process
# holds (the operations runner, through the repository lane).
LOCK_CONTENTION_DEFERS_KEY = "lock_contention_defers"
# Result key the failure report sets when it left the linked row for the
# next attempt. Recorded once, at failure time: the row's deferral count
# moves on afterwards, so it cannot be asked again later.
LOCK_FAILURE_DEFERRED_KEY = "deferred"
# What a Borg 1 on legacy exit codes says instead of exit code 73.
_LOCK_CONTENTION_LINE = re.compile(
    r"Failed to create/acquire the lock .*\(timeout\)\.?\s*$"
)
# Borg 2 also exits 73 for a lock of its own that another borg killed:
# not contention, and nothing a wait changes. The agent's report says
# `other` for it; the old-agent fallback looks for the line in the log rows.
LOCK_LOST_LINE = "Our lock was killed by another borg"
# `--show-rc` ends Borg's output with its exit code, which is not a reason.
_SHOW_RC_LINE = re.compile(
    r"^terminating with (success|warning|error) status, rc -?\d+"
)
# Borg prints its reason first and, for some errors, a traceback after it.
_TRACEBACK_HEADER = "Traceback (most recent call last):"


def agent_failure_result(
    return_code: Optional[int],
    *,
    stderr_tail: Optional[str] = None,
    failure_kind: Optional[str] = None,
    deleted_archives: Optional[int] = None,
) -> dict[str, Any]:
    """The `result` a failed agent job keeps: the return code as before,
    and the report's fields when the agent sent them. The tail is bounded
    here too, and a kind this server does not know reads as `other`. Borg
    names the repository in its messages, so a location with credentials
    is redacted before the tail is kept: it reaches the operation's
    message and the failure notifications from here. `deleted_archives`
    (a `repository.delete_archives` job) is kept when it is a count."""
    result: dict[str, Any] = {}
    if return_code is not None:
        result["return_code"] = return_code
    if stderr_tail is not None:
        # redacted first: a cut through a location could take the scheme
        # the redaction recognises a credential by
        result["stderr_tail"] = (redact_secrets(stderr_tail) or "")[
            -FAILURE_TAIL_MAX_CHARS:
        ]
    if failure_kind is not None:
        result["failure_kind"] = (
            FAILURE_KIND_LOCK_CONTENTION
            if failure_kind == FAILURE_KIND_LOCK_CONTENTION
            else FAILURE_KIND_OTHER
        )
    if isinstance(deleted_archives, int) and deleted_archives >= 0:
        result["deleted_archives"] = deleted_archives
    return result


def _failure_result(agent_job: Any) -> dict[str, Any]:
    result = getattr(agent_job, "result", None)
    return result if isinstance(result, dict) else {}


def agent_failure_is_lock_contention(
    agent_job: Any, db: Optional[Session] = None
) -> bool:
    """Whether the agent's Borg run ended on a lock another process holds:
    the report's classification, or, from an agent that sent none, Borg's
    modern exit code (the agent has asked Borg for them since #1100). The
    log rows are not the source (they may not have arrived); with `db` they
    only rule out a Borg 2 run that lost its own lock, which exits 73 too."""
    result = _failure_result(agent_job)
    failure_kind = result.get("failure_kind")
    if failure_kind is not None:
        return failure_kind == FAILURE_KIND_LOCK_CONTENTION
    if not is_lock_contention_exit_code(result.get("return_code")):
        return False
    if db is None or getattr(agent_job, "id", None) is None:
        return True
    lost = (
        db.query(AgentJobLog.id)
        .filter(
            AgentJobLog.agent_job_id == agent_job.id,
            AgentJobLog.message.contains(LOCK_LOST_LINE),
        )
        .first()
    )
    return lost is None


def lock_contention_defers(agent_job: Any, db: Optional[Session] = None) -> bool:
    """Whether this failure is one the caller defers instead of recording:
    a lock another process holds, on a job queued by a caller that asked
    for it (`LOCK_CONTENTION_DEFERS_KEY`). The failure report then leaves
    the linked maintenance row as it is; the caller's wait raises the
    marked error and the operations runner runs the row again later -
    unless the row's deferral budget is spent (`_fail_agent_job`)."""
    payload = getattr(agent_job, "payload", None)
    if (
        not isinstance(payload, dict)
        or payload.get(LOCK_CONTENTION_DEFERS_KEY) is not True
    ):
        return False
    return agent_failure_is_lock_contention(agent_job, db)


def lock_failure_was_deferred(agent_job: Any) -> bool:
    """Whether this job's failure report left the linked row for another
    attempt (see `lock_contention_defers`): its late log lines belong to no
    operation log."""
    return _failure_result(agent_job).get(LOCK_FAILURE_DEFERRED_KEY) is True


def lock_contention_for_waiter(agent_job: Any, db: Session) -> bool:
    """The mark on the waiter's error. For a job whose caller defers
    (`LOCK_CONTENTION_DEFERS_KEY`) it is the decision the failure report
    recorded, never taken again: the log rows may have changed since, and
    the caller must see what the report did with the row. Any other job is
    classified as it stands."""
    payload = getattr(agent_job, "payload", None)
    if isinstance(payload, dict) and payload.get(LOCK_CONTENTION_DEFERS_KEY) is True:
        return lock_failure_was_deferred(agent_job)
    return agent_failure_is_lock_contention(agent_job, db)


def _tail_reason_line(tail: str, *, lock_contention: bool) -> Optional[str]:
    """Prefer Borg's human reason, then the terminal traceback exception.

    Borg's generic wrapper and diagnostic footer describe the crash rather
    than its cause. Never promote its command/environment footer to a reason.
    """
    lines = [
        line.rstrip()
        for line in tail.splitlines()
        if line.strip() and not _SHOW_RC_LINE.match(line.strip())
    ]
    if lock_contention:
        for line in reversed(lines):
            if _LOCK_CONTENTION_LINE.search(line):
                return line.strip()
    footer_prefixes = (
        "Platform:",
        "Borg:",
        "Python:",
        "PID:",
        "CWD:",
        "sys.argv:",
        "SSH_ORIGINAL_COMMAND:",
        "Command line:",
        "Environment:",
    )
    for index, line in enumerate(lines):
        if line.strip().startswith(footer_prefixes):
            lines = lines[:index]
            break
    wrappers = {
        "Local Exception",
        "Remote Exception",
        "Exception",
        "Error",
        "If reporting bugs, please include the following",
    }
    if _TRACEBACK_HEADER in lines:
        index = lines.index(_TRACEBACK_HEADER)
        before = [
            line.strip()
            for line in lines[:index]
            if line.strip().rstrip(":") not in wrappers
        ]
        if before:
            return before[-1]
        # Python's terminal exception is an unindented class name, optionally
        # followed by ':' and a message;
        # stack frames and source snippets are not diagnostic reasons.
        exceptions = [
            line
            for line in lines[index + 1 :]
            if re.match(r"^[A-Za-z_][\w.]*(?::|$)", line)
        ]
        return exceptions[-1] if exceptions else None
    meaningful = [
        line.strip() for line in lines if line.strip().rstrip(":") not in wrappers
    ]
    return meaningful[-1] if meaningful else None


def _log_reason_line(
    rows: list, *, stream: Optional[str], lock_contention: bool = False
) -> Optional[str]:
    """Read legacy rows in output order, excluding the command preamble.

    A traceback can arrive in one row or many; parse the same bounded window
    as a modern report so its final platform/command rows never win.
    """
    messages = [
        message or ""
        for sequence, row_stream, message in reversed(rows)
        if sequence > 0 and (stream is None or row_stream == stream)
    ]
    return _tail_reason_line("\n".join(messages), lock_contention=lock_contention)


def _agent_job_failure_message(db: Session, agent_job: AgentJob) -> Optional[str]:
    """The agent reports "exited with code N" and, since 0.1.10, the tail of
    what borg wrote; borg's actual reason is taken from that tail.

    An older agent sends no tail, and its reason is in the job log - read
    back here, though the log line may not have arrived yet (the report and
    the log travel separately). Prefer stderr, but fall back to stdout: borg
    prints an argument error ("invalid choice: ...") on stdout, and reporting
    only the exit code there leaves the operator with nothing to act on.
    """
    tail = _failure_result(agent_job).get("stderr_tail")
    if isinstance(tail, str) and tail.strip():
        reason = _tail_reason_line(
            tail, lock_contention=agent_failure_is_lock_contention(agent_job, db)
        )
    else:
        rows = (
            db.query(AgentJobLog.sequence, AgentJobLog.stream, AgentJobLog.message)
            .filter(AgentJobLog.agent_job_id == agent_job.id)
            .order_by(AgentJobLog.sequence.desc())
            .limit(FAILURE_LOG_TAIL)
            .all()
        )
        lock_contention = agent_failure_is_lock_contention(agent_job, db)
        reason = _log_reason_line(
            rows, stream="stderr", lock_contention=lock_contention
        ) or _log_reason_line(rows, stream=None, lock_contention=lock_contention)
    # Redacted as a whole: the log rows of an older agent are raw, and the
    # message reaches the operation row and the notifications.
    message = (
        f"{agent_job.error_message}: {reason}"
        if reason and agent_job.error_message
        else reason or agent_job.error_message
    )
    redacted = redact_secrets(message)
    return redacted[-FAILURE_TAIL_MAX_CHARS:] if redacted else redacted


def agent_operation_failed_detail(
    reason: Optional[str], *, lock_contention: bool = False
) -> dict[str, Any]:
    """The error detail for a failed agent repository operation.

    The reason belongs in `params`, not in a `message` key: the frontend renders
    a detail by translating its key with its params and drops every other field,
    so a `message` never reaches the operator - which is how borg's actual
    complaint used to surface as a bare "The agent repository operation failed".

    `lock_contention` marks the detail for the operations runner, which
    defers the operation on it (`repository_busy`); a route's answer keeps
    its status and key, the frontend does not read the mark.
    """
    reason = (reason or "").strip()
    if not reason:
        detail: dict[str, Any] = {
            "key": "backend.errors.agents.repositoryOperationFailed"
        }
    else:
        detail = {
            "key": "backend.errors.agents.repositoryOperationFailedWithReason",
            "params": {"reason": reason},
        }
    if lock_contention:
        detail[LOCK_CONTENTION_DETAIL_KEY] = True
    return detail


def lock_contention_error(reason: Optional[str]) -> HTTPException:
    """The waiter's error for an agent run that ended on a lock another
    process holds, for a reader that learns of the failure another way."""
    return HTTPException(
        status_code=status.HTTP_502_BAD_GATEWAY,
        detail=agent_operation_failed_detail(reason, lock_contention=True),
    )


def is_machine_parsed_job(agent_job: AgentJob) -> bool:
    payload = agent_job.payload if isinstance(agent_job.payload, dict) else {}
    return payload.get("job_kind") in MACHINE_PARSED_JOB_KINDS


def consumed_result(result: Any) -> dict[str, Any]:
    """A machine-parsed result as the row keeps it once its reader has it:
    `stdout` and `data` (the same output twice) are gone, the rest stays."""
    if not isinstance(result, dict):
        return {}
    return {key: result[key] for key in CONSUMED_RESULT_KEYS if key in result}


def drop_consumed_agent_job_output(db: Session, agent_job: AgentJob) -> None:
    """Reduce a machine-parsed job's stored result once the wait handed it over.

    A listing is the largest thing a repository job row holds and every reader
    keeps its own copy, yet the row kept the full one until the job fell out
    of retention. The write goes through a session of its own on the caller's
    engine: the caller's transaction is neither committed nor rolled back by
    it, and the caller's copy of the result is untouched. A pool that hands
    every session the same connection (in-memory SQLite) cannot give the
    write a transaction of its own, so the row is left to the retention pass
    there. Best effort, like the browse route's drop of a consumed contents
    listing: a failed write is logged, and the retention pass reduces what is
    left behind.
    """
    result = agent_job.result
    if not is_machine_parsed_job(agent_job) or not isinstance(result, dict):
        return
    if "stdout" not in result and "data" not in result:
        return
    engine = db.get_bind()
    if isinstance(engine.pool, (SingletonThreadPool, StaticPool)):
        return
    agent_job_id = agent_job.id
    try:
        with Session(bind=engine) as own:
            own.execute(
                update(AgentJob)
                .where(AgentJob.id == agent_job_id)
                .values(result=consumed_result(result))
            )
            own.commit()
    except Exception as exc:
        # the exception text can carry the bound parameters, stderr included
        logger.warning(
            "consumed agent job result could not be reduced",
            agent_job_id=agent_job_id,
            error_type=type(exc).__name__,
        )


async def wait_for_agent_repository_operation_job(
    db: Session,
    agent_job_id: int,
    *,
    timeout_seconds: int = 15,
    poll_interval_seconds: float = 0.25,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        db.expire_all()
        agent_job = db.query(AgentJob).filter(AgentJob.id == agent_job_id).first()
        if not agent_job:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"key": "backend.errors.agents.jobNotFound"},
            )
        if agent_job.status in SUCCESSFUL_AGENT_STATUSES:
            # The caller gets the full result; the row keeps the small part.
            result = agent_job.result or {}
            drop_consumed_agent_job_output(db, agent_job)
            return result
        if agent_job.status in TERMINAL_AGENT_STATUSES:
            message = _agent_job_failure_message(db, agent_job)
            payload = agent_job.payload if isinstance(agent_job.payload, dict) else {}
            # The modern code is specific; legacy rc 2 needs Borg's complete
            # AlreadyExists sentence. Never infer a conflict for other jobs.
            reason = (message or "").removeprefix(f"{agent_job.error_message}: ")
            if (
                agent_job.status == "failed"
                and payload.get("job_kind") == "repository.init"
                and is_repository_exists_failure(
                    {
                        "return_code": _failure_result(agent_job).get("return_code"),
                        "stderr": reason,
                    }
                )
            ):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={"key": "backend.errors.borg.repositoryAlreadyExists"},
                )
            lock_contention = lock_contention_for_waiter(agent_job, db)
            # A refusal the user fixes on the agent's host (no permission on
            # the repository, a read-only mount) is not a gateway fault
            # (dashboard fd8a3e653ad160f1). Lock contention keeps its 502,
            # which the operations runner defers on.
            refusal = (
                None
                if lock_contention
                else repository_failure_status(
                    {
                        "return_code": _failure_result(agent_job).get("return_code"),
                        "stderr": reason,
                    }
                )
            )
            # A conflict counts for init alone: something else already at the
            # path (dashboard fd8a3e653ad160f1); elsewhere it stays a 502.
            if refusal == 409 and payload.get("job_kind") != "repository.init":
                refusal = None
            # A canceled job (by the user, or its agent was deleted) did not
            # fail at a gateway; the request conflicts with that change
            # (dashboard fd8a3e653ad160f1, "Agent deleted").
            if agent_job.status == "canceled" and not lock_contention:
                refusal = 409
            raise HTTPException(
                status_code=refusal
                if refusal in (409, 422)
                else status.HTTP_502_BAD_GATEWAY,
                detail=agent_operation_failed_detail(
                    message, lock_contention=lock_contention
                ),
            )
        # As in the backup and script waiters, release the idle read so
        # the agent's completion report and other requests can use the pool.
        db.rollback()
        await asyncio.sleep(poll_interval_seconds)

    raise HTTPException(
        status_code=status.HTTP_504_GATEWAY_TIMEOUT,
        detail={"key": "backend.errors.agents.repositoryOperationTimeout"},
    )


def queue_agent_backup_job(
    db: Session,
    backup_job,
    repository: Repository,
    *,
    archive_name: Optional[str] = None,
    source_directories: Optional[list[str]] = None,
    source_locations: Optional[list[dict[str, Any]]] = None,
    exclude_patterns: Optional[list[str]] = None,
    compression: Optional[str] = None,
    custom_flags: Optional[str] = None,
    upload_ratelimit_kib: Optional[int] = None,
) -> AgentJob:
    # A backup run again while its job is live (a requeued job after a
    # restart) waits on that job instead of starting a second `borg create`.
    live_job = get_agent_job_for_backup(db, backup_job)
    if live_job is not None and live_job.status in ACTIVE_AGENT_STATUSES:
        return live_job

    source_paths = _agent_source_paths(
        source_directories=source_directories,
        source_locations=source_locations,
        repository=repository,
    )
    agent = validate_agent_backup_repository(db, repository, source_paths=source_paths)
    ensure_repository_admission(
        db,
        repository,
        OPERATION_BACKUP,
        ignore=admission_ignore_for(backup_job),
    )

    if not archive_name:
        # As on the server: Borg 2's unnamed manual backup is one series, so
        # the prune rules apply to it; Borg 1 names must be unique.
        archive_name = (
            "manual-backup"
            if is_borg2(repository)
            else f"manual-backup-{datetime.now().strftime('%Y-%m-%dT%H:%M:%S')}"
        )
    backup_job.execution_mode = EXECUTOR_AGENT
    backup_job.archive_name = archive_name

    now = datetime.utcnow()
    agent_job = AgentJob(
        agent_machine_id=agent.id,
        job_type=BACKUP_AGENT_JOB_TYPE,
        status="queued",
        payload=build_agent_backup_payload(
            repository,
            archive_name,
            source_directories=source_paths,
            exclude_patterns=exclude_patterns,
            compression=compression,
            custom_flags=custom_flags,
            upload_ratelimit_kib=upload_ratelimit_kib,
            include_restore_canary=agent_stages_restore_canary(agent, repository),
        ),
        created_at=now,
        updated_at=now,
        **backup_job_link_columns(db, backup_job.id),
    )
    db.add(agent_job)
    db.commit()
    db.refresh(agent_job)
    return agent_job


SCRIPT_RUN_CAPABILITY = "script.run"
SCRIPT_AGENT_JOB_TYPE = "script"


def build_agent_script_payload(
    script_name: str, env: Optional[dict[str, str]] = None
) -> dict[str, Any]:
    """Payload for a ``script.run`` agent job. Carries only the script *name*
    (never a path) and the ``BORG_UI_*`` context env — the agent resolves the
    name against its own allow-list."""
    return {
        "schema_version": 1,
        "job_kind": "script.run",
        "script": {"name": script_name},
        "env": {
            key: str(value)
            for key, value in (env or {}).items()
            if isinstance(key, str)
        },
    }


def validate_agent_script(agent: AgentMachine) -> None:
    """Ensure the agent is queueable and advertises the ``script.run`` capability."""
    if agent.deleted_at is not None or agent.status in (
        "disabled",
        "revoked",
        "deleted",
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"key": "backend.errors.agents.agentNotQueueable"},
        )
    if SCRIPT_RUN_CAPABILITY not in (agent.capabilities or []):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "key": "backend.errors.agents.capabilityMissing",
                "params": {"capability": SCRIPT_RUN_CAPABILITY},
            },
        )


def queue_agent_script_job(
    db: Session,
    agent: AgentMachine,
    *,
    script_name: str,
    env: Optional[dict[str, str]] = None,
    execution: Optional[Any] = None,
) -> AgentJob:
    """Enqueue a ``script.run`` job for a resolved agent. Not a borg operation, so
    it carries no repository admission — it wraps a plan run, not the borg call.

    It carries no backup link either. `agent_jobs` has one link column,
    `operation_id`, and every reader of it — the agent's own reports, the
    reaper, the cancel path — takes the row it points at to *be* that
    operation's transport job: a script row wearing the same link would
    fail a finished backup, overwrite its log and be cancelled in its
    place. What ties a hook to the run it belongs to is its
    `script_executions` row, through the plan run and the `agent_job_id`
    the caller writes back onto it. Given that row as `execution`, the link
    is written in the commit that queues the job.
    """
    validate_agent_script(agent)
    now = datetime.utcnow()
    agent_job = AgentJob(
        agent_machine_id=agent.id,
        job_type=SCRIPT_AGENT_JOB_TYPE,
        status="queued",
        payload=build_agent_script_payload(script_name, env),
        created_at=now,
        updated_at=now,
    )
    db.add(agent_job)
    if execution is not None:
        db.flush()
        execution.agent_job_id = agent_job.id
    db.commit()
    db.refresh(agent_job)
    return agent_job


def _terminate_agent_script_job(
    db: Session, agent_job: AgentJob, error_message: str
) -> None:
    """Move a ``script.run`` job to the non-dispatchable terminal ``canceled``
    state and commit, so an offline agent's fallback dispatch cannot run the
    script after the plan was cancelled or timed out. Remote cancellation stays
    best-effort; this is the local guarantee that the job never fires later."""
    if agent_job.status not in TERMINAL_AGENT_STATUSES:
        agent_job.status = "canceled"
        if error_message and not agent_job.error_message:
            agent_job.error_message = error_message
        db.commit()


async def wait_for_agent_script_job(
    db: Session,
    agent_job_id: int,
    *,
    is_cancelled: Optional[Callable[[], bool]] = None,
    timeout_seconds: Optional[float] = None,
    poll_interval_seconds: float = 0.5,
) -> dict[str, Any]:
    """Poll a ``script.run`` agent job to a terminal state and return a snapshot
    ``{status, result, error_message}`` — never raises for a script failure, so
    the plan hook policy (skip/continue/fail) decides in the caller. ``status`` is
    ``"timeout"`` if the deadline passes first."""
    deadline = None if timeout_seconds is None else time.monotonic() + timeout_seconds
    while True:
        db.expire_all()
        agent_job = db.query(AgentJob).filter(AgentJob.id == agent_job_id).first()
        if not agent_job:
            return {"status": "failed", "result": {}, "error_message": "job not found"}

        if (
            is_cancelled
            and is_cancelled()
            and agent_job.status not in TERMINAL_AGENT_STATUSES
        ):
            # Best-effort remote cancel, then persist a terminal state so the job
            # can never be dispatched (and the script run) after cancellation.
            await dispatch_agent_cancel_if_connected(agent_job)
            _terminate_agent_script_job(db, agent_job, "canceled")
            return {
                "status": "canceled",
                "result": agent_job.result or {},
                "error_message": agent_job.error_message,
            }

        if agent_job.status in TERMINAL_AGENT_STATUSES:
            return {
                "status": agent_job.status,
                "result": agent_job.result or {},
                "error_message": agent_job.error_message,
            }

        if deadline is not None and time.monotonic() > deadline:
            # Same guarantee on timeout: an offline agent must not run the script
            # later via fallback dispatch once the plan gave up waiting.
            await dispatch_agent_cancel_if_connected(agent_job)
            _terminate_agent_script_job(db, agent_job, "agent script timed out")
            return {
                "status": "timeout",
                "result": agent_job.result or {},
                "error_message": "agent script timed out",
            }

        # As in `wait_for_agent_backup_job`: a repository hook of a backup for
        # an agent that is away holds no backup slot either (#1331).
        db.rollback()
        await asyncio.sleep(poll_interval_seconds)


def get_agent_job_for_backup(db: Session, backup_job: Any) -> Optional[AgentJob]:
    """The transport job that carries a backup to its agent.

    `agent_jobs` has one link column, so the lookup names the kind it wants
    rather than trusting the link alone: the caller cancels this job, reads
    its logs and decides the backup's fate from its status, none of which
    may land on a row that merely belongs to the same run.
    """
    return (
        db.query(AgentJob)
        .filter(
            AgentJob.operation_id == backup_job.id,
            AgentJob.job_type == BACKUP_AGENT_JOB_TYPE,
        )
        .order_by(AgentJob.id.desc())
        .first()
    )


def agent_runs_backup(db: Session, backup_job: Any) -> bool:
    """Whether a live agent job carries this backup. On a row found
    `running` after a server restart that is a backup its agent kept
    running; no other dispatch of a backup finds one, since a backup's task
    ends only after its agent job did."""
    agent_job = get_agent_job_for_backup(db, backup_job)
    return agent_job is not None and agent_job.status in ACTIVE_AGENT_STATUSES


# A job moves queued -> claimed -> running -> terminal, so two lost races are
# the most a live job can cost; the bound only guards against a pathological
# writer flipping the row back and forth.
ABANDON_ATTEMPTS = 4


def abandon_agent_repository_operation_job(
    db: Session, agent_job_id: int, *, now: Optional[datetime] = None
) -> Optional[AgentJob]:
    """Take a repository job the caller stopped waiting for out of the
    admission's way.

    A job nobody claimed is cancelled outright: the reaper only reaps
    in-flight jobs, so a queued job of an unresponsive agent would count as
    active work for every later request on the repository until the agent
    reconnects and runs the stale job. A claimed or running job gets
    cancel_requested and the agent ends it. Terminal jobs are left alone.
    Returns the job, or None when it no longer exists.
    """
    agent_job = db.query(AgentJob).filter(AgentJob.id == agent_job_id).first()
    if agent_job is None:
        return None
    now = now or datetime.utcnow()
    # Conditional on the status just read, and retried while the job is
    # still live: the agent's reports land concurrently. A completion must
    # not turn back into cancel_requested (admission counts that as
    # active); a claim or start between read and write must still get the
    # cancel, so a lost race re-reads and writes for the new state.
    for _ in range(ABANDON_ATTEMPTS):
        observed = agent_job.status
        if observed == "queued":
            values = {
                "status": "canceled",
                "completed_at": now,
                "error_message": (
                    "Abandoned by server: the agent did not pick the job up in time"
                ),
                "updated_at": now,
            }
        elif observed in ("claimed", "running"):
            values = {"status": "cancel_requested", "updated_at": now}
        else:
            return agent_job
        changed = (
            db.query(AgentJob)
            .filter(AgentJob.id == agent_job.id, AgentJob.status == observed)
            .update(values, synchronize_session=False)
        )
        db.commit()
        db.refresh(agent_job)
        if changed:
            return agent_job
    return agent_job


def cancel_unclaimed_agent_repository_job(db: Session, agent_job_id: int) -> None:
    """Cancel a repository job the caller stopped waiting for (a 504 from the
    wait) if no agent has taken it yet.

    Left queued, the job is the duplicate every later request on the
    repository is refused for, with no bound: the reaper never reaps a
    queued job. A job the agent claimed or runs is left alone: the work is
    the agent's (a long `borg info` cache build outlives the server's
    patience and warms the next attempt), and if the agent is gone the
    reaper reaps the job after its window. Never raises: the callers hold no
    pending session state at this point, so a failed commit is rolled back
    and logged, and the caller leaves with the timeout it came with."""
    now = datetime.utcnow()
    try:
        db.query(AgentJob).filter(
            AgentJob.id == agent_job_id, AgentJob.status == "queued"
        ).update(
            {
                "status": "canceled",
                "completed_at": now,
                "error_message": (
                    "Abandoned by server: the agent did not pick the job up in time"
                ),
                "updated_at": now,
            },
            synchronize_session=False,
        )
        db.commit()
    except Exception as exc:
        db.rollback()
        logger.warning(
            "agent job could not be cancelled",
            agent_job_id=agent_job_id,
            error=str(exc),
        )


def cancel_agent_backup_job(
    db: Session, backup_job, *, now: Optional[datetime] = None
) -> tuple[AgentJob, bool]:
    agent_job = get_agent_job_for_backup(db, backup_job)
    if not agent_job:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"key": "backend.errors.backup.canOnlyCancelRunningJobs"},
        )

    now = now or datetime.utcnow()
    for _ in range(ABANDON_ATTEMPTS):
        observed = agent_job.status
        if observed == "queued":
            values = {
                AgentJob.status: "canceled",
                AgentJob.completed_at: now,
                AgentJob.updated_at: now,
            }
        elif observed in ("claimed", "running", "cancel_requested"):
            values = {AgentJob.status: "cancel_requested", AgentJob.updated_at: now}
        else:
            break
        # Conditional on the status just read, as for maintenance
        # (`_request_agent_cancel`): the completion is recorded in a worker
        # thread with its own session and may have committed since this copy
        # was read, and a final job keeps its outcome. A claim between read
        # and write still gets the cancel, so a lost race reads again.
        changed = (
            db.query(AgentJob)
            .filter(AgentJob.id == agent_job.id, AgentJob.status == observed)
            .update(values, synchronize_session=False)
        )
        if not changed:
            db.expire(agent_job)
            continue
        db.refresh(agent_job)
        if observed == "queued":
            backup_job.status = "cancelled"
            backup_job.completed_at = now
            record_agent_outcome_applied(backup_job.operation, now)
        else:
            backup_job.status = "running"
        return agent_job, False
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail={"key": "backend.errors.backup.canOnlyCancelRunningJobs"},
    )


async def wait_for_agent_backup_job(
    db: Session,
    agent_job_id: int,
    backup_job_id: int,
    is_cancelled: Callable[[], bool],
    *,
    poll_interval_seconds: float = 0.5,
) -> str:
    while True:
        db.expire_all()
        agent_job = db.query(AgentJob).filter(AgentJob.id == agent_job_id).first()
        backup_job = resolve_backup_job(db, backup_job_id)
        if not agent_job or not backup_job:
            return "failed"

        if is_cancelled() and agent_job.status not in TERMINAL_AGENT_STATUSES:
            try:
                cancel_agent_backup_job(db, backup_job)
            except HTTPException:
                # The job became final since it was read: the rollback
                # expires this copy, and the check below reads the outcome.
                db.rollback()
            else:
                db.commit()

        if agent_job.status in TERMINAL_AGENT_STATUSES:
            return backup_job.status or (
                "cancelled" if agent_job.status == "canceled" else agent_job.status
            )

        # End the read before sleeping, so the wait does not hold a pooled
        # connection: a backup for an agent that is away holds no backup slot
        # (#1331), so any number of them can wait at once.
        db.rollback()
        await asyncio.sleep(poll_interval_seconds)
