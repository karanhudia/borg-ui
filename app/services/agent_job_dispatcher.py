from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session
import structlog

from app.core.agent_auth import INACTIVE_AGENT_STATUSES, agent_is_active
from app.database.models import AgentJob, AgentMachine
from app.services.agent_connection_manager import agent_connection_manager
from app.services.agent_job_secrets import unseal_job_payload

logger = structlog.get_logger()


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def agent_job_attempt(job: AgentJob) -> Optional[int]:
    """The run of `job` the agent is working on: its claim time in whole
    microseconds since the epoch, or None while no run holds it.

    Each dispatch claims the job anew and a requeue clears the claim, so a
    line the agent sends with an older value is from a run that was given
    up (#1383). Kept on the existing column, so it needs no schema change.
    """
    claimed_at = job.claimed_at
    if claimed_at is None:
        return None
    if claimed_at.tzinfo is None:
        # SQLite hands the stored naive UTC value back without a zone.
        claimed_at = claimed_at.replace(tzinfo=timezone.utc)
    return (claimed_at - _EPOCH) // timedelta(microseconds=1)


def agent_job_kind(job: AgentJob) -> str:
    payload = job.payload or {}
    if isinstance(payload, dict):
        payload_kind = payload.get("job_kind")
        if isinstance(payload_kind, str):
            return payload_kind
    return job.job_type


async def dispatch_agent_job_if_connected(
    db: Session,
    job: AgentJob,
    *,
    timeout_seconds: float = 1.0,
) -> bool:
    agent_machine_id = getattr(job, "agent_machine_id", None)
    if agent_machine_id is None:
        return False

    if not agent_connection_manager.is_connected(agent_machine_id):
        # Left queued: the agent's session start and heartbeat send it later.
        logger.info(
            "Agent job left queued: no session for its agent in this process",
            agent_job_id=job.id,
            agent_machine_id=agent_machine_id,
            job_kind=agent_job_kind(job),
        )
        return False
    if job.status != "queued":
        # Cancelled, asked to cancel, or already taken since the caller
        # picked it: a job is sent once, by the pass that moves it off the
        # queue. Two passes can hold the same queued list (a heartbeat and a
        # reconnect of the same agent): after the first send commits, the
        # caller's copy reloads with whatever the other pass wrote.
        return False
    # Lazy: the API module imports this one.
    from app.api.agents import _refuse_unsupported_scoped_prune

    # The session this goes to, as its hello described it: the stored record
    # can be newer (another process's heartbeat) than the agent listening.
    connection = agent_connection_manager.get(agent_machine_id)
    capabilities = ((connection.metadata if connection else None) or {}).get(
        "capabilities"
    )
    if _refuse_unsupported_scoped_prune(job, capabilities, db):
        # An older agent would ignore the filter and prune the whole
        # repository.
        return False

    previous_claimed_at = job.claimed_at
    now = _now_utc()
    # Conditional on `queued`: a cancel that took the job off the queue after
    # the caller loaded it wins, as does another pass's claim; nothing is sent.
    # And on an agent that may still act: a session opened before the agent
    # was revoked, disabled or deleted stays registered until its next
    # message, and must not be handed a job meanwhile.
    claimed = (
        db.query(AgentJob)
        .filter(
            AgentJob.id == job.id,
            AgentJob.status == "queued",
            AgentJob.agent_machine_id.in_(
                select(AgentMachine.id).where(
                    AgentMachine.status.notin_(INACTIVE_AGENT_STATUSES)
                )
            ),
        )
        .update(
            {
                AgentJob.status: "claimed",
                AgentJob.claimed_at: now,
                AgentJob.updated_at: now,
            },
            synchronize_session=False,
        )
    )
    db.commit()
    db.refresh(job)
    if not claimed:
        return False

    try:
        await agent_connection_manager.send_command(
            agent_machine_id,
            command=agent_job_kind(job),
            payload=unseal_job_payload(job.payload or {}),
            job_id=job.id,
            timeout_seconds=timeout_seconds,
            wait_for_result=False,
            attempt=agent_job_attempt(job),
            # The claim and the send are two steps, and the send may wait
            # for the session: an agent revoked meanwhile is not sent the
            # job either. Read when the frame is next to go out, on the
            # connection this dispatch already holds.
            still_wanted=lambda: agent_is_active(db, agent_machine_id),
        )
    except Exception as exc:
        # Back on the queue, unless a cancel landed meanwhile. Only this
        # dispatch's own claim: the agent's newer session may have put the
        # undelivered job back and claimed it since, and that run is not
        # this dispatch's to give up.
        db.query(AgentJob).filter(
            AgentJob.id == job.id,
            AgentJob.status == "claimed",
            AgentJob.claimed_at == now,
        ).update(
            {
                AgentJob.status: "queued",
                AgentJob.claimed_at: previous_claimed_at,
                AgentJob.updated_at: _now_utc(),
            },
            synchronize_session=False,
        )
        db.commit()
        db.refresh(job)
        agent_connection_manager.append_log(
            agent_machine_id,
            level="error",
            stream="session",
            job_id=job.id,
            message=f"Failed to dispatch job over session: {exc}",
        )
        return False
    return True


async def dispatch_agent_job_best_effort(
    db: Session,
    job: AgentJob,
    *,
    timeout_seconds: float = 1.0,
    **context: Any,
) -> bool:
    try:
        return await dispatch_agent_job_if_connected(
            db,
            job,
            timeout_seconds=timeout_seconds,
        )
    except Exception as exc:
        db.rollback()
        reserved_log_keys = {"agent_job_id", "agent_machine_id", "error"}
        safe_context = {
            key: value for key, value in context.items() if key not in reserved_log_keys
        }
        logger.warning(
            "Immediate agent dispatch failed; leaving queued job for fallback handling",
            agent_job_id=getattr(job, "id", None),
            agent_machine_id=getattr(job, "agent_machine_id", None),
            error=str(exc),
            **safe_context,
        )
        return False


async def dispatch_agent_cancel_if_connected(
    job: AgentJob,
    *,
    timeout_seconds: float = 1.0,
) -> bool:
    if not agent_connection_manager.is_connected(job.agent_machine_id):
        return False

    try:
        await agent_connection_manager.send_command(
            job.agent_machine_id,
            command="cancel",
            payload={"job_id": job.id},
            job_id=job.id,
            timeout_seconds=timeout_seconds,
            wait_for_result=False,
        )
    except Exception as exc:
        agent_connection_manager.append_log(
            job.agent_machine_id,
            level="error",
            stream="session",
            job_id=job.id,
            message=f"Failed to dispatch cancel over session: {exc}",
        )
        return False
    return True
