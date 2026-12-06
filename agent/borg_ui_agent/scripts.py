"""Agent-side pre/post backup scripts.

The agent — not the server — owns the security boundary here. The server never
sends a path: it sends a bare script *name*, and the agent will only run a script
that is present in **one configured location on the agent** (its allow-list). How
that directory gets populated (a config-management drop, a mounted ConfigMap, …)
is out of scope; the agent only trusts what it finds there.

Kubernetes projected/ConfigMap volumes expose each key as a symlink into a hidden
``..data`` snapshot directory, so the allow-list check accepts symlinks that
resolve *within* the scripts directory tree while rejecting anything that escapes
it (``..`` traversal, absolute paths, symlinks pointing outside the tree).

Execution follows the same contract as the borg job handlers: ``stdout`` and
``stderr`` are kept strictly separate, both are streamed to the server as logs,
and the resolved ``return_code`` is reported back. The server classifies the
outcome (``0`` success, ``1`` warning, ``>1`` failure) — the agent only reports
the facts.
"""

from __future__ import annotations

import codecs
import io
import os
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from agent.borg_ui_agent.backup import _terminate_process
from agent.borg_ui_agent.children import track_child
from agent.borg_ui_agent.cancel import (
    CANCEL_POLL_SECONDS,
    KEEPALIVE_SECONDS,
    cancel_requested,
    kill_process_group,
    wait_for_process_group_stop,
)
from agent.borg_ui_agent.paths import default_config_dir, is_darwin
from agent.borg_ui_agent.pipes import CountedPipe

DEFAULT_SCRIPTS_DIR = "/etc/borg-ui-agent/scripts.d"


def default_scripts_dir() -> str:
    """The allow-list sits beside config.toml where the agent runs per user."""
    if is_darwin():
        return str(default_config_dir() / "scripts.d")
    return DEFAULT_SCRIPTS_DIR


# Cap the stdout/stderr copied into the terminal result so a chatty script can't
# produce an oversized control-channel frame. The full output is still streamed
# line-by-line as job logs.
_MAX_CAPTURED_BYTES = 256 * 1024

# Cap a *single* streamed log line, independent of the aggregate result cap above.
# Also the per-read bound: readline(_MAX_LOG_MESSAGE_BYTES) stops a newline-free
# multi-MB stream from being buffered whole into one string before truncation.
_MAX_LOG_MESSAGE_BYTES = 64 * 1024

# Bound the cancel-path pump-thread joins: if a descendant keeps the pipe FDs
# open the daemon pump threads could otherwise hang cancellation forever.
_CANCEL_JOIN_TIMEOUT = 5.0

# How long a script's output pipe may stay open once the script itself has
# exited and all it wrote is read. A process the script started can hold
# the pipe for as long as it lives; the run is reported without it after
# this.
_OUTPUT_WAIT_AFTER_EXIT = 10.0


def _truncate_utf8(text: str, max_bytes: int) -> str:
    """Truncate ``text`` to at most ``max_bytes`` UTF-8 bytes, dropping any
    partial trailing character."""
    encoded = text.encode("utf-8", "replace")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", "ignore")


class ScriptNotAllowed(Exception):
    """A requested script name is not in the agent's allow-list."""


@dataclass(frozen=True)
class ScriptRunResult:
    job_id: int
    status: str
    return_code: Optional[int] = None
    message: str = ""


def scripts_dir() -> Path:
    """The single configured location the agent treats as its allow-list."""
    return Path(
        os.environ.get("BORG_UI_AGENT_SCRIPTS_DIR") or default_scripts_dir()
    ).resolve()


def _is_within(path: Path, root: Path) -> bool:
    """True if the *real* ``path`` sits inside the ``root`` tree (root excluded)."""
    try:
        real = Path(os.path.realpath(path))
    except (OSError, ValueError):
        return False
    try:
        real.relative_to(root)
    except ValueError:
        return False
    return real != root


def _is_runnable(entry_path: Path, root: Path) -> bool:
    # realpath()/is_file()/os.access() raise ValueError on a malformed name (e.g.
    # an embedded null byte, which slips past the basename checks). Such a name
    # must be rejected as "not runnable", not crash the polling handler.
    try:
        real = Path(os.path.realpath(entry_path))
        return (
            _is_within(entry_path, root)
            and real.is_file()
            and os.access(entry_path, os.X_OK)
        )
    except (OSError, ValueError):
        return False


def _read_description(real_path: Path) -> Optional[str]:
    """Optional one-line description from a leading ``# borg-ui: <text>`` comment."""
    try:
        with open(real_path, encoding="utf-8", errors="replace") as handle:
            for _ in range(20):
                # Cap the read: only a short marker is expected, and a binary in
                # the allow-list dir could otherwise stream an arbitrarily long
                # "line" into memory.
                line = handle.readline(4096)
                if not line:
                    break
                stripped = line.strip()
                marker = "# borg-ui:"
                if stripped.startswith(marker):
                    text = stripped[len(marker) :].strip()
                    if text:
                        return text
    except OSError:
        return None
    return None


def list_allowed_scripts() -> list[dict[str, Any]]:
    """The scripts the agent publishes: executable regular files that live in the
    configured directory (following the ConfigMap ``..data`` symlink indirection),
    sorted by name. Never raises — an unreadable/absent directory yields ``[]``."""
    root = scripts_dir()
    scripts: list[dict[str, Any]] = []
    try:
        entries = list(os.scandir(root))
    except OSError:
        return []
    for entry in entries:
        name = entry.name
        # Skip Kubernetes projected-volume internals (``..data``, ``..2026_…``)
        # and any hidden files.
        if name.startswith("."):
            continue
        entry_path = Path(entry.path)
        if not _is_runnable(entry_path, root):
            continue
        item: dict[str, Any] = {"name": name}
        description = _read_description(Path(os.path.realpath(entry_path)))
        if description:
            item["description"] = description
        scripts.append(item)
    scripts.sort(key=lambda item: item["name"])
    return scripts


def resolve_allowed_script(name: Any) -> Path:
    """Map a server-supplied script *name* to a real, runnable path in the
    allow-list, or raise :class:`ScriptNotAllowed`. This is the single
    enforcement point — it never trusts a path, only a bare filename."""
    if not isinstance(name, str) or not name.strip():
        raise ScriptNotAllowed("missing script name")
    name = name.strip()
    # A name must be a bare filename: no directory components, no traversal, not
    # hidden (which also excludes the ``..data`` volume internals).
    if name in (".", "..") or name.startswith("."):
        raise ScriptNotAllowed(f"invalid script name: {name!r}")
    if (
        name != os.path.basename(name)
        or os.sep in name
        or (os.altsep and os.altsep in name)
    ):
        raise ScriptNotAllowed(f"invalid script name: {name!r}")

    root = scripts_dir()
    candidate = root / name
    if not _is_runnable(candidate, root):
        raise ScriptNotAllowed(f"script not in allow-list: {name!r}")
    return Path(os.path.realpath(candidate))


def _build_env(payload_env: Any) -> dict[str, str]:
    # Allow-listed scripts are operator-provided and trusted, and often need the
    # agent's own environment to do their job (e.g. cluster DB dumps read
    # DB_BACKUP_LOCATION, DB configs, BORG_* vars) — exactly like the cronjob path
    # and `borg create` run them. Run with the agent's full environment, with the
    # server-provided BORG_UI_* context layered on top.
    env = os.environ.copy()
    if isinstance(payload_env, dict):
        for key, value in payload_env.items():
            # Only the documented BORG_UI_* context may be layered on top — the
            # server must not be able to override arbitrary execution-environment
            # vars (PATH, LD_PRELOAD, PYTHONPATH, …) for a trusted allow-listed
            # script. The agent owns the environment boundary. Also skip entries
            # that would make Popen(env=...) raise ValueError (NUL bytes, or "="
            # in the key).
            if (
                isinstance(key, str)
                and isinstance(value, str)
                and key.startswith("BORG_UI_")
                and "=" not in key
                and "\x00" not in key
                and "\x00" not in value
            ):
                env[key] = value
    return env


def _bounded_append(buffer: list[str], size: list[int], line: str) -> None:
    # Enforce the cap per append, in BYTES (multibyte output must not exceed the
    # byte budget), truncating a single oversized line to the remaining budget so
    # one huge line can't blow past _MAX_CAPTURED_BYTES.
    remaining = _MAX_CAPTURED_BYTES - size[0]
    if remaining <= 0:
        return
    encoded = line.encode("utf-8", "replace")
    if len(encoded) + 1 > remaining:
        line = _truncate_utf8(line, remaining)
        encoded = line.encode("utf-8", "replace")
    size[0] += len(encoded) + 1
    buffer.append(line)


def _bounded_extend(buffer: list[str], size: list[int], text: str) -> None:
    """`_bounded_append` for more of the buffer's last line."""
    remaining = _MAX_CAPTURED_BYTES - size[0]
    if remaining <= 0:
        return
    encoded = text.encode("utf-8", "replace")
    if len(encoded) > remaining:
        # The capture ends here: a byte the cut left over must not take a
        # later piece and skip this one.
        buffer[-1] += _truncate_utf8(text, remaining)
        size[0] = _MAX_CAPTURED_BYTES
        return
    size[0] += len(encoded)
    buffer[-1] += text


# How long an agent process about to exit waits for the pipes its runs left
# open. A run of `borg-ui-agent once` that never ended would hold up the next.
LEFT_OUTPUT_WAIT_SECONDS = 60.0

# The readers of pipes that outlived their run's report (`_OutputReader`),
# each with its job, for `wait_for_left_output`.
_left_readers: list[tuple[int, threading.Thread]] = []
_left_readers_lock = threading.Lock()


def wait_for_left_output(say: Callable[[str], None]) -> None:
    """Wait for the pipes that reported runs left open to end, for at most
    LEFT_OUTPUT_WAIT_SECONDS. For an agent process about to exit: its exit
    closes those pipes, and a background process a script started then fails
    at its next write to one. `say` is told what is waited for and what the
    wait ended on, so that neither goes unseen."""
    with _left_readers_lock:
        left = [
            (job_id, thread) for job_id, thread in _left_readers if thread.is_alive()
        ]
    if not left:
        return

    def _jobs(readers: list[tuple[int, threading.Thread]]) -> str:
        ids = sorted({job_id for job_id, _ in readers})
        return ("job " if len(ids) == 1 else "jobs ") + ", ".join(map(str, ids))

    say(
        f"Waiting up to {LEFT_OUTPUT_WAIT_SECONDS:g}s for a process that the "
        f"script of {_jobs(left)} left running: it still holds the script's output"
    )
    deadline = time.monotonic() + LEFT_OUTPUT_WAIT_SECONDS
    for _, thread in left:
        thread.join(max(0.0, deadline - time.monotonic()))
    held = [(job_id, thread) for job_id, thread in left if thread.is_alive()]
    if held:
        say(
            f"Not waiting any longer for the process that the script of "
            f"{_jobs(held)} left running: it stays, and its next write to the "
            "script's output fails"
        )


def _pieces(line: str) -> list[str]:
    """`line` in pieces of at most the frame budget in UTF-8, cut between
    characters; itself when it fits."""
    encoded = line.encode("utf-8", "replace")
    if len(encoded) <= _MAX_LOG_MESSAGE_BYTES:
        return [line]
    pieces: list[str] = []
    start = 0
    while start < len(encoded):
        end = min(start + _MAX_LOG_MESSAGE_BYTES, len(encoded))
        # Not inside a character: its continuation bytes are 0b10xxxxxx.
        while end < len(encoded) and encoded[end] & 0xC0 == 0x80:
            end -= 1
        pieces.append(encoded[start:end].decode("utf-8", "replace"))
        start = end
    return pieces


class _OutputReader:
    """One of a script's output pipes, read on a thread into job log lines
    and a bounded capture.

    Read in chunks, not lines: a last line without its newline is then in
    hand when the run is reported while the pipe is still open. And
    counted (`CountedPipe`): once the script has exited, `has_the_scripts`
    says whether all it wrote is captured and logged, however slowly the
    log lines go out, so a process the script left holding the pipe is
    told from a reader that is merely behind.

    `changed` guards the state and is notified when it moves. A reader that
    was `leave`-d drops what it reads from then on and closes the pipe at
    its end. One that was `stop`-ped ends without reading on."""

    def __init__(
        self,
        name: str,
        pipe: Any,
        log: Callable[[str, str], None],
        changed: threading.Condition,
    ):
        self.name = name
        self._pipe = pipe
        self._log = log
        self._changed = changed
        self._counted = CountedPipe.of(pipe) if pipe is not None else None
        self._captured: list[str] = []
        self._captured_size = [0]
        self._partial = ""
        # As the pipe's own text layer would: tolerant of bytes that are not
        # UTF-8 (they must not end the reader, which would leave the pipe
        # to fill up), and any line ending is a newline.
        self._decoder = io.IncrementalNewlineDecoder(
            codecs.getincrementaldecoder("utf-8")("replace"), translate=True
        )
        self._handled = 0  # bytes read whose lines are captured and logged
        self._left = False
        self._stopped = False
        self._sending = False  # captured lines are on their way to the log
        self._line_open = False  # the last captured line has not ended yet
        self.ended = pipe is None
        self.thread = threading.Thread(target=self._run, daemon=True)
        if pipe is not None:
            self.thread.start()

    def _read(self) -> Optional[bytes]:
        """The next chunk, empty at the pipe's end; None once stopped."""
        try:
            if self._counted is not None:
                # A reader that may still be stopped looks up once a period;
                # one that was left reads until the pipe ends.
                while not self._counted.wait_readable(
                    None if self._left else CANCEL_POLL_SECONDS
                ):
                    if self._stopped:
                        return None
                if self._stopped:
                    return None
                return self._counted.read_ready(_MAX_LOG_MESSAGE_BYTES)
            return self._pipe.buffer.read1(_MAX_LOG_MESSAGE_BYTES)
        except (OSError, ValueError):
            return b""

    def _run(self) -> None:
        while True:
            data = self._read()
            if data is None:
                with self._changed:
                    self.ended = True
                    self._changed.notify_all()
                return
            messages: list[str] = []
            with self._changed:
                if not self._left:
                    text = self._decoder.decode(data, final=not data)
                    *lines, self._partial = (self._partial + text).split("\n")
                    for line in lines:
                        messages.extend(self._take(line, ends_line=True))
                    # A stream without newlines is taken in chunks instead of
                    # growing without a bound.
                    while len(self._partial) >= _MAX_LOG_MESSAGE_BYTES:
                        chunk = self._partial[:_MAX_LOG_MESSAGE_BYTES]
                        self._partial = self._partial[_MAX_LOG_MESSAGE_BYTES:]
                        messages.extend(self._take(chunk, ends_line=False))
                    if not data and self._partial:
                        messages.extend(self._take(self._partial, ends_line=True))
                        self._partial = ""
                    self._sending = bool(messages)
            for message in messages:
                try:
                    self._log(self.name, message)
                except Exception:
                    # A log-delivery failure must not stop draining — a full
                    # pipe would otherwise block the child process forever.
                    pass
            with self._changed:
                self._sending = False
                if self._counted is not None:
                    self._handled = self._counted.bytes_read
                if not data:
                    self.ended = True
                    left = self._left
                self._changed.notify_all()
            if not data:
                break
        if left:
            self.close()

    def _take(self, text: str, *, ends_line: bool) -> list[str]:
        """Capture `text`, a line or the next part of one, and return its
        log messages. The capture keeps the script's lines as they are; a
        log message has a budget, so a longer line goes out in pieces."""
        continues = self._line_open
        if continues and self._captured:
            _bounded_extend(self._captured, self._captured_size, text)
        else:
            _bounded_append(self._captured, self._captured_size, text)
        self._line_open = not ends_line
        if continues and not text:
            return []  # only the newline of a line already sent
        return _pieces(text)

    def join(self, timeout: float) -> None:
        if self.thread.ident is not None:
            self.thread.join(timeout)

    def stop(self) -> None:
        """End the reader within a poll period, wherever the pipe is."""
        self._stopped = True

    def note_exit(self) -> None:
        """The script has exited: what the pipe has seen so far is its."""
        if self._counted is not None:
            self._counted.note_written()

    def has_the_scripts(self) -> bool:
        """Whether all the script wrote is captured and logged, and nothing
        captured since is still on its way to the log: the run's report
        comes after every log line of what it holds. Never where the pipe
        cannot be counted: the reader's end is the only sign."""
        if self._counted is None or self._counted.written_at_exit is None:
            return False
        return not self._sending and self._handled >= self._counted.written_at_exit

    def leave(self) -> list[str]:
        """Stop capturing. Returns the log messages of what is captured
        here and not logged yet: the last line if it had no newline."""
        self._left = True
        # What the decoder still holds is the script's too, as at the
        # pipe's end: the start of a character whose rest never came, or a
        # carriage return that ends a line.
        tail = self._partial + self._decoder.decode(b"", final=True)
        self._partial = ""
        *lines, last = tail.split("\n")
        if last:
            lines.append(last)
        messages: list[str] = []
        for line in lines:
            messages.extend(self._take(line, ends_line=True))
        return messages

    def text(self) -> str:
        return "\n".join(self._captured)

    def close(self) -> None:
        if self._counted is not None:
            self._counted.close()
        if self._pipe is not None:
            try:
                self._pipe.close()
            except OSError:
                pass


def execute_script_run_job(
    job: dict[str, Any],
    client,
    *,
    should_cancel: Optional[Callable[[], bool]] = None,
) -> ScriptRunResult:
    """Run an allow-listed script on the agent node.

    stdout and stderr are streamed separately as job logs and also captured
    (bounded) into the terminal result together with the ``return_code``, so the
    server can persist them and classify the outcome (0/1/>1)."""
    job_id = int(job["id"])
    payload = job.get("payload") or {}
    script = payload.get("script") if isinstance(payload.get("script"), dict) else {}
    name = script.get("name")

    seq_lock = threading.Lock()
    seq = [0]

    def next_seq() -> int:
        with seq_lock:
            value = seq[0]
            seq[0] += 1
            return value

    def log(stream: str, message: str) -> None:
        client.send_log(job_id, sequence=next_seq(), stream=stream, message=message)

    if cancel_requested(should_cancel):
        # Cancelled between dispatch and start: the script is not started.
        client.cancel_job(job_id)
        return ScriptRunResult(
            job_id=job_id,
            status="canceled",
            message="script.run canceled before it started",
        )

    try:
        resolved = resolve_allowed_script(name)
    except ScriptNotAllowed as exc:
        error_message = f"Script not allowed: {exc}"
        log("stderr", error_message)
        client.fail_job(job_id, error_message=error_message)
        return ScriptRunResult(job_id=job_id, status="failed", message=error_message)

    env = _build_env(payload.get("env"))
    log("stdout", f"Starting script.run: {resolved}")

    try:
        popen_kwargs: dict[str, Any] = {
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            # Decode tolerantly: a script emitting non-UTF-8 bytes must not raise
            # UnicodeDecodeError inside the pump thread (which would drop output
            # and could stall the child once the pipe buffer fills).
            "encoding": "utf-8",
            "errors": "replace",
            "env": env,
        }
        if os.name == "posix":
            popen_kwargs["start_new_session"] = True
        process = subprocess.Popen([str(resolved)], **popen_kwargs)
        track_child(process)
    except (OSError, ValueError) as exc:
        # ValueError: an invalid env entry that slipped through (belt-and-suspenders
        # with _build_env's filtering) — report it, don't drop the job silently.
        error_message = f"Failed to start script: {exc}"
        log("stderr", error_message)
        client.fail_job(job_id, error_message=error_message)
        return ScriptRunResult(job_id=job_id, status="failed", message=error_message)

    changed = threading.Condition()
    readers = [
        _OutputReader("stdout", process.stdout, log, changed),
        _OutputReader("stderr", process.stderr, log, changed),
    ]

    def _release_pipes() -> list[tuple[str, list[str]]]:
        """Close the pipes that are read to their end and leave the others
        to their readers, which drain them from now on and close them at
        their end: a process the script started that still holds one then
        neither blocks on a full pipe nor dies of a closed one. Returns each
        left reader's name and last log messages. (`changed` can be taken
        again by the thread that holds it.)"""
        with changed:
            ended = [reader for reader in readers if reader.ended]
            left = [reader for reader in readers if not reader.ended]
            tails = [(reader.name, reader.leave()) for reader in left]
        for reader in ended:
            reader.close()
        with _left_readers_lock:
            _left_readers[:] = [
                (job, thread) for job, thread in _left_readers if thread.is_alive()
            ]
            _left_readers.extend((job_id, reader.thread) for reader in left)
        return tails

    last_keepalive = time.monotonic()
    while True:
        try:
            return_code = process.wait(timeout=0.2)
            break
        except subprocess.TimeoutExpired:
            if time.monotonic() - last_keepalive >= KEEPALIVE_SECONDS:
                try:
                    client.send_progress(job_id, {})
                except Exception:  # noqa: BLE001 - liveness is best effort
                    pass
                last_keepalive = time.monotonic()
            if should_cancel and should_cancel():
                cancel_message = "Cancellation requested; stopping script"
                log("stderr", cancel_message)
                return_code = _terminate_process(process)
                # The leader may exit on SIGTERM while a child keeps running.
                # Confirm that its whole process group is gone before the
                # server may start restore cleanup.
                kill_process_group(process)
                while not wait_for_process_group_stop(process):
                    # A process stuck in uninterruptible sleep still owns the
                    # restore's side effects. Keep the verdict pending and
                    # refresh the server's liveness until it actually stops.
                    kill_process_group(process)
                    try:
                        client.send_progress(job_id, {})
                    except Exception:  # noqa: BLE001 - liveness is best effort
                        pass
                # Bounded joins so a descendant holding the pipe open can't hang
                # cancellation. The pipes are closed then: what survived the
                # SIGTERM and still writes is not read any further.
                for reader in readers:
                    reader.join(_CANCEL_JOIN_TIMEOUT)
                for reader in readers:
                    reader.stop()
                for reader in readers:
                    reader.join(_CANCEL_JOIN_TIMEOUT)
                    reader.close()
                client.cancel_job(job_id)
                return ScriptRunResult(
                    job_id=job_id,
                    status="canceled",
                    return_code=return_code,
                    message="script.run canceled",
                )

    # The script has exited. Its output ends with it, unless a process it
    # started still holds a pipe: such a process is left running (a script
    # may start one on purpose), and the run is reported once all the
    # script wrote is in and the pipe has had its time to close.
    with changed:
        for reader in readers:
            reader.note_exit()
        wait_until: Optional[float] = None
        while True:
            still_open = [reader for reader in readers if not reader.ended]
            if not still_open:
                break
            if not all(reader.has_the_scripts() for reader in still_open):
                changed.wait()
                continue
            # A reader that was only behind finds the pipe's end at its
            # next read; the wait is for a pipe that something holds.
            if wait_until is None:
                wait_until = time.monotonic() + _OUTPUT_WAIT_AFTER_EXIT
            remaining = wait_until - time.monotonic()
            if remaining <= 0:
                break
            changed.wait(remaining)
        # Under the same hold of `changed` as the last look: a reader must
        # not capture another batch between the two and still be logging it
        # when the run is reported.
        tails = _release_pipes()
    last_lines = [
        (stream_name, message)
        for stream_name, messages in tails
        for message in messages
    ]
    if tails:
        last_lines.append(
            (
                "stderr",
                "A process the script started still holds its output "
                f"{_OUTPUT_WAIT_AFTER_EXIT:g}s after the script exited; it is "
                "left running, and what it writes from now on is not recorded",
            )
        )
    for stream_name, message in last_lines:
        try:
            log(stream_name, message)
        except Exception:
            # As in the readers: the run's report must not wait on a log line.
            pass

    # Report the facts; the server classifies 0 / 1 / >1. Even a non-zero exit is
    # a *completed* run of the agent job — the hook's pass/warn/fail verdict is
    # derived server-side from return_code.
    client.complete_job(
        job_id,
        result={
            "return_code": return_code,
            "stdout": readers[0].text(),
            "stderr": readers[1].text(),
        },
    )
    return ScriptRunResult(
        job_id=job_id,
        status="completed",
        return_code=return_code,
        message=f"script exited with code {return_code}",
    )
