"""Two backup plans on one repository run one after the other (#1706).

Two plans scheduled at the same time on the same repository both reached
admission. The second was refused with "backup is active on the
repository" and its repository failed, though the job system serialises
exclusive work on one repository. The second plan's backup now waits for
its turn: for the first plan's backup, and for the prune, compact and
checks that follow it, which start only once that backup's operation has
ended. A cancel of the waiting run ends the wait.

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
from app.database.models import (
    BackupPlan,
    BackupPlanRun,
    BackupPlanRunRepository,
    Operation,
    Repository,
)
from app.services.backup_plan_execution_service import (
    RepositoryRunContext,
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


async def _still_waiting(task: asyncio.Task) -> bool:
    await asyncio.sleep(POLL * 10)
    return not task.done()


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


def _patched(factory):
    return (
        patch.object(plan_module, "SessionLocal", factory),
        patch.object(plan_module, "REPOSITORY_TURN_POLL_SECONDS", POLL),
    )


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
    sessions, poll = _patched(factory)
    try:
        with sessions, poll:
            task = asyncio.ensure_future(
                backup_plan_execution_service._admit_repository_backup(
                    db, ids["second_run"], db.get(Repository, ids["repo_id"])
                )
            )
            # the first plan's backup is running: no refusal, a wait
            assert await _still_waiting(task)

            # its backup is over, but its prune runs after it: still waiting
            _set(factory, Operation, ids["first_backup"], status="completed")
            assert await _still_waiting(task)

            # the first plan is done with the repository: the second's turn
            _set(
                factory,
                BackupPlanRunRepository,
                ids["first_child"],
                status="completed",
            )
            assert await asyncio.wait_for(task, 5) == READ_WORK_ADMITTED
    finally:
        db.rollback()
        db.close()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_cancel_ends_the_wait(factory, first_plan_holds_the_repository):
    ids = first_plan_holds_the_repository
    db = factory()
    sessions, poll = _patched(factory)
    try:
        with sessions, poll:
            task = asyncio.ensure_future(
                backup_plan_execution_service._admit_repository_backup(
                    db, ids["second_run"], db.get(Repository, ids["repo_id"])
                )
            )
            assert await _still_waiting(task)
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
    sessions, poll = _patched(factory)
    try:
        with sessions, poll:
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

    with (
        patch.object(plan_module, "SessionLocal", factory),
        patch.object(plan_module, "REPOSITORY_TURN_POLL_SECONDS", POLL),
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
        assert await _still_waiting(task)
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
