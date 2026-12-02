"""A cancelled repository operation ends its process on the agent even while
the process prints nothing (agent 0.1.7, `jobs.cancel`)."""

import base64
import os
import subprocess
import sys
import threading
import time

import pytest

from agent.borg_ui_agent import backup, cancel, repository_ops
from agent.borg_ui_agent.backup import execute_backup_create_job
from agent.borg_ui_agent.repository_ops import (
    RepositoryOperationPayload,
    _execute_restore_operation,
    _execute_short_repository_operation,
    _execute_streaming_repository_operation,
    _run_cancellable,
    execute_repository_operation_job,
)
from agent.borg_ui_agent.runtime import get_capabilities

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(os.name != "posix", reason="process groups are POSIX"),
]

# Long enough that a test only passes when the cancel ended it.
SILENT = [sys.executable, "-c", "import time; time.sleep(30)"]


class RecordingClient:
    def __init__(self):
        self.calls: list[tuple] = []
        self.failure_reports: list[dict] = []

    def send_log(self, job_id, *, sequence, stream, message):
        self.calls.append(("log", stream, message))

    def send_progress(self, job_id, progress):
        self.calls.append(("progress", progress))

    def complete_job(self, job_id, *, result):
        self.calls.append(("complete", result))

    def fail_job(self, job_id, *, error_message, return_code=None, **report):
        self.calls.append(("fail", error_message))
        self.failure_reports.append(report)

    def cancel_job(self, job_id):
        self.calls.append(("cancel", job_id))

    def kinds(self) -> list[str]:
        return [call[0] for call in self.calls]


def _payload(job_kind, operation=None):
    return RepositoryOperationPayload.from_job_payload(
        {
            "schema_version": 1,
            "job_kind": job_kind,
            "repository": {"path": "/agent/repo", "borg_version": 1},
            "operation": operation,
        }
    )


def _cancel_after(seconds):
    requested_at = time.monotonic() + seconds
    return lambda: time.monotonic() >= requested_at


def test_capability_is_advertised():
    assert "jobs.cancel" in get_capabilities()


def test_streaming_operation_is_cancelled_while_silent():
    client = RecordingClient()
    started = time.monotonic()

    result = _execute_streaming_repository_operation(
        7,
        _payload("repository.check"),
        client,
        SILENT,
        dict(os.environ),
        initial_sequence=1,
        should_cancel=_cancel_after(0.2),
    )

    assert result.status == "canceled"
    assert time.monotonic() - started < 10
    assert client.kinds() == ["cancel"]


def test_streaming_operation_without_a_cancel_runs_to_its_end():
    client = RecordingClient()

    result = _execute_streaming_repository_operation(
        7,
        _payload("repository.prune"),
        client,
        [sys.executable, "-c", "import time; time.sleep(1.2); print('done')"],
        dict(os.environ),
        initial_sequence=1,
        should_cancel=lambda: False,
    )

    assert result.status == "completed"
    assert ("log", "stdout", "done") in client.calls
    assert "cancel" not in client.kinds()


def test_a_failing_cancel_check_is_not_a_cancel():
    """The polling runtime's check is a heartbeat; an unreachable server
    must not end the operation."""

    def unreachable():
        raise ConnectionError("server down")

    client = RecordingClient()

    result = _execute_streaming_repository_operation(
        7,
        _payload("repository.compact"),
        client,
        [sys.executable, "-c", "import time; time.sleep(1.2)"],
        dict(os.environ),
        initial_sequence=1,
        should_cancel=unreachable,
    )

    assert result.status == "completed"


def test_restore_is_cancelled_while_silent(tmp_path):
    client = RecordingClient()
    started = time.monotonic()

    result = _execute_restore_operation(
        8,
        _payload(
            "repository.restore",
            {"archive": "a", "paths": [], "target": {"type": "temp"}},
        ),
        client,
        SILENT,
        dict(os.environ),
        initial_sequence=1,
        should_cancel=_cancel_after(0.2),
    )

    assert result.status == "canceled"
    assert time.monotonic() - started < 10
    assert client.kinds() == ["cancel"]


def test_delete_archive_is_cancelled():
    client = RecordingClient()
    started = time.monotonic()

    result = _execute_short_repository_operation(
        9,
        _payload("repository.delete_archive", {"archive": "a"}),
        client,
        SILENT,
        dict(os.environ),
        should_cancel=_cancel_after(0.2),
    )

    assert result.status == "canceled"
    assert time.monotonic() - started < 10
    assert client.kinds() == ["cancel"]


def test_delete_archive_without_a_cancel_reports_its_output():
    client = RecordingClient()

    result = _execute_short_repository_operation(
        9,
        _payload("repository.delete_archive", {"archive": "a"}),
        client,
        [sys.executable, "-c", "print('{\"ok\": true}')"],
        dict(os.environ),
        should_cancel=lambda: False,
    )

    assert result.status == "completed"
    complete = [call for call in client.calls if call[0] == "complete"]
    assert complete[0][1]["data"] == {"ok": True}


# Ends half a second after its SIGTERM, as Borg does while it lets go of
# the repository lock.
SLOW_TO_END = [
    sys.executable,
    "-c",
    "import signal, sys, time\n"
    "def end(*args):\n"
    "    time.sleep(0.5)\n"
    "    sys.exit(143)\n"
    "signal.signal(signal.SIGTERM, end)\n"
    "time.sleep(30)\n",
]


class ArtifactClient(RecordingClient):
    def upload_artifact(self, job_id, data):
        while data.read(65536):
            pass
        return {"accepted": True}


@pytest.mark.parametrize(
    "client_class,job_kind,operation",
    [
        (
            ArtifactClient,
            "repository.extract_archive_file",
            {"archive": "a", "file_path": "f", "delivery": "artifact"},
        ),
        (
            ArtifactClient,
            "repository.export_archive_tar",
            {"archive": "a", "directory_path": "d", "delivery": "artifact"},
        ),
        (
            ArtifactClient,
            "repository.diff",
            {"archive": "daily-2", "predecessor": "daily-1"},
        ),
        # the base64 answer of a transport without artifact uploads
        (
            RecordingClient,
            "repository.extract_archive_file",
            {"archive": "a", "file_path": "f"},
        ),
    ],
)
def test_a_streamed_artifact_job_reports_its_cancel_once_borg_ended(
    monkeypatch, client_class, job_kind, operation
):
    """The session leaves the cancel report of these kinds to the worker,
    which sends it only once Borg has ended: the server hands the
    repository to other work on that report."""
    started = []
    real_popen = subprocess.Popen

    class RecordingPopen(real_popen):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            started.append(self)

    monkeypatch.setattr(repository_ops.subprocess, "Popen", RecordingPopen)
    monkeypatch.setattr(
        RepositoryOperationPayload, "build_command", lambda self: SLOW_TO_END
    )

    class Client(client_class):
        def cancel_job(self, job_id):
            self.calls.append(("cancel", started[0].poll() is not None))

    client = Client()

    result = execute_repository_operation_job(
        {
            "id": 14,
            "payload": {
                "schema_version": 1,
                "job_kind": job_kind,
                "repository": {"path": "/agent/repo", "borg_version": 1},
                "operation": operation,
            },
        },
        client,
        should_cancel=_cancel_after(0.3),
    )

    assert result.status == "canceled"
    assert client.calls[-1] == ("cancel", True)
    assert not {"complete", "fail"} & set(client.kinds())


def test_a_cancelled_stream_kills_a_child_that_holds_only_stderr(monkeypatch):
    """Borg ends on SIGTERM, a child that ignores it keeps only stderr open:
    the worker reads stderr to its end, so the group kill must still come
    or the cancel is never reported."""
    monkeypatch.setattr(cancel, "KILL_GROUP_AFTER_SECONDS", 0.5)
    wrapper = (
        "import subprocess, time; "
        "subprocess.Popen(['sh', '-c', 'trap \"\" TERM; exec sleep 30'], "
        "stdout=subprocess.DEVNULL); "
        "time.sleep(30)"
    )
    monkeypatch.setattr(
        RepositoryOperationPayload,
        "build_command",
        lambda self: [sys.executable, "-c", wrapper],
    )
    client = ArtifactClient()
    started = time.monotonic()

    result = execute_repository_operation_job(
        {
            "id": 16,
            "payload": {
                "schema_version": 1,
                "job_kind": "repository.diff",
                "repository": {"path": "/agent/repo", "borg_version": 1},
                "operation": {"archive": "daily-2", "predecessor": "daily-1"},
            },
        },
        client,
        should_cancel=_cancel_after(0.3),
    )

    assert result.status == "canceled"
    assert time.monotonic() - started < 15
    assert ("cancel", 16) in client.calls


# A stand-in for Borg that starts a child which ignores SIGTERM, and once
# the child does, writes a line to stderr and `ready` to stdout.
_BORG_WITH_A_DEAF_CHILD = """
import os, subprocess, sys, time
ready, started = os.pipe()
subprocess.Popen(
    [
        "sh",
        "-c",
        f'trap "" TERM; echo >&{started}; exec sleep 30 {started}>&- DROPPED',
    ],
    pass_fds=(started,),
)
os.close(started)
os.read(ready, 1)
print("borg said so", file=sys.stderr, flush=True)
print("ready\\n" * LINES, end="", flush=True)
time.sleep(30)
"""


def _borg_with_a_deaf_child(child_keeps, lines=1):
    """The child keeps one of Borg's pipes, `child_keeps`; Borg writes
    `ready` to stdout `lines` times."""
    dropped = {"stderr": ">/dev/null", "stdout": "2>/dev/null"}[child_keeps]
    return [
        sys.executable,
        "-c",
        _BORG_WITH_A_DEAF_CHILD.replace("DROPPED", dropped).replace(
            "LINES", str(lines)
        ),
    ]


def _diff_job(job_id, **operation):
    return {
        "id": job_id,
        "payload": {
            "schema_version": 1,
            "job_kind": "repository.diff",
            "repository": {"path": "/agent/repo", "borg_version": 1},
            "operation": {"archive": "daily-2", "predecessor": "daily-1", **operation},
        },
    }


def _read_until_ready(data):
    seen = b""
    while b"ready" not in seen:
        chunk = data.read(65536)
        if not chunk:
            break
        seen += chunk


@pytest.mark.parametrize("child_keeps", ["stderr", "stdout"])
def test_a_stream_ended_by_its_deadline_kills_a_child_that_holds_a_pipe(
    monkeypatch, child_keeps
):
    """No cancel poller follows the watchdog's SIGTERM: the group kill must
    come from the watchdog, or the worker reads the child's pipe for as
    long as the child lives and the job never gets its failure."""
    monkeypatch.setattr(cancel, "KILL_GROUP_AFTER_SECONDS", 0.5)
    monkeypatch.setattr(
        RepositoryOperationPayload,
        "build_command",
        lambda self: _borg_with_a_deaf_child(child_keeps),
    )
    client = ArtifactClient()
    started = time.monotonic()

    result = execute_repository_operation_job(
        _diff_job(17, timeout_seconds=1.5), client, should_cancel=lambda: False
    )

    assert time.monotonic() - started < 15
    assert result.status == "failed"
    assert "stopped by the watchdog" in result.message
    assert client.kinds()[-1] == "fail"
    assert client.failure_reports[-1]["stderr_tail"] == "borg said so"


class BrokenUploadClient(RecordingClient):
    def upload_artifact(self, job_id, data):
        _read_until_ready(data)
        raise RuntimeError("connection reset")


class RefusingClient(RecordingClient):
    def upload_artifact(self, job_id, data):
        _read_until_ready(data)
        return {"accepted": False}


@pytest.mark.parametrize(
    "client_class,expected",
    [
        (BrokenUploadClient, "artifact upload failed: connection reset"),
        (RefusingClient, "artifact not delivered"),
    ],
)
def test_a_stream_ended_for_its_upload_kills_a_child_that_holds_stderr(
    monkeypatch, client_class, expected
):
    """The worker ends Borg itself when the upload broke or the server took
    no delivery; a child that ignored that SIGTERM must not hold the
    failure report, which carries what Borg wrote to stderr."""
    monkeypatch.setattr(cancel, "KILL_GROUP_AFTER_SECONDS", 0.5)
    monkeypatch.setattr(
        RepositoryOperationPayload,
        "build_command",
        lambda self: _borg_with_a_deaf_child("stderr"),
    )
    client = client_class()
    started = time.monotonic()

    result = execute_repository_operation_job(
        _diff_job(18), client, should_cancel=lambda: False
    )

    assert time.monotonic() - started < 15
    assert result.status == "failed"
    assert expected in result.message
    assert client.kinds()[-1] == "fail"
    assert client.failure_reports[-1]["stderr_tail"] == "borg said so"


def test_a_listing_ended_at_its_line_limit_kills_a_child_that_holds_stderr(
    monkeypatch,
):
    """The worker ends Borg itself once the listing is over its limit, and
    then reads stderr to its end; a child that ignored that SIGTERM must
    not hold the report."""
    monkeypatch.setattr(cancel, "KILL_GROUP_AFTER_SECONDS", 0.5)
    monkeypatch.setattr(
        RepositoryOperationPayload,
        "build_command",
        lambda self: _borg_with_a_deaf_child("stderr", lines=2),
    )
    client = RecordingClient()
    started = time.monotonic()

    result = execute_repository_operation_job(
        {
            "id": 19,
            "payload": {
                "schema_version": 1,
                "job_kind": "repository.list_archive_contents",
                "repository": {"path": "/agent/repo", "borg_version": 1},
                "operation": {"archive": "daily-1", "max_lines": 1},
            },
        },
        client,
        should_cancel=lambda: False,
    )

    assert time.monotonic() - started < 15
    assert result.status == "completed"
    assert "exceeded max line count" in result.message
    kind, report = client.calls[-1]
    assert kind == "complete"
    assert report["line_count_exceeded"] is True
    assert report["stderr"] == "borg said so\n"


def test_a_base64_extract_without_a_cancel_returns_its_bytes(monkeypatch):
    monkeypatch.setattr(
        RepositoryOperationPayload,
        "build_command",
        lambda self: [
            sys.executable,
            "-c",
            "import sys; sys.stdout.buffer.write(bytes([0, 255, 10]))",
        ],
    )
    client = RecordingClient()

    result = execute_repository_operation_job(
        {
            "id": 15,
            "payload": {
                "schema_version": 1,
                "job_kind": "repository.extract_archive_file",
                "repository": {"path": "/agent/repo", "borg_version": 1},
                "operation": {"archive": "a", "file_path": "f"},
            },
        },
        client,
        should_cancel=lambda: False,
    )

    assert result.status == "completed"
    complete = [call for call in client.calls if call[0] == "complete"]
    assert complete[0][1]["content_base64"] == base64.b64encode(
        bytes([0, 255, 10])
    ).decode("ascii")


def test_cancellable_run_keeps_the_timeout():
    started = time.monotonic()

    with pytest.raises(subprocess.TimeoutExpired):
        _run_cancellable(SILENT, dict(os.environ), lambda: False, timeout=0.5)

    assert time.monotonic() - started < 15


def test_only_delete_archive_takes_the_cancellable_short_path(monkeypatch):
    seen: dict[str, object] = {}

    def fake_short(job_id, payload, client, cmd, env, *, should_cancel=None):
        seen[payload.job_kind] = should_cancel
        return repository_ops.RepositoryOperationResult(
            job_id=job_id, status="completed"
        )

    monkeypatch.setattr(
        repository_ops, "_execute_short_repository_operation", fake_short
    )
    check = threading.Event().is_set

    for job_kind, operation in (
        ("repository.delete_archive", {"archive": "a"}),
        ("repository.info", None),
    ):
        execute_repository_operation_job(
            {
                "id": 1,
                "payload": {
                    "schema_version": 1,
                    "job_kind": job_kind,
                    "repository": {"path": "/agent/repo", "borg_version": 1},
                    "operation": operation,
                },
            },
            RecordingClient(),
            should_cancel=check,
        )

    assert seen == {"repository.delete_archive": check, "repository.info": None}


def test_a_job_cancelled_before_it_starts_runs_nothing(monkeypatch):
    """A fast archive delete would be done before the first poll."""

    def no_process(*args, **kwargs):
        raise AssertionError("no process may start")

    monkeypatch.setattr(repository_ops.subprocess, "Popen", no_process)
    monkeypatch.setattr(repository_ops.subprocess, "run", no_process)
    client = RecordingClient()

    result = execute_repository_operation_job(
        {
            "id": 10,
            "payload": {
                "schema_version": 1,
                "job_kind": "repository.delete_archive",
                "repository": {"path": "/agent/repo", "borg_version": 1},
                "operation": {"archive": "a"},
            },
        },
        client,
        should_cancel=lambda: True,
    )

    assert result.status == "canceled"
    assert client.kinds() == ["log", "cancel"]


def _backup_job(job_id):
    return {
        "id": job_id,
        "payload": {
            "job_kind": "backup.create",
            "repository_path": "/repo",
            "archive_name": "archive",
            "source_paths": ["/src"],
        },
    }


def test_a_silent_backup_is_cancelled(monkeypatch):
    """borg create waiting on a lock or a stalled store prints nothing; the
    cancel must reach it all the same."""
    monkeypatch.setattr(
        backup.BackupCreatePayload, "build_command", lambda self: SILENT
    )
    client = RecordingClient()
    started = time.monotonic()

    result = execute_backup_create_job(
        _backup_job(11), client, should_cancel=_cancel_after(0.2)
    )

    assert result.status == "canceled"
    assert time.monotonic() - started < 10
    assert ("cancel", 11) in client.calls


def test_a_backup_cancelled_while_silent_kills_a_child_that_holds_stdout(
    monkeypatch,
):
    """Borg ends on SIGTERM, a child that ignores it keeps only stdout
    open: the worker reads stdout to its end for the result document, so
    the poller's group kill must still come or the cancel is never
    reported."""
    monkeypatch.setattr(cancel, "KILL_GROUP_AFTER_SECONDS", 0.5)
    monkeypatch.setattr(
        backup.BackupCreatePayload,
        "build_command",
        lambda self: _borg_with_a_deaf_child("stdout"),
    )
    client = RecordingClient()
    started = time.monotonic()

    result = execute_backup_create_job(
        _backup_job(21), client, should_cancel=_cancel_after(1.0)
    )

    assert time.monotonic() - started < 15
    assert result.status == "canceled"
    assert ("cancel", 21) in client.calls


def test_a_backup_cancelled_at_a_line_kills_a_child_that_holds_stdout(monkeypatch):
    """The check after a line of output sends the SIGTERM from the worker
    itself, and no poller follows that one."""
    monkeypatch.setattr(cancel, "KILL_GROUP_AFTER_SECONDS", 0.5)
    monkeypatch.setattr(
        backup.BackupCreatePayload,
        "build_command",
        lambda self: _borg_with_a_deaf_child("stdout"),
    )
    borg_spoke = threading.Event()

    class Client(RecordingClient):
        def send_log(self, job_id, *, sequence, stream, message):
            super().send_log(job_id, sequence=sequence, stream=stream, message=message)
            if message == "borg said so":
                borg_spoke.set()

    client = Client()
    started = time.monotonic()

    result = execute_backup_create_job(
        _backup_job(22), client, should_cancel=borg_spoke.is_set
    )

    assert time.monotonic() - started < 15
    assert result.status == "canceled"
    assert ("cancel", 22) in client.calls


def test_a_backup_cancelled_before_it_starts_runs_nothing(monkeypatch):
    def no_process(*args, **kwargs):
        raise AssertionError("no process may start")

    monkeypatch.setattr(backup.subprocess, "Popen", no_process)
    client = RecordingClient()

    result = execute_backup_create_job(
        _backup_job(12), client, should_cancel=lambda: True
    )

    assert result.status == "canceled"
    assert client.kinds() == ["log", "cancel"]


def test_a_cancel_that_lands_during_the_start_log_stops_the_start(monkeypatch):
    """The start log may wait on the server; a cancel that arrives meanwhile
    must still keep a fast delete from running."""

    def no_process(*args, **kwargs):
        raise AssertionError("no process may start")

    monkeypatch.setattr(repository_ops.subprocess, "Popen", no_process)
    requested = {"yes": False}

    class SlowLogClient(RecordingClient):
        def send_log(self, job_id, *, sequence, stream, message):
            super().send_log(job_id, sequence=sequence, stream=stream, message=message)
            requested["yes"] = True  # the cancel lands while this was waiting

    client = SlowLogClient()

    result = execute_repository_operation_job(
        {
            "id": 13,
            "payload": {
                "schema_version": 1,
                "job_kind": "repository.delete_archive",
                "repository": {"path": "/agent/repo", "borg_version": 1},
                "operation": {"archive": "a"},
            },
        },
        client,
        should_cancel=lambda: requested["yes"],
    )

    assert result.status == "canceled"


def test_a_cancel_answered_after_the_process_ended_ends_nothing():
    """A slow cancel check (a heartbeat) may answer after the process was
    reaped; its pid may belong to another process by then."""
    import threading
    from unittest.mock import Mock

    from agent.borg_ui_agent.cancel import start_cancel_poller

    class EndsDuringTheCheck:
        returncode = None

        def poll(self):
            return self.returncode

    process = EndsDuringTheCheck()
    answered = threading.Event()

    def slow_check():
        process.returncode = 0  # ended and reaped while the server answered
        answered.set()
        return True

    terminate = Mock()
    done = threading.Event()

    cancelled = start_cancel_poller(process, slow_check, done, terminate)
    assert answered.wait(5)
    time.sleep(0.2)
    done.set()

    terminate.assert_not_called()
    assert not cancelled.is_set()


def test_a_silent_operation_reports_a_keepalive(monkeypatch):
    """The server reaps a job without activity; a reaped one could no longer
    be cancelled while Borg runs on."""
    monkeypatch.setattr(cancel, "KEEPALIVE_SECONDS", 0.1)
    client = RecordingClient()

    result = _execute_streaming_repository_operation(
        7,
        _payload("repository.compact"),
        client,
        [sys.executable, "-c", "import time; time.sleep(0.6)"],
        dict(os.environ),
        initial_sequence=1,
        should_cancel=lambda: False,
    )

    assert result.status == "completed"
    assert ("progress", {}) in client.calls


def test_a_failing_check_after_a_line_does_not_orphan_borg():
    """The per-line check is a heartbeat as well: one that fails must not
    unwind the worker and leave Borg running without its poller."""
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectionError("server down")
        return True

    client = RecordingClient()
    started = time.monotonic()

    result = _execute_streaming_repository_operation(
        7,
        _payload("repository.check"),
        client,
        [
            sys.executable,
            "-c",
            "import time; print('segment 1', flush=True); time.sleep(30)",
        ],
        dict(os.environ),
        initial_sequence=1,
        should_cancel=flaky,
    )

    assert result.status == "canceled"
    assert time.monotonic() - started < 10


def test_an_interrupted_delete_ends_borg(monkeypatch):
    """`subprocess.run` ended its child on an interruption; the cancellable
    run must too, borg being in a session of its own."""
    started = []
    real_popen = subprocess.Popen

    class InterruptedPopen(real_popen):
        def communicate(self, *args, timeout=None, **kwargs):
            if timeout is not None:
                started.append(self)
                raise KeyboardInterrupt
            return super().communicate(*args, **kwargs)

    monkeypatch.setattr(repository_ops.subprocess, "Popen", InterruptedPopen)

    with pytest.raises(KeyboardInterrupt):
        _run_cancellable(SILENT, dict(os.environ), lambda: False, timeout=300)

    assert started[0].poll() is not None


def test_a_failed_report_does_not_leave_borg_running(monkeypatch):
    """A log upload that fails (the server answering 503) unwinds the
    worker; Borg must be ended, not left holding the repository."""
    started = []
    real_popen = subprocess.Popen

    class RecordingPopen(real_popen):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            started.append(self)

    monkeypatch.setattr(repository_ops.subprocess, "Popen", RecordingPopen)

    class FailingLogClient(RecordingClient):
        def send_log(self, job_id, *, sequence, stream, message):
            raise ConnectionError("503 Service Unavailable")

    with pytest.raises(ConnectionError):
        _execute_streaming_repository_operation(
            7,
            _payload("repository.check"),
            FailingLogClient(),
            [
                sys.executable,
                "-c",
                "import time; print('segment 1', flush=True); time.sleep(30)",
            ],
            dict(os.environ),
            initial_sequence=1,
            should_cancel=lambda: False,
        )

    assert started[0].poll() is not None


def test_a_child_that_ignores_sigterm_is_killed_with_its_group(monkeypatch):
    """A wrapper's child that ignores SIGTERM keeps the output pipe open:
    after the grace the whole group goes, and the worker gets its verdict."""
    monkeypatch.setattr(cancel, "KILL_GROUP_AFTER_SECONDS", 0.5)
    wrapper = (
        "import subprocess, time; "
        "subprocess.Popen(['sh', '-c', 'trap \"\" TERM; exec sleep 30']); "
        "time.sleep(30)"
    )
    client = RecordingClient()
    started = time.monotonic()

    result = _execute_streaming_repository_operation(
        7,
        _payload("repository.compact"),
        client,
        [sys.executable, "-c", wrapper],
        dict(os.environ),
        initial_sequence=1,
        should_cancel=_cancel_after(0.2),
    )

    assert result.status == "canceled"
    assert time.monotonic() - started < 15


@pytest.mark.parametrize(
    "group_seen",
    [
        # Borg left nothing behind; its worker is slow to finish.
        [False, True],
        # What Borg left behind ended during the grace.
        [True, False, True],
    ],
)
def test_a_group_seen_empty_is_not_killed_later(monkeypatch, group_seen):
    """An empty group's id is free: a group found under it once the grace
    is over belongs to a new process."""
    import signal as signal_module

    monkeypatch.setattr(cancel, "KILL_GROUP_AFTER_SECONDS", 0.3)
    monkeypatch.setattr(cancel, "CANCEL_POLL_SECONDS", 0.1)
    seen = iter(group_seen)
    sent = []

    def killpg(pgid, sig):
        sent.append(sig)
        if sig == 0 and not next(seen, True):
            raise ProcessLookupError

    monkeypatch.setattr(cancel.os, "killpg", killpg)

    class Reaped:
        pid = 4242

    started = time.monotonic()
    cancel.kill_group_after_grace(Reaped(), threading.Event())

    assert signal_module.SIGKILL not in sent
    assert time.monotonic() - started < 0.3


def test_an_empty_process_group_is_not_signalled(monkeypatch):
    """An empty group's pid may already belong to a new process."""
    import signal as signal_module

    sent = []

    def killpg(pgid, sig):
        sent.append(sig)
        if sig == 0:
            raise ProcessLookupError

    monkeypatch.setattr(cancel.os, "killpg", killpg)

    class Reaped:
        pid = 4242

    cancel.kill_process_group(Reaped())

    assert signal_module.SIGKILL not in sent


def test_an_injected_session_is_not_the_upload_session():
    """A streaming upload on the shared session would hold the cancel
    check for as long as the command runs."""
    from unittest.mock import Mock

    from agent.borg_ui_agent.client import AgentClient

    shared = Mock()
    client = AgentClient("https://server", "token", session=shared)

    assert client.session is shared
    assert client.upload_session is not shared


def test_a_cancel_answered_after_borg_finished_keeps_its_result():
    """The per-line check may ask the server; Borg finishing meanwhile is
    its verdict, not a cancel of work already done."""
    import subprocess as sp

    client = RecordingClient()
    ended = []

    def late_check():
        # answers only once the process is gone
        proc = ended[0]
        proc.wait(timeout=10)
        return True

    real_popen = sp.Popen

    def popen(*args, **kwargs):
        proc = real_popen(*args, **kwargs)
        ended.append(proc)
        return proc

    import unittest.mock as mock

    with mock.patch.object(repository_ops.subprocess, "Popen", popen):
        result = _execute_streaming_repository_operation(
            7,
            _payload("repository.compact"),
            client,
            [sys.executable, "-c", "print('done', flush=True)"],
            dict(os.environ),
            initial_sequence=1,
            should_cancel=late_check,
        )

    assert result.status == "completed"
    assert "cancel" not in client.kinds()
