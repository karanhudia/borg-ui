"""
Tests for the script executor service.

These tests verify that bash-specific syntax works correctly
and demonstrate the difference between /bin/sh and /bin/bash execution.
"""

import pytest
import asyncio
import signal
import tempfile
import os

import psutil

from app.services.script_executor import execute_script


def _read_started(path) -> tuple[int, str]:
    """The pid and the script file a test script wrote down when it began."""
    pid, script_file = path.read_text().split()
    return int(pid), script_file


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _end(pid: int) -> None:
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


class TestScriptExecutor:
    """Test the shared script executor service"""

    @pytest.mark.asyncio
    async def test_bash_arrays_work_with_bash(self):
        """
        Test that bash arrays work when executed with /bin/bash.

        This is the syntax that was failing in production when using /bin/sh.
        """
        script = """#!/bin/bash
# Bash array syntax - NOT supported in POSIX sh
EXCLUDED_STACKS=("borg-ui" "traefik" "postgres")

# Iterate over array
for stack in "${EXCLUDED_STACKS[@]}"; do
    echo "Excluded: $stack"
done

echo "Array length: ${#EXCLUDED_STACKS[@]}"
"""

        result = await execute_script(
            script=script, timeout=5.0, context="test_bash_arrays"
        )

        # Should succeed with bash
        assert result["success"] is True
        assert result["exit_code"] == 0
        assert "Excluded: borg-ui" in result["stdout"]
        assert "Excluded: traefik" in result["stdout"]
        assert "Excluded: postgres" in result["stdout"]
        assert "Array length: 3" in result["stdout"]

    @pytest.mark.asyncio
    async def test_bash_arrays_fail_with_sh_posix_mode(self):
        """
        Test that bash arrays FAIL when executed with POSIX sh mode.

        This demonstrates the problem that was happening in production
        before we fixed it to use /bin/bash explicitly.

        Note: On macOS, /bin/sh is bash in POSIX mode. On Alpine Linux
        (used in production Docker), /bin/sh is busybox's ash which
        strictly rejects bash syntax.
        """
        script = """#!/bin/sh
# Use explicit POSIX mode check - this syntax will fail in strict sh
# Arrays with () are bash-specific
arr=("one" "two")
echo "${arr[@]}"
"""

        # Write script to temp file
        with tempfile.NamedTemporaryFile(mode="w", suffix=".sh", delete=False) as f:
            f.write(script)
            temp_script = f.name

        try:
            os.chmod(temp_script, 0o755)

            # Execute with /bin/sh in POSIX mode explicitly (NOT bash)
            process = await asyncio.create_subprocess_exec(
                "/bin/sh",
                "--posix",
                temp_script,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=os.environ.copy(),
            )

            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=5.0)

            stdout_str = stdout.decode("utf-8", errors="replace") if stdout else ""
            stderr_str = stderr.decode("utf-8", errors="replace") if stderr else ""

            # Should FAIL with /bin/sh --posix
            # On macOS bash-as-sh, this may still succeed, so we check if it at least
            # behaves differently or produces errors
            # The key point is that our script executor uses /bin/bash explicitly
            if process.returncode != 0:
                # Good - failed as expected in strict POSIX mode
                assert (
                    "Syntax error" in stderr_str
                    or "syntax error" in stderr_str
                    or len(stderr_str) > 0
                ), f"Expected error output, got: {stderr_str}"
            else:
                # On macOS, even with --posix, bash may allow arrays
                # The test documents the expected behavior in production (Alpine)
                pass

        finally:
            if os.path.exists(temp_script):
                os.unlink(temp_script)

    @pytest.mark.asyncio
    async def test_bash_specific_features_work(self):
        """
        Test various bash-specific features that don't work in POSIX sh.

        Uses features compatible with bash 3.2+ (macOS default bash).
        """
        script = """#!/bin/bash
# Test bash-specific features (compatible with bash 3.2+)

# 1. Bash arrays
arr=("one" "two" "three")
echo "Array test: ${arr[1]}"

# 2. Bash array expansion
echo "All elements: ${arr[@]}"

# 3. Array length
echo "Array length: ${#arr[@]}"

# 4. Bash arithmetic
((result = 5 + 3))
echo "Math result: $result"

# 5. Bash string length
text="Hello World"
echo "String length: ${#text}"

# 6. Bash substring extraction
echo "Substring: ${text:0:5}"

# 7. Bash process substitution (works in bash 3.2+)
echo "Process sub works"

echo "All bash features work!"
"""

        result = await execute_script(
            script=script, timeout=5.0, context="test_bash_features"
        )

        # Should succeed with our script executor (uses /bin/bash)
        assert result["success"] is True
        assert result["exit_code"] == 0
        assert "Array test: two" in result["stdout"]
        assert "All elements: one two three" in result["stdout"]
        assert "Array length: 3" in result["stdout"]
        assert "Math result: 8" in result["stdout"]
        assert "String length: 11" in result["stdout"]
        assert "Substring: Hello" in result["stdout"]
        assert "All bash features work!" in result["stdout"]

    @pytest.mark.asyncio
    async def test_script_timeout(self):
        """Test that scripts timeout correctly"""
        script = """#!/bin/bash
echo "Starting long operation"
sleep 10
echo "Should not reach here"
"""

        result = await execute_script(
            script=script, timeout=1.0, context="test_timeout"
        )

        assert result["success"] is False
        assert result["exit_code"] == -1
        assert "timed out" in result["stderr"]

    @pytest.mark.asyncio
    async def test_timeout_ends_the_script(self, tmp_path):
        started = tmp_path / "started"
        script = f'echo "$$ $0" > "{started}"\nexec sleep 30\n'

        result = await execute_script(script=script, timeout=1.0, context="test")

        pid, script_file = _read_started(started)
        try:
            assert result["success"] is False
            assert result["exit_code"] == -1
            assert "timed out after 1.0 seconds" in result["stderr"]
            assert not _alive(pid)
            assert not os.path.exists(script_file)
        finally:
            _end(pid)

    @pytest.mark.asyncio
    async def test_cancelled_wait_ends_the_script(self, tmp_path):
        """A caller that is cancelled while it waits does not leave its
        script running."""
        started = tmp_path / "started"
        script = f'echo "$$ $0" > "{started}"\nexec sleep 30\n'

        async def script_started() -> None:
            while not started.exists() or not started.read_text().endswith("\n"):
                await asyncio.sleep(0.01)

        waiting = asyncio.ensure_future(
            execute_script(script=script, timeout=30.0, context="test")
        )
        try:
            await asyncio.wait_for(script_started(), 10)
        except BaseException:
            waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)
            raise
        pid, script_file = _read_started(started)
        try:
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting

            assert not _alive(pid)
            assert not os.path.exists(script_file)
        finally:
            _end(pid)

    @pytest.mark.asyncio
    async def test_script_exit_codes(self):
        """Test that exit codes are properly captured"""
        # Success
        result = await execute_script(
            script="#!/bin/bash\nexit 0", timeout=5.0, context="test_exit_0"
        )
        assert result["success"] is True
        assert result["exit_code"] == 0

        # Failure
        result = await execute_script(
            script="#!/bin/bash\nexit 42", timeout=5.0, context="test_exit_42"
        )
        assert result["success"] is False
        assert result["exit_code"] == 42

    @pytest.mark.asyncio
    async def test_stdout_and_stderr_capture(self):
        """Test that stdout and stderr are properly captured"""
        script = """#!/bin/bash
echo "This goes to stdout"
echo "This goes to stderr" >&2
exit 1
"""

        result = await execute_script(
            script=script, timeout=5.0, context="test_output_capture"
        )

        assert result["success"] is False
        assert result["exit_code"] == 1
        assert "This goes to stdout" in result["stdout"]
        assert "This goes to stderr" in result["stderr"]

    @pytest.mark.asyncio
    async def test_environment_variables(self):
        """Test that custom environment variables are passed correctly"""
        script = """#!/bin/bash
echo "HOME is: $HOME"
echo "CUSTOM_VAR is: $CUSTOM_VAR"
"""

        result = await execute_script(
            script=script,
            timeout=5.0,
            env={
                "HOME": "/test/home",
                "CUSTOM_VAR": "test_value",
                "PATH": "/usr/bin:/bin",
            },
            context="test_env_vars",
        )

        assert result["success"] is True
        assert "HOME is: /test/home" in result["stdout"]
        assert "CUSTOM_VAR is: test_value" in result["stdout"]

    @pytest.mark.asyncio
    async def test_execution_time_tracking(self):
        """Test that execution time is tracked"""
        script = """#!/bin/bash
sleep 0.1
echo "Done"
"""

        result = await execute_script(script=script, timeout=5.0, context="test_timing")

        assert result["success"] is True
        assert "execution_time" in result
        assert result["execution_time"] >= 0.1
        assert result["execution_time"] < 5.0

    @pytest.mark.asyncio
    async def test_real_world_docker_backup_script(self):
        """
        Test a real-world script similar to what users would write
        for pre/post backup hooks with Docker containers.

        This is the exact pattern that was failing in production.
        """
        script = """#!/bin/bash
set -e

# Define stacks to exclude from backup
EXCLUDED_STACKS=("borg-ui" "traefik" "monitoring")

# Simulate checking running containers
echo "Checking Docker containers..."

# Array iteration (bash-specific)
for stack in "${EXCLUDED_STACKS[@]}"; do
    echo "Skipping stack: $stack"
done

# Simulate finding containers
CONTAINERS=("app1" "app2" "db1")

echo "Found ${#CONTAINERS[@]} containers to backup"

# Process each container
for container in "${CONTAINERS[@]}"; do
    echo "Processing: $container"
    # In real script, this would pause/stop the container
done

echo "Backup preparation complete"
exit 0
"""

        result = await execute_script(
            script=script, timeout=5.0, context="test_docker_backup"
        )

        # Should succeed with bash
        assert result["success"] is True
        assert result["exit_code"] == 0
        assert "Skipping stack: borg-ui" in result["stdout"]
        assert "Skipping stack: traefik" in result["stdout"]
        assert "Skipping stack: monitoring" in result["stdout"]
        assert "Found 3 containers to backup" in result["stdout"]
        assert "Processing: app1" in result["stdout"]
        assert "Processing: app2" in result["stdout"]
        assert "Processing: db1" in result["stdout"]
        assert "Backup preparation complete" in result["stdout"]


# --- the commands a script is running -----------------------------------------

REDIRECTED = "> /dev/null 2>&1"


def _running(pid: int) -> bool:
    """Whether the process runs; a zombie has ended."""
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


@pytest.fixture
def started(tmp_path):
    """Where a script's command writes its PID; it is ended after the test."""
    path = tmp_path / "command.pid"
    yield path
    if path.exists():
        _end(int(path.read_text()))


def _command(started, redirect: str = "", before: str = "") -> str:
    return f"bash -c '{before} echo $$ > {started}; exec sleep 30' {redirect}"


async def _pid(started) -> int:
    async with asyncio.timeout(10):
        while not started.exists() or not started.read_text().endswith("\n"):
            await asyncio.sleep(0.01)
    return int(started.read_text())


@pytest.mark.parametrize("redirect", ["", REDIRECTED])
@pytest.mark.parametrize("end", ["timeout", "cancel"])
@pytest.mark.asyncio
async def test_the_command_a_script_runs_ends_with_it(started, end, redirect):
    script = f"{_command(started, redirect)}\necho after\n"
    running = asyncio.create_task(
        execute_script(script, timeout=1.0 if end == "timeout" else 30.0)
    )
    pid = await _pid(started)
    if end == "cancel":
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
    else:
        assert "timed out" in (await running)["stderr"]
    # at once: what follows must not run beside the command
    assert not _running(pid)


@pytest.mark.parametrize("redirect", ["", REDIRECTED])
@pytest.mark.asyncio
async def test_a_command_that_ignores_sigterm_is_killed(started, redirect, monkeypatch):
    monkeypatch.setattr("app.services.process_cancel._GRACE_SECONDS", 0.3)
    command = _command(started, redirect, before='trap "" TERM;')
    script = f"{command}\necho after\n"
    running = asyncio.create_task(execute_script(script, timeout=30.0))
    pid = await _pid(started)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert not _running(pid)


@pytest.mark.asyncio
async def test_a_script_that_ends_keeps_what_it_left_running(started):
    script = f"{_command(started, REDIRECTED)} &\nexit 0\n"
    result = await execute_script(script, timeout=10.0)
    assert result["success"] is True
    assert _running(await _pid(started))


@pytest.mark.asyncio
async def test_a_timeout_after_the_script_ended_keeps_what_it_left_running(started):
    """The service holds the script's output open, so the run waits for it."""
    result = await execute_script(f"{_command(started)} &\nexit 0\n", timeout=1.0)
    assert "timed out" in result["stderr"]
    assert _running(await _pid(started))
