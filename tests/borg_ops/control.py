"""The test side of borg_shim/sitecustomize.py: tell the next Borg command on a
repository to hold, to write dense output or to end with another exit code,
and read back which processes it started."""

from __future__ import annotations

import json
import os
import signal
import time
import uuid
from pathlib import Path


class BorgControl:
    def __init__(
        self,
        control_dir: Path,
        repo_path: str,
        command: str,
        over_ssh: bool = False,
        **spec,
    ):
        self.over_ssh = over_ssh
        self.stem = Path(control_dir) / f"{command}-{uuid.uuid4().hex[:12]}"
        self.instruction = self.stem.with_suffix(".json")
        payload = {"repo": repo_path, "command": command, **spec}
        tmp = self.stem.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        tmp.rename(self.instruction)  # never half-written for a starting Borg

    def release(self) -> None:
        """Later Borg commands on the repository run unchanged."""
        self.instruction.unlink(missing_ok=True)

    def pids(self) -> list[int]:
        """The processes the instruction matched on this machine's side: the
        Borg commands, and for a repository reached over SSH their `ssh`
        children (which carry the instruction's name, see borg_shim)."""
        return self._read(".pids") + ssh_children(self.stem)

    def remote_pids(self) -> list[int]:
        """The `borg serve` processes on the other side of an SSH repository
        (the same machine here) that the instruction reached."""
        return self._read(".serve.pids")

    def _read(self, suffix: str) -> list[int]:
        path = Path(f"{self.stem}{suffix}")
        if not path.exists():
            return []
        return [int(line) for line in path.read_text().split()]

    def wait_until_held(self, timeout: float = 60) -> float:
        """Seconds until a Borg process held the repository open (`hold`)."""
        return self._wait_for(".held", "held the repository", timeout)

    def wait_until_started(self, timeout: float = 60) -> float:
        """Seconds until a Borg process waited at its start (`hold_at_start`)."""
        return self._wait_for(".started", "started", timeout)

    def wait_until_finished(self, timeout: float = 60) -> float:
        """Seconds until a Borg process had done its work and waited before
        its exit (`hold_at_end`)."""
        return self._wait_for(".finished", "finished its work", timeout)

    def opened_repository(self) -> bool:
        """Whether a Borg process got as far as the `hold`."""
        return self.stem.with_suffix(".held").exists()

    def _wait_for(self, suffix: str, what: str, timeout: float) -> float:
        """The cancel window is open once the marker is there. A window that
        never opens fails the case: it is never skipped."""
        started = time.monotonic()
        marker = self.stem.with_suffix(suffix)
        while not marker.exists():
            if time.monotonic() - started > timeout:
                raise AssertionError(
                    f"no Borg process {what} within {timeout:.0f} s: "
                    "the cancel window never opened"
                )
            time.sleep(0.05)
        return time.monotonic() - started


def alive(pid: int) -> bool:
    """Whether the process exists and is not a zombie waiting to be reaped."""
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as handle:
            state = handle.read().rsplit(")", 1)[1].split()[0]
    except (FileNotFoundError, ProcessLookupError):
        return False
    except OSError:
        return os.path.exists(f"/proc/{pid}")
    return state != "Z"


def end_process(pid: int) -> None:
    """Clean-up after a case: kill a process it left, if it is still there."""
    if alive(pid):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def ssh_children(stem: Path) -> list[int]:
    """Live `ssh` processes whose command line names the instruction."""
    needle = f"BORG_OPS_E2E_INSTRUCTION={stem}".encode()
    found = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/cmdline", "rb") as handle:
                argv = handle.read().split(b"\0")
        except OSError:
            continue
        if argv and os.path.basename(argv[0]) == b"ssh" and needle in b" ".join(argv):
            if alive(int(entry)):
                found.append(int(entry))
    return found
