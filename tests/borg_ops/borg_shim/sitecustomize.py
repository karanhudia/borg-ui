"""Test control for the Borg processes the e2e server starts.

Python imports this module at start-up when its directory is on PYTHONPATH.
Only the `borg` and `borg2` shims that the suite puts first on the server's
PATH set that, so the server itself and every other process never load it.

A test steers one Borg command on one repository by writing an instruction
file into $BORG_OPS_E2E_CONTROL (see `control.py`):

    {"repo": "/tmp/.../repo", "command": "check", "hold": 600}
    {"repo": "/tmp/.../repo", "command": "create", "hold": 600, "dense_output": true}
    {"repo": "/tmp/.../repo", "command": "check", "hold_at_start": 600}
    {"repo": "/tmp/.../repo", "command": "create", "hold_at_end": 600}
    {"repo": "/tmp/.../repo", "command": "prune", "exit_code": 1}

- `hold`: once the repository is open, and so locked by this process, wait
  that many seconds, or until the test releases the instruction, before the
  command does its work. This is the cancel
  window: a test cancels while Borg holds the lock, on any machine speed.
- `dense_output`: write log lines without a pause during that wait, and a
  megabyte more once a signal has ended it, before Borg shuts down.
- `hold_at_start`: wait before Borg has even loaded, so before it holds a
  lock or has set up its signal handlers: a cancel that comes right after
  the start.
- `hold_at_end`: run the command for real, then wait before the process exits.
  SIGTERM ends this wait and nothing else, so a cancel reaches a Borg that has
  done its work and still ends with its own exit code.
- `exit_code`: run the command for real, then end with this exit code instead
  of 0, to show the server a Borg warning (1) or error (2). A command that
  failed on its own keeps its own exit code.

Every Borg process an instruction matched appends its PID to `<name>.pids`,
and a held one writes `<name>.held` (or `<name>.started`, `<name>.finished`)
when its wait starts, so a test knows when the window is open and which
processes must be gone after a cancel.
For a repository at an ssh:// URL the client hands the instruction on to the
`borg serve` it starts through ssh: Borg 1 opens and locks the repository
there, so that is where a `hold` takes effect. That serve runs as another user
and writes its markers to `serve/` in the control dir: `<name>.serve.pids`, and
`<name>.held` for a hold.
Dry runs are never matched: the server runs `prune --dry-run` on its own for
the retention preview.
"""

import json
import os
import signal
import sys
import time

# Far below the 64 KiB up to which the server takes a line.
_DENSE_LINE = b"dense output ".ljust(1023, b".") + b"\n"


def _haystack():
    return sys.argv[1:] + [os.environ.get("BORG_REPO", "")]


def _instruction():
    control_dir = os.environ.get("BORG_OPS_E2E_CONTROL", "")
    if not control_dir or not os.path.isdir(control_dir):
        return None
    argv = sys.argv[1:]
    if "--dry-run" in argv or "-n" in argv:
        return None
    haystack = _haystack()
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


def _record_pid(path):
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(f"{os.getpid()}\n")


def _held(stem, seconds):
    """Wait up to `seconds`, or until the test releases the instruction."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline and os.path.exists(stem + ".json"):
        yield


def _write_densely(stem, seconds):
    for _ in _held(stem, seconds):
        os.write(2, _DENSE_LINE)


def _write_while_stopping():
    """More than the pipe and the buffer of the server's reader hold together:
    Borg gets through this only if the server reads on. A second signal does
    not cut it short."""
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    for _ in range(1024):
        os.write(2, _DENSE_LINE)


def _hold_after_open(stem, seconds, dense_output, marker=None):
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
            _record_pid((marker or stem) + ".held")
            try:
                if dense_output:
                    _write_densely(stem, seconds)
                else:
                    for _ in _held(stem, seconds):
                        time.sleep(0.05)
            except BaseException:
                try:
                    if dense_output:
                        _write_while_stopping()
                except OSError:
                    pass  # a `borg serve` whose client has gone: nobody reads
                self.__exit__(*sys.exc_info())
                raise
            return result

        return __enter__

    for cls in classes:
        cls.__enter__ = wrap(cls.__enter__)


def _at_exit(stem, code, hold):
    real_exit = sys.exit

    def exit_with(status=None):
        if code is not None and status in (None, 0):
            status = code
        if hold:
            # Blocked, so that Borg's handler does not turn the exit code into
            # 143: the first signal ends the wait, a later one does nothing.
            signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
            _record_pid(stem + ".finished")
            signal.sigtimedwait({signal.SIGTERM}, hold)
        real_exit(status)

    sys.exit = exit_with


def _forward_over_ssh(stem):
    """A repository at an ssh:// URL is opened, and locked, by the `borg serve`
    the client starts through ssh, so the hold has to happen there. The
    client names the instruction in the environment of its ssh, and the
    suite's sshd accepts that one variable (inside.sh)."""
    rsh = os.environ.get("BORG_RSH") or "ssh"
    os.environ["BORG_RSH"] = f"{rsh} -o SetEnv=BORG_OPS_E2E_INSTRUCTION={stem}"


def _serve_instruction():
    """The instruction a client forwarded to this `borg serve`, if any."""
    if "serve" not in sys.argv[1:]:
        return None
    stem = os.environ.get("BORG_OPS_E2E_INSTRUCTION", "")
    control_dir = os.environ.get("BORG_OPS_E2E_CONTROL", "")
    if not stem or not control_dir or os.path.dirname(stem) != control_dir:
        return None
    try:
        with open(stem + ".json", encoding="utf-8") as handle:
            return stem, json.load(handle)
    except (OSError, ValueError):
        return None  # released since the client started


def _apply():
    served = _serve_instruction()
    if served is not None:
        stem, spec = served
        # Its markers go to a directory of its own: it runs as another user.
        marker = os.path.join(os.path.dirname(stem), "serve", os.path.basename(stem))
        _record_pid(marker + ".serve.pids")
        if spec.get("hold"):
            _hold_after_open(
                stem, float(spec["hold"]), bool(spec.get("dense_output")), marker
            )
        return
    found = _instruction()
    if found is None:
        return
    stem, spec = found
    _record_pid(stem + ".pids")
    repo = spec.get("repo", "")
    if any(arg.startswith("ssh://") and repo in arg for arg in _haystack()):
        _forward_over_ssh(stem)
    if spec.get("hold_at_start"):
        _record_pid(stem + ".started")
        time.sleep(float(spec["hold_at_start"]))
    if spec.get("hold"):
        _hold_after_open(stem, float(spec["hold"]), bool(spec.get("dense_output")))
    if spec.get("exit_code") is not None or spec.get("hold_at_end"):
        _at_exit(stem, spec.get("exit_code"), spec.get("hold_at_end"))


_apply()
