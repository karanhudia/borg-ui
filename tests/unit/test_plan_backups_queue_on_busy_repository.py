"""Two backup plans on one repository run one after the other (#1706).

Two plans scheduled at the same time on the same repository both reached
admission. The second was refused with "backup is active on the
repository" and its repository failed, though the job system serialises
exclusive work on one repository. The second plan's backup now waits for
its turn: for the first plan's backup, and for the prune, compact and
checks that follow it, which start only once that backup's operation has
ended. A cancel of the waiting run ends the wait, and so does a verdict of the
run's pre-backup scripts that stands its backups down.

The shared test engine is one in-memory connection, where no lock is ever
contended, so these tests use a file database with real connections, as
`test_admission_releases_lock` does.
"""

import asyncio
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

import app.services.backup_plan_execution_service as plan_module
from app.database.database import Base
from app.core.security import get_password_hash
from app.database.models import (
    AgentJob,
    AgentMachine,
    BackupPlan,
    BackupPlanRun,
    BackupPlanRunRepository,
    Operation,
    Repository,
)
from app.services.backup_plan_execution_service import (
    REPOSITORY_WAIT_STOOD_DOWN,
    PreHookVerdict,
    RepositoryRunContext,
    _PreHookGate,
    backup_plan_execution_service,
)
from app.services.job_admission import (
    READ_WORK_ADMITTED,
    READ_WORK_CANCELLED,
    refused_by_write_work,
)
from tests.unit.test_plan_backup_read_wait import _plan_run_context

BUSY_TIMEOUT_MS = 2000
POLL = 0.01


@pytest.fixture
def factory(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'turns.db'}")

    @event.listens_for(engine, "connect")
    def _pragma(dbapi_connection, _record):
        cursor = dbapi_connection.cursor()
        cursor.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
        cursor.close()

    Base.metadata.create_all(bind=engine)
    yield sessionmaker(bind=engine, autocommit=False, autoflush=False)
    engine.dispose()


def _repository(factory) -> int:
    with factory() as db:
        repo = Repository(
            name="shared",
            path="/repos/shared",
            encryption="none",
            repository_type="local",
        )
        db.add(repo)
        db.commit()
        return repo.id


def _run(factory, repo_id: int, name: str, *, child_status="pending"):
    """A live run of plan `name` with its repository row; returns the run's
    and the row's ids."""
    with factory() as db:
        plan = BackupPlan(name=name, source_directories='["/data"]')
        db.add(plan)
        db.commit()
        run = BackupPlanRun(
            backup_plan_id=plan.id, trigger="schedule", status="running"
        )
        db.add(run)
        db.commit()
        child = BackupPlanRunRepository(
            backup_plan_run_id=run.id, repository_id=repo_id, status=child_status
        )
        db.add(child)
        db.commit()
        return run.id, child.id


def _running_backup(factory, repo_id: int, run_id: int) -> int:
    """The first plan's backup, queued by its run and now running."""
    with factory() as db:
        op = Operation(
            repository_id=repo_id,
            kind="backup",
            category="backup",
            status="running",
            trigger="plan",
            run_id=f"plan-run-{run_id}",
            backup_plan_run_id=run_id,
        )
        db.add(op)
        db.commit()
        return op.id


def _set(factory, model, row_id: int, **values) -> None:
    with factory() as db:
        db.query(model).filter(model.id == row_id).update(values)
        db.commit()


class _Attempts:
    """Counts the wait's admission attempts, so a test knows the wait has
    looked at the repository again since the test changed it."""

    def __init__(self) -> None:
        self.count = 0
        self._admit = plan_module.admit_repository_with_read_work_wait

    async def admit(self, *args, **kwargs):
        self.count += 1
        return await self._admit(*args, **kwargs)


async def _still_waiting(task: asyncio.Task, attempts: _Attempts) -> bool:
    """True when the wait has tried the repository twice more since now and
    is still waiting: the second attempt started after the state the test
    set, whatever the first one saw."""
    seen = attempts.count
    for _ in range(500):
        if task.done() or attempts.count >= seen + 2:
            break
        await asyncio.sleep(POLL)
    return attempts.count >= seen + 2 and not task.done()


@pytest.fixture
def first_plan_holds_the_repository(factory):
    repo_id = _repository(factory)
    first_run, first_child = _run(factory, repo_id, "first", child_status="running")
    first_backup = _running_backup(factory, repo_id, first_run)
    second_run, second_child = _run(factory, repo_id, "second")
    return {
        "repo_id": repo_id,
        "first_run": first_run,
        "first_child": first_child,
        "first_backup": first_backup,
        "second_run": second_run,
        "second_child": second_child,
    }


def _patched(factory, attempts: _Attempts):
    return (
        patch.object(plan_module, "SessionLocal", factory),
        patch.object(plan_module, "REPOSITORY_TURN_POLL_SECONDS", POLL),
        patch.object(
            plan_module, "admit_repository_with_read_work_wait", attempts.admit
        ),
    )


class _AsyncioRecordingSleeps:
    """The module's `asyncio`, whose `sleep` records whether the session
    holds a transaction while the wait sleeps: it must hold none, or it
    keeps a pooled connection, and on SQLite a lock, for the whole wait."""

    def __init__(self, db) -> None:
        self._db = db
        self.in_transaction: list[bool] = []

    async def sleep(self, seconds):
        self.in_transaction.append(self._db.in_transaction())
        await asyncio.sleep(seconds)

    def __getattr__(self, name):
        return getattr(asyncio, name)


def _stood_down_gate(status: str) -> _PreHookGate:
    async def scripts() -> PreHookVerdict:
        return PreHookVerdict(status=status, message="pre-backup script failed")

    return _PreHookGate(scripts)


@pytest.mark.unit
def test_another_backup_in_the_way_is_a_write_refusal():
    refusal = HTTPException(
        status_code=409,
        detail={
            "key": "backend.errors.jobs.repositoryOperationActive",
            "params": {
                "requested_operation": "backup",
                "active_operation": "backup",
                "active_operation_class": "repository_write",
            },
        },
    )
    assert refused_by_write_work(refusal)


@pytest.mark.unit
@pytest.mark.parametrize(
    "detail",
    [
        {
            "key": "backend.errors.jobs.repositoryOperationActive",
            "params": {"active_operation_class": "repository_read"},
        },
        {"key": "backend.errors.backup.concurrentLimitReached", "params": {}},
        "backup is active on the repository",
    ],
    ids=["read-work", "other-key", "text-detail"],
)
def test_other_refusals_are_not_write_refusals(detail):
    assert not refused_by_write_work(HTTPException(status_code=409, detail=detail))


@pytest.mark.unit
@pytest.mark.asyncio
async def test_second_plan_waits_for_the_first_plans_backup_and_maintenance(
    factory, first_plan_holds_the_repository
):
    ids = first_plan_holds_the_repository
    db = factory()
    attempts = _Attempts()
    sleeps = _AsyncioRecordingSleeps(db)
    sessions, poll, admit = _patched(factory, attempts)
    try:
        with sessions, poll, admit, patch.object(plan_module, "asyncio", sleeps):
            task = asyncio.ensure_future(
                backup_plan_execution_service._admit_repository_backup(
                    db, ids["second_run"], db.get(Repository, ids["repo_id"])
                )
            )
            # the first plan's backup is running: no refusal, a wait
            assert await _still_waiting(task, attempts)

            # its backup is over, but its prune runs after it: still waiting
            _set(factory, Operation, ids["first_backup"], status="completed")
            assert await _still_waiting(task, attempts)

            # the first plan is done with the repository: the second's turn
            _set(
                factory,
                BackupPlanRunRepository,
                ids["first_child"],
                status="completed",
            )
            assert await asyncio.wait_for(task, 5) == READ_WORK_ADMITTED
        # it slept behind the backup and behind the prune, never in a
        # transaction
        assert sleeps.in_transaction
        assert not any(sleeps.in_transaction)
    finally:
        db.rollback()
        db.close()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_cancel_ends_the_wait(factory, first_plan_holds_the_repository):
    ids = first_plan_holds_the_repository
    db = factory()
    attempts = _Attempts()
    sessions, poll, admit = _patched(factory, attempts)
    try:
        with sessions, poll, admit:
            task = asyncio.ensure_future(
                backup_plan_execution_service._admit_repository_backup(
                    db, ids["second_run"], db.get(Repository, ids["repo_id"])
                )
            )
            assert await _still_waiting(task, attempts)
            _set(factory, BackupPlanRun, ids["second_run"], status="cancelled")
            assert await asyncio.wait_for(task, 5) == READ_WORK_CANCELLED
    finally:
        db.rollback()
        db.close()


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", ["failed", "skipped"])
async def test_pre_backup_scripts_standing_down_end_the_wait(
    factory, first_plan_holds_the_repository, verdict
):
    """In a parallel run another repository's backup runs the pre-backup
    scripts while this one waits; when they stand the run down, the wait
    ends at once instead of holding the run's cleanup behind the other
    plan."""
    ids = first_plan_holds_the_repository
    gate = _stood_down_gate(verdict)
    db = factory()
    attempts = _Attempts()
    sessions, poll, admit = _patched(factory, attempts)
    try:
        with (
            sessions,
            poll,
            admit,
            patch.dict(backup_plan_execution_service._pre_hook_gates),
        ):
            backup_plan_execution_service._pre_hook_gates[ids["second_run"]] = gate
            task = asyncio.ensure_future(
                backup_plan_execution_service._admit_repository_backup(
                    db, ids["second_run"], db.get(Repository, ids["repo_id"])
                )
            )
            # the scripts have not ended: the wait goes on
            assert await _still_waiting(task, attempts)

            await gate.enter()
            assert await asyncio.wait_for(task, 5) == REPOSITORY_WAIT_STOOD_DOWN
    finally:
        db.rollback()
        db.close()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_scripts_that_let_backups_go_ahead_keep_the_wait(
    factory, first_plan_holds_the_repository
):
    ids = first_plan_holds_the_repository

    async def scripts() -> PreHookVerdict:
        return PreHookVerdict()

    gate = _PreHookGate(scripts)
    await gate.enter()
    db = factory()
    attempts = _Attempts()
    sessions, poll, admit = _patched(factory, attempts)
    try:
        with (
            sessions,
            poll,
            admit,
            patch.dict(backup_plan_execution_service._pre_hook_gates),
        ):
            backup_plan_execution_service._pre_hook_gates[ids["second_run"]] = gate
            task = asyncio.ensure_future(
                backup_plan_execution_service._admit_repository_backup(
                    db, ids["second_run"], db.get(Repository, ids["repo_id"])
                )
            )
            assert await _still_waiting(task, attempts)
            _set(factory, BackupPlanRun, ids["second_run"], status="cancelled")
            assert await asyncio.wait_for(task, 5) == READ_WORK_CANCELLED
    finally:
        db.rollback()
        db.close()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_repository_row_of_an_ended_run_does_not_hold_the_repository(
    factory,
):
    repo_id = _repository(factory)
    ended_run, _ = _run(factory, repo_id, "ended", child_status="running")
    _set(factory, BackupPlanRun, ended_run, status="failed")
    run_id, _ = _run(factory, repo_id, "next")
    db = factory()
    sessions, poll, admit = _patched(factory, _Attempts())
    try:
        with sessions, poll, admit:
            outcome = await asyncio.wait_for(
                backup_plan_execution_service._admit_repository_backup(
                    db, run_id, db.get(Repository, repo_id)
                ),
                5,
            )
        assert outcome == READ_WORK_ADMITTED
    finally:
        db.rollback()
        db.close()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_second_plan_backs_up_after_the_first_instead_of_failing(
    factory, first_plan_holds_the_repository
):
    """The scenario of #1706: the second plan's repository used to fail at
    once with "backup is active on the repository"."""
    ids = first_plan_holds_the_repository
    woke = []

    async def backup_completes(operation_id, **kwargs):
        _set(factory, Operation, operation_id, status="completed")
        return "completed"

    attempts = _Attempts()
    sessions, poll, admit = _patched(factory, attempts)
    with (
        sessions,
        poll,
        admit,
        patch.object(plan_module, "wake_runner", lambda: woke.append(True)),
        patch.object(plan_module, "wait_out_backup_operation", backup_completes),
    ):
        task = asyncio.ensure_future(
            backup_plan_execution_service._execute_repository(
                ids["second_run"],
                _plan_run_context(plan_id=2, plan_name="second"),
                RepositoryRunContext(
                    repository_id=ids["repo_id"],
                    repository_name="shared",
                    execution_order=0,
                    compression="lz4",
                    custom_flags=None,
                    upload_ratelimit_kib=None,
                    failure_behavior="continue",
                ),
            )
        )
        assert await _still_waiting(task, attempts)
        with factory() as check:
            waiting = check.get(BackupPlanRunRepository, ids["second_child"])
            assert waiting.status == "pending"
            assert waiting.error_message is None
            assert (
                check.query(Operation)
                .filter(Operation.backup_plan_run_id == ids["second_run"])
                .count()
                == 0
            )

        _set(factory, Operation, ids["first_backup"], status="completed")
        _set(factory, BackupPlanRunRepository, ids["first_child"], status="completed")
        status = await asyncio.wait_for(task, 5)

    assert status == "completed"
    assert woke == [True]
    with factory() as check:
        done = check.get(BackupPlanRunRepository, ids["second_child"])
        assert done.status == "completed"
        assert done.backup_operation_id is not None


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_repository_stood_down_while_waiting_is_skipped(
    factory, first_plan_holds_the_repository
):
    """Like a repository that reaches admission after the scripts stood the
    run down: skipped, with no backup made and the run not cancelled."""
    ids = first_plan_holds_the_repository
    gate = _stood_down_gate("failed")
    attempts = _Attempts()
    sessions, poll, admit = _patched(factory, attempts)
    with (
        sessions,
        poll,
        admit,
        patch.dict(backup_plan_execution_service._pre_hook_gates),
        patch.object(plan_module, "wake_runner", lambda: None),
    ):
        backup_plan_execution_service._pre_hook_gates[ids["second_run"]] = gate
        task = asyncio.ensure_future(
            backup_plan_execution_service._execute_repository(
                ids["second_run"],
                _plan_run_context(plan_id=2, plan_name="second"),
                RepositoryRunContext(
                    repository_id=ids["repo_id"],
                    repository_name="shared",
                    execution_order=0,
                    compression="lz4",
                    custom_flags=None,
                    upload_ratelimit_kib=None,
                    failure_behavior="continue",
                ),
            )
        )
        assert await _still_waiting(task, attempts)
        await gate.enter()
        status = await asyncio.wait_for(task, 5)

    assert status == "skipped"
    with factory() as check:
        assert check.get(BackupPlanRun, ids["second_run"]).status == "running"
        child = check.get(BackupPlanRunRepository, ids["second_child"])
        assert child.status == "pending"
        assert child.backup_operation_id is None
        assert (
            check.query(Operation)
            .filter(Operation.backup_plan_run_id == ids["second_run"])
            .count()
            == 0
        )


def _agent_repository_with_a_running_diff(factory) -> int:
    """A repository whose agent runs a diff on it: read work, which the
    backup's admission waits out for up to 17 minutes."""
    with factory() as db:
        agent = AgentMachine(
            name="agent-diffing",
            agent_id="agt_diffing",
            token_hash=get_password_hash("agent-secret"),
            token_prefix="agent-secret",
            status="online",
        )
        db.add(agent)
        db.flush()
        repo = Repository(
            name="diffing",
            path="/repos/diffing",
            encryption="none",
            repository_type="local",
            executor_type="agent",
            agent_machine_id=agent.id,
        )
        db.add(repo)
        db.flush()
        db.add(
            AgentJob(
                agent_machine_id=agent.id,
                job_type="repository",
                status="running",
                payload={
                    "schema_version": 1,
                    "job_kind": "repository.diff",
                    "repository": {"id": repo.id, "path": repo.path},
                },
            )
        )
        db.commit()
        return repo.id


def _fast_read_wait(attempts: _Attempts):
    """The admission with its read-work polling cut to test speed."""

    async def admit(*args, **kwargs):
        kwargs["poll_interval_seconds"] = POLL
        kwargs["retry_pause_seconds"] = 0.0
        return await attempts.admit(*args, **kwargs)

    return admit


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_stand_down_ends_the_wait_for_read_work(factory):
    """The scripts may stand the run down while this repository waits out
    read work: that wait ends too, with no backup admitted."""
    repo_id = _agent_repository_with_a_running_diff(factory)
    run_id, _ = _run(factory, repo_id, "reading")
    gate = _stood_down_gate("failed")
    db = factory()
    attempts = _Attempts()
    try:
        with (
            patch.object(plan_module, "SessionLocal", factory),
            patch.object(
                plan_module,
                "admit_repository_with_read_work_wait",
                _fast_read_wait(attempts),
            ),
            patch.dict(backup_plan_execution_service._pre_hook_gates),
        ):
            backup_plan_execution_service._pre_hook_gates[run_id] = gate
            task = asyncio.ensure_future(
                backup_plan_execution_service._admit_repository_backup(
                    db, run_id, db.get(Repository, repo_id)
                )
            )
            # one call to the admission, still waiting out the diff
            await asyncio.sleep(POLL * 10)
            assert not task.done()
            assert attempts.count == 1

            await gate.enter()
            assert await asyncio.wait_for(task, 5) == REPOSITORY_WAIT_STOOD_DOWN
            assert attempts.count == 1
    finally:
        db.rollback()
        db.close()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_stand_down_as_admission_passes_admits_nothing(factory):
    """The verdict can land between the last check and the admission
    passing: the admission is let go, not returned."""
    repo_id = _repository(factory)
    run_id, _ = _run(factory, repo_id, "racing")

    class _StandsDownAfterFirstLook:
        def __init__(self) -> None:
            self.looks = 0

        def stood_down(self) -> bool:
            self.looks += 1
            return self.looks > 1

    db = factory()
    try:
        with (
            patch.object(plan_module, "SessionLocal", factory),
            patch.dict(backup_plan_execution_service._pre_hook_gates),
        ):
            backup_plan_execution_service._pre_hook_gates[run_id] = (
                _StandsDownAfterFirstLook()
            )
            outcome = await asyncio.wait_for(
                backup_plan_execution_service._admit_repository_backup(
                    db, run_id, db.get(Repository, repo_id)
                ),
                5,
            )
        assert outcome == REPOSITORY_WAIT_STOOD_DOWN
        # the admission's repository lock is gone: another writer gets in
        with factory() as other:
            other.query(Repository).filter(Repository.id == repo_id).update(
                {"name": "still-free"}
            )
            other.commit()
    finally:
        db.rollback()
        db.close()
