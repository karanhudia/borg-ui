"""Fixtures of the Borg operations suite. Run it with run.sh or inside.sh.

The suite talks to a live server that runs on the same machine (it reads
the repositories and the server's processes directly), so a bare `pytest`
without that server does not collect it.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import uuid
from contextlib import closing
from pathlib import Path

import pytest

from tests.borg_ops.client import Api
from tests.borg_ops.control import BorgControl, end_process
from tests.borg_ops.drivers import DRIVERS, BorgDriver, Repo
from tests.borg_ops.notifications import Receiver

SERVER = os.environ.get("BORG_OPS_E2E_URL")

if not SERVER:
    collect_ignore_glob = ["test_*.py"]


def pytest_addoption(parser):
    parser.addoption(
        "--borg-major",
        action="append",
        type=int,
        choices=sorted(DRIVERS),
        help="Borg major to run (repeatable; both by default)",
    )


def pytest_generate_tests(metafunc):
    """Every case runs once per selected Borg major, and its name starts with
    it (`borg1-…`, `borg2-…`). A test module lists its further axes in
    CASE_AXES, parametrised after the major in that order."""
    if "major" in metafunc.fixturenames:
        majors = metafunc.config.getoption("--borg-major") or sorted(DRIVERS)
        metafunc.parametrize(
            "major", sorted(set(majors)), ids=lambda m: f"borg{m}", scope="session"
        )
    for axis, values in getattr(metafunc.module, "CASE_AXES", {}).items():
        if axis in metafunc.fixturenames:
            metafunc.parametrize(axis, list(values))


@pytest.fixture(scope="session")
def api() -> Api:
    client = Api(SERVER)
    client.login()
    return client


_licence = {"given": False}


def _import_licence(api: Api) -> str | None:
    """Give the server the Borg 2 test plan, offline; return what went wrong.

    The entitlement document is bound to the instance id it was issued for,
    and a fresh database has a random one, so the stored id is written into
    the server's database first and the document imported after. Nothing is
    sent to the licence server.

    The values must not reach a log: nothing here raises with them in scope
    (a traceback may print local variables), and every message names only
    what failed.
    """
    # Taken out of the environment: nothing started or printed later has them.
    instance_id = os.environ.pop("BORG_UI_E2E_INSTANCE_ID", "")
    document = os.environ.pop("BORG_UI_E2E_ENTITLEMENT", "")
    _licence["given"] = bool(document)
    if not instance_id and not document:
        return None
    if not (instance_id and document):
        return (
            "set both BORG_UI_E2E_INSTANCE_ID and BORG_UI_E2E_ENTITLEMENT, or neither"
        )
    try:
        body = json.loads(document)
    except ValueError:
        return "BORG_UI_E2E_ENTITLEMENT is not a JSON document"
    try:
        api.capabilities()  # the server has its licensing row by now
        with closing(sqlite3.connect(os.environ["BORG_OPS_E2E_DATABASE"])) as db:
            rows = db.execute(
                "UPDATE licensing_state SET instance_id = ?", (instance_id,)
            ).rowcount
            db.commit()
        if rows != 1:
            return f"expected one licensing_state row in the database, found {rows}"
        status = api.call(
            "POST", "/api/system/licensing/import", json=body, expected=range(200, 600)
        ).status_code
    except Exception as error:
        return f"importing the entitlement failed: {type(error).__name__}"
    if status != 200:
        return f"the server refused the entitlement document (HTTP {status})"
    return None


@pytest.fixture(scope="session")
def licence_problem(api: Api) -> str | None:
    return _import_licence(api)


@pytest.fixture(scope="session")
def _drivers(api: Api, licence_problem) -> dict[int, BorgDriver]:
    return {major: cls(api) for major, cls in DRIVERS.items()}


@pytest.fixture
def driver(major: int, _drivers, licence_problem) -> BorgDriver:
    """The driver of this case's Borg major. The one reason for a skip is
    Borg 2 without a licence given; a major the server cannot run for any
    other reason fails its cases, so a run never goes green on skips alone."""
    selected = _drivers[major]
    if major == 2 and licence_problem:
        pytest.fail(f"{selected.name}: {licence_problem}", pytrace=False)
    reason = selected.unavailable_reason()
    licence_given = _licence["given"]
    if reason and reason == getattr(selected, "NO_LICENCE", None) and not licence_given:
        pytest.skip(f"{selected.name}: {reason}")
    if reason:
        pytest.fail(f"{selected.name}: {reason}", pytrace=False)
    yield selected
    selected.finish()


@pytest.fixture
def workdir(request) -> Path:
    slug = re.sub(r"[^A-Za-z0-9]+", "-", request.node.name).strip("-")[:60]
    path = Path(os.environ["BORG_OPS_E2E_SCRATCH"]) / f"{slug}-{uuid.uuid4().hex[:6]}"
    path.mkdir(parents=True)
    return path


@pytest.fixture
def make_repo(driver: BorgDriver, workdir: Path):
    """A fresh repository with a small source tree."""

    def make(files: int = 3, encrypted: bool = False) -> Repo:
        source = workdir / "src"
        source.mkdir(exist_ok=True)
        for index in range(files):
            (source / f"file-{index}.txt").write_text(
                f"borg operations e2e {index}\n", encoding="utf-8"
            )
        return driver.create_repository(
            workdir.name, workdir / "repo", [source], encrypted=encrypted
        )

    return make


@pytest.fixture
def borg_control():
    """Instructions for the shimmed Borg commands; released after the test."""
    made: list[BorgControl] = []
    control_dir = Path(os.environ["BORG_OPS_E2E_CONTROL"])

    def control(repo: Repo, command: str, **spec) -> BorgControl:
        instruction = BorgControl(control_dir, repo.path, command, **spec)
        made.append(instruction)
        return instruction

    yield control
    for instruction in made:
        instruction.release()
        # A Borg a failed case left holding its repository goes, so it does
        # not outlive the run; the case has reported it already.
        for pid in instruction.pids():
            end_process(pid)


@pytest.fixture
def notified(api: Api):
    """Have the notifications about a repository sent here; returns the list
    their events are added to. The service goes with the test."""
    receiver = Receiver()
    services: list[int] = []

    def receive(repo: Repo) -> list[dict]:
        service = api.post(
            "/api/notifications",
            {
                "name": f"borg-ops-e2e {repo.id}",
                "service_url": receiver.url,
                "monitor_all_repositories": False,
                "repository_ids": [repo.id],
            },
            expected=(201,),
        )
        services.append(service["id"])
        return receiver.received

    try:
        yield receive
        for service_id in services:
            api.call("DELETE", f"/api/notifications/{service_id}", expected=(204,))
    finally:
        receiver.close()


# The result table: one line per case, one column per Borg major, so a run
# reads as "what holds on which major" at a glance. Skipped cases are listed
# too; nothing is left out.

_RESULTS: dict[str, dict[str, tuple[str, float]]] = {}
_CASE_ID = re.compile(r"^(?P<test>[^\[]+)\[(?P<major>borg\d)-(?P<case>.+)\]$")


def pytest_runtest_logreport(report):
    # This hook also sees the reports of other test directories in a run
    # that collects more than this suite.
    if "tests/borg_ops/" not in report.nodeid:
        return
    match = _CASE_ID.match(report.nodeid.rsplit("::", 1)[-1])
    if not match:
        return
    row = _RESULTS.setdefault(match["case"], {})
    outcome, seconds = row.get(match["major"], ("", 0.0))
    seconds += report.duration
    if report.failed:
        outcome = "FAILED" if report.when == "call" else "ERROR"
    elif report.skipped:
        outcome = "skipped"
    elif report.when == "call" and not outcome:
        outcome = "passed"
    row[match["major"]] = (outcome, seconds)


def pytest_terminal_summary(terminalreporter):
    if not _RESULTS:
        return
    majors = sorted({major for row in _RESULTS.values() for major in row})
    width = max(len(case) for case in _RESULTS)
    terminalreporter.section("Borg operations: results per case and major")
    terminalreporter.write_line(
        f"{'case':<{width}}  " + "  ".join(f"{major:<26}" for major in majors)
    )
    for case, row in _RESULTS.items():
        cells = []
        for major in majors:
            outcome, seconds = row.get(major, ("not run", 0.0))
            cells.append(f"{outcome + f' ({seconds:.1f} s)':<26}")
        terminalreporter.write_line(f"{case:<{width}}  " + "  ".join(cells))
