"""A backup cancelled while its pre-backup hooks run.

`cancel_backup` ends the hooks, the backup returns without starting Borg, and
the post-backup hooks run once, as on every way out after a pre-backup hook.
"""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from tests.unit import test_backup_post_hooks_on_early_exit as early_exit
from tests.unit.test_backup_post_hooks_on_early_exit import (
    POST_OK,
    PRE_OK,
    _job,
    _post_calls,
    _repo,
    _run,
)

service = early_exit.service  # the fixture


class _Hooks:
    """A stand-in for `_execute_hooks` whose hooks of one type run until
    they are released or cancelled."""

    def __init__(self, waiting: str, ends_in: float = 0.0):
        self.waiting = waiting
        self.ends_in = ends_in
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.cancellations = 0
        self.ended = False
        self.call = AsyncMock(side_effect=self._execute_hooks)

    async def _execute_hooks(self, **kwargs):
        pre = kwargs["hook_type"] == "pre-backup"
        if kwargs["hook_type"] != self.waiting:
            return PRE_OK if pre else POST_OK
        self.started.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancellations += 1
            # what ending the script takes
            await asyncio.sleep(self.ends_in)
            self.ended = True
            raise
        return PRE_OK if pre else POST_OK


async def _start(service, job, repo, hooks: _Hooks, *patches):
    borg = AsyncMock()
    backup = asyncio.ensure_future(
        _run(
            service,
            job,
            repo,
            hooks.call,
            patch("asyncio.create_subprocess_exec", borg),
            *patches,
        )
    )
    try:
        await asyncio.wait_for(hooks.started.wait(), 5)
    except BaseException:
        await _stop(backup)
        raise
    return backup, borg


async def _stop(backup) -> None:
    backup.cancel()
    await asyncio.gather(backup, return_exceptions=True)


@pytest.mark.asyncio
async def test_cancel_ends_the_pre_hooks_and_the_backup(service, tmp_path):
    job = _job(id=11, status="running", error_message=None)
    hooks = _Hooks("pre-backup")
    backup, borg = await _start(service, job, _repo(str(tmp_path)), hooks)
    try:
        assert await service.cancel_backup(job.id) is True
        # what the cancel route writes once the service has answered
        job.status = "cancelled"
        notifications = await asyncio.wait_for(backup, 5)
    finally:
        await _stop(backup)

    assert hooks.ended
    borg.assert_not_awaited()
    assert job.status == "cancelled"
    notifications.send_backup_failure.assert_not_awaited()
    calls = _post_calls(hooks.call)
    assert len(calls) == 1
    assert calls[0].kwargs["backup_result"] == "failure"
    assert "post: started the database" in job.logs
    assert service.pre_hook_tasks == {}
    assert service.cancelled_pre_hooks == set()


@pytest.mark.asyncio
async def test_a_second_cancel_does_not_cut_the_end_of_the_hooks_short(
    service, tmp_path
):
    job = _job(id=12, status="running", error_message=None)
    hooks = _Hooks("pre-backup", ends_in=0.05)
    backup, _ = await _start(service, job, _repo(str(tmp_path)), hooks)
    try:
        assert await service.cancel_backup(job.id) is True
        await asyncio.sleep(0)
        assert await service.cancel_backup(job.id) is True
        job.status = "cancelled"
        await asyncio.wait_for(backup, 5)
    finally:
        await _stop(backup)

    assert hooks.cancellations == 1
    assert hooks.ended


@pytest.mark.asyncio
async def test_cancel_does_not_stop_post_hooks(service, tmp_path):
    # the missing source path ends the backup after its pre-backup hooks
    job = _job(id=13, status="running", error_message=None)
    hooks = _Hooks("post-backup")
    backup, _ = await _start(service, job, _repo(str(tmp_path / "gone")), hooks)
    try:
        assert await service.cancel_backup(job.id) is False
        await asyncio.sleep(0)
        assert not backup.done()
        hooks.release.set()
        await asyncio.wait_for(backup, 5)
    finally:
        await _stop(backup)

    assert hooks.cancellations == 0
    assert "post: started the database" in job.logs


@pytest.mark.asyncio
async def test_cancelling_the_backup_task_itself_is_passed_on(service, tmp_path):
    job = _job(id=14, status="running", error_message=None)
    hooks = _Hooks("pre-backup")
    backup, borg = await _start(service, job, _repo(str(tmp_path)), hooks)

    backup.cancel()
    with pytest.raises(asyncio.CancelledError):
        await backup

    assert hooks.ended
    borg.assert_not_awaited()
    assert _post_calls(hooks.call) == []
    assert service.pre_hook_tasks == {}


@pytest.mark.asyncio
async def test_a_cancelled_backup_task_is_not_taken_for_a_hook_cancel(
    service, tmp_path
):
    job = _job(id=15, status="running", error_message=None)
    hooks = _Hooks("pre-backup")
    backup, _ = await _start(service, job, _repo(str(tmp_path)), hooks)

    assert await service.cancel_backup(job.id) is True
    backup.cancel()
    with pytest.raises(asyncio.CancelledError):
        await backup

    assert _post_calls(hooks.call) == []
    assert service.cancelled_pre_hooks == set()
