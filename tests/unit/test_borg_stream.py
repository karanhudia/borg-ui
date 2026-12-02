import asyncio
import sys

import pytest

from app.core import borg_stream
from app.core.borg_stream import CommandByteStream, CommandLineStream


@pytest.mark.unit
@pytest.mark.asyncio
async def test_stream_yields_lines_then_exposes_exit_and_stderr():
    stream = CommandLineStream(
        [
            sys.executable,
            "-c",
            "import sys; print('a'); print('b'); sys.stderr.write('warn'); sys.exit(1)",
        ]
    )
    lines = [line async for line in stream]
    assert lines == ["a", "b"]
    assert stream.return_code == 1
    assert stream.stderr == "warn"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_stream_close_terminates_a_running_process():
    stream = CommandLineStream(
        [sys.executable, "-c", "import time; print('a', flush=True); time.sleep(30)"]
    )
    first = None
    async for line in stream:
        first = line
        await stream.close()
        break
    assert first == "a"
    assert stream.return_code is not None and stream.return_code != 0


TICKER = (
    "import sys, time\n"
    "n = int(sys.argv[1])\n"
    "for _ in range(n):\n"
    "    print('tick', flush=True)\n"
    "    time.sleep(0.05)\n"
)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_max_duration_bounds_a_command_that_never_goes_idle():
    """A per-read timeout alone never fires for a command that keeps emitting a
    line just often enough, so it could hold the repository metadata lock
    forever. The total cap covers the run as a whole."""
    stream = CommandLineStream(
        [sys.executable, "-c", TICKER, "100000"], timeout=30, max_duration=1
    )

    with pytest.raises(asyncio.TimeoutError):
        async for _ in stream:
            pass

    assert stream.return_code is not None and stream.return_code != 0


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_steadily_progressing_command_is_not_killed_by_the_idle_timeout():
    """`timeout` is the idle bound: time waiting for the next line, not the
    whole run. A long `borg list` that keeps producing output has to be allowed
    to finish, or a large archive can never be indexed."""
    stream = CommandLineStream(
        [sys.executable, "-c", TICKER, "20"], timeout=1, max_duration=30
    )

    lines = [line async for line in stream]

    # 20 lines at 0.05s each runs past the 1s idle timeout without tripping it.
    assert len(lines) == 20
    assert stream.return_code == 0


@pytest.mark.unit
@pytest.mark.asyncio
async def test_idle_timeout_fires_when_no_line_arrives():
    stream = CommandLineStream(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        timeout=1,
        max_duration=30,
    )

    with pytest.raises(asyncio.TimeoutError):
        async for _ in stream:
            pass

    assert stream.return_code is not None and stream.return_code != 0


FLOOD = "import sys\nwhile True:\n    sys.stdout.write('x' * 1000 + '\\n')\n"
ONE_LINE_THEN_SILENT = "import time; print('ready', flush=True); time.sleep(30)"

# Far below the 30 s the stream gives a process to end, far above what a
# killed process needs.
PROMPT = 10


@pytest.fixture
def small_reader(monkeypatch):
    """asyncio stops reading a pipe once its reader holds twice its limit; with
    a small limit a flooding process gets there at once."""
    monkeypatch.setattr(borg_stream, "LINE_LIMIT", 64 * 1024)


async def _fall_behind(stream):
    """Take the first item, then leave the process to fill the reader."""
    iterator = stream.__aiter__()
    await anext(iterator)
    await asyncio.sleep(0.2)
    return iterator


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("stream_class", [CommandLineStream, CommandByteStream])
async def test_close_does_not_wait_for_the_output_nobody_read(
    small_reader, stream_class
):
    """The process's end is only reported at the end of its output, which a
    full reader never reaches: a close used to wait its 30 s for a process it
    had just killed."""
    stream = stream_class([sys.executable, "-c", FLOOD])
    # Held to the end: a dropped iterator is closed by the loop, which would
    # stop the process on its own.
    iterator = await _fall_behind(stream)

    await asyncio.wait_for(stream.close(), timeout=PROMPT)

    assert stream.return_code is not None and stream.return_code != 0
    await iterator.aclose()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_consumer_that_stops_reading_stops_the_process(small_reader):
    stream = CommandByteStream([sys.executable, "-c", FLOOD])
    iterator = await _fall_behind(stream)

    await asyncio.wait_for(iterator.aclose(), timeout=PROMPT)

    assert stream.return_code is not None and stream.return_code != 0


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_cancelled_read_stops_the_process():
    stream = CommandLineStream([sys.executable, "-c", ONE_LINE_THEN_SILENT])
    reading = asyncio.Event()

    async def consume():
        async for _ in stream:
            reading.set()

    task = asyncio.create_task(consume())
    # Set on the first line; the consumer is back in its read by the time
    # this task runs again.
    await asyncio.wait_for(reading.wait(), timeout=PROMPT)
    task.cancel()
    done, _ = await asyncio.wait({task}, timeout=PROMPT)

    assert done and task.cancelled()
    assert stream.return_code is not None and stream.return_code != 0


@pytest.mark.unit
@pytest.mark.asyncio
async def test_an_overlong_line_stops_the_process(small_reader):
    stream = CommandLineStream(
        [
            sys.executable,
            "-c",
            "import sys\nwhile True:\n    sys.stdout.write('x' * 1000)\n",
        ]
    )

    async def consume():
        async for _ in stream:
            pass

    with pytest.raises(ValueError):
        await asyncio.wait_for(consume(), timeout=PROMPT)

    assert stream.return_code is not None and stream.return_code != 0


@pytest.mark.unit
@pytest.mark.asyncio
async def test_close_from_another_task_ends_a_waiting_read():
    stream = CommandLineStream([sys.executable, "-c", ONE_LINE_THEN_SILENT])
    reading = asyncio.Event()
    lines = []

    async def consume():
        async for line in stream:
            lines.append(line)
            reading.set()

    task = asyncio.create_task(consume())
    await asyncio.wait_for(reading.wait(), timeout=PROMPT)
    await asyncio.wait_for(stream.close(), timeout=PROMPT)

    await asyncio.wait_for(task, timeout=PROMPT)
    assert lines == ["ready"]
    assert stream.return_code is not None and stream.return_code != 0


READY_THEN_MORE = (
    "import os, sys, time\n"
    "print('ready', flush=True)\n"
    "while not os.path.exists(sys.argv[1]):\n"
    "    time.sleep(0.01)\n"
    "sys.stdout.write(sys.argv[2])\n"
    "sys.stdout.flush()\n"
    "time.sleep(30)\n"
)


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("stream_class", [CommandLineStream, CommandByteStream])
@pytest.mark.parametrize("more", ["second\n", "half a line"])
async def test_close_from_another_task_as_a_waiting_read_gets_its_output(
    stream_class, more, tmp_path
):
    go = tmp_path / "go"
    stream = stream_class([sys.executable, "-c", READY_THEN_MORE, str(go), more])
    reading = asyncio.Event()
    items = []

    async def consume():
        async for item in stream:
            items.append(item)
            reading.set()

    task = asyncio.create_task(consume())
    await asyncio.wait_for(reading.wait(), timeout=PROMPT)

    # The close starts the moment the waiting read's output arrives: that read
    # has been woken and has not run yet.
    reader = stream._process.stdout
    feed_data = reader.feed_data
    closing = []

    def close_then_feed(data):
        if not closing:
            closing.append(asyncio.create_task(stream.close()))
        feed_data(data)

    reader.feed_data = close_then_feed
    go.touch()

    await asyncio.wait_for(task, timeout=PROMPT)
    await asyncio.wait_for(closing[0], timeout=PROMPT)
    assert items == ["ready" if stream_class is CommandLineStream else b"ready\n"]
    assert reader.at_eof()
    assert stream.return_code is not None and stream.return_code != 0


@pytest.mark.unit
@pytest.mark.asyncio
async def test_closes_may_overlap_each_other_and_the_end_of_the_iteration(
    small_reader,
):
    stream = CommandByteStream([sys.executable, "-c", FLOOD])
    iterator = await _fall_behind(stream)

    await asyncio.wait_for(
        asyncio.gather(stream.close(), stream.close(), iterator.aclose()),
        timeout=PROMPT,
    )

    assert stream.return_code is not None and stream.return_code != 0


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_consumer_that_reads_on_after_a_close_gets_a_clean_end(small_reader):
    """A close from another task drops what the process left; the consumer
    holding an item then meets the end of the stream, not an error."""
    stream = CommandLineStream([sys.executable, "-c", FLOOD])
    holding = asyncio.Event()
    release = asyncio.Event()
    count = 0

    async def consume():
        nonlocal count
        async for _ in stream:
            count += 1
            holding.set()
            await release.wait()

    task = asyncio.create_task(consume())
    await asyncio.wait_for(holding.wait(), timeout=PROMPT)
    await asyncio.sleep(0.2)
    closing = asyncio.create_task(stream.close())
    await asyncio.sleep(0)
    release.set()

    await asyncio.wait_for(asyncio.gather(closing, task), timeout=PROMPT)

    assert count == 1
    assert stream.return_code is not None and stream.return_code != 0


@pytest.mark.unit
@pytest.mark.asyncio
async def test_close_leaves_no_unread_output_of_a_process_that_already_ended(
    small_reader,
):
    """Just more than the reader takes before asyncio stops reading: the
    process ends by itself, with the end of its output still unread."""
    lines = 2 * borg_stream.LINE_LIMIT // 1001 + 4
    stream = CommandLineStream(
        [
            sys.executable,
            "-c",
            f"import sys\nfor _ in range({lines}):\n    sys.stdout.write('x' * 1000 + '\\n')\n",
        ]
    )
    iterator = stream.__aiter__()
    await anext(iterator)
    for _ in range(PROMPT * 100):
        if stream._process.returncode is not None:
            break
        await asyncio.sleep(0.01)
    assert stream._process.returncode == 0

    await asyncio.wait_for(stream.close(), timeout=PROMPT)

    assert stream._process.stdout.at_eof()
    assert stream.return_code == 0
    await iterator.aclose()
