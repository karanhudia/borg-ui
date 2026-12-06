"""Agent restore post-hooks that a server restart left unfinished."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import app.services.agent_repository_hooks as agent_repository_hooks
import app.services.operations.executors.restore as restore_executor
from app.services.agent_repository_hooks import (
    HookResume,
    LegacyHookOwnerAmbiguous,
    _hooks_with_records,
    agent_hooks,
    finish_recorded_agent_hook_jobs,
)
from app.api.agents import (
    AgentJobCompleteRequest,
    _record_job_completion,
    _requeue_stale_agent_jobs,
)
from app.database.models import (
    AgentJob,
    AgentMachine,
    Operation,
    Repository,
    RepositoryScript,
    ScriptExecution,
)
from app.services.repository_executor import SCRIPT_AGENT_JOB_TYPE
from app.services.repository_executor import queue_agent_repository_operation_job
from app.services.agent_job_reaper import reap_stale_agent_jobs
from app.services.operations.restore_facade import CANCELLED_BY_USER
from app.services.restore_hooks import (
    post_hooks_after_restart,
    run_restore_hooks,
    wait_for_post_hooks_after_restart,
)
from app.utils.process_utils import (
    RESTORE_POST_HOOKS_AFTER_RESTART,
    RESTORE_POST_HOOKS_REPORTED,
)
from tests.unit.test_agent_restore_survives_restart import (  # noqa: F401
    _killed,
    _restart,
    _seed,
    _start,
    _until,
    _process,
    session_factory,
)


def _assign_hooks_after_prehook(factory, operation_id, *names):
    db = factory()
    try:
        agent = db.query(AgentMachine).one()
        agent.capabilities = [*agent.capabilities, "script.run"]
        operation = db.get(Operation, operation_id)
        repository = db.get(Repository, operation.repository_id)
        now = datetime.utcnow()
        if operation.started_at is None:
            operation.started_at = now
        db.add(
            RepositoryScript(
                repository_id=repository.id,
                agent_script_name="stop-service",
                hook_type="pre-restore",
                execution_order=0,
                enabled=True,
            )
        )
        for order, name in enumerate(names, start=1):
            db.add(
                RepositoryScript(
                    repository_id=repository.id,
                    agent_script_name=name,
                    hook_type="post-restore",
                    execution_order=order,
                    enabled=True,
                )
            )
        db.add(
            ScriptExecution(
                repository_id=repository.id,
                operation_id=operation_id,
                agent_script_name="stop-service",
                hook_type="pre-restore",
                status="completed",
                triggered_by="restore",
                started_at=now,
                completed_at=now,
            )
        )
        db.commit()
    finally:
        db.close()


def _restore_with_owed_hook(factory, monkeypatch, status, *names):
    _, operation_id = _seed(factory(), "restore", monkeypatch)
    _assign_hooks_after_prehook(factory, operation_id, *(names or ("start-service",)))
    db = factory()
    try:
        operation = db.get(Operation, operation_id)
        operation.status = status
        if status != "running":
            operation.completed_at = datetime.utcnow()
        db.commit()
    finally:
        db.close()
    return operation_id


def _script_jobs(factory):
    db = factory()
    try:
        jobs = (
            db.query(AgentJob)
            .filter(AgentJob.job_type == SCRIPT_AGENT_JOB_TYPE)
            .order_by(AgentJob.id)
            .all()
        )
        for job in jobs:
            db.expunge(job)
        return jobs
    finally:
        db.close()


def _post_records(factory, operation_id):
    db = factory()
    try:
        return [
            (row.agent_script_name, row.status, row.agent_job_id)
            for row in db.query(ScriptExecution)
            .filter(
                ScriptExecution.operation_id == operation_id,
                ScriptExecution.hook_type == "post-restore",
            )
            .order_by(ScriptExecution.id)
        ]
    finally:
        db.close()


def _finish_job(factory, job_id, return_code=0):
    db = factory()
    try:
        agent_id = db.get(AgentJob, job_id).agent_machine_id
    finally:
        db.close()
    assert (
        _record_job_completion(
            job_id,
            AgentJobCompleteRequest(result={"return_code": return_code}),
            agent_id,
        )[1]
        == "completed"
    )


async def _queued_script(factory, count):
    await _until(lambda: len(_script_jobs(factory)) == count, timeout=3.0)
    return _script_jobs(factory)[-1]


async def _end(runner, operation_id):
    await asyncio.wait_for(runner.running_tasks[operation_id], timeout=10.0)


async def _cancel_tasks(runner):
    for task in runner.running_tasks.values():
        task.cancel()
    await asyncio.gather(*runner.running_tasks.values(), return_exceptions=True)


async def _restart_after(factory, monkeypatch, runner):
    db = factory()
    try:
        runner.release_lease(db)
    finally:
        db.close()
    return await _restart(factory, monkeypatch)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_resumed_pre_hook_does_not_wait_on_another_recovery_task(
    session_factory,  # noqa: F811
    monkeypatch,
):
    operation_id = _restore_with_owed_hook(session_factory, monkeypatch, "completed")
    db = session_factory()
    repository = db.query(Repository).one()
    blocked = asyncio.Event()
    peer = asyncio.create_task(blocked.wait())
    post_hooks_after_restart[999] = (repository.id, peer)
    try:
        result = await asyncio.wait_for(
            run_restore_hooks(
                db,
                repository,
                "pre-restore",
                operation_id=operation_id,
                archive="the-archive",
                destination="/restore/target",
                resume=HookResume(ended=True),
            ),
            timeout=1.0,
        )
        assert result.success
    finally:
        post_hooks_after_restart.pop(999, None)
        peer.cancel()
        await asyncio.gather(peer, return_exceptions=True)
        db.close()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_completed_agent_restore_still_owes_its_post_hook_after_restart(
    session_factory,  # noqa: F811
    monkeypatch,
):
    """The service committed success but the server died before cleanup ran."""
    operation_id = _restore_with_owed_hook(session_factory, monkeypatch, "completed")
    db = session_factory()
    try:
        agent = db.query(AgentMachine).one()
        agent.capabilities = [*(agent.capabilities or []), "script.run.keepalive"]
        db.commit()
    finally:
        db.close()
    replacement = await _restart(session_factory, monkeypatch)
    try:
        assert list(replacement.running_tasks) == [operation_id]
        job = await _queued_script(session_factory, 1)
        assert job.payload["script"]["name"] == "start-service"
        assert job.payload["env"]["BORG_UI_HOOK_TYPE"] == "post-restore"
        assert job.payload["env"]["BORG_UI_JOB_ID"] == str(operation_id)
        assert job.payload["env"]["BORG_UI_RESTORE_STATUS"] == "success"
        assert job.payload["env"]["BORG_UI_ARCHIVE_NAME"] == "the-archive"
        assert job.payload["env"]["BORG_UI_RESTORE_DESTINATION"] == "/restore/target"
        assert datetime.fromisoformat(
            job.payload["restore_hook_deadline"]
        ) > datetime.now(timezone.utc)
        assert job.payload.get("restore_hook_keepalive") is not True
        db = session_factory()
        try:
            repository_id = db.get(Operation, operation_id).repository_id
        finally:
            db.close()
        waiter = asyncio.create_task(wait_for_post_hooks_after_restart(repository_id))
        await asyncio.sleep(0.05)
        assert not waiter.done()
        _finish_job(session_factory, job.id)
        await _end(replacement, operation_id)
        await asyncio.wait_for(waiter, timeout=1.0)
        assert _post_records(session_factory, operation_id) == [
            ("start-service", "completed", job.id)
        ]
        db = session_factory()
        try:
            assignment = (
                db.query(RepositoryScript)
                .filter(RepositoryScript.hook_type == "post-restore")
                .one()
            )
            execution = (
                db.query(ScriptExecution)
                .filter(ScriptExecution.hook_type == "post-restore")
                .one()
            )
            assert execution.repository_script_id == assignment.id
            assert execution.hook_policy["timeout"] == 300
            db.add(
                RepositoryScript(
                    repository_id=db.get(Operation, operation_id).repository_id,
                    agent_script_name="assigned-later",
                    hook_type="post-restore",
                    execution_order=2,
                    enabled=True,
                )
            )
            db.commit()
        finally:
            db.close()
        with monkeypatch.context() as patch:
            patch.setattr(
                restore_executor,
                "kept_agent_job",
                lambda *args: pytest.fail("settled restore looked up an agent job"),
            )
            again = await _restart_after(session_factory, monkeypatch, replacement)
        assert not again.running_tasks
        assert len(_script_jobs(session_factory)) == 1
    finally:
        await _cancel_tasks(replacement)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_assignment_added_after_restore_completion_is_not_started(
    session_factory,  # noqa: F811
    monkeypatch,
):
    operation_id = _restore_with_owed_hook(session_factory, monkeypatch, "completed")
    db = session_factory()
    try:
        operation = db.get(Operation, operation_id)
        operation.completed_at = datetime.utcnow() - timedelta(minutes=1)
        db.query(RepositoryScript).filter(
            RepositoryScript.hook_type == "post-restore"
        ).one().created_at = operation.completed_at - timedelta(minutes=1)
        db.add(
            RepositoryScript(
                repository_id=operation.repository_id,
                agent_script_name="assigned-later",
                hook_type="post-restore",
                execution_order=2,
                enabled=True,
            )
        )
        db.commit()
    finally:
        db.close()

    replacement = await _restart(session_factory, monkeypatch)
    try:
        first = await _queued_script(session_factory, 1)
        _finish_job(session_factory, first.id)
        await _end(replacement, operation_id)
        assert [
            job.payload["script"]["name"] for job in _script_jobs(session_factory)
        ] == ["start-service"]
    finally:
        await _cancel_tasks(replacement)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_new_post_hook_assignment_after_first_record_is_not_selected(
    session_factory,  # noqa: F811
    monkeypatch,
):
    operation_id = _restore_with_owed_hook(session_factory, monkeypatch, "completed")
    db = session_factory()
    try:
        operation = db.get(Operation, operation_id)
        repository = db.get(Repository, operation.repository_id)
        original = (
            db.query(RepositoryScript)
            .filter(RepositoryScript.hook_type == "post-restore")
            .one()
        )
        first_at = operation.started_at + timedelta(seconds=1)
        original.created_at = operation.started_at
        operation.completed_at = first_at + timedelta(seconds=2)
        db.add(
            ScriptExecution(
                repository_id=repository.id,
                operation_id=operation_id,
                repository_script_id=original.id,
                agent_script_name=original.agent_script_name,
                hook_type="post-restore",
                status="completed",
                triggered_by="restore",
                started_at=first_at,
                completed_at=first_at,
            )
        )
        db.add(
            RepositoryScript(
                repository_id=repository.id,
                agent_script_name="assigned-later",
                hook_type="post-restore",
                execution_order=2,
                created_at=first_at + timedelta(seconds=1),
                enabled=True,
            )
        )
        db.commit()
    finally:
        db.close()

    replacement = await _restart(session_factory, monkeypatch)
    try:
        await asyncio.wait_for(replacement.running_tasks[operation_id], timeout=2)
        assert not _script_jobs(session_factory)
    finally:
        await _cancel_tasks(replacement)


@pytest.mark.unit
def test_legacy_record_belongs_to_assignment_selected_for_restore_result(
    session_factory,  # noqa: F811
    monkeypatch,
):
    operation_id = _restore_with_owed_hook(session_factory, monkeypatch, "completed")
    db = session_factory()
    try:
        operation = db.get(Operation, operation_id)
        repository = db.get(Repository, operation.repository_id)
        warning_hook = (
            db.query(RepositoryScript)
            .filter(RepositoryScript.hook_type == "post-restore")
            .one()
        )
        warning_hook.custom_run_on = "warning"
        success_hook = RepositoryScript(
            repository_id=repository.id,
            agent_script_name=warning_hook.agent_script_name,
            hook_type="post-restore",
            custom_run_on="success",
            execution_order=2,
            enabled=True,
        )
        db.add(success_hook)
        db.flush()
        record = ScriptExecution(
            repository_id=repository.id,
            operation_id=operation_id,
            agent_script_name=success_hook.agent_script_name,
            hook_type="post-restore",
            status="completed",
            triggered_by="restore",
            started_at=datetime.utcnow() + timedelta(seconds=1),
        )
        db.add(record)
        db.commit()
        with pytest.raises(LegacyHookOwnerAmbiguous):
            _hooks_with_records(
                db,
                agent_hooks(db, repository, "post-restore", "success"),
                operation_id=operation_id,
                hook_type="post-restore",
                resume=HookResume(
                    since=operation.started_at, assigned_by=operation.completed_at
                ),
                backup_result="success",
            )
    finally:
        db.close()


@pytest.mark.unit
def test_deleted_legacy_owner_cannot_credit_same_name_replacement(
    session_factory,  # noqa: F811
    monkeypatch,
):
    operation_id = _restore_with_owed_hook(session_factory, monkeypatch, "completed")
    db = session_factory()
    try:
        operation = db.get(Operation, operation_id)
        repository = db.get(Repository, operation.repository_id)
        old = (
            db.query(RepositoryScript)
            .filter(RepositoryScript.hook_type == "post-restore")
            .one()
        )
        record = ScriptExecution(
            repository_id=repository.id,
            operation_id=operation_id,
            agent_script_name=old.agent_script_name,
            hook_type="post-restore",
            status="completed",
            triggered_by="restore",
            started_at=datetime.utcnow(),
        )
        db.add(record)
        db.flush()
        db.delete(old)
        db.flush()
        replacement = RepositoryScript(
            repository_id=repository.id,
            agent_script_name=record.agent_script_name,
            hook_type="post-restore",
            execution_order=1,
            enabled=True,
            created_at=record.started_at,
        )
        db.add(replacement)
        db.commit()
        with pytest.raises(LegacyHookOwnerAmbiguous):
            _hooks_with_records(
                db,
                [replacement],
                operation_id=operation_id,
                hook_type="post-restore",
                resume=HookResume(since=operation.started_at),
                backup_result="success",
            )
    finally:
        db.close()


@pytest.mark.unit
def test_unrelated_legacy_name_does_not_block_selected_hook_recovery(
    session_factory,  # noqa: F811
    monkeypatch,
):
    operation_id = _restore_with_owed_hook(session_factory, monkeypatch, "completed")
    db = session_factory()
    try:
        operation = db.get(Operation, operation_id)
        repository = db.get(Repository, operation.repository_id)
        selected = (
            db.query(RepositoryScript)
            .filter(
                RepositoryScript.repository_id == repository.id,
                RepositoryScript.hook_type == "post-restore",
            )
            .one()
        )
        for order in (2, 3):
            db.add(
                RepositoryScript(
                    repository_id=repository.id,
                    agent_script_name="unrelated",
                    hook_type="post-restore",
                    execution_order=order,
                    enabled=False,
                )
            )
        db.add(
            ScriptExecution(
                repository_id=repository.id,
                operation_id=operation_id,
                agent_script_name="unrelated",
                hook_type="post-restore",
                status="completed",
                triggered_by="restore",
                started_at=datetime.utcnow(),
                completed_at=datetime.utcnow(),
            )
        )
        db.commit()

        recovered = _hooks_with_records(
            db,
            [selected],
            operation_id=operation_id,
            hook_type="post-restore",
            backup_result="success",
            resume=HookResume(since=operation.started_at),
        )
        assert recovered == [(selected, None)]
    finally:
        db.close()


@pytest.mark.unit
def test_restore_ambiguity_rule_does_not_interrupt_backup_hook_matching(
    session_factory,  # noqa: F811
    monkeypatch,
):
    operation_id = _restore_with_owed_hook(session_factory, monkeypatch, "completed")
    db = session_factory()
    try:
        operation = db.get(Operation, operation_id)
        hooks = [
            RepositoryScript(
                repository_id=operation.repository_id,
                agent_script_name="same-backup-script",
                hook_type="post-backup",
                execution_order=order,
                enabled=True,
            )
            for order in (1, 2)
        ]
        db.add_all(hooks)
        db.flush()
        record = ScriptExecution(
            repository_id=operation.repository_id,
            operation_id=operation_id,
            agent_script_name="same-backup-script",
            hook_type="post-backup",
            status="completed",
            triggered_by="backup",
            started_at=datetime.utcnow(),
            completed_at=datetime.utcnow(),
        )
        db.add(record)
        db.commit()

        recovered = _hooks_with_records(
            db,
            hooks,
            operation_id=operation_id,
            hook_type="post-backup",
            backup_result="success",
            resume=HookResume(since=operation.started_at),
        )
        assert recovered == [(hooks[0], record), (hooks[1], None)]
    finally:
        db.close()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_disabled_saved_post_hook_without_a_job_is_not_started(
    session_factory,  # noqa: F811
    monkeypatch,
):
    operation_id = _restore_with_owed_hook(session_factory, monkeypatch, "completed")
    db = session_factory()
    try:
        assignment = (
            db.query(RepositoryScript)
            .filter(RepositoryScript.hook_type == "post-restore")
            .one()
        )
        operation = db.get(Operation, operation_id)
        operation.params = {
            **(operation.params or {}),
            restore_executor.POST_HOOKS_CHOSEN: {
                "result": "success",
                "at": datetime.utcnow().isoformat(),
                "hooks": [{"id": assignment.id, "name": assignment.agent_script_name}],
            },
        }
        assignment.enabled = False
        db.commit()
    finally:
        db.close()

    replacement = await _restart(session_factory, monkeypatch)
    try:
        await _end(replacement, operation_id)
        assert _script_jobs(session_factory) == []
    finally:
        await _cancel_tasks(replacement)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_an_in_flight_post_hook_is_waited_for_without_another_job(
    session_factory,  # noqa: F811
    monkeypatch,
):
    operation_id = _restore_with_owed_hook(session_factory, monkeypatch, "completed")
    db = session_factory()
    try:
        job = AgentJob(
            agent_machine_id=db.query(AgentMachine).one().id,
            job_type=SCRIPT_AGENT_JOB_TYPE,
            status="running",
            payload={
                "script": {"name": "start-service"},
                "env": {
                    "BORG_UI_JOB_ID": str(operation_id),
                    "BORG_UI_HOOK_TYPE": "post-restore",
                    "BORG_UI_RESTORE_STATUS": "success",
                },
            },
            created_at=datetime.utcnow(),
            updated_at=datetime.utcnow(),
        )
        db.add(job)
        db.flush()
        job_id = job.id
        db.add(
            ScriptExecution(
                repository_id=db.get(Operation, operation_id).repository_id,
                operation_id=operation_id,
                agent_script_name="start-service",
                hook_type="post-restore",
                status="running",
                triggered_by="restore",
                started_at=datetime.utcnow(),
                agent_job_id=job_id,
            )
        )
        db.commit()
    finally:
        db.close()

    replacement = await _restart(session_factory, monkeypatch)
    try:
        assert list(replacement.running_tasks) == [operation_id]
        await asyncio.sleep(0.1)
        assert len(_script_jobs(session_factory)) == 1
        assert _post_records(session_factory, operation_id) == [
            ("start-service", "running", job_id)
        ]
        _finish_job(session_factory, job_id)
        await _end(replacement, operation_id)
        assert _post_records(session_factory, operation_id) == [
            ("start-service", "completed", job_id)
        ]
    finally:
        await _cancel_tasks(replacement)


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("ended_marker", [False, True])
async def test_disabled_in_flight_post_hook_still_blocks_cleanup(
    session_factory,  # noqa: F811
    monkeypatch,
    ended_marker,
):
    operation_id = _restore_with_owed_hook(session_factory, monkeypatch, "failed")
    db = session_factory()
    try:
        db.query(RepositoryScript).filter(
            RepositoryScript.hook_type == "post-restore"
        ).one().enabled = False
        job = AgentJob(
            agent_machine_id=db.query(AgentMachine).one().id,
            job_type=SCRIPT_AGENT_JOB_TYPE,
            status="running",
            payload={
                "script": {"name": "start-service"},
                "env": {"BORG_UI_RESTORE_STATUS": "failure"},
            },
            created_at=datetime.utcnow(),
            updated_at=datetime.utcnow(),
        )
        db.add(job)
        db.flush()
        job_id = job.id
        db.add(
            ScriptExecution(
                repository_id=db.get(Operation, operation_id).repository_id,
                operation_id=operation_id,
                agent_script_name="start-service",
                hook_type="post-restore",
                status="running",
                triggered_by="restore",
                started_at=datetime.utcnow(),
                agent_job_id=job_id,
            )
        )
        if ended_marker:
            operation = db.get(Operation, operation_id)
            operation.params = {
                **(operation.params or {}),
                restore_executor.POST_HOOKS_ENDED: True,
            }
            db.add(
                RepositoryScript(
                    repository_id=operation.repository_id,
                    agent_script_name="another-service",
                    hook_type="post-restore",
                    execution_order=2,
                    enabled=True,
                    created_at=operation.completed_at - timedelta(seconds=1),
                )
            )
        db.commit()
    finally:
        db.close()

    replacement = await _restart(session_factory, monkeypatch)
    try:
        assert list(replacement.running_tasks) == [operation_id]
        await asyncio.sleep(0.1)
        assert len(_script_jobs(session_factory)) == 1
        assert operation_id in post_hooks_after_restart
        _finish_job(session_factory, job_id)
        await _end(replacement, operation_id)
        assert _post_records(session_factory, operation_id) == [
            ("start-service", "completed", job_id)
        ]
    finally:
        await _cancel_tasks(replacement)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_ended_chain_settles_legacy_post_hook_without_failing_restore(
    session_factory,  # noqa: F811
    monkeypatch,
):
    operation_id = _restore_with_owed_hook(session_factory, monkeypatch, "completed")
    db = session_factory()
    try:
        operation = db.get(Operation, operation_id)
        operation.params = {
            **(operation.params or {}),
            restore_executor.POST_HOOKS_ENDED: True,
        }
        job = AgentJob(
            agent_machine_id=db.query(AgentMachine).one().id,
            job_type=SCRIPT_AGENT_JOB_TYPE,
            status="running",
            payload={
                "script": {"name": "start-service"},
                "env": {"BORG_UI_RESTORE_STATUS": "success"},
            },
            created_at=datetime.utcnow(),
            updated_at=datetime.utcnow(),
        )
        db.add(job)
        db.flush()
        db.add(
            ScriptExecution(
                repository_id=operation.repository_id,
                operation_id=operation_id,
                agent_script_name="start-service",
                hook_type="post-restore",
                status="running",
                triggered_by="restore",
                started_at=datetime.utcnow(),
                agent_job_id=job.id,
            )
        )
        db.commit()
        job_id = job.id
    finally:
        db.close()

    replacement = await _restart(session_factory, monkeypatch)
    try:
        assert list(replacement.running_tasks) == [operation_id]
        _finish_job(session_factory, job_id)
        await _end(replacement, operation_id)
        db = session_factory()
        try:
            assert db.get(Operation, operation_id).status == "completed"
        finally:
            db.close()
        assert len(_script_jobs(session_factory)) == 1
    finally:
        await _cancel_tasks(replacement)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_historical_completed_legacy_hook_does_not_create_owed_work(
    session_factory,  # noqa: F811
    monkeypatch,
):
    operation_id = _restore_with_owed_hook(session_factory, monkeypatch, "completed")
    db = session_factory()
    try:
        operation = db.get(Operation, operation_id)
        operation.result = {"nfiles": 1}
        db.add(
            ScriptExecution(
                repository_id=operation.repository_id,
                operation_id=operation_id,
                agent_script_name="start-service",
                hook_type="post-restore",
                status="completed",
                triggered_by="restore",
                started_at=operation.completed_at,
                completed_at=operation.completed_at + timedelta(seconds=1),
            )
        )
        # A second hook can be eligible now even though it was disabled when
        # this historical restore ran. No selection snapshot exists for it.
        later_enabled = RepositoryScript(
            repository_id=operation.repository_id,
            agent_script_name="notify-service",
            hook_type="post-restore",
            execution_order=2,
            enabled=False,
            created_at=operation.started_at,
        )
        db.add(later_enabled)
        db.commit()
        later_enabled.enabled = True
        db.commit()
        assert not operation.params.get(restore_executor.POST_HOOKS_PENDING)
        assert not operation.params.get(restore_executor.POST_HOOKS_ENDED)
    finally:
        db.close()

    replacement = await _restart(session_factory, monkeypatch)
    try:
        assert not replacement.running_tasks
        assert len(_script_jobs(session_factory)) == 0
        db = session_factory()
        try:
            assert db.get(Operation, operation_id).status == "completed"
        finally:
            db.close()
    finally:
        await _cancel_tasks(replacement)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_disabled_same_name_assignment_keeps_recorded_pre_hook_deadline(
    session_factory,  # noqa: F811
    monkeypatch,
):
    operation_id = _restore_with_owed_hook(session_factory, monkeypatch, "failed")
    db = session_factory()
    try:
        first = (
            db.query(RepositoryScript)
            .filter(RepositoryScript.hook_type == "pre-restore")
            .one()
        )
        first.custom_timeout = 10
        first.enabled = False
        db.delete(
            db.query(ScriptExecution)
            .filter(ScriptExecution.hook_type == "pre-restore")
            .one()
        )
        db.add(
            RepositoryScript(
                repository_id=first.repository_id,
                agent_script_name="stop-service",
                hook_type="pre-restore",
                execution_order=2,
                enabled=True,
                custom_timeout=120,
            )
        )
        job = AgentJob(
            agent_machine_id=db.query(AgentMachine).one().id,
            job_type=SCRIPT_AGENT_JOB_TYPE,
            status="running",
            payload={"script": {"name": "stop-service"}, "env": {}},
            created_at=datetime.utcnow(),
            updated_at=datetime.utcnow(),
        )
        db.add(job)
        db.flush()
        job_id = job.id
        db.add(
            ScriptExecution(
                repository_id=first.repository_id,
                operation_id=operation_id,
                agent_script_name="stop-service",
                hook_type="pre-restore",
                status="running",
                triggered_by="restore",
                started_at=datetime.utcnow() - timedelta(seconds=30),
                agent_job_id=job_id,
                hook_policy={"timeout": 10, "continue_on_error": True},
            )
        )
        db.commit()
        task = asyncio.create_task(
            finish_recorded_agent_hook_jobs(
                db,
                db.query(Repository).one(),
                operation_id=operation_id,
                hook_type="pre-restore",
            )
        )
        await asyncio.sleep(0.1)
        db.expire_all()
        assert db.get(AgentJob, job_id).status == "cancel_requested"
        assert not task.done()
        _finish_job(session_factory, job_id)
        await asyncio.wait_for(task, timeout=2.0)
    finally:
        db.close()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_recovered_pre_hook_waits_for_agent_past_its_original_timeout(
    session_factory,  # noqa: F811
    monkeypatch,
):
    operation_id = _restore_with_owed_hook(session_factory, monkeypatch, "running")
    db = session_factory()
    try:
        assignment = (
            db.query(RepositoryScript)
            .filter(RepositoryScript.hook_type == "pre-restore")
            .one()
        )
        assignment.custom_timeout = 1
        job = AgentJob(
            agent_machine_id=db.query(AgentMachine).one().id,
            job_type=SCRIPT_AGENT_JOB_TYPE,
            status="running",
            payload={"script": {"name": "stop-service"}, "env": {}},
            created_at=datetime.utcnow() - timedelta(seconds=30),
            updated_at=datetime.utcnow(),
        )
        db.add(job)
        db.flush()
        pre_job_id = job.id
        record = (
            db.query(ScriptExecution)
            .filter(ScriptExecution.hook_type == "pre-restore")
            .one()
        )
        record.status = "running"
        record.started_at = datetime.utcnow() - timedelta(seconds=30)
        record.completed_at = None
        record.agent_job_id = pre_job_id
        record.hook_policy = {"timeout": 1, "continue_on_error": True}
        db.get(Operation, operation_id).started_at = datetime.utcnow() - timedelta(
            seconds=35
        )
        db.commit()
    finally:
        db.close()

    replacement = await _restart(session_factory, monkeypatch)
    try:
        await asyncio.sleep(0.2)
        assert not _post_records(session_factory, operation_id)
        db = session_factory()
        try:
            assert db.get(AgentJob, pre_job_id).status == "cancel_requested"
        finally:
            db.close()
        _finish_job(session_factory, pre_job_id)
        post_job = await _queued_script(session_factory, 2)
        _finish_job(session_factory, post_job.id)
        await _end(replacement, operation_id)
    finally:
        await _cancel_tasks(replacement)


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("keepalive_capable", [False, True])
async def test_reaper_does_not_finalize_a_restore_hook_without_stop_confirmation(
    session_factory,  # noqa: F811
    monkeypatch,
    keepalive_capable,
):
    operation_id = _restore_with_owed_hook(session_factory, monkeypatch, "completed")
    db = session_factory()
    try:
        old = datetime.utcnow() - timedelta(minutes=30)
        job = AgentJob(
            agent_machine_id=db.query(AgentMachine).one().id,
            job_type=SCRIPT_AGENT_JOB_TYPE,
            status="running",
            payload={
                "script": {"name": "stop-service"},
                "env": {},
                "restore_hook_keepalive": keepalive_capable,
            },
            created_at=old,
            updated_at=old,
            started_at=old,
        )
        db.add(job)
        db.flush()
        record = (
            db.query(ScriptExecution)
            .filter(ScriptExecution.hook_type == "pre-restore")
            .one()
        )
        record.status = "running"
        record.completed_at = None
        record.agent_job_id = job.id
        db.commit()
        assert reap_stale_agent_jobs(db) == 0
        db.expire_all()
        assert db.get(AgentJob, job.id).status == "running"
    finally:
        db.close()


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reap_message",
    [
        "Reaped by server: agent session lost",
        "Reaped by server: restore hook keepalive expired for over 15 minutes.",
    ],
)
async def test_old_reaped_hook_is_reopened_until_agent_confirms_stop(
    session_factory,  # noqa: F811
    monkeypatch,
    reap_message,
):
    operation_id = _restore_with_owed_hook(session_factory, monkeypatch, "completed")
    db = session_factory()
    try:
        old = datetime.utcnow() - timedelta(minutes=30)
        job = AgentJob(
            agent_machine_id=db.query(AgentMachine).one().id,
            job_type=SCRIPT_AGENT_JOB_TYPE,
            status="failed",
            error_message=reap_message,
            payload={"script": {"name": "stop-service"}, "env": {}},
            created_at=old,
            updated_at=old,
            started_at=old,
        )
        db.add(job)
        db.flush()
        job_id = job.id
        record = (
            db.query(ScriptExecution)
            .filter(ScriptExecution.hook_type == "pre-restore")
            .one()
        )
        record.status = "running"
        record.completed_at = None
        record.agent_job_id = job_id
        record.hook_policy = {"timeout": 1, "continue_on_error": True}
        db.commit()
    finally:
        db.close()

    replacement = await _restart(session_factory, monkeypatch)
    try:
        await _until(
            lambda: _script_jobs(session_factory)[0].status == "cancel_requested",
            timeout=2.0,
        )
        assert not _post_records(session_factory, operation_id)
        _finish_job(session_factory, job_id)
        post_job = await _queued_script(session_factory, 2)
        _finish_job(session_factory, post_job.id)
        await _end(replacement, operation_id)
    finally:
        await _cancel_tasks(replacement)


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("status_at_restart", ["cancelled", "running"])
async def test_reaped_extract_cannot_release_post_restore_cleanup(
    session_factory,  # noqa: F811
    monkeypatch,
    status_at_restart,
):
    operation_id = _restore_with_owed_hook(
        session_factory, monkeypatch, status_at_restart
    )
    db = session_factory()
    try:
        operation = db.get(Operation, operation_id)
        repository = db.get(Repository, operation.repository_id)
        extract = queue_agent_repository_operation_job(
            db,
            repository,
            job_kind="repository.restore",
            operation={
                "archive": "the-archive",
                "paths": [],
                "target": {"type": "temp"},
            },
            maintenance_job_kind="restore",
            maintenance_job_id=operation_id,
        )
        extract.status = "failed"
        extract.error_message = "Reaped by server: agent session lost"
        extract.started_at = datetime.utcnow() - timedelta(minutes=30)
        db.commit()
        extract_id = extract.id
    finally:
        db.close()

    replacement = await _restart(session_factory, monkeypatch)
    try:
        await asyncio.sleep(0.2)
        assert _script_jobs(session_factory) == []
        db = session_factory()
        try:
            assert db.get(AgentJob, extract_id).status == "cancel_requested"
            db.get(AgentJob, extract_id).updated_at = datetime.utcnow() - timedelta(
                minutes=30
            )
            db.commit()
            assert reap_stale_agent_jobs(db) == 0
        finally:
            db.close()
        _finish_job(session_factory, extract_id)
        post = await _queued_script(session_factory, 1)
        _finish_job(session_factory, post.id)
        await _end(replacement, operation_id)
        db = session_factory()
        try:
            assert db.get(Operation, operation_id).status == (
                "cancelled" if status_at_restart == "cancelled" else "completed"
            )
        finally:
            db.close()
    finally:
        await _cancel_tasks(replacement)


@pytest.mark.unit
def test_original_agent_report_replaces_old_server_reap_before_recovery(
    session_factory,  # noqa: F811
    monkeypatch,
):
    operation_id = _restore_with_owed_hook(session_factory, monkeypatch, "running")
    db = session_factory()
    try:
        operation = db.get(Operation, operation_id)
        repository = db.get(Repository, operation.repository_id)
        extract = queue_agent_repository_operation_job(
            db,
            repository,
            job_kind="repository.restore",
            operation={
                "archive": "the-archive",
                "paths": [],
                "target": {"type": "temp"},
            },
            maintenance_job_kind="restore",
            maintenance_job_id=operation_id,
        )
        extract.status = "failed"
        extract.error_message = "Reaped by server: agent session lost"
        db.commit()
        extract_id = extract.id
        agent_id = extract.agent_machine_id
    finally:
        db.close()

    from app.database import database

    monkeypatch.setattr(database, "SessionLocal", session_factory)
    assert _record_job_completion(
        extract_id,
        AgentJobCompleteRequest(result={"return_code": 0}),
        agent_id,
    ) == (True, "completed")
    db = session_factory()
    try:
        assert db.get(AgentJob, extract_id).status == "completed"
    finally:
        db.close()


@pytest.mark.unit
def test_agent_report_wins_when_old_reaper_commits_after_report_read(
    session_factory,  # noqa: F811
    monkeypatch,
):
    from app.api.agents import _complete_agent_job

    operation_id = _restore_with_owed_hook(session_factory, monkeypatch, "running")
    db = session_factory()
    other = session_factory()
    try:
        operation = db.get(Operation, operation_id)
        repository = db.get(Repository, operation.repository_id)
        job = queue_agent_repository_operation_job(
            db,
            repository,
            job_kind="repository.restore",
            operation={
                "archive": "the-archive",
                "paths": [],
                "target": {"type": "temp"},
            },
            maintenance_job_kind="restore",
            maintenance_job_id=operation_id,
        )
        job.status = "running"
        db.commit()
        job_id = job.id
        assert job.status == "running"

        other.query(AgentJob).filter(AgentJob.id == job_id).update(
            {
                AgentJob.status: "failed",
                AgentJob.error_message: "Reaped by server: agent session lost",
            },
            synchronize_session=False,
        )
        other.commit()

        assert _complete_agent_job(job, db, result={"return_code": 0})
        db.commit()
        db.expire_all()
        assert db.get(AgentJob, job_id).status == "completed"
    finally:
        other.close()
        db.close()


@pytest.mark.unit
def test_agent_failure_text_that_looks_like_reap_is_still_final(
    session_factory,  # noqa: F811
    monkeypatch,
):
    operation_id = _restore_with_owed_hook(session_factory, monkeypatch, "running")
    db = session_factory()
    try:
        operation = db.get(Operation, operation_id)
        repository = db.get(Repository, operation.repository_id)
        job = queue_agent_repository_operation_job(
            db,
            repository,
            job_kind="repository.restore",
            operation={
                "archive": "the-archive",
                "paths": [],
                "target": {"type": "temp"},
            },
            maintenance_job_kind="restore",
            maintenance_job_id=operation_id,
        )
        job.status = "failed"
        job.error_message = "Reaped by server: agent session lost"
        job.result = {"return_code": 2}
        db.commit()
        job_id = job.id
        agent_id = job.agent_machine_id
    finally:
        db.close()

    from app.database import database

    monkeypatch.setattr(database, "SessionLocal", session_factory)
    assert _record_job_completion(
        job_id,
        AgentJobCompleteRequest(result={"return_code": 0}),
        agent_id,
    ) == (False, "failed")
    db = session_factory()
    try:
        assert db.get(AgentJob, job_id).result == {"return_code": 2}
    finally:
        db.close()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_restore_recovery_does_not_reopen_agent_reported_failure(
    session_factory,  # noqa: F811
    monkeypatch,
):
    operation_id = _restore_with_owed_hook(session_factory, monkeypatch, "running")
    db = session_factory()
    try:
        operation = db.get(Operation, operation_id)
        repository = db.get(Repository, operation.repository_id)
        job = queue_agent_repository_operation_job(
            db,
            repository,
            job_kind="repository.restore",
            operation={
                "archive": "the-archive",
                "paths": [],
                "target": {"type": "temp"},
            },
            maintenance_job_kind="restore",
            maintenance_job_id=operation_id,
        )
        job.status = "failed"
        job.result = {"return_code": 2}
        job.error_message = "Reaped by server: agent session lost"
        db.commit()
        job_id = job.id
    finally:
        db.close()

    replacement = await _restart(session_factory, monkeypatch)
    try:
        post = await _queued_script(session_factory, 1)
        db = session_factory()
        try:
            assert db.get(AgentJob, job_id).status == "failed"
            assert post.payload["env"]["BORG_UI_RESTORE_STATUS"] == "failure"
        finally:
            db.close()
        _finish_job(session_factory, post.id)
        await _end(replacement, operation_id)
    finally:
        await _cancel_tasks(replacement)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_reaped_extract_report_just_before_wait_updates_restore_verdict(
    session_factory,  # noqa: F811
    monkeypatch,
):
    operation_id = _restore_with_owed_hook(session_factory, monkeypatch, "running")
    db = session_factory()
    try:
        operation = db.get(Operation, operation_id)
        repository = db.get(Repository, operation.repository_id)
        extract = queue_agent_repository_operation_job(
            db,
            repository,
            job_kind="repository.restore",
            operation={
                "archive": "the-archive",
                "paths": [],
                "target": {"type": "temp"},
            },
            maintenance_job_kind="restore",
            maintenance_job_id=operation_id,
        )
        extract.status = "completed"
        extract.result = {"return_code": 0}
        db.commit()
        await restore_executor._wait_for_terminal_extract(
            SimpleNamespace(db=db, operation_id=operation_id),
            repository,
            reaped_before_wait=True,
        )
        db.expire_all()
        assert db.get(Operation, operation_id).status == "completed"
    finally:
        db.close()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_recovered_extract_verdict_write_retries_once(
    session_factory,  # noqa: F811
    monkeypatch,
):
    operation_id = _restore_with_owed_hook(session_factory, monkeypatch, "failed")
    db = session_factory()
    try:
        operation = db.get(Operation, operation_id)
        repository = db.get(Repository, operation.repository_id)
        extract = queue_agent_repository_operation_job(
            db,
            repository,
            job_kind="repository.restore",
            operation={
                "archive": "the-archive",
                "paths": [],
                "target": {"type": "temp"},
            },
            maintenance_job_kind="restore",
            maintenance_job_id=operation_id,
        )
        extract.status = "completed"
        extract.result = {"return_code": 0}
        extract.payload = {
            **extract.payload,
            "restore_extract_waiting_for_stop": True,
        }
        db.commit()
        real_commit = db.commit
        calls = 0

        def once_unavailable():
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("temporary verdict write failure")
            return real_commit()

        monkeypatch.setattr(db, "commit", once_unavailable)
        await restore_executor._wait_for_terminal_extract(
            SimpleNamespace(db=db, operation_id=operation_id), repository
        )
        assert calls == 2
        db.expire_all()
        assert db.get(Operation, operation_id).status == "completed"
    finally:
        db.close()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_second_restart_uses_persisted_reopened_extract_verdict(
    session_factory,  # noqa: F811
    monkeypatch,
):
    operation_id = _restore_with_owed_hook(session_factory, monkeypatch, "failed")
    db = session_factory()
    try:
        operation = db.get(Operation, operation_id)
        operation.error_message = "Reaped by server: agent session lost"
        repository = db.get(Repository, operation.repository_id)
        extract = queue_agent_repository_operation_job(
            db,
            repository,
            job_kind="repository.restore",
            operation={
                "archive": "the-archive",
                "paths": [],
                "target": {"type": "temp"},
            },
            maintenance_job_kind="restore",
            maintenance_job_id=operation_id,
        )
        extract.status = "completed"
        extract.result = {"return_code": 0}
        extract.payload = {
            **extract.payload,
            "restore_extract_waiting_for_stop": True,
        }
        db.commit()
    finally:
        db.close()

    replacement = await _restart(session_factory, monkeypatch)
    try:
        post = await _queued_script(session_factory, 1)
        assert post.payload["env"]["BORG_UI_RESTORE_STATUS"] == "success"
        _finish_job(session_factory, post.id)
        await _end(replacement, operation_id)
        db = session_factory()
        try:
            operation = db.get(Operation, operation_id)
            assert operation.status == "completed"
            assert "Reaped by server:" not in (operation.error_message or "")
        finally:
            db.close()
    finally:
        await _cancel_tasks(replacement)


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operation_status", "expected_hook_result", "final_status"),
    [
        ("failed", "success", "completed"),
        ("cancelled", "failure", "cancelled"),
    ],
)
async def test_extract_report_before_recovery_replaces_reap_verdict(
    session_factory,  # noqa: F811
    monkeypatch,
    operation_status,
    expected_hook_result,
    final_status,
):
    operation_id = _restore_with_owed_hook(
        session_factory, monkeypatch, operation_status
    )
    db = session_factory()
    try:
        operation = db.get(Operation, operation_id)
        operation.error_message = (
            "Reaped by server: agent session lost"
            if operation_status == "failed"
            else CANCELLED_BY_USER
        )
        repository = db.get(Repository, operation.repository_id)
        extract = queue_agent_repository_operation_job(
            db,
            repository,
            job_kind="repository.restore",
            operation={
                "archive": "the-archive",
                "paths": [],
                "target": {"type": "temp"},
            },
            maintenance_job_kind="restore",
            maintenance_job_id=operation_id,
        )
        extract.status = "failed"
        extract.error_message = "Reaped by server: agent session lost"
        db.commit()
        extract_id = extract.id
        agent_id = extract.agent_machine_id
    finally:
        db.close()

    from app.database import database

    monkeypatch.setattr(database, "SessionLocal", session_factory)
    assert _record_job_completion(
        extract_id,
        AgentJobCompleteRequest(result={"return_code": 0}),
        agent_id,
    ) == (True, "completed")
    db = session_factory()
    try:
        assert db.get(Operation, operation_id).status == operation_status
        assert db.get(AgentJob, extract_id).payload["restore_extract_waiting_for_stop"]
    finally:
        db.close()

    replacement = await _restart(session_factory, monkeypatch)
    try:
        post = await _queued_script(session_factory, 1)
        assert post.payload["env"]["BORG_UI_RESTORE_STATUS"] == expected_hook_result
        _finish_job(session_factory, post.id)
        await _end(replacement, operation_id)
        db = session_factory()
        try:
            operation = db.get(Operation, operation_id)
            assert operation.status == final_status
            if operation_status == "failed":
                assert "Reaped by server:" not in (operation.error_message or "")
            else:
                assert operation.error_message == CANCELLED_BY_USER
            assert not db.get(AgentJob, extract_id).payload.get(
                "restore_extract_waiting_for_stop"
            )
        finally:
            db.close()
    finally:
        await _cancel_tasks(replacement)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_extract_report_between_waiter_polls_replaces_reap_verdict(
    session_factory,  # noqa: F811
    monkeypatch,
):
    operation_id = _restore_with_owed_hook(session_factory, monkeypatch, "failed")
    db = session_factory()
    try:
        operation = db.get(Operation, operation_id)
        operation.error_message = "Reaped by server: agent session lost"
        repository = db.get(Repository, operation.repository_id)
        extract = queue_agent_repository_operation_job(
            db,
            repository,
            job_kind="repository.restore",
            operation={
                "archive": "the-archive",
                "paths": [],
                "target": {"type": "temp"},
            },
            maintenance_job_kind="restore",
            maintenance_job_id=operation_id,
        )
        extract.status = "running"
        db.commit()
        extract_id = extract.id
        real_get = db.get
        reads = 0

        def report_between_polls(model, key, *args, **kwargs):
            nonlocal reads
            if model is AgentJob and key == extract_id:
                reads += 1
                if reads == 2:
                    other = session_factory()
                    try:
                        current = other.get(AgentJob, extract_id)
                        current.status = "completed"
                        current.result = {"return_code": 0}
                        current.payload = {
                            **current.payload,
                            "restore_extract_waiting_for_stop": True,
                        }
                        other.commit()
                    finally:
                        other.close()
            return real_get(model, key, *args, **kwargs)

        monkeypatch.setattr(db, "get", report_between_polls)
        await restore_executor._wait_for_terminal_extract(
            SimpleNamespace(db=db, operation_id=operation_id), repository
        )
        db.expire_all()
        assert reads >= 2
        assert db.get(Operation, operation_id).status == "completed"
        assert not db.get(AgentJob, extract_id).payload.get(
            "restore_extract_waiting_for_stop"
        )
    finally:
        db.close()


@pytest.mark.unit
@pytest.mark.parametrize("report", ["completed", "failed", "canceled"])
def test_original_restore_hook_report_replaces_old_server_reap(
    session_factory,  # noqa: F811
    monkeypatch,
    report,
):
    from app.api.agents import (
        AgentJobCanceledRequest,
        AgentJobFailRequest,
        _record_job_failure,
        mark_job_canceled,
    )
    from app.database import database

    operation_id = _restore_with_owed_hook(session_factory, monkeypatch, "completed")
    db = session_factory()
    try:
        agent = db.query(AgentMachine).one()
        job = AgentJob(
            agent_machine_id=agent.id,
            job_type=SCRIPT_AGENT_JOB_TYPE,
            status="failed",
            payload={
                "job_kind": "script.run",
                "env": {"BORG_UI_HOOK_TYPE": "pre-restore"},
                "script": {"name": "stop-service"},
            },
            error_message="Reaped by server: agent session lost",
            created_at=datetime.utcnow(),
            updated_at=datetime.utcnow(),
        )
        db.add(job)
        db.flush()
        record = (
            db.query(ScriptExecution)
            .filter(
                ScriptExecution.operation_id == operation_id,
                ScriptExecution.hook_type == "pre-restore",
            )
            .one()
        )
        record.status = "running"
        record.agent_job_id = job.id
        db.commit()
        job_id = job.id
        agent_id = agent.id
    finally:
        db.close()

    monkeypatch.setattr(database, "SessionLocal", session_factory)
    if report == "completed":
        assert _record_job_completion(
            job_id, AgentJobCompleteRequest(result={"return_code": 0}), agent_id
        ) == (True, "completed")
    elif report == "failed":
        assert _record_job_failure(
            job_id, AgentJobFailRequest(error_message="script failed"), agent_id
        ) == (True, "failed")
    else:
        db = session_factory()
        try:
            agent = db.get(AgentMachine, agent_id)
            response = mark_job_canceled(job_id, AgentJobCanceledRequest(), agent, db)
            assert response.status == "canceled"
        finally:
            db.close()

    db = session_factory()
    try:
        job = db.get(AgentJob, job_id)
        assert job.status == report
        assert job.error_message != "Reaped by server: agent session lost"
    finally:
        db.close()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_expired_queued_restore_hook_is_never_dispatched(
    session_factory,  # noqa: F811
    monkeypatch,
):
    operation_id = _restore_with_owed_hook(session_factory, monkeypatch, "completed")
    sent = []

    async def dispatch(db, agent_job, **kwargs):
        sent.append(agent_job.id)
        return True

    monkeypatch.setattr(
        agent_repository_hooks, "dispatch_agent_job_best_effort", dispatch
    )
    db = session_factory()
    try:
        old = datetime.utcnow() - timedelta(seconds=30)
        assignment = (
            db.query(RepositoryScript)
            .filter(RepositoryScript.hook_type == "post-restore")
            .one()
        )
        job = AgentJob(
            agent_machine_id=db.query(AgentMachine).one().id,
            job_type=SCRIPT_AGENT_JOB_TYPE,
            status="queued",
            payload={"script": {"name": assignment.agent_script_name}, "env": {}},
            created_at=old,
            updated_at=old,
        )
        db.add(job)
        db.flush()
        job_id = job.id
        db.add(
            ScriptExecution(
                repository_id=assignment.repository_id,
                operation_id=operation_id,
                repository_script_id=assignment.id,
                hook_policy={"timeout": 1, "continue_on_error": True},
                agent_script_name=assignment.agent_script_name,
                hook_type="post-restore",
                status="running",
                triggered_by="restore",
                started_at=old,
                agent_job_id=job_id,
            )
        )
        db.get(Operation, operation_id).started_at = old - timedelta(seconds=1)
        db.commit()
    finally:
        db.close()

    replacement = await _restart(session_factory, monkeypatch)
    try:
        await _end(replacement, operation_id)
        assert sent == []
        db = session_factory()
        try:
            assert db.get(AgentJob, job_id).status == "canceled"
        finally:
            db.close()
        assert len(_post_records(session_factory, operation_id)) == 1
    finally:
        await _cancel_tasks(replacement)


@pytest.mark.unit
@pytest.mark.parametrize("status", ["running", "cancel_requested"])
@pytest.mark.parametrize(
    ("at_hello", "running_job_ids_complete"),
    [(True, False), (True, True), (False, True)],
)
def test_agent_inventory_cannot_requeue_an_unconfirmed_restore_hook(
    session_factory,  # noqa: F811
    monkeypatch,
    status,
    at_hello,
    running_job_ids_complete,
):
    operation_id = _restore_with_owed_hook(session_factory, monkeypatch, "completed")
    db = session_factory()
    try:
        agent = db.query(AgentMachine).one()
        old = datetime.utcnow() - timedelta(hours=1)
        job = AgentJob(
            agent_machine_id=agent.id,
            job_type=SCRIPT_AGENT_JOB_TYPE,
            status=status,
            payload={"script": {"name": "stop-service"}, "env": {}},
            created_at=old,
            updated_at=old,
            started_at=old,
        )
        db.add(job)
        db.flush()
        record = (
            db.query(ScriptExecution)
            .filter(ScriptExecution.hook_type == "pre-restore")
            .one()
        )
        record.status = "running"
        record.completed_at = None
        record.agent_job_id = job.id
        db.commit()
        job_id = job.id
        _requeue_stale_agent_jobs(
            db,
            agent,
            now=datetime.now(timezone.utc),
            running_job_ids=[],
            at_hello=at_hello,
            running_job_ids_complete=running_job_ids_complete,
        )
        db.expire_all()
        assert db.get(AgentJob, job_id).status == status
    finally:
        db.close()


@pytest.mark.unit
@pytest.mark.parametrize("job_status", ["running", "cancel_requested"])
def test_replacement_inventory_cannot_settle_an_unconfirmed_restore_extract(
    session_factory,  # noqa: F811
    monkeypatch,
    job_status,
):
    operation_id = _restore_with_owed_hook(session_factory, monkeypatch, "running")
    db = session_factory()
    try:
        operation = db.get(Operation, operation_id)
        repository = db.get(Repository, operation.repository_id)
        agent = db.get(AgentMachine, repository.agent_machine_id)
        extract = queue_agent_repository_operation_job(
            db,
            repository,
            job_kind="repository.restore",
            operation={
                "archive": "the-archive",
                "paths": [],
                "target": {"type": "temp"},
            },
            maintenance_job_kind="restore",
            maintenance_job_id=operation_id,
        )
        extract.status = job_status
        extract.started_at = datetime.utcnow() - timedelta(hours=1)
        extract.updated_at = extract.started_at
        db.commit()
        extract_id = extract.id

        _requeue_stale_agent_jobs(
            db,
            agent,
            now=datetime.now(timezone.utc),
            running_job_ids=[],
            at_hello=False,
            running_job_ids_complete=True,
        )
        db.expire_all()
        assert db.get(AgentJob, extract_id).status == job_status
    finally:
        db.close()


@pytest.mark.unit
def test_terminal_restore_with_only_a_running_pre_hook_is_recovered(
    session_factory,  # noqa: F811
    monkeypatch,
):
    operation_id = _restore_with_owed_hook(session_factory, monkeypatch, "failed")
    db = session_factory()
    try:
        db.query(RepositoryScript).filter(
            RepositoryScript.hook_type == "post-restore"
        ).delete()
        operation = db.get(Operation, operation_id)
        job = AgentJob(
            agent_machine_id=db.get(
                Repository, operation.repository_id
            ).agent_machine_id,
            job_type=SCRIPT_AGENT_JOB_TYPE,
            status="running",
            payload={"script": {"name": "stop-service"}, "env": {}},
            created_at=datetime.utcnow(),
            updated_at=datetime.utcnow(),
        )
        db.add(job)
        db.flush()
        record = (
            db.query(ScriptExecution)
            .filter(
                ScriptExecution.operation_id == operation_id,
                ScriptExecution.hook_type == "pre-restore",
            )
            .one()
        )
        record.status = "running"
        record.completed_at = None
        record.agent_job_id = job.id
        db.commit()

        assert [op.id for op in restore_executor.unfinished_agent_restores(db)] == [
            operation_id
        ]
    finally:
        db.close()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_cancel_request_is_retried_until_agent_reports(
    session_factory,  # noqa: F811
    monkeypatch,
):
    operation_id = _restore_with_owed_hook(session_factory, monkeypatch, "completed")
    db = session_factory()
    try:
        old = datetime.utcnow() - timedelta(seconds=30)
        job = AgentJob(
            agent_machine_id=db.query(AgentMachine).one().id,
            job_type=SCRIPT_AGENT_JOB_TYPE,
            status="cancel_requested",
            payload={"script": {"name": "stop-service"}, "env": {}},
            created_at=old,
            updated_at=old,
            started_at=old,
        )
        db.add(job)
        db.flush()
        job_id = job.id
        record = (
            db.query(ScriptExecution)
            .filter(ScriptExecution.hook_type == "pre-restore")
            .one()
        )
        record.status = "running"
        record.agent_job_id = job_id
        record.completed_at = None
        db.commit()
        attempts = []

        async def send_cancel(job):
            attempts.append(job.id)
            return len(attempts) > 1

        monkeypatch.setattr(
            agent_repository_hooks, "dispatch_agent_cancel_if_connected", send_cancel
        )
        task = asyncio.create_task(
            agent_repository_hooks.wait_for_recovered_agent_script_job(
                db,
                job_id,
                timeout_seconds=1,
                started_at=old,
                poll_interval_seconds=0.01,
                cancel_retry_seconds=0.02,
            )
        )
        await _until(lambda: len(attempts) >= 2, timeout=1.0)
        assert not task.done()
        _finish_job(session_factory, job_id)
        assert (await asyncio.wait_for(task, timeout=1.0))["status"] == "completed"
    finally:
        db.close()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_failed_restore_with_pending_marker_runs_post_only_cleanup(
    session_factory,  # noqa: F811
    monkeypatch,
):
    operation_id = _restore_with_owed_hook(session_factory, monkeypatch, "failed")
    db = session_factory()
    try:
        db.delete(
            db.query(ScriptExecution)
            .filter(ScriptExecution.hook_type == "pre-restore")
            .one()
        )
        operation = db.get(Operation, operation_id)
        operation.params = {
            **(operation.params or {}),
            restore_executor.POST_HOOKS_PENDING: True,
        }
        db.commit()
    finally:
        db.close()

    replacement = await _restart(session_factory, monkeypatch)
    try:
        post_job = await _queued_script(session_factory, 1)
        _finish_job(session_factory, post_job.id)
        await _end(replacement, operation_id)
        assert _post_records(session_factory, operation_id) == [
            ("start-service", "completed", post_job.id)
        ]
    finally:
        await _cancel_tasks(replacement)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_chosen_hook_order_survives_assignment_reordering(
    session_factory,  # noqa: F811
    monkeypatch,
):
    operation_id = _restore_with_owed_hook(
        session_factory, monkeypatch, "completed", "first", "second"
    )
    db = session_factory()
    try:
        first, second = (
            db.query(RepositoryScript)
            .filter(RepositoryScript.hook_type == "post-restore")
            .order_by(RepositoryScript.execution_order)
            .all()
        )
        operation = db.get(Operation, operation_id)
        operation.params = {
            **(operation.params or {}),
            restore_executor.POST_HOOKS_CHOSEN: {
                "result": "success",
                "at": datetime.utcnow().isoformat(),
                "hooks": [
                    {
                        "id": second.id,
                        "name": "second",
                        "timeout": 300,
                        "continue_on_error": True,
                    },
                    {
                        "id": first.id,
                        "name": "first",
                        "timeout": 300,
                        "continue_on_error": True,
                    },
                ],
            },
        }
        db.commit()
    finally:
        db.close()

    replacement = await _restart(session_factory, monkeypatch)
    try:
        first_job = await _queued_script(session_factory, 1)
        assert first_job.payload["script"]["name"] == "second"
        _finish_job(session_factory, first_job.id)
        second_job = await _queued_script(session_factory, 2)
        assert second_job.payload["script"]["name"] == "first"
        _finish_job(session_factory, second_job.id)
        await _end(replacement, operation_id)
    finally:
        await _cancel_tasks(replacement)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_recorded_failure_keeps_its_original_strict_policy(
    session_factory,  # noqa: F811
    monkeypatch,
):
    operation_id = _restore_with_owed_hook(session_factory, monkeypatch, "completed")
    db = session_factory()
    try:
        assignment = (
            db.query(RepositoryScript)
            .filter(RepositoryScript.hook_type == "post-restore")
            .one()
        )
        assignment.continue_on_error = True
        now = datetime.utcnow()
        db.add(
            ScriptExecution(
                repository_id=assignment.repository_id,
                operation_id=operation_id,
                repository_script_id=assignment.id,
                hook_policy={"continue_on_error": False, "timeout": 300},
                agent_script_name=assignment.agent_script_name,
                hook_type="post-restore",
                status="failed",
                exit_code=2,
                triggered_by="restore",
                started_at=now,
                completed_at=now,
            )
        )
        operation = db.get(Operation, operation_id)
        operation.params = {
            **(operation.params or {}),
            restore_executor.POST_HOOKS_CHOSEN: {
                "result": "success",
                "at": now.isoformat(),
                "hooks": [
                    {
                        "id": assignment.id,
                        "name": assignment.agent_script_name,
                        "continue_on_error": True,
                        "timeout": 300,
                    }
                ],
            },
        }
        db.commit()
    finally:
        db.close()

    replacement = await _restart(session_factory, monkeypatch)
    try:
        await _end(replacement, operation_id)
        db = session_factory()
        try:
            assert db.get(Operation, operation_id).status == "failed"
        finally:
            db.close()
    finally:
        await _cancel_tasks(replacement)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_orphaned_job_link_is_restored_before_post_result_selection(
    session_factory,  # noqa: F811
    monkeypatch,
):
    operation_id = _restore_with_owed_hook(session_factory, monkeypatch, "completed")
    db = session_factory()
    try:
        assignment = (
            db.query(RepositoryScript)
            .filter(RepositoryScript.hook_type == "post-restore")
            .one()
        )
        assignment.custom_run_on = "warning"
        now = datetime.utcnow()
        record = ScriptExecution(
            repository_id=assignment.repository_id,
            operation_id=operation_id,
            agent_script_name=assignment.agent_script_name,
            hook_type="post-restore",
            status="running",
            triggered_by="restore",
            started_at=now,
        )
        db.add(record)
        db.add(
            AgentJob(
                agent_machine_id=db.query(AgentMachine).one().id,
                job_type=SCRIPT_AGENT_JOB_TYPE,
                status="completed",
                payload={
                    "script": {"name": assignment.agent_script_name},
                    "env": {
                        "BORG_UI_JOB_ID": str(operation_id),
                        "BORG_UI_HOOK_TYPE": "post-restore",
                        "BORG_UI_RESTORE_STATUS": "warning",
                    },
                },
                result={"return_code": 0},
                created_at=now + timedelta(seconds=1),
                updated_at=now + timedelta(seconds=1),
            )
        )
        db.commit()
    finally:
        db.close()

    replacement = await _restart(session_factory, monkeypatch)
    try:
        await _end(replacement, operation_id)
        db = session_factory()
        try:
            operation = db.get(Operation, operation_id)
            assert (
                operation.params[restore_executor.POST_HOOKS_CHOSEN]["result"]
                == "warning"
            )
            record = (
                db.query(ScriptExecution)
                .filter(ScriptExecution.hook_type == "post-restore")
                .one()
            )
            assert record.agent_job_id is not None
            assert record.status == "completed"
        finally:
            db.close()
    finally:
        await _cancel_tasks(replacement)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_historical_failed_restore_without_hook_evidence_is_not_replayed(
    session_factory,  # noqa: F811
    monkeypatch,
):
    operation_id = _restore_with_owed_hook(session_factory, monkeypatch, "failed")
    db = session_factory()
    try:
        db.delete(
            db.query(ScriptExecution)
            .filter(ScriptExecution.hook_type == "pre-restore")
            .one()
        )
        db.query(RepositoryScript).filter(
            RepositoryScript.hook_type == "post-restore"
        ).one().enabled = False
        db.commit()
        db.query(RepositoryScript).filter(
            RepositoryScript.hook_type == "post-restore"
        ).one().enabled = True
        db.commit()
    finally:
        db.close()

    replacement = await _restart(session_factory, monkeypatch)
    try:
        assert not replacement.running_tasks
        assert not _script_jobs(session_factory)
    finally:
        await _cancel_tasks(replacement)


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("disabled", [False, True])
async def test_an_in_flight_pre_hook_ends_before_cleanup_starts(
    session_factory,  # noqa: F811
    monkeypatch,
    disabled,
):
    operation_id = _restore_with_owed_hook(session_factory, monkeypatch, "running")
    db = session_factory()
    try:
        job = AgentJob(
            agent_machine_id=db.query(AgentMachine).one().id,
            job_type=SCRIPT_AGENT_JOB_TYPE,
            status="running",
            payload={
                "script": {"name": "stop-service"},
                "env": {
                    "BORG_UI_JOB_ID": str(operation_id),
                    "BORG_UI_HOOK_TYPE": "pre-restore",
                },
            },
            created_at=datetime.utcnow(),
            updated_at=datetime.utcnow(),
        )
        db.add(job)
        db.flush()
        pre_job_id = job.id
        pre_record = (
            db.query(ScriptExecution)
            .filter(ScriptExecution.hook_type == "pre-restore")
            .one()
        )
        pre_record.status = "running"
        pre_record.completed_at = None
        pre_record.agent_job_id = pre_job_id
        if disabled:
            db.query(RepositoryScript).filter(
                RepositoryScript.hook_type == "pre-restore"
            ).one().enabled = False
        db.commit()
    finally:
        db.close()

    replacement = await _restart(session_factory, monkeypatch)
    try:
        assert list(replacement.running_tasks) == [operation_id]
        await asyncio.sleep(0.1)
        assert len(_script_jobs(session_factory)) == 1
        _finish_job(session_factory, pre_job_id)
        post_job = await _queued_script(session_factory, 2)
        assert post_job.payload["script"]["name"] == "start-service"
        _finish_job(session_factory, post_job.id)
        await _end(replacement, operation_id)
        assert _post_records(session_factory, operation_id) == [
            ("start-service", "completed", post_job.id)
        ]
    finally:
        await _cancel_tasks(replacement)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_final_failed_hook_is_applied_after_restart(
    session_factory,  # noqa: F811
    monkeypatch,
):
    operation_id = _restore_with_owed_hook(session_factory, monkeypatch, "completed")
    db = session_factory()
    try:
        db.query(RepositoryScript).filter(
            RepositoryScript.hook_type == "post-restore"
        ).one().continue_on_error = False
        agent = db.query(AgentMachine).one()
        job = AgentJob(
            agent_machine_id=agent.id,
            job_type=SCRIPT_AGENT_JOB_TYPE,
            status="completed",
            payload={
                "script": {"name": "start-service"},
                "env": {"BORG_UI_RESTORE_STATUS": "success"},
            },
            result={"return_code": 2},
            created_at=datetime.utcnow(),
            updated_at=datetime.utcnow(),
        )
        db.add(job)
        db.flush()
        job_id = job.id
        db.add(
            ScriptExecution(
                repository_id=db.get(Operation, operation_id).repository_id,
                operation_id=operation_id,
                agent_script_name="start-service",
                hook_type="post-restore",
                status="failed",
                exit_code=2,
                triggered_by="restore",
                started_at=datetime.utcnow(),
                completed_at=datetime.utcnow(),
                agent_job_id=job_id,
            )
        )
        db.commit()
    finally:
        db.close()

    replacement = await _restart(session_factory, monkeypatch)
    try:
        assert list(replacement.running_tasks) == [operation_id]
        await _end(replacement, operation_id)
        db = session_factory()
        try:
            operation = db.get(Operation, operation_id)
            assert operation.status == "failed"
            assert RESTORE_POST_HOOKS_AFTER_RESTART in (operation.error_message or "")
        finally:
            db.close()
        assert len(_script_jobs(session_factory)) == 1
    finally:
        await _cancel_tasks(replacement)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_cancelled_restore_waits_for_its_live_extract_before_cleanup(
    session_factory,  # noqa: F811
    monkeypatch,
):
    agent_id, operation_id = _seed(session_factory(), "restore", monkeypatch)
    first = _process(monkeypatch)
    extract_job_id = await _start(session_factory, first)
    _assign_hooks_after_prehook(session_factory, operation_id, "start-service")
    await _killed(session_factory, first, operation_id)
    db = session_factory()
    try:
        operation = db.get(Operation, operation_id)
        operation.status = "cancelled"
        operation.error_message = CANCELLED_BY_USER
        operation.completed_at = datetime.utcnow()
        db.get(AgentJob, extract_job_id).status = "cancel_requested"
        db.commit()
    finally:
        db.close()

    replacement = await _restart(session_factory, monkeypatch)
    try:
        assert list(replacement.running_tasks) == [operation_id]
        await asyncio.sleep(0.1)
        assert not _script_jobs(session_factory)
        db = session_factory()
        try:
            db.get(AgentJob, extract_job_id).status = "canceled"
            db.commit()
        finally:
            db.close()
        post_job = await _queued_script(session_factory, 1)
        assert post_job.payload["env"]["BORG_UI_RESTORE_STATUS"] == "failure"
        _finish_job(session_factory, post_job.id)
        await _end(replacement, operation_id)
        db = session_factory()
        try:
            assert db.get(Operation, operation_id).status == "cancelled"
        finally:
            db.close()
    finally:
        await _cancel_tasks(replacement)


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "chosen"),
    [("completed", False), ("completed", True), ("failed", True)],
)
async def test_post_only_restore_resumes_without_a_pre_hook_record(
    session_factory,  # noqa: F811
    monkeypatch,
    chosen,
    status,
):
    operation_id = _restore_with_owed_hook(session_factory, monkeypatch, status)
    db = session_factory()
    try:
        db.delete(
            db.query(ScriptExecution)
            .filter(ScriptExecution.hook_type == "pre-restore")
            .one()
        )
        if chosen:
            operation = db.get(Operation, operation_id)
            operation.params = {
                **(operation.params or {}),
                "postRestoreHooksChosen": {
                    "result": "success" if status == "completed" else "failure",
                    "at": datetime.utcnow().isoformat(),
                },
            }
        db.commit()
    finally:
        db.close()

    replacement = await _restart(session_factory, monkeypatch)
    try:
        assert list(replacement.running_tasks) == [operation_id]
        post_job = await _queued_script(session_factory, 1)
        assert post_job.payload["env"]["BORG_UI_RESTORE_STATUS"] == (
            "success" if status == "completed" else "failure"
        )
        _finish_job(session_factory, post_job.id)
        await _end(replacement, operation_id)
        assert _post_records(session_factory, operation_id) == [
            ("start-service", "completed", post_job.id)
        ]
    finally:
        await _cancel_tasks(replacement)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_cancelled_restore_keeps_its_verdict_after_strict_pre_hook_failure(
    session_factory,  # noqa: F811
    monkeypatch,
):
    operation_id = _restore_with_owed_hook(session_factory, monkeypatch, "cancelled")
    db = session_factory()
    try:
        pre = (
            db.query(ScriptExecution)
            .filter(ScriptExecution.hook_type == "pre-restore")
            .one()
        )
        pre.status = "failed"
        pre.exit_code = 2
        db.query(RepositoryScript).filter(
            RepositoryScript.hook_type == "pre-restore"
        ).one().continue_on_error = False
        db.get(Operation, operation_id).error_message = CANCELLED_BY_USER
        db.commit()
    finally:
        db.close()

    replacement = await _restart(session_factory, monkeypatch)
    try:
        assert list(replacement.running_tasks) == [operation_id]
        post_job = await _queued_script(session_factory, 1)
        _finish_job(session_factory, post_job.id)
        await _end(replacement, operation_id)
        db = session_factory()
        try:
            operation = db.get(Operation, operation_id)
            assert operation.status == "cancelled"
            assert operation.error_message == CANCELLED_BY_USER
        finally:
            db.close()
    finally:
        await _cancel_tasks(replacement)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_finished_extract_is_not_rejudged_by_changed_pre_hook_policy(
    session_factory,  # noqa: F811
    monkeypatch,
):
    operation_id = _restore_with_owed_hook(session_factory, monkeypatch, "completed")
    db = session_factory()
    try:
        pre = (
            db.query(ScriptExecution)
            .filter(ScriptExecution.hook_type == "pre-restore")
            .one()
        )
        pre.status = "failed"
        pre.exit_code = 2
        db.query(RepositoryScript).filter(
            RepositoryScript.hook_type == "pre-restore"
        ).one().continue_on_error = False
        db.commit()
    finally:
        db.close()

    replacement = await _restart(session_factory, monkeypatch)
    try:
        post_job = await _queued_script(session_factory, 1)
        assert post_job.payload["env"]["BORG_UI_RESTORE_STATUS"] == "success"
        _finish_job(session_factory, post_job.id)
        await _end(replacement, operation_id)
        db = session_factory()
        try:
            assert db.get(Operation, operation_id).status == "completed"
        finally:
            db.close()
    finally:
        await _cancel_tasks(replacement)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_recovered_warning_restore_keeps_its_original_message(
    session_factory,  # noqa: F811
    monkeypatch,
):
    operation_id = _restore_with_owed_hook(
        session_factory, monkeypatch, "completed_with_warnings"
    )
    db = session_factory()
    try:
        db.get(
            Operation, operation_id
        ).error_message = "Restore completed with warnings"
        db.commit()
    finally:
        db.close()

    replacement = await _restart(session_factory, monkeypatch)
    try:
        post_job = await _queued_script(session_factory, 1)
        _finish_job(session_factory, post_job.id)
        await _end(replacement, operation_id)
        db = session_factory()
        try:
            operation = db.get(Operation, operation_id)
            assert operation.status == "completed_with_warnings"
            assert operation.error_message == "Restore completed with warnings"
        finally:
            db.close()
    finally:
        await _cancel_tasks(replacement)


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("recorded_identity", [True, False])
async def test_same_name_post_hook_recovers_only_with_unambiguous_identity(
    session_factory,  # noqa: F811
    monkeypatch,
    recorded_identity,
):
    operation_id = _restore_with_owed_hook(
        session_factory, monkeypatch, "completed", "start-service", "start-service"
    )
    db = session_factory()
    try:
        first, second = (
            db.query(RepositoryScript)
            .filter(RepositoryScript.hook_type == "post-restore")
            .order_by(RepositoryScript.execution_order)
            .all()
        )
        first.enabled = False
        now = datetime.utcnow()
        record = ScriptExecution(
            repository_id=first.repository_id,
            operation_id=operation_id,
            agent_script_name="start-service",
            hook_type="post-restore",
            status="completed",
            triggered_by="restore",
            started_at=now,
            completed_at=now,
        )
        if recorded_identity:
            record.repository_script_id = first.id
        db.add(record)
        db.commit()
        assert second.enabled
    finally:
        db.close()

    replacement = await _restart(session_factory, monkeypatch)
    try:
        if recorded_identity:
            post_job = await _queued_script(session_factory, 1)
            _finish_job(session_factory, post_job.id)
        await _end(replacement, operation_id)
        if recorded_identity:
            assert len(_post_records(session_factory, operation_id)) == 2
        else:
            assert _script_jobs(session_factory) == []
            db = session_factory()
            try:
                operation = db.get(Operation, operation_id)
                assert operation.status == "failed"
                assert "ambiguous" in (operation.error_message or "").lower()
            finally:
                db.close()
    finally:
        await _cancel_tasks(replacement)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_transient_pre_hook_poll_error_does_not_lose_restore_cleanup(
    session_factory,  # noqa: F811
    monkeypatch,
):
    operation_id = _restore_with_owed_hook(session_factory, monkeypatch, "completed")
    db = session_factory()
    try:
        agent = db.query(AgentMachine).one()
        job = AgentJob(
            agent_machine_id=agent.id,
            job_type=SCRIPT_AGENT_JOB_TYPE,
            status="running",
            payload={"script": {"name": "stop-service"}, "env": {}},
            created_at=datetime.utcnow(),
            updated_at=datetime.utcnow(),
        )
        db.add(job)
        db.flush()
        pre_job_id = job.id
        pre = (
            db.query(ScriptExecution)
            .filter(ScriptExecution.hook_type == "pre-restore")
            .one()
        )
        pre.status = "running"
        pre.completed_at = None
        pre.agent_job_id = pre_job_id
        db.commit()
    finally:
        db.close()

    real_wait = agent_repository_hooks.wait_for_recovered_agent_script_job
    calls = 0

    async def once_unavailable(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("temporary poll failure")
        return await real_wait(*args, **kwargs)

    monkeypatch.setattr(
        agent_repository_hooks, "wait_for_recovered_agent_script_job", once_unavailable
    )
    replacement = await _restart(session_factory, monkeypatch)
    try:
        await _until(lambda: calls >= 1, timeout=2.0)
        assert not _post_records(session_factory, operation_id)
        _finish_job(session_factory, pre_job_id)
        post_job = await _queued_script(session_factory, 2)
        _finish_job(session_factory, post_job.id)
        await _end(replacement, operation_id)
        db = session_factory()
        try:
            assert db.get(Operation, operation_id).status == "completed"
        finally:
            db.close()
    finally:
        await _cancel_tasks(replacement)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_initial_recorded_post_hook_link_read_is_retried(
    session_factory,  # noqa: F811
    monkeypatch,
):
    operation_id = _restore_with_owed_hook(session_factory, monkeypatch, "completed")
    db = session_factory()
    try:
        repository = db.get(Repository, db.get(Operation, operation_id).repository_id)
        real_link = agent_repository_hooks.link_recorded_agent_hook_jobs
        calls = 0

        def link_after_transient_error(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("temporary record read failure")
            return real_link(*args, **kwargs)

        monkeypatch.setattr(
            agent_repository_hooks,
            "link_recorded_agent_hook_jobs",
            link_after_transient_error,
        )

        await finish_recorded_agent_hook_jobs(
            db,
            repository,
            operation_id=operation_id,
            hook_type="post-restore",
            since=db.get(Operation, operation_id).started_at,
        )
        assert calls == 2
    finally:
        db.close()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_preselection_post_hook_link_read_is_retried_by_recovery(
    session_factory,  # noqa: F811
    monkeypatch,
):
    operation_id = _restore_with_owed_hook(session_factory, monkeypatch, "completed")
    real_link = restore_executor.link_recorded_agent_hook_jobs
    calls = 0

    def once_unavailable(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("temporary preselection link read failure")
        return real_link(*args, **kwargs)

    monkeypatch.setattr(
        restore_executor, "link_recorded_agent_hook_jobs", once_unavailable
    )
    replacement = await _restart(session_factory, monkeypatch)
    try:
        post = await _queued_script(session_factory, 1)
        _finish_job(session_factory, post.id)
        await _end(replacement, operation_id)
        assert calls >= 2
        db = session_factory()
        try:
            assert db.get(Operation, operation_id).status == "completed"
        finally:
            db.close()
    finally:
        await _cancel_tasks(replacement)


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("status_at_restart", ["completed", "running"])
async def test_new_post_hook_poll_error_keeps_recovery_waiting_for_its_job(
    session_factory,  # noqa: F811
    monkeypatch,
    status_at_restart,
):
    operation_id = _restore_with_owed_hook(
        session_factory, monkeypatch, status_at_restart
    )
    extract_id = None
    if status_at_restart == "running":
        db = session_factory()
        try:
            operation = db.get(Operation, operation_id)
            repository = db.get(Repository, operation.repository_id)
            extract = queue_agent_repository_operation_job(
                db,
                repository,
                job_kind="repository.restore",
                operation={
                    "archive": "the-archive",
                    "paths": [],
                    "target": {"type": "temp"},
                },
                maintenance_job_kind="restore",
                maintenance_job_id=operation_id,
            )
            extract.status = "running"
            db.commit()
            extract_id = extract.id
        finally:
            db.close()
    real_wait = agent_repository_hooks.wait_for_recovered_agent_script_job
    calls = 0

    async def once_unavailable(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("temporary poll failure")
        return await real_wait(*args, **kwargs)

    monkeypatch.setattr(
        agent_repository_hooks, "wait_for_recovered_agent_script_job", once_unavailable
    )
    replacement = await _restart(session_factory, monkeypatch)
    try:
        if extract_id is not None:
            _finish_job(session_factory, extract_id)
        job = await _queued_script(session_factory, 1)
        await _until(lambda: calls >= 1, timeout=2.0)
        await asyncio.sleep(0.1)
        if status_at_restart == "completed":
            assert operation_id in post_hooks_after_restart
        assert not replacement.running_tasks[operation_id].done()
        _finish_job(session_factory, job.id)
        await _end(replacement, operation_id)
        assert _post_records(session_factory, operation_id) == [
            ("start-service", "completed", job.id)
        ]
        db = session_factory()
        try:
            assert db.get(Operation, operation_id).status == "completed"
        finally:
            db.close()
    finally:
        await _cancel_tasks(replacement)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_failed_hook_keeps_the_restart_marker_and_is_not_replayed(
    session_factory,  # noqa: F811
    monkeypatch,
):
    operation_id = _restore_with_owed_hook(session_factory, monkeypatch, "completed")
    db = session_factory()
    try:
        db.query(RepositoryScript).filter(
            RepositoryScript.hook_type == "post-restore"
        ).one().continue_on_error = False
        db.commit()
    finally:
        db.close()

    replacement = await _restart(session_factory, monkeypatch)
    try:
        assert list(replacement.running_tasks) == [operation_id]
        job = await _queued_script(session_factory, 1)
        _finish_job(session_factory, job.id, return_code=2)
        await _end(replacement, operation_id)
        db = session_factory()
        try:
            operation = db.get(Operation, operation_id)
            assert operation.status == "failed"
            assert RESTORE_POST_HOOKS_AFTER_RESTART in (operation.error_message or "")
            assert operation.params[RESTORE_POST_HOOKS_REPORTED]
        finally:
            db.close()
        assert _post_records(session_factory, operation_id) == [
            ("start-service", "failed", job.id)
        ]
        again = await _restart_after(session_factory, monkeypatch, replacement)
        assert not again.running_tasks
        assert len(_script_jobs(session_factory)) == 1
    finally:
        await _cancel_tasks(replacement)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_second_restart_keeps_the_first_hook_done_and_waits_for_the_second(
    session_factory,  # noqa: F811
    monkeypatch,
):
    operation_id = _restore_with_owed_hook(
        session_factory, monkeypatch, "completed", "start-service", "report"
    )
    first = await _restart(session_factory, monkeypatch)
    try:
        assert list(first.running_tasks) == [operation_id]
        first_job = await _queued_script(session_factory, 1)
        _finish_job(session_factory, first_job.id)
        second_job = await _queued_script(session_factory, 2)
        assert [
            job.payload["script"]["name"] for job in _script_jobs(session_factory)
        ] == [
            "start-service",
            "report",
        ]
        await _killed(session_factory, first, operation_id)
        second = await _restart(session_factory, monkeypatch)
        try:
            assert list(second.running_tasks) == [operation_id]
            assert len(_script_jobs(session_factory)) == 2
            _finish_job(session_factory, second_job.id)
            await _end(second, operation_id)
            assert _post_records(session_factory, operation_id) == [
                ("start-service", "completed", first_job.id),
                ("report", "completed", second_job.id),
            ]
            assert len(_script_jobs(session_factory)) == 2
        finally:
            await _cancel_tasks(second)
    finally:
        await _cancel_tasks(first)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_live_extract_is_owned_by_runner_and_post_hook_waits_for_its_verdict(
    session_factory,  # noqa: F811
    monkeypatch,
):
    agent_id, operation_id = _seed(session_factory(), "restore", monkeypatch)
    first = _process(monkeypatch)
    extract_job_id = await _start(session_factory, first)
    _assign_hooks_after_prehook(session_factory, operation_id, "start-service")
    await _killed(session_factory, first, operation_id)

    replacement = await _restart(session_factory, monkeypatch)
    try:
        assert list(replacement.running_tasks) == [operation_id]
        assert not _script_jobs(session_factory)
        _record_job_completion(
            extract_job_id,
            AgentJobCompleteRequest(result={"return_code": 0}),
            agent_id,
        )
        hook_job = await _queued_script(session_factory, 1)
        assert hook_job.payload["env"]["BORG_UI_RESTORE_STATUS"] == "success"
        _finish_job(session_factory, hook_job.id)
        await _end(replacement, operation_id)
        assert _post_records(session_factory, operation_id) == [
            ("start-service", "completed", hook_job.id)
        ]
    finally:
        await _cancel_tasks(replacement)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_restore_without_a_linked_agent_job_owes_its_post_hook(
    session_factory,  # noqa: F811
    monkeypatch,
):
    """The server died after its pre-hook but before the extract was linked."""
    operation_id = _restore_with_owed_hook(session_factory, monkeypatch, "running")
    replacement = await _restart(session_factory, monkeypatch)
    try:
        assert list(replacement.running_tasks) == [operation_id]
        job = await _queued_script(session_factory, 1)
        assert job.payload["env"]["BORG_UI_RESTORE_STATUS"] == "failure"
        _finish_job(session_factory, job.id)
        await _end(replacement, operation_id)
        assert _post_records(session_factory, operation_id) == [
            ("start-service", "completed", job.id)
        ]
    finally:
        await _cancel_tasks(replacement)
