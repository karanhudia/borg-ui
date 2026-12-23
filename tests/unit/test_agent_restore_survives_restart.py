"""A restore and a restore check an agent runs go on through a server restart.

As for a backup and for maintenance (`test_agent_backup_survives_restart.py`,
`test_agent_maintenance_survives_restart.py`): the extract runs on the agent,
so a shutdown leaves it running, and the next process waits on the same agent
job again instead of failing the operation.
"""

import asyncio
from datetime import datetime
from unittest.mock import AsyncMock

import pytest

import app.services.operations.executors.maintenance as maintenance_module
import app.services.operations.executors.restore as restore_executor
import app.services.restore_check_service as restore_check_module
import app.services.restore_service as restore_module
from app.api.agents import (
    AgentJobCompleteRequest,
    AgentJobFailRequest,
    _record_job_completion,
    _record_job_failure,
)
from app.core.security import get_password_hash
from app.database.models import (
    AgentJob,
    AgentMachine,
    Operation,
    Repository,
    SystemSettings,
)
from app.services.operations.details import restore_details
from app.services.operations.enqueue import enqueue
from app.services.operations.executors.maintenance import agent_run_cannot_stop
from app.services.operations.maintenance_start import start_inline_maintenance
from app.services.repository_executor import queue_agent_repository_operation_job
from app.services.restore_check_service import restore_check_service
from app.services.restore_hooks import RestoreHookResult
from app.services.restore_service import restore_service
from tests.unit.test_agent_maintenance_survives_restart import (  # noqa: F401
    _process,
    _restart,
    _start,
    _state,
    session_factory,
)

KINDS = ("restore", "restore_check")


def _factory_of(db):
    from sqlalchemy.orm import sessionmaker

    return sessionmaker(bind=db.get_bind())


async def _shut_down(runner) -> None:
    """A shutdown whose wait for the tasks is the drain's own bound: the
    agent's connection is closed by then, so nothing it would confirm
    arrives."""
    runner.stop()
    await runner.drain(timeout=3.0)
    await asyncio.gather(*runner.running_tasks.values(), return_exceptions=True)


def _seed(db, kind, monkeypatch):
    agent = AgentMachine(
        name="a",
        agent_id="agt_a",
        token_hash=get_password_hash("secret"),
        token_prefix="secret-a",
        status="online",
        capabilities=["repository.restore", "repository.list", "jobs.cancel"],
        agent_version="0.1.26",
        created_at=datetime.utcnow(),
    )
    db.add(agent)
    db.add(SystemSettings())
    db.commit()
    repo = Repository(
        name="r",
        path="/repos/r",
        encryption="none",
        compression="lz4",
        repository_type="local",
        mode="full",
        borg_version=1,
        executor_type="agent",
        execution_target="agent",
        agent_machine_id=agent.id,
    )
    db.add(repo)
    db.commit()
    if kind == "restore":
        op = enqueue(
            db,
            "restore",
            repository_id=repo.id,
            trigger="manual",
            params={"archive_name": "the-archive", "paths": []},
            commit=False,
        )
        db.flush()
        details = restore_details(db, op)
        details.archive = "the-archive"
        details.destination = "/restore/target"
        details.destination_type = "local"
        details.repository_type = "local"
    else:
        op = enqueue(
            db,
            "restore_check",
            repository_id=repo.id,
            trigger="manual",
            params={"full_archive": True},
        )

        async def archives(db, repository):
            return [{"name": "the-archive", "time": "2026-12-01T00:00:00"}]

        # the listing is a job of its own, ended before the extract starts
        monkeypatch.setattr(restore_check_service, "_agent_list_archives", archives)
    db.commit()
    # both services took their session factory when they were imported
    for module in (restore_module, restore_check_module):
        monkeypatch.setattr(module, "SessionLocal", _factory_of(db))
    return agent.id, op.id


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_shutdown_leaves_the_agents_extract_running(
    session_factory,  # noqa: F811
    monkeypatch,
    kind,
):
    agent_id, op_id = _seed(session_factory(), kind, monkeypatch)
    runner = _process(monkeypatch)
    job_id = await _start(session_factory, runner)

    await _shut_down(runner)

    # no cancel is owed to the agent, and the record is not ended
    assert _state(session_factory, op_id, job_id) == ("running", "running")


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_the_next_process_waits_on_the_extract_again(
    session_factory,  # noqa: F811
    monkeypatch,
    kind,
):
    agent_id, op_id = _seed(session_factory(), kind, monkeypatch)
    runner = _process(monkeypatch)
    job_id = await _start(session_factory, runner)
    # the process is killed: no drain, its row and its agent job stay
    runner._detached.add(op_id)
    for task in list(runner.running_tasks.values()):
        task.cancel()
    await asyncio.gather(*runner.running_tasks.values(), return_exceptions=True)
    db = session_factory()
    runner.release_lease(db)
    db.close()
    assert _state(session_factory, op_id, job_id) == ("running", "running")

    replacement = await _restart(session_factory, monkeypatch)

    db = session_factory()
    op = db.get(Operation, op_id)
    assert (op.status, op.error_message) == ("running", None)
    assert db.get(AgentJob, job_id).status == "running"
    assert list(replacement.running_tasks) == [op_id]
    for task in replacement.running_tasks.values():
        task.cancel()


async def _killed(factory, runner, op_id) -> None:
    """The process is killed: no drain, its row and its agent job stay."""
    runner._detached.add(op_id)
    for task in list(runner.running_tasks.values()):
        task.cancel()
    await asyncio.gather(*runner.running_tasks.values(), return_exceptions=True)
    db = factory()
    runner.release_lease(db)
    db.close()


def _give_to_another_agent(factory, capabilities) -> None:
    db = factory()
    other = AgentMachine(
        name="b",
        agent_id="agt_b",
        token_hash=get_password_hash("secret"),
        token_prefix="secret-b",
        status="online",
        capabilities=capabilities,
        agent_version="0.1.26",
        created_at=datetime.utcnow(),
    )
    db.add(other)
    db.flush()
    db.query(Repository).one().agent_machine_id = other.id
    db.commit()
    db.close()


def _record_hooks(monkeypatch) -> list[tuple[str, str | None]]:
    calls: list[tuple[str, str | None]] = []

    async def hooks(db, repository, hook_type, *, restore_result=None, **kwargs):
        calls.append((hook_type, restore_result))
        return RestoreHookResult()

    monkeypatch.setattr(restore_executor, "run_restore_hooks", hooks)
    return calls


async def _until(condition, timeout: float = 10.0) -> None:
    for _ in range(int(timeout / 0.05)):
        if condition():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("the awaited state was not reached")


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_the_extract_goes_on_through_a_restart(
    session_factory,  # noqa: F811
    monkeypatch,
    kind,
):
    agent_id, op_id = _seed(session_factory(), kind, monkeypatch)
    hooks = _record_hooks(monkeypatch)
    runner = _process(monkeypatch)
    job_id = await _start(session_factory, runner)

    await _shut_down(runner)

    assert _state(session_factory, op_id, job_id) == ("running", "running")
    assert not runner.cancel_requested
    assert not runner._drain_timed_out

    replacement = await _restart(session_factory, monkeypatch)
    assert list(replacement.running_tasks) == [op_id]
    await asyncio.sleep(0.4)
    assert _state(session_factory, op_id, job_id) == ("running", "running")

    _record_job_completion(
        job_id, AgentJobCompleteRequest(result={"return_code": 0}), agent_id
    )
    await asyncio.wait_for(replacement.running_tasks[op_id], timeout=10.0)

    assert _state(session_factory, op_id, job_id) == ("completed", "completed")
    db = session_factory()
    # the extract was not queued a second time
    assert db.query(AgentJob).count() == 1
    if kind == "restore":
        # the pre-restore hooks ran before the restart; the post-restore
        # hooks run once, after the extract the restart did not end
        assert hooks == [("pre-restore", None), ("post-restore", "success")]
    else:
        assert db.query(Repository).one().last_restore_check is not None
        log = open(db.get(Operation, op_id).log_file_path, encoding="utf-8").read()
        assert "Archive: the-archive" in log


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_failure_reported_after_the_restart_is_the_verdict(
    session_factory,  # noqa: F811
    monkeypatch,
    kind,
):
    agent_id, op_id = _seed(session_factory(), kind, monkeypatch)
    hooks = _record_hooks(monkeypatch)
    runner = _process(monkeypatch)
    job_id = await _start(session_factory, runner)
    await _shut_down(runner)
    replacement = await _restart(session_factory, monkeypatch)

    _record_job_failure(
        job_id,
        AgentJobFailRequest(error_message="borg exited with code 2", return_code=2),
        agent_id,
    )
    await asyncio.wait_for(replacement.running_tasks[op_id], timeout=10.0)

    assert _state(session_factory, op_id, job_id) == ("failed", "failed")
    error = session_factory().get(Operation, op_id).error_message or ""
    assert "borg exited with code 2" in error
    assert "interrupted by restart" not in error
    if kind == "restore":
        assert hooks[-1] == ("post-restore", "failure")


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_report_no_task_waited_for_is_recorded_after_the_restart(
    session_factory,  # noqa: F811
    monkeypatch,
    kind,
):
    """The agent's report reaches a process that has not recovered yet. It
    ends the agent job and not the operation, which only the waiting task
    does: recovery keeps the row and the task maps the verdict."""
    agent_id, op_id = _seed(session_factory(), kind, monkeypatch)
    hooks = _record_hooks(monkeypatch)
    runner = _process(monkeypatch)
    job_id = await _start(session_factory, runner)
    await _killed(session_factory, runner, op_id)

    _record_job_completion(
        job_id, AgentJobCompleteRequest(result={"return_code": 0}), agent_id
    )
    assert _state(session_factory, op_id, job_id) == ("running", "completed")

    replacement = await _restart(session_factory, monkeypatch)
    assert list(replacement.running_tasks) == [op_id]
    await asyncio.wait_for(replacement.running_tasks[op_id], timeout=10.0)

    assert _state(session_factory, op_id, job_id) == ("completed", "completed")
    assert session_factory().query(AgentJob).count() == 1
    if kind == "restore":
        assert hooks == [("pre-restore", None), ("post-restore", "success")]


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("reassigned", [False, True])
async def test_a_cancel_after_the_restart_reaches_the_agent(
    session_factory,  # noqa: F811
    monkeypatch,
    kind,
    reassigned,
):
    """Also when the repository was given to another agent meanwhile: the
    cancel goes to the agent that holds the job."""
    monkeypatch.setattr(maintenance_module, "_CANCEL_POLL_SECONDS", 0.05)
    agent_id, op_id = _seed(session_factory(), kind, monkeypatch)
    hooks = _record_hooks(monkeypatch)
    runner = _process(monkeypatch)
    job_id = await _start(session_factory, runner)
    await _shut_down(runner)
    if reassigned:
        _give_to_another_agent(session_factory, ["repository.restore"])
    replacement = await _restart(session_factory, monkeypatch)
    await asyncio.sleep(0.2)

    db = session_factory()
    assert not agent_run_cannot_stop(db, db.get(Operation, op_id))
    db.close()
    assert await replacement.request_cancel(op_id)
    await _until(
        lambda: _state(session_factory, op_id, job_id)[1] == "cancel_requested"
    )
    # the agent stops Borg and reports
    db = session_factory()
    db.get(AgentJob, job_id).status = "canceled"
    db.commit()
    db.close()
    await asyncio.wait_for(replacement.running_tasks[op_id], timeout=10.0)

    assert _state(session_factory, op_id, job_id) == ("cancelled", "canceled")
    if kind == "restore":
        assert hooks[-1] == ("post-restore", "failure")


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_an_operation_no_agent_job_carries_fails_as_before(
    session_factory,  # noqa: F811
    monkeypatch,
    kind,
):
    """A job queued before the restore carried a link (by an older server),
    or a restore check still at its archive listing."""
    agent_id, op_id = _seed(session_factory(), kind, monkeypatch)
    runner = _process(monkeypatch)
    job_id = await _start(session_factory, runner)
    await _killed(session_factory, runner, op_id)
    db = session_factory()
    job = db.get(AgentJob, job_id)
    operation = dict(job.payload["operation"])
    del operation["maintenance_job"]
    job.payload = {**job.payload, "operation": operation}
    db.commit()
    db.close()

    replacement = await _restart(session_factory, monkeypatch)

    assert not replacement.running_tasks
    db = session_factory()
    op = db.get(Operation, op_id)
    assert (op.status, op.error_message) == ("failed", "interrupted by restart")


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_restore_check_a_plan_run_started_is_taken_up_again(
    session_factory,  # noqa: F811
    monkeypatch,
):
    """A plan run starts its restore check inline: the row is created
    `running`, and no task of the runner carries it."""
    agent_id, _ = _seed(session_factory(), "restore", monkeypatch)
    db = session_factory()
    repository = db.query(Repository).one()
    op = start_inline_maintenance(
        db,
        repository,
        "restore_check",
        params={"archive_name": "the-archive", "full_archive": True},
        user_id=None,
    )
    db.commit()
    op_id = op.id
    job = queue_agent_repository_operation_job(
        db,
        repository,
        job_kind="repository.restore",
        operation={"archive": "the-archive", "paths": [], "target": {"type": "temp"}},
        maintenance_job_kind="restore_check",
        maintenance_job_id=op_id,
    )
    job.status = "running"
    db.commit()
    job_id = job.id
    # the queued restore of the seed is not this test's
    db.query(Operation).filter(Operation.kind == "restore").delete()
    db.commit()
    db.close()

    replacement = await _restart(session_factory, monkeypatch)
    assert list(replacement.running_tasks) == [op_id]

    _record_job_completion(
        job_id, AgentJobCompleteRequest(result={"return_code": 0}), agent_id
    )
    await asyncio.wait_for(replacement.running_tasks[op_id], timeout=10.0)

    assert _state(session_factory, op_id, job_id) == ("completed", "completed")
    assert session_factory().query(AgentJob).count() == 1


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_cancel_finds_a_queued_restore_job_no_task_has_registered(
    session_factory,  # noqa: F811
    monkeypatch,
):
    """An agent that would not stop a running Borg: the restore is
    cancellable while its job is queued, also before the task that takes
    the restore up again has told the service which job it waits on."""
    agent_id, op_id = _seed(session_factory(), "restore", monkeypatch)
    runner = _process(monkeypatch)
    job_id = await _start(session_factory, runner)
    await _killed(session_factory, runner, op_id)
    db = session_factory()
    db.get(AgentMachine, agent_id).capabilities = ["repository.restore"]
    db.get(AgentJob, job_id).status = "queued"
    db.commit()
    assert op_id not in restore_service.agent_restore_jobs

    assert not agent_run_cannot_stop(db, db.get(Operation, op_id))

    assert db.get(AgentJob, job_id).status == "canceled"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_the_restore_cancel_route_finds_the_job_before_the_task_does(
    session_factory,  # noqa: F811
    monkeypatch,
):
    """The route cancels through the service and writes `cancelled` itself.
    Right after a restart the task has not told the service which job the
    restore waits on."""
    agent_id, op_id = _seed(session_factory(), "restore", monkeypatch)
    hooks = _record_hooks(monkeypatch)
    runner = _process(monkeypatch)
    job_id = await _start(session_factory, runner)
    await _shut_down(runner)
    replacement = await _restart(session_factory, monkeypatch)
    assert op_id not in restore_service.agent_restore_jobs

    assert await replacement.request_cancel(op_id)
    # no session of the agent here: the request is on the job, where its
    # next heartbeat reads it
    await restore_service.cancel_restore(op_id)
    db = session_factory()
    db.get(Operation, op_id).status = "cancelled"
    db.commit()
    assert db.get(AgentJob, job_id).status == "cancel_requested"
    db.close()

    await asyncio.wait_for(replacement.running_tasks[op_id], timeout=10.0)

    assert _state(session_factory, op_id, job_id) == ("cancelled", "cancel_requested")
    assert hooks[-1] == ("post-restore", "failure")


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_restore_cancelled_while_no_task_waited_stops_the_agent(
    session_factory,  # noqa: F811
    monkeypatch,
):
    agent_id, op_id = _seed(session_factory(), "restore", monkeypatch)
    _record_hooks(monkeypatch)
    runner = _process(monkeypatch)
    job_id = await _start(session_factory, runner)
    await _shut_down(runner)
    replacement = await _restart(session_factory, monkeypatch)
    # a cancel that wrote the row and did not reach the job
    db = session_factory()
    db.get(Operation, op_id).status = "cancelled"
    db.commit()
    db.close()

    await asyncio.wait_for(replacement.running_tasks[op_id], timeout=10.0)

    assert _state(session_factory, op_id, job_id) == ("cancelled", "cancel_requested")


@pytest.mark.unit
@pytest.mark.asyncio
async def test_an_ended_job_of_another_kind_is_not_the_restores(
    session_factory,  # noqa: F811
    monkeypatch,
):
    agent_id, op_id = _seed(session_factory(), "restore", monkeypatch)
    runner = _process(monkeypatch)
    job_id = await _start(session_factory, runner)
    await _killed(session_factory, runner, op_id)
    db = session_factory()
    job = db.get(AgentJob, job_id)
    operation = dict(job.payload["operation"])
    operation["maintenance_job"] = {**operation["maintenance_job"], "kind": "check"}
    job.payload = {**job.payload, "operation": operation}
    job.status = "completed"
    db.commit()
    db.close()

    replacement = await _restart(session_factory, monkeypatch)

    assert not replacement.running_tasks
    assert _state(session_factory, op_id, job_id)[0] == "failed"


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_repository_given_to_another_agent_keeps_its_running_extract(
    session_factory,  # noqa: F811
    monkeypatch,
    kind,
):
    agent_id, op_id = _seed(session_factory(), kind, monkeypatch)
    _record_hooks(monkeypatch)
    runner = _process(monkeypatch)
    job_id = await _start(session_factory, runner)
    await _killed(session_factory, runner, op_id)
    db = session_factory()
    other = AgentMachine(
        name="b",
        agent_id="agt_b",
        token_hash=get_password_hash("secret"),
        token_prefix="secret-b",
        status="online",
        capabilities=["repository.restore", "repository.list", "jobs.cancel"],
        agent_version="0.1.26",
        created_at=datetime.utcnow(),
    )
    db.add(other)
    db.flush()
    db.query(Repository).one().agent_machine_id = other.id
    db.commit()
    db.close()

    replacement = await _restart(session_factory, monkeypatch)
    assert list(replacement.running_tasks) == [op_id]

    _record_job_completion(
        job_id, AgentJobCompleteRequest(result={"return_code": 0}), agent_id
    )
    await asyncio.wait_for(replacement.running_tasks[op_id], timeout=10.0)

    assert _state(session_factory, op_id, job_id) == ("completed", "completed")
    assert session_factory().query(AgentJob).count() == 1


@pytest.mark.unit
@pytest.mark.asyncio
async def test_the_cancel_guard_asks_the_agent_that_holds_the_restore(
    session_factory,  # noqa: F811
    monkeypatch,
):
    """The repository went to an agent that stops Borg on a cancel; the
    extract runs on the one before it, which does not."""
    agent_id, op_id = _seed(session_factory(), "restore", monkeypatch)
    runner = _process(monkeypatch)
    job_id = await _start(session_factory, runner)
    await _killed(session_factory, runner, op_id)
    db = session_factory()
    db.get(AgentMachine, agent_id).capabilities = ["repository.restore"]
    other = AgentMachine(
        name="b",
        agent_id="agt_b",
        token_hash=get_password_hash("secret"),
        token_prefix="secret-b",
        status="online",
        capabilities=["repository.restore", "jobs.cancel"],
        agent_version="0.1.26",
        created_at=datetime.utcnow(),
    )
    db.add(other)
    db.flush()
    db.query(Repository).one().agent_machine_id = other.id
    db.commit()

    assert agent_run_cannot_stop(db, db.get(Operation, op_id))

    assert db.get(AgentJob, job_id).status == "running"


def _give_to_the_server(factory) -> None:
    db = factory()
    repository = db.query(Repository).one()
    repository.executor_type = "server"
    repository.execution_target = "server"
    db.commit()
    db.close()


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_cancel_reaches_the_agent_of_a_repository_given_to_the_server(
    session_factory,  # noqa: F811
    monkeypatch,
    kind,
):
    """The repository's executor was switched while the extract ran: the
    job is still the agent's, and so is the cancel."""
    monkeypatch.setattr(maintenance_module, "_CANCEL_POLL_SECONDS", 0.05)
    agent_id, op_id = _seed(session_factory(), kind, monkeypatch)
    _record_hooks(monkeypatch)
    runner = _process(monkeypatch)
    job_id = await _start(session_factory, runner)
    await _shut_down(runner)
    _give_to_the_server(session_factory)
    replacement = await _restart(session_factory, monkeypatch)
    assert list(replacement.running_tasks) == [op_id]
    await asyncio.sleep(0.2)

    assert await replacement.request_cancel(op_id)
    await _until(
        lambda: _state(session_factory, op_id, job_id)[1] == "cancel_requested"
    )
    db = session_factory()
    db.get(AgentJob, job_id).status = "canceled"
    db.commit()
    db.close()
    await asyncio.wait_for(replacement.running_tasks[op_id], timeout=10.0)

    assert _state(session_factory, op_id, job_id) == ("cancelled", "canceled")


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_the_cancel_guard_asks_the_agent_of_a_repository_given_to_the_server(
    session_factory,  # noqa: F811
    monkeypatch,
    kind,
):
    agent_id, op_id = _seed(session_factory(), kind, monkeypatch)
    runner = _process(monkeypatch)
    job_id = await _start(session_factory, runner)
    await _killed(session_factory, runner, op_id)
    _give_to_the_server(session_factory)
    db = session_factory()
    db.get(AgentJob, job_id).status = "running"
    db.commit()

    assert not agent_run_cannot_stop(db, db.get(Operation, op_id))

    db.get(AgentMachine, agent_id).capabilities = ["repository.restore"]
    db.commit()
    assert agent_run_cannot_stop(db, db.get(Operation, op_id))
    db.close()


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_the_cancel_that_took_effect_is_read_from_the_agent_that_held_the_job(
    session_factory,  # noqa: F811
    monkeypatch,
    kind,
):
    agent_id, op_id = _seed(session_factory(), kind, monkeypatch)
    runner = _process(monkeypatch)
    job_id = await _start(session_factory, runner)
    await _killed(session_factory, runner, op_id)
    _give_to_another_agent(session_factory, ["repository.restore", "jobs.cancel"])
    db = session_factory()
    repository = db.query(Repository).one()
    took_effect = maintenance_module._agent_cancel_took_effect

    db.get(AgentJob, job_id).status = "running"
    db.commit()
    assert not took_effect(db, repository, db.get(Operation, op_id))

    db.get(AgentJob, job_id).status = "canceled"
    db.commit()
    assert took_effect(db, repository, db.get(Operation, op_id))
    db.close()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_restore_check_taken_up_later_finished_when_its_job_did(
    session_factory,  # noqa: F811
    monkeypatch,
):
    agent_id, op_id = _seed(session_factory(), "restore_check", monkeypatch)
    runner = _process(monkeypatch)
    job_id = await _start(session_factory, runner)
    await _killed(session_factory, runner, op_id)
    _record_job_completion(
        job_id, AgentJobCompleteRequest(result={"return_code": 0}), agent_id
    )
    finished = datetime(2026, 1, 2, 3, 4, 5)
    db = session_factory()
    db.get(AgentJob, job_id).completed_at = finished
    db.commit()
    db.close()

    replacement = await _restart(session_factory, monkeypatch)
    await asyncio.wait_for(replacement.running_tasks[op_id], timeout=10.0)

    db = session_factory()
    assert db.get(Operation, op_id).status == "completed"
    assert db.query(Repository).one().last_restore_check == finished
    db.close()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_resumed_canary_check_logs_the_locations_it_looks_in(
    session_factory,  # noqa: F811
    monkeypatch,
    tmp_path,
):
    """Not the pattern that covers them in the agent job (#1747)."""
    monkeypatch.setattr(restore_check_service, "log_dir", tmp_path)
    monkeypatch.setattr(
        restore_check_module.NotificationService,
        "send_restore_check_completion",
        AsyncMock(),
    )
    agent_id, op_id = _seed(session_factory(), "restore_check", monkeypatch)
    runner = _process(monkeypatch)
    job_id = await _start(session_factory, runner)
    await _killed(session_factory, runner, op_id)
    db = session_factory()
    db.get(AgentJob, job_id).payload = {
        **db.get(AgentJob, job_id).payload,
        "operation": {
            **db.get(AgentJob, job_id).payload["operation"],
            "paths": ["re:^(?:current|legacy)(?:/|$)"],
            "verify": {
                "kind": "canary",
                "manifest_candidates": [
                    "current/manifest.json",
                    "legacy/manifest.json",
                ],
            },
        },
    }
    db.commit()
    db.close()

    replacement = await _restart(session_factory, monkeypatch)
    _record_job_completion(
        job_id,
        AgentJobCompleteRequest(
            result={"return_code": 0, "verification": {"status": "verified"}}
        ),
        agent_id,
    )
    await asyncio.wait_for(replacement.running_tasks[op_id], timeout=10.0)

    db = session_factory()
    assert db.get(Operation, op_id).status == "completed"
    db.close()
    (log,) = tmp_path.glob("restore_check_job_*.log")
    lines = log.read_text().splitlines()
    assert "Mode: Canary" in lines
    assert "Restore paths: current, legacy" in lines


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_resumed_restore_check_logs_what_its_job_was_queued_with(
    session_factory,  # noqa: F811
    monkeypatch,
    tmp_path,
):
    """The log and the notification name what the agent job extracts, not
    what the check's row and the repository's defaults say by now."""
    monkeypatch.setattr(restore_check_service, "log_dir", tmp_path)
    sent: list[dict] = []

    async def notify(**fields):
        sent.append(fields)

    monkeypatch.setattr(
        restore_check_module.NotificationService,
        "send_restore_check_completion",
        notify,
    )
    agent_id, op_id = _seed(session_factory(), "restore_check", monkeypatch)
    runner = _process(monkeypatch)
    job_id = await _start(session_factory, runner)
    await _killed(session_factory, runner, op_id)
    db = session_factory()
    db.get(AgentJob, job_id).payload = {
        **db.get(AgentJob, job_id).payload,
        "operation": {
            **db.get(AgentJob, job_id).payload["operation"],
            "paths": ["etc/hosts"],
        },
    }
    db.commit()
    db.close()

    replacement = await _restart(session_factory, monkeypatch)
    _record_job_completion(
        job_id, AgentJobCompleteRequest(result={"return_code": 0}), agent_id
    )
    await asyncio.wait_for(replacement.running_tasks[op_id], timeout=10.0)

    (log,) = tmp_path.glob("restore_check_job_*.log")
    lines = log.read_text().splitlines()
    assert "Mode: Probe Paths" in lines
    assert "Restore paths: etc/hosts" in lines
    assert "Mode: Full Archive" not in lines
    (notification,) = sent
    assert notification["mode"] == "probe_paths"
    assert notification["probe_paths"] == ["etc/hosts"]
    assert notification["full_archive"] is False
