"""A cancel that reaches the agent after its Borg finished.

The cancel is accepted while the agent job is live and passed on to the
agent, which reports `completed` all the same: Borg had ended before the
request arrived. The work is done (the archive exists, the prune ran), so
the operation ends as the agent reported it, with the follow-ups of a
finished run. Every other report under a cancel ends `cancelled` or
`failed` as before.
"""

import asyncio
import json

import pytest

from app.api.agents import (
    AgentJobCompleteRequest,
    AgentJobFailRequest,
    _cancel_agent_job,
    _record_job_completion,
    _record_job_failure,
)
from app.database.models import AgentJob, Operation, Repository
from app.services.operations import executors
from app.services.operations.executors import backup as backup_executor
from tests.unit import test_agent_backup_survives_restart as backup_restart
from tests.unit import test_agent_maintenance_survives_restart as maintenance_restart
from tests.unit.test_agent_backup_survives_restart import (  # noqa: F401
    chains,
    session_factory,
)

BORG_FAILED = AgentJobFailRequest(
    error_message="borg exited with code 2", return_code=2
)
MAINTENANCE_DONE = AgentJobCompleteRequest(result={"return_code": 0})


async def _cancel_reaches_the_agent_job(factory, runner, op_id, job_id) -> None:
    assert await runner.request_cancel(op_id) is True
    for _ in range(100):
        db = factory()
        try:
            if db.get(AgentJob, job_id).status == "cancel_requested":
                return
        finally:
            db.close()
        await asyncio.sleep(0.05)
    raise AssertionError("the cancel was not passed on to the agent job")


def _agent_confirms_the_cancel(factory, job_id) -> None:
    db = factory()
    try:
        _cancel_agent_job(db.get(AgentJob, job_id), db)
        db.commit()
    finally:
        db.close()


def _agent_hooks(monkeypatch, *, post_fails=False) -> list:
    """Stands in for the agent running the repository's hooks: what each
    round of them was told."""
    from app.services.agent_repository_hooks import AgentHookResult

    heard = []

    async def run(db, repository, *, hook_type, backup_result=None, **_):
        heard.append((hook_type, backup_result))
        failed = int(post_fails and hook_type == "post-backup")
        return AgentHookResult(executed=1, failed=failed)

    monkeypatch.setattr(backup_executor, "run_agent_repository_hooks", run)
    return heard


async def _backup_with_a_cancel_on_its_way(factory, monkeypatch, **params):
    agent_id, op_id = backup_restart._seed(factory(), **params)
    runner = backup_restart._process(monkeypatch)
    job_id = await backup_restart._start_agent_backup(factory, runner)
    await _cancel_reaches_the_agent_job(factory, runner, op_id, job_id)
    return runner, agent_id, op_id, job_id


async def _maintenance_with_a_cancel_on_its_way(factory, monkeypatch, kind):
    executors.load_default_executors()
    agent_id, op_id = maintenance_restart._seed(factory(), kind)
    runner = maintenance_restart._process(monkeypatch)
    job_id = await maintenance_restart._start(factory, runner)
    await _cancel_reaches_the_agent_job(factory, runner, op_id, job_id)
    return runner, agent_id, op_id, job_id


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_backup_the_agent_finished_before_the_cancel_arrived_is_completed(
    session_factory,  # noqa: F811
    monkeypatch,
    chains,  # noqa: F811
):
    runner, agent_id, op_id, job_id = await _backup_with_a_cancel_on_its_way(
        session_factory, monkeypatch
    )
    # Borg had finished before the request reached the agent
    assert _record_job_completion(job_id, backup_restart.COMPLETED, agent_id) == (
        True,
        "completed",
    )
    await backup_restart._ended(runner, op_id)

    db = session_factory()
    op = db.get(Operation, op_id)
    assert db.get(AgentJob, job_id).status == "completed"
    assert (op.status, op.error_message) == ("completed", None)
    assert op.result is not None
    # the archive is listed by the chain of a finished backup, enqueued once
    assert chains == [op_id]
    # the accepted request is used up with the terminal write
    assert op_id not in runner.cancel_requested


@pytest.mark.unit
@pytest.mark.asyncio
async def test_the_post_backup_hooks_of_such_a_backup_hear_a_success(
    session_factory,  # noqa: F811
    monkeypatch,
    chains,  # noqa: F811
):
    heard = _agent_hooks(monkeypatch)
    runner, agent_id, op_id, job_id = await _backup_with_a_cancel_on_its_way(
        session_factory, monkeypatch, skip_hooks=False
    )
    backup_restart._hooks_on_record(session_factory(), op_id, pre_hook=False)

    _record_job_completion(job_id, backup_restart.COMPLETED, agent_id)
    await backup_restart._ended(runner, op_id)

    assert heard == [("pre-backup", None), ("post-backup", "success")]
    assert backup_restart._state(session_factory, op_id, job_id) == (
        "completed",
        "completed",
    )
    assert chains == [op_id]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_post_backup_hook_failing_after_such_a_backup_is_its_failure(
    session_factory,  # noqa: F811
    monkeypatch,
    chains,  # noqa: F811
):
    """As without the cancel: the archive exists, the row says which hooks
    failed, and the index chain is enqueued off the failed row."""
    heard = _agent_hooks(monkeypatch, post_fails=True)
    post_create_chains = []
    monkeypatch.setattr(
        "app.services.operations.followups.enqueue_followups",
        lambda db, operation, **kwargs: post_create_chains.append(operation.id),
    )
    runner, agent_id, op_id, job_id = await _backup_with_a_cancel_on_its_way(
        session_factory, monkeypatch, skip_hooks=False
    )
    backup_restart._hooks_on_record(session_factory(), op_id, pre_hook=False)

    _record_job_completion(job_id, backup_restart.COMPLETED, agent_id)
    await backup_restart._ended(runner, op_id)

    assert heard == [("pre-backup", None), ("post-backup", "success")]
    op = session_factory().get(Operation, op_id)
    assert op.status == "failed"
    assert json.loads(op.error_message)["key"] == (
        "backend.errors.service.postBackupHooksFailed"
    )
    assert post_create_chains == [op_id]
    assert chains == []


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_backup_the_cancel_stopped_is_cancelled(
    session_factory,  # noqa: F811
    monkeypatch,
    chains,  # noqa: F811
):
    runner, agent_id, op_id, job_id = await _backup_with_a_cancel_on_its_way(
        session_factory, monkeypatch
    )
    _agent_confirms_the_cancel(session_factory, job_id)
    await backup_restart._ended(runner, op_id)

    assert backup_restart._state(session_factory, op_id, job_id) == (
        "cancelled",
        "canceled",
    )
    assert chains == []


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_backup_that_failed_under_a_cancel_is_cancelled(
    session_factory,  # noqa: F811
    monkeypatch,
    chains,  # noqa: F811
):
    runner, agent_id, op_id, job_id = await _backup_with_a_cancel_on_its_way(
        session_factory, monkeypatch
    )
    _record_job_failure(job_id, BORG_FAILED, agent_id)
    await backup_restart._ended(runner, op_id)

    assert backup_restart._state(session_factory, op_id, job_id) == (
        "cancelled",
        "failed",
    )
    assert chains == []


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("kind", sorted(maintenance_restart.KINDS))
async def test_maintenance_the_agent_finished_before_the_cancel_arrived_is_completed(
    session_factory,  # noqa: F811
    monkeypatch,
    chains,  # noqa: F811
    kind,
):
    runner, agent_id, op_id, job_id = await _maintenance_with_a_cancel_on_its_way(
        session_factory, monkeypatch, kind
    )
    assert _record_job_completion(job_id, MAINTENANCE_DONE, agent_id) == (
        True,
        "completed",
    )
    await backup_restart._ended(runner, op_id)

    db = session_factory()
    op = db.get(Operation, op_id)
    repository = db.get(Repository, op.repository_id)
    assert (op.status, db.get(AgentJob, job_id).status) == ("completed", "completed")
    # the row agrees with what the report stamped on the repository
    assert (repository.last_check is not None) == (kind == "check")
    assert (repository.last_compact is not None) == (kind == "compact")
    assert chains == [op_id]
    assert op_id not in runner.cancel_requested


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("kind", sorted(maintenance_restart.KINDS))
async def test_maintenance_the_cancel_stopped_is_cancelled(
    session_factory,  # noqa: F811
    monkeypatch,
    chains,  # noqa: F811
    kind,
):
    runner, agent_id, op_id, job_id = await _maintenance_with_a_cancel_on_its_way(
        session_factory, monkeypatch, kind
    )
    _agent_confirms_the_cancel(session_factory, job_id)
    await backup_restart._ended(runner, op_id)

    db = session_factory()
    op = db.get(Operation, op_id)
    repository = db.get(Repository, op.repository_id)
    assert (op.status, db.get(AgentJob, job_id).status) == ("cancelled", "canceled")
    assert repository.last_check is None and repository.last_compact is None
    assert chains == []


@pytest.mark.unit
@pytest.mark.asyncio
async def test_maintenance_that_failed_under_a_cancel_is_its_failure(
    session_factory,  # noqa: F811
    monkeypatch,
    chains,  # noqa: F811
):
    """Unchanged: the agent's failure was the verdict before, too."""
    runner, agent_id, op_id, job_id = await _maintenance_with_a_cancel_on_its_way(
        session_factory, monkeypatch, "check"
    )
    _record_job_failure(job_id, BORG_FAILED, agent_id)
    await backup_restart._ended(runner, op_id)

    db = session_factory()
    op = db.get(Operation, op_id)
    assert (op.status, db.get(AgentJob, job_id).status) == ("failed", "failed")
    assert db.get(Repository, op.repository_id).last_check is None
    assert chains == []


@pytest.mark.unit
@pytest.mark.asyncio
async def test_the_agent_that_ran_it_counts_after_the_repository_moved_on(
    session_factory,  # noqa: F811
    monkeypatch,
    chains,  # noqa: F811
):
    """The repository is given to another agent while the prune runs: the
    report of the agent that ran it is still the verdict."""
    from app.database.models import AgentMachine

    runner, agent_id, op_id, job_id = await _maintenance_with_a_cancel_on_its_way(
        session_factory, monkeypatch, "prune"
    )
    db = session_factory()
    other = AgentMachine(
        name="b",
        agent_id="agt_b",
        token_hash="x",
        token_prefix="secret-b",
        status="online",
        capabilities=["repository.prune", "jobs.cancel"],
    )
    db.add(other)
    db.flush()
    db.get(
        Repository, db.get(Operation, op_id).repository_id
    ).agent_machine_id = other.id
    db.commit()
    db.close()

    _record_job_completion(job_id, MAINTENANCE_DONE, agent_id)
    await backup_restart._ended(runner, op_id)

    assert backup_restart._state(session_factory, op_id, job_id) == (
        "completed",
        "completed",
    )
    assert chains == [op_id]
