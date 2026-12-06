from types import SimpleNamespace
from unittest.mock import Mock
from datetime import datetime, timedelta, timezone

import pytest

from app.services import agent_job_dispatcher


@pytest.mark.unit
@pytest.mark.asyncio
async def test_best_effort_dispatch_rolls_back_and_filters_log_context(monkeypatch):
    async def raise_dispatch_error(*args, **kwargs):
        raise RuntimeError("dispatch failed")

    warning_calls = []

    monkeypatch.setattr(
        agent_job_dispatcher,
        "dispatch_agent_job_if_connected",
        raise_dispatch_error,
    )
    monkeypatch.setattr(
        agent_job_dispatcher,
        "logger",
        SimpleNamespace(
            warning=lambda *args, **kwargs: warning_calls.append((args, kwargs))
        ),
    )
    db = SimpleNamespace(rollback=Mock())
    job = SimpleNamespace(id=17, agent_machine_id=23)

    result = await agent_job_dispatcher.dispatch_agent_job_best_effort(
        db,
        job,
        error="caller error",
        agent_job_id=999,
        agent_machine_id=888,
        repository_id=5,
    )

    assert result is False
    db.rollback.assert_called_once_with()
    assert len(warning_calls) == 1
    _, log_context = warning_calls[0]
    assert log_context["error"] == "dispatch failed"
    assert log_context["agent_job_id"] == 17
    assert log_context["agent_machine_id"] == 23
    assert log_context["repository_id"] == 5


def _queued_job(db):
    from datetime import datetime

    from app.core.security import get_password_hash
    from app.database.models import AgentJob, AgentMachine

    agent = AgentMachine(
        name="dispatch-agent",
        agent_id="agt_dispatch",
        token_hash=get_password_hash("secret"),
        token_prefix="secret",
        status="online",
        capabilities=[],
    )
    db.add(agent)
    db.commit()
    job = AgentJob(
        agent_machine_id=agent.id,
        job_type="repository",
        status="queued",
        payload={"job_kind": "repository.delete_archive"},
        created_at=datetime.utcnow(),
        updated_at=datetime.utcnow(),
    )
    db.add(job)
    db.commit()
    return job


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_job_cancelled_after_it_was_loaded_is_not_sent(test_db, monkeypatch):
    """A caller's copy still reads `queued` while a cancel took the job off
    the queue: the claim is conditional, so nothing reaches the agent."""
    from unittest.mock import AsyncMock

    from app.database.models import AgentJob

    from sqlalchemy.orm import sessionmaker

    job = _queued_job(test_db)
    assert job.status == "queued"  # loaded by the caller
    other = sessionmaker(bind=test_db.get_bind())()
    try:
        other.query(AgentJob).filter(AgentJob.id == job.id).update(
            {AgentJob.status: "canceled"}, synchronize_session=False
        )
        other.commit()
    finally:
        other.close()
    assert job.status == "queued"  # the caller's copy is stale
    send = AsyncMock()
    manager = agent_job_dispatcher.agent_connection_manager
    monkeypatch.setattr(manager, "is_connected", lambda agent_machine_id: True)
    monkeypatch.setattr(manager, "send_command", send)

    sent = await agent_job_dispatcher.dispatch_agent_job_if_connected(test_db, job)

    assert sent is False
    send.assert_not_awaited()
    test_db.expire_all()
    assert test_db.get(AgentJob, job.id).status == "canceled"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_failed_send_puts_the_job_back_on_the_queue(test_db, monkeypatch):
    from unittest.mock import AsyncMock

    from app.database.models import AgentJob

    job = _queued_job(test_db)
    manager = agent_job_dispatcher.agent_connection_manager
    monkeypatch.setattr(manager, "is_connected", lambda agent_machine_id: True)
    monkeypatch.setattr(
        manager, "send_command", AsyncMock(side_effect=RuntimeError("socket closed"))
    )

    sent = await agent_job_dispatcher.dispatch_agent_job_if_connected(test_db, job)

    assert sent is False
    test_db.expire_all()
    assert test_db.get(AgentJob, job.id).status == "queued"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_uncertain_restore_send_keeps_its_claim(test_db, monkeypatch):
    from unittest.mock import AsyncMock

    from app.database.models import AgentJob

    job = _queued_job(test_db)
    job.job_type = "script"
    job.payload = {
        "job_kind": "script.run",
        "env": {"BORG_UI_HOOK_TYPE": "post-restore"},
    }
    test_db.commit()
    manager = agent_job_dispatcher.agent_connection_manager
    connection = SimpleNamespace(
        metadata={"capabilities": ["script.run", "script.run.keepalive"]}
    )
    monkeypatch.setattr(manager, "is_connected", lambda agent_machine_id: True)
    monkeypatch.setattr(manager, "get", lambda agent_machine_id: connection)
    monkeypatch.setattr(
        manager,
        "send_command",
        AsyncMock(side_effect=RuntimeError("socket closed after possible delivery")),
    )

    assert not await agent_job_dispatcher.dispatch_agent_job_if_connected(test_db, job)
    test_db.expire_all()
    job = test_db.get(AgentJob, job.id)
    assert job.status == "claimed"
    assert job.payload["restore_session_attempt_required"] is True


@pytest.mark.unit
@pytest.mark.asyncio
async def test_crash_before_restore_socket_write_can_requeue_proven_unsent_claim(
    test_db, monkeypatch
):
    import asyncio

    from app.api.agents import _requeue_stale_agent_jobs
    from app.database.models import AgentJob, AgentMachine

    job = _queued_job(test_db)
    job.job_type = "script"
    job.payload = {
        "job_kind": "script.run",
        "env": {"BORG_UI_HOOK_TYPE": "post-restore"},
    }
    test_db.commit()
    agent = test_db.get(AgentMachine, job.agent_machine_id)
    manager = agent_job_dispatcher.agent_connection_manager
    connection = SimpleNamespace(metadata={"capabilities": ["script.run"]})
    monkeypatch.setattr(manager, "is_connected", lambda agent_machine_id: True)
    monkeypatch.setattr(manager, "get", lambda agent_machine_id: connection)

    async def crash_before_write(*args, **kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(manager, "send_command", crash_before_write)
    with pytest.raises(asyncio.CancelledError):
        await agent_job_dispatcher.dispatch_agent_job_if_connected(test_db, job)
    test_db.expire_all()
    assert test_db.get(AgentJob, job.id).payload["restore_dispatch_phase"] == "claimed"

    _requeue_stale_agent_jobs(
        test_db,
        agent,
        now=datetime.now(timezone.utc),
        running_job_ids=[],
        at_hello=True,
        running_job_ids_complete=False,
    )
    test_db.expire_all()
    assert test_db.get(AgentJob, job.id).status == "queued"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_uncertain_restore_socket_write_keeps_sending_claim(test_db, monkeypatch):
    from app.api.agents import _requeue_stale_agent_jobs
    from app.database.models import AgentJob, AgentMachine

    job = _queued_job(test_db)
    job.job_type = "script"
    job.payload = {
        "job_kind": "script.run",
        "env": {"BORG_UI_HOOK_TYPE": "post-restore"},
    }
    test_db.commit()
    agent = test_db.get(AgentMachine, job.agent_machine_id)
    manager = agent_job_dispatcher.agent_connection_manager
    connection = SimpleNamespace(metadata={"capabilities": ["script.run"]})
    monkeypatch.setattr(manager, "is_connected", lambda agent_machine_id: True)
    monkeypatch.setattr(manager, "get", lambda agent_machine_id: connection)

    async def uncertain_write(*args, **kwargs):
        assert kwargs["still_wanted"]()
        raise RuntimeError("socket closed after possible delivery")

    monkeypatch.setattr(manager, "send_command", uncertain_write)
    assert not await agent_job_dispatcher.dispatch_agent_job_if_connected(test_db, job)
    test_db.expire_all()
    assert test_db.get(AgentJob, job.id).payload["restore_dispatch_phase"] == "sending"

    _requeue_stale_agent_jobs(
        test_db,
        agent,
        now=datetime.now(timezone.utc),
        running_job_ids=[],
        at_hello=True,
        running_job_ids_complete=True,
    )
    test_db.expire_all()
    assert test_db.get(AgentJob, job.id).status == "claimed"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_restore_send_rechecks_deadline_after_phase_write(test_db, monkeypatch):
    from app.database.models import AgentJob
    from app.services.agent_connection_manager import AgentConnectionUnavailable

    job = _queued_job(test_db)
    job.job_type = "script"
    job.payload = {
        "job_kind": "script.run",
        "env": {"BORG_UI_HOOK_TYPE": "post-restore"},
    }
    test_db.commit()
    manager = agent_job_dispatcher.agent_connection_manager
    connection = SimpleNamespace(metadata={"capabilities": ["script.run"]})
    monkeypatch.setattr(manager, "is_connected", lambda agent_machine_id: True)
    monkeypatch.setattr(manager, "get", lambda agent_machine_id: connection)
    deadline_checks = 0

    def deadline_after_phase_write(job, now):
        nonlocal deadline_checks
        deadline_checks += 1
        return deadline_checks >= 3

    monkeypatch.setattr(
        agent_job_dispatcher,
        "_restore_hook_deadline_passed",
        deadline_after_phase_write,
    )
    sent = []

    async def send_if_wanted(*args, **kwargs):
        if not kwargs["still_wanted"]():
            raise AgentConnectionUnavailable("deadline passed before socket write")
        sent.append(kwargs["job_id"])

    monkeypatch.setattr(manager, "send_command", send_if_wanted)
    assert not await agent_job_dispatcher.dispatch_agent_job_if_connected(test_db, job)
    assert not sent
    test_db.expire_all()
    assert test_db.get(AgentJob, job.id).status == "queued"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_restore_send_withdrawn_before_write_requeues(test_db, monkeypatch):
    from unittest.mock import AsyncMock

    from app.database.models import AgentJob
    from app.services.agent_connection_manager import AgentConnectionUnavailable

    job = _queued_job(test_db)
    job.job_type = "script"
    job.payload = {
        "job_kind": "script.run",
        "env": {"BORG_UI_HOOK_TYPE": "post-restore"},
    }
    test_db.commit()
    manager = agent_job_dispatcher.agent_connection_manager
    connection = SimpleNamespace(metadata={"capabilities": ["script.run"]})
    monkeypatch.setattr(manager, "is_connected", lambda agent_machine_id: True)
    monkeypatch.setattr(manager, "get", lambda agent_machine_id: connection)
    monkeypatch.setattr(
        manager,
        "send_command",
        AsyncMock(side_effect=AgentConnectionUnavailable("withdrawn before write")),
    )

    assert not await agent_job_dispatcher.dispatch_agent_job_if_connected(test_db, job)
    test_db.expire_all()
    job = test_db.get(AgentJob, job.id)
    assert job.status == "queued"
    assert "restore_dispatch_phase" not in job.payload


@pytest.mark.unit
@pytest.mark.asyncio
async def test_restore_cancel_during_send_lock_settles_undelivered_claim(
    test_db, monkeypatch
):
    from app.database.models import AgentJob
    from app.services.agent_connection_manager import AgentConnectionUnavailable

    job = _queued_job(test_db)
    job.job_type = "script"
    job.payload = {
        "job_kind": "script.run",
        "env": {"BORG_UI_HOOK_TYPE": "post-restore"},
    }
    test_db.commit()
    manager = agent_job_dispatcher.agent_connection_manager
    connection = SimpleNamespace(metadata={"capabilities": ["script.run"]})
    monkeypatch.setattr(manager, "is_connected", lambda agent_machine_id: True)
    monkeypatch.setattr(manager, "get", lambda agent_machine_id: connection)

    async def cancel_before_socket_write(*args, **kwargs):
        test_db.query(AgentJob).filter(AgentJob.id == job.id).update(
            {AgentJob.status: "cancel_requested"}, synchronize_session=False
        )
        test_db.commit()
        raise AgentConnectionUnavailable("withdrawn before write")

    monkeypatch.setattr(manager, "send_command", cancel_before_socket_write)

    assert not await agent_job_dispatcher.dispatch_agent_job_if_connected(test_db, job)
    test_db.expire_all()
    assert test_db.get(AgentJob, job.id).status == "canceled"


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["canceled", "cancel_requested"])
async def test_a_job_that_reads_cancelled_is_not_sent(test_db, monkeypatch, status):
    """A batch dispatch reloads the next job after committing the first;
    one cancelled meanwhile is not sent."""
    from unittest.mock import AsyncMock

    from app.database.models import AgentJob

    job = _queued_job(test_db)
    job.status = status
    test_db.commit()
    send = AsyncMock()
    manager = agent_job_dispatcher.agent_connection_manager
    monkeypatch.setattr(manager, "is_connected", lambda agent_machine_id: True)
    monkeypatch.setattr(manager, "send_command", send)

    sent = await agent_job_dispatcher.dispatch_agent_job_if_connected(test_db, job)

    assert sent is False
    send.assert_not_awaited()
    test_db.expire_all()
    assert test_db.get(AgentJob, job.id).status == status


@pytest.mark.unit
@pytest.mark.asyncio
async def test_expired_restore_hook_is_not_sent_on_reconnect(test_db, monkeypatch):
    from unittest.mock import AsyncMock

    from app.database.models import AgentJob

    job = _queued_job(test_db)
    job.job_type = "script"
    job.payload = {
        "job_kind": "script.run",
        "env": {"BORG_UI_HOOK_TYPE": "post-restore"},
        "restore_hook_deadline": (
            datetime.now(timezone.utc) - timedelta(minutes=1)
        ).isoformat(),
    }
    test_db.commit()
    send = AsyncMock()
    manager = agent_job_dispatcher.agent_connection_manager
    monkeypatch.setattr(manager, "is_connected", lambda agent_machine_id: True)
    monkeypatch.setattr(manager, "send_command", send)

    assert not await agent_job_dispatcher.dispatch_agent_job_if_connected(test_db, job)
    send.assert_not_awaited()
    test_db.expire_all()
    assert test_db.get(AgentJob, job.id).status == "canceled"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_restore_cancel_is_not_sent_to_replacement_process(monkeypatch):
    from unittest.mock import AsyncMock

    manager = agent_job_dispatcher.agent_connection_manager
    connection = SimpleNamespace(
        metadata={
            "running_job_ids": [],
            "capabilities": ["script.run.cancel_after_stop"],
        }
    )
    send = AsyncMock()
    monkeypatch.setattr(manager, "get", lambda agent_machine_id: connection)
    monkeypatch.setattr(manager, "is_connected", lambda agent_machine_id: True)
    monkeypatch.setattr(manager, "send_command", send)
    job = SimpleNamespace(
        id=1646,
        agent_machine_id=17,
        payload={"env": {"BORG_UI_HOOK_TYPE": "post-restore"}},
    )

    assert not await agent_job_dispatcher.dispatch_agent_cancel_if_connected(job)
    send.assert_not_awaited()

    connection.metadata["running_job_ids"] = [job.id]
    assert await agent_job_dispatcher.dispatch_agent_cancel_if_connected(job)
    send.assert_awaited_once()

    send.reset_mock()
    connection.metadata["capabilities"] = ["script.run"]
    assert not await agent_job_dispatcher.dispatch_agent_cancel_if_connected(job)
    send.assert_not_awaited()


@pytest.mark.unit
def test_restore_cancel_report_must_name_the_claimed_attempt(test_db):
    from app.api.agents import AgentJobCanceledRequest, mark_job_canceled
    from app.database.models import AgentJob, AgentMachine

    job = _queued_job(test_db)
    job.status = "cancel_requested"
    job.claimed_at = datetime.now(timezone.utc)
    job.payload = {
        "job_kind": "script.run",
        "env": {"BORG_UI_HOOK_TYPE": "post-restore"},
        "restore_session_attempt_required": True,
    }
    test_db.commit()
    agent = test_db.get(AgentMachine, job.agent_machine_id)
    attempt = agent_job_dispatcher.agent_job_attempt(job)

    mark_job_canceled(job.id, AgentJobCanceledRequest(), agent, test_db)
    test_db.expire_all()
    assert test_db.get(AgentJob, job.id).status == "cancel_requested"

    mark_job_canceled(
        job.id, AgentJobCanceledRequest(attempt=attempt + 1), agent, test_db
    )
    test_db.expire_all()
    assert test_db.get(AgentJob, job.id).status == "cancel_requested"

    mark_job_canceled(job.id, AgentJobCanceledRequest(attempt=attempt), agent, test_db)
    test_db.expire_all()
    assert test_db.get(AgentJob, job.id).status == "canceled"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_restore_dispatch_records_attempt_requirement(test_db, monkeypatch):
    from unittest.mock import AsyncMock

    from app.database.models import AgentJob

    job = _queued_job(test_db)
    job.job_type = "script"
    job.payload = {
        "job_kind": "script.run",
        "env": {"BORG_UI_HOOK_TYPE": "post-restore"},
    }
    test_db.commit()
    connection = SimpleNamespace(
        metadata={"capabilities": ["script.run", "script.run.keepalive"]}
    )
    manager = agent_job_dispatcher.agent_connection_manager
    monkeypatch.setattr(manager, "is_connected", lambda agent_machine_id: True)
    monkeypatch.setattr(manager, "get", lambda agent_machine_id: connection)
    send = AsyncMock()
    monkeypatch.setattr(manager, "send_command", send)

    assert await agent_job_dispatcher.dispatch_agent_job_if_connected(test_db, job)
    test_db.expire_all()
    job = test_db.get(AgentJob, job.id)
    assert job.payload["restore_session_attempt_required"] is True
    assert job.payload["restore_hook_keepalive"] is True
    assert job.id in connection.metadata["dispatched_restore_job_ids"]
    assert send.await_args.kwargs["attempt"] == agent_job_dispatcher.agent_job_attempt(
        job
    )


@pytest.mark.unit
def test_polling_claim_clears_session_only_restore_guards(test_db):
    from app.api.agents import claim_job
    from app.database.models import AgentJob, AgentMachine

    job = _queued_job(test_db)
    job.job_type = "script"
    job.payload = {
        "job_kind": "script.run",
        "env": {"BORG_UI_HOOK_TYPE": "post-restore"},
        "restore_session_attempt_required": True,
        "restore_hook_keepalive": True,
        "restore_dispatch_phase": "claimed",
    }
    test_db.commit()
    agent = test_db.get(AgentMachine, job.agent_machine_id)

    claim_job(job.id, agent, test_db)

    test_db.expire_all()
    job = test_db.get(AgentJob, job.id)
    assert job.status == "claimed"
    assert job.payload.get("restore_session_attempt_required") is not True
    assert job.payload.get("restore_hook_keepalive") is not True
    assert "restore_dispatch_phase" not in job.payload


@pytest.mark.unit
def test_polling_cannot_claim_expired_restore_hook(test_db):
    from fastapi import HTTPException

    from app.api.agents import claim_job
    from app.database.models import AgentJob, AgentMachine

    job = _queued_job(test_db)
    job.job_type = "script"
    job.payload = {
        "job_kind": "script.run",
        "env": {"BORG_UI_HOOK_TYPE": "post-restore"},
        "restore_hook_deadline": (
            datetime.now(timezone.utc) - timedelta(seconds=1)
        ).isoformat(),
    }
    test_db.commit()
    agent = test_db.get(AgentMachine, job.agent_machine_id)

    with pytest.raises(HTTPException) as refusal:
        claim_job(job.id, agent, test_db)

    assert refusal.value.status_code == 409
    test_db.expire_all()
    assert test_db.get(AgentJob, job.id).status == "queued"


@pytest.mark.unit
def test_polling_skips_expired_restore_hook_before_limit(test_db):
    from app.api.agents import poll_jobs
    from app.database.models import AgentJob, AgentMachine

    expired = _queued_job(test_db)
    expired.job_type = "script"
    expired.payload = {
        "job_kind": "script.run",
        "env": {"BORG_UI_HOOK_TYPE": "post-restore"},
        "restore_hook_deadline": (
            datetime.now(timezone.utc) - timedelta(seconds=1)
        ).isoformat(),
    }
    ready = AgentJob(
        agent_machine_id=expired.agent_machine_id,
        job_type="repository",
        status="queued",
        payload={"job_kind": "repository.info"},
        created_at=datetime.utcnow(),
        updated_at=datetime.utcnow(),
    )
    test_db.add(ready)
    test_db.commit()
    agent = test_db.get(AgentMachine, expired.agent_machine_id)

    response = poll_jobs(limit=1, current_agent=agent, db=test_db)

    assert [job.id for job in response.jobs] == [ready.id]
    assert test_db.get(AgentJob, expired.id).status == "queued"


@pytest.mark.unit
def test_polling_claim_rechecks_deadline_after_claim_write(test_db, monkeypatch):
    from fastapi import HTTPException

    from app.api import agents
    from app.database.models import AgentJob, AgentMachine

    job = _queued_job(test_db)
    job.job_type = "script"
    job.payload = {
        "job_kind": "script.run",
        "env": {"BORG_UI_HOOK_TYPE": "post-restore"},
        "restore_hook_deadline": (
            datetime.now(timezone.utc) + timedelta(minutes=1)
        ).isoformat(),
    }
    test_db.commit()
    agent = test_db.get(AgentMachine, job.agent_machine_id)
    real_claim = agents._mark_agent_job_claimed

    def deadline_passes_after_claim(row, db):
        claimed = real_claim(row, db)
        row.payload = {
            **row.payload,
            "restore_hook_deadline": (
                datetime.now(timezone.utc) - timedelta(seconds=1)
            ).isoformat(),
        }
        return claimed

    monkeypatch.setattr(agents, "_mark_agent_job_claimed", deadline_passes_after_claim)

    with pytest.raises(HTTPException) as refusal:
        agents.claim_job(job.id, current_agent=agent, db=test_db)

    assert refusal.value.status_code == 409
    test_db.expire_all()
    assert test_db.get(AgentJob, job.id).status == "canceled"


@pytest.mark.unit
def test_polling_deadline_does_not_cancel_another_dispatchers_claim(
    test_db, monkeypatch
):
    from fastapi import HTTPException

    from app.api import agents
    from app.database.models import AgentJob, AgentMachine

    job = _queued_job(test_db)
    job.job_type = "script"
    job.payload = {
        "job_kind": "script.run",
        "env": {"BORG_UI_HOOK_TYPE": "post-restore"},
        "restore_hook_deadline": (
            datetime.now(timezone.utc) + timedelta(minutes=1)
        ).isoformat(),
    }
    test_db.commit()
    agent = test_db.get(AgentMachine, job.agent_machine_id)

    def other_dispatcher_wins(row, db):
        db.query(AgentJob).filter(AgentJob.id == row.id).update(
            {
                AgentJob.status: "claimed",
                AgentJob.claimed_at: datetime.now(timezone.utc),
            },
            synchronize_session=False,
        )
        row.payload = {
            **row.payload,
            "restore_hook_deadline": (
                datetime.now(timezone.utc) - timedelta(seconds=1)
            ).isoformat(),
        }
        return False

    monkeypatch.setattr(agents, "_mark_agent_job_claimed", other_dispatcher_wins)
    with pytest.raises(HTTPException) as refusal:
        agents.claim_job(
            job.id,
            current_agent=agent,
            db=test_db,
        )
    assert refusal.value.status_code == 409
    test_db.expire_all()
    assert test_db.get(AgentJob, job.id).status == "claimed"


@pytest.mark.unit
def test_losing_poll_worker_does_not_start_session_claimed_restore_hook(
    test_db, monkeypatch
):
    from fastapi import HTTPException

    from agent.borg_ui_agent.config import AgentConfig
    from agent.borg_ui_agent.runtime import AgentRuntime
    from app.api import agents
    from app.database.models import AgentMachine

    job = _queued_job(test_db)
    job.job_type = "script"
    job.payload = {
        "job_kind": "script.run",
        "env": {"BORG_UI_HOOK_TYPE": "post-restore"},
        "restore_hook_deadline": (
            datetime.now(timezone.utc) + timedelta(minutes=1)
        ).isoformat(),
    }
    test_db.commit()
    agent = test_db.get(AgentMachine, job.agent_machine_id)
    polled_job = {"id": job.id, "type": "script", "payload": dict(job.payload)}
    job.status = "claimed"
    job.claimed_at = datetime.now(timezone.utc)
    test_db.commit()

    class PollingClient:
        starts = 0

        def heartbeat(self, **kwargs):
            return {"cancel_job_ids": []}

        def poll_jobs(self, *, limit=1):
            return {"jobs": [polled_job]}

        def claim_job(self, job_id):
            return agents.claim_job(job_id, current_agent=agent, db=test_db)

        def start_job(self, job_id):
            self.starts += 1

    client = PollingClient()
    monkeypatch.setattr(
        "agent.borg_ui_agent.runtime.detect_platform",
        lambda: {"hostname": "host", "os": "linux", "arch": "amd64"},
    )
    monkeypatch.setattr("agent.borg_ui_agent.runtime.detect_borg_binaries", lambda: [])
    runtime = AgentRuntime(
        AgentConfig("https://borgui.example.com", "agt_dispatch", "secret"),
        client=client,
    )

    with pytest.raises(HTTPException) as refusal:
        runtime.run_once()
    assert refusal.value.status_code == 409
    assert client.starts == 0
    test_db.expire_all()
    assert job.status == "claimed"


@pytest.mark.unit
def test_restore_poll_claim_retry_requires_its_own_attempt(test_db):
    from fastapi import HTTPException

    from app.api import agents
    from app.database.models import AgentMachine

    job = _queued_job(test_db)
    job.job_type = "script"
    job.payload = {
        "job_kind": "script.run",
        "env": {"BORG_UI_HOOK_TYPE": "post-restore"},
        "restore_hook_deadline": (
            datetime.now(timezone.utc) + timedelta(minutes=1)
        ).isoformat(),
    }
    test_db.commit()
    agent = test_db.get(AgentMachine, job.agent_machine_id)

    first = agents.claim_job(
        job.id,
        payload=SimpleNamespace(claim_attempt="first-poller"),
        current_agent=agent,
        db=test_db,
    )
    same = agents.claim_job(
        job.id,
        payload=SimpleNamespace(claim_attempt="first-poller"),
        current_agent=agent,
        db=test_db,
    )
    with pytest.raises(HTTPException) as loser:
        agents.claim_job(
            job.id,
            payload=SimpleNamespace(claim_attempt="other-poller"),
            current_agent=agent,
            db=test_db,
        )

    assert first.status == same.status == "claimed"
    assert loser.value.status_code == 409
    test_db.expire_all()
    assert test_db.get(type(job), job.id).status == "claimed"


@pytest.mark.unit
def test_restore_poll_claim_attempt_round_trips_through_http(test_db, test_client):
    job = _queued_job(test_db)
    job.job_type = "script"
    job.payload = {
        "job_kind": "script.run",
        "env": {"BORG_UI_HOOK_TYPE": "post-restore"},
        "restore_hook_deadline": (
            datetime.now(timezone.utc) + timedelta(minutes=1)
        ).isoformat(),
    }
    test_db.commit()
    url = f"/api/agents/jobs/{job.id}/claim"
    headers = {"X-Borg-Agent-Authorization": "Bearer secret"}

    first = test_client.post(
        url, headers=headers, json={"claim_attempt": "first-poller"}
    )
    retry = test_client.post(
        url, headers=headers, json={"claim_attempt": "first-poller"}
    )
    loser = test_client.post(
        url, headers=headers, json={"claim_attempt": "other-poller"}
    )

    assert first.status_code == retry.status_code == 200
    assert loser.status_code == 409
    test_db.expire_all()
    assert job.payload["restore_poll_claim_attempt"] == "first-poller"


@pytest.mark.unit
def test_polling_deadline_settles_own_claim_when_waiter_cancels_first(
    test_db, monkeypatch
):
    from fastapi import HTTPException

    from app.api import agents
    from app.database.models import AgentJob, AgentMachine

    job = _queued_job(test_db)
    job.job_type = "script"
    job.payload = {
        "job_kind": "script.run",
        "env": {"BORG_UI_HOOK_TYPE": "post-restore"},
        "restore_hook_deadline": (
            datetime.now(timezone.utc) + timedelta(minutes=1)
        ).isoformat(),
    }
    test_db.commit()
    agent = test_db.get(AgentMachine, job.agent_machine_id)
    real_claim = agents._mark_agent_job_claimed

    def waiter_cancels_after_claim(row, db):
        claimed = real_claim(row, db)
        db.query(AgentJob).filter(AgentJob.id == row.id).update(
            {AgentJob.status: "cancel_requested"}, synchronize_session=False
        )
        row.payload = {
            **row.payload,
            "restore_hook_deadline": (
                datetime.now(timezone.utc) - timedelta(seconds=1)
            ).isoformat(),
        }
        return claimed

    monkeypatch.setattr(agents, "_mark_agent_job_claimed", waiter_cancels_after_claim)
    with pytest.raises(HTTPException) as refusal:
        agents.claim_job(job.id, current_agent=agent, db=test_db)
    assert refusal.value.status_code == 409
    test_db.expire_all()
    assert test_db.get(AgentJob, job.id).status == "canceled"
