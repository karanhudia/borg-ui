"""What a restore keeps of Borg's output: bounded, and what it needs of the
rest taken line by line."""

import json

import pytest

from app.services.borg_job_process import LINE_LIMIT
from app.services.restore_output import (
    DENIED_PATHS_LIMIT,
    OVERLONG_MARKER,
    RestoreOutput,
    StderrLines,
)
from app.utils.restore_errors import restore_diagnostic


@pytest.mark.unit
def test_lines_split_at_carriage_returns_and_newlines_across_chunks():
    lines = StderrLines()
    assert lines.feed(b"one\rtw") == ["one"]
    assert lines.feed(b"o\n\n  \r\nthree") == ["two"]
    assert lines.feed(b"") == ["three"]
    assert lines.feed(b"") == []


@pytest.mark.unit
def test_a_line_over_the_limit_is_marked_across_chunks():
    lines = StderrLines()
    out = lines.feed(b"start\n" + b"z" * LINE_LIMIT)
    out += lines.feed(b"z" * 10)
    out += lines.feed(b"z" * LINE_LIMIT)
    out += lines.feed(b"zz\nnext\n")
    assert out == ["start", OVERLONG_MARKER, "next"]


@pytest.mark.unit
def test_a_line_over_the_limit_at_the_end_of_the_stream_is_marked():
    lines = StderrLines()
    assert lines.feed(b"z" * (LINE_LIMIT + 1)) == []
    assert lines.feed(b"") == [OVERLONG_MARKER]


@pytest.mark.unit
def test_the_window_bounds_lines_per_stream():
    output = RestoreOutput(head=2, tail=3)
    for n in range(10):
        output.add_stderr(f"err {n}")
        output.add_stdout(f"out {n}")
    assert output.stderr.lines() == [
        "err 0",
        "err 1",
        "... 5 lines omitted ...",
        "err 7",
        "err 8",
        "err 9",
    ]
    assert len(output.stdout.lines()) == 6


@pytest.mark.unit
@pytest.mark.parametrize(
    "lines",
    [
        ["plain failure", "another plain one"],
        [
            json.dumps({"type": "progress_percent", "info": ["/x"]}),
            json.dumps(
                {
                    "type": "log_message",
                    "levelname": "ERROR",
                    "message": " Permission denied password=private-secret ",
                }
            ),
            json.dumps({"type": "log_message", "levelname": "INFO", "message": "x"}),
            "123",
            '"a JSON string"',
            "{not json",
        ],
        [f"message {n}" for n in range(12)],
        ['failure password="' + "secret " * 500 + '" final storage error'],
    ],
)
def test_the_diagnostic_equals_the_one_of_the_whole_output(lines):
    output = RestoreOutput(head=1, tail=1)
    for line in lines:
        output.add_stderr(line)
    assert output.diagnostic() == restore_diagnostic("\n".join(lines))
    assert "private-secret" not in output.diagnostic()


@pytest.mark.unit
def test_add_stderr_gives_the_json_record_of_a_line():
    output = RestoreOutput()
    record = {"type": "progress_percent", "current": 1}
    assert output.add_stderr(json.dumps(record)) == record
    assert output.add_stderr("plain") is None
    assert output.add_stderr("[1, 2]") is None


@pytest.mark.unit
def test_denied_paths_are_bounded():
    output = RestoreOutput()
    for n in range(DENIED_PATHS_LIMIT + 5):
        output.add_stderr(f"local/f{n}: open: [Errno 13] Permission denied")
    output.add_stderr("local/f0: open: [Errno 13] Permission denied")
    paths = output.denied_paths()
    assert len(paths) == DENIED_PATHS_LIMIT
    assert paths[0] == "local/f0"
    assert paths[-1] == f"local/f{DENIED_PATHS_LIMIT - 1}"


@pytest.mark.unit
def test_a_json_line_that_does_not_parse_names_no_denied_path():
    output = RestoreOutput()
    output.add_stderr('{"message": "local/x: open: [Errno 13] Permission denied"')
    assert output.denied_paths() == []


@pytest.mark.unit
def test_a_line_over_the_limit_that_ends_in_the_same_chunk_is_marked():
    lines = StderrLines()
    assert lines.feed(b"z" * LINE_LIMIT) == []
    assert lines.feed(b"z\nnext\n") == [OVERLONG_MARKER, "next"]


@pytest.mark.unit
def test_a_line_of_exactly_the_limit_is_kept():
    lines = StderrLines()
    assert lines.feed(b"z" * LINE_LIMIT + b"\n") == ["z" * LINE_LIMIT]


@pytest.mark.unit
def test_the_marker_of_a_line_left_out_is_no_message_of_borg():
    output = RestoreOutput()
    output.add_stderr("local/x: open: [Errno 13] Permission denied")
    for _ in range(10):
        output.add_stderr(OVERLONG_MARKER)
    assert output.diagnostic() == "local/x: open: [Errno 13] Permission denied"
    assert output.stderr.lines()[-1] == OVERLONG_MARKER


@pytest.mark.unit
def test_last_messages_are_named_only_when_the_window_left_lines_out():
    output = RestoreOutput(head=1, tail=1)
    output.add_stderr("first")
    output.add_stderr("last")
    assert output.messages_left_out() == []
    output.add_stderr("one more")
    assert output.messages_left_out() == ["first", "last", "one more"]


@pytest.mark.unit
def test_paths_beyond_the_limit_are_counted():
    output = RestoreOutput()
    for n in range(DENIED_PATHS_LIMIT + 3):
        output.add_stderr(f"local/f{n}: open: [Errno 13] Permission denied")
    assert output.denied_left_out == 3


@pytest.mark.unit
def test_a_line_nested_deeper_than_the_parser_goes_is_plain_text():
    output = RestoreOutput()
    line = "[" * 20000
    assert output.add_stderr(line) is None
    assert (
        output.diagnostic()
        == line[:200]
        + "\n... [truncated] ...\n"
        + line[-(800 - len("\n... [truncated] ...\n")) :]
    )


@pytest.mark.unit
def test_paths_inside_a_denied_folder_take_no_room():
    output = RestoreOutput()
    output.add_stderr("local/etc: mkdir: [Errno 13] Permission denied: 'etc'")
    for n in range(DENIED_PATHS_LIMIT + 5):
        output.add_stderr(f"local/etc/f{n}: open: [Errno 13] Permission denied")
    output.add_stderr("local/etcetera: open: [Errno 13] Permission denied")
    assert output.denied_paths() == ["local/etc", "local/etcetera"]
    assert output.denied_left_out == 0


def _denied_line(path):
    return f"{path}: open: [Errno 13] Permission denied"


def _fastest_seconds(works, repeat=5):
    """The fastest of a few runs of each work, the works taking turns: a
    loaded machine slows some runs, not all, and a change of load reaches
    every work alike."""
    import time

    fastest = [None] * len(works)
    for _ in range(repeat):
        for index, work in enumerate(works):
            started = time.perf_counter()
            work()
            seconds = time.perf_counter() - started
            if fastest[index] is None or seconds < fastest[index]:
                fastest[index] = seconds
    return fastest


@pytest.mark.unit
def test_a_deep_path_is_checked_in_time_linear_in_its_length():
    # One path of 30000 components against 1000 paths of 30: the same number
    # of components to take up and then to check again. A linear check takes
    # about as long for both; one that builds every ancestor prefix takes
    # hundreds of times longer for the deep one. The two take turns, so a
    # slow machine slows both.
    deep_lines = [_denied_line("/".join(["b"] * 30000))]
    short_lines = [
        _denied_line("/".join([f"c{n}"] + ["c"] * 29))
        for n in range(DENIED_PATHS_LIMIT)
    ]
    outputs = []

    def take_up_and_check(lines):
        def work():
            output = RestoreOutput()
            for line in lines:
                output.add_stderr(line)
            for line in lines:
                output.add_stderr(line)
            outputs.append(output)

        return work

    deep_seconds, short_seconds = _fastest_seconds(
        [take_up_and_check(deep_lines), take_up_and_check(short_lines)]
    )
    assert deep_seconds < 20 * short_seconds
    assert outputs[-2].denied_paths() == ["/".join(["b"] * 30000)]
    assert outputs[-1].denied_left_out == 0
