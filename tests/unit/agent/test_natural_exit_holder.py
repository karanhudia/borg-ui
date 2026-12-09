"""Borg exits on its own and leaves a process behind that still holds one
of its pipes: the worker must still report the job, with Borg's verdict,
instead of reading that pipe for as long as the process lives."""

import argparse
import base64
import os
import signal
import subprocess
import sys
import threading
import time
import types

import pytest

from agent.borg_ui_agent import backup, cancel, cli, repository_ops, scripts
from agent.borg_ui_agent.backup import execute_backup_create_job
from agent.borg_ui_agent.cancel import leftover_killed_line, start_leftover_watch
from agent.borg_ui_agent.pipes import CountedPipe
from agent.borg_ui_agent.repository_ops import (
    RepositoryOperationPayload,
    _ActivityTrackingReader,
    _execute_restore_operation,
    _execute_streaming_repository_operation,
    _run_captured,
    execute_repository_operation_job,
)
from agent.borg_ui_agent.scripts import execute_script_run_job

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(os.name != "posix", reason="process groups are POSIX"),
]

# How long a leftover process lives when nothing ends it, and how long a
# worker may take to report once Borg exited. The grace is patched down.
LEFTOVER_SECONDS = 20
REPORT_WITHIN = 10
GRACE = 0.5

# A stand-in for Borg that starts a process in its group, writes a line to
# each stream and exits with RC; the process keeps the pipes KEEPS names
# and runs the shell lines LEFTOVER.
_BORG_LEAVING_A_PROCESS = """
import subprocess, sys
subprocess.Popen(["sh", "-c", LEFTOVER], KEEPS)
print("borg said so", file=sys.stderr, flush=True)
print("ready", flush=True)
sys.exit(RC)
"""

_KEEPS = {
    "stdout": "stderr=subprocess.DEVNULL",
    "stderr": "stdout=subprocess.DEVNULL",
    "both": "",
}

# Holds its pipes and writes nothing.
_SILENT = f"exec sleep {LEFTOVER_SECONDS}"


def _wait_for(path) -> str:
    """Shell lines that wait until `path` exists, for LEFTOVER_SECONDS at
    most."""
    polls = LEFTOVER_SECONDS * 20
    return (
        f'i=0; while [ ! -e "{path}" ] && [ $i -lt {polls} ]; '
        "do sleep 0.05; i=$((i+1)); done; "
    )


def _writes_once(go, to=1) -> str:
    return _wait_for(go) + f"echo late >&{to}"


def _writes_on(go, to=1) -> str:
    polls = LEFTOVER_SECONDS * 20
    return (
        _wait_for(go)
        + f"i=0; while [ $i -lt {polls} ]; "
        + f"do echo late >&{to}; sleep 0.05; i=$((i+1)); done"
    )


def _borg_leaving_a_process(keeps, leftover=_SILENT, rc=0):
    return [
        sys.executable,
        "-c",
        _BORG_LEAVING_A_PROCESS.replace("KEEPS", _KEEPS[keeps])
        .replace("LEFTOVER", repr(leftover))
        .replace("RC", str(rc)),
    ]


def _borg_leaving_detached_holder(pid_file, keeps, *, run_on=False):
    """Borg's stand-in leaves a process in a different session holding one
    output pipe. The pid file lets the test end that exact process."""
    stdout = "sys.stdout" if keeps == "stdout" else "subprocess.DEVNULL"
    stderr = "sys.stderr" if keeps == "stderr" else "subprocess.DEVNULL"
    return [
        sys.executable,
        "-c",
        "import os, subprocess, sys, time\n"
        "holder = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(8)'], "
        f"stdout={stdout}, stderr={stderr}, start_new_session=True)\n"
        f"with open({str(pid_file)!r} + '.tmp', 'w') as pid: "
        "pid.write(str(holder.pid))\n"
        f"os.replace({str(pid_file)!r} + '.tmp', {str(pid_file)!r})\n"
        "print('ready', flush=True)\n"
        "print('borg said so', file=sys.stderr, flush=True)\n"
        + ("time.sleep(30)\n" if run_on else ""),
    ]


def _end_detached_holder(pid_file):
    if pid_file.exists():
        try:
            os.kill(int(pid_file.read_text()), signal.SIGKILL)
        except ProcessLookupError:
            pass


@pytest.fixture(autouse=True)
def short_grace(monkeypatch):
    monkeypatch.setattr(cancel, "KILL_GROUP_AFTER_SECONDS", GRACE)
    monkeypatch.setattr(scripts, "_OUTPUT_WAIT_AFTER_EXIT", GRACE)
    # A pipe an earlier case left open is not this case's to wait for.
    monkeypatch.setattr(scripts, "_left_readers", [])


@pytest.fixture
def go_after_exit_is_noted(tmp_path, monkeypatch):
    """A file that appears once the worker has noted what Borg had written
    when it exited: a leftover process waiting for it writes after that."""

    class ExitNoteGate:
        def __init__(self):
            self.path = tmp_path / "go"
            self.expected = 1
            self.noted = set()
            self.lock = threading.Lock()

        def expect(self, count):
            self.expected = count
            return self

        def __str__(self):
            return str(self.path)

    go = ExitNoteGate()
    note_written = CountedPipe.note_written

    def note_and_go(pipe):
        note_written(pipe)
        with go.lock:
            go.noted.add(pipe._fd)
            if len(go.noted) >= go.expected:
                go.path.touch()

    monkeypatch.setattr(CountedPipe, "note_written", note_and_go)
    return go


class RecordingClient:
    def __init__(self):
        self.calls: list[tuple] = []
        self.failure_reports: list[dict] = []
        self.uploaded = b""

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

    def was_told_of_the_kill(self, job_kind) -> bool:
        return ("log", "stderr", leftover_killed_line(job_kind)) in self.calls


class ArtifactClient(RecordingClient):
    def upload_artifact(self, job_id, data):
        while True:
            chunk = data.read(65536)
            if not chunk:
                return {"accepted": True}
            self.uploaded += chunk


def _payload(job_kind, operation=None):
    return RepositoryOperationPayload.from_job_payload(
        {
            "schema_version": 1,
            "job_kind": job_kind,
            "repository": {"path": "/agent/repo", "borg_version": 1},
            "operation": operation,
        }
    )


def _repository_job(job_id, job_kind, operation):
    return {
        "id": job_id,
        "payload": {
            "schema_version": 1,
            "job_kind": job_kind,
            "repository": {"path": "/agent/repo", "borg_version": 1},
            "operation": operation,
        },
    }


def _run_repository_job(monkeypatch, client, job_kind, operation, command):
    monkeypatch.setattr(
        RepositoryOperationPayload, "build_command", lambda self: command
    )
    started = time.monotonic()
    result = execute_repository_operation_job(
        _repository_job(31, job_kind, operation), client, should_cancel=lambda: False
    )
    assert time.monotonic() - started < REPORT_WITHIN
    return result


_DIFF = ("repository.diff", {"archive": "daily-2", "predecessor": "daily-1"})
_KEY_EXPORT = ("repository.key_export", {})
_LISTING = ("repository.list_archive_contents", {"archive": "daily-1"})


def _records(uploaded: bytes, job_kind: str) -> list[bytes]:
    """The lines of an uploaded artifact. A change listing may carry blank
    lines, the padding of a silent stretch; any other artifact is taken
    byte for byte."""
    assert uploaded.endswith(b"\n")
    lines = uploaded[:-1].split(b"\n")
    if job_kind == "repository.diff":
        return [line for line in lines if line]
    return lines


# --- artifact streams ------------------------------------------------------


@pytest.mark.parametrize("job_kind,operation", [_DIFF, _KEY_EXPORT])
@pytest.mark.parametrize("keeps", ["stderr", "stdout"])
def test_an_artifact_stream_keeps_borgs_success(
    monkeypatch, job_kind, operation, keeps
):
    """Whether the process holds stderr, which the worker joins, or stdout,
    which the upload reads: what Borg wrote is uploaded whole, and the job
    completes as Borg did."""
    client = ArtifactClient()

    result = _run_repository_job(
        monkeypatch, client, job_kind, operation, _borg_leaving_a_process(keeps)
    )

    assert result.status == "completed"
    assert client.kinds()[-1] == "complete"
    assert _records(client.uploaded, job_kind) == [b"ready"]
    assert client.was_told_of_the_kill(job_kind)


@pytest.mark.parametrize("keeps", ["stdout", "stderr"])
def test_an_artifact_stream_finishes_with_a_detached_pipe_holder(
    monkeypatch, tmp_path, keeps
):
    """The upload and the stderr drain both end after Borg's own bytes."""
    monkeypatch.setattr(repository_ops, "KILL_GROUP_AFTER_SECONDS", GRACE)
    pid_file = tmp_path / "holder.pid"
    command = _borg_leaving_detached_holder(pid_file, keeps)
    client = ArtifactClient()
    started = time.monotonic()
    try:
        result = _run_repository_job(monkeypatch, client, *_KEY_EXPORT, command)
    finally:
        _end_detached_holder(pid_file)

    assert time.monotonic() - started < 3
    assert result.status == "completed"
    assert client.uploaded == b"ready\n"


@pytest.mark.parametrize("count_unavailable", [False, True])
def test_a_slow_upload_keeps_all_bytes_borg_wrote_before_exiting(
    monkeypatch, tmp_path, count_unavailable
):
    """The pipe cutoff waits for Borg's bytes even when the upload pauses
    longer than the detached holder's grace."""
    monkeypatch.setattr(repository_ops, "KILL_GROUP_AFTER_SECONDS", GRACE)
    if count_unavailable:
        monkeypatch.setattr(CountedPipe, "written", lambda self: None)
    pid_file = tmp_path / "holder.pid"

    class SlowClient(ArtifactClient):
        def upload_artifact(self, job_id, data):
            self.uploaded = data.read(1)
            time.sleep(2 * (GRACE + 2 * cancel.CANCEL_POLL_SECONDS) + 0.5)
            return super().upload_artifact(job_id, data)

    client = SlowClient()
    try:
        result = _run_repository_job(
            monkeypatch,
            client,
            *_KEY_EXPORT,
            _borg_leaving_detached_holder(pid_file, "stdout"),
        )
    finally:
        _end_detached_holder(pid_file)

    assert result.status == "completed"
    assert client.uploaded == b"ready\n"


@pytest.mark.parametrize("already_read", [1, 5])
def test_an_uncounted_upload_fails_if_its_byte_cap_omits_bytes(
    monkeypatch, tmp_path, already_read
):
    monkeypatch.setattr(repository_ops, "KILL_GROUP_AFTER_SECONDS", GRACE)
    monkeypatch.setattr(CountedPipe, "written", lambda self: None)
    monkeypatch.setattr(CountedPipe, "MAX_UNCOUNTED_AFTER_EXIT", already_read)
    pid_file = tmp_path / "holder.pid"

    class StalledClient(ArtifactClient):
        def upload_artifact(self, job_id, data):
            data._pipe._noting.join()
            self.uploaded = data.read(already_read)
            time.sleep(GRACE + 2 * cancel.CANCEL_POLL_SECONDS + 0.5)
            return super().upload_artifact(job_id, data)

    client = StalledClient()
    try:
        result = _run_repository_job(
            monkeypatch,
            client,
            *_KEY_EXPORT,
            _borg_leaving_detached_holder(pid_file, "stdout"),
        )
    finally:
        _end_detached_holder(pid_file)

    assert result.status == "failed"
    assert "output may be incomplete" in result.message
    assert client.uploaded == b"ready\n"[:already_read]


def test_a_failed_upload_still_names_the_kill(monkeypatch):
    """The upload read Borg's output to its end, which the kill gave it,
    and failed on the server's answer."""

    class Client(ArtifactClient):
        def upload_artifact(self, job_id, data):
            super().upload_artifact(job_id, data)
            raise ConnectionError("no answer")

    client = Client()

    result = _run_repository_job(
        monkeypatch, client, *_KEY_EXPORT, _borg_leaving_a_process("stdout")
    )

    assert result.status == "failed"
    assert "artifact upload failed" in result.message
    assert client.was_told_of_the_kill("repository.key_export")


def test_an_artifact_stream_keeps_borgs_failure(monkeypatch):
    """The failure report carries what Borg wrote to stderr."""
    client = ArtifactClient()

    result = _run_repository_job(
        monkeypatch, client, *_DIFF, _borg_leaving_a_process("stderr", rc=2)
    )

    assert result.status == "failed"
    assert result.message == "repository.diff exited with code 2"
    assert client.kinds()[-1] == "fail"
    assert client.failure_reports[-1]["stderr_tail"] == "borg said so"


@pytest.mark.parametrize("job_kind,operation", [_DIFF, _KEY_EXPORT])
@pytest.mark.parametrize("leftover", [_writes_once, _writes_on])
def test_an_artifact_that_grew_after_borgs_exit_fails(
    monkeypatch, go_after_exit_is_noted, job_kind, operation, leftover
):
    """Bytes the leftover process wrote to stdout after Borg's exit went
    into the upload: the artifact is not Borg's output, whether the process
    then ended by itself or had to be ended."""
    go_after_exit_is_noted.expect(2)  # stdout and stderr watchers must both note
    client = ArtifactClient()

    result = _run_repository_job(
        monkeypatch,
        client,
        job_kind,
        operation,
        _borg_leaving_a_process("stdout", leftover(go_after_exit_is_noted)),
    )

    assert result.status == "failed"
    assert "is not borg's output alone" in result.message
    assert client.kinds()[-1] == "fail"
    assert b"late" in client.uploaded


def test_an_artifact_keeps_borgs_success_when_only_stderr_grew(
    monkeypatch, go_after_exit_is_noted
):
    go_after_exit_is_noted.expect(2)
    client = ArtifactClient()

    result = _run_repository_job(
        monkeypatch,
        client,
        *_DIFF,
        _borg_leaving_a_process(
            "stderr", _writes_on(go_after_exit_is_noted, to=2), rc=1
        ),
    )

    # A diff completes on Borg's warning code and logs what was on stderr.
    assert result.status == "completed_with_warnings"
    assert _records(client.uploaded, "repository.diff") == [b"ready"]
    assert any(
        call[:2] == ("log", "stderr") and call[2].startswith("borg said so\nlate")
        for call in client.calls
    )


# --- line-streaming jobs (merged output) -----------------------------------


def test_a_streaming_job_keeps_borgs_success():
    client = RecordingClient()
    started = time.monotonic()

    result = _execute_streaming_repository_operation(
        34,
        _payload("repository.check"),
        client,
        _borg_leaving_a_process("both"),
        dict(os.environ),
        initial_sequence=1,
        should_cancel=lambda: False,
    )

    assert time.monotonic() - started < REPORT_WITHIN
    assert result.status == "completed"
    assert ("log", "stdout", "ready") in client.calls
    assert client.was_told_of_the_kill("repository.check")
    assert client.kinds()[-1] == "complete"


def test_a_streaming_job_finishes_with_a_detached_pipe_holder(monkeypatch, tmp_path):
    monkeypatch.setattr(repository_ops, "KILL_GROUP_AFTER_SECONDS", GRACE)
    pid_file = tmp_path / "holder.pid"
    client = RecordingClient()
    started = time.monotonic()
    try:
        result = _execute_streaming_repository_operation(
            34,
            _payload("repository.check"),
            client,
            _borg_leaving_detached_holder(pid_file, "stdout"),
            dict(os.environ),
            initial_sequence=1,
            should_cancel=lambda: False,
        )
    finally:
        _end_detached_holder(pid_file)

    assert time.monotonic() - started < 3
    assert result.status == "completed"
    assert ("log", "stdout", "ready") in client.calls


def test_a_streaming_cutoff_waits_for_late_process_group_cleanup(monkeypatch, tmp_path):
    monkeypatch.setattr(repository_ops, "KILL_GROUP_AFTER_SECONDS", GRACE)
    pid_file = tmp_path / "leftover.pid"
    real_start_watch = start_leftover_watch

    def delayed_watch(process, done, ended=None):
        killed = threading.Event()

        def start_late():
            time.sleep(GRACE + 2 * cancel.CANCEL_POLL_SECONDS + 0.2)
            actual_ended = threading.Event()
            actual_killed = real_start_watch(process, done, actual_ended)
            actual_ended.wait()
            if actual_killed.is_set():
                killed.set()
            if ended is not None:
                ended.set()

        threading.Thread(target=start_late, daemon=True).start()
        return killed

    monkeypatch.setattr(repository_ops, "start_leftover_watch", delayed_watch)
    client = RecordingClient()
    result = _execute_streaming_repository_operation(
        36,
        _payload("repository.check"),
        client,
        _borg_leaving_a_process(
            "stdout", leftover=f'echo $$ > "{pid_file}"; {_SILENT}'
        ),
        dict(os.environ),
        initial_sequence=1,
        should_cancel=lambda: False,
    )

    assert result.status == "completed"
    assert client.was_told_of_the_kill("repository.check")
    assert _has_ended(int(pid_file.read_text()))


def _has_ended(pid, within=REPORT_WITHIN) -> bool:
    """The process is gone or a zombie its new parent has yet to reap."""
    deadline = time.monotonic() + within
    while True:
        state = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True
        ).stdout.strip()
        if not state or state.startswith("Z"):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def test_a_failed_log_line_about_the_kill_does_not_cost_the_verdict():
    refused = []

    class Client(RecordingClient):
        def send_log(self, job_id, *, sequence, stream, message):
            if message == leftover_killed_line("repository.check"):
                refused.append(message)
                raise ConnectionError("server down")
            super().send_log(job_id, sequence=sequence, stream=stream, message=message)

    client = Client()

    result = _execute_streaming_repository_operation(
        34,
        _payload("repository.check"),
        client,
        _borg_leaving_a_process("both"),
        dict(os.environ),
        initial_sequence=1,
        should_cancel=lambda: False,
    )

    assert len(refused) == 1
    assert result.status == "completed"
    assert client.kinds()[-1] == "complete"


def test_a_streaming_job_keeps_borgs_failure():
    client = RecordingClient()
    started = time.monotonic()

    result = _execute_streaming_repository_operation(
        34,
        _payload("repository.check"),
        client,
        _borg_leaving_a_process("both", rc=2),
        dict(os.environ),
        initial_sequence=1,
        should_cancel=lambda: False,
    )

    assert time.monotonic() - started < REPORT_WITHIN
    assert result.status == "failed"
    assert client.kinds()[-1] == "fail"
    assert "borg said so" in client.failure_reports[-1]["stderr_tail"]


def test_a_restore_keeps_borgs_success():
    client = RecordingClient()
    started = time.monotonic()

    result = _execute_restore_operation(
        35,
        _payload(
            "repository.restore",
            {"archive": "a", "paths": [], "target": {"type": "temp"}},
        ),
        client,
        _borg_leaving_a_process("both"),
        dict(os.environ),
        initial_sequence=1,
        should_cancel=lambda: False,
    )

    assert time.monotonic() - started < REPORT_WITHIN
    assert result.status == "completed"
    assert client.was_told_of_the_kill("repository.restore")
    assert client.kinds()[-1] == "complete"


def test_a_restore_finishes_with_a_detached_pipe_holder(monkeypatch, tmp_path):
    monkeypatch.setattr(repository_ops, "KILL_GROUP_AFTER_SECONDS", GRACE)
    pid_file = tmp_path / "holder.pid"
    client = RecordingClient()
    started = time.monotonic()
    try:
        result = _execute_restore_operation(
            35,
            _payload(
                "repository.restore",
                {"archive": "a", "paths": [], "target": {"type": "temp"}},
            ),
            client,
            _borg_leaving_detached_holder(pid_file, "stdout"),
            dict(os.environ),
            initial_sequence=1,
            should_cancel=lambda: False,
        )
    finally:
        _end_detached_holder(pid_file)

    assert time.monotonic() - started < 3
    assert result.status == "completed"
    assert client.kinds()[-1] == "complete"


# --- archive content listing -----------------------------------------------


@pytest.mark.parametrize("keeps", ["stdout", "stderr"])
def test_a_listing_keeps_borgs_success(monkeypatch, keeps):
    client = RecordingClient()

    result = _run_repository_job(
        monkeypatch, client, *_LISTING, _borg_leaving_a_process(keeps)
    )

    assert result.status == "completed"
    kind, report = client.calls[-1]
    assert kind == "complete"
    assert report["stdout"] == "ready"
    assert report["stderr"] == "borg said so\n"
    assert client.was_told_of_the_kill("repository.list_archive_contents")


@pytest.mark.parametrize("keeps", ["stdout", "stderr"])
def test_a_listing_cancel_reports_with_a_detached_pipe_holder(
    monkeypatch, tmp_path, keeps
):
    """Cancel must not wait for a child outside Borg's process group to
    release the listing's output pipe."""
    monkeypatch.setattr(repository_ops, "KILL_GROUP_AFTER_SECONDS", GRACE)
    pid_file = tmp_path / "holder.pid"
    command = _borg_leaving_detached_holder(pid_file, keeps, run_on=True)
    monkeypatch.setattr(
        RepositoryOperationPayload, "build_command", lambda self: command
    )
    client = RecordingClient()
    started = time.monotonic()
    try:
        result = execute_repository_operation_job(
            _repository_job(31, *_LISTING),
            client,
            should_cancel=lambda: pid_file.exists(),
        )
    finally:
        _end_detached_holder(pid_file)

    assert time.monotonic() - started < 3
    assert result.status == "canceled"
    assert client.kinds()[-1] == "cancel"


def test_a_listing_over_its_limit_by_a_late_line_fails_as_grown(
    monkeypatch, go_after_exit_is_noted
):
    """Borg stayed within the line limit; the line that crossed it came
    after Borg's exit, from the leftover process."""
    go_after_exit_is_noted.expect(2)
    client = RecordingClient()

    result = _run_repository_job(
        monkeypatch,
        client,
        "repository.list_archive_contents",
        {"archive": "daily-1", "max_lines": 1},
        _borg_leaving_a_process("stdout", _writes_on(go_after_exit_is_noted)),
    )

    assert result.status == "failed"
    assert "output is not borg's alone" in result.message
    assert client.kinds()[-1] == "fail"


@pytest.mark.parametrize("leftover", [_writes_once, _writes_on])
def test_a_listing_that_grew_after_borgs_exit_fails(
    monkeypatch, go_after_exit_is_noted, leftover
):
    go_after_exit_is_noted.expect(2)
    client = RecordingClient()

    result = _run_repository_job(
        monkeypatch,
        client,
        *_LISTING,
        _borg_leaving_a_process("stdout", leftover(go_after_exit_is_noted)),
    )

    assert result.status == "failed"
    assert "output is not borg's alone" in result.message
    assert client.kinds()[-1] == "fail"


# --- short jobs (captured output) -------------------------------------------

_INFO = ("repository.info", {})
_DELETE = ("repository.delete_archive", {"archive": "daily-1"})
_BASE64_EXTRACT = (
    "repository.extract_archive_file",
    {"archive": "daily-1", "file_path": "etc/hosts"},
)
_SHORT_JOBS = [
    _INFO,
    ("repository.list_archives", {}),
    ("repository.break_lock", {}),
    _DELETE,
    _BASE64_EXTRACT,
]


def _short_job_output(client, job_kind) -> bytes:
    kind, report = client.calls[-1]
    assert kind == "complete"
    if job_kind == "repository.extract_archive_file":
        return base64.b64decode(report["content_base64"])
    return report["stdout"].encode()


@pytest.mark.parametrize("job_kind,operation", _SHORT_JOBS)
@pytest.mark.parametrize("keeps", ["stdout", "stderr"])
def test_a_short_job_keeps_borgs_success(monkeypatch, job_kind, operation, keeps):
    """The captured output is Borg's, the job completes as Borg did, and
    the log names the kill. The agent itself is not in the killed group:
    the command runs in a session of its own."""
    client = RecordingClient()

    result = _run_repository_job(
        monkeypatch, client, job_kind, operation, _borg_leaving_a_process(keeps)
    )

    assert result.status == "completed"
    assert _short_job_output(client, job_kind) == b"ready\n"
    assert client.was_told_of_the_kill(job_kind)


@pytest.mark.parametrize("job_kind,operation", _SHORT_JOBS)
@pytest.mark.parametrize("keeps", ["stdout", "stderr"])
def test_a_short_job_finishes_with_a_detached_pipe_holder(
    monkeypatch, tmp_path, job_kind, operation, keeps
):
    """A holder outside Borg's group is out of the kill's reach: the reads
    end after Borg's own bytes and the grace, not at the run's timeout."""
    monkeypatch.setattr(repository_ops, "KILL_GROUP_AFTER_SECONDS", GRACE)
    pid_file = tmp_path / "holder.pid"
    client = RecordingClient()
    started = time.monotonic()
    try:
        result = _run_repository_job(
            monkeypatch,
            client,
            job_kind,
            operation,
            _borg_leaving_detached_holder(pid_file, keeps),
        )
    finally:
        _end_detached_holder(pid_file)

    assert time.monotonic() - started < 3
    assert result.status == "completed"
    assert _short_job_output(client, job_kind) == b"ready\n"


def test_a_multi_archive_delete_finishes_with_a_detached_pipe_holder(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(repository_ops, "KILL_GROUP_AFTER_SECONDS", GRACE)
    pid_files = [tmp_path / "holder-1.pid", tmp_path / "holder-2.pid"]
    monkeypatch.setattr(
        RepositoryOperationPayload,
        "delete_archives_commands",
        lambda self: [
            (f"daily-{n}", _borg_leaving_detached_holder(pid_file, "stdout"))
            for n, pid_file in enumerate(pid_files, start=1)
        ],
    )
    client = RecordingClient()
    started = time.monotonic()
    try:
        result = _run_repository_job(
            monkeypatch,
            client,
            "repository.delete_archives",
            {"archives": ["daily-1", "daily-2"]},
            None,
        )
    finally:
        for pid_file in pid_files:
            _end_detached_holder(pid_file)

    assert time.monotonic() - started < 5
    assert result.status == "completed"


@pytest.mark.parametrize(
    "job_kind,operation",
    [("repository.list_archives", {}), _BASE64_EXTRACT],
)
def test_a_short_answer_cut_with_unread_bytes_fails(monkeypatch, job_kind, operation):
    """The pipe stopped with bytes still waiting (no byte count, a writer
    that kept it full): the answer may lack Borg's own bytes."""
    succeeded = types.SimpleNamespace(returncode=0, stdout="{}", stderr="")
    if job_kind == "repository.extract_archive_file":
        succeeded.stdout, succeeded.stderr = b"x", b""
    monkeypatch.setattr(
        repository_ops,
        "_run_captured",
        lambda *args, **kwargs: repository_ops._CapturedRun(
            process=succeeded, output_incomplete=True
        ),
    )
    client = RecordingClient()

    result = _run_repository_job(monkeypatch, client, job_kind, operation, ["borg"])

    assert result.status == "failed"
    assert "output may be incomplete" in result.message
    assert client.kinds()[-1] == "fail"


def test_a_short_job_keeps_borgs_failure(monkeypatch):
    client = RecordingClient()

    result = _run_repository_job(
        monkeypatch, client, *_INFO, _borg_leaving_a_process("stderr", rc=2)
    )

    assert result.status == "failed"
    assert result.message == "repository.info exited with code 2"
    assert client.failure_reports[-1]["stderr_tail"] == "borg said so"


@pytest.mark.parametrize("job_kind,operation", [_INFO, _BASE64_EXTRACT])
@pytest.mark.parametrize("leftover", [_writes_once, _writes_on])
def test_a_short_answer_that_grew_after_borgs_exit_fails(
    monkeypatch, go_after_exit_is_noted, job_kind, operation, leftover
):
    """What the server reads as the answer (JSON, a file's bytes) carries
    bytes Borg did not write."""
    go_after_exit_is_noted.expect(2)  # both pipes note Borg's exit
    client = RecordingClient()

    result = _run_repository_job(
        monkeypatch,
        client,
        job_kind,
        operation,
        _borg_leaving_a_process("stdout", leftover(go_after_exit_is_noted)),
    )

    assert result.status == "failed"
    assert "output is not borg's alone" in result.message
    assert client.kinds()[-1] == "fail"


def test_a_delete_whose_output_grew_after_borgs_exit_still_completes(
    monkeypatch, go_after_exit_is_noted
):
    """A delete's output is only logged: the archive is gone either way."""
    go_after_exit_is_noted.expect(2)  # both pipes note Borg's exit
    client = RecordingClient()

    result = _run_repository_job(
        monkeypatch,
        client,
        *_DELETE,
        _borg_leaving_a_process("stdout", _writes_once(go_after_exit_is_noted)),
    )

    assert result.status == "completed"


def test_undecodable_bytes_after_a_deletes_exit_do_not_fail_it(
    monkeypatch, go_after_exit_is_noted
):
    """What Borg wrote is decoded as before; what a process it left behind
    wrote after its exit is not Borg's to fail on."""
    go_after_exit_is_noted.expect(2)  # both pipes note Borg's exit
    client = RecordingClient()
    late = _wait_for(go_after_exit_is_noted) + "printf '\\377\\n'"

    result = _run_repository_job(
        monkeypatch, client, *_DELETE, _borg_leaving_a_process("stdout", late)
    )

    assert result.status == "completed"
    assert any(
        call[:2] == ("log", "stdout") and call[2].startswith("ready\n\ufffd")
        for call in client.calls
    )


def test_undecodable_stderr_after_borgs_exit_does_not_fail_the_job(
    monkeypatch, go_after_exit_is_noted
):
    """The same on stderr, where a cut after the grace can also split a
    character: neither is Borg's to fail on."""
    go_after_exit_is_noted.expect(2)  # both pipes note Borg's exit
    client = RecordingClient()
    late = _wait_for(go_after_exit_is_noted) + "printf '\\377\\n' >&2"

    result = _run_repository_job(
        monkeypatch, client, *_INFO, _borg_leaving_a_process("stderr", late)
    )

    assert result.status == "completed"
    assert any(
        call[:2] == ("log", "stderr") and call[2] == "borg said so\n\ufffd"
        for call in client.calls
    )


def test_a_multi_archive_delete_keeps_borgs_success(monkeypatch):
    command = _borg_leaving_a_process("stdout")
    monkeypatch.setattr(
        RepositoryOperationPayload,
        "delete_archives_commands",
        lambda self: [("daily-1", command), ("daily-2", command)],
    )
    client = RecordingClient()

    result = _run_repository_job(
        monkeypatch,
        client,
        "repository.delete_archives",
        {"archives": ["daily-1", "daily-2"]},
        command,
    )

    assert result.status == "completed"
    assert client.kinds()[-1] == "complete"
    assert client.was_told_of_the_kill("repository.delete_archives")


def test_a_holder_outside_the_group_ends_the_reads_after_the_grace(
    monkeypatch, tmp_path
):
    """A process that left Borg's group is out of the kill's reach: the
    reads end after Borg's own bytes and the grace, well before the run's
    timeout, and the run keeps Borg's output. The group, empty since Borg's
    exit, is not signalled: its id may be another group's by then."""
    monkeypatch.setattr(repository_ops, "KILL_GROUP_AFTER_SECONDS", GRACE)
    signalled = []
    for module in (repository_ops, cancel):
        monkeypatch.setattr(
            module, "kill_process_group", lambda *args: signalled.append(args)
        )
    pid_file = tmp_path / "holder.pid"
    started = time.monotonic()
    try:
        run = _run_captured(
            _borg_leaving_detached_holder(pid_file, "stdout"),
            dict(os.environ),
            timeout=REPORT_WITHIN,
        )
    finally:
        _end_detached_holder(pid_file)

    assert time.monotonic() - started < 3
    assert run.process.returncode == 0
    assert run.process.stdout == "ready\n"
    assert not run.output_incomplete
    assert signalled == []


def _running(pid) -> bool:
    """Alive and not a zombie its new parent has yet to reap."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    state = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True
    ).stdout.strip()
    return bool(state) and not state.startswith("Z")


def _wait_until_gone(pid_file) -> None:
    for _ in range(200):
        if pid_file.exists() and pid_file.read_text().strip():
            break
        time.sleep(0.05)
    pid = int(pid_file.read_text())
    for _ in range(200):
        if not _running(pid):
            return
        time.sleep(0.05)
    os.kill(pid, signal.SIGKILL)
    pytest.fail("the holder outlived the run")


def test_a_deadline_in_the_grace_still_ends_the_holder(monkeypatch, tmp_path):
    """The run's own deadline comes while the holder still has its grace:
    the run sees the grace to its end and the holder killed before it
    reports the timeout (`once` may exit right after)."""
    monkeypatch.setattr(cancel, "KILL_GROUP_AFTER_SECONDS", 2)
    pid_file = tmp_path / "pid"
    command = _borg_leaving_a_process(
        "stdout", f'echo $$ > "{pid_file}"; exec sleep {LEFTOVER_SECONDS}'
    )
    started = time.monotonic()

    with pytest.raises(subprocess.TimeoutExpired):
        _run_captured(command, dict(os.environ), timeout=0.5)

    assert time.monotonic() - started < REPORT_WITHIN
    pid = int(pid_file.read_text())
    time.sleep(0.2)  # the kill lands; its reaping is the new parent's
    assert not _running(pid)


def test_a_run_that_timed_out_stops_reading_a_holder_outside_the_group(tmp_path):
    """The pipes are closed at the timeout: what the holder writes on is not
    read and kept by the agent (it gets SIGPIPE here)."""
    pid_file = tmp_path / "pid"
    holder = (
        f'echo $$ > "{pid_file}"; '
        "while :; do echo late || exit; echo late >&2 || exit; sleep 0.05; done"
    )
    command = [
        sys.executable,
        "-c",
        "import subprocess; "
        f"subprocess.Popen(['sh', '-c', {holder!r}], start_new_session=True)",
    ]

    with pytest.raises(subprocess.TimeoutExpired):
        _run_captured(command, dict(os.environ), timeout=1)

    _wait_until_gone(pid_file)


def test_a_failed_read_of_a_plain_stream_fails_the_run(monkeypatch):
    """Without a pipe to read by its descriptor the streams are read whole;
    a read that fails there fails the run too."""
    monkeypatch.setattr(repository_ops.CountedPipe, "of", lambda stream: None)
    command = [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'\\xff')"]

    with pytest.raises(UnicodeDecodeError):
        _run_captured(command, dict(os.environ), timeout=10)


def test_an_interrupted_run_leaves_no_child_behind(monkeypatch, tmp_path):
    """Ctrl-C on `once`: the command's session is out of the terminal's
    reach, so a child that ignores SIGTERM is killed with the group."""
    pid_file = tmp_path / "pid"
    child = f'trap "" TERM; echo $$ > "{pid_file}"; exec sleep {LEFTOVER_SECONDS}'
    command = [
        sys.executable,
        "-c",
        "import subprocess, time; "
        f"subprocess.Popen(['sh', '-c', {child!r}], stdout=subprocess.DEVNULL, "
        "stderr=subprocess.DEVNULL); time.sleep(30)",
    ]
    real_popen = subprocess.Popen

    class InterruptedPopen(real_popen):
        interrupted = False

        def wait(self, timeout=None):
            if timeout is not None and not InterruptedPopen.interrupted:
                InterruptedPopen.interrupted = True
                for _ in range(200):
                    if pid_file.exists() and pid_file.read_text().strip():
                        break
                    time.sleep(0.05)
                raise KeyboardInterrupt
            return super().wait(timeout)

    monkeypatch.setattr(repository_ops.subprocess, "Popen", InterruptedPopen)

    with pytest.raises(KeyboardInterrupt):
        _run_captured(command, dict(os.environ), timeout=300)

    _wait_until_gone(pid_file)


def test_an_interrupt_after_the_exit_ends_what_holds_a_pipe(monkeypatch, tmp_path):
    """Ctrl-C on `once` while a process Borg left in its group still holds
    stdout and has its grace: it is killed now, not at the grace's end,
    which the exiting agent would not live to see."""
    monkeypatch.setattr(cancel, "KILL_GROUP_AFTER_SECONDS", LEFTOVER_SECONDS)
    pid_file = tmp_path / "pid"
    command = _borg_leaving_a_process(
        "stdout", f'echo $$ > "{pid_file}"; exec sleep {LEFTOVER_SECONDS}'
    )
    real_join = threading.Thread.join
    interrupted = []

    def join(self, timeout=None):
        if timeout is not None and timeout > 60 and not interrupted:
            interrupted.append(self)
            time.sleep(1)  # Borg has exited; the leftover holds stdout
            raise KeyboardInterrupt
        return real_join(self, timeout)

    monkeypatch.setattr(threading.Thread, "join", join)

    with pytest.raises(KeyboardInterrupt):
        _run_captured(command, dict(os.environ), timeout=300)

    pid = int(pid_file.read_text())
    time.sleep(0.2)  # the kill lands; its reaping is the new parent's
    assert not _running(pid)


def test_output_the_locale_cannot_decode_fails_the_run():
    """As it failed `subprocess.run(text=True)`: not an empty answer."""
    stream = types.SimpleNamespace(encoding="utf-8", errors="strict")

    with pytest.raises(UnicodeDecodeError):
        repository_ops._captured_output([b"\xff"], stream, object(), True)

    assert (
        repository_ops._captured_output([b"a\r\nb"], stream, object(), True) == "a\nb"
    )
    # a character a leftover process began before the exit's count and
    # ended after it
    assert (
        repository_ops._captured_output(
            [b"ok \xc3", b"\xa9\n"], stream, object(), True, own_bytes=4
        )
        == "ok \u00e9\n"
    )
    # the reads stopped after the grace inside a character a leftover
    # process began before the exit; bytes before the cut stay strict
    assert (
        repository_ops._captured_output(
            [b"ok \xc3"], stream, object(), True, cut_short=True
        )
        == "ok \ufffd"
    )
    with pytest.raises(UnicodeDecodeError):
        repository_ops._captured_output(
            [b"\xff ok \xc3"], stream, object(), True, cut_short=True
        )


def test_the_kill_line_does_not_take_an_output_lines_place(monkeypatch):
    """Log lines are kept by their sequence number: two with the same one
    would cost a line."""

    class SequenceClient(RecordingClient):
        def __init__(self):
            super().__init__()
            self.sequences = []

        def send_log(self, job_id, *, sequence, stream, message):
            self.sequences.append(sequence)
            super().send_log(job_id, sequence=sequence, stream=stream, message=message)

    for job_kind, operation in [("repository.break_lock", {}), _BASE64_EXTRACT]:
        client = SequenceClient()
        _run_repository_job(
            monkeypatch,
            client,
            job_kind,
            operation,
            _borg_leaving_a_process("both", rc=2),
        )
        assert client.was_told_of_the_kill(job_kind)
        assert len(client.sequences) == len(set(client.sequences))


# --- backup.create -----------------------------------------------------------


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


@pytest.mark.parametrize("keeps", ["stdout", "stderr"])
def test_a_backup_keeps_borgs_success(monkeypatch, keeps):
    """stdout carries the result document, which Borg wrote whole before
    it exited; stderr is the progress stream the worker reads line by
    line."""
    monkeypatch.setattr(
        backup.BackupCreatePayload,
        "build_command",
        lambda self: _borg_leaving_a_process(keeps),
    )
    client = RecordingClient()
    started = time.monotonic()

    result = execute_backup_create_job(
        _backup_job(37), client, should_cancel=lambda: False
    )

    assert time.monotonic() - started < REPORT_WITHIN
    assert result.status == "completed"
    assert ("log", "stderr", "borg said so") in client.calls
    assert client.was_told_of_the_kill("backup.create")
    assert client.kinds()[-1] == "complete"


@pytest.mark.parametrize("keeps", ["stdout", "stderr"])
def test_a_backup_finishes_with_a_detached_pipe_holder(monkeypatch, tmp_path, keeps):
    monkeypatch.setattr(backup, "KILL_GROUP_AFTER_SECONDS", GRACE, raising=False)
    pid_file = tmp_path / "holder.pid"
    monkeypatch.setattr(
        backup.BackupCreatePayload,
        "build_command",
        lambda self: _borg_leaving_detached_holder(pid_file, keeps),
    )
    client = RecordingClient()
    started = time.monotonic()
    try:
        result = execute_backup_create_job(
            _backup_job(37), client, should_cancel=lambda: False
        )
    finally:
        _end_detached_holder(pid_file)

    assert time.monotonic() - started < 3
    assert result.status == "completed"
    assert client.kinds()[-1] == "complete"


# --- script.run --------------------------------------------------------------


@pytest.mark.parametrize("kept", ["1", "2"], ids=["holds-stdout", "holds-stderr"])
def test_a_script_is_reported_and_what_it_started_runs_on(tmp_path, monkeypatch, kept):
    """The script exits and leaves a background process that still holds
    one of its pipes. The run is reported with what the script wrote; the
    process is neither ended nor cut off from the pipe it writes to."""
    monkeypatch.setenv("BORG_UI_AGENT_SCRIPTS_DIR", str(tmp_path))
    go = tmp_path / "go"
    wrote = tmp_path / "wrote"
    dropped = {"1": "2", "2": "1"}[kept]
    script = tmp_path / "leaves-a-process.sh"
    script.write_text(
        "#!/bin/sh\n"
        f'( {_wait_for(go)} echo late >&{kept} && touch "{wrote}" ) '
        f"{dropped}>/dev/null &\n"
        "echo ready\n"
        "exit 3\n"
    )
    script.chmod(0o755)
    client = RecordingClient()
    started = time.monotonic()

    result = execute_script_run_job(
        {"id": 38, "payload": {"script": {"name": "leaves-a-process.sh"}}},
        client,
        should_cancel=lambda: False,
    )

    assert time.monotonic() - started < REPORT_WITHIN
    assert result.status == "completed"
    kind, report = client.calls[-1]
    assert kind == "complete"
    assert report == {"return_code": 3, "stdout": "ready", "stderr": ""}
    assert any(
        stream == "stderr" and "is left running" in message
        for _, stream, message in client.calls[:-1]
    )

    # An agent that runs one job and exits waits for the pipe first, and
    # says for which job.
    said: list[str] = []
    waiting = threading.Thread(
        target=scripts.wait_for_left_output, args=(said.append,), daemon=True
    )
    waiting.start()
    waiting.join(GRACE)
    assert waiting.is_alive()
    assert len(said) == 1 and "Waiting up to" in said[0] and "job 38" in said[0]

    # Its write must still succeed: a closed pipe would end it instead.
    go.touch()
    deadline = time.monotonic() + REPORT_WITHIN
    while not wrote.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert wrote.exists()
    assert client.calls[-1] == ("complete", report)
    waiting.join(REPORT_WITHIN)
    assert not waiting.is_alive()
    # The pipe ended within the wait: there is nothing more to say.
    assert len(said) == 1


def test_an_agent_about_to_exit_waits_for_a_left_pipe_only_so_long(
    tmp_path, monkeypatch
):
    """`borg-ui-agent once` must end though the process a script left holds
    its output for longer: the wait has a bound, names the job at its start
    and says at its end that the process loses the pipe. The process itself
    is not touched."""
    monkeypatch.setenv("BORG_UI_AGENT_SCRIPTS_DIR", str(tmp_path))
    monkeypatch.setattr(scripts, "LEFT_OUTPUT_WAIT_SECONDS", GRACE)
    pid_file = tmp_path / "pid"
    script = tmp_path / "leaves-a-holder.sh"
    script.write_text(
        "#!/bin/sh\n"
        f"sleep {LEFTOVER_SECONDS} 2>/dev/null &\n"
        f'echo $! > "{pid_file}"\n'
        "echo ready\n"
    )
    script.chmod(0o755)
    execute_script_run_job(
        {"id": 43, "payload": {"script": {"name": "leaves-a-holder.sh"}}},
        RecordingClient(),
        should_cancel=lambda: False,
    )
    holder = int(pid_file.read_text())
    said: list[str] = []
    started = time.monotonic()

    try:
        scripts.wait_for_left_output(said.append)

        assert GRACE <= time.monotonic() - started < REPORT_WITHIN
        assert len(said) == 2
        assert "Waiting up to 0.5s" in said[0] and "job 43" in said[0]
        assert "Not waiting any longer" in said[1] and "job 43" in said[1]
        os.kill(holder, 0)  # still there
    finally:
        os.kill(holder, signal.SIGKILL)


def test_an_agent_about_to_exit_with_no_left_pipe_says_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("BORG_UI_AGENT_SCRIPTS_DIR", str(tmp_path))
    script = tmp_path / "leaves-nothing.sh"
    script.write_text("#!/bin/sh\necho ready\n")
    script.chmod(0o755)
    execute_script_run_job(
        {"id": 44, "payload": {"script": {"name": "leaves-nothing.sh"}}},
        RecordingClient(),
        should_cancel=lambda: False,
    )
    said: list[str] = []
    started = time.monotonic()

    scripts.wait_for_left_output(said.append)

    assert said == []
    assert time.monotonic() - started < GRACE


def test_once_prints_its_result_before_the_wait_and_the_wait_to_stderr(
    monkeypatch, capsys
):
    """The result is on stdout as before; what the wait says goes to stderr
    and so does not change what a caller reads from `once`."""

    class _Runtime:
        def __init__(self, config):
            pass

        def run_once(self):
            return scripts.ScriptRunResult(job_id=45, status="completed")

    def _wait(say):
        assert capsys.readouterr().out == "Job 45: completed\n"
        say("waiting for job 45")

    monkeypatch.setattr(cli, "load_config", lambda path: object())
    monkeypatch.setattr(cli, "AgentRuntime", _Runtime)
    monkeypatch.setattr(cli, "wait_for_left_output", _wait)

    assert cli._once(argparse.Namespace(config=None)) == 0

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "waiting for job 45\n"


def test_a_scripts_last_line_without_a_newline_is_reported(tmp_path, monkeypatch):
    """The reader has it in hand though the pipe, which a background
    process holds, has not ended."""
    monkeypatch.setenv("BORG_UI_AGENT_SCRIPTS_DIR", str(tmp_path))
    script = tmp_path / "no-newline.sh"
    script.write_text(
        f"#!/bin/sh\nsleep {LEFTOVER_SECONDS} 2>/dev/null &\nprintf ready\n"
    )
    script.chmod(0o755)
    client = RecordingClient()
    started = time.monotonic()

    execute_script_run_job(
        {"id": 40, "payload": {"script": {"name": "no-newline.sh"}}},
        client,
        should_cancel=lambda: False,
    )

    assert time.monotonic() - started < REPORT_WITHIN
    assert client.calls[-1] == (
        "complete",
        {"return_code": 0, "stdout": "ready", "stderr": ""},
    )
    assert ("log", "stdout", "ready") in client.calls


def test_a_cancelled_scripts_pipes_are_closed_on_what_survived(tmp_path, monkeypatch):
    """A cancel is not a natural end: a child that ignored the SIGTERM and
    writes on finds the pipe closed, as before."""
    monkeypatch.setenv("BORG_UI_AGENT_SCRIPTS_DIR", str(tmp_path))
    monkeypatch.setattr(scripts, "_CANCEL_JOIN_TIMEOUT", GRACE)
    writing = tmp_path / "writing"
    refused = tmp_path / "refused"
    polls = LEFTOVER_SECONDS * 20
    script = tmp_path / "deaf-child.sh"
    script.write_text(
        "#!/bin/sh\n"
        "( trap '' TERM PIPE; i=0; "
        f'while [ $i -lt {polls} ] && echo x 2>/dev/null; do touch "{writing}"; '
        f'sleep 0.05; i=$((i+1)); done; [ $i -lt {polls} ] && touch "{refused}" ) &\n'
        f"sleep {LEFTOVER_SECONDS}\n"
    )
    script.chmod(0o755)
    client = RecordingClient()

    result = execute_script_run_job(
        {"id": 44, "payload": {"script": {"name": "deaf-child.sh"}}},
        client,
        should_cancel=writing.exists,
    )

    assert result.status == "canceled"
    assert client.calls[-1] == ("cancel", 44)
    deadline = time.monotonic() + REPORT_WITHIN
    while not refused.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert refused.exists()


def test_a_script_line_over_the_budget_in_bytes_is_logged_whole(tmp_path, monkeypatch):
    """Characters of several bytes: the line fits the budget counted in
    characters and is over it in bytes."""
    monkeypatch.setenv("BORG_UI_AGENT_SCRIPTS_DIR", str(tmp_path))
    budget = scripts._MAX_LOG_MESSAGE_BYTES
    count = budget // 2 + 1000
    script = tmp_path / "wide-line.sh"
    script.write_text(
        f"#!/bin/sh\nexec {sys.executable} -c "
        f'\'import sys; sys.stdout.buffer.write(b"\\xc3\\xa9" * {count} + b"\\n")\'\n'
    )
    script.chmod(0o755)
    client = RecordingClient()

    execute_script_run_job(
        {"id": 45, "payload": {"script": {"name": "wide-line.sh"}}},
        client,
        should_cancel=lambda: False,
    )

    logged = [call[2] for call in client.calls if call[:2] == ("log", "stdout")]
    logged = [message for message in logged if not message.startswith("Starting")]
    assert all(len(message.encode()) <= budget for message in logged)
    assert "".join(logged) == "\u00e9" * count
    assert client.calls[-1][1]["stdout"] == "\u00e9" * count


def test_a_scripts_last_carriage_return_ends_its_line(tmp_path, monkeypatch):
    """As at a pipe's end: the carriage return is the line's end, not a
    part of it."""
    monkeypatch.setenv("BORG_UI_AGENT_SCRIPTS_DIR", str(tmp_path))
    script = tmp_path / "carriage-return.sh"
    script.write_text(
        f"#!/bin/sh\nsleep {LEFTOVER_SECONDS} 2>/dev/null &\nprintf 'ready\\r'\n"
    )
    script.chmod(0o755)
    client = RecordingClient()

    execute_script_run_job(
        {"id": 47, "payload": {"script": {"name": "carriage-return.sh"}}},
        client,
        should_cancel=lambda: False,
    )

    assert client.calls[-1][1]["stdout"] == "ready"
    assert ("log", "stdout", "ready") in client.calls


def test_a_scripts_cut_off_character_is_reported(tmp_path, monkeypatch):
    """Output that ends inside a UTF-8 character shows as it does at a
    pipe's end, though the pipe has not ended."""
    monkeypatch.setenv("BORG_UI_AGENT_SCRIPTS_DIR", str(tmp_path))
    script = tmp_path / "cut-off.sh"
    script.write_text(
        f"#!/bin/sh\nsleep {LEFTOVER_SECONDS} 2>/dev/null &\nprintf 'ok\\303'\n"
    )
    script.chmod(0o755)
    client = RecordingClient()

    execute_script_run_job(
        {"id": 43, "payload": {"script": {"name": "cut-off.sh"}}},
        client,
        should_cancel=lambda: False,
    )

    assert client.calls[-1][1]["stdout"] == "ok\ufffd"


def test_a_long_script_line_is_logged_whole_in_pieces(tmp_path, monkeypatch):
    """A line longer than a log message's budget, with its newline in a
    later read than its start: every character is logged."""
    monkeypatch.setenv("BORG_UI_AGENT_SCRIPTS_DIR", str(tmp_path))
    budget = scripts._MAX_LOG_MESSAGE_BYTES
    script = tmp_path / "long-line.sh"
    script.write_text(
        "#!/bin/sh\n"
        f"head -c {budget - 4096} /dev/zero | tr '\\0' a\n"
        "sleep 0.3\n"
        "head -c 8192 /dev/zero | tr '\\0' b\n"
        "echo\n"
        "echo end\n"
    )
    script.chmod(0o755)
    client = RecordingClient()

    execute_script_run_job(
        {"id": 42, "payload": {"script": {"name": "long-line.sh"}}},
        client,
        should_cancel=lambda: False,
    )

    logged = [call[2] for call in client.calls if call[:2] == ("log", "stdout")]
    logged = [message for message in logged if not message.startswith("Starting")]
    line = "a" * (budget - 4096) + "b" * 8192
    assert all(len(message) <= budget for message in logged)
    assert "".join(logged) == line + "end"
    # The pieces are the log's; the run's output keeps the line.
    assert client.calls[-1][1]["stdout"] == line + "\nend"


def test_a_reader_behind_on_its_log_lines_is_not_a_held_pipe(tmp_path, monkeypatch):
    """The script has exited and its output is still going out, slower
    than the wait for a held pipe: nothing holds the pipe, and nothing of
    the output may be dropped."""
    monkeypatch.setenv("BORG_UI_AGENT_SCRIPTS_DIR", str(tmp_path))
    monkeypatch.setattr(scripts, "_OUTPUT_WAIT_AFTER_EXIT", 0.2)
    script = tmp_path / "many-lines.sh"
    script.write_text("#!/bin/sh\nfor i in 1 2 3 4 5 6 7 8; do echo line $i; done\n")
    script.chmod(0o755)

    class SlowClient(RecordingClient):
        def send_log(self, job_id, *, sequence, stream, message):
            time.sleep(0.2)
            super().send_log(job_id, sequence=sequence, stream=stream, message=message)

    client = SlowClient()

    execute_script_run_job(
        {"id": 41, "payload": {"script": {"name": "many-lines.sh"}}},
        client,
        should_cancel=lambda: False,
    )

    kind, report = client.calls[-1]
    assert kind == "complete"
    assert report["stdout"].splitlines() == [f"line {i}" for i in range(1, 9)]
    assert not any("is left running" in call[2] for call in client.calls[:-1])


def test_no_log_line_of_a_script_follows_its_report(tmp_path, monkeypatch):
    """A background process writes on while the run is reported, and the
    log lines go out slowly: what was captured is logged before the
    report, and nothing is logged after it."""
    monkeypatch.setenv("BORG_UI_AGENT_SCRIPTS_DIR", str(tmp_path))
    polls = LEFTOVER_SECONDS * 20
    script = tmp_path / "chatty-child.sh"
    script.write_text(
        "#!/bin/sh\n"
        f"( i=0; while [ $i -lt {polls} ]; do echo more; sleep 0.05; "
        "i=$((i+1)); done ) &\n"
        "echo ready\n"
    )
    script.chmod(0o755)

    class SlowClient(RecordingClient):
        def send_log(self, job_id, *, sequence, stream, message):
            time.sleep(0.02)
            super().send_log(job_id, sequence=sequence, stream=stream, message=message)

    client = SlowClient()
    started = time.monotonic()

    execute_script_run_job(
        {"id": 46, "payload": {"script": {"name": "chatty-child.sh"}}},
        client,
        should_cancel=lambda: False,
    )

    assert time.monotonic() - started < REPORT_WITHIN
    time.sleep(GRACE)
    kind, report = client.calls[-1]
    assert kind == "complete"
    assert "is left running" in client.calls[-2][2]
    logged = [call[2] for call in client.calls if call[:2] == ("log", "stdout")]
    logged = [message for message in logged if not message.startswith("Starting")]
    assert report["stdout"].split("\n") == logged


def test_a_script_that_leaves_nothing_is_reported_at_once(tmp_path, monkeypatch):
    monkeypatch.setenv("BORG_UI_AGENT_SCRIPTS_DIR", str(tmp_path))
    monkeypatch.setattr(scripts, "_OUTPUT_WAIT_AFTER_EXIT", LEFTOVER_SECONDS)
    script = tmp_path / "plain.sh"
    script.write_text("#!/bin/sh\necho ready\necho careful >&2\n")
    script.chmod(0o755)
    client = RecordingClient()
    started = time.monotonic()

    execute_script_run_job(
        {"id": 39, "payload": {"script": {"name": "plain.sh"}}},
        client,
        should_cancel=lambda: False,
    )

    assert time.monotonic() - started < REPORT_WITHIN
    assert client.calls[-1] == (
        "complete",
        {"return_code": 0, "stdout": "ready", "stderr": "careful"},
    )
    assert not any("is left running" in call[2] for call in client.calls[:-1])


# --- the watch and the counted pipe ----------------------------------------


def _group_signals(monkeypatch) -> list[int]:
    sent: list[int] = []
    killpg = os.killpg

    def recording_killpg(pgid, sig):
        sent.append(sig)
        return killpg(pgid, sig)

    monkeypatch.setattr(cancel.os, "killpg", recording_killpg)
    return sent


def test_a_worker_done_soon_after_the_exit_gets_no_probe(monkeypatch):
    """The usual case: the group of a process whose worker finished is not
    looked at, its id may be another group's by then."""
    sent = _group_signals(monkeypatch)
    monkeypatch.setattr(cancel, "CANCEL_POLL_SECONDS", 0.05)
    process = subprocess.Popen(["true"], start_new_session=True)
    process.wait()
    done = threading.Event()
    # Set before the watch starts, so that no load on the machine lets the
    # watch look first; a watch that ignored it would probe ten times over.
    done.set()
    killed = start_leftover_watch(process, done)

    time.sleep(GRACE)

    assert sent == []
    assert not killed.is_set()


def test_a_process_that_left_nothing_is_not_signalled(monkeypatch):
    """The worker is slow for a reason of its own; the group is empty."""
    sent = _group_signals(monkeypatch)
    monkeypatch.setattr(cancel, "CANCEL_POLL_SECONDS", 0.05)
    process = subprocess.Popen(["true"], start_new_session=True)
    done = threading.Event()
    killed = start_leftover_watch(process, done)

    process.wait()
    time.sleep(GRACE * 3)
    done.set()

    assert not killed.is_set()
    assert set(sent) <= {0}


def test_a_counted_pipe_tells_what_was_written_from_what_was_read():
    read_end, write_end = os.pipe()
    try:
        pipe = CountedPipe(read_end)
        os.write(write_end, b"hello")
        assert pipe.written() == 5
        assert pipe.read_ready(3) == b"hel"
        assert (pipe.bytes_read, pipe.written()) == (3, 5)
        assert pipe.read_after_exit() == 0
        pipe.note_written()
        os.write(write_end, b", you")
        assert pipe.written() == 10
        assert pipe.read_ready(100) == b"lo, you"
        assert pipe.bytes_read == pipe.written() == 10
        assert pipe.read_after_exit() == 5
        pipe.close()
        assert pipe.written() is None
        assert pipe.read_ready(1) == b""
    finally:
        os.close(read_end)
        os.close(write_end)


def test_an_unpadded_read_returns_what_the_pipe_has():
    """Not only once the block is full or the pipe ended: a process that
    holds the pipe open must not hold the command's last bytes back."""
    read_end, write_end = os.pipe()
    with os.fdopen(read_end, "rb") as stream, os.fdopen(write_end, "wb") as writer:
        reader = _ActivityTrackingReader(stream)
        writer.write(b"the key")
        writer.flush()
        # On a thread: a read that waits for the block or the end would
        # hang the test instead of failing it.
        got: list[bytes] = []
        reading = threading.Thread(
            target=lambda: got.append(reader.read(65536)), daemon=True
        )
        reading.start()
        reading.join(REPORT_WITHIN)

        assert got == [b"the key"]
        assert reader.bytes_read == 7
