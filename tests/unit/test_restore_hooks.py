# ruff: noqa: F811  (the db and repository fixtures are imported)
"""#1518: pre-restore and post-restore hooks around every restore."""

import asyncio

import pytest
from sqlalchemy.exc import IntegrityError

from app.database.models import AgentMachine, Operation
from app.services.agent_repository_hooks import AgentHookResult
from app.services.operations.executors import get_executor, load_default_executors
from app.services.operations.restore_facade import RestoreJobFacade

from tests.unit.test_operations_restore_executor import (  # noqa: F401
    FakeContext,
    _operation,
    db,
    repository,
)

SERVICE = "app.services.restore_service.restore_service.execute_restore"
HOOK_ENV = (
    'echo "$BORG_UI_HOOK_TYPE|$BORG_UI_ARCHIVE_NAME|'
    "$BORG_UI_RESTORE_DESTINATION|${BORG_UI_RESTORE_STATUS:-}|"
    '${BORG_UI_BACKUP_STATUS:-}" >> {out}'
)


@pytest.fixture(autouse=True)
def _logs_in_tmp(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "app.services.operations.runner.operation_log_path",
        lambda op_id: tmp_path / f"op-{op_id}.log",
    )


@pytest.fixture(autouse=True)
def notified(monkeypatch):
    sent = []

    async def _send(db, repository, archive, message, job_name=None):
        sent.append(message)

    monkeypatch.setattr(
        "app.services.notification_service.notification_service.send_restore_failure",
        _send,
    )
    return sent


def _fake_service(db, status="completed", calls=None):
    async def _execute_restore(job_id, *args, **kw):
        if calls is not None:
            calls.append(job_id)
        job = RestoreJobFacade(db, db.get(Operation, job_id))
        job.status = status
        db.commit()

    return _execute_restore


def _lines(path):
    return path.read_text().splitlines() if path.exists() else []


@pytest.mark.asyncio
async def test_inline_hooks_run_around_the_restore_with_its_context(
    db, repository, monkeypatch, tmp_path
):
    load_default_executors()
    out = tmp_path / "hooks.txt"
    repository.pre_restore_script = HOOK_ENV.replace("{out}", str(out))
    repository.post_restore_script = HOOK_ENV.replace("{out}", str(out))
    db.commit()
    op = _operation(db, repository)
    monkeypatch.setattr(SERVICE, _fake_service(db))

    outcome = await get_executor("restore")(FakeContext(db, op))

    assert outcome.status == "completed"
    assert _lines(out) == [
        "pre-restore|nas-2026-09-08|/restore/target||",
        "post-restore|nas-2026-09-08|/restore/target|success|",
    ]


@pytest.mark.asyncio
async def test_failing_pre_restore_hook_cancels_the_restore_but_post_still_runs(
    db, repository, monkeypatch, tmp_path, notified
):
    load_default_executors()
    out = tmp_path / "hooks.txt"
    repository.pre_restore_script = "exit 3"
    repository.post_restore_script = HOOK_ENV.replace("{out}", str(out))
    db.commit()
    op = _operation(db, repository)
    calls = []
    monkeypatch.setattr(SERVICE, _fake_service(db, calls=calls))

    outcome = await get_executor("restore")(FakeContext(db, op))

    assert calls == []
    assert outcome.status == "failed"
    assert "preRestoreHooksFailed" in outcome.error_message
    assert _lines(out) == ["post-restore|nas-2026-09-08|/restore/target|failure|"]
    assert db.get(Operation, op.id).status == "failed"
    assert notified == [outcome.error_message]


@pytest.mark.asyncio
async def test_continue_on_restore_hook_failure_lets_the_restore_run(
    db, repository, monkeypatch
):
    load_default_executors()
    repository.pre_restore_script = "exit 3"
    repository.continue_on_restore_hook_failure = True
    db.commit()
    op = _operation(db, repository)
    calls = []
    monkeypatch.setattr(SERVICE, _fake_service(db, calls=calls))

    outcome = await get_executor("restore")(FakeContext(db, op))

    assert calls == [op.id]
    assert outcome.status == "completed"


@pytest.mark.asyncio
async def test_post_restore_hooks_hear_a_failed_restore_and_their_failure_fails_it(
    db, repository, monkeypatch, tmp_path
):
    load_default_executors()
    out = tmp_path / "hooks.txt"
    repository.post_restore_script = HOOK_ENV.replace("{out}", str(out))
    db.commit()
    op = _operation(db, repository)
    monkeypatch.setattr(SERVICE, _fake_service(db, status="failed"))

    await get_executor("restore")(FakeContext(db, op))
    assert _lines(out) == ["post-restore|nas-2026-09-08|/restore/target|failure|"]

    repository.post_restore_script = "exit 1"
    db.commit()
    op2 = _operation(db, repository)
    monkeypatch.setattr(SERVICE, _fake_service(db))

    outcome = await get_executor("restore")(FakeContext(db, op2))

    assert outcome.status == "failed"
    assert "postRestoreHooksFailed" in outcome.error_message


@pytest.mark.asyncio
async def test_agent_repository_runs_its_restore_hooks_on_the_agent(
    db, repository, monkeypatch
):
    load_default_executors()
    agent = AgentMachine(
        name="host", agent_id="agt_host", token_hash="x", token_prefix="x"
    )
    db.add(agent)
    db.flush()
    repository.executor_type = "agent"
    repository.execution_target = "agent"
    repository.agent_machine_id = agent.id
    # an inline script never runs for an agent repository
    repository.pre_restore_script = "exit 9"
    db.commit()
    op = _operation(db, repository)
    seen = []

    async def _agent_hooks(db_, repo, **kw):
        seen.append((kw["hook_type"], kw.get("backup_result"), kw["extra_env"]))
        return AgentHookResult(executed=1)

    monkeypatch.setattr(
        "app.services.restore_hooks.run_agent_repository_hooks", _agent_hooks
    )
    monkeypatch.setattr(SERVICE, _fake_service(db))

    outcome = await get_executor("restore")(FakeContext(db, op))

    env = {
        "BORG_UI_ARCHIVE_NAME": "nas-2026-09-08",
        "BORG_UI_RESTORE_DESTINATION": "/restore/target",
    }
    assert outcome.status == "completed"
    assert seen == [("pre-restore", None, env), ("post-restore", "success", env)]


@pytest.mark.asyncio
async def test_a_cancel_during_pre_restore_hooks_skips_the_restore(
    db, repository, monkeypatch, tmp_path
):
    load_default_executors()
    out = tmp_path / "hooks.txt"
    repository.post_restore_script = HOOK_ENV.replace("{out}", str(out))
    db.commit()
    op = _operation(db, repository)
    calls = []
    monkeypatch.setattr(SERVICE, _fake_service(db, calls=calls))
    ctx = FakeContext(db, op)
    ctx._cancelled = True

    outcome = await get_executor("restore")(ctx)

    assert calls == []
    assert outcome.status == "failed"
    assert db.get(Operation, op.id).status == "cancelled"
    assert _lines(out) == ["post-restore|nas-2026-09-08|/restore/target|failure|"]


@pytest.mark.asyncio
async def test_a_raising_post_restore_hook_keeps_the_pre_restore_verdict(
    db, repository, monkeypatch
):
    load_default_executors()
    repository.pre_restore_script = "exit 3"
    db.commit()
    op = _operation(db, repository)
    monkeypatch.setattr(SERVICE, _fake_service(db))
    real = __import__(
        "app.services.backup_service", fromlist=["backup_service"]
    ).backup_service._execute_hooks

    async def _hooks(*args, **kw):
        if kw["hook_type"] == "post-restore":
            raise RuntimeError("boom")
        return await real(*args, **kw)

    monkeypatch.setattr(
        "app.services.backup_service.backup_service._execute_hooks", _hooks
    )

    outcome = await get_executor("restore")(FakeContext(db, op))

    row = db.get(Operation, op.id)
    assert outcome.status == "failed"
    assert "preRestoreHooksFailed" in row.error_message
    assert "postRestoreHooksAlsoFailed" in row.error_message
    assert row.completed_at is not None


# --- a cancel while the pre-restore hooks run ---------------------------------


@pytest.fixture
def fast_cancel_poll(monkeypatch):
    monkeypatch.setattr(
        "app.services.operations.executors.maintenance._CANCEL_POLL_SECONDS", 0.01
    )


class _Hooks:
    """A stand-in for `_execute_hooks` whose pre-restore hooks run until they
    are cancelled. They leave the session in the middle of a failed write
    then, so that it refuses every statement until it is rolled back."""

    def __init__(self, monkeypatch, ends_in: float = 0.0):
        self.ends_in = ends_in
        self.started = asyncio.Event()
        self.cancellations = 0
        self.ended = False
        self.post_results = []
        monkeypatch.setattr(
            "app.services.backup_service.backup_service._execute_hooks", self._run
        )

    async def _run(self, *, db, hook_type, backup_result, **kwargs):
        if hook_type == "post-restore":
            self.post_results.append(backup_result)
        else:
            self.started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.cancellations += 1
                # what ending the script takes
                await asyncio.sleep(self.ends_in)
                db.add(Operation(kind=None, status=None))
                with pytest.raises(IntegrityError):
                    db.flush()
                self.ended = True
                raise
        return {"scripts_executed": 1, "scripts_failed": 0, "execution_logs": []}


async def _started(db, repository, monkeypatch, hooks):
    load_default_executors()
    op = _operation(db, repository)
    calls = []
    monkeypatch.setattr(SERVICE, _fake_service(db, calls=calls))
    ctx = FakeContext(db, op)
    restore = asyncio.create_task(get_executor("restore")(ctx))
    await asyncio.wait_for(hooks.started.wait(), 5)
    return ctx, op, restore, calls


@pytest.mark.asyncio
async def test_a_cancel_ends_the_running_pre_restore_script(
    db, repository, monkeypatch, tmp_path, notified, fast_cancel_poll
):
    started, done, out = (tmp_path / n for n in ("started", "done", "hooks.txt"))
    repository.pre_restore_script = (
        f"touch {started}; for i in $(seq 200); do sleep 0.1; done; touch {done}"
    )
    repository.post_restore_script = HOOK_ENV.replace("{out}", str(out))
    db.commit()
    load_default_executors()
    op = _operation(db, repository)
    calls = []
    monkeypatch.setattr(SERVICE, _fake_service(db, calls=calls))
    ctx = FakeContext(db, op)
    restore = asyncio.create_task(get_executor("restore")(ctx))
    async with asyncio.timeout(10):
        while not started.exists():
            await asyncio.sleep(0.01)
        ctx._cancelled = True
        await restore

    assert not done.exists()
    assert calls == []
    assert db.get(Operation, op.id).status == "cancelled"
    assert _lines(out) == ["post-restore|nas-2026-09-08|/restore/target|failure|"]
    assert notified == []


@pytest.mark.asyncio
async def test_cancelled_pre_restore_hooks_end_once_and_are_rolled_back(
    db, repository, monkeypatch, fast_cancel_poll
):
    # many polls of the cancel flag pass while the script ends
    hooks = _Hooks(monkeypatch, ends_in=0.1)
    ctx, op, restore, calls = await _started(db, repository, monkeypatch, hooks)

    ctx._cancelled = True
    await asyncio.wait_for(restore, 5)

    assert hooks.cancellations == 1
    assert hooks.ended
    assert calls == []
    assert hooks.post_results == ["failure"]
    assert db.get(Operation, op.id).status == "cancelled"


@pytest.mark.parametrize("user_cancelled_too", [False, True])
@pytest.mark.asyncio
async def test_cancelling_the_restore_task_itself_is_passed_on(
    db, repository, monkeypatch, fast_cancel_poll, user_cancelled_too
):
    hooks = _Hooks(monkeypatch, ends_in=0.1)
    ctx, _op, restore, calls = await _started(db, repository, monkeypatch, hooks)

    if user_cancelled_too:
        ctx._cancelled = True
        async with asyncio.timeout(5):
            while not hooks.cancellations:
                await asyncio.sleep(0.01)
    restore.cancel()
    with pytest.raises(asyncio.CancelledError):
        await restore

    assert calls == []
    assert hooks.post_results == []
