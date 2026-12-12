"""Ending the local ssh of a remote backup ends the command on the remote host.

The test's `ssh` does what sshd does for a command without a PTY: it runs the
command with a shell in a session of its own and relays the channel through
pipes. When the local ssh ends, those pipes close and nothing signals the
remote command, which is what a real remote host does.
"""

import asyncio
import os
import stat
import subprocess
import sys

import pytest

import app.services.remote_backup_service as remote_module
from app.database.models import SSHConnection, SSHKey
from app.services.remote_backup_service import RemoteBackupService
from tests.utils.off_loop import databases, ended, until
from tests.utils.operations import seed_job_operation

_SSH = """#!{python}
import os, subprocess, sys, threading

remote = subprocess.Popen(
    ["/bin/sh", "-c", sys.argv[-1]],
    stdin=subprocess.PIPE,
    stdout=subprocess.PIPE,
    stderr=subprocess.PIPE,
    start_new_session=True,
)


def relay(source, target):
    while chunk := os.read(source, 65536):
        os.write(target, chunk)


def channel_input():
    relay(0, remote.stdin.fileno())
    remote.stdin.close()


threading.Thread(target=channel_input, daemon=True).start()
outputs = [
    threading.Thread(target=relay, args=(remote.stdout.fileno(), 1)),
    threading.Thread(target=relay, args=(remote.stderr.fileno(), 2)),
]
for output in outputs:
    output.start()
code = remote.wait()
for output in outputs:
    output.join()
sys.exit(code)
"""


def _running(pid: int) -> bool:
    status = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True
    ).stdout.strip()
    return bool(status) and not status.startswith("Z")


@pytest.fixture
def database(tmp_path):
    yield from databases("sqlite", tmp_path)


@pytest.fixture
def remote(database, tmp_path, monkeypatch):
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

    with database.sessions() as session:
        key = SSHKey(name="key", public_key="ssh-ed25519 AAAA", private_key="x")
        session.add(key)
        session.flush()
        connection = SSHConnection(
            host="backup-source", username="user", ssh_key_id=key.id
        )
        session.add(connection)
        job_id = seed_job_operation(
            session, "backup", repository="/repos/remote", status="running"
        ).id
        session.commit()
        connection_id = connection.id

    session = database.sessions()
    try:
        yield (
            RemoteBackupService(),
            session.get(SSHConnection, connection_id),
            job_id,
            session,
        )
    finally:
        session.close()


_BORG = """#!{python}
# Quiet like a Borg blocked on a slow read: no output that could fail. Like
# Borg it handles SIGHUP itself, whatever it was started with.
import os, signal, sys, time

signal.signal(signal.SIGHUP, lambda *args: sys.exit(129))
with open({pid_file!r}, "w") as pid_file:
    pid_file.write(str(os.getpid()))
while True:
    time.sleep(0.1)
"""

# A wrapper as the connection's Borg binary path: it undoes after Borg what
# it did before (pausing containers, for example).
_WRAPPER = """#!/bin/sh
"$@"
echo "resumed $?" > {state}
"""


@pytest.mark.unit
@pytest.mark.parametrize("wrapped", [False, True])
async def test_cancel_ends_a_quiet_remote_borg(remote, tmp_path, wrapped):
    service, connection, job_id, session = remote
    pid_file = tmp_path / "borg.pid"
    state = tmp_path / "wrapper.state"
    borg = tmp_path / "borg"
    borg.write_text(_BORG.format(python=sys.executable, pid_file=str(pid_file)))
    wrapper = tmp_path / "borg-wrapper"
    wrapper.write_text(_WRAPPER.format(state=state))
    for script in (borg, wrapper):
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
    command = f"{wrapper} {borg}" if wrapped else str(borg)
    task = asyncio.ensure_future(
        service._execute_ssh_command(connection, command, job_id, session)
    )
    pid = None
    try:
        await until(
            lambda: pid_file.exists() and pid_file.read_text().strip(),
            "the remote Borg started",
        )
        pid = int(pid_file.read_text())

        assert await service.cancel_remote_backup(job_id)
        await ended(task, "the backup ended after the cancel")

        await until(lambda: not _running(pid), "the remote Borg ended")
        if wrapped:
            await until(state.exists, "the wrapper went on after Borg")
            assert state.read_text().strip() == "resumed 129"
    finally:
        if pid is not None and _running(pid):
            os.kill(pid, 9)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("dd", "command"),
    [
        ("exit 1", "echo ran"),
        # The connection lost while the command arrives: only a part of it,
        # here one that ends in a "." as the whole command does.
        ("head -c 4", "echo ran"),
        ("head -c 12", "echo /data/. /important"),
    ],
)
async def test_a_command_that_cannot_be_read_fails(remote, tmp_path, dd, command):
    service, connection, job_id, session = remote
    fake_dd = tmp_path / "bin" / "dd"
    fake_dd.write_text(f"#!/bin/sh\n{dd}\n")
    fake_dd.chmod(fake_dd.stat().st_mode | stat.S_IXUSR)

    result = await service._execute_ssh_command(connection, command, job_id, session)

    # Not an empty or shortened command that ends well.
    assert result["returncode"] == 2
    assert result["stdout"] == ""
    assert "Could not read the remote command" in result["stderr"]


@pytest.mark.unit
@pytest.mark.parametrize(
    "command",
    [
        # The command's own status, passed on by the wrapper.
        "sh -c 'echo out; echo err >&2; exit 3'",
        # A command that leaves the wrapper's shell itself.
        "echo out; echo err >&2; exit 3",
    ],
)
async def test_remote_output_and_exit_code_are_kept(remote, command):
    service, connection, job_id, session = remote

    result = await service._execute_ssh_command(connection, command, job_id, session)

    assert result["returncode"] == 3
    assert result["stdout"] == "out"
    assert "err" in result["stderr"]


@pytest.mark.unit
async def test_the_command_stays_out_of_the_remote_process_list(remote, monkeypatch):
    service, connection, job_id, session = remote
    started = []
    spawn = remote_module.asyncio.create_subprocess_exec

    async def recorded(*argv, **kwargs):
        started.append(argv)
        return await spawn(*argv, **kwargs)

    monkeypatch.setattr(remote_module.asyncio, "create_subprocess_exec", recorded)

    result = await service._execute_ssh_command(
        connection,
        "BORG_PASSPHRASE=s3cr3t sh -c 'echo \"$BORG_PASSPHRASE\"'",
        job_id,
        session,
    )

    # The remote host shows ssh's command line to every user.
    assert not any("s3cr3t" in part for part in started[0])
    assert result["stdout"] == "s3cr3t"
    # A terminal from the ssh config would echo or alter what arrives on stdin.
    assert "-T" in started[0][: started[0].index("--")]


@pytest.mark.unit
async def test_a_shell_read_timeout_does_not_end_the_command(remote, monkeypatch):
    service, connection, job_id, session = remote
    # Set by hardened shell profiles; ends a shell `read` after that long.
    monkeypatch.setenv("TMOUT", "1")

    result = await service._execute_ssh_command(
        connection, "sleep 2; echo out", job_id, session
    )

    assert result["returncode"] == 0
    assert result["stdout"] == "out"


@pytest.mark.unit
@pytest.mark.parametrize(
    "text",
    [
        # A quoted argument may hold a newline, a source path for one.
        "first\nsecond",
        # Its length is counted in bytes.
        "grüße",
    ],
)
async def test_a_command_runs_whole(remote, text):
    service, connection, job_id, session = remote

    result = await service._execute_ssh_command(
        connection, f"printf '%s' '{text}'", job_id, session
    )

    assert result["returncode"] == 0
    assert result["stdout"] == text


@pytest.mark.unit
async def test_a_cancel_holds_when_the_command_ended_meanwhile(remote):
    service, connection, job_id, session = remote

    class Ending:
        returncode = None

        def terminate(self):
            self.returncode = -15

        async def wait(self):
            # The command saw ssh end and stopped tracking it first.
            service.running_processes.pop(job_id, None)
            return self.returncode

    service.running_processes[job_id] = Ending()

    assert await service.cancel_remote_backup(job_id)
