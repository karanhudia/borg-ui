"""A stand-in for `repository_ops._run_captured` made from a fake of
`subprocess.run`, for tests that fake the command's answer."""

from agent.borg_ui_agent.repository_ops import _CapturedRun


def captured_run(fake_run):
    """`_run_captured` answered by `fake_run`, called as the short jobs
    called `subprocess.run` (`text=True` only for text output)."""

    def run(cmd, env, should_cancel=None, *, timeout, text=True):
        kwargs = {"capture_output": True, "env": env, "timeout": timeout}
        if text:
            kwargs["text"] = True
        return _CapturedRun(process=fake_run(cmd, **kwargs))

    return run
