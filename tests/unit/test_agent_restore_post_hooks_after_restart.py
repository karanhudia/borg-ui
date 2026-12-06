"""The post-restore hooks of a restore on a managed agent after a server
restart (#1646).

The hooks run on the agent, each as a `script.run` job with a record. A
restore that ended while a restart kept its task from its post-restore hooks,
or from the last of them, is taken up for those: a hook that ended counts, one
still running on the agent is waited for, and only one that never started
runs. The processes here run the real executor and hooks; the agent is played
by ending its jobs.
"""

import asyncio
import json
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest

import app.services.agent_repository_hooks as hooks_module
import app.services.operations.executors.restore as restore_executor
from app.api.agents import AgentJobCompleteRequest, _record_job_completion
from app.database.models import (
    AgentJob,
    AgentMachine,
    Operation,
    Repository,
    RepositoryScript,
    ScriptExecution,
)
from app.services.notification_service import notification_service
from app.services.operations.executors.restore import (
    AGENT_HOOKS_OWED,
    POST_HOOKS_CHOSEN,
    POST_HOOKS_ENDED,
    unfinished_agent_restores,
)
from app.services.operations.restore_facade import RestoreJobFacade
from app.services.repository_executor import SCRIPT_AGENT_JOB_TYPE
from app.services.script_library_executor import _INLINE_HOOK_COLUMNS
from app.services.restore_hooks import (
    post_hooks_after_restart,
    wait_for_post_hooks_after_restart,
)
from app.utils.process_utils import (
    RESTORE_POST_HOOKS_AFTER_RESTART,
    RESTORE_POST_HOOKS_REPORTED,
    restore_post_hooks_after_restart,
)
from tests.unit.test_agent_restore_survives_restart import (  # noqa: F401
    _killed,
    _process,
    _restart,
    _seed,
    _until,
    session_factory,
)

PRE = "stop-service"
POST = "start-service"


def _seed_with_hooks(factory, monkeypatch, *, post=(POST,), strict=False):
    """An agent repository with a pre-restore hook and `post` post-restore
    hooks, and a queued restore."""
    agent_id, operation_id = _seed(factory(), "restore", monkeypatch)
    db = factory()
    try:
        agent = db.get(AgentMachine, agent_id)
        agent.capabilities = [*agent.capabilities, "script.run"]
        repository = db.query(Repository).one()
        assigned = datetime.utcnow() - timedelta(minutes=5)
        hooks = [("pre-restore", PRE), *(("post-restore", name) for name in post)]
        for order, (hook_type, name) in enumerate(hooks):
            db.add(
                RepositoryScript(
                    repository_id=repository.id,
                    agent_script_name=name,
                    hook_type=hook_type,
                    execution_order=order,
                    enabled=True,
                    continue_on_error=not strict,
                    created_at=assigned,
                )
            )
        db.commit()
    finally:
        db.close()
    return agent_id, operation_id


def _jobs(factory, job_type=SCRIPT_AGENT_JOB_TYPE):
    db = factory()
    try:
        jobs = (
            db.query(AgentJob)
            .filter(AgentJob.job_type == job_type)
            .order_by(AgentJob.id)
            .all()
        )
        for job in jobs:
            db.expunge(job)
        return jobs
    finally:
        db.close()


def _hooks_run(factory):
    """(hook type, script, result heard) of every hook job, in order."""
    return [
        (
            job.payload["env"]["BORG_UI_HOOK_TYPE"],
            job.payload["script"]["name"],
            job.payload["env"].get("BORG_UI_RESTORE_STATUS"),
        )
        for job in _jobs(factory)
    ]


def _end_job(factory, job_id, return_code=0):
    db = factory()
    try:
        agent_id = db.get(AgentJob, job_id).agent_machine_id
    finally:
        db.close()
    _record_job_completion(
        job_id, AgentJobCompleteRequest(result={"return_code": return_code}), agent_id
    )


async def _next_hook(factory, count):
    """The `count`th hook job, once it is queued."""
    await _until(lambda: len(_jobs(factory)) >= count, timeout=5.0)
    jobs = _jobs(factory)
    assert len(jobs) == count
    return jobs[-1]


async def _extract(factory):
    await _until(lambda: _jobs(factory, "repository"), timeout=5.0)
    return _jobs(factory, "repository")[0]


async def _first_process(factory, monkeypatch, *, through="extract"):
    """Start the restore and play the agent up to `through`: "pre-hook"
    leaves the pre-restore hook running, "extract" ends the extract."""
    runner = _process(monkeypatch)
    assert runner.acquire_lease(factory())
    assert await runner.tick() == 1
    pre = await _next_hook(factory, 1)
    if through == "pre-hook":
        return runner
    _end_job(factory, pre.id)
    extract = await _extract(factory)
    _end_job(factory, extract.id)
    return runner


def _operation(factory, operation_id):
    db = factory()
    try:
        operation = db.get(Operation, operation_id)
        db.expunge(operation)
        return operation
    finally:
        db.close()


def _records(factory, operation_id, hook_type="post-restore"):
    db = factory()
    try:
        return [
            (row.agent_script_name, row.status)
            for row in db.query(ScriptExecution)
            .filter(
                ScriptExecution.operation_id == operation_id,
                ScriptExecution.hook_type == hook_type,
            )
            .order_by(ScriptExecution.id)
        ]
    finally:
        db.close()


def _hold_post_hooks(monkeypatch):
    """The process never gets to its post-restore hooks: the kill comes
    between the extract's verdict and the first of them."""
    real = restore_executor.run_restore_hooks

    async def held(db, repository, hook_type, **kwargs):
        if hook_type == "post-restore":
            await asyncio.Event().wait()
        return await real(db, repository, hook_type, **kwargs)

    monkeypatch.setattr(restore_executor, "run_restore_hooks", held)
    return lambda: monkeypatch.setattr(restore_executor, "run_restore_hooks", real)


async def _ended(runner, operation_id):
    await asyncio.wait_for(runner.running_tasks[operation_id], timeout=10.0)


@pytest.fixture
def notified(monkeypatch):
    notify = AsyncMock()
    monkeypatch.setattr(notification_service, "send_restore_failure", notify)
    monkeypatch.setattr(notification_service, "send_restore_success", AsyncMock())
    return notify


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_completed_restore_killed_before_its_post_hooks_runs_them(
    session_factory,  # noqa: F811
    monkeypatch,
    notified,
):
    _, operation_id = _seed_with_hooks(session_factory, monkeypatch)
    release = _hold_post_hooks(monkeypatch)
    runner = await _first_process(session_factory, monkeypatch)
    await _until(
        lambda: _operation(session_factory, operation_id).status == "completed"
    )
    await _killed(session_factory, runner, operation_id)
    release()
    assert _hooks_run(session_factory) == [("pre-restore", PRE, None)]

    replacement = await _restart(session_factory, monkeypatch)

    assert list(replacement.running_tasks) == [operation_id]
    hook = await _next_hook(session_factory, 2)
    assert _hooks_run(session_factory)[-1] == ("post-restore", POST, "success")
    # the restore says so while they are still to run
    assert RESTORE_POST_HOOKS_AFTER_RESTART in (
        _operation(session_factory, operation_id).error_message or ""
    )
    _end_job(session_factory, hook.id)
    await _ended(replacement, operation_id)

    operation = _operation(session_factory, operation_id)
    assert (operation.status, operation.error_message) == ("completed", None)
    assert "nfiles" in operation.result
    assert operation.params[POST_HOOKS_ENDED] is True
    assert RESTORE_POST_HOOKS_REPORTED not in operation.params
    assert _records(session_factory, operation_id) == [(POST, "completed")]
    notified.assert_not_awaited()
    db = session_factory()
    assert unfinished_agent_restores(db) == []
    db.close()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_post_hook_in_flight_is_waited_for_and_not_queued_again(
    session_factory,  # noqa: F811
    monkeypatch,
    notified,
):
    _, operation_id = _seed_with_hooks(session_factory, monkeypatch)
    runner = await _first_process(session_factory, monkeypatch)
    hook = await _next_hook(session_factory, 2)
    await _killed(session_factory, runner, operation_id)
    assert _records(session_factory, operation_id) == [(POST, "running")]

    replacement = await _restart(session_factory, monkeypatch)

    assert list(replacement.running_tasks) == [operation_id]
    await asyncio.sleep(0.6)
    assert not replacement.running_tasks[operation_id].done()
    assert len(_jobs(session_factory)) == 2
    _end_job(session_factory, hook.id)
    await _ended(replacement, operation_id)

    assert len(_jobs(session_factory)) == 2
    assert _records(session_factory, operation_id) == [(POST, "completed")]
    assert _operation(session_factory, operation_id).status == "completed"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_second_restart_between_two_hooks_runs_only_the_second(
    session_factory,  # noqa: F811
    monkeypatch,
    notified,
):
    second = "warm-cache"
    _, operation_id = _seed_with_hooks(
        session_factory, monkeypatch, post=(POST, second)
    )
    release = _hold_post_hooks(monkeypatch)
    runner = await _first_process(session_factory, monkeypatch)
    await _until(
        lambda: _operation(session_factory, operation_id).status == "completed"
    )
    await _killed(session_factory, runner, operation_id)
    release()

    middle = await _restart(session_factory, monkeypatch)
    first = await _next_hook(session_factory, 2)
    _end_job(session_factory, first.id)
    last = await _next_hook(session_factory, 3)
    # killed again, the second hook on the agent
    await _killed(session_factory, middle, operation_id)

    replacement = await _restart(session_factory, monkeypatch)

    assert list(replacement.running_tasks) == [operation_id]
    _end_job(session_factory, last.id)
    await _ended(replacement, operation_id)
    assert _hooks_run(session_factory) == [
        ("pre-restore", PRE, None),
        ("post-restore", POST, "success"),
        ("post-restore", second, "success"),
    ]
    assert _records(session_factory, operation_id) == [
        (POST, "completed"),
        (second, "completed"),
    ]
    operation = _operation(session_factory, operation_id)
    assert (operation.status, operation.error_message) == ("completed", None)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_restore_the_restart_failed_under_its_pre_hook_gets_its_post_hooks(
    session_factory,  # noqa: F811
    monkeypatch,
    notified,
):
    _, operation_id = _seed_with_hooks(session_factory, monkeypatch)
    runner = await _first_process(session_factory, monkeypatch, through="pre-hook")
    pre = _jobs(session_factory)[0]
    await _killed(session_factory, runner, operation_id)

    replacement = await _restart(session_factory, monkeypatch)

    # no extract was queued: the recovery ends the restore, and its task
    # is taken up for the hooks
    operation = _operation(session_factory, operation_id)
    assert operation.status == "failed"
    assert "interrupted by restart" in operation.error_message
    assert list(replacement.running_tasks) == [operation_id]
    # the pre-restore hook still runs on the agent: nothing starts beside it
    await asyncio.sleep(0.6)
    assert len(_jobs(session_factory)) == 1
    _end_job(session_factory, pre.id)
    hook = await _next_hook(session_factory, 2)
    assert _hooks_run(session_factory)[-1] == ("post-restore", POST, "failure")
    _end_job(session_factory, hook.id)
    await _ended(replacement, operation_id)

    assert _jobs(session_factory, "repository") == []
    assert _records(session_factory, operation_id, "pre-restore") == [
        (PRE, "completed")
    ]
    operation = _operation(session_factory, operation_id)
    assert operation.status == "failed"
    assert operation.error_message == "interrupted by restart"
    assert operation.params[POST_HOOKS_ENDED] is True


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_hook_that_fails_after_the_restart_is_said_and_not_tried_again(
    session_factory,  # noqa: F811
    monkeypatch,
    notified,
):
    _, operation_id = _seed_with_hooks(session_factory, monkeypatch, strict=True)
    release = _hold_post_hooks(monkeypatch)
    runner = await _first_process(session_factory, monkeypatch)
    await _until(
        lambda: _operation(session_factory, operation_id).status == "completed"
    )
    await _killed(session_factory, runner, operation_id)
    release()

    replacement = await _restart(session_factory, monkeypatch)
    hook = await _next_hook(session_factory, 2)
    _end_job(session_factory, hook.id, return_code=2)
    await _ended(replacement, operation_id)

    operation = _operation(session_factory, operation_id)
    assert operation.status == "failed"
    lines = operation.error_message.split("\n")
    assert "postRestoreHooksFailed" in lines[0]
    assert lines[-1] == RESTORE_POST_HOOKS_AFTER_RESTART
    assert operation.params[RESTORE_POST_HOOKS_REPORTED] is True
    notified.assert_awaited_once()

    await _killed(session_factory, replacement, operation_id)
    later = await _restart(session_factory, monkeypatch)
    assert later.running_tasks == {}
    assert len(_jobs(session_factory)) == 2


@pytest.mark.unit
@pytest.mark.asyncio
async def test_hooks_an_error_stopped_short_are_finished_after_a_restart(
    session_factory,  # noqa: F811
    monkeypatch,
    notified,
):
    second = "warm-cache"
    _, operation_id = _seed_with_hooks(
        session_factory, monkeypatch, post=(POST, second)
    )
    real_wait = hooks_module.wait_for_agent_script_job
    waits = []

    async def wait(db, agent_job_id, **kwargs):
        waits.append(agent_job_id)
        if len(waits) == 2:
            # the first post-restore hook: the server loses sight of its job
            raise RuntimeError("database is locked")
        return await real_wait(db, agent_job_id, **kwargs)

    monkeypatch.setattr(hooks_module, "wait_for_agent_script_job", wait)
    runner = await _first_process(session_factory, monkeypatch)
    await _ended(runner, operation_id)

    # the restore says its hooks failed, and is not marked as past them
    operation = _operation(session_factory, operation_id)
    assert operation.status == "failed"
    assert "postRestoreHooksFailed" in operation.error_message
    assert POST_HOOKS_ENDED not in operation.params
    first = _jobs(session_factory)[1]
    assert first.status == "queued"
    db = session_factory()
    runner.release_lease(db)
    db.close()

    replacement = await _restart(session_factory, monkeypatch)

    assert list(replacement.running_tasks) == [operation_id]
    _end_job(session_factory, first.id)
    last = await _next_hook(session_factory, 3)
    _end_job(session_factory, last.id)
    await _ended(replacement, operation_id)
    # both heard what the first one was told, and each ran once
    assert _hooks_run(session_factory)[1:] == [
        ("post-restore", POST, "success"),
        ("post-restore", second, "success"),
    ]
    assert _records(session_factory, operation_id) == [
        (POST, "completed"),
        (second, "completed"),
    ]
    operation = _operation(session_factory, operation_id)
    assert operation.status == "failed"
    # one line from the run the error broke off, and none of the restart's
    assert operation.error_message.count("postRestoreHooks") == 1
    assert RESTORE_POST_HOOKS_AFTER_RESTART not in operation.error_message
    assert operation.params[POST_HOOKS_ENDED] is True


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_hook_in_flight_whose_assignment_was_disabled_is_waited_for(
    session_factory,  # noqa: F811
    monkeypatch,
    notified,
):
    second = "warm-cache"
    _, operation_id = _seed_with_hooks(
        session_factory, monkeypatch, post=(POST, second)
    )
    runner = await _first_process(session_factory, monkeypatch)
    first = await _next_hook(session_factory, 2)
    await _killed(session_factory, runner, operation_id)
    db = session_factory()
    db.query(RepositoryScript).filter(
        RepositoryScript.agent_script_name == POST
    ).update({RepositoryScript.enabled: False})
    db.commit()
    db.close()

    replacement = await _restart(session_factory, monkeypatch)

    # the next hook does not start beside the one still on the agent
    await asyncio.sleep(0.6)
    assert len(_jobs(session_factory)) == 2
    _end_job(session_factory, first.id)
    last = await _next_hook(session_factory, 3)
    assert _hooks_run(session_factory)[-1] == ("post-restore", second, "success")
    _end_job(session_factory, last.id)
    await _ended(replacement, operation_id)
    assert _records(session_factory, operation_id) == [
        (POST, "completed"),
        (second, "completed"),
    ]
    assert _operation(session_factory, operation_id).status == "completed"


async def _fails_in_flight_without_its_assignment(factory, monkeypatch, change):
    """The strict post-restore hook is on the agent when the process dies;
    `change` takes its assignment away before the restart, and the hook
    then fails. Returns the restore's id once the task taken up ended."""
    _, operation_id = _seed_with_hooks(factory, monkeypatch, strict=True)
    runner = await _first_process(factory, monkeypatch)
    hook = await _next_hook(factory, 2)
    await _killed(factory, runner, operation_id)
    db = factory()
    change(
        db.query(RepositoryScript).filter(RepositoryScript.agent_script_name == POST)
    )
    db.commit()
    db.close()

    replacement = await _restart(factory, monkeypatch)
    _end_job(factory, hook.id, return_code=2)
    await _ended(replacement, operation_id)
    assert _records(factory, operation_id) == [(POST, "failed")]
    assert len(_jobs(factory)) == 2
    return operation_id


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_strict_hook_disabled_in_flight_that_fails_fails_the_restore(
    session_factory,  # noqa: F811
    monkeypatch,
    notified,
):
    operation_id = await _fails_in_flight_without_its_assignment(
        session_factory,
        monkeypatch,
        lambda assignment: assignment.update({RepositoryScript.enabled: False}),
    )

    operation = _operation(session_factory, operation_id)
    assert operation.status == "failed"
    assert "postRestoreHooksFailed" in operation.error_message
    assert operation.params[RESTORE_POST_HOOKS_REPORTED] is True
    notified.assert_awaited_once()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_hook_removed_in_flight_that_fails_is_a_warning_in_the_log(
    session_factory,  # noqa: F811
    monkeypatch,
    notified,
):
    operation_id = await _fails_in_flight_without_its_assignment(
        session_factory, monkeypatch, lambda assignment: assignment.delete()
    )

    operation = _operation(session_factory, operation_id)
    assert operation.status == "completed"
    assert operation.error_message is None
    db = session_factory()
    try:
        assert POST in RestoreJobFacade(db, db.get(Operation, operation_id)).logs
    finally:
        db.close()
    notified.assert_not_awaited()


def _enable(factory, name, enabled):
    db = factory()
    try:
        db.query(RepositoryScript).filter(
            RepositoryScript.agent_script_name == name
        ).update({RepositoryScript.enabled: enabled})
        db.commit()
    finally:
        db.close()


def _hooks_counted(factory, operation_id):
    """(failed, total) of the post-restore hooks, as the restore says it."""
    message = _operation(factory, operation_id).error_message.split("\n")[0]
    assert "postRestoreHooksFailed" in message
    params = json.loads(message)["params"]
    return params["failed"], params["total"]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_hook_enabled_again_while_it_is_waited_for_counts_once(
    session_factory,  # noqa: F811
    monkeypatch,
    notified,
):
    _, operation_id = _seed_with_hooks(session_factory, monkeypatch, strict=True)
    runner = await _first_process(session_factory, monkeypatch)
    hook = await _next_hook(session_factory, 2)
    await _killed(session_factory, runner, operation_id)
    _enable(session_factory, POST, False)

    replacement = await _restart(session_factory, monkeypatch)
    await asyncio.sleep(0.6)
    _enable(session_factory, POST, True)
    _end_job(session_factory, hook.id, return_code=2)
    await _ended(replacement, operation_id)

    assert _hooks_counted(session_factory, operation_id) == (1, 1)
    assert len(_jobs(session_factory)) == 2
    notified.assert_awaited_once()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_hook_disabled_after_it_was_counted_is_not_counted_again(
    session_factory,  # noqa: F811
    monkeypatch,
    notified,
):
    second = "warm-cache"
    _, operation_id = _seed_with_hooks(
        session_factory, monkeypatch, post=(POST, second), strict=True
    )
    runner = await _first_process(session_factory, monkeypatch)
    first = await _next_hook(session_factory, 2)
    await _killed(session_factory, runner, operation_id)

    replacement = await _restart(session_factory, monkeypatch)
    _end_job(session_factory, first.id, return_code=2)
    last = await _next_hook(session_factory, 3)
    # the resumed pass has counted the first hook and waits for the second
    _enable(session_factory, POST, False)
    _end_job(session_factory, last.id)
    await _ended(replacement, operation_id)

    assert _hooks_counted(session_factory, operation_id) == (1, 2)
    notified.assert_awaited_once()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_hook_in_flight_keeps_the_longest_timeout_its_script_was_given(
    session_factory,  # noqa: F811
    monkeypatch,
    notified,
):
    """A hook due only after a success, with a timeout of its own, and the
    same script assigned a second time with a shorter one."""
    _, operation_id = _seed_with_hooks(session_factory, monkeypatch)
    db = session_factory()
    assignment = (
        db.query(RepositoryScript)
        .filter(RepositoryScript.agent_script_name == POST)
        .one()
    )
    assignment.custom_run_on = "success"
    assignment.custom_timeout = 600
    # the repository's own timeout is over long before the hook's is
    repository = db.get(Repository, assignment.repository_id)
    setattr(repository, _INLINE_HOOK_COLUMNS["post-restore"][1], 1)
    db.add(
        RepositoryScript(
            repository_id=assignment.repository_id,
            agent_script_name=POST,
            hook_type="post-restore",
            execution_order=9,
            enabled=False,
            custom_timeout=1,
        )
    )
    db.commit()
    db.close()
    runner = await _first_process(session_factory, monkeypatch)
    hook = await _next_hook(session_factory, 2)
    await _killed(session_factory, runner, operation_id)
    await asyncio.sleep(1.2)

    replacement = await _restart(session_factory, monkeypatch)

    await asyncio.sleep(0.8)
    assert _jobs(session_factory)[-1].status == "queued"
    _end_job(session_factory, hook.id)
    await _ended(replacement, operation_id)
    assert _records(session_factory, operation_id) == [(POST, "completed")]
    assert _operation(session_factory, operation_id).status == "completed"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_failed_restore_whose_hooks_all_ended_is_still_seen_through(
    session_factory,  # noqa: F811
    monkeypatch,
    notified,
):
    """The kill came after the last hook's record and before the task said
    what the hooks made of the restore."""
    _, operation_id = _seed_with_hooks(session_factory, monkeypatch, strict=True)
    runner = await _first_process(session_factory, monkeypatch, through="pre-hook")
    await _killed(session_factory, runner, operation_id)
    middle = await _restart(session_factory, monkeypatch)
    _end_job(session_factory, _jobs(session_factory)[0].id)
    hook = await _next_hook(session_factory, 2)
    await _killed(session_factory, middle, operation_id)
    _end_job(session_factory, hook.id, return_code=2)
    db = session_factory()
    record = db.query(ScriptExecution).filter_by(hook_type="post-restore").one()
    record.status, record.exit_code = "failed", 2
    record.error_message = "exit code 2"
    db.commit()
    db.close()

    replacement = await _restart(session_factory, monkeypatch)

    assert list(replacement.running_tasks) == [operation_id]
    await _ended(replacement, operation_id)
    assert len(_jobs(session_factory)) == 2
    operation = _operation(session_factory, operation_id)
    assert operation.status == "failed"
    assert "postRestoreHooksAlsoFailed" in operation.error_message
    assert operation.params[RESTORE_POST_HOOKS_REPORTED] is True
    notified.assert_awaited_once()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_post_hooks_do_not_start_beside_a_pre_hook_the_wait_lost(
    session_factory,  # noqa: F811
    monkeypatch,
    notified,
):
    _, operation_id = _seed_with_hooks(session_factory, monkeypatch)
    runner = await _first_process(session_factory, monkeypatch, through="pre-hook")
    await _killed(session_factory, runner, operation_id)

    async def lost(db, repository, **kwargs):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(restore_executor, "wait_for_hooks_in_flight", lost)
    replacement = await _restart(session_factory, monkeypatch)
    await _ended(replacement, operation_id)

    # no post-restore hook was queued; the restore says so, once
    assert len(_jobs(session_factory)) == 1
    operation = _operation(session_factory, operation_id)
    assert operation.status == "failed"
    assert operation.error_message.split("\n")[-1] == RESTORE_POST_HOOKS_AFTER_RESTART
    assert operation.params[RESTORE_POST_HOOKS_REPORTED] is True
    assert POST_HOOKS_ENDED not in operation.params
    notified.assert_awaited_once()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_restore_past_its_hooks_without_its_result_gets_the_result(
    session_factory,  # noqa: F811
    monkeypatch,
    notified,
):
    """The kill came between the task's last commit and the runner's."""
    _, operation_id = _seed_with_hooks(session_factory, monkeypatch)
    runner = await _first_process(session_factory, monkeypatch)
    hook = await _next_hook(session_factory, 2)
    _end_job(session_factory, hook.id)
    await _ended(runner, operation_id)
    db = session_factory()
    operation = db.get(Operation, operation_id)
    assert operation.params[POST_HOOKS_ENDED] is True
    operation.result = None
    db.commit()
    runner.release_lease(db)
    db.close()

    replacement = await _restart(session_factory, monkeypatch)

    assert list(replacement.running_tasks) == [operation_id]
    await _ended(replacement, operation_id)
    assert len(_jobs(session_factory)) == 2
    operation = _operation(session_factory, operation_id)
    assert (operation.status, operation.error_message) == ("completed", None)
    assert "nfiles" in operation.result
    notified.assert_not_awaited()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_hook_assigned_after_the_restore_ended_is_not_run(
    session_factory,  # noqa: F811
    monkeypatch,
    notified,
):
    _, operation_id = _seed_with_hooks(session_factory, monkeypatch)
    release = _hold_post_hooks(monkeypatch)
    runner = await _first_process(session_factory, monkeypatch)
    await _until(
        lambda: _operation(session_factory, operation_id).status == "completed"
    )
    await _killed(session_factory, runner, operation_id)
    release()
    db = session_factory()
    db.add(
        RepositoryScript(
            repository_id=db.query(Repository).one().id,
            agent_script_name="added-later",
            hook_type="post-restore",
            execution_order=9,
            enabled=True,
            created_at=datetime.utcnow() + timedelta(seconds=5),
        )
    )
    db.commit()
    db.close()

    replacement = await _restart(session_factory, monkeypatch)
    hook = await _next_hook(session_factory, 2)
    _end_job(session_factory, hook.id)
    await _ended(replacement, operation_id)

    assert [name for _, name, _ in _hooks_run(session_factory)] == [PRE, POST]
    assert _operation(session_factory, operation_id).status == "completed"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_restore_from_before_the_mark_is_not_taken_up(
    session_factory,  # noqa: F811
    monkeypatch,
    notified,
):
    """A row an older server left has no mark: today's assignments say
    nothing about what its hooks were."""
    _, operation_id = _seed_with_hooks(session_factory, monkeypatch)
    db = session_factory()
    operation = db.get(Operation, operation_id)
    operation.status = "failed"
    operation.started_at = operation.completed_at = datetime.utcnow()
    db.add(
        ScriptExecution(
            repository_id=operation.repository_id,
            operation_id=operation_id,
            agent_script_name=PRE,
            hook_type="pre-restore",
            status="completed",
            triggered_by="restore",
            started_at=datetime.utcnow(),
        )
    )
    db.commit()
    assert unfinished_agent_restores(db) == []
    db.close()

    replacement = await _restart(session_factory, monkeypatch)

    assert replacement.running_tasks == {}
    assert _jobs(session_factory) == []


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_hook_enabled_after_the_restore_started_is_seen_through(
    session_factory,  # noqa: F811
    monkeypatch,
    notified,
):
    """The mark does not depend on the hooks assigned when the restore
    starts: one enabled while it waits for its turn runs for it."""
    _, operation_id = _seed_with_hooks(session_factory, monkeypatch)
    _enable(session_factory, PRE, False)
    _enable(session_factory, POST, False)
    runner = _process(monkeypatch)
    assert runner.acquire_lease(session_factory())
    assert await runner.tick() == 1
    extract = await _extract(session_factory)
    assert _operation(session_factory, operation_id).params[AGENT_HOOKS_OWED] is True
    _enable(session_factory, POST, True)
    _end_job(session_factory, extract.id)
    hook = await _next_hook(session_factory, 1)
    await _killed(session_factory, runner, operation_id)

    replacement = await _restart(session_factory, monkeypatch)
    _end_job(session_factory, hook.id)
    await _ended(replacement, operation_id)

    operation = _operation(session_factory, operation_id)
    assert (operation.status, operation.error_message) == ("completed", None)
    assert operation.params[POST_HOOKS_ENDED] is True
    assert len(_jobs(session_factory)) == 1


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_first_run_marks_and_ends_its_hooks(
    session_factory,  # noqa: F811
    monkeypatch,
    notified,
):
    _, operation_id = _seed_with_hooks(session_factory, monkeypatch)
    runner = await _first_process(session_factory, monkeypatch)
    hook = await _next_hook(session_factory, 2)
    chosen = _operation(session_factory, operation_id).params
    assert chosen[AGENT_HOOKS_OWED] is True
    assert chosen[POST_HOOKS_CHOSEN]["result"] == "success"
    assert POST_HOOKS_ENDED not in chosen
    _end_job(session_factory, hook.id)
    await _ended(runner, operation_id)

    operation = _operation(session_factory, operation_id)
    assert (operation.status, operation.error_message) == ("completed", None)
    assert operation.params[POST_HOOKS_ENDED] is True
    db = session_factory()
    assert unfinished_agent_restores(db) == []
    db.close()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_later_restores_pre_hooks_wait_for_the_task_taken_up(
    session_factory,  # noqa: F811
    monkeypatch,
    notified,
):
    _, operation_id = _seed_with_hooks(session_factory, monkeypatch)
    release = _hold_post_hooks(monkeypatch)
    runner = await _first_process(session_factory, monkeypatch)
    await _until(
        lambda: _operation(session_factory, operation_id).status == "completed"
    )
    await _killed(session_factory, runner, operation_id)
    release()
    db = session_factory()
    repository_id = db.query(Repository).one().id
    db.close()

    replacement = await _restart(session_factory, monkeypatch)
    hook = await _next_hook(session_factory, 2)

    assert post_hooks_after_restart[operation_id][0] == repository_id
    waiter = asyncio.create_task(wait_for_post_hooks_after_restart(repository_id))
    await asyncio.sleep(0.2)
    assert not waiter.done()
    _end_job(session_factory, hook.id)
    await _ended(replacement, operation_id)
    await asyncio.wait_for(waiter, timeout=2.0)
    await asyncio.sleep(0)
    assert operation_id not in post_hooks_after_restart


@pytest.mark.unit
@pytest.mark.asyncio
async def test_the_server_side_sweep_leaves_an_agent_restore_alone(
    session_factory,  # noqa: F811
    monkeypatch,
    notified,
):
    _, operation_id = _seed_with_hooks(session_factory, monkeypatch)
    release = _hold_post_hooks(monkeypatch)
    runner = await _first_process(session_factory, monkeypatch)
    await _until(
        lambda: _operation(session_factory, operation_id).status == "completed"
    )
    await _killed(session_factory, runner, operation_id)
    release()
    replacement = await _restart(session_factory, monkeypatch)
    await _next_hook(session_factory, 2)
    # killed with the line on the restore
    await _killed(session_factory, replacement, operation_id)
    before = _operation(session_factory, operation_id)
    assert RESTORE_POST_HOOKS_AFTER_RESTART in before.error_message

    db = session_factory()
    assert restore_post_hooks_after_restart(db) == []
    db.close()

    after = _operation(session_factory, operation_id)
    assert (after.status, after.error_message) == (before.status, before.error_message)
