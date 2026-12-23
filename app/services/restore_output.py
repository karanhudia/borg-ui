"""What a restore keeps of Borg's output while it reads it.

A restore may print a line per file, and an archive may hold millions: what
it keeps is bounded, and what it needs of the rest (the last messages for its
error, the paths Borg could not write) is taken from each line as it comes.
"""

from collections import deque
from typing import Optional

import structlog

from app.services.borg_job_process import LINE_LIMIT, LogWindow
from app.services.side_by_side_restore import denied_path
from app.utils.restore_errors import (
    DIAGNOSTIC_MESSAGES,
    diagnostic_message,
    format_diagnostic,
    parse_line,
)

logger = structlog.get_logger()

# The lines of each stream a restore's log keeps: the first and the last.
LOG_HEAD_LINES = 1000
LOG_TAIL_LINES = 1000

# The paths Borg could not write that a side-by-side restore takes up.
DENIED_PATHS_LIMIT = 1000

OVERLONG_MARKER = f"... a line over {LINE_LIMIT} bytes left out ..."

# Marks a taken path's node in `RestoreOutput._denied_tree`; never a path
# component.
_TAKEN = None


class StderrLines:
    """Borg's stderr split into lines at "\\r" and "\\n", as its progress
    output needs. A line over `LINE_LIMIT` bytes is left out: `feed` gives
    `OVERLONG_MARKER` in its place."""

    def __init__(self) -> None:
        self._buffer = b""
        self._overlong = False

    def feed(self, chunk: bytes) -> list[str]:
        """The lines `chunk` completes, decoded and stripped, empty ones left
        out. An empty chunk is the end of the stream."""
        if not chunk:
            if not self._buffer and not self._overlong:
                return []
            chunk = b"\n"  # the final unterminated line
        self._buffer += chunk
        lines = []
        while True:
            positions = [
                pos
                for pos in (self._buffer.find(b"\r"), self._buffer.find(b"\n"))
                if pos != -1
            ]
            if not positions:
                break
            pos = min(positions)
            line_bytes = self._buffer[:pos]
            self._buffer = self._buffer[pos + 1 :]
            if self._overlong or len(line_bytes) > LINE_LIMIT:
                self._overlong = False
                lines.append(OVERLONG_MARKER)
                continue
            text = line_bytes.decode("utf-8", errors="replace").strip()
            if text:
                lines.append(text)
        if len(self._buffer) > LINE_LIMIT:
            self._buffer = b""
            self._overlong = True
        return lines


class RestoreOutput:
    """What a restore keeps of Borg's stdout and stderr."""

    def __init__(
        self, *, head: int = LOG_HEAD_LINES, tail: int = LOG_TAIL_LINES
    ) -> None:
        self.stdout = LogWindow(head=head, tail=tail)
        self.stderr = LogWindow(head=head, tail=tail)
        self._messages: deque[str] = deque(maxlen=DIAGNOSTIC_MESSAGES)
        self._denied: dict[str, None] = {}
        # The same paths by component, a folder's node marked `_TAKEN`.
        self._denied_tree: dict = {}
        # Messages of paths beyond the limit.
        self.denied_left_out = 0
        self._stderr_lines = 0

    def add_stdout(self, line: str) -> None:
        self.stdout.append(line)

    def add_stderr(self, line: str) -> Optional[dict]:
        """Keep one stripped line of stderr; its JSON record, if it is one."""
        self.stderr.append(line)
        self._stderr_lines += 1
        if line is OVERLONG_MARKER:
            # Ours, not Borg's: no message and no path in it.
            return None
        value = parse_line(line)
        message = diagnostic_message(line, value)
        if message is not None:
            self._messages.append(message)
        self._note_denied(line, value)
        if isinstance(value, dict):
            return value
        return None

    def diagnostic(self) -> str:
        """The diagnostic of the whole output: its last messages, redacted."""
        return format_diagnostic(self._messages)

    def messages_left_out(self) -> list[str]:
        """Borg's last warning and error messages, where the stderr window
        has left lines out: they may be among them."""
        if self._stderr_lines <= len(self.stderr):
            return []
        return list(self._messages)

    def denied_paths(self) -> list[str]:
        """Archive member paths Borg could not write, in order, once each, up
        to `DENIED_PATHS_LIMIT`. A path inside one taken up before is left
        out: it comes along with it."""
        if self.denied_left_out:
            logger.warning(
                "More paths Borg could not write than a restore takes up",
                taken=len(self._denied),
                left_out=self.denied_left_out,
            )
        return list(self._denied)

    def _note_denied(self, line: str, value) -> None:
        text = line
        if line.startswith("{"):
            if not isinstance(value, dict):
                return
            text = str(value.get("message", ""))
        path = denied_path(text)
        if path is None:
            return
        parts = path.split("/")
        if self._covered(parts):
            return
        if len(self._denied) >= DENIED_PATHS_LIMIT:
            self.denied_left_out += 1
            return
        self._denied[path] = None
        node = self._denied_tree
        for part in parts:
            node = node.setdefault(part, {})
        node[_TAKEN] = True

    def _covered(self, parts: list[str]) -> bool:
        """Whether the path or a folder above it is taken up already: the
        side-by-side restore of the folder brings it along."""
        node = self._denied_tree
        for part in parts:
            node = node.get(part)
            if node is None:
                return False
            if _TAKEN in node:
                return True
        return False
