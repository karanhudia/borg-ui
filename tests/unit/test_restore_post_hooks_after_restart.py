"""Post-restore hooks of a server-side restore a restart interrupted (#1646).

A restore the restart interrupted after its repository's pre-restore hooks
ran runs its post-restore hooks after the restart, once, with the failure
result, so a service a pre-restore hook stopped is started again. The
restore says so until they ran without a failure; when they fail or cannot
run, the line stays and a notification goes out. The rules are the backup's
(#1429, `test_backup_post_hooks_after_restart.py`).
"""

import asyncio
import json
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from app.config import settings
from app.database.models import (
    Operation,
    Repository,
    RepositoryScript,
    Script,
    ScriptExecution,
)
from app.services import restore_hooks
from app.services.notification_service import notification_service
from app.services.operations.details import restore_details
from app.services.operations.runner import operation_runner
from app.utils.process_utils import (
    RESTORE_POST_HOOKS_AFTER_RESTART,
    backup_post_hooks_after_restart,
    restore_post_hooks_after_restart,
)
from tests.utils.operations import seed_job_operation

MARKER_KEY = "backend.errors.restore.postRestoreHooksAfterRestart"


def _repository(test_db, *, post=(("start-db", "failure"), ("cleanup", "always"))):
    """A server repository with a library pre-restore script and the
    post-restore scripts `post` as (name, run_on)."""
    repository = Repository(
        name="db-host", path="/backups/db-host", encryption="none", compression="lz4"
    )
    test_db.add(repository)
    test_db.commit()
    specs = [
        ("stop-db", "pre-restore", None),
        *((n, "post-restore", r) for n, r in post),
    ]
    for order, (name, hook_type, run_on) in enumerate(specs, start=1):
        script = Script(name=name, file_path=f"{name}.sh", category="custom")
        test_db.add(script)
        test_db.commit()
        path = Path(settings.data_dir) / "scripts" / script.file_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("echo hook\n")
        test_db.add(
            RepositoryScript(
                repository_id=repository.id,
                script_id=script.id,
                hook_type=hook_type,
                execution_order=order,
                enabled=True,
                custom_run_on=run_on,
                continue_on_error=False,
            )
        )
    test_db.commit()
    return repository


def _restore(
    test_db, repository, *executions, status="running", error=None, ended=None
):
    """A restore operation with the script executions its hooks left, as
    (hook_type, agent script name or None). One not running reached its end,
    and the runner wrote its result, unless `ended` is False."""
    operation = seed_job_operation(
        test_db, "restore", repository_id=repository.id, status=status
    )
    operation.started_at = datetime.utcnow()
    details = restore_details(test_db, operation)
    details.archive = "the-archive"
    details.destination = "/restore/target"
    if status != "running":
        operation.completed_at = datetime.utcnow()
    if ended if ended is not None else status != "running":
        operation.result = {"nfiles": 3, "restored_size": 10}
    test_db.commit()
    if error is not None:
        operation.error_message = error
    for hook_type, agent_script_name in executions:
        test_db.add(
            ScriptExecution(
                repository_id=repository.id,
                operation_id=operation.id,
                agent_script_name=agent_script_name,
                hook_type=hook_type,
                status="completed",
                started_at=datetime.utcnow(),
                triggered_by="restore",
            )
        )
    test_db.commit()
    return operation


class _Scripts:
    """A stand-in for `execute_script` that records each script that runs,
    with the restore status, archive and destination it was given, and fails
    those named in `fail`."""

    def __init__(self, test_db, fail=()):
        self.names = {script.id: script.name for script in test_db.query(Script)}
        self.fail = set(fail)
        self.calls = []
        self.envs = []

    async def __call__(self, script, timeout, env, context):
        script_id = int(context.split(":script:")[1])
        name = self.names[script_id]
        self.calls.append((name, env.get("BORG_UI_RESTORE_STATUS")))
        self.envs.append(env)
        ok = name not in self.fail
        return {
            "success": ok,
            "exit_code": 0 if ok else 2,
            "stdout": "",
            "stderr": "" if ok else f"{name} broke",
        }


def _boot(test_db):
    """What a start does: the sweep, then the runner's own recovery."""
    found = restore_post_hooks_after_restart(test_db)
    with patch.object(operation_runner, "_recover_repository_lock"):
        operation_runner.recover_on_startup(test_db)
    test_db.expire_all()
    return found


async def _recover(test_db, found, scripts):
    notify = AsyncMock()
    with (
        patch("app.services.script_library_executor.execute_script", new=scripts),
        patch.object(notification_service, "send_restore_failure", new=notify),
    ):
        for operation_id, _repository_id, state in found:
            await restore_hooks._post_hooks_after_restart(operation_id, state)
    test_db.expire_all()
    return notify


def _lines(test_db, operation_id):
    return test_db.get(Operation, operation_id).error_message.split("\n")


def _keys(lines):
    keys = []
    for line in lines:
        try:
            keys.append(json.loads(line)["key"])
        except ValueError:
            keys.append(line)
    return keys


# --- what the sweep finds ----------------------------------------------------


def test_restart_after_the_pre_hooks_leaves_the_post_hooks_pending(test_db):
    repository = _repository(test_db)
    restore = _restore(test_db, repository, ("pre-restore", None))

    assert _boot(test_db) == [(restore.id, repository.id, "pending")]
    assert test_db.get(Operation, restore.id).status == "failed"
    assert _keys(_lines(test_db, restore.id)) == ["interrupted by restart", MARKER_KEY]


def test_restart_before_any_pre_hook_leaves_nothing_pending(test_db):
    repository = _repository(test_db)
    _restore(test_db, repository)

    assert _boot(test_db) == []


def test_restart_after_a_post_hook_started_does_not_run_them_again(test_db):
    repository = _repository(test_db)
    restore = _restore(
        test_db, repository, ("pre-restore", None), ("post-restore", None)
    )

    assert _boot(test_db) == [(restore.id, repository.id, "interrupted")]


def test_agent_hooks_are_not_looked_at(test_db):
    # an agent repository's restore hooks run on its agent
    repository = _repository(test_db)
    _restore(test_db, repository, ("pre-restore", "stop-db"))

    assert _boot(test_db) == []


def test_a_backup_is_not_a_restore(test_db):
    # each sweep takes its own kind, by its own hook types
    repository = _repository(test_db)
    restore = _restore(test_db, repository, ("pre-restore", None))

    assert backup_post_hooks_after_restart(test_db) == []
    assert test_db.get(Operation, restore.id).error_message is None


def test_an_old_restore_the_restart_failed_is_left_alone(test_db):
    # failed by a restart before this existed: no line says its hooks are due
    repository = _repository(test_db)
    _restore(
        test_db,
        repository,
        ("pre-restore", None),
        status="failed",
        error="interrupted by restart",
    )

    assert _boot(test_db) == []


def test_a_restart_right_after_the_runner_failed_the_restore_finds_it_again(
    test_db,
):
    repository = _repository(test_db)
    restore = _restore(test_db, repository, ("pre-restore", None))
    _boot(test_db)  # no task got to run its post-restore hooks

    assert _boot(test_db) == [(restore.id, repository.id, "pending")]
    assert _keys(_lines(test_db, restore.id)) == ["interrupted by restart", MARKER_KEY]


def test_a_cancelled_restore_is_not_looked_at(test_db):
    repository = _repository(test_db)
    _restore(test_db, repository, ("pre-restore", None), status="cancelled")

    assert _boot(test_db) == []


def test_a_completed_restore_that_never_reached_its_end_is_found(test_db):
    # the service writes `completed` before the post-restore hooks; the
    # runner's `result` comes after them
    repository = _repository(test_db)
    restore = _restore(
        test_db, repository, ("pre-restore", None), status="completed", ended=False
    )

    assert _boot(test_db) == [(restore.id, repository.id, "pending")]
    assert test_db.get(Operation, restore.id).status == "completed"


def test_an_unended_restore_with_a_later_restore_is_found_too(test_db):
    # restores of one repository run side by side: a later one that started
    # says nothing about this one's hooks
    repository = _repository(test_db)
    restore = _restore(
        test_db, repository, ("pre-restore", None), status="completed", ended=False
    )
    _restore(test_db, repository, status="completed")

    assert _boot(test_db) == [(restore.id, repository.id, "pending")]


def test_a_restore_that_kept_entries_of_its_own_is_found(test_db):
    # the service writes these before the post-restore hooks: they are not
    # the runner's write
    repository = _repository(test_db)
    restore = _restore(
        test_db,
        repository,
        ("pre-restore", None),
        status="completed_with_warnings",
        ended=False,
    )
    restore.result = {"side_by_side": [{"path": "a"}]}
    test_db.commit()

    assert _boot(test_db) == [(restore.id, repository.id, "pending")]


def test_a_restore_copied_from_the_legacy_table_is_left_alone(test_db):
    repository = _repository(test_db)
    restore = _restore(
        test_db, repository, ("pre-restore", None), status="completed", ended=False
    )
    restore.params = {**(restore.params or {}), "legacy_id": 4}
    test_db.commit()

    assert _boot(test_db) == []


def test_a_completed_restore_whose_post_hooks_all_ran_is_left_alone(test_db):
    # the restart came between the post-restore hooks and the runner's write
    repository = _repository(test_db, post=(("cleanup", "always"),))
    restore = _restore(
        test_db, repository, ("pre-restore", None), status="completed", ended=False
    )
    script = test_db.query(Script).filter(Script.name == "cleanup").one()
    test_db.add(
        ScriptExecution(
            script_id=script.id,
            repository_id=repository.id,
            operation_id=restore.id,
            hook_type="post-restore",
            status="completed",
            started_at=datetime.utcnow(),
            triggered_by="restore",
        )
    )
    test_db.commit()

    assert _boot(test_db) == []
    stored = test_db.get(Operation, restore.id)
    assert stored.result == {"nfiles": 0, "restored_size": 0}
    assert stored.error_message is None


# --- running them after the restart -----------------------------------------


@pytest.mark.asyncio
async def test_post_hooks_run_after_the_restart_as_failure(test_db):
    repository = _repository(
        test_db,
        post=(("start-db", "failure"), ("report", "success"), ("cleanup", "always")),
    )
    restore = _restore(test_db, repository, ("pre-restore", None))
    scripts = _Scripts(test_db)

    notify = await _recover(test_db, _boot(test_db), scripts)

    assert scripts.calls == [("start-db", "failure"), ("cleanup", "failure")]
    assert scripts.envs[0]["BORG_UI_ARCHIVE_NAME"] == "the-archive"
    assert scripts.envs[0]["BORG_UI_RESTORE_DESTINATION"] == "/restore/target"
    stored = test_db.get(Operation, restore.id)
    assert (stored.status, stored.error_message) == (
        "failed",
        "interrupted by restart",
    )
    notify.assert_not_awaited()
    # nothing is left to find
    assert _boot(test_db) == []


@pytest.mark.asyncio
async def test_failing_post_hook_after_the_restart_needs_attention(test_db):
    repository = _repository(test_db)
    restore = _restore(test_db, repository, ("pre-restore", None))
    scripts = _Scripts(test_db, fail={"start-db"})

    notify = await _recover(test_db, _boot(test_db), scripts)

    lines = _lines(test_db, restore.id)
    assert _keys(lines) == [
        "interrupted by restart",
        MARKER_KEY,
        "backend.errors.restore.postRestoreHooksAlsoFailed",
    ]
    assert json.loads(lines[2])["params"] == {"failed": 1, "total": 2}
    notify.assert_awaited_once()
    assert notify.await_args.args[1:4] == (
        "/backups/db-host",
        "the-archive",
        "Post-restore hooks after the restart did not run cleanly: 1/2 "
        "post-restore scripts failed. Check what the pre-restore hooks stopped.",
    )
    # reported once: a later start neither runs nor reports them again
    assert _boot(test_db) == []


@pytest.mark.asyncio
async def test_interrupted_post_hooks_are_reported_not_run_again(test_db):
    repository = _repository(test_db)
    restore = _restore(
        test_db, repository, ("pre-restore", None), ("post-restore", None)
    )
    scripts = _Scripts(test_db)

    notify = await _recover(test_db, _boot(test_db), scripts)

    assert scripts.calls == []
    assert _keys(_lines(test_db, restore.id)) == ["interrupted by restart", MARKER_KEY]
    notify.assert_awaited_once()
    assert _boot(test_db) == []


@pytest.mark.asyncio
async def test_post_hooks_another_process_ran_meanwhile_are_not_run_again(test_db):
    # found pending, but a post-restore hook is on record once the wait ends
    repository = _repository(test_db)
    restore = _restore(test_db, repository, ("pre-restore", None))
    found = _boot(test_db)
    test_db.add(
        ScriptExecution(
            repository_id=repository.id,
            operation_id=restore.id,
            hook_type="post-restore",
            status="running",
            started_at=datetime.utcnow(),
            triggered_by="restore",
        )
    )
    test_db.commit()
    scripts = _Scripts(test_db)

    notify = await _recover(test_db, found, scripts)

    assert scripts.calls == []
    notify.assert_awaited_once()


@pytest.mark.asyncio
async def test_an_inline_post_script_is_not_run_again_but_reported(test_db):
    repository = _repository(test_db, post=())
    repository.post_restore_script = "systemctl start db"
    test_db.commit()
    restore = _restore(test_db, repository, ("pre-restore", None))
    scripts = AsyncMock()

    notify = await _recover(test_db, _boot(test_db), scripts)

    scripts.assert_not_awaited()
    assert _keys(_lines(test_db, restore.id)) == ["interrupted by restart", MARKER_KEY]
    notify.assert_awaited_once()
    assert "inline post-restore script" in notify.await_args.args[3]


@pytest.mark.asyncio
async def test_a_completed_restore_whose_post_hooks_cannot_run_is_failed(test_db):
    # the line is shown on a failed restore only
    repository = _repository(test_db, post=())
    repository.post_restore_script = "systemctl start db"
    test_db.commit()
    restore = _restore(
        test_db, repository, ("pre-restore", None), status="completed", ended=False
    )

    notify = await _recover(test_db, _boot(test_db), AsyncMock())

    stored = test_db.get(Operation, restore.id)
    assert stored.status == "failed"
    assert _keys(_lines(test_db, restore.id)) == [MARKER_KEY]
    notify.assert_awaited_once()
    assert _boot(test_db) == []


@pytest.mark.asyncio
async def test_no_post_hooks_at_all_settles_the_restore(test_db):
    repository = _repository(test_db, post=())
    restore = _restore(test_db, repository, ("pre-restore", None))

    notify = await _recover(test_db, _boot(test_db), _Scripts(test_db))

    assert test_db.get(Operation, restore.id).error_message == (
        "interrupted by restart"
    )
    notify.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_deleted_repository_after_the_restart_needs_attention(test_db):
    repository = _repository(test_db)
    restore = _restore(test_db, repository, ("pre-restore", None))
    found = _boot(test_db)
    test_db.get(Operation, restore.id).repository_id = None
    test_db.commit()

    notify = await _recover(test_db, found, _Scripts(test_db))

    assert _lines(test_db, restore.id) == [
        "interrupted by restart",
        RESTORE_POST_HOOKS_AFTER_RESTART,
        "Repository no longer exists",
    ]
    notify.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_repository_given_to_an_agent_since_is_reported_not_run(test_db):
    # the pre-restore hook ran on the server: the agent's hooks are not its
    # counterpart
    repository = _repository(test_db)
    restore = _restore(test_db, repository, ("pre-restore", None))
    found = _boot(test_db)
    scripts = _Scripts(test_db)
    agent_hooks = AsyncMock()

    with (
        patch.object(restore_hooks, "is_agent_executor", return_value=True),
        patch.object(restore_hooks, "run_agent_repository_hooks", new=agent_hooks),
    ):
        notify = await _recover(test_db, found, scripts)

    assert scripts.calls == []
    agent_hooks.assert_not_awaited()
    assert _keys(_lines(test_db, restore.id)) == ["interrupted by restart", MARKER_KEY]
    notify.assert_awaited_once()
    assert "managed agent" in notify.await_args.args[3]


@pytest.mark.asyncio
async def test_a_completed_restore_runs_its_post_hooks_as_success(test_db):
    repository = _repository(
        test_db,
        post=(("start-db", "failure"), ("report", "success"), ("cleanup", "always")),
    )
    restore = _restore(
        test_db, repository, ("pre-restore", None), status="completed", ended=False
    )
    scripts = _Scripts(test_db)

    notify = await _recover(test_db, _boot(test_db), scripts)

    assert scripts.calls == [("report", "success"), ("cleanup", "success")]
    stored = test_db.get(Operation, restore.id)
    assert (stored.status, stored.error_message) == ("completed", None)
    # what the runner would have written: a later start leaves it alone
    assert stored.result == {"nfiles": 0, "restored_size": 0}
    notify.assert_not_awaited()
    assert _boot(test_db) == []


@pytest.mark.asyncio
async def test_a_completed_restore_whose_post_hooks_fail_is_failed(test_db):
    # as the restore's own run rules: failing post-restore hooks fail it
    repository = _repository(test_db, post=(("cleanup", "always"),))
    restore = _restore(
        test_db, repository, ("pre-restore", None), status="completed", ended=False
    )

    notify = await _recover(
        test_db, _boot(test_db), _Scripts(test_db, fail={"cleanup"})
    )

    stored = test_db.get(Operation, restore.id)
    assert stored.status == "failed"
    assert _keys(_lines(test_db, restore.id)) == [
        MARKER_KEY,
        "backend.errors.restore.postRestoreHooksFailed",
    ]
    notify.assert_awaited_once()
    assert _boot(test_db) == []


@pytest.mark.asyncio
async def test_post_hooks_wait_for_the_interrupted_restore_to_end(test_db):
    repository = _repository(test_db)
    restore = _restore(test_db, repository, ("pre-restore", None))
    found = restore_post_hooks_after_restart(test_db)
    order = []

    async def wait_out(operation_id, **kwargs):
        order.append(("restore ended", operation_id))
        with patch.object(operation_runner, "_recover_repository_lock"):
            operation_runner.recover_on_startup(test_db)
        return "failed"

    async def script(*args, **kwargs):
        order.append(("script", None))
        return {"success": True, "exit_code": 0, "stdout": "", "stderr": ""}

    with patch(
        "app.services.operations.backup_facade.wait_out_backup_operation",
        side_effect=wait_out,
    ):
        await _recover(test_db, found, script)

    assert order[0] == ("restore ended", restore.id)
    assert ("script", None) in order[1:]
    assert test_db.get(Operation, restore.id).error_message == (
        "interrupted by restart"
    )


# --- what waits for them ------------------------------------------------------


@pytest.mark.asyncio
async def test_recovery_tasks_are_tracked_until_they_end(test_db):
    release = asyncio.Event()

    async def post_hooks(operation_id, state):
        await release.wait()

    with patch.object(restore_hooks, "_post_hooks_after_restart", new=post_hooks):
        restore_hooks.recover_post_hooks_after_restart([(7, 3, "pending")])
        assert 7 in restore_hooks.post_hooks_after_restart
        waiter = asyncio.create_task(restore_hooks.wait_for_post_hooks_after_restart(3))
        other = asyncio.create_task(restore_hooks.wait_for_post_hooks_after_restart(4))
        try:
            await asyncio.sleep(0)
            assert not waiter.done()
            await asyncio.wait_for(other, timeout=5)
        finally:
            release.set()
        await waiter
        await asyncio.sleep(0)

    assert 7 not in restore_hooks.post_hooks_after_restart


@pytest.mark.asyncio
async def test_a_new_restore_waits_before_its_pre_hooks(test_db):
    repository = _repository(test_db)
    operation = _restore(test_db, repository)
    order = []
    release = asyncio.Event()

    async def post_hooks(operation_id, state):
        await release.wait()
        order.append("recovered post-restore hooks")

    async def script(script, timeout, env, context):
        order.append(env["BORG_UI_HOOK_TYPE"])
        return {"success": True, "exit_code": 0, "stdout": "", "stderr": ""}

    context = dict(operation_id=operation.id, archive="a", destination="/d")
    with (
        patch.object(restore_hooks, "_post_hooks_after_restart", new=post_hooks),
        patch("app.services.script_library_executor.execute_script", new=script),
    ):
        restore_hooks.recover_post_hooks_after_restart([(99, repository.id, "pending")])
        pre = asyncio.create_task(
            restore_hooks.run_restore_hooks(
                test_db, repository, "pre-restore", **context
            )
        )
        await asyncio.sleep(0.05)
        assert order == []
        # post-restore hooks do not wait: they are the ones that undo
        await restore_hooks.run_restore_hooks(
            test_db, repository, "post-restore", restore_result="failure", **context
        )
        assert order == ["post-restore", "post-restore"]
        release.set()
        await pre

    assert order[2:] == ["recovered post-restore hooks", "pre-restore"]


# --- at startup -------------------------------------------------------------


@pytest.mark.asyncio
async def test_startup_runs_the_post_restore_hooks_of_an_interrupted_restore(
    test_db,
):
    from app.main import _recover_interrupted_work

    repository = _repository(test_db)
    restore = _restore(test_db, repository, ("pre-restore", None))
    scripts = _Scripts(test_db)

    with (
        patch("app.services.script_library_executor.execute_script", new=scripts),
        patch("app.services.self_backup.clear_staging_at_startup"),
        patch("app.services.self_restore.settle_restored_run_at_startup"),
        patch(
            "app.api.repositories.resume_pending_initial_cloud_mirror_sync_operations",
            return_value=0,
        ),
        patch.object(operation_runner, "_recover_repository_lock"),
    ):
        # the startup sweeps, then the runner's own recovery, as at startup
        _recover_interrupted_work()
        operation_runner.recover_on_startup(test_db)
        await restore_hooks.wait_for_post_hooks_after_restart(repository.id)

    test_db.expire_all()
    stored = test_db.get(Operation, restore.id)
    assert (stored.status, stored.error_message) == (
        "failed",
        "interrupted by restart",
    )
    assert scripts.calls == [("start-db", "failure"), ("cleanup", "failure")]
