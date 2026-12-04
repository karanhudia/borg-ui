"""Reading a command's output pipe so that the command's own output can be
told from what a process it left behind writes after it."""

from __future__ import annotations

import io
import os
import selectors
import subprocess
import sys
import threading
from typing import Any, Optional


class CountedPipe(io.RawIOBase):
    """The read end of a command's pipe, read by its descriptor and counted:
    `written()` is what has been read so far plus what waits in the pipe,
    which is all the pipe's writers have written up to that moment.

    A process the command started can inherit the pipe and write to it after
    the command exited. `note_exit_of` keeps `written()` from the moment of
    the exit; `read_after_exit` is what was read beyond it. This finds
    growth after that note, not every byte of another writer: the moment is
    the one the exit is seen at, so what a leftover process writes in the
    instant between is counted as the command's, as is everything when the
    pipe was read to its end and closed before the note could be taken; and
    what such a process wrote before the exit cannot be told from the
    command's output at all.

    A read waits until the pipe is readable before it takes the lock, so
    `written()` never waits for a silent writer. The descriptor stays the
    stream's it came from; closing this releases the selector only."""

    def __init__(self, fd: int):
        super().__init__()
        self._fd = fd
        self._lock = threading.Lock()
        self.bytes_read = 0
        self.written_at_exit: Optional[int] = None
        self._noting: Optional[threading.Thread] = None
        # The platform's selector, not select(): that one refuses a
        # descriptor beyond FD_SETSIZE, which an agent holding many files
        # can reach.
        self._selector = selectors.DefaultSelector()
        try:
            self._selector.register(fd, selectors.EVENT_READ)
        except BaseException:
            self._selector.close()
            raise

    @classmethod
    def of(cls, stream: Any) -> Optional["CountedPipe"]:
        """A counted pipe on the stream's descriptor, or None where there
        is no real pipe to read (not posix, a stand-in stream)."""
        if os.name != "posix":
            return None
        try:
            fd = stream.fileno()
            if not isinstance(fd, int):  # a mock answers anything
                return None
            return cls(fd)
        except (AttributeError, OSError, ValueError):
            return None

    def readable(self) -> bool:
        return True

    def wait_readable(self, timeout: Optional[float] = None) -> bool:
        try:
            return bool(self._selector.select(timeout))
        except (OSError, ValueError):
            return True  # a closed pipe: let the read report EOF

    def read_ready(self, size: int) -> bytes:
        """What a readable pipe holds, at most `size` bytes; empty at its
        end."""
        with self._lock:
            if self.closed:
                return b""  # the descriptor's number may be another file's
            try:
                data = os.read(self._fd, size)
            except OSError:
                data = b""
            self.bytes_read += len(data)
            return data

    def readinto(self, buffer: Any) -> int:
        self.wait_readable()
        data = self.read_ready(len(buffer))
        buffer[: len(data)] = data
        return len(data)

    def written(self) -> Optional[int]:
        """How many bytes were written into the pipe so far, or None when
        that cannot be told (closed, or no count of waiting bytes here)."""
        with self._lock:
            if self.closed:
                return None
            try:
                import fcntl
                import termios

                waiting = fcntl.ioctl(self._fd, termios.FIONREAD, b"\0" * 4)
            except (ImportError, AttributeError, OSError, ValueError):
                return None
            return self.bytes_read + int.from_bytes(waiting, sys.byteorder)

    def note_written(self) -> None:
        """Keep `written()` as the command's share of the pipe: call it when
        the command is seen to have exited."""
        self.written_at_exit = self.written()

    def note_exit_of(self, process: subprocess.Popen) -> None:
        """`note_written` the moment `process` exits, from a thread that
        waits for it: a poll would give a leftover process its period to
        write unseen."""

        def _note() -> None:
            process.wait()
            self.note_written()

        self._noting = threading.Thread(target=_note, daemon=True)
        self._noting.start()

    def read_after_exit(self) -> int:
        """How many bytes were read beyond the command's share; 0 where
        that share is not known. For a command that has exited: a note
        `note_exit_of` is about to take is waited for."""
        if self._noting is not None:
            self._noting.join()
        if self.written_at_exit is None:
            return 0
        return max(0, self.bytes_read - self.written_at_exit)

    def close(self) -> None:
        with self._lock:
            if not self.closed:
                self._selector.close()
            super().close()
