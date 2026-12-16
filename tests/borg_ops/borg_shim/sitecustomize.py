"""Test control for the Borg processes the e2e server starts.

Python imports this module at start-up when its directory is on PYTHONPATH.
Only the `borg` and `borg2` shims that the suite puts first on the server's
PATH set that, so the server itself and every other process never load it.

A test steers one Borg command on one repository by writing an instruction
file into $BORG_OPS_E2E_CONTROL (see `control.py`):

    {"repo": "/tmp/.../repo", "command": "check", "hold": 600}
    {"repo": "/tmp/.../repo", "command": "check", "hold_at_start": 600}
    {"repo": "/tmp/.../repo", "command": "prune", "exit_code": 1}

- `hold`: once the repository is open, and so locked by this process, wait
  that many seconds before the command does its work. This is the cancel
  window: a test cancels while Borg holds the lock, on any machine speed.
- `hold_at_start`: wait before Borg has even loaded, so before it holds a
  lock or has set up its signal handlers: a cancel that comes right after
  the start.
- `exit_code`: run the command for real, then end with this exit code instead
  of 0, to show the server a Borg warning (1) or error (2). A command that
  failed on its own keeps its own exit code.

Every Borg process an instruction matched appends its PID to `<name>.pids`,
and a held one writes `<name>.held` (or `<name>.started`) when its wait
starts, so a test knows when the window is open and which processes must be
gone after a cancel.
Dry runs are never matched: the server runs `prune --dry-run` on its own for
the retention preview.
"""

import json
import os
import sys
import time


def _instruction():
    control_dir = os.environ.get("BORG_OPS_E2E_CONTROL", "")
    if not control_dir or not os.path.isdir(control_dir):
        return None
    argv = sys.argv[1:]
    if "--dry-run" in argv or "-n" in argv:
        return None
    haystack = argv + [os.environ.get("BORG_REPO", "")]
    for name in sorted(os.listdir(control_dir)):
        if not name.endswith(".json"):
            continue
        path = os.path.join(control_dir, name)
        try:
            with open(path, encoding="utf-8") as handle:
                spec = json.load(handle)
        except (OSError, ValueError):
            continue
        if spec.get("command") not in argv:
            continue
        if not any(spec.get("repo", "\0") in arg for arg in haystack):
            continue
        return path[: -len(".json")], spec
    return None


def _hold_after_open(stem, seconds):
    """Wait inside Repository.__enter__, after the lock is taken.

    A signal that ends the wait (the server's SIGTERM) leaves through
    __exit__, so Borg closes the repository and releases its lock exactly as
    it would if the signal had come during real work.
    """
    import borg.repository

    classes = [borg.repository.Repository]
    try:  # Borg 2 keeps the Borg 1 format beside the new one
        import borg.legacyrepository

        classes.append(borg.legacyrepository.LegacyRepository)
    except ImportError:
        pass

    held = []

    def wrap(enter):
        def __enter__(self):
            result = enter(self)
            if held:
                return result
            held.append(True)
            with open(stem + ".held", "a", encoding="utf-8") as handle:
                handle.write(f"{os.getpid()}\n")
            try:
                time.sleep(seconds)
            except BaseException:
                self.__exit__(*sys.exc_info())
                raise
            return result

        return __enter__

    for cls in classes:
        cls.__enter__ = wrap(cls.__enter__)


def _end_with(code):
    real_exit = sys.exit

    def exit_with(status=None):
        if status in (None, 0):
            status = code
        real_exit(status)

    sys.exit = exit_with


def _apply():
    found = _instruction()
    if found is None:
        return
    stem, spec = found
    with open(stem + ".pids", "a", encoding="utf-8") as handle:
        handle.write(f"{os.getpid()}\n")
    if spec.get("hold_at_start"):
        with open(stem + ".started", "a", encoding="utf-8") as handle:
            handle.write(f"{os.getpid()}\n")
        time.sleep(float(spec["hold_at_start"]))
    if spec.get("hold"):
        _hold_after_open(stem, float(spec["hold"]))
    if spec.get("exit_code") is not None:
        _end_with(int(spec["exit_code"]))


_apply()
