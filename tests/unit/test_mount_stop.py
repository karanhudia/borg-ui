"""How a mount that did not come up ends its Borg, with a real child process.
The timeout itself is a case of tests/borg_ops; here is what that cannot
reach: a cancelled request and a Borg that ignores SIGTERM."""

import asyncio
import os
import signal
import sys
from unittest.mock import MagicMock

import pytest
import pytest_asyncio

from app.database.models import Repository, SystemSettings
from app.services import process_cancel
from app.services.mount_service import MountService

# Stands in for a Borg that holds the lock until SIGTERM has been handled.
RELEASES = """
import pathlib, signal, sys, time
def release(*_):
    time.sleep(0.3)
    pathlib.Path(sys.argv[1], "released").touch()
    sys.exit(0)
signal.signal(signal.SIGTERM, release)
pathlib.Path(sys.argv[1], "ready").touch()
time.sleep(60)
"""
IGNORES = """
import pathlib, signal, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
pathlib.Path(sys.argv[1], "ready").touch()
time.sleep(60)
"""


@pytest_asyncio.fixture
async def start_mount(tmp_path, monkeypatch):
    """Start a mount whose Borg is `script`; return its task, the child and
    the directory of its stderr file once the child is ready."""
    repo = Repository(id=1, name="repo", path="/repository", repository_type="local")
    db = MagicMock()

    def query(model):
        result = MagicMock()
        if model == Repository:
            result.filter.return_value.first.return_value = repo
        elif model == SystemSettings:
            result.first.return_value = SystemSettings(mount_timeout=60)
            result.filter.return_value.all.return_value = []
        return result

    db.query.side_effect = query
    # A MountService sweeps `borg_mount_*` from the temp dir when it is made,
    # also those of a test in another process.
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    monkeypatch.setattr("app.services.mount_service.settings.data_dir", str(tmp_path))
    monkeypatch.setattr("app.services.mount_service.SessionLocal", lambda: db)
    service = MountService()
    spawn = asyncio.create_subprocess_exec
    started = []

    async def start(script):
        async def spawn_script(*args, **kwargs):
            child = await spawn(
                sys.executable, "-c", script, str(tmp_path), stderr=kwargs["stderr"]
            )
            started.append((child, os.path.dirname(kwargs["stderr"].name)))
            return child

        monkeypatch.setattr(
            "app.services.mount_service.asyncio.create_subprocess_exec", spawn_script
        )
        task = asyncio.ensure_future(service.mount_borg_archive(1))

        async def ready():
            while not (tmp_path / "ready").exists():
                await asyncio.sleep(0.01)

        await asyncio.wait_for(ready(), 10)
        return (task, *started[0])

    yield start
    for child, _ in started:
        if child.returncode is None:
            child.kill()
        await asyncio.wait_for(child.wait(), 5)


@pytest.mark.asyncio
async def test_cancelled_mount_lets_borg_release_its_lock(start_mount, tmp_path):
    task, child, temp_root = await start_mount(RELEASES)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 10)
    assert child.returncode == 0
    assert (tmp_path / "released").exists()
    assert not os.path.exists(temp_root)
    assert os.listdir(tmp_path / "mounts") == []


@pytest.mark.asyncio
async def test_borg_that_ignores_sigterm_is_killed(start_mount, monkeypatch):
    monkeypatch.setattr(process_cancel, "_GRACE_SECONDS", 0.3)
    task, child, temp_root = await start_mount(IGNORES)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 10)
    assert child.returncode == -signal.SIGKILL
    assert not os.path.exists(temp_root)


@pytest.mark.asyncio
async def test_second_cancel_skips_neither_the_stop_nor_the_cleanup(
    start_mount, monkeypatch, tmp_path
):
    monkeypatch.setattr(process_cancel, "_GRACE_SECONDS", 0.5)
    task, child, temp_root = await start_mount(IGNORES)
    task.cancel()
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 10)
    assert child.returncode is None  # the stop goes on without the request

    async def cleaned_up():
        while os.path.exists(temp_root):
            await asyncio.sleep(0.01)

    await asyncio.wait_for(cleaned_up(), 5)
    assert child.returncode == -signal.SIGKILL
    assert os.listdir(tmp_path / "mounts") == []
