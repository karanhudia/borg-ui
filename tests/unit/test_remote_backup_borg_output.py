"""A remote backup reads what Borg really prints.

The command the service builds is run by an `ssh` of the test's own, which
prints what `borg create` prints for the flags it was given: with `--json`
one pretty-printed result document on stdout once the archive is written;
with `--progress` its progress on stderr, as text that ends in a carriage
return and never in a newline, or with `--log-json` as one JSON object per
line.

No test depends on how long anything takes: the `ssh` waits for the test
where the test has to see something while Borg runs.
"""

import asyncio
import json
import os
import stat
import sys

import pytest
from sqlalchemy.orm import Session

import app.services.remote_backup_service as remote_module
from app.database.models import Repository, SSHConnection, SSHKey
from app.services.operations.backup_facade import resolve_backup_job
from app.services.remote_backup_service import RemoteBackupService
from tests.utils.off_loop import databases, ended, until
from tests.utils.operations import seed_job_operation

EXPECTED_SIZE = 100_000

_SSH = '''#!{python}
"""ssh, as far as a remote backup can tell: the command for the remote host
comes on stdin, and `borg create` answers it."""
import json, os, shlex, sys, time

# The command comes on stdin, after its length.
length = int(sys.stdin.buffer.readline())
command = shlex.split(sys.stdin.buffer.read(length).decode())
# A Borg that prints text progress whatever it is asked for: a wrapper that
# drops the flag, or anything else on the remote host that prints that way.
log_json = "--log-json" in command and not os.environ.get("FAKE_BORG_TEXT_ONLY")
updates = int(os.environ["FAKE_BORG_UPDATES"])
release = os.environ.get("FAKE_BORG_WAITS_FOR")


def progress(files):
    if log_json:
        line = json.dumps(
            {{
                "original_size": files * 1000,
                "compressed_size": files * 500,
                "deduplicated_size": files * 250,
                "nfiles": files,
                "path": f"data/file-{{files}}",
                "time": time.time(),
                "type": "archive_progress",
                "finished": False,
            }}
        ) + "\\n"
    else:
        line = (
            f"{{files}} kB O {{files}} kB C {{files}} kB D {{files}} N data/file-{{files}}"
        ).ljust(80)[:80] + "\\r"
    sys.stderr.write(line)
    sys.stderr.flush()


# Borg reports progress only when it is asked to.
reports = updates if "--progress" in command else 0
for files in range(1, reports + 1):
    progress(files)
if log_json and reports:
    sys.stderr.write(json.dumps({{"type": "archive_progress", "finished": True}}) + "\\n")
    sys.stderr.flush()
while release and not os.path.exists(release):
    time.sleep(0.01)
if "--json" in command:
    print(
        json.dumps(
            {{
                "archive": {{
                    "name": "host-2026-01-01T00:00:00",
                    "stats": {{
                        "original_size": updates * 1000,
                        "compressed_size": updates * 500,
                        "deduplicated_size": updates * 250,
                        "nfiles": updates,
                    }},
                }}
            }},
            indent=4,
        )
    )
'''


@pytest.fixture
def database(tmp_path):
    yield from databases("sqlite", tmp_path)


def _job(database, job_id: int) -> dict:
    """The backup as another connection sees it."""
    with Session(database.side) as session:
        job = resolve_backup_job(session, job_id)
        return {"nfiles": job.nfiles, "original_size": job.original_size}


class RemoteBackup:
    """The command a remote backup builds, run by the real service through
    the test's `ssh`."""

    def __init__(self, database, tmp_path, monkeypatch) -> None:
        self.database = database
        self.tmp_path = tmp_path
        self.monkeypatch = monkeypatch
        self.service = RemoteBackupService()
        self.release = tmp_path / "borg-may-end"
        self.session = None
        self.task = None

    async def start(self, *, updates: int, waits: bool = False, text: bool = False):
        self.monkeypatch.setenv("FAKE_BORG_UPDATES", str(updates))
        if text:
            self.monkeypatch.setenv("FAKE_BORG_TEXT_ONLY", "1")
        if waits:
            self.monkeypatch.setenv("FAKE_BORG_WAITS_FOR", str(self.release))
        with self.database.sessions() as session:
            key = SSHKey(name="key", public_key="ssh-ed25519 AAAA", private_key="x")
            session.add(key)
            session.flush()
            connection = SSHConnection(
                host="backup-source", username="user", ssh_key_id=key.id
            )
            repository = Repository(
                name="repo",
                path="/repos/remote",
                encryption="none",
                repository_type="ssh",
                compression="lz4",
            )
            session.add_all([connection, repository])
            session.flush()
            repository.connection_id = connection.id
            connection_id, repository_id = connection.id, repository.id
            job_id = seed_job_operation(
                session,
                "backup",
                repository="/repos/remote",
                status="running",
                total_expected_size=EXPECTED_SIZE,
            ).id
            session.commit()
        self.session = self.database.sessions()
        connection = self.session.get(SSHConnection, connection_id)
        command = await self.service._build_remote_command(
            repository=self.session.get(Repository, repository_id),
            source_ssh_connection=connection,
            archive_name="{hostname}-{now}",
            source_paths=["/data"],
            exclude_patterns=[],
        )
        self.task = asyncio.ensure_future(
            self.service._execute_ssh_command(connection, command, job_id, self.session)
        )
        return job_id, self.task

    async def end(self) -> None:
        self.release.touch()
        if self.task is not None:
            await asyncio.gather(self.task, return_exceptions=True)
        if self.session is not None:
            self.session.close()


@pytest.fixture
async def backup(database, tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    ssh = bin_dir / "ssh"
    ssh.write_text(_SSH.format(python=sys.executable))
    ssh.chmod(ssh.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    key_file = tmp_path / "key"

    def key_to_file(ssh_key):
        key_file.write_text("key")
        return str(key_file)

    monkeypatch.setattr(remote_module, "write_ssh_key_to_tempfile", key_to_file)
    monkeypatch.setattr(remote_module, "host_key_ssh_opts", lambda *args: [])
    monkeypatch.setattr(remote_module, "SessionLocal", database.sessions)
    backup = RemoteBackup(database, tmp_path, monkeypatch)
    try:
        yield backup
    finally:
        await backup.end()


@pytest.mark.unit
async def test_progress_is_recorded_while_borg_runs(database, backup):
    """Borg has reported three files and is still running: the job has them."""
    job_id, task = await backup.start(updates=3, waits=True)

    await until(
        lambda: _job(database, job_id)["nfiles"] == 3 or task.done(),
        "the progress Borg printed is on the job while Borg runs",
    )
    assert not task.done(), task.result()
    assert _job(database, job_id) == {"nfiles": 3, "original_size": 3000}

    backup.release.touch()
    result = await ended(task, "the backup ends")
    assert result["success"] is True, result["error"]
    assert json.loads(result["stdout"])["archive"]["name"] == "host-2026-01-01T00:00:00"


@pytest.mark.unit
async def test_progress_reports_are_not_kept_in_the_output(database, backup):
    """A thousand progress reports: the job has the last of them, and none
    is in the output the backup stores."""
    job_id, task = await backup.start(updates=1000)

    result = await ended(task, "the backup ends")

    assert result["error"] is None
    assert result["success"] is True
    assert result["stderr"] == ""
    assert _job(database, job_id) == {"nfiles": 1000, "original_size": 1_000_000}


@pytest.mark.unit
async def test_long_progress_output_does_not_fail_the_backup(database, backup):
    """A thousand updates of text progress are 80 KiB without a newline,
    more than `readline()` takes. The backup ends well, and of the progress
    its output keeps the final state."""
    job_id, task = await backup.start(updates=1000, text=True)

    result = await ended(task, "the backup ends")

    assert result["error"] is None
    assert result["success"] is True
    assert json.loads(result["stdout"])["archive"]["stats"]["nfiles"] == 1000
    assert result["stderr"] == "1000 kB O 1000 kB C 1000 kB D 1000 N data/file-1000"
