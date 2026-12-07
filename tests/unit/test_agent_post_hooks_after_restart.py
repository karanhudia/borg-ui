"""Post-backup hooks of an agent repository a server restart got in the way of.

Each hook leaves a record linked to the agent job that runs it, and that
job ends on the agent whatever becomes of the server. So the next process
finishes the hooks from the records: one that ended counts, one in flight
is waited for, and only one that never started runs. A shutdown that
outlasts the hooks leaves the backup as its agent reported it.
"""

import asyncio
import contextlib
from datetime import datetime, timedelta, timezone

import pytest

import app.services.agent_repository_hooks as agent_repository_hooks
import app.api.agents as agents_api
from app.api.agents import (
    AgentJobFailRequest,
    _append_agent_job_log,
    _finish_linked_backup_job,
    _record_job_completion,
    _record_job_failure,
)
from app.database.models import (
    AgentJob,
    AgentMachine,
    Operation,
    RepositoryScript,
    ScriptExecution,
)
from app.services.agent_repository_hooks import AgentHookResult
from app.services.operations.backup_facade import failed_after_create
from app.services.agent_presence import AGENT_OFFLINE_SKIP_REASON
from app.services.operations.executors import backup as backup_executor
from app.services.repository_executor import SCRIPT_AGENT_JOB_TYPE
from tests.unit.test_agent_backup_survives_restart import (  # noqa: F401
    COMPLETED,
    _ended,
    _process,
    _restart,
    _seed,
    _shut_down,
    _start_agent_backup,
    _state,
    chains,
    session_factory,
)
from tests.unit.test_agent_late_cancel_keeps_finished_work import (
    _agent_confirms_the_cancel,
    _cancel_reaches_the_agent_job,
)

BORG_FAILED = AgentJobFailRequest(
    error_message="borg exited with code 2", return_code=2
)


class _Agent:
    """Stands in for the agent running scripts: takes each queued script
    job, notes the script and the result it was told, and ends the job with
    the return code given for the script, unless it is to hold it."""

    def __init__(self, factory, *, hold=(), return_codes=None):
        self.factory = factory
        self.hold = set(hold)
        self.return_codes = return_codes or {}
        self.ran: list[tuple[str, str]] = []

    def _end(self, job) -> None:
        name = job.payload["script"]["name"]
        job.status = "completed"
        job.result = {"return_code": self.return_codes.get(name, 0)}

    def step(self) -> None:
        db = self.factory()
        try:
            for job in db.query(AgentJob).filter(
                AgentJob.job_type == SCRIPT_AGENT_JOB_TYPE
            ):
                name = job.payload["script"]["name"]
                if job.status == "queued":
                    self.ran.append((name, job.payload["env"]["BORG_UI_BACKUP_STATUS"]))
                    job.status = "running"
                if job.status == "running" and name not in self.hold:
                    self._end(job)
            db.commit()
        finally:
            db.close()

    def release(self, name: str) -> None:
        self.hold.discard(name)

    async def holds(self, name: str) -> None:
        """Wait until the script's job is running on the agent."""
        for _ in range(200):
            db = self.factory()
            try:
                if any(
                    job.payload["script"]["name"] == name and job.status == "running"
                    for job in db.query(AgentJob).filter(
                        AgentJob.job_type == SCRIPT_AGENT_JOB_TYPE
                    )
                ):
                    return
            finally:
                db.close()
            await asyncio.sleep(0.05)
        raise AssertionError(f"the agent never got '{name}'")


@contextlib.asynccontextmanager
async def _agent(factory, **kwargs):
    agent = _Agent(factory, **kwargs)

    async def serve():
        while True:
            agent.step()
            await asyncio.sleep(0.02)

    task = asyncio.create_task(serve())
    try:
        yield agent
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def _assign(factory, op_id, *names, **columns) -> None:
    """Post-backup hooks for the backup's repository, in this order."""
    db = factory()
    try:
        operation = db.get(Operation, op_id)
        agent = db.query(AgentMachine).one()
        agent.capabilities = [*agent.capabilities, "script.run"]
        taken = db.query(RepositoryScript).count()
        columns.setdefault("enabled", True)
        for order, name in enumerate(names, start=taken + 1):
            db.add(
                RepositoryScript(
                    repository_id=operation.repository_id,
                    agent_script_name=name,
                    hook_type="post-backup",
                    execution_order=order,
                    **columns,
                )
            )
        db.commit()
    finally:
        db.close()


def _record(
    factory,
    op_id,
    name,
    *,
    status,
    heard=None,
    hook_type="post-backup",
    started_at=None,
    job_status=None,
):
    """The record a hook left: ended as `status`; with `heard`, queued on
    the agent with that result; `running` without it, never queued."""
    db = factory()
    try:
        operation = db.get(Operation, op_id)
        job_id = None
        if heard is not None:
            job = AgentJob(
                agent_machine_id=db.query(AgentMachine).one().id,
                job_type=SCRIPT_AGENT_JOB_TYPE,
                status=job_status
                or ("running" if status == "running" else "completed"),
                payload={
                    "script": {"name": name},
                    "env": {"BORG_UI_BACKUP_STATUS": heard},
                },
                created_at=datetime.utcnow(),
                updated_at=datetime.utcnow(),
            )
            db.add(job)
            db.flush()
            job_id = job.id
        db.add(
            ScriptExecution(
                agent_script_name=name,
                repository_id=operation.repository_id,
                operation_id=op_id,
                agent_job_id=job_id,
                hook_type=hook_type,
                status=status,
                error_message=(
                    f"Repository {hook_type} agent script '{name}' failed "
                    "with exit code 2"
                    if status == "failed"
                    else None
                ),
                started_at=started_at or datetime.utcnow(),
                triggered_by="backup",
            )
        )
        db.commit()
    finally:
        db.close()


async def _backup_reported_to_a_process_not_recovered(factory, monkeypatch, report):
    """The agent's report ends the backup with no task behind it: the next
    process's recovery owes it the rest."""
    agent_id, op_id = _seed(factory(), skip_hooks=False)
    runner = _process(monkeypatch)
    job_id = await _start_agent_backup(factory, runner)
    await _shut_down(runner)
    _process(monkeypatch)  # serving, not recovered yet
    report(job_id, agent_id)
    return runner, op_id, job_id


def _records(factory, op_id) -> list[tuple[str, str, bool]]:
    db = factory()
    try:
        return [
            (row.agent_script_name, row.status, row.agent_job_id is not None)
            for row in db.query(ScriptExecution)
            .filter(
                ScriptExecution.operation_id == op_id,
                ScriptExecution.hook_type == "post-backup",
            )
            .order_by(ScriptExecution.id)
        ]
    finally:
        db.close()


def _operation(factory, op_id) -> Operation:
    db = factory()
    try:
        operation = db.get(Operation, op_id)
        db.expunge(operation)
        return operation
    finally:
        db.close()


async def _backup_reported_done(factory, monkeypatch, *names, **columns):
    """A backup with post-backup hooks whose agent reported it completed:
    its task goes on to the hooks."""
    agent_id, op_id = _seed(factory(), skip_hooks=False)
    _assign(factory, op_id, *names, **columns)
    runner = _process(monkeypatch)
    job_id = await _start_agent_backup(factory, runner)
    _record_job_completion(job_id, COMPLETED, agent_id)
    return runner, op_id, job_id


def _process_dies_at(monkeypatch, runner, op_id, target, attribute):
    """The process is killed when the backup's task reaches the call: the
    task ends there and writes nothing more."""
    real = getattr(target, attribute)

    async def die(*args, **kwargs):
        runner._detached.add(op_id)
        raise asyncio.CancelledError()

    monkeypatch.setattr(target, attribute, die)
    return lambda: monkeypatch.setattr(target, attribute, real)


def _process_dies_before_hook(monkeypatch, runner, op_id, name):
    real = agent_repository_hooks._run_one

    async def run_one(db, repository, agent, rs, **kwargs):
        if rs.agent_script_name == name:
            runner._detached.add(op_id)
            raise asyncio.CancelledError()
        return await real(db, repository, agent, rs, **kwargs)

    monkeypatch.setattr(agent_repository_hooks, "_run_one", run_one)
    return lambda: monkeypatch.setattr(agent_repository_hooks, "_run_one", real)


async def _kill(runner, op_id) -> None:
    """The process is killed while the backup's task waits."""
    task = runner.running_tasks[op_id]
    runner._detached.add(op_id)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def _dead(runner, op_id) -> None:
    task = runner.running_tasks.get(op_id)
    if task is not None:
        await asyncio.wait_for(
            asyncio.gather(task, return_exceptions=True), timeout=10.0
        )


async def _next_process(factory, monkeypatch, runner):
    db = factory()
    try:
        # a killed process's lease runs out; a shutdown that timed out keeps it
        runner.release_lease(db)
    finally:
        db.close()
    return await _restart(factory, monkeypatch)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_post_hook_that_had_not_started_runs_after_the_restart(
    session_factory,  # noqa: F811
    monkeypatch,
    chains,  # noqa: F811
):
    """Two post-backup hooks; the process was killed after the first one
    ended and before the second one started. The second one still runs,
    the first one is not run again."""
    async with _agent(session_factory) as agent:
        runner, op_id, job_id = await _backup_reported_done(
            session_factory, monkeypatch, "start-db", "report"
        )
        restore = _process_dies_before_hook(monkeypatch, runner, op_id, "report")
        await _dead(runner, op_id)
        restore()
        assert agent.ran == [("start-db", "success")]
        assert _operation(session_factory, op_id).result is None

        replacement = await _next_process(session_factory, monkeypatch, runner)
        await _ended(replacement, op_id)

        assert agent.ran == [("start-db", "success"), ("report", "success")]
        assert _records(session_factory, op_id) == [
            ("start-db", "completed", True),
            ("report", "completed", True),
        ]
        operation = _operation(session_factory, op_id)
        assert (operation.status, operation.result is not None) == ("completed", True)
        assert chains == [op_id]

        # a second restart owes the backup nothing
        again = await _next_process(session_factory, monkeypatch, replacement)
        assert not again.running_tasks
        assert len(agent.ran) == 2


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_post_hook_in_flight_is_waited_for_and_not_run_again(
    session_factory,  # noqa: F811
    monkeypatch,
    chains,  # noqa: F811
):
    """The process was killed while the agent ran the second hook. The next
    process waits for that run."""
    async with _agent(session_factory, hold={"report"}) as agent:
        runner, op_id, job_id = await _backup_reported_done(
            session_factory, monkeypatch, "start-db", "report"
        )
        await agent.holds("report")
        await _kill(runner, op_id)
        assert _records(session_factory, op_id)[1] == ("report", "running", True)

        replacement = await _next_process(session_factory, monkeypatch, runner)
        await asyncio.sleep(0.7)
        assert op_id in replacement.running_tasks
        agent.release("report")
        await _ended(replacement, op_id)

        assert agent.ran == [("start-db", "success"), ("report", "success")]
        assert _records(session_factory, op_id) == [
            ("start-db", "completed", True),
            ("report", "completed", True),
        ]
        operation = _operation(session_factory, op_id)
        assert (operation.status, operation.result is not None) == ("completed", True)
        assert chains == [op_id]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_post_hook_that_was_never_queued_runs_on_its_record(
    session_factory,  # noqa: F811
    monkeypatch,
    chains,  # noqa: F811
):
    """Killed between the hook's record and its job: nothing reached the
    agent, so the hook runs, and its record is the one it left."""
    async with _agent(session_factory) as agent:
        runner, op_id, job_id = await _backup_reported_done(
            session_factory, monkeypatch, "start-db", "report"
        )
        restore = _process_dies_before_hook(monkeypatch, runner, op_id, "report")
        await _dead(runner, op_id)
        restore()
        _record(session_factory, op_id, "report", status="running")

        replacement = await _next_process(session_factory, monkeypatch, runner)
        await _ended(replacement, op_id)

        assert agent.ran == [("start-db", "success"), ("report", "success")]
        assert _records(session_factory, op_id) == [
            ("start-db", "completed", True),
            ("report", "completed", True),
        ]
        assert _operation(session_factory, op_id).status == "completed"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_hooks_that_all_ended_leave_only_the_result_owed(
    session_factory,  # noqa: F811
    monkeypatch,
    chains,  # noqa: F811
):
    """Killed after the last hook and before the backup's end was written."""
    async with _agent(session_factory) as agent:
        runner, op_id, job_id = await _backup_reported_done(
            session_factory, monkeypatch, "start-db", "report"
        )
        restore = _process_dies_before_hook(monkeypatch, runner, op_id, "report")
        await _dead(runner, op_id)
        restore()
        _record(session_factory, op_id, "report", status="completed", heard="success")

        replacement = await _next_process(session_factory, monkeypatch, runner)
        await _ended(replacement, op_id)

        assert agent.ran == [("start-db", "success")]
        operation = _operation(session_factory, op_id)
        assert (operation.status, operation.result is not None) == ("completed", True)
        assert chains == [op_id]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_hook_that_failed_before_the_restart_still_fails_the_backup(
    session_factory,  # noqa: F811
    monkeypatch,
    chains,  # noqa: F811
):
    """The outcome of a hook that ended counts as if it had just run."""
    async with _agent(session_factory) as agent:
        runner, op_id, job_id = await _backup_reported_done(
            session_factory,
            monkeypatch,
            "start-db",
            "report",
            continue_on_error=False,
        )
        restore = _process_dies_before_hook(monkeypatch, runner, op_id, "report")
        await _dead(runner, op_id)
        restore()
        _record(session_factory, op_id, "report", status="failed", heard="success")

        replacement = await _next_process(session_factory, monkeypatch, runner)
        await _ended(replacement, op_id)

        assert agent.ran == [("start-db", "success")]
        operation = _operation(session_factory, op_id)
        assert failed_after_create(operation.status, operation.error_message)

        # its hooks ended: nothing is owed after the next restart either
        again = await _next_process(session_factory, monkeypatch, replacement)
        assert not again.running_tasks
        assert len(agent.ran) == 1


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_warning_the_hooks_left_does_not_make_other_hooks_due(
    session_factory,  # noqa: F811
    monkeypatch,
    chains,  # noqa: F811
):
    """The hooks were told `success`; one of them warned, which made the
    backup one with warnings before the process was killed. A hook that
    runs on a warning only was not due and does not run after the restart."""
    async with _agent(session_factory, return_codes={"start-db": 1}) as agent:
        agent_id, op_id = _seed(session_factory(), skip_hooks=False)
        _assign(session_factory, op_id, "start-db")
        _assign(session_factory, op_id, "on-warning", custom_run_on="warning")
        runner = _process(monkeypatch)
        restore = _process_dies_at(
            monkeypatch, runner, op_id, backup_executor, "notify_backup_job_finished"
        )
        job_id = await _start_agent_backup(session_factory, runner)
        _record_job_completion(job_id, COMPLETED, agent_id)
        await _dead(runner, op_id)
        restore()
        operation = _operation(session_factory, op_id)
        assert (operation.status, operation.result) == (
            "completed_with_warnings",
            None,
        )

        replacement = await _next_process(session_factory, monkeypatch, runner)
        await _ended(replacement, op_id)

        assert agent.ran == [("start-db", "success")]
        operation = _operation(session_factory, op_id)
        assert operation.status == "completed_with_warnings"
        assert operation.result is not None
        assert "exit code 1" in operation.error_message
        assert chains == [op_id]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_script_assigned_twice_runs_as_often_as_it_is_assigned(
    session_factory,  # noqa: F811
    monkeypatch,
    chains,  # noqa: F811
):
    """Records are matched to assignments by count: the one record of the
    script covers its first assignment, the second one still runs."""
    async with _agent(session_factory, hold={"sync"}) as agent:
        runner, op_id, job_id = await _backup_reported_done(
            session_factory, monkeypatch, "sync", "sync"
        )
        await agent.holds("sync")
        await _kill(runner, op_id)

        replacement = await _next_process(session_factory, monkeypatch, runner)
        agent.release("sync")
        await _ended(replacement, op_id)

        assert agent.ran == [("sync", "success"), ("sync", "success")]
        assert _records(session_factory, op_id) == [
            ("sync", "completed", True),
            ("sync", "completed", True),
        ]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_failed_backup_gets_the_cleanup_hooks_it_still_lacks(
    session_factory,  # noqa: F811
    monkeypatch,
    chains,  # noqa: F811
):
    """A failed backup whose pre-backup hook ran: the process was killed
    between its two post-backup hooks. The second one runs with the
    failure the first one heard."""
    async with _agent(session_factory) as agent:
        agent_id, op_id = _seed(session_factory(), skip_hooks=False)
        _assign(session_factory, op_id, "start-db", "report")
        runner = _process(monkeypatch)
        job_id = await _start_agent_backup(session_factory, runner)
        _record(
            session_factory,
            op_id,
            "stop-db",
            status="completed",
            hook_type="pre-backup",
        )
        await _shut_down(runner)
        _process(monkeypatch)  # serving, not recovered yet
        _record_job_failure(job_id, BORG_FAILED, agent_id)
        _record(session_factory, op_id, "start-db", status="completed", heard="failure")

        replacement = await _next_process(session_factory, monkeypatch, runner)
        await _ended(replacement, op_id)

        assert agent.ran == [("report", "failure")]
        assert _state(session_factory, op_id, job_id) == ("failed", "failed")

        again = await _next_process(session_factory, monkeypatch, replacement)
        assert not again.running_tasks


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_hook_assigned_after_a_failed_backup_is_not_one_it_lacks(
    session_factory,  # noqa: F811
    monkeypatch,
    chains,  # noqa: F811
):
    """A failed backup carries no mark of its task's end. A hook assigned
    after it ended was never due for it and is not run at the next restart."""
    async with _agent(session_factory) as agent:
        agent_id, op_id = _seed(session_factory(), skip_hooks=False)
        _assign(session_factory, op_id, "start-db")
        runner = _process(monkeypatch)
        job_id = await _start_agent_backup(session_factory, runner)
        _record(
            session_factory,
            op_id,
            "stop-db",
            status="completed",
            hook_type="pre-backup",
        )
        await _shut_down(runner)
        _process(monkeypatch)
        _record_job_failure(job_id, BORG_FAILED, agent_id)
        _record(session_factory, op_id, "start-db", status="completed", heard="failure")
        _assign(session_factory, op_id, "report")
        db = session_factory()
        added = db.query(RepositoryScript).filter_by(agent_script_name="report").one()
        added.created_at = db.get(Operation, op_id).completed_at + timedelta(minutes=5)
        db.commit()
        db.close()

        replacement = await _next_process(session_factory, monkeypatch, runner)

        assert not replacement.running_tasks
        assert agent.ran == []


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_late_log_line_does_not_make_a_hook_assigned_since_due(
    session_factory,  # noqa: F811
    monkeypatch,
    chains,  # noqa: F811
):
    """A log line the agent sends after its backup ended moves the job's
    last write. A hook assigned before that line, but after the end, was
    still never due for the backup and is not run at the next restart."""
    async with _agent(session_factory) as agent:
        agent_id, op_id = _seed(session_factory(), skip_hooks=False)
        _assign(session_factory, op_id, "start-db")
        runner = _process(monkeypatch)
        job_id = await _start_agent_backup(session_factory, runner)
        _record(
            session_factory,
            op_id,
            "stop-db",
            status="completed",
            hook_type="pre-backup",
        )
        await _shut_down(runner)
        _process(monkeypatch)
        _record_job_failure(job_id, BORG_FAILED, agent_id)
        _assign(session_factory, op_id, "report")

        db = session_factory()
        try:
            job = db.get(AgentJob, job_id)
            ended_at = job.updated_at
            added = (
                db.query(RepositoryScript).filter_by(agent_script_name="report").one()
            )
            added.created_at = ended_at + timedelta(minutes=5)
            db.commit()
            assert added.created_at > job.completed_at
            assert (
                backup_executor.POST_HOOKS_CHOSEN not in db.get(Operation, op_id).params
            )
            with monkeypatch.context() as late_clock:
                late_clock.setattr(
                    agents_api,
                    "_now_utc",
                    lambda: (ended_at + timedelta(minutes=10)).replace(
                        tzinfo=timezone.utc
                    ),
                )
                assert _append_agent_job_log(
                    job, db, sequence=0, stream="stdout", message="late line"
                )
                db.commit()
            assert job.updated_at > added.created_at
        finally:
            db.close()

        replacement = await _next_process(session_factory, monkeypatch, runner)
        await _ended(replacement, op_id)

        assert agent.ran == [("start-db", "failure")]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_the_server_time_of_the_agents_outcome_is_kept_once(
    session_factory,  # noqa: F811
    monkeypatch,
    chains,  # noqa: F811
):
    """The backup keeps the server's time of the agent's outcome, not the
    time the agent reported, and a second pass does not move it."""
    agent_id, op_id = _seed(session_factory(), skip_hooks=False)
    runner = _process(monkeypatch)
    job_id = await _start_agent_backup(session_factory, runner)
    await _shut_down(runner)
    _process(monkeypatch)
    outcome_time = datetime(2030, 1, 1, tzinfo=timezone.utc)
    reported_time = datetime(2029, 1, 1, tzinfo=timezone.utc)
    payload = COMPLETED.model_copy(update={"completed_at": reported_time})
    with monkeypatch.context() as outcome_clock:
        outcome_clock.setattr(agents_api, "_now_utc", lambda: outcome_time)
        assert _record_job_completion(job_id, payload, agent_id)[0]

    db = session_factory()
    try:
        operation = db.get(Operation, op_id)
        marker = backup_executor.AGENT_OUTCOME_APPLIED_AT
        assert operation.params[marker] == outcome_time.isoformat()
        job = db.get(AgentJob, job_id)
        with monkeypatch.context() as later_clock:
            later_clock.setattr(
                agents_api, "_now_utc", lambda: outcome_time + timedelta(hours=1)
            )
            _finish_linked_backup_job(
                job, db, status_value="completed", completed_at=reported_time
            )
            db.commit()
        db.refresh(operation)
        assert operation.params[marker] == outcome_time.isoformat()
    finally:
        db.close()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_shutdown_under_the_post_hooks_keeps_the_agents_verdict(
    session_factory,  # noqa: F811
    monkeypatch,
    chains,  # noqa: F811
):
    """The agent reported the backup completed; its post-backup hook is
    still running when the shutdown's wait for the task runs out. The
    archive exists: the record stays completed."""
    started = asyncio.Event()

    async def run(db, repository, *, operation_id, hook_type, **_):
        if hook_type == "post-backup":
            started.set()
            await asyncio.sleep(60)
        return AgentHookResult()

    monkeypatch.setattr(backup_executor, "run_agent_repository_hooks", run)
    runner, op_id, job_id = await _backup_reported_done(
        session_factory, monkeypatch, "start-db"
    )
    await asyncio.wait_for(started.wait(), timeout=10.0)
    assert _state(session_factory, op_id, job_id) == ("completed", "completed")

    runner.stop()
    await runner.drain(timeout=0.2)
    await asyncio.gather(*runner.running_tasks.values(), return_exceptions=True)

    assert _state(session_factory, op_id, job_id) == ("completed", "completed")
    assert not runner.unrecorded_outcomes
    assert not runner.running_tasks


@pytest.mark.unit
@pytest.mark.asyncio
async def test_the_next_process_finishes_the_hooks_a_shutdown_cut_off(
    session_factory,  # noqa: F811
    monkeypatch,
    chains,  # noqa: F811
):
    """The shutdown does not stop the hook on the agent either: the next
    process waits for it and ends the backup with its result and chain."""
    async with _agent(session_factory, hold={"start-db"}) as agent:
        runner, op_id, job_id = await _backup_reported_done(
            session_factory, monkeypatch, "start-db", "report"
        )
        await agent.holds("start-db")

        runner.stop()
        await runner.drain(timeout=0.2)
        await asyncio.gather(*runner.running_tasks.values(), return_exceptions=True)
        assert _state(session_factory, op_id, job_id) == ("completed", "completed")
        assert _records(session_factory, op_id) == [("start-db", "running", True)]
        assert chains == []

        replacement = await _next_process(session_factory, monkeypatch, runner)
        agent.release("start-db")
        await _ended(replacement, op_id)

        assert agent.ran == [("start-db", "success"), ("report", "success")]
        operation = _operation(session_factory, op_id)
        assert (operation.status, operation.result is not None) == ("completed", True)
        assert chains == [op_id]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_hooks_after_a_late_cancel_hear_the_same_after_a_restart(
    session_factory,  # noqa: F811
    monkeypatch,
    chains,  # noqa: F811
):
    """A cancel reached the agent after its Borg had finished, and the
    shutdown came between the two hooks of the finished backup. The accepted
    cancel is gone with the process; the hooks after it hear what the first
    one heard, and the backup stays completed."""
    async with _agent(session_factory, hold={"report"}) as agent:
        agent_id, op_id = _seed(session_factory(), skip_hooks=False)
        _assign(session_factory, op_id, "start-db", "report", "notify")
        runner = _process(monkeypatch)
        job_id = await _start_agent_backup(session_factory, runner)
        await _cancel_reaches_the_agent_job(session_factory, runner, op_id, job_id)
        _record_job_completion(job_id, COMPLETED, agent_id)
        await agent.holds("report")

        runner.stop()
        await runner.drain(timeout=0.2)
        await asyncio.gather(*runner.running_tasks.values(), return_exceptions=True)
        assert _state(session_factory, op_id, job_id) == ("completed", "completed")

        replacement = await _next_process(session_factory, monkeypatch, runner)
        agent.release("report")
        await _ended(replacement, op_id)

        assert agent.ran == [
            ("start-db", "success"),
            ("report", "success"),
            ("notify", "success"),
        ]
        assert _state(session_factory, op_id, job_id) == ("completed", "completed")
        assert chains == [op_id]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_cancelled_backup_stays_cancelled_under_the_same_shutdown(
    session_factory,  # noqa: F811
    monkeypatch,
    chains,  # noqa: F811
):
    """A cancel that stopped the agent's Borg: the shutdown cuts the
    cleanup hooks off, the backup stays cancelled, and the next process
    finishes them."""
    async with _agent(session_factory, hold={"start-db"}) as agent:
        agent_id, op_id = _seed(session_factory(), skip_hooks=False)
        _assign(session_factory, op_id, "start-db")
        runner = _process(monkeypatch)
        job_id = await _start_agent_backup(session_factory, runner)
        _record(
            session_factory,
            op_id,
            "stop-db",
            status="completed",
            hook_type="pre-backup",
        )
        await _cancel_reaches_the_agent_job(session_factory, runner, op_id, job_id)
        _agent_confirms_the_cancel(session_factory, job_id)
        await agent.holds("start-db")

        runner.stop()
        await runner.drain(timeout=0.2)
        await asyncio.gather(*runner.running_tasks.values(), return_exceptions=True)
        assert _state(session_factory, op_id, job_id) == ("cancelled", "canceled")

        replacement = await _next_process(session_factory, monkeypatch, runner)
        agent.release("start-db")
        await _ended(replacement, op_id)

        assert agent.ran == [("start-db", "failure")]
        assert _records(session_factory, op_id) == [("start-db", "completed", True)]
        assert _state(session_factory, op_id, job_id) == ("cancelled", "canceled")
        assert chains == []


@pytest.mark.unit
@pytest.mark.asyncio
async def test_hooks_of_an_attempt_the_admission_deferred_do_not_count(
    session_factory,  # noqa: F811
    monkeypatch,
    chains,  # noqa: F811
):
    """An earlier attempt of the backup was deferred after its pre-backup
    hook ran, and its cleanup left a record. The attempt the agent ran
    stopped the service again: its own post-backup hook still runs."""
    async with _agent(session_factory) as agent:
        runner, op_id, job_id = await _backup_reported_to_a_process_not_recovered(
            session_factory,
            monkeypatch,
            lambda job_id, agent_id: _record_job_completion(
                job_id, COMPLETED, agent_id
            ),
        )
        _assign(session_factory, op_id, "start-db")
        db = session_factory()
        db.query(RepositoryScript).update(
            {RepositoryScript.created_at: datetime.utcnow() - timedelta(hours=2)}
        )
        db.commit()
        db.close()
        _record(
            session_factory,
            op_id,
            "start-db",
            status="completed",
            heard="failure",
            started_at=datetime.utcnow() - timedelta(hours=1),
        )

        replacement = await _next_process(session_factory, monkeypatch, runner)
        await _ended(replacement, op_id)

        assert agent.ran == [("start-db", "success")]
        assert [status for _, status, _ in _records(session_factory, op_id)] == [
            "completed",
            "completed",
        ]
        assert _operation(session_factory, op_id).status == "completed"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_hook_assigned_later_does_not_run_with_the_ones_left(
    session_factory,  # noqa: F811
    monkeypatch,
    chains,  # noqa: F811
):
    """A failed backup with a cleanup hook left unrun and another hook
    assigned after it ended: only the first one was due."""
    async with _agent(session_factory) as agent:
        runner, op_id, job_id = await _backup_reported_to_a_process_not_recovered(
            session_factory,
            monkeypatch,
            lambda job_id, agent_id: _record_job_failure(job_id, BORG_FAILED, agent_id),
        )
        _record(
            session_factory,
            op_id,
            "stop-db",
            status="completed",
            hook_type="pre-backup",
        )
        _assign(session_factory, op_id, "start-db", "report")
        db = session_factory()
        ended = db.get(Operation, op_id).completed_at
        for name, minutes in (("start-db", -5), ("report", 5)):
            db.query(RepositoryScript).filter_by(agent_script_name=name).update(
                {RepositoryScript.created_at: ended + timedelta(minutes=minutes)}
            )
        db.commit()
        db.close()

        replacement = await _next_process(session_factory, monkeypatch, runner)
        await _ended(replacement, op_id)

        assert agent.ran == [("start-db", "failure")]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_hook_in_flight_keeps_only_what_is_left_of_its_timeout(
    session_factory,  # noqa: F811
    monkeypatch,
    chains,  # noqa: F811
):
    """The hook had its timeout on the agent before the restart: the next
    process does not wait a second one."""
    async with _agent(session_factory, hold={"start-db"}) as agent:
        runner, op_id, job_id = await _backup_reported_to_a_process_not_recovered(
            session_factory,
            monkeypatch,
            lambda job_id, agent_id: _record_job_completion(
                job_id, COMPLETED, agent_id
            ),
        )
        _assign(session_factory, op_id, "start-db", custom_timeout=60)
        db = session_factory()
        long_ago = datetime.utcnow() - timedelta(hours=1)
        db.get(AgentJob, job_id).created_at = long_ago
        db.query(RepositoryScript).update({RepositoryScript.created_at: long_ago})
        db.commit()
        db.close()
        _record(
            session_factory,
            op_id,
            "start-db",
            status="running",
            heard="success",
            started_at=datetime.utcnow() - timedelta(minutes=10),
        )

        replacement = await _next_process(session_factory, monkeypatch, runner)
        await _ended(replacement, op_id)

        assert agent.ran == []
        assert _records(session_factory, op_id) == [("start-db", "failed", True)]
        operation = _operation(session_factory, op_id)
        assert operation.status == "completed_with_warnings"
        assert "timed out" in operation.error_message


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_queued_hook_whose_time_is_up_is_not_sent_to_the_agent(
    session_factory,  # noqa: F811
    monkeypatch,
    chains,  # noqa: F811
):
    """The hook's job never reached the agent before the restart, and its
    timeout has passed since: it is cancelled, not started now."""
    sent = []

    async def dispatch(db, agent_job, **_):
        sent.append(agent_job.id)
        return True

    monkeypatch.setattr(
        agent_repository_hooks, "dispatch_agent_job_best_effort", dispatch
    )
    runner, op_id, job_id = await _backup_reported_to_a_process_not_recovered(
        session_factory,
        monkeypatch,
        lambda job_id, agent_id: _record_job_completion(job_id, COMPLETED, agent_id),
    )
    _assign(session_factory, op_id, "start-db", custom_timeout=60)
    db = session_factory()
    long_ago = datetime.utcnow() - timedelta(hours=1)
    db.get(AgentJob, job_id).created_at = long_ago
    db.query(RepositoryScript).update({RepositoryScript.created_at: long_ago})
    db.commit()
    db.close()
    _record(
        session_factory,
        op_id,
        "start-db",
        status="running",
        heard="success",
        started_at=datetime.utcnow() - timedelta(minutes=10),
        job_status="queued",
    )

    replacement = await _next_process(session_factory, monkeypatch, runner)
    await _ended(replacement, op_id)

    assert sent == []
    db = session_factory()
    script_job = (
        db.query(AgentJob).filter(AgentJob.job_type == SCRIPT_AGENT_JOB_TYPE).one()
    )
    assert script_job.status == "canceled"
    db.close()
    assert _records(session_factory, op_id) == [("start-db", "failed", True)]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_hook_enabled_after_a_failed_backup_ended_is_not_run_for_it(
    session_factory,  # noqa: F811
    monkeypatch,
    chains,  # noqa: F811
):
    """The backup's task got past its post-backup hooks and marked the
    backup. A hook enabled afterwards is not one a restart left unrun."""
    async with _agent(session_factory) as agent:
        agent_id, op_id = _seed(session_factory(), skip_hooks=False)
        _assign(session_factory, op_id, "start-db")
        _assign(session_factory, op_id, "report", enabled=False)
        runner = _process(monkeypatch)
        job_id = await _start_agent_backup(session_factory, runner)
        _record_job_failure(job_id, BORG_FAILED, agent_id)
        await _ended(runner, op_id)
        assert agent.ran == [("start-db", "failure")]
        operation = _operation(session_factory, op_id)
        assert operation.status == "failed"
        assert operation.params[backup_executor.POST_HOOKS_ENDED] is True

        db = session_factory()
        db.query(RepositoryScript).update({RepositoryScript.enabled: True})
        db.commit()
        db.close()
        replacement = await _next_process(session_factory, monkeypatch, runner)

        assert not replacement.running_tasks
        assert agent.ran == [("start-db", "failure")]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_failed_backup_without_a_pre_hook_is_owed_its_post_hooks_too(
    session_factory,  # noqa: F811
    monkeypatch,
    chains,  # noqa: F811
):
    """The agent's report of a failed backup reached a process that had not
    recovered yet. The repository has post-backup hooks only: the backup's
    own task would have run them with the failure."""
    async with _agent(session_factory) as agent:
        agent_id, op_id = _seed(session_factory(), skip_hooks=False)
        _assign(session_factory, op_id, "notify")
        runner = _process(monkeypatch)
        job_id = await _start_agent_backup(session_factory, runner)
        await _shut_down(runner)
        _process(monkeypatch)  # serving, not recovered yet
        _record_job_failure(job_id, BORG_FAILED, agent_id)

        replacement = await _next_process(session_factory, monkeypatch, runner)
        await _ended(replacement, op_id)

        assert agent.ran == [("notify", "failure")]
        assert _state(session_factory, op_id, job_id) == ("failed", "failed")

        again = await _next_process(session_factory, monkeypatch, replacement)
        assert not again.running_tasks
        assert len(agent.ran) == 1


@pytest.mark.unit
def test_a_backup_the_agent_never_got_owes_no_post_hooks(
    session_factory,  # noqa: F811
):
    """Skipped because its agent was away, with no pre-backup hook before:
    the hooks do not run for such a backup, so none is left to finish."""
    agent_id, op_id = _seed(session_factory(), skip_hooks=False)
    _assign(session_factory, op_id, "start-db")
    db = session_factory()
    operation = db.get(Operation, op_id)
    operation.status = "skipped"
    operation.skip_reason = AGENT_OFFLINE_SKIP_REASON
    operation.started_at = operation.completed_at = datetime.utcnow()
    db.add(
        AgentJob(
            agent_machine_id=agent_id,
            operation_id=op_id,
            job_type="backup",
            status="canceled",
            payload={},
            created_at=datetime.utcnow(),
            updated_at=datetime.utcnow(),
        )
    )
    db.commit()

    assert backup_executor.unfinished_agent_backups(db) == []

    _record(
        session_factory, op_id, "stop-db", status="completed", hook_type="pre-backup"
    )
    db.expire_all()
    assert [o.id for o in backup_executor.unfinished_agent_backups(db)] == [op_id]
    db.close()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_an_error_that_stopped_the_hooks_leaves_the_rest_to_a_restart(
    session_factory,  # noqa: F811
    monkeypatch,
    chains,  # noqa: F811
):
    """An error under the first hook ends the pass before the second one
    had its turn. The backup is not marked as past its hooks, so the next
    process runs the one that is left."""
    real = agent_repository_hooks.wait_for_agent_script_job

    async def broken(*args, **kwargs):
        raise RuntimeError("the database went away")

    async with _agent(session_factory) as agent:
        agent_id, op_id = _seed(session_factory(), skip_hooks=False)
        _assign(session_factory, op_id, "start-db", "report")
        monkeypatch.setattr(agent_repository_hooks, "wait_for_agent_script_job", broken)
        runner = _process(monkeypatch)
        job_id = await _start_agent_backup(session_factory, runner)
        _record_job_failure(job_id, BORG_FAILED, agent_id)
        await _ended(runner, op_id)
        monkeypatch.setattr(agent_repository_hooks, "wait_for_agent_script_job", real)
        operation = _operation(session_factory, op_id)
        assert backup_executor.POST_HOOKS_ENDED not in operation.params
        assert _records(session_factory, op_id) == [("start-db", "failed", True)]

        replacement = await _next_process(session_factory, monkeypatch, runner)
        await _ended(replacement, op_id)

        assert [name for name, _ in agent.ran] == ["start-db", "report"]
        assert agent.ran[-1] == ("report", "failure")
        operation = _operation(session_factory, op_id)
        assert operation.params[backup_executor.POST_HOOKS_ENDED] is True


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_later_assignment_takes_no_record_of_an_earlier_one(
    session_factory,  # noqa: F811
    monkeypatch,
    chains,  # noqa: F811
):
    """The script is assigned a second time after the backup ended, ahead
    of the first assignment in the order. The record belongs to the first
    one, which is not run again."""
    async with _agent(session_factory) as agent:
        runner, op_id, job_id = await _backup_reported_to_a_process_not_recovered(
            session_factory,
            monkeypatch,
            lambda job_id, agent_id: _record_job_failure(job_id, BORG_FAILED, agent_id),
        )
        _assign(session_factory, op_id, "sync", "report", "sync")
        db = session_factory()
        ended = db.get(Operation, op_id).completed_at
        first, report, late = db.query(RepositoryScript).order_by(RepositoryScript.id)
        first.created_at = report.created_at = ended - timedelta(minutes=5)
        late.created_at = ended + timedelta(minutes=5)
        late.execution_order = 0.5
        db.commit()
        db.close()
        _record(session_factory, op_id, "sync", status="completed", heard="failure")

        replacement = await _next_process(session_factory, monkeypatch, runner)
        await _ended(replacement, op_id)

        assert agent.ran == [("report", "failure")]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_job_queued_without_its_link_is_the_one_waited_for(
    session_factory,  # noqa: F811
    monkeypatch,
    chains,  # noqa: F811
):
    """A record that reads running without a job link, and the job it
    belongs to on the queue all the same (a server that wrote the two in
    separate commits stopped between them): no second job is queued."""
    async with _agent(session_factory) as agent:
        runner, op_id, job_id = await _backup_reported_to_a_process_not_recovered(
            session_factory,
            monkeypatch,
            lambda job_id, agent_id: _record_job_completion(
                job_id, COMPLETED, agent_id
            ),
        )
        _assign(session_factory, op_id, "start-db")
        db = session_factory()
        db.query(RepositoryScript).update(
            {RepositoryScript.created_at: datetime.utcnow() - timedelta(hours=1)}
        )
        db.commit()
        db.close()
        _record(session_factory, op_id, "start-db", status="running")
        db = session_factory()
        db.add(
            AgentJob(
                agent_machine_id=db.query(AgentMachine).one().id,
                job_type=SCRIPT_AGENT_JOB_TYPE,
                status="queued",
                payload={
                    "script": {"name": "start-db"},
                    "env": {
                        "BORG_UI_BACKUP_STATUS": "success",
                        "BORG_UI_JOB_ID": str(op_id),
                        "BORG_UI_HOOK_TYPE": "post-backup",
                    },
                },
                created_at=datetime.utcnow(),
                updated_at=datetime.utcnow(),
            )
        )
        db.commit()
        db.close()

        replacement = await _next_process(session_factory, monkeypatch, runner)
        await _ended(replacement, op_id)

        assert agent.ran == [("start-db", "success")]
        assert _records(session_factory, op_id) == [("start-db", "completed", True)]
        db = session_factory()
        assert (
            db.query(AgentJob)
            .filter(AgentJob.job_type == SCRIPT_AGENT_JOB_TYPE)
            .count()
            == 1
        )
        db.close()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_an_error_under_the_hooks_of_a_successful_backup_leaves_the_rest_owed(
    session_factory,  # noqa: F811
    monkeypatch,
    chains,  # noqa: F811
):
    """The backup succeeded and an error ends its hooks under the first
    one. The row then says the hooks failed it, without the mark: the next
    process still runs the hook that is left, and the row keeps what it
    says. The chain for its archive is queued once, by the first task."""
    real = agent_repository_hooks.wait_for_agent_script_job
    chained = []
    monkeypatch.setattr(
        backup_executor,
        "_enqueue_post_create_chain",
        lambda ctx, operation: chained.append(operation.id),
    )

    async def broken(*args, **kwargs):
        raise RuntimeError("the database went away")

    async with _agent(session_factory) as agent:
        agent_id, op_id = _seed(session_factory(), skip_hooks=False)
        _assign(session_factory, op_id, "start-db", "report")
        monkeypatch.setattr(agent_repository_hooks, "wait_for_agent_script_job", broken)
        runner = _process(monkeypatch)
        job_id = await _start_agent_backup(session_factory, runner)
        _record_job_completion(job_id, COMPLETED, agent_id)
        await _ended(runner, op_id)
        monkeypatch.setattr(agent_repository_hooks, "wait_for_agent_script_job", real)
        operation = _operation(session_factory, op_id)
        assert failed_after_create(operation.status, operation.error_message)
        assert backup_executor.POST_HOOKS_ENDED not in operation.params

        replacement = await _next_process(session_factory, monkeypatch, runner)
        await _ended(replacement, op_id)

        assert agent.ran == [("start-db", "success"), ("report", "success")]
        operation = _operation(session_factory, op_id)
        assert failed_after_create(operation.status, operation.error_message)
        assert operation.params[backup_executor.POST_HOOKS_ENDED] is True
        assert backup_executor.unfinished_agent_backups(session_factory()) == []
        assert chained == [op_id]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_hook_an_error_closed_is_waited_for_while_its_job_runs(
    session_factory,  # noqa: F811
    monkeypatch,
    chains,  # noqa: F811
):
    """An error on the server closed the first hook's record as failed
    while the agent still runs it. The next process waits for that job
    before the second hook starts, and the record says how the hook
    ended."""
    real = agent_repository_hooks.wait_for_agent_script_job

    async def broken(*args, **kwargs):
        raise RuntimeError("the database went away")

    async with _agent(session_factory, hold=("start-db",)) as agent:
        agent_id, op_id = _seed(session_factory(), skip_hooks=False)
        _assign(session_factory, op_id, "start-db", "report")
        monkeypatch.setattr(agent_repository_hooks, "wait_for_agent_script_job", broken)
        runner = _process(monkeypatch)
        job_id = await _start_agent_backup(session_factory, runner)
        _record_job_failure(job_id, BORG_FAILED, agent_id)
        await _ended(runner, op_id)
        monkeypatch.setattr(agent_repository_hooks, "wait_for_agent_script_job", real)
        await agent.holds("start-db")
        assert _records(session_factory, op_id) == [("start-db", "failed", True)]

        replacement = await _next_process(session_factory, monkeypatch, runner)
        await asyncio.sleep(0.3)
        assert [name for name, _ in agent.ran] == ["start-db"]
        agent.release("start-db")
        await _ended(replacement, op_id)

        assert [name for name, _ in agent.ran] == ["start-db", "report"]
        assert _records(session_factory, op_id) == [
            ("start-db", "completed", True),
            ("report", "completed", True),
        ]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_hook_assigned_late_is_finished_when_it_has_a_record_of_its_own(
    session_factory,  # noqa: F811
    monkeypatch,
    chains,  # noqa: F811
):
    """The hook was assigned after the agent's report and before the
    backup's task chose its hooks, so the task queued it. A restart finds
    it in flight: it is waited for like any other."""
    async with _agent(session_factory) as agent:
        runner, op_id, job_id = await _backup_reported_to_a_process_not_recovered(
            session_factory,
            monkeypatch,
            lambda job_id, agent_id: _record_job_failure(job_id, BORG_FAILED, agent_id),
        )
        _assign(session_factory, op_id, "start-db")
        db = session_factory()
        ended = db.get(Operation, op_id).completed_at
        db.query(RepositoryScript).update(
            {RepositoryScript.created_at: ended + timedelta(minutes=5)}
        )
        db.commit()
        db.close()
        _record(
            session_factory,
            op_id,
            "start-db",
            status="running",
            heard="failure",
            started_at=ended + timedelta(minutes=6),
        )

        replacement = await _next_process(session_factory, monkeypatch, runner)
        await _ended(replacement, op_id)

        assert agent.ran == []
        assert _records(session_factory, op_id) == [("start-db", "completed", True)]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_hook_an_error_closed_gets_the_outcome_its_job_had_since(
    session_factory,  # noqa: F811
    monkeypatch,
    chains,  # noqa: F811
):
    """An error on the server closed the only hook's record as failed, and
    the agent ended the job well before the restart. The next process
    takes the job's outcome onto the record and runs nothing again."""
    real = agent_repository_hooks.wait_for_agent_script_job

    async def broken(*args, **kwargs):
        raise RuntimeError("the database went away")

    async with _agent(session_factory, hold=("start-db",)) as agent:
        agent_id, op_id = _seed(session_factory(), skip_hooks=False)
        _assign(session_factory, op_id, "start-db")
        monkeypatch.setattr(agent_repository_hooks, "wait_for_agent_script_job", broken)
        runner = _process(monkeypatch)
        job_id = await _start_agent_backup(session_factory, runner)
        _record_job_failure(job_id, BORG_FAILED, agent_id)
        await _ended(runner, op_id)
        monkeypatch.setattr(agent_repository_hooks, "wait_for_agent_script_job", real)
        await agent.holds("start-db")
        agent.release("start-db")
        await asyncio.sleep(0.2)
        assert _records(session_factory, op_id) == [("start-db", "failed", True)]

        replacement = await _next_process(session_factory, monkeypatch, runner)
        await _ended(replacement, op_id)

        assert agent.ran == [("start-db", "failure")]
        assert _records(session_factory, op_id) == [("start-db", "completed", True)]
        assert backup_executor.unfinished_agent_backups(session_factory()) == []


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_failed_backup_is_not_taken_for_one_its_hooks_failed(
    session_factory,  # noqa: F811
    monkeypatch,
    chains,  # noqa: F811
):
    """The agent's job failed, and the row's message reads like the one a
    backup gets that its hooks failed after it succeeded. The job decides:
    the hooks hear the failure, the one meant for it runs, and no chain is
    queued for an archive that was never made."""
    chained = []
    monkeypatch.setattr(
        backup_executor,
        "_enqueue_post_create_chain",
        lambda ctx, operation: chained.append(operation.id),
    )
    async with _agent(session_factory) as agent:
        agent_id, op_id = _seed(session_factory(), skip_hooks=False)
        _assign(session_factory, op_id, "notify", custom_run_on="failure")
        runner = _process(monkeypatch)
        job_id = await _start_agent_backup(session_factory, runner)
        await _shut_down(runner)
        _process(monkeypatch)  # serving, not recovered yet
        _record_job_failure(job_id, BORG_FAILED, agent_id)
        db = session_factory()
        db.get(
            Operation, op_id
        ).error_message = (
            '{"key": "backend.errors.service.postBackupHooksFailed", "params": {}}'
        )
        db.commit()
        db.close()

        replacement = await _next_process(session_factory, monkeypatch, runner)
        await _ended(replacement, op_id)

        assert agent.ran == [("notify", "failure")]
        assert chained == []


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_hook_the_task_chose_runs_although_assigned_after_the_report(
    session_factory,  # noqa: F811
    monkeypatch,
    chains,  # noqa: F811
):
    """The second hook was assigned after the agent's report and before
    the backup's task chose its hooks, and the process died before it got
    a record. The task kept the moment it chose: the hook is still due."""
    async with _agent(session_factory) as agent:
        runner, op_id, job_id = await _backup_reported_done(
            session_factory, monkeypatch, "start-db", "report"
        )
        restore = _process_dies_before_hook(monkeypatch, runner, op_id, "report")
        await _dead(runner, op_id)
        restore()
        db = session_factory()
        reported = db.get(AgentJob, job_id).updated_at
        chosen = db.get(Operation, op_id).params[backup_executor.POST_HOOKS_CHOSEN]
        assert chosen["result"] == "success"
        assert datetime.fromisoformat(chosen["at"]) > reported
        db.query(RepositoryScript).filter_by(agent_script_name="report").update(
            {RepositoryScript.created_at: reported + timedelta(microseconds=1)}
        )
        db.commit()
        db.close()

        replacement = await _next_process(session_factory, monkeypatch, runner)
        await _ended(replacement, op_id)

        assert agent.ran == [("start-db", "success"), ("report", "success")]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_hooks_never_queued_hear_the_result_the_task_chose_them_for(
    session_factory,  # noqa: F811
    monkeypatch,
    chains,  # noqa: F811
):
    """The task chose the hooks for a warning and died before the first
    one was queued, so no job carries what they were to hear, and the row
    reads completed. The next process goes by what the task kept: a hook
    meant for a warning runs and hears it."""
    async with _agent(session_factory) as agent:
        runner, op_id, job_id = await _backup_reported_done(
            session_factory, monkeypatch, "start-db"
        )
        restore = _process_dies_before_hook(monkeypatch, runner, op_id, "start-db")
        await _dead(runner, op_id)
        restore()
        _assign(session_factory, op_id, "on-warning", custom_run_on="warning")
        db = session_factory()
        operation = db.get(Operation, op_id)
        chosen = dict(operation.params[backup_executor.POST_HOOKS_CHOSEN])
        # as a task leaves it whose pre-backup hooks left a warning
        operation.params = {
            **operation.params,
            backup_executor.POST_HOOKS_CHOSEN: {**chosen, "result": "warning"},
        }
        db.query(RepositoryScript).update(
            {
                RepositoryScript.created_at: datetime.fromisoformat(chosen["at"])
                - timedelta(minutes=1)
            }
        )
        db.commit()
        db.close()

        replacement = await _next_process(session_factory, monkeypatch, runner)
        await _ended(replacement, op_id)

        assert agent.ran == [("start-db", "warning"), ("on-warning", "warning")]
