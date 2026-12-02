"""Line-streaming subprocess runner for Borg commands whose output must not
be buffered whole: `borg diff --json-lines` and `borg list --json-lines` on
large archives (spec 6.7, "diff output is streamed line by line")."""

import asyncio
from typing import AsyncIterator, Optional

from app.utils.borg_env import with_lock_wait

# Longest accepted output line. Paths are unbounded in theory; 4 MiB is far
# past anything a filesystem allows.
LINE_LIMIT = 4 * 1024 * 1024

# Ceiling on a single streamed command. Generous on purpose: a first listing of
# an archive with tens of millions of files, or a diff against a slow remote,
# legitimately runs for hours, and killing it mid-stream marks the archive
# failed. This only stops a command that never ends.
MAX_DURATION = 24 * 3600


class CommandLineStream:
    """Async iterator over a command's stdout lines.

    After iteration finishes (or `close()` is awaited) `return_code` and
    `stderr` are populated. Iterating twice is not supported.
    """

    def __init__(
        self,
        cmd: list[str],
        *,
        env: Optional[dict] = None,
        timeout: int = 3600,
        max_duration: int = MAX_DURATION,
    ):
        self.cmd = cmd
        self.env = env
        # `timeout` is the idle bound: how long to wait for the next line. A
        # long listing that keeps producing output must be allowed to finish,
        # so the total run is bounded separately and far more generously.
        self.timeout = timeout
        self.max_duration = max_duration
        self.return_code: Optional[int] = None
        self.stderr: str = ""
        self._process: Optional[asyncio.subprocess.Process] = None
        self._stderr_task: Optional[asyncio.Task] = None
        # Set once the process is killed: nobody takes its output any more.
        self._stopped = False
        # Set while a read of the output is under way. The reader serves one
        # read at a time; a second one would take the first one's wake-up.
        self._reading = False

    async def _start(self) -> None:
        self._process = await asyncio.create_subprocess_exec(
            *with_lock_wait(self.cmd, self.env),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=self.env,
            limit=LINE_LIMIT,
        )
        # Drain stderr concurrently so a chatty command cannot deadlock on a
        # full pipe while we read stdout.
        self._stderr_task = asyncio.create_task(self._process.stderr.read())

    async def __aiter__(self) -> AsyncIterator[str]:
        await self._start()
        # Two bounds. The per-read timeout catches a command that has stopped
        # producing output; the deadline catches one that emits a line just
        # often enough to never look idle, which would otherwise hold the
        # repository metadata lock indefinitely.
        deadline = asyncio.get_running_loop().time() + self.max_duration
        try:
            while not self._stopped:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    raise asyncio.TimeoutError()
                line = await self._read(
                    self._process.stdout.readline(), min(self.timeout, remaining)
                )
                if not line:
                    break
                yield line.decode("utf-8", errors="replace").rstrip("\r\n")
        except BaseException:
            # Nobody reads on (a timeout, a cancelled read, a consumer that
            # stopped): the process is still running and would keep the pipe
            # open, so _finish would wait its full grace period for nothing.
            self._stop()
            raise
        finally:
            await self._finish()

    async def _read(self, read, timeout: float) -> bytes:
        """One read of the output. Empty at its end, and once the stream is
        stopped: what a read still got then is dropped like the rest."""
        self._reading = True
        try:
            data = await asyncio.wait_for(read, timeout=timeout)
        finally:
            self._reading = False
        return b"" if self._stopped else data

    def _stop(self) -> None:
        """Kill the process. What it wrote and nobody read is dropped."""
        if self._process is None:
            return
        self._stopped = True
        if self._process.returncode is None:
            self._process.kill()

    async def _exit(self) -> None:
        """Wait for the process to end. asyncio reports that only at the end
        of its output, and stops reading output its reader has no room for:
        what a stopped process left unread is read away first."""
        if self._stopped and not self._reading:
            # A read that is under way keeps the pipe read and meets its end.
            self._reading = True
            try:
                while await self._process.stdout.read(LINE_LIMIT):
                    pass
            finally:
                self._reading = False
        await self._process.wait()

    async def _finish(self) -> None:
        if self._process is None:
            return
        # A stopped process that had already ended still has to lose the
        # output nobody read, or its pipe stays open.
        unread = self._stopped and not self._process.stdout.at_eof()
        if self._process.returncode is None or unread:
            try:
                await asyncio.wait_for(self._exit(), timeout=30)
            except asyncio.TimeoutError:
                if self._process.returncode is None:
                    self._process.kill()
                await self._process.wait()
        self.return_code = self._process.returncode
        if self._stderr_task is not None:
            self.stderr = (await self._stderr_task).decode("utf-8", errors="replace")

    async def close(self) -> None:
        """Terminate early. Safe to call more than once."""
        self._stop()
        await self._finish()


class CommandByteStream(CommandLineStream):
    """Async iterator for binary Borg output such as ``export-tar -``.

    It deliberately shares the process lifecycle and idle/deadline safeguards
    with line streams, but must not decode or trim the bytes that form a tar.
    """

    async def __aiter__(self) -> AsyncIterator[bytes]:
        await self._start()
        deadline = asyncio.get_running_loop().time() + self.max_duration
        try:
            while not self._stopped:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    raise asyncio.TimeoutError()
                chunk = await self._read(
                    self._process.stdout.read(64 * 1024),
                    min(self.timeout, remaining),
                )
                if not chunk:
                    break
                yield chunk
        except BaseException:
            self._stop()
            raise
        finally:
            await self._finish()
