import asyncio
import functools
import json
import math
import os
import secrets
import weakref
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Optional
from zoneinfo import ZoneInfo

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from pydantic import BaseModel, Field, StrictInt
from sqlalchemy import case, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
import structlog

from app.core.borg_major import is_borg2
from app.core.agent_auth import (
    AGENT_AUTH_HEADER,
    AGENT_TOKEN_PREFIX_LENGTH,
    agent_is_active,
    get_current_agent,
    mark_agent_online,
    resolve_agent_from_token,
)
from app.core.agent_constants import DEFAULT_AGENT_POLL_INTERVAL_SECONDS
from app.core.agent_versions import borg_pin_satisfied, hello_lists_running_jobs
from app.core.borg_errors import is_borg_warning_exit_code
from app.core.security import get_password_hash, verify_password
from app.database.database import (
    end_read_keeping_loaded,
    ends_read_on_return,
    get_db,
    run_off_loop,
)
from app.database.models import (
    AgentEnrollmentToken,
    AgentJob,
    AgentJobLog,
    AgentMachine,
    Operation,
    Repository,
    ScriptExecution,
)
from app.services.operations.backup_facade import (
    BackupJobFacade,
    is_backup_operation,
)
from app.services.operations.job_facade import resolve_agent_maintenance_job
from app.services.repository_executor import (
    SCRIPT_AGENT_JOB_TYPE,
    lock_failure_was_deferred,
)
from app.services.agent_artifact_relay import (
    CLOSE_ACK_TIMEOUT_SECONDS,
    agent_artifact_relay,
)
from app.services.agent_connection_manager import (
    AgentConnection,
    agent_connection_manager,
)
from app.services.agent_job_dispatcher import (
    _is_restore_hook,
    _restore_hook_deadline_passed,
    agent_job_attempt,
    agent_job_kind as live_agent_job_kind,
    dispatch_agent_cancel_if_connected,
    dispatch_agent_job_best_effort,
)
from app.services.agent_job_notifications import (
    notify_backup_job_finished,
    notify_backup_job_started,
    notify_check_job_finished,
    orm_identity_id,
)
from app.services.borg2_compact_stats import (
    MAX_COUNT,
    PRECISION_EXACT,
    PRECISION_ROUNDED,
    TAIL_LINES,
    parse_compact_stats,
)
from app.services.maintenance_state import apply_compact_stats
from app.services.operations.followups import (
    enqueue_backup_followups,
)
from app.services.operations.vocab import TERMINAL_STATUSES
from app.utils.datetime_utils import serialize_datetime, utc_now

logger = structlog.get_logger()
router = APIRouter(prefix="/api/agents", tags=["agents"])
AGENT_SESSION_HELLO_TIMEOUT_SECONDS = 10.0

FINAL_AGENT_JOB_STATUSES = {
    "completed",
    "completed_with_warnings",
    "failed",
    "canceled",
}


# MUST STAY BELOW agent_job_reaper.AGENT_JOB_REAP_AFTER.
#
# A job claimed just before an agent's socket drops is never delivered: it
# sits "claimed" with started_at NULL until something recovers it.
# _requeue_stale_agent_jobs runs on the REST /heartbeat path (polling agents)
# and on the WebSocket session's hello (session agents reconnecting), but the
# two paths now lean on this window differently.
#
# On /heartbeat this window is still the whole story: a polling agent's own
# claim→start gap is real work in progress, not a dropped delivery, so a job
# only requeues once it has sat idle longer than this.
#
# At hello the window does not apply. A session agent that just said hello
# cannot have a delivery in flight that predates its own hello, and its
# running_job_ids lists every job its process still runs — so a job it does
# not list is running nowhere: undelivered (started_at NULL), started by a
# process that has since restarted, or asked to cancel. Each is recovered
# regardless of age on that path. Without this, a reconnect inside the
# window found the stranded job "too fresh" and had no further chance to
# recover it until the next disconnect or the reaper — session heartbeats
# are WS messages that never call this function, so hello was the only
# opportunity. The hello of an agent older than HELLO_LISTS_RUNNING_JOBS_SINCE
# cannot be taken at its word, so for it only undelivered and cancel-requested
# jobs skip the window, as they did before. The same holds while another session
# of the agent is still connected: its process may run the job.
#
# Two minutes gives a polling agent room to reclaim its own work well before
# the reaper acts. It is safe to be this short because the requeue already
# skips any job the agent reports in running_job_ids and any job whose own
# activity is newer than the cutoff, so a genuinely running operation is
# never requeued however long it takes.
STALE_AGENT_JOB_REQUEUE_AFTER = timedelta(minutes=2)
# A queued job this old on an agent's heartbeat missed its immediate dispatch:
# the creator pushes a job the instant it commits, so one still queued after
# the grace was created where no session for the agent existed (a server
# process in its shutdown window, whose sessions were already closed while
# it still ran the operations runner). Only the session start re-dispatched
# until now, so such a job waited for the next reconnect and held the
# repository through admission meanwhile. The grace keeps the heartbeat off a
# job whose creator is dispatching it right now; the conditional claim in the
# dispatcher rules out a double send either way.
UNDELIVERED_AGENT_JOB_REDISPATCH_AFTER = timedelta(seconds=10)
# The maintenance kinds an agent can run. These live in the `operations`
# table, and `resolve_agent_maintenance_job` hands back the operation-backed
# facade the callbacks below drive.
REPOSITORY_OPERATION_JOB_KINDS = (
    "check",
    "compact",
    "prune",
    "delete_archive",
)


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def resolve_agent_upgrade(agent: AgentMachine) -> None:
    """Clear a requested upgrade when the endpoint comes back on its target.

    The agent is killed by the thing it is reporting on, so the server owns the
    outcome. An endpoint that comes back on the old version is left in
    `requested`: the reinstall may still be mid flight, and only the timeout
    resolves it.

    An endpoint already marked `failed` is cleared too when it turns up on the
    target version. The agent can be killed before its acknowledgement reaches
    the server, and the timeout is a guess by construction, so the version the
    endpoint actually reports outranks either.

    The target has two halves once an endpoint carries a Borg pin. A Borg only
    change leaves `agent_version` alone, so matching on it would resolve such
    an upgrade on the endpoint's next heartbeat, before the reinstall had done
    anything. The caller must therefore have already stored this heartbeat's
    `borg_versions`, or the pin is read against the previous report.
    """
    if agent.upgrade_state not in ("requested", "failed"):
        return
    if (
        agent.upgrade_target_version
        and agent.agent_version == agent.upgrade_target_version
        and borg_pin_satisfied(
            desired=agent.desired_borg_version, reported=agent.borg_versions
        )
    ):
        agent.upgrade_state = "idle"
        agent.upgrade_error = None
        agent.upgrade_requested_at = None


def _validated_timezone(value: Optional[str]) -> Optional[str]:
    """The value if it names a real IANA zone, else None.

    The zone interprets borg's local-time archive timestamps from this agent,
    so an unknown name must not be stored - the parser would silently fall
    back anyway, and a validated column keeps that fallback rare.
    """
    if not value:
        return None
    try:
        ZoneInfo(value)
    except Exception:
        return None
    return value


def _invalid_enrollment_token() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail={"key": "backend.errors.agents.invalidEnrollmentToken"},
    )


class AgentRegisterRequest(BaseModel):
    enrollment_token: str
    name: str
    hostname: Optional[str] = None
    os: Optional[str] = None
    arch: Optional[str] = None
    agent_version: Optional[str] = None
    timezone: Optional[str] = None
    borg_versions: list[dict[str, Any]] = Field(default_factory=list)
    capabilities: list[str] = Field(default_factory=list)
    labels: dict[str, Any] = Field(default_factory=dict)


class AgentRegisterResponse(BaseModel):
    agent_id: str
    agent_token: str
    server_time: datetime
    poll_interval_seconds: int

    class Config:
        json_encoders = {datetime: lambda v: serialize_datetime(v)}


class AgentHeartbeatRequest(BaseModel):
    agent_id: str
    hostname: Optional[str] = None
    agent_version: Optional[str] = None
    timezone: Optional[str] = None
    borg_versions: list[dict[str, Any]] = Field(default_factory=list)
    capabilities: list[str] = Field(default_factory=list)
    running_job_ids: list[int] = Field(default_factory=list)
    last_error: Optional[str] = None


class AgentHeartbeatResponse(BaseModel):
    server_time: datetime
    poll_interval_seconds: int
    cancel_job_ids: list[int]

    class Config:
        json_encoders = {datetime: lambda v: serialize_datetime(v)}


class AgentSessionHello(BaseModel):
    type: str
    agent_id: str
    hostname: Optional[str] = None
    agent_version: Optional[str] = None
    timezone: Optional[str] = None
    borg_versions: list[dict[str, Any]] = Field(default_factory=list)
    capabilities: list[str] = Field(default_factory=list)
    running_job_ids: list[int] = Field(default_factory=list)


class AgentJobPollItem(BaseModel):
    id: int
    type: str
    status: str
    created_at: datetime
    payload: dict[str, Any]

    class Config:
        json_encoders = {datetime: lambda v: serialize_datetime(v)}


class AgentJobPollResponse(BaseModel):
    jobs: list[AgentJobPollItem]


class AgentJobStatusResponse(BaseModel):
    id: int
    status: str


class AgentJobClaimRequest(BaseModel):
    claim_attempt: Optional[str] = Field(default=None, min_length=8, max_length=64)


class AgentJobStartRequest(BaseModel):
    started_at: Optional[datetime] = None


class AgentJobProgressRequest(BaseModel):
    # infinity or NaN cannot be stored or served as a percentage
    progress_percent: Optional[float] = Field(default=None, allow_inf_nan=False)
    current_file: Optional[str] = None
    original_size: Optional[int] = None
    compressed_size: Optional[int] = None
    deduplicated_size: Optional[int] = None
    nfiles: Optional[int] = None
    backup_speed: Optional[float] = None
    total_expected_size: Optional[int] = None
    estimated_time_remaining: Optional[int] = None


class AgentJobLogRequest(BaseModel):
    sequence: int = Field(ge=0)
    stream: str = "stdout"
    message: str
    created_at: Optional[datetime] = None
    # The run the line belongs to, as dispatched (agent 0.1.21 on).
    attempt: Optional[StrictInt] = None


class AgentJobLogResponse(BaseModel):
    accepted: bool
    duplicate: bool = False
    # Set when the line was from an earlier run of the job and dropped.
    superseded: Optional[bool] = None


class AgentJobCompleteRequest(BaseModel):
    completed_at: Optional[datetime] = None
    result: dict[str, Any] = Field(default_factory=dict)


class AgentJobFailRequest(BaseModel):
    completed_at: Optional[datetime] = None
    error_message: str
    return_code: Optional[int] = None
    # Since agent 0.1.10: the last lines Borg wrote and the failure's kind
    # (`lock_contention` or `other`); see `agent_failure_result`.
    stderr_tail: Optional[str] = None
    failure_kind: Optional[str] = None
    # `repository.delete_archives`: the archives deleted before it failed.
    deleted_archives: Optional[StrictInt] = None


class AgentJobCanceledRequest(BaseModel):
    completed_at: Optional[datetime] = None
    attempt: Optional[StrictInt] = None


def _resolve_enrollment_token(raw_token: str, db: Session) -> AgentEnrollmentToken:
    token_prefix = raw_token[:AGENT_TOKEN_PREFIX_LENGTH]
    candidates = (
        db.query(AgentEnrollmentToken)
        .filter(AgentEnrollmentToken.token_prefix == token_prefix)
        .all()
    )

    now = _now_utc()
    for token in candidates:
        if not verify_password(raw_token, token.token_hash):
            continue
        if token.revoked_at is not None or token.used_at is not None:
            raise _invalid_enrollment_token()
        if token.expires_at is not None and _as_utc(token.expires_at) <= now:
            raise _invalid_enrollment_token()
        return token

    raise _invalid_enrollment_token()


def _consume_enrollment_token(token_id: int, agent_id: int, db: Session) -> bool:
    """Mark the token used, unless it stopped being valid since it was read.

    `_resolve_enrollment_token` looks at a copy, so requests with the same
    token can all pass it; the WHERE guard decides on the row, so the token
    enrolls one agent. A revocation committed meanwhile stands as well. The
    time is taken here: the agent's token is hashed after the check, and a
    token that expired during that is refused.
    """
    now = _now_utc()
    consumed = (
        db.query(AgentEnrollmentToken)
        .filter(
            AgentEnrollmentToken.id == token_id,
            AgentEnrollmentToken.used_at.is_(None),
            AgentEnrollmentToken.revoked_at.is_(None),
            or_(
                AgentEnrollmentToken.expires_at.is_(None),
                # Naive UTC, the form the column stores (see `utc_now`).
                AgentEnrollmentToken.expires_at > now.replace(tzinfo=None),
            ),
        )
        .update(
            {
                AgentEnrollmentToken.used_at: now,
                AgentEnrollmentToken.used_by_agent_id: agent_id,
            },
            synchronize_session=False,
        )
    )
    return bool(consumed)


def _serialize_agent_job(job: AgentJob) -> AgentJobPollItem:
    return AgentJobPollItem(
        id=job.id,
        type=job.job_type,
        status=job.status,
        created_at=job.created_at,
        payload=job.payload or {},
    )


def _get_agent_job(job_id: int, current_agent: AgentMachine, db: Session) -> AgentJob:
    job = (
        db.query(AgentJob)
        .filter(
            AgentJob.id == job_id,
            AgentJob.agent_machine_id == current_agent.id,
        )
        .first()
    )
    if not job:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"key": "backend.errors.agents.jobNotFound"},
        )
    return job


def _reject_final_job(job: AgentJob) -> None:
    if job.status in FINAL_AGENT_JOB_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"key": "backend.errors.agents.jobAlreadyFinished"},
        )


def _job_activity_at(job: AgentJob) -> datetime:
    for value in (job.updated_at, job.started_at, job.claimed_at, job.created_at):
        if value is not None:
            return _as_utc(value)
    return _now_utc()


def _is_terminal_backup_status(status_value: Optional[str]) -> bool:
    return status_value in {
        "completed",
        "completed_with_warnings",
        "failed",
        "cancelled",
    }


# Repository ops that exist only to serve a synchronous, read-only UI request
# (browse/info) or a one-shot repo init. They have no durable record, so once the
# HTTP request that queued them times out there is no receiver left — restarting
# one on reconnect re-runs it for nobody (and, for an extract, re-breaks the agent
# session). Everything NOT listed here is treated as durable and retried:
# backups, maintenance ops (check/prune/compact), and rclone_sync (which owns a
# persistent mirror operation and also runs automatically after backups).
# Allowlist, not blocklist, so an unknown/new job kind defaults to the safe side
# (retry) rather than being silently dropped.
REQUEST_SCOPED_REPOSITORY_JOB_KINDS = frozenset(
    {
        "repository.extract_archive_file",
        "repository.export_archive_tar",
        "repository.list_archive_contents",
        "repository.list_archives",
        "repository.info",
        "repository.init",
        # The consumer is the history index run that registered the relay
        # channel; once it stopped waiting, a rerun streams a whole diff
        # into the drain for nobody and holds the repository meanwhile.
        "repository.diff",
        # The restore preview's dry run and the keyfile download answer
        # the request that queued them, as the reads above.
        "repository.restore_dry_run",
        "repository.key_export",
        # A wipe's deletes: a rerun would start over at archives the first
        # run deleted, fail on the first of them and report none deleted.
        # Failed instead, the wipe that waits reads an unknown count as a
        # partial wipe.
        "repository.delete_archives",
    }
)


# Kinds whose upload is worthless unless a consumer takes it (the agent fails
# the job on a refusal); the others are downloads whose consumer may leave.
DELIVERY_REQUIRED_REPOSITORY_JOB_KINDS = frozenset({"repository.diff"})


def _is_delivery_required_job(job: AgentJob) -> bool:
    if job.job_type != "repository":
        return False
    payload = job.payload if isinstance(job.payload, dict) else {}
    return payload.get("job_kind") in DELIVERY_REQUIRED_REPOSITORY_JOB_KINDS


async def _cancel_unconsumed_delivery(db: Session, job: AgentJob) -> None:
    """Cancel a delivery-required job whose upload found no consumer, so the
    agent ends borg instead of finishing a listing for nobody."""
    from app.services.agent_job_dispatcher import dispatch_agent_cancel_if_connected
    from app.services.repository_executor import (
        abandon_agent_repository_operation_job,
    )

    cancelled = abandon_agent_repository_operation_job(db, job.id)
    if cancelled is not None and cancelled.status == "cancel_requested":
        await dispatch_agent_cancel_if_connected(cancelled)


def _is_request_scoped_repository_job(job: AgentJob) -> bool:
    """True for repository ops whose only receiver is a synchronous request."""
    if job.job_type != "repository":
        return False
    payload = job.payload if isinstance(job.payload, dict) else {}
    return payload.get("job_kind") in REQUEST_SCOPED_REPOSITORY_JOB_KINDS


def _claim_transition_from_read_status(
    job: AgentJob,
    db: Session,
    values: dict[Any, Any],
    *,
    idle_since: Optional[datetime] = None,
) -> bool:
    """Apply `values` only while the job still has the status it was read with.

    A cancel request or a verdict committed after the read is newer than the
    decision made from it; the WHERE guard lets it stand instead of writing
    over it. With `idle_since`, a sign of life since that time stands as well:
    a report only moves `updated_at`, so the status alone would not show it.
    On success the ORM object is refreshed with the values written.
    """
    guards = [AgentJob.id == job.id, AgentJob.status == job.status]
    if idle_since is not None:
        # Naive UTC, the form the column stores (see `utc_now`).
        guards.append(AgentJob.updated_at <= idle_since.replace(tzinfo=None))
    moved = db.query(AgentJob).filter(*guards).update(values, synchronize_session=False)
    if not moved:
        db.expire(job)
        return False
    db.refresh(job)
    return True


def _cancel_if_requested_meanwhile(
    job: AgentJob,
    db: Session,
    *,
    completed_at: datetime,
    stale_cutoff: datetime,
    ignore_age: bool,
) -> None:
    """Settle a cancel request that won against the requeue, by the rule the
    loop applies to a job read as cancel_requested.

    Left alone, the row would hold the repository until the reaper: the
    cancel's own dispatch can miss a session that is only being set up, and
    session heartbeats never come back here. On /heartbeat the age check
    still applies to the refreshed row: a polling agent may have started the
    job after its report was taken, and closing it here would take the
    cancel away from a job that is running.
    """
    if job.status != "cancel_requested":
        return
    if not ignore_age and _job_activity_at(job) > stale_cutoff:
        return
    _cancel_agent_job(job, db, completed_at=completed_at)


# The agent numbers every run's log lines from 0, and a known
# (agent_job_id, sequence) is a duplicate on both log paths. The rows that
# stand in for a requeued job's earlier output sit before the next run's.
REQUEUED_JOB_LOG_SEQUENCE = -1
REQUEUED_JOB_LOG_MESSAGE = (
    "The agent stopped running this job before it finished, so it was "
    "queued again. The lines below are from the new attempt."
)


def _kept_prune_lines(job: AgentJob, db: Session) -> list[tuple[Any, ...]]:
    """The lines in which a prune reported an archive removed, as
    (stream, message, created_at, received_at) per row that has any.

    Borg 1 commits a prune at checkpoints too, so archives a stopped run
    named may be gone, and the next run will not name them again. The
    completion marks the backup jobs of the archives the stored log names."""
    payload = job.payload if isinstance(job.payload, dict) else {}
    if payload.get("job_kind") != "repository.prune":
        return []
    from app.services.job_history_retention import archive_names_from_prune_output

    kept = []
    for row in (
        db.query(AgentJobLog)
        .filter(AgentJobLog.agent_job_id == job.id)
        .order_by(AgentJobLog.sequence.asc(), AgentJobLog.id.asc())
    ):
        lines = [
            line
            for line in row.message.splitlines()
            if archive_names_from_prune_output(line)
        ]
        if lines:
            kept.append((row.stream, "\n".join(lines), row.created_at, row.received_at))
    return kept


def _reset_requeued_agent_job_log(job: AgentJob, db: Session, *, now: datetime) -> None:
    """Drop the stored lines of a run that will not report, so the next run's
    lines are not taken for duplicates of them (#1378).

    Its transcript would also be read as the next run's: the operation log is
    collected from these rows at completion, and compact takes statistics
    from it. A prune's lines naming removed archives stay, ahead of a note
    that the job was queued again. A job that logged nothing gets no note."""
    kept = _kept_prune_lines(job, db)
    removed = (
        db.query(AgentJobLog)
        .filter(AgentJobLog.agent_job_id == job.id)
        .delete(synchronize_session=False)
    )
    if not removed:
        return
    for offset, (stream, message, created_at, received_at) in enumerate(kept):
        db.add(
            AgentJobLog(
                agent_job_id=job.id,
                sequence=REQUEUED_JOB_LOG_SEQUENCE - len(kept) + offset,
                stream=stream,
                message=message,
                created_at=created_at,
                received_at=received_at,
            )
        )
    db.add(
        AgentJobLog(
            agent_job_id=job.id,
            sequence=REQUEUED_JOB_LOG_SEQUENCE,
            stream="stdout",
            message=REQUEUED_JOB_LOG_MESSAGE,
            created_at=now,
            received_at=now,
        )
    )


def _requeue_stale_agent_jobs(
    db: Session,
    current_agent: AgentMachine,
    *,
    now: datetime,
    running_job_ids: list[int],
    at_hello: bool = False,
    running_job_ids_complete: bool = False,
) -> None:
    running_ids = set(running_job_ids)
    stale_cutoff = now - STALE_AGENT_JOB_REQUEUE_AFTER
    jobs = (
        db.query(AgentJob)
        .filter(
            AgentJob.agent_machine_id == current_agent.id,
            AgentJob.status.in_(("claimed", "running", "cancel_requested")),
        )
        .all()
    )
    for job in jobs:
        if job.id in running_ids:
            continue

        payload = job.payload if isinstance(job.payload, dict) else {}
        env = payload.get("env") if isinstance(payload.get("env"), dict) else {}
        restore_hook = job.job_type == SCRIPT_AGENT_JOB_TYPE and env.get(
            "BORG_UI_HOOK_TYPE"
        ) in ("pre-restore", "post-restore")
        operation_payload = payload.get("operation")
        maintenance_link = (
            operation_payload.get("maintenance_job")
            if isinstance(operation_payload, dict)
            else None
        )
        restore_extract = (
            job.job_type == "repository"
            and payload.get("job_kind") == "repository.restore"
            and isinstance(maintenance_link, dict)
            and maintenance_link.get("kind") == "restore"
            and maintenance_link.get("table") == Operation.__tablename__
        )
        if (
            restore_hook
            and payload.get("restore_dispatch_phase") == "claimed"
            and job.started_at is None
            and job.status in ("claimed", "cancel_requested")
        ):
            # The dispatcher commits "sending" under the socket lock before
            # its first write. A claim left in "claimed" after a crash was
            # never delivered, even when this replacement process cannot
            # inventory the old worker. Match the phase and attempt so a
            # concurrent writer cannot turn a possibly sent job into a retry.
            queued_payload = dict(payload)
            queued_payload.pop("restore_dispatch_phase", None)
            queued_payload.pop("restore_session_attempt_required", None)
            queued_payload.pop("restore_hook_keepalive", None)
            values = (
                {AgentJob.updated_at: now}
                if job.status == "cancel_requested"
                else {
                    AgentJob.status: "queued",
                    AgentJob.claimed_at: None,
                    AgentJob.payload: queued_payload,
                    AgentJob.updated_at: now,
                }
            )
            unsent = (
                db.query(AgentJob)
                .filter(
                    AgentJob.id == job.id,
                    AgentJob.status == job.status,
                    AgentJob.claimed_at == job.claimed_at,
                    AgentJob.payload["restore_dispatch_phase"].as_string() == "claimed",
                )
                .update(values, synchronize_session=False)
            )
            if not unsent:
                db.expire(job)
                continue
            db.refresh(job)
            if job.status == "cancel_requested":
                _cancel_agent_job(job, db, completed_at=now)
            continue
        if (
            restore_hook
            or restore_extract
            or db.query(ScriptExecution.id)
            .filter(
                ScriptExecution.agent_job_id == job.id,
                ScriptExecution.hook_type.in_(("pre-restore", "post-restore")),
            )
            .first()
        ):
            # A current process's inventory says nothing about a previous
            # process's script or extract. Only the owning worker's report
            # establishes that it stopped; requeueing can run it twice.
            continue

        undelivered = job.status == "claimed" and job.started_at is None
        # A complete hello's running_job_ids is authoritative: a job absent
        # from it is running nowhere, however recently it was claimed or
        # started, and must not hold the repository until the reaper. A hello
        # from an agent too old to list its jobs always carries an empty
        # list, so there only an undelivered job and a cancel request skip
        # the window, as before.
        skip_age_check = at_hello and (
            running_job_ids_complete or undelivered or job.status == "cancel_requested"
        )
        if not skip_age_check and _job_activity_at(job) > stale_cutoff:
            continue
        idle_since = None if skip_age_check else stale_cutoff

        if job.status == "cancel_requested":
            # Someone asked this job to stop and the agent no longer runs
            # it: the cancel is done, the backup or operation it carries
            # included. Queueing it again would run the work (a prune, an
            # archive delete) after it was cancelled. The guard holds the row
            # for the cancel, unless a report showed the job does run.
            if _claim_transition_from_read_status(
                job, db, {AgentJob.updated_at: now}, idle_since=idle_since
            ):
                _cancel_agent_job(job, db, completed_at=now)
            continue

        if _is_request_scoped_repository_job(job):
            # No client is waiting for the result any more — fail terminally
            # instead of restarting a job whose receiver is gone.
            if not _claim_transition_from_read_status(
                job,
                db,
                {
                    AgentJob.status: "failed",
                    AgentJob.completed_at: now,
                    AgentJob.updated_at: now,
                    AgentJob.error_message: (
                        "Agent session lost before delivery; request-scoped "
                        "repository operation failed (no client is waiting "
                        "for the result)."
                    ),
                },
                idle_since=idle_since,
            ):
                _cancel_if_requested_meanwhile(
                    job,
                    db,
                    completed_at=now,
                    stale_cutoff=stale_cutoff,
                    ignore_age=at_hello,
                )
            continue

        if not _claim_transition_from_read_status(
            job,
            db,
            {
                AgentJob.status: "queued",
                AgentJob.claimed_at: None,
                AgentJob.started_at: None,
                AgentJob.updated_at: now,
            },
            idle_since=idle_since,
        ):
            _cancel_if_requested_meanwhile(
                job,
                db,
                completed_at=now,
                stale_cutoff=stale_cutoff,
                ignore_age=at_hello,
            )
            continue

        _reset_requeued_agent_job_log(job, db, now=now)
        backup_job = _get_linked_backup_job(job, db)
        if backup_job and not _is_terminal_backup_status(backup_job.status):
            backup_job.status = "pending"
            backup_job.error_message = None


def _normalize_agent_timestamp(value: Optional[datetime]) -> datetime:
    if value is None:
        return _now_utc()
    return _as_utc(value)


def _get_linked_backup_job(job: AgentJob, db: Session) -> Any:
    if not job.operation_id:
        return None
    operation = db.get(Operation, job.operation_id)
    return BackupJobFacade(db, operation) if operation is not None else None


def _collect_agent_logs(job: AgentJob, db: Session) -> str:
    logs = (
        db.query(AgentJobLog)
        .filter(AgentJobLog.agent_job_id == job.id)
        .order_by(AgentJobLog.sequence.asc(), AgentJobLog.id.asc())
        .all()
    )
    return "\n".join(log.message for log in logs)


# The statistics block as `parse_compact_stats` produces it: the counts
# (non-negative integers below MAX_COUNT), the factors (ratios, bounded)
# and the precision label. A report from an agent is stored, served and, for the
# size, acted on as it is, so only these fields in these shapes are taken.
_COMPACT_STATS_COUNTS = (
    "archive_count",
    "source_size",
    "source_files",
    "deduplicated_size",
    "repository_size",
    "object_count",
    "compaction_saved",
)
_COMPACT_STATS_FACTORS = ("deduplication_factor", "compression_factor")


def _compact_stats(
    agent_job: AgentJob, repository: Repository, logs: str
) -> Optional[dict]:
    """The statistics of a Borg 2 compact the agent just completed: the
    ones its completion report carries (an agent from release 0.1.4 parses
    its own `compact --stats` output into `result["stats"]`), else the ones
    the tail of the collected transcript yields, else None. Borg 1 compact
    prints no statistics, so a report carrying some for a Borg 1 repository
    is not believed. The transcript is the fallback for an agent that ran
    `--stats` but reported nothing: its last lines and its completion travel
    on different paths, so the tail may still be in flight, and then this
    compact records no statistics, which is logged."""
    if not is_borg2(repository):
        return None
    result = agent_job.result if isinstance(agent_job.result, dict) else {}
    stats = _reported_compact_stats(result.get("stats"))
    if stats is None:
        stats = parse_compact_stats(logs.splitlines()[-TAIL_LINES:])
    if stats is None:
        # The size this compact was asked for is missing. At completion the
        # cases (an agent that predates the flag or the report, last lines
        # still in flight, a Borg release that no longer prints them) look
        # the same, so this is information, not a warning; `ran_stats`
        # (the report names the command) narrows it for a reader.
        command = result.get("command")
        ran_stats = isinstance(command, list) and "--stats" in command
        (logger.info if ran_stats else logger.debug)(
            "Agent compact reported no statistics",
            agent_job_id=agent_job.id,
            repository_id=repository.id,
            ran_stats=ran_stats,
        )
    return stats


def _reported_compact_stats(value) -> Optional[dict]:
    """`value` reduced to the known statistics fields in their shapes, or
    None when it is not a statistics block (no usable `repository_size`)."""
    if not isinstance(value, dict):
        return None
    stats: dict = {}
    for name in _COMPACT_STATS_COUNTS:
        field = value.get(name)
        if _is_count(field):
            stats[name] = field
    for name in _COMPACT_STATS_FACTORS:
        field = value.get(name)
        if _is_factor(field):
            stats[name] = float(field)
    if value.get("size_precision") in (PRECISION_EXACT, PRECISION_ROUNDED):
        stats["size_precision"] = value["size_precision"]
    if "repository_size" not in stats:
        return None
    return stats


# The final counters of a backup's archive (`archive.stats` of
# `borg create --json`) as an agent from release 0.1.9 reports them with the
# completion, with the column each one lands in.
_ARCHIVE_STATS_COLUMNS = {
    "original_size": AgentJob.original_size,
    "compressed_size": AgentJob.compressed_size,
    "deduplicated_size": AgentJob.deduplicated_size,
    "nfiles": AgentJob.nfiles,
}
# `nfiles` is a 32-bit column
_MAX_NFILES = 2**31


def _reported_archive_stats(result) -> dict:
    """The final archive counters a completion report carries, by column;
    empty when it carries none (an older agent) and without a field Borg
    did not report (Borg 2 has no compressed or deduplicated size here), so
    the last progress report's figure stands for those."""
    value = result.get("archive_stats") if isinstance(result, dict) else None
    if not isinstance(value, dict):
        return {}
    return {
        column: value[name]
        for name, column in _ARCHIVE_STATS_COLUMNS.items()
        if _is_count(value.get(name))
        and (name != "nfiles" or value[name] < _MAX_NFILES)
    }


def _is_count(value) -> bool:
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and 0 <= value < MAX_COUNT
    )


# Borg prints the factors (ratios) with two decimals; a figure beyond this
# did not come from Borg.
_MAX_FACTOR = 1e9


def _is_factor(value) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        # bounded before any float conversion: `math.isfinite` itself
        # refuses an integer too large for a float
        return 0 <= value < _MAX_FACTOR
    return (
        isinstance(value, float) and math.isfinite(value) and 0 <= value < _MAX_FACTOR
    )


def _is_finite_number(value) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _sync_backup_progress(agent_job: AgentJob, backup_job) -> None:
    for field_name in (
        "current_file",
        "original_size",
        "compressed_size",
        "deduplicated_size",
        "nfiles",
        "backup_speed",
        "total_expected_size",
        "estimated_time_remaining",
    ):
        setattr(backup_job, field_name, getattr(agent_job, field_name))
    # borg create reports no proportion, so a backup has a percentage only
    # against a source total; without one, a percentage the agent reported
    # belongs to a step inside create (the cache sync), not to the backup.
    backup_job.progress_percent = (
        agent_job.progress_percent if agent_job.total_expected_size else None
    )


def _sync_running_backup_progress(agent_job: AgentJob, backup_job) -> None:
    """A progress report on a backup: `running` and the figures, unless the
    operation already carries a verdict, as for the maintenance jobs
    (`_sync_repository_operation_progress`, #1366). The backup executor
    reads the operation once the agent job is final and fails a backup it
    finds `running` with "backup returned no result" (#1404)."""
    if backup_job.operation.status in TERMINAL_STATUSES:
        return
    backup_job.status = "running"
    _sync_backup_progress(agent_job, backup_job)


def _claim_progress_write(job: AgentJob, db: Session) -> bool:
    """Guarded write, ahead of every other write of a progress report. The
    outcome travels apart from the report (REST /complete, recorded in a
    worker thread with its own session), so it may have been committed since
    this handler loaded the job. As in `_claim_terminal_transition`, the
    WHERE guard decides on the row, not on this copy: a job that is final by
    now keeps its outcome, the final archive counters included, and the
    report writes nothing. A job still active stays locked until the report
    commits, so a completion recorded meanwhile lands after it (#1404). The
    copy is refreshed under that lock: a report passes on to the linked job
    what the row holds, also counters another report wrote since the read."""
    claimed = (
        db.query(AgentJob)
        .filter(
            AgentJob.id == job.id,
            AgentJob.status.notin_(FINAL_AGENT_JOB_STATUSES),
        )
        .update({AgentJob.updated_at: _now_utc()}, synchronize_session=False)
    )
    if not claimed:
        db.expire(job)
        return False
    db.refresh(job)
    return True


def _finish_linked_backup_job(
    agent_job: AgentJob,
    db: Session,
    *,
    status_value: str,
    completed_at: datetime,
    error_message: Optional[str] = None,
) -> None:
    backup_job = _get_linked_backup_job(agent_job, db)
    if not backup_job:
        return

    backup_job.status = status_value
    backup_job.completed_at = completed_at
    backup_job.error_message = error_message
    backup_job.logs = _collect_agent_logs(agent_job, db)
    _sync_backup_progress(agent_job, backup_job)
    if status_value in ("completed", "completed_with_warnings"):
        backup_job.progress = 100
        backup_job.progress_percent = 100.0
        archive_name = (agent_job.result or {}).get("archive_name")
        if archive_name:
            backup_job.archive_name = archive_name
        archive_id = (agent_job.result or {}).get("archive_id")
        if isinstance(archive_id, str) and archive_id:
            backup_job.archive_id = archive_id

        repository = None
        if backup_job.repository_id:
            repository = db.get(Repository, backup_job.repository_id)
        if repository is None:
            repository = (
                db.query(Repository)
                .filter(Repository.path == backup_job.repository)
                .first()
            )
        if repository:
            repository.updated_at = _now_utc()
            from app.services.operations.runner import operation_runner

            if (
                is_backup_operation(backup_job)
                and backup_job.id in operation_runner.running_tasks
            ):
                # The executor is waiting on this agent job and the runner
                # enqueues the chain when it returns (spec 7.4).
                return
            repository_name = repository.name
            # archive_sync derives last_backup from the listing; the caller
            # commits, and the runner polls for the new rows. The attempt
            # runs in a savepoint: a failed flush inside enqueue would
            # otherwise leave the session needing a rollback, and a plain
            # rollback here would discard the terminal state the caller has
            # pending. Only the enqueue is undone.
            try:
                with db.begin_nested():
                    enqueue_backup_followups(
                        db,
                        repository.id,
                        scheduled_job_id=backup_job.scheduled_job_id,
                        backup_plan_run_id=backup_job.backup_plan_run_id,
                        commit=False,
                    )
            except Exception as exc:
                logger.warning(
                    "Failed to enqueue index follow-ups",
                    repository=repository_name,
                    error=str(exc),
                )


def _get_repository_operation_job(agent_job: AgentJob, db: Session) -> Any | None:
    """The maintenance job this agent job reports on, resolved from the
    payload it carries (see `resolve_agent_maintenance_job`)."""
    return resolve_agent_maintenance_job(
        db, agent_job.payload, kinds=REPOSITORY_OPERATION_JOB_KINDS
    )


def _maintenance_kind(operation_job: Any) -> Optional[str]:
    """The kind of a maintenance row, which its facade knows."""
    return getattr(operation_job, "kind", None)


def _sync_repository_operation_progress(agent_job: AgentJob, db: Session) -> None:
    operation_job = _get_repository_operation_job(agent_job, db)
    if not operation_job:
        return
    # The completion is recorded in a worker thread with its own session
    # (`_record_job_completion`), and the agent's last frames often arrive
    # while it runs. A report that read the job as active before that commit
    # can read the operation after it: the operation already carries the
    # verdict, and `running` would reopen it (#1366).
    if operation_job.operation.status in TERMINAL_STATUSES:
        return
    if getattr(operation_job, "started_at", None) is None:
        operation_job.started_at = agent_job.started_at or _now_utc()
    operation_job.status = "running"
    if hasattr(operation_job, "progress"):
        operation_job.progress = int(agent_job.progress_percent or 0)
    if hasattr(operation_job, "progress_message") and agent_job.current_file:
        operation_job.progress_message = agent_job.current_file


def _finish_linked_repository_operation_job(
    agent_job: AgentJob,
    db: Session,
    *,
    status_value: str,
    completed_at: datetime,
    error_message: Optional[str] = None,
) -> None:
    operation_job = _get_repository_operation_job(agent_job, db)
    if not operation_job:
        return

    operation_job.status = status_value
    if getattr(operation_job, "started_at", None) is None:
        operation_job.started_at = agent_job.started_at or completed_at
    operation_job.completed_at = completed_at
    operation_job.error_message = error_message
    logs = _collect_agent_logs(agent_job, db)
    operation_job.logs = logs
    operation_job.has_logs = bool(logs)
    if status_value in ("completed", "completed_with_warnings") and hasattr(
        operation_job, "progress"
    ):
        operation_job.progress = 100

    repository = (
        db.query(Repository)
        .filter(Repository.id == operation_job.repository_id)
        .first()
    )
    kind = _maintenance_kind(operation_job)
    if repository and status_value in ("completed", "completed_with_warnings"):
        if kind == "check":
            repository.last_check = completed_at
        elif kind == "compact":
            repository.last_compact = completed_at
            apply_compact_stats(
                operation_job, repository, _compact_stats(agent_job, repository, logs)
            )
        repository.updated_at = _now_utc()

    # Archives that no longer exist are recorded on their backup jobs - the
    # same mark the server-side prune/delete paths set. The rows stay.
    if status_value in ("completed", "completed_with_warnings"):
        from app.services.job_history_retention import (
            archive_names_from_prune_output,
            mark_jobs_of_pruned_archives,
        )

        if kind == "prune":
            mark_jobs_of_pruned_archives(
                db,
                operation_job.repository_id,
                archive_names_from_prune_output(operation_job.logs or ""),
                created_before=agent_job.claimed_at,
                pruned_at=completed_at,
            )
        elif kind == "delete_archive" and getattr(operation_job, "archive_name", None):
            mark_jobs_of_pruned_archives(
                db,
                operation_job.repository_id,
                {operation_job.archive_name},
                created_before=agent_job.claimed_at,
                pruned_at=completed_at,
            )


def _names_repository_operation(payload: Any) -> bool:
    """Whether an agent job's payload names a maintenance kind this module
    completes (`REPOSITORY_OPERATION_JOB_KINDS`). Read from the payload
    alone, for the log paths: they call it for every line, and a backup or
    restore job's lines can never reach a maintenance operation."""
    operation = payload.get("operation") if isinstance(payload, dict) else None
    maintenance = (
        operation.get("maintenance_job") if isinstance(operation, dict) else None
    )
    kind = maintenance.get("kind") if isinstance(maintenance, dict) else None
    return kind in REPOSITORY_OPERATION_JOB_KINDS


def _complete_finished_operation_log(
    db: Session, agent_job_id: int, sequence: int, message: str, *, payload: Any
) -> None:
    """Add a log line that arrived after its agent job finished to the linked
    maintenance operation's log file.

    The agent sends log lines over its session and the outcome over REST, so
    lines often land after `_finish_linked_repository_operation_job` wrote
    the file from the rows present then. Called once the new line is
    committed. That commit also updates the job row, so it waits for a
    completion in flight: a job still active here is completed later, from a
    snapshot that has this line. A line after all others is appended; one
    that arrived out of order rewrites the file from all rows.

    `payload` is the job's, read by the caller before its commit (which
    expires the row): a job that names no maintenance kind returns here
    without a query."""
    if not _names_repository_operation(payload):
        return
    try:
        status_value = (
            db.query(AgentJob.status).filter(AgentJob.id == agent_job_id).scalar()
        )
        if status_value not in FINAL_AGENT_JOB_STATUSES:
            return
        job = db.get(AgentJob, agent_job_id)
        if job is None or lock_failure_was_deferred(job):
            # The row was left for another attempt (#1056): its log is that
            # attempt's, and this job's lines must not replace it.
            return
        operation_job = _get_repository_operation_job(job, db)
        path = getattr(operation_job, "log_file_path", None)
        if not path:
            return
        out_of_order = (
            db.query(AgentJobLog.id)
            .filter(
                AgentJobLog.agent_job_id == agent_job_id,
                AgentJobLog.sequence > sequence,
            )
            .first()
        )
        if out_of_order is None:
            try:
                # never O_CREAT: a file log retention removed stays removed
                fd = os.open(path, os.O_WRONLY | os.O_APPEND)
            except FileNotFoundError:
                return
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(("\n" if os.fstat(fd).st_size else "") + message)
            return
        if not os.path.exists(path):
            return
        text = _collect_agent_logs(job, db)
        tmp_path = f"{path}.tmp"
        try:
            with open(tmp_path, "w", encoding="utf-8") as handle:
                handle.write(text)
            os.replace(tmp_path, path)
        except OSError:
            try:
                os.remove(tmp_path)
            except OSError:
                pass
            raise
        # Log retention forgets the path, commits, then unlinks the file. If
        # it did so meanwhile, the rename brought the file back: remove it.
        db.rollback()
        named = db.query(Operation.id).filter(Operation.log_file_path == path).first()
        if named is None:
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
    except Exception as exc:
        # best effort: the line is stored; a failure here must not fail the
        # upload or end the agent's session
        logger.warning(
            "Failed to complete agent operation log",
            agent_job_id=agent_job_id,
            error=str(exc),
        )
    finally:
        # The session socket keeps its session open; end this read
        # transaction so its connection goes back to the pool.
        db.rollback()


def _get_agent_token_from_websocket(websocket: WebSocket) -> Optional[str]:
    auth_header = websocket.headers.get(AGENT_AUTH_HEADER)
    if not auth_header or not auth_header.startswith("Bearer "):
        return None
    return auth_header.split(" ", 1)[1].strip()


def _mark_agent_job_claimed(job: AgentJob, db: Session) -> bool:
    """Take the job off the queue, on either transport. Conditional on
    `queued`: a cancel that took the job off the queue after it was read wins,
    as does a claim on the other transport, whose claim time names the run.
    True when this call made the move; the caller commits."""
    if job.status != "queued":
        # The usual acknowledgement: the dispatch claimed the job before it
        # sent it. Even an UPDATE that matches no row waits for SQLite's write
        # lock.
        return False
    now = _now_utc()
    claimed = (
        db.query(AgentJob)
        .filter(AgentJob.id == job.id, AgentJob.status == "queued")
        .update(
            {
                AgentJob.status: "claimed",
                AgentJob.claimed_at: now,
                AgentJob.updated_at: now,
            },
            synchronize_session=False,
        )
    )
    return bool(claimed)


def _mark_agent_job_started(
    job: AgentJob, db: Session, *, started_at: Optional[datetime] = None
) -> Any:
    """Returns the linked backup job when this start report is its first one,
    so the caller can send the backup-start notification exactly once (a
    requeued job that reconnects does not notify again)."""
    if job.status in FINAL_AGENT_JOB_STATUSES:
        return None
    # Guarded write, ahead of every other write: the outcome travels apart
    # from this report (REST /complete, recorded in a worker thread with its
    # own session), so it may have been committed since this handler loaded
    # the job. As in _claim_terminal_transition, the WHERE guard decides on
    # the row, not on this copy: a job that is final by now stays final and
    # this report writes nothing else, and a cancel request committed
    # meanwhile is kept. The job row is locked before the linked operation's,
    # the order the completion takes as well.
    moved = (
        db.query(AgentJob)
        .filter(
            AgentJob.id == job.id,
            AgentJob.status.notin_(FINAL_AGENT_JOB_STATUSES),
        )
        .update(
            {
                AgentJob.status: case(
                    (AgentJob.status == "cancel_requested", AgentJob.status),
                    else_="running",
                )
            },
            synchronize_session=False,
        )
    )
    if not moved:
        db.expire(job)
        return None
    # Read back under that lock, not from this copy: a dispatch or another
    # report may have written since the job was loaded, and the claim time
    # names the agent's run.
    db.expire(job)
    now = _now_utc()
    if job.claimed_at is None:
        job.claimed_at = now
    started = _normalize_agent_timestamp(started_at)
    if job.started_at is None:
        job.started_at = started
    # Guarded write: the first start report claims the marker even against a
    # concurrent report on the other transport, so exactly one report triggers
    # the backup-start notification. The guard lives on the agent job because
    # a backup operation already has started_at, written by the runner at
    # dispatch, so a NULL test on the backup row could never fire; and it uses
    # its own column rather than started_at because a requeue clears that one,
    # which would let a reconnect notify a second time.
    first_start = (
        db.query(AgentJob)
        .filter(AgentJob.id == job.id, AgentJob.start_notified_at.is_(None))
        .update({AgentJob.start_notified_at: started}, synchronize_session=False)
    )
    db.expire(job, ["start_notified_at"])
    newly_started_backup_job = None
    backup_job = _get_linked_backup_job(job, db)
    if backup_job:
        if first_start:
            backup_job.started_at = job.started_at
            newly_started_backup_job = backup_job
        backup_job.status = "running"
    else:
        _sync_repository_operation_progress(job, db)
    job.updated_at = now
    return newly_started_backup_job


def _apply_agent_job_progress(
    job: AgentJob, db: Session, progress: dict[str, Any]
) -> None:
    if job.status in FINAL_AGENT_JOB_STATUSES:
        return
    if not _claim_progress_write(job, db):
        return
    percent = progress.get("progress_percent")
    if percent is not None and not _is_finite_number(percent):
        # infinity or NaN cannot be stored or served as a percentage
        progress = {k: v for k, v in progress.items() if k != "progress_percent"}
    for field_name, value in progress.items():
        if hasattr(job, field_name):
            setattr(job, field_name, value)
    if progress:
        # a keepalive carries no fields and keeps the last snapshot
        job.progress = progress
    backup_job = _get_linked_backup_job(job, db)
    if backup_job:
        _sync_running_backup_progress(job, backup_job)
    else:
        _sync_repository_operation_progress(job, db)
    job.updated_at = _now_utc()


def _append_agent_job_log(
    job: AgentJob,
    db: Session,
    *,
    sequence: int,
    stream: str,
    message: str,
    created_at: Optional[datetime] = None,
) -> bool:
    existing_log = (
        db.query(AgentJobLog)
        .filter(
            AgentJobLog.agent_job_id == job.id,
            AgentJobLog.sequence == sequence,
        )
        .first()
    )
    if existing_log:
        return False
    db.add(
        AgentJobLog(
            agent_job_id=job.id,
            sequence=sequence,
            stream=stream,
            message=message,
            created_at=_normalize_agent_timestamp(created_at),
            received_at=_now_utc(),
        )
    )
    job.updated_at = _now_utc()
    return True


def _is_superseded_attempt(job: AgentJob, attempt: Any) -> bool:
    """Whether a line the agent sent for `attempt` is from a run of the job
    that has been given up: the job was requeued (and maybe dispatched
    again) since. The agent numbers every run's lines from 0, so such a line
    would be stored as the current run's and push that run's own line out as
    a duplicate (#1383). A line without an attempt (an agent before 0.1.21)
    is taken as before."""
    if not isinstance(attempt, int) or isinstance(attempt, bool):
        return False
    return agent_job_attempt(job) != attempt


def _restore_cancel_attempt_matches(job: AgentJob, attempt: Any) -> bool:
    payload = job.payload if isinstance(job.payload, dict) else {}
    if payload.get("restore_session_attempt_required") is not True:
        return True
    return type(attempt) is int and agent_job_attempt(job) == attempt


def _reported_running_job_ids(message: dict[str, Any]) -> Optional[list[int]]:
    """The running_job_ids of a session heartbeat (agent 0.1.21 on), or None
    when the heartbeat has none or a malformed one: such a list proves
    nothing about what the process runs."""
    running = message.get("running_job_ids")
    if not isinstance(running, list):
        return None
    if not all(
        isinstance(job_id, int) and not isinstance(job_id, bool) for job_id in running
    ):
        return None
    return running


def _is_restore_extract(job: AgentJob) -> bool:
    payload = job.payload if isinstance(job.payload, dict) else {}
    operation = payload.get("operation")
    maintenance = (
        operation.get("maintenance_job") if isinstance(operation, dict) else None
    )
    return (
        job.job_type == "repository"
        and payload.get("job_kind") == "repository.restore"
        and isinstance(maintenance, dict)
        and maintenance.get("kind") == "restore"
        and maintenance.get("table") == Operation.__tablename__
    )


def _recoverable_reaped_restore(job: AgentJob, db: Session) -> bool:
    """An old server's reap is not an agent verdict for a restore job."""
    message = job.error_message or ""
    if (
        job.status != "failed"
        or not message.startswith("Reaped by server:")
        or "never delivered" in message
        or job.result is not None
    ):
        return False
    if _is_restore_hook(job) or _is_restore_extract(job):
        return True
    return bool(
        db.query(ScriptExecution.id)
        .filter(
            ScriptExecution.agent_job_id == job.id,
            ScriptExecution.hook_type.in_(("pre-restore", "post-restore")),
        )
        .first()
    )


def _claim_terminal_transition(
    job: AgentJob, db: Session, values: dict[Any, Any]
) -> bool:
    """Atomically flip the job into a terminal state while it is still active.

    A concurrent report on the other transport (or the reaper's worker thread)
    may have finalized the job between this handler's load and its write; the
    WHERE guard makes exactly one writer win, so linked records are finalized
    and notifications dispatched exactly once, and a loser cannot overwrite
    the winner's terminal state. On success the ORM object is refreshed so the
    caller works with the values it just claimed.
    """
    for _ in range(2):
        recoverable_reap = _recoverable_reaped_restore(job, db)
        claimable = AgentJob.status.notin_(FINAL_AGENT_JOB_STATUSES)
        if recoverable_reap:
            # Match the exact server verdict this request read. A concurrent
            # agent report (or recovery reopening) wins before linked writes.
            claimable = or_(
                claimable,
                (AgentJob.status == "failed")
                & (AgentJob.error_message == job.error_message)
                & AgentJob.result.is_(None),
            )
        claimed = (
            db.query(AgentJob)
            .filter(AgentJob.id == job.id, claimable)
            .update(values, synchronize_session=False)
        )
        if claimed:
            db.refresh(job)
            if recoverable_reap and _is_restore_extract(job):
                # The agent report can win before recovery sees the reap.
                # Persist the outstanding operation verdict in this same
                # transaction, so the next restart still applies it.
                job.payload = {
                    **(job.payload if isinstance(job.payload, dict) else {}),
                    "restore_extract_waiting_for_stop": True,
                }
            return True
        # A reaper may have committed between the handler's read and this
        # conditional write. In that one case, retry with its exact marker.
        db.expire(job)
        if recoverable_reap or not _recoverable_reaped_restore(job, db):
            return False
    return False


def _complete_agent_job(
    job: AgentJob,
    db: Session,
    *,
    result: dict[str, Any],
    completed_at: Optional[datetime] = None,
) -> bool:
    """Returns True when this report moved the job into a terminal state, so
    the caller notifies exactly once even if the report is redelivered."""
    if job.status in FINAL_AGENT_JOB_STATUSES and not _recoverable_reaped_restore(
        job, db
    ):
        return False
    return_code = result.get("return_code") if isinstance(result, dict) else None
    if return_code is not None and (
        not isinstance(return_code, int) or isinstance(return_code, bool)
    ):
        # A completion report is only trusted with a well-formed exit code.
        # Anything else fails closed instead of being recorded as success.
        return _fail_agent_job(
            job,
            db,
            error_message=f"agent reported a malformed return code: {return_code!r}",
            completed_at=completed_at,
        )
    # A script's return code is the hook's, not Borg's: the job completes
    # with the report intact (stdout/stderr included) and the hook caller
    # reads the code by the agent-script contract (0 / 1 warning / >1).
    borg_exit_code = job.job_type != SCRIPT_AGENT_JOB_TYPE
    warning = borg_exit_code and is_borg_warning_exit_code(return_code)
    if (
        borg_exit_code
        and isinstance(return_code, int)
        and return_code != 0
        and not warning
    ):
        # A completion report carrying an explicit borg *error* code is a
        # failure, no matter which transport delivered it - the server is
        # authoritative over the classification.
        return _fail_agent_job(
            job,
            db,
            error_message=f"borg exited with code {return_code}",
            return_code=return_code,
            completed_at=completed_at,
        )

    completed = _normalize_agent_timestamp(completed_at)
    status_value = "completed_with_warnings" if warning else "completed"
    warning_message = (
        json.dumps(
            {
                "key": "backend.errors.service.jobCompletedWithWarning",
                "params": {"exitCode": return_code},
            }
        )
        if warning
        else None
    )
    if not _claim_terminal_transition(
        job,
        db,
        {
            AgentJob.status: status_value,
            AgentJob.completed_at: completed,
            AgentJob.result: result,
            AgentJob.error_message: warning_message,
            AgentJob.updated_at: _now_utc(),
            # Progress travels apart from the outcome and is refused once
            # the job is final, so the outcome's counters are the final ones.
            **_reported_archive_stats(result),
        },
    ):
        return False
    _finish_linked_backup_job(
        job,
        db,
        status_value=status_value,
        completed_at=completed,
        error_message=json.dumps(
            {
                "key": "backend.errors.service.backupCompletedWithWarning",
                "params": {"exitCode": return_code},
            }
        )
        if warning
        else None,
    )
    _finish_linked_repository_operation_job(
        job,
        db,
        status_value=status_value,
        completed_at=completed,
        error_message=warning_message,
    )
    return True


def _fail_agent_job(
    job: AgentJob,
    db: Session,
    *,
    error_message: str,
    return_code: Optional[int] = None,
    completed_at: Optional[datetime] = None,
    stderr_tail: Optional[str] = None,
    failure_kind: Optional[str] = None,
    deleted_archives: Optional[int] = None,
) -> bool:
    """Returns True when this report moved the job into a terminal state."""
    from app.services.repository_executor import (
        LOCK_FAILURE_DEFERRED_KEY,
        _agent_job_failure_message,
        agent_failure_result,
    )

    if job.status in FINAL_AGENT_JOB_STATUSES and not _recoverable_reaped_restore(
        job, db
    ):
        return False
    completed = _normalize_agent_timestamp(completed_at)
    result = agent_failure_result(
        return_code,
        stderr_tail=stderr_tail,
        failure_kind=failure_kind,
        deleted_archives=deleted_archives,
    )
    # Decided once, here, and kept in the result: the row's deferral count
    # moves on with the runner, so a later reader (a late log line) must
    # not ask again.
    deferred = _lock_failure_is_deferred(
        SimpleNamespace(id=job.id, payload=job.payload, result=result), db
    )
    if deferred:
        result[LOCK_FAILURE_DEFERRED_KEY] = True
    if not _claim_terminal_transition(
        job,
        db,
        {
            AgentJob.status: "failed",
            AgentJob.completed_at: completed,
            AgentJob.error_message: error_message,
            AgentJob.result: result,
            AgentJob.updated_at: _now_utc(),
        },
    ):
        return False
    if deferred:
        # The caller's wait ends on this failure and raises it as a
        # deferral; the maintenance row stays open for the next attempt
        # instead of being closed as failed here.
        return True
    # The linked rows (and their notifications) carry Borg's reason from
    # the report; the agent job keeps the message as the agent sent it.
    linked_message = _agent_job_failure_message(db, job) or error_message
    _finish_linked_backup_job(
        job,
        db,
        status_value="failed",
        completed_at=completed,
        error_message=linked_message,
    )
    _finish_linked_repository_operation_job(
        job,
        db,
        status_value="failed",
        completed_at=completed,
        error_message=linked_message,
    )
    return True


def _is_scoped_prune(job: AgentJob) -> bool:
    operation = (job.payload or {}).get("operation") or {}
    return isinstance(operation, dict) and bool(operation.get("match_archives"))


def _refuse_unsupported_scoped_prune(
    job: AgentJob, capabilities: Optional[list], db: Session
) -> bool:
    """Fail a plan-scoped prune whose agent no longer advertises the archive
    filter, and say so. The router checks when it queues the job, but an
    agent reinstalled at an older version would ignore the filter and prune
    the whole repository (issue #1549). Called wherever a queued job reaches
    an agent: the shared session dispatcher. Poll and claim never hand one
    out (see `poll_jobs`)."""
    from app.services.repository_executor import PRUNE_MATCH_CAPABILITY

    if not _is_scoped_prune(job):
        return False
    if PRUNE_MATCH_CAPABILITY in (capabilities or []):
        return False
    # Take it off the queue first, conditional on `queued`: if another
    # transport claimed or started it since it was read, that run is left
    # alone. Either way it is not this caller's to hand out. No commit until
    # it has failed: a committed `claimed` would let an agent that polled it
    # earlier claim and start it in between.
    if not _mark_agent_job_claimed(job, db):
        return True
    _fail_agent_job(
        job,
        db,
        error_message="Prune limited to this plan needs a newer agent on this "
        "machine. Update the agent and run the plan again.",
    )
    db.commit()
    return True


def _lock_failure_is_deferred(job: Any, db: Session) -> bool:
    """Whether the runner will defer this lock failure (see
    `lock_contention_defers`); `job` carries the payload and the failure
    result. Not once the linked operation's deferral budget is spent: the
    runner records that attempt as the failure, so the row is finished
    here, and its notification (a check's) goes out."""
    from app.services.operations.runner import MAX_DEFERRALS, deferral_count
    from app.services.repository_executor import lock_contention_defers

    if not lock_contention_defers(job, db):
        return False
    operation_job = _get_repository_operation_job(job, db)
    if operation_job is None:
        return True
    # the facade hides the row's params; the budget is the runner's
    operation = db.get(Operation, operation_job.id)
    return operation is None or deferral_count(operation) < MAX_DEFERRALS


def _jobs_to_notify_for(job: AgentJob, db: Session) -> tuple[Any, Any]:
    """The linked backup job, or else the linked check job, of `job`."""
    backup_job = _get_linked_backup_job(job, db)
    if backup_job is not None:
        return backup_job, None
    operation_job = _get_repository_operation_job(job, db)
    if _maintenance_kind(operation_job) == "check":
        return None, operation_job
    return None, None


async def _notify_agent_job_outcome(db: Session, job: AgentJob) -> None:
    """Send user-facing notifications for a finished agent job's linked jobs.

    Server-side runs notify from inside their execution services; an agent job
    reaches its terminal state only here, so the transport handlers own the
    dispatch. Called after the terminal state is committed - so even the
    linked-job lookups (attribute reads on the expired job can hit the
    database) must stay inside the boundary and never fail the transport.
    """
    try:
        backup_job, check_job = await run_off_loop(_jobs_to_notify_for, job, db)
        if backup_job is not None:
            await notify_backup_job_finished(db, backup_job)
        elif check_job is not None:
            await notify_check_job_finished(db, check_job)
    except Exception as exc:
        logger.warning(
            "Failed to dispatch agent job notification",
            agent_job_id=orm_identity_id(job),
            error=str(exc),
        )


async def _notify_agent_job_started(db: Session, job: AgentJob) -> None:
    """Send the backup-start notification of a start report recorded in a
    worker thread. Called after the commit, so as in
    `_notify_agent_job_outcome` the lookup must not fail the transport."""
    try:
        backup_job = await run_off_loop(_get_linked_backup_job, job, db)
        if backup_job is not None:
            await notify_backup_job_started(db, job, backup_job)
    except Exception as exc:
        logger.warning(
            "Failed to dispatch agent job notification",
            agent_job_id=orm_identity_id(job),
            error=str(exc),
        )


def _cancel_agent_job(
    job: AgentJob, db: Session, *, completed_at: Optional[datetime] = None
) -> None:
    if job.status in FINAL_AGENT_JOB_STATUSES and not _recoverable_reaped_restore(
        job, db
    ):
        return
    completed = _normalize_agent_timestamp(completed_at)
    values = {
        AgentJob.status: "canceled",
        AgentJob.completed_at: completed,
        AgentJob.updated_at: _now_utc(),
    }
    if _recoverable_reaped_restore(job, db):
        values[AgentJob.error_message] = None
    if not _claim_terminal_transition(
        job,
        db,
        values,
    ):
        return
    _finish_linked_backup_job(
        job,
        db,
        status_value="cancelled",
        completed_at=completed,
        error_message="Agent job canceled",
    )
    _finish_linked_repository_operation_job(
        job,
        db,
        status_value="cancelled",
        completed_at=completed,
        error_message="Agent job canceled",
    )


def _queued_agent_jobs(
    db: Session, agent_machine_id: int, older_than: Optional[timedelta] = None
) -> list[AgentJob]:
    """The agent's queued jobs its session sends, oldest first; with
    `older_than`, only the jobs queued for at least that long."""
    query = db.query(AgentJob).filter(
        AgentJob.agent_machine_id == agent_machine_id,
        AgentJob.status == "queued",
    )
    if older_than is not None:
        # Naive UTC, the form the column stores (see `utc_now`).
        query = query.filter(AgentJob.created_at <= utc_now() - older_than)
    jobs = query.order_by(AgentJob.created_at.asc(), AgentJob.id.asc()).all()
    return [job for job in jobs if live_agent_job_kind(job) != "filesystem.browse"]


async def _send_queued_agent_jobs(
    db: Session, jobs: list[AgentJob], *, source: str
) -> None:
    """Send the agent `jobs` over its session. Read in a thread; each send,
    with its claim, stays on the loop."""
    for job in jobs:
        await dispatch_agent_job_best_effort(db, job, source=source)
    if jobs:
        # A claim reads the job back.
        await _end_session_read(db)


def _cancel_requested_running_jobs(
    db: Session, agent_machine_id: int, running_job_ids: Optional[list[int]]
) -> list[AgentJob]:
    """The jobs the agent says it runs that someone asked to stop: their
    cancel is still owed to the agent."""
    if not running_job_ids:
        return []
    return (
        db.query(AgentJob)
        .filter(
            AgentJob.agent_machine_id == agent_machine_id,
            AgentJob.status == "cancel_requested",
            AgentJob.id.in_(running_job_ids),
        )
        .order_by(AgentJob.id.asc())
        .all()
    )


async def _send_owed_agent_cancels(
    connection: AgentConnection, jobs: list[AgentJob]
) -> None:
    """Send the session agent the cancel of every job it runs that someone
    asked to stop (`_cancel_requested_running_jobs`, read in a thread). The
    cancel is sent once when it is asked for, and goes nowhere while the
    session is down; the REST heartbeat repeats it in `cancel_job_ids`, and
    this is the session's counterpart. A cancel the agent already has is a
    no-op there. The list is `connection`'s, so the pass stops once a newer
    session replaces it."""
    for job in jobs:
        if agent_connection_manager.get(connection.agent_machine_id) is not connection:
            return
        await dispatch_agent_cancel_if_connected(job)


def _load_session_job(
    db: Session, agent_machine_id: int, job_id: Any
) -> Optional[AgentJob]:
    if job_id is None:
        return None
    try:
        parsed_job_id = int(job_id)
    except (TypeError, ValueError):
        return None
    return (
        db.query(AgentJob)
        .filter(
            AgentJob.id == parsed_job_id,
            AgentJob.agent_machine_id == agent_machine_id,
        )
        .first()
    )


class AgentSessionRevoked(Exception):
    """The agent was revoked, disabled or deleted while its session was open."""


# On the loop, the database work of an agent's sessions ran one step at a
# time. In threads, the sessions of one agent (an old and a new process during
# a rollout) take this lock for each step: which session speaks for the agent
# is decided on the loop, from the connection manager, and acted on in the
# thread (the requeue at a hello or a heartbeat, the offline mark at a
# disconnect), and a message of the old session does not interleave with the
# new one's requeue. Sessions of different agents do not wait for each other.
# Weak values: a lock exists only while a session holds or waits for it.
_AGENT_SESSION_LOCKS: "weakref.WeakValueDictionary[int, asyncio.Lock]" = (
    weakref.WeakValueDictionary()
)


def _agent_session_lock(agent_machine_id: int) -> asyncio.Lock:
    lock = _AGENT_SESSION_LOCKS.get(agent_machine_id)
    if lock is None:
        lock = asyncio.Lock()
        _AGENT_SESSION_LOCKS[agent_machine_id] = lock
    return lock


_SESSION_PROGRESS_FIELDS = frozenset(
    {
        "progress_percent",
        "current_file",
        "original_size",
        "compressed_size",
        "deduplicated_size",
        "nfiles",
        "backup_speed",
        "total_expected_size",
        "estimated_time_remaining",
    }
)


def _ends_its_transaction_on_error(work):
    """For a session's database step that writes, run in a thread under the
    agent's session lock: when it fails, its transaction ends right there.
    Left open, its row or write locks would outlive the agent's lock, and
    the next step of the agent (a new session's hello) would wait for them
    while this session's end waits for the agent's lock."""

    @functools.wraps(work)
    def wrapper(db: Session, *args):
        try:
            return work(db, *args)
        except BaseException:
            try:
                db.rollback()
            except Exception:
                pass
            raise

    return wrapper


def _require_active_agent(db: Session, agent_machine_id: int) -> None:
    """The session authenticated once, at connect: nothing a revoked or
    deleted agent sends is taken any more."""
    if not agent_is_active(db, agent_machine_id):
        db.rollback()
        raise AgentSessionRevoked()


def _check_session_agent(db: Session, agent_machine_id: int) -> None:
    """For a message the session ignores: refuse it from a revoked agent,
    and end the read."""
    _require_active_agent(db, agent_machine_id)
    db.rollback()


def _record_session_heartbeat(
    db: Session,
    agent_machine_id: int,
    message: dict[str, Any],
    speaks_for_agent: bool,
) -> SimpleNamespace:
    # Idle-liveness signal. The agent stays in recv() and sends this on a
    # timer (even while a job runs in a worker thread), so it is the one
    # signal that keeps last_seen_at fresh when the agent is not actively
    # POSTing /heartbeat during a job. Protocol-level WS pings keep the
    # socket alive but never reach here, so without this an idle-but-healthy
    # agent looks stale.
    now = _now_utc()
    # Only the agent's current session speaks for it: a session its newer
    # connection replaced belongs to another process, and its heartbeat says
    # nothing about the agent once that newer session is gone too. A revoked
    # agent is refused on either.
    if not speaks_for_agent:
        _require_active_agent(db, agent_machine_id)
    elif not mark_agent_online(db, agent_machine_id, now):
        db.rollback()
        raise AgentSessionRevoked()
    db.commit()
    cancel_jobs: list[AgentJob] = []
    # From agent 0.1.21 the heartbeat lists the jobs the process runs, and a
    # started job that has left the list is settled as on the REST heartbeat,
    # inside the same window, instead of by the reaper; a job on the list
    # counts as active. Again only from the agent's current session.
    running_job_ids = _reported_running_job_ids(message)
    if running_job_ids is not None and speaks_for_agent:
        current_agent = db.get(AgentMachine, agent_machine_id)
        if current_agent is not None:
            _requeue_stale_agent_jobs(
                db, current_agent, now=now, running_job_ids=running_job_ids
            )
            if running_job_ids:
                # A listed job is not orphaned, however silent: a hook that
                # prints nothing, or an outcome the agent keeps while its
                # report does not get through. The reaper must not fail it
                # meanwhile.
                db.query(AgentJob).filter(
                    AgentJob.agent_machine_id == agent_machine_id,
                    AgentJob.id.in_(running_job_ids),
                    AgentJob.status.in_(("claimed", "running", "cancel_requested")),
                ).update({AgentJob.updated_at: now}, synchronize_session=False)
            db.commit()
            cancel_jobs = _cancel_requested_running_jobs(
                db, agent_machine_id, running_job_ids
            )
    # The agent is idle and listening: a job left queued past the grace has no
    # other sender in this process before the next reconnect.
    queued_jobs = _queued_agent_jobs(
        db, agent_machine_id, UNDELIVERED_AGENT_JOB_REDISPATCH_AFTER
    )
    # The sends on the loop read these jobs; the read itself ends here, or
    # the session holds a pooled connection until the next message, once per
    # idle agent.
    end_read_keeping_loaded(db, *cancel_jobs, *queued_jobs)
    return SimpleNamespace(cancel_jobs=cancel_jobs, queued_jobs=queued_jobs)


@_ends_its_transaction_on_error
def _record_session_message(
    db: Session,
    agent_machine_id: int,
    message: dict[str, Any],
    check_active: bool,
    speaks_for_agent: bool,
) -> SimpleNamespace:
    """The database work of one session message, in a thread: a message holds
    the loop only for what has to stay there (the connection manager, sends,
    notifications), never for a write lock or a pooled connection. Returns
    what the loop does next."""
    message_type = str(message.get("type") or "")
    outcome = SimpleNamespace(job=None, started_backup_job=None, transitioned=False)
    if check_active:
        _require_active_agent(db, agent_machine_id)
    if message_type == "heartbeat":
        return _record_session_heartbeat(
            db, agent_machine_id, message, speaks_for_agent
        )

    job = _load_session_job(db, agent_machine_id, message.get("job_id"))
    outcome.job = job
    if job is None:
        pass
    elif message_type == "command_ack":
        _mark_agent_job_claimed(job, db)
        db.commit()
    elif message_type == "job_started":
        outcome.started_backup_job = _mark_agent_job_started(
            job, db, started_at=_parse_optional_datetime(message.get("started_at"))
        )
        db.commit()
    elif message_type == "progress":
        progress = {
            key: value
            for key, value in message.items()
            if key in _SESSION_PROGRESS_FIELDS
        }
        _apply_agent_job_progress(job, db, progress)
        db.commit()
    elif message_type == "log":
        if not _is_superseded_attempt(job, message.get("attempt")):
            text = str(message.get("message") or "")
            sequence = _parse_int(message.get("sequence"), default=0)
            agent_job_id = job.id
            job_payload = job.payload
            appended = _append_agent_job_log(
                job,
                db,
                sequence=sequence,
                stream=str(message.get("stream") or "stdout"),
                message=text,
                created_at=_parse_optional_datetime(message.get("created_at")),
            )
            db.commit()
            if appended:
                # Writes the operation's log file: in this thread too.
                _complete_finished_operation_log(
                    db, agent_job_id, sequence, text, payload=job_payload
                )
    elif message_type == "command_result":
        result = message.get("result")
        # The linked job's log file is written as the job finishes, as on
        # the REST report.
        outcome.transitioned = _complete_agent_job(
            job,
            db,
            result=result if isinstance(result, dict) else {},
            completed_at=_parse_optional_datetime(message.get("completed_at")),
        )
        db.commit()
    elif message_type == "command_error":
        error_payload = _session_error_payload(message)
        stderr_tail = error_payload.get("stderr_tail")
        failure_kind = error_payload.get("failure_kind")
        deleted_archives = error_payload.get("deleted_archives")
        outcome.transitioned = _fail_agent_job(
            job,
            db,
            error_message=_session_error_message(message, error_payload),
            return_code=error_payload.get("return_code"),
            completed_at=_parse_optional_datetime(message.get("completed_at")),
            stderr_tail=stderr_tail if isinstance(stderr_tail, str) else None,
            failure_kind=failure_kind if isinstance(failure_kind, str) else None,
            deleted_archives=(
                deleted_archives
                if type(deleted_archives) is int  # not a bool
                else None
            ),
        )
        db.commit()
    elif message_type == "job_canceled":
        if _restore_cancel_attempt_matches(job, message.get("attempt")):
            _cancel_agent_job(
                job,
                db,
                completed_at=_parse_optional_datetime(message.get("completed_at")),
            )
            db.commit()
    # Every write above is committed; end what is left of the read, or the
    # session holds a pooled connection until the next message. The loop
    # only hands the job on to notifications, which read in threads.
    db.rollback()
    return outcome


def _session_error_payload(message: dict[str, Any]) -> dict[str, Any]:
    error = message.get("error")
    return error if isinstance(error, dict) else {}


def _session_error_message(message: dict[str, Any], error_payload: dict) -> str:
    return str(
        error_payload.get("message") or message.get("message") or "Command failed"
    )


async def _end_session_read(db: Session) -> None:
    """End a read on the session's database session that a notification or
    a dispatch left open, or the session holds a pooled connection until
    the next message."""
    await run_off_loop(db.rollback)


async def _handle_agent_session_message(
    db: Session,
    agent_machine_id: int,
    message: dict[str, Any],
    *,
    connection: Optional[AgentConnection] = None,
    check_active: bool = False,
) -> None:
    """Handle one message of an agent's session. With `check_active`, a
    message from an agent revoked since it connected raises
    `AgentSessionRevoked` and changes nothing."""
    message_type = str(message.get("type") or "")
    command_id = str(message.get("command_id") or "")
    job_id = message.get("job_id")

    async with _agent_session_lock(agent_machine_id):
        speaks_for_agent = (
            connection is not None
            and agent_connection_manager.get(agent_machine_id) is connection
        )
        outcome = await run_off_loop(
            _record_session_message,
            db,
            agent_machine_id,
            message,
            check_active,
            speaks_for_agent,
        )
        if message_type == "heartbeat" and speaks_for_agent:
            running_ids = _reported_running_job_ids(message)
            if running_ids is not None:
                connection.metadata["running_job_ids"] = running_ids
                dispatched = connection.metadata.get("dispatched_restore_job_ids")
                if isinstance(dispatched, set):
                    dispatched.intersection_update(running_ids)

    if message_type == "heartbeat":
        if connection is not None:
            await _send_owed_agent_cancels(connection, outcome.cancel_jobs)
        await _send_queued_agent_jobs(
            db, outcome.queued_jobs, source="session_heartbeat"
        )
        return

    job = outcome.job

    if message_type in ("command_ack", "progress", "job_canceled"):
        return

    if message_type == "job_started":
        if outcome.started_backup_job is not None:
            await notify_backup_job_started(db, job, outcome.started_backup_job)
            await _end_session_read(db)
        return

    if message_type == "log":
        agent_connection_manager.append_log(
            agent_machine_id,
            message=str(message.get("message") or ""),
            stream=str(message.get("stream") or "stdout"),
            command_id=command_id or None,
            job_id=_parse_int(job_id, default=0) or None,
        )
        return

    if message_type == "command_result":
        result = message.get("result")
        if command_id:
            agent_connection_manager.resolve_command(
                agent_machine_id, command_id, result if isinstance(result, dict) else {}
            )
        agent_connection_manager.append_log(
            agent_machine_id,
            message="Command completed",
            stream="session",
            command_id=command_id or None,
            job_id=int(job_id) if job_id else None,
        )
        if outcome.transitioned:
            await _notify_agent_job_outcome(db, job)
            await _end_session_read(db)
        return

    if message_type == "command_error":
        error_payload = _session_error_payload(message)
        error_message = _session_error_message(message, error_payload)
        if command_id:
            agent_connection_manager.reject_command(
                agent_machine_id,
                command_id,
                message=error_message,
                payload=error_payload,
            )
        agent_connection_manager.append_log(
            agent_machine_id,
            level="error",
            message=error_message,
            stream="session",
            command_id=command_id or None,
            job_id=int(job_id) if job_id else None,
        )
        if outcome.transitioned:
            await _notify_agent_job_outcome(db, job)
            await _end_session_read(db)
        return

    agent_connection_manager.append_log(
        agent_machine_id,
        level="warning",
        stream="session",
        message=f"Ignored unknown session message type: {message_type}",
    )


def _parse_optional_datetime(value: Any) -> Optional[datetime]:
    if value is None or isinstance(value, datetime):
        return value
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _parse_int(value: Any, *, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


@router.post("/register", response_model=AgentRegisterResponse)
@ends_read_on_return
def register_agent(
    payload: AgentRegisterRequest,
    db: Session = Depends(get_db),
):
    name = payload.name.strip()
    if not name:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"key": "backend.errors.agents.agentNameRequired"},
        )

    enrollment_token = _resolve_enrollment_token(payload.enrollment_token, db)
    raw_agent_token = "borgui_agent_" + secrets.token_urlsafe(32)
    now = _now_utc()
    agent = AgentMachine(
        name=name,
        agent_id="agt_" + secrets.token_urlsafe(16),
        token_hash=get_password_hash(raw_agent_token),
        token_prefix=raw_agent_token[:AGENT_TOKEN_PREFIX_LENGTH],
        hostname=payload.hostname,
        os=payload.os,
        arch=payload.arch,
        agent_version=payload.agent_version,
        timezone=_validated_timezone(payload.timezone),
        default_path=enrollment_token.default_path,
        borg_versions=payload.borg_versions,
        capabilities=payload.capabilities,
        labels=payload.labels,
        status="online",
        last_seen_at=now,
        created_at=now,
        updated_at=now,
    )
    db.add(agent)
    db.flush()

    if not _consume_enrollment_token(enrollment_token.id, agent.id, db):
        db.rollback()
        raise _invalid_enrollment_token()
    db.commit()
    db.refresh(agent)

    logger.info(
        "Agent registered",
        agent_id=agent.agent_id,
        agent_name=agent.name,
        enrollment_token_id=enrollment_token.id,
    )

    return AgentRegisterResponse(
        agent_id=agent.agent_id,
        agent_token=raw_agent_token,
        server_time=now,
        poll_interval_seconds=DEFAULT_AGENT_POLL_INTERVAL_SECONDS,
    )


@router.post("/heartbeat", response_model=AgentHeartbeatResponse)
@ends_read_on_return
def heartbeat(
    payload: AgentHeartbeatRequest,
    current_agent: AgentMachine = Depends(get_current_agent),
    db: Session = Depends(get_db),
):
    if payload.agent_id != current_agent.agent_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"key": "backend.errors.agents.agentIdMismatch"},
        )

    now = _now_utc()
    # Authenticated at the start of the request; a revocation committed since
    # then wins.
    if not mark_agent_online(db, current_agent.id, now):
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"key": "backend.errors.agents.agentDisabled"},
        )
    current_agent.hostname = payload.hostname or current_agent.hostname
    current_agent.agent_version = payload.agent_version or current_agent.agent_version
    current_agent.timezone = (
        _validated_timezone(payload.timezone) or current_agent.timezone
    )
    current_agent.borg_versions = payload.borg_versions
    # After borg_versions: an endpoint with a Borg pin is only up to date once
    # this heartbeat's binaries include the pinned major.
    resolve_agent_upgrade(current_agent)
    current_agent.capabilities = payload.capabilities
    current_agent.last_error = payload.last_error
    _requeue_stale_agent_jobs(
        db,
        current_agent,
        now=now,
        running_job_ids=payload.running_job_ids,
    )
    db.commit()

    cancel_jobs = _cancel_requested_running_jobs(
        db, current_agent.id, payload.running_job_ids
    )

    return AgentHeartbeatResponse(
        server_time=now,
        poll_interval_seconds=DEFAULT_AGENT_POLL_INTERVAL_SECONDS,
        cancel_job_ids=[job.id for job in cancel_jobs],
    )


def _authenticate_session(
    token: Optional[str], db: Session
) -> tuple[AgentMachine, int, str]:
    """The token check of a session (a bcrypt comparison and a query), in a
    thread. Returns the agent with its id and agent id as plain values: a
    commit expires the row, and reading them later on the loop would load it
    again there. The read ends here, so the session holds no connection
    while it waits for the hello."""
    agent = resolve_agent_from_token(token, db)
    agent_pk, agent_id = agent.id, agent.agent_id
    end_read_keeping_loaded(db, agent)
    return agent, agent_pk, agent_id


@_ends_its_transaction_on_error
def _record_session_hello(
    db: Session,
    current_agent: AgentMachine,
    hello: AgentSessionHello,
    running_job_ids_complete: bool,
) -> bool:
    """The hello's writes, in a thread. False when the agent was revoked,
    disabled or deleted since its token was checked."""
    now = _now_utc()
    # The token was checked before the hello wait; a revocation committed
    # since then wins.
    if not mark_agent_online(db, current_agent.id, now):
        db.rollback()
        return False
    current_agent.hostname = hello.hostname or current_agent.hostname
    current_agent.agent_version = hello.agent_version or current_agent.agent_version
    current_agent.timezone = (
        _validated_timezone(hello.timezone) or current_agent.timezone
    )
    current_agent.borg_versions = hello.borg_versions
    # After borg_versions: an endpoint with a Borg pin is only up to date
    # once this report's binaries include the pinned major.
    resolve_agent_upgrade(current_agent)
    current_agent.capabilities = hello.capabilities
    current_agent.last_error = None
    _requeue_stale_agent_jobs(
        db,
        current_agent,
        now=now,
        running_job_ids=hello.running_job_ids,
        at_hello=True,
        running_job_ids_complete=running_job_ids_complete,
    )
    db.commit()
    return True


def _jobs_owed_at_hello(
    db: Session, agent_machine_id: int, running_job_ids: Optional[list[int]]
) -> tuple[list[AgentJob], list[AgentJob]]:
    """The cancels owed to a new session, and its queued jobs; read in a
    thread, kept loaded for the sends on the loop. Nothing is sent to an
    agent revoked since its hello."""
    _require_active_agent(db, agent_machine_id)
    cancel_jobs = _cancel_requested_running_jobs(db, agent_machine_id, running_job_ids)
    queued_jobs = _queued_agent_jobs(db, agent_machine_id)
    end_read_keeping_loaded(db, *cancel_jobs, *queued_jobs)
    return cancel_jobs, queued_jobs


@_ends_its_transaction_on_error
def _mark_session_agent_offline(db: Session, agent_machine_id: int) -> None:
    # The session may end on a failed read (one that ended no transaction of
    # its own): start from a clean one.
    db.rollback()
    # Guarded: a revocation committed meanwhile stays
    db.query(AgentMachine).filter(
        AgentMachine.id == agent_machine_id,
        AgentMachine.status == "online",
    ).update(
        {
            AgentMachine.status: "offline",
            AgentMachine.updated_at: _now_utc(),
        },
        synchronize_session=False,
    )
    db.commit()


@router.websocket("/session")
async def session(websocket: WebSocket, db: Session = Depends(get_db)):
    # The session's database work runs in threads (`run_off_loop`), one call
    # at a time: the loop never waits for a write lock or a pooled
    # connection, and the messages of a session are still handled in order.
    connection: Optional[AgentConnection] = None
    # Set once the hello has marked the agent online, in its thread: a
    # session cancelled after that (the server shuts down) still marks it
    # offline again.
    hello_state: dict[str, bool] = {}
    try:
        try:
            current_agent, agent_pk, agent_id = await run_off_loop(
                _authenticate_session, _get_agent_token_from_websocket(websocket), db
            )
        except HTTPException as exc:
            await websocket.close(code=1008, reason=str(exc.detail))
            return

        await websocket.accept()
        try:
            raw_hello = await asyncio.wait_for(
                websocket.receive_json(),
                timeout=AGENT_SESSION_HELLO_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            await websocket.close(code=1008, reason="Hello timeout")
            return
        try:
            hello = AgentSessionHello.model_validate(raw_hello)
        except Exception:
            await websocket.close(code=1003, reason="Invalid hello")
            return

        if hello.type != "hello" or hello.agent_id != agent_id:
            await websocket.close(code=1008, reason="Agent identity mismatch")
            return

        async with _agent_session_lock(agent_pk):
            # Judged on this hello alone: a version kept from an earlier
            # report, or a list the hello left out, proves nothing about what
            # this process runs. Nor does the list speak for another process
            # while that one still holds a session for this agent, as during
            # a rollout that starts the new one first.
            running_job_ids_complete = (
                "running_job_ids" in hello.model_fields_set
                and hello_lists_running_jobs(hello.agent_version)
                and not agent_connection_manager.is_connected(agent_pk)
            )

            def record_hello() -> bool:
                hello_state["online"] = _record_session_hello(
                    db, current_agent, hello, running_job_ids_complete
                )
                return hello_state["online"]

            if not await run_off_loop(record_hello):
                await websocket.close(code=1008, reason="Agent disabled")
                return
            connection = AgentConnection(
                agent_machine_id=agent_pk,
                agent_id=agent_id,
                websocket=websocket,
                metadata=hello.model_dump(),
            )
            # The ack is the session's first frame: a command sent to the
            # registered session waits for this lock until the ack is out.
            # Nothing in it waits for the database.
            async with connection.send_lock:
                await agent_connection_manager.register(connection)
                await websocket.send_json(
                    {
                        "type": "hello_ack",
                        "server_time": serialize_datetime(_now_utc()),
                    }
                )
        # Read once the session is registered: a job queued before that is in
        # the list, one queued after it is sent by whoever queued it.
        cancel_jobs, queued_jobs = await run_off_loop(
            _jobs_owed_at_hello, db, agent_pk, hello.running_job_ids
        )
        # A job cancelled while the session was down still runs on the agent.
        await _send_owed_agent_cancels(connection, cancel_jobs)
        await _send_queued_agent_jobs(db, queued_jobs, source="session_reconnect")

        while True:
            message = await websocket.receive_json()
            if isinstance(message, dict):
                await _handle_agent_session_message(
                    db, agent_pk, message, connection=connection, check_active=True
                )
            else:
                await run_off_loop(_check_session_agent, db, agent_pk)
    except AgentSessionRevoked:
        await websocket.close(code=1008, reason="Agent disabled")
    except WebSocketDisconnect:
        pass
    finally:
        if hello_state.get("online"):
            async with _agent_session_lock(agent_pk):
                if connection is not None:
                    await agent_connection_manager.disconnect(agent_pk, connection)
                # Not while a newer session of the agent is registered.
                if not agent_connection_manager.is_connected(agent_pk):
                    await run_off_loop(_mark_session_agent_offline, db, agent_pk)


@router.post("/unregister", status_code=status.HTTP_204_NO_CONTENT)
@ends_read_on_return
def unregister_agent(
    current_agent: AgentMachine = Depends(get_current_agent),
    db: Session = Depends(get_db),
):
    if current_agent.status != "revoked":
        current_agent.status = "revoked"
        current_agent.updated_at = _now_utc()
        db.commit()
        logger.info(
            "Agent unregistered",
            agent_id=current_agent.agent_id,
            agent_name=current_agent.name,
        )


@router.get("/jobs/poll", response_model=AgentJobPollResponse)
@ends_read_on_return
def poll_jobs(
    limit: int = Query(default=1, ge=1, le=10),
    current_agent: AgentMachine = Depends(get_current_agent),
    db: Session = Depends(get_db),
):
    jobs = (
        db.query(AgentJob)
        .filter(
            AgentJob.agent_machine_id == current_agent.id,
            AgentJob.status == "queued",
        )
        .order_by(AgentJob.created_at.asc(), AgentJob.id.asc())
        .all()
    )
    # A scoped prune goes out only over a session, checked against that
    # session's hello: the stored capabilities are shared by every process
    # with this agent's token, so they cannot vouch for this caller. Skipped
    # before the limit, so one at the head does not hide the jobs behind it.
    # ponytail: filters in Python over the agent's queue (a handful of jobs);
    # move it into SQL if queues ever grow long.
    now = _now_utc()
    jobs = [
        job
        for job in jobs
        if not _is_scoped_prune(job)
        and not (_is_restore_hook(job) and _restore_hook_deadline_passed(job, now))
    ][:limit]
    return AgentJobPollResponse(jobs=[_serialize_agent_job(job) for job in jobs])


@router.post("/jobs/{job_id}/claim", response_model=AgentJobStatusResponse)
@ends_read_on_return
def claim_job(
    job_id: int,
    current_agent: AgentMachine = Depends(get_current_agent),
    db: Session = Depends(get_db),
    payload: Optional[AgentJobClaimRequest] = None,
):
    job = _get_agent_job(job_id, current_agent, db)
    _reject_final_job(job)
    requested_attempt = payload.claim_attempt if payload is not None else None
    restore_hook = _is_restore_hook(job)
    claimed = False

    if job.status == "queued":
        if _is_scoped_prune(job) or (
            restore_hook and _restore_hook_deadline_passed(job, _now_utc())
        ):
            # Left queued for a session (see `poll_jobs`).
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"key": "backend.errors.agents.jobNotStartable"},
            )
        claimed = _mark_agent_job_claimed(job, db)
        if claimed:
            payload = job.payload if isinstance(job.payload, dict) else {}
            env = payload.get("env") if isinstance(payload.get("env"), dict) else {}
            if job.job_type == SCRIPT_AGENT_JOB_TYPE and env.get(
                "BORG_UI_HOOK_TYPE"
            ) in ("pre-restore", "post-restore"):
                polling_payload = dict(payload)
                polling_payload.pop("restore_session_attempt_required", None)
                polling_payload.pop("restore_dispatch_phase", None)
                polling_payload["restore_hook_keepalive"] = False
                if requested_attempt is not None:
                    polling_payload["restore_poll_claim_attempt"] = requested_attempt
                job.payload = polling_payload
        db.commit()
        db.refresh(job)
        if not claimed:
            # If a cancel won, the agent is told the job is final.
            _reject_final_job(job)

    if restore_hook:
        saved = job.payload if isinstance(job.payload, dict) else {}
        owns_poll_claim = (
            job.status == "claimed"
            and job.started_at is None
            and requested_attempt is not None
            and saved.get("restore_poll_claim_attempt") == requested_attempt
        )
        if not claimed and not owns_poll_claim:
            # A different poller or the session transport won. Sharing the
            # agent token does not make this caller the owner of its claim.
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"key": "backend.errors.agents.jobNotStartable"},
            )
        if _restore_hook_deadline_passed(job, _now_utc()):
            # The deadline may cross while the claim write waits for a DB
            # lock. Neither this request nor a same-attempt retry has
            # acknowledged a started worker. A waiter may have changed it to
            # cancel_requested, but there is still no worker to report stop.
            now = _now_utc()
            settled = (
                db.query(AgentJob)
                .filter(
                    AgentJob.id == job.id,
                    AgentJob.status.in_(("claimed", "cancel_requested")),
                    AgentJob.claimed_at == job.claimed_at,
                    AgentJob.started_at.is_(None),
                )
                .update(
                    {
                        AgentJob.status: "canceled",
                        AgentJob.completed_at: now,
                        AgentJob.updated_at: now,
                        AgentJob.error_message: "agent script timed out before delivery",
                    },
                    synchronize_session=False,
                )
            )
            db.commit()
            if not settled:
                db.refresh(job)
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"key": "backend.errors.agents.jobNotStartable"},
            )

    return AgentJobStatusResponse(id=job.id, status=job.status)


def _record_job_start(
    job_id: int, payload: AgentJobStartRequest, agent_id: int
) -> tuple[bool, str]:
    """Own session, as in `_record_job_completion`. True when this report is
    the backup's first, so the caller notifies exactly once."""
    from app.database.database import SessionLocal

    db = SessionLocal()
    try:
        job = _get_agent_job(job_id, db.get(AgentMachine, agent_id), db)
        _reject_final_job(job)

        if job.status not in ("queued", "claimed", "cancel_requested", "running"):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"key": "backend.errors.agents.jobNotStartable"},
            )

        # Same path the WebSocket transport takes - one place applies a start
        # report and decides whether it triggers the backup-start notification.
        started_backup_job = _mark_agent_job_started(
            job, db, started_at=payload.started_at
        )
        db.commit()
        return started_backup_job is not None, job.status
    finally:
        db.close()


@router.post("/jobs/{job_id}/start", response_model=AgentJobStatusResponse)
async def start_job(
    job_id: int,
    payload: AgentJobStartRequest,
    current_agent: AgentMachine = Depends(get_current_agent),
    db: Session = Depends(get_db),
):
    # The notification is a coroutine, so the handler stays on the loop and
    # only the database work moves. Its worker takes a connection of its own:
    # release the idle read first, or a burst of reports holds the whole pool
    # and waits for it. The rollback expires the agent, so its id comes first.
    # `run_off_loop` takes no shared worker thread, which may be with a request
    # waiting for the connection this gives back, and a cancelled request
    # waits for it, so its session is not closed under it.
    agent_id = current_agent.id
    await run_off_loop(db.rollback)
    status_value = await _shielded_report(
        _record_job_start, _notify_agent_job_started, job_id, payload, agent_id
    )
    return AgentJobStatusResponse(id=job_id, status=status_value)


@router.post("/jobs/{job_id}/progress", response_model=AgentJobStatusResponse)
@ends_read_on_return
def update_job_progress(
    job_id: int,
    payload: AgentJobProgressRequest,
    current_agent: AgentMachine = Depends(get_current_agent),
    db: Session = Depends(get_db),
):
    job = _get_agent_job(job_id, current_agent, db)
    _reject_final_job(job)
    # Same path the WebSocket transport takes. A job that became final since
    # it was read here takes no write there, and the agent is told its status.
    _apply_agent_job_progress(job, db, payload.model_dump(exclude_none=True))
    db.commit()

    return AgentJobStatusResponse(id=job.id, status=job.status)


@router.post(
    "/jobs/{job_id}/logs",
    response_model=AgentJobLogResponse,
    response_model_exclude_none=True,
)
@ends_read_on_return
def upload_job_log(
    job_id: int,
    payload: AgentJobLogRequest,
    current_agent: AgentMachine = Depends(get_current_agent),
    db: Session = Depends(get_db),
):
    job = _get_agent_job(job_id, current_agent, db)
    if _is_superseded_attempt(job, payload.attempt):
        # Acknowledged, so the agent does not send it again.
        return AgentJobLogResponse(accepted=True, superseded=True)
    existing_log = (
        db.query(AgentJobLog)
        .filter(
            AgentJobLog.agent_job_id == job.id,
            AgentJobLog.sequence == payload.sequence,
        )
        .first()
    )
    if existing_log:
        return AgentJobLogResponse(accepted=True, duplicate=True)

    db.add(
        AgentJobLog(
            agent_job_id=job.id,
            sequence=payload.sequence,
            stream=payload.stream,
            message=payload.message,
            created_at=_normalize_agent_timestamp(payload.created_at),
            received_at=_now_utc(),
        )
    )
    job.updated_at = _now_utc()
    job_payload = job.payload
    try:
        db.commit()
    except IntegrityError:
        # A redelivery racing the first copy: (job, sequence) is unique, so
        # the other request stored it. Any other integrity failure (the job
        # deleted meanwhile) is not an acknowledgment.
        db.rollback()
        stored = (
            db.query(AgentJobLog)
            .filter(
                AgentJobLog.agent_job_id == job_id,
                AgentJobLog.sequence == payload.sequence,
            )
            .first()
        )
        if stored is None:
            raise
        return AgentJobLogResponse(accepted=True, duplicate=True)
    _complete_finished_operation_log(
        db, job_id, payload.sequence, payload.message, payload=job_payload
    )

    return AgentJobLogResponse(accepted=True, duplicate=False)


# Strong references: the loop only holds weak ones, and a report that is
# already committed must still get its notification.
_REPORT_TASKS: set[asyncio.Task] = set()

# The report workers and the notification's job read may wait for a
# connection. They wait in threads of their own, as many as asyncio's default
# threads: a notification that holds a connection sends in those.
_REPORT_THREADS = ThreadPoolExecutor(thread_name_prefix="agent-report")


async def _in_report_thread(function, *args):
    return await asyncio.get_running_loop().run_in_executor(
        _REPORT_THREADS, function, *args
    )


async def _record_and_notify(
    worker, notify, job_id: int, payload, agent_id: int
) -> str:
    from app.database.database import SessionLocal

    transitioned, status_value = await _in_report_thread(
        worker, job_id, payload, agent_id
    )
    if transitioned:
        db = SessionLocal()
        try:
            # The report is committed: from here on, as in the notification
            # itself, a failure is logged and does not fail the request.
            try:
                job = await _in_report_thread(db.get, AgentJob, job_id)
            except Exception as exc:
                logger.warning(
                    "Failed to dispatch agent job notification",
                    agent_job_id=job_id,
                    error=str(exc),
                )
            else:
                await notify(db, job)
        finally:
            await asyncio.to_thread(db.close)
    return status_value


async def _shielded_report(worker, notify, job_id: int, payload, agent_id: int) -> str:
    """Commit a report off the loop, then notify. Shielded: the agent drops a
    request after 30 s, and its retry would find the report recorded and never
    notify, so a committed report always gets its notification."""
    task = asyncio.ensure_future(
        _record_and_notify(worker, notify, job_id, payload, agent_id)
    )
    _REPORT_TASKS.add(task)
    task.add_done_callback(_REPORT_TASKS.discard)
    return await asyncio.shield(task)


async def _terminal_report(worker, job_id: int, payload, agent_id: int) -> str:
    return await _shielded_report(
        worker, _notify_agent_job_outcome, job_id, payload, agent_id
    )


def _record_job_completion(
    job_id: int, payload: AgentJobCompleteRequest, agent_id: int
) -> tuple[bool, str]:
    """Runs in a worker thread with its own session: the thread can outlive a
    request that was cancelled, and the request's session is closed with it."""
    from app.database.database import SessionLocal

    db = SessionLocal()
    try:
        job = _get_agent_job(job_id, db.get(AgentMachine, agent_id), db)
        if job.status in FINAL_AGENT_JOB_STATUSES and not _recoverable_reaped_restore(
            job, db
        ):
            return False, job.status

        # Same path the WebSocket transport takes - one place decides how a
        # completion (including borg warning exit codes) is classified.
        transitioned = _complete_agent_job(
            job, db, result=payload.result, completed_at=payload.completed_at
        )
        db.commit()
        return transitioned, job.status
    finally:
        db.close()


@router.post("/jobs/{job_id}/complete", response_model=AgentJobStatusResponse)
async def complete_job(
    job_id: int,
    payload: AgentJobCompleteRequest,
    current_agent: AgentMachine = Depends(get_current_agent),
):
    # The linked job's log file is written while the job is finished, which can
    # wait on slow storage, so the sync part runs off the event loop.
    status_value = await _terminal_report(
        _record_job_completion, job_id, payload, current_agent.id
    )
    return AgentJobStatusResponse(id=job_id, status=status_value)


@router.post("/jobs/{job_id}/artifact")
async def upload_job_artifact(
    job_id: int,
    request: Request,
    current_agent: AgentMachine = Depends(get_current_agent),
    db: Session = Depends(get_db),
):
    """Relay a streamed job artifact (e.g. an extracted file) to the waiting
    download consumer without buffering it to disk.

    The download route registers a relay channel before dispatching the job. If
    none is registered the client has already gone (aborted or timed out), so we
    drain and drop the body rather than let the agent block.
    """
    job = _get_agent_job(job_id, current_agent, db)

    if not agent_artifact_relay.is_registered(job.id):
        if _is_delivery_required_job(job):
            # A listing nobody consumes must not be produced to the end:
            # answered at once, the agent's send fails or reads the
            # refusal and ends borg, instead of running a whole diff into
            # this drain while holding the repository. The refusal alone
            # may not reach borg in time (a proxy can go on draining the
            # body), so the job is cancelled as well: the agent's cancel
            # poll ends borg within its interval.
            await _cancel_unconsumed_delivery(db, job)
            return {"accepted": False, "size": 0}
        async for _ in request.stream():
            pass
        return {"accepted": False, "size": 0}

    size = 0
    delivered = True
    try:
        async for chunk in request.stream():
            if not chunk:
                continue
            size += len(chunk)
            if not await agent_artifact_relay.push(job.id, chunk):
                # The download consumer is gone; stop relaying (and stop the
                # agent's upload) instead of draining the whole body for nobody.
                delivered = False
                if _is_delivery_required_job(job):
                    await _cancel_unconsumed_delivery(db, job)
                break
        if delivered:
            # An empty body pushes nothing, so only the close can tell that
            # the consumer left meanwhile; a listing is confirmed only once
            # its consumer took the end marker, a download's consumer reads
            # at its own pace.
            delivered = await agent_artifact_relay.close(
                job.id,
                confirm_timeout=(
                    CLOSE_ACK_TIMEOUT_SECONDS
                    if _is_delivery_required_job(job)
                    else None
                ),
            )
    except Exception as exc:
        await agent_artifact_relay.close(job.id, error=str(exc))
        raise

    job.updated_at = _now_utc()
    db.commit()
    return {"accepted": delivered, "size": size}


def _record_job_failure(
    job_id: int, payload: AgentJobFailRequest, agent_id: int
) -> tuple[bool, str]:
    """Own session, as in `_record_job_completion`."""
    from app.database.database import SessionLocal

    db = SessionLocal()
    try:
        job = _get_agent_job(job_id, db.get(AgentMachine, agent_id), db)
        if job.status in FINAL_AGENT_JOB_STATUSES and not _recoverable_reaped_restore(
            job, db
        ):
            return False, job.status

        # Same path the WebSocket transport takes - one place records the
        # failure and finishes the linked jobs.
        transitioned = _fail_agent_job(
            job,
            db,
            error_message=payload.error_message,
            return_code=payload.return_code,
            completed_at=payload.completed_at,
            stderr_tail=payload.stderr_tail,
            failure_kind=payload.failure_kind,
            deleted_archives=payload.deleted_archives,
        )
        db.commit()
        return transitioned, job.status
    finally:
        db.close()


@router.post("/jobs/{job_id}/fail", response_model=AgentJobStatusResponse)
async def fail_job(
    job_id: int,
    payload: AgentJobFailRequest,
    current_agent: AgentMachine = Depends(get_current_agent),
):
    status_value = await _terminal_report(
        _record_job_failure, job_id, payload, current_agent.id
    )
    return AgentJobStatusResponse(id=job_id, status=status_value)


@router.post("/jobs/{job_id}/cancel", response_model=AgentJobStatusResponse)
@ends_read_on_return
def mark_job_canceled(
    job_id: int,
    payload: AgentJobCanceledRequest,
    current_agent: AgentMachine = Depends(get_current_agent),
    db: Session = Depends(get_db),
):
    job = _get_agent_job(job_id, current_agent, db)
    if job.status in FINAL_AGENT_JOB_STATUSES and not _recoverable_reaped_restore(
        job, db
    ):
        return AgentJobStatusResponse(id=job.id, status=job.status)
    if not _restore_cancel_attempt_matches(job, payload.attempt):
        return AgentJobStatusResponse(id=job.id, status=job.status)

    # Same path the WebSocket transport takes - the guarded transition keeps a
    # late cancel report from overwriting an already-finalized job.
    _cancel_agent_job(job, db, completed_at=payload.completed_at)
    db.commit()

    return AgentJobStatusResponse(id=job.id, status=job.status)
