"""A streamed agent download whose job fails after its upload ended.

The agent uploads a file or tar export as Borg writes it; the upload ends
cleanly however Borg ended (the watchdog's kill closes stdout as a normal
exit does), and the job's verdict arrives after the upload. The browser
must not be left with a download that looks finished when that verdict is
a failure, nor when the stream broke off after the headers.
"""

import asyncio
from contextlib import contextmanager
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from starlette.requests import ClientDisconnect

from tests.unit.test_agent_repository_server_borg import (
    ARCHIVE_ID,
    _agent,
    _agent_jobs,
    _repo,
)

# What uvicorn reports: Starlette also listens for the client's disconnect.
SCOPE = {
    "type": "http",
    "asgi": {"version": "3.0", "spec_version": "2.3"},
    "http_version": "1.1",
    "method": "GET",
    "scheme": "http",
    "path": "/",
    "raw_path": b"/",
    "query_string": b"",
    "root_path": "",
    "headers": [(b"host", b"testserver")],
    "client": ("127.0.0.1", 50000),
    "server": ("testserver", 80),
}

FILE = "file"
TAR = "tar"
JOB_KINDS = {
    FILE: "repository.extract_archive_file",
    TAR: "repository.export_archive_tar",
}


def _streaming_agent(db):
    agent = _agent(db)
    agent.capabilities = [
        *agent.capabilities,
        "artifact.upload",
        "repository.export_archive_tar",
    ]
    db.commit()
    return agent


async def _serve(app, scope=None) -> tuple[list[dict], BaseException | None]:
    """Run an ASGI app or response as the server does; the messages it sent
    and what it raised."""
    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    async def receive():
        await asyncio.Event().wait()  # the client stays

    try:
        await app(dict(scope or SCOPE), receive, send)
    except Exception as exc:  # noqa: BLE001 - the outcome under test
        return sent, exc
    return sent, None


def _body(sent: list[dict]) -> bytes:
    return b"".join(
        m.get("body", b"") for m in sent if m["type"] == "http.response.body"
    )


def _ended_cleanly(sent: list[dict]) -> bool:
    """Whether the server told its client the body is complete: the last
    body message without `more_body` (HTTP/1.1: the terminating chunk).
    Without it the server closes the connection mid-body."""
    bodies = [m for m in sent if m["type"] == "http.response.body"]
    return bool(bodies) and not bodies[-1].get("more_body", False)


def _fails(job):
    job.status = "failed"
    job.error_message = (
        "repository.extract_archive_file stopped by the watchdog: no output for 300s"
    )


def _completes(job):
    job.status = "completed"


async def _uploads_and_reports(relay, job_id, job, db, verdict):
    """The agent's side after its first chunk: the rest of the upload, a
    clean end, then the job's verdict (None: no verdict arrives)."""
    await relay.push(job_id, b"part two")
    # the upload ends cleanly: Borg's stdout closed
    await relay.close(job_id)
    if verdict is None:
        return
    # the verdict lands after the upload's answer
    await asyncio.sleep(0.05)
    verdict(job)
    db.commit()


@contextmanager
def _agent_runs(rest_of_the_job, first_chunk=b"part one"):
    """Dispatching the job starts the agent: it uploads `first_chunk` (None:
    nothing) and then runs `rest_of_the_job(relay, job_id, job, db)`."""
    from app.services.agent_artifact_relay import agent_artifact_relay

    async def agent_runs(db, agent_job, **_kwargs):
        agent_job.status = "running"
        db.commit()
        if first_chunk is not None:
            await agent_artifact_relay.push(agent_job.id, first_chunk)
        asyncio.get_running_loop().create_task(
            rest_of_the_job(agent_artifact_relay, agent_job.id, agent_job, db)
        )

    with (
        patch(
            "app.api.archives.dispatch_agent_job_best_effort",
            new=AsyncMock(side_effect=agent_runs),
        ),
        patch(
            "app.api.archives.dispatch_agent_cancel_if_connected", new=AsyncMock()
        ) as send_cancel,
    ):
        yield send_cancel


async def _start(db, kind: str, borg_version: int):
    from app.api.archives import _stream_agent_archive_file, _stream_agent_archive_tar

    repo = _repo(db, _streaming_agent(db), borg_version=borg_version)
    archive = f"aid:{ARCHIVE_ID}" if borg_version == 2 else "archive-1"
    if kind == FILE:
        return await _stream_agent_archive_file(db, repo, archive, "data/hello.txt")
    return await _stream_agent_archive_tar(db, repo, archive, "/data")


async def _download(db, kind, borg_version, rest_of_the_job):
    with _agent_runs(rest_of_the_job) as send_cancel:
        response = await _start(db, kind, borg_version)
        sent, raised = await _serve(response)
        # the job's verdict, if any, has landed by now
        await asyncio.sleep(0.1)
    (job,) = _agent_jobs(db, JOB_KINDS[kind])
    return response, sent, raised, job, send_cancel


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [FILE, TAR])
@pytest.mark.parametrize("borg_version", [1, 2])
class TestStreamedDownloadVerdict:
    async def test_a_response_ended_before_its_body_starts_takes_the_job_back(
        self, test_db, kind, borg_version
    ):
        from app.services.agent_artifact_relay import agent_artifact_relay

        async def rest(_relay, _job_id, _job, _db):
            pass

        async def send(message):
            assert message["type"] == "http.response.start"
            raise OSError("client gone")

        async def receive():
            await asyncio.Event().wait()

        with _agent_runs(rest) as send_cancel:
            response = await _start(test_db, kind, borg_version)
            try:
                with pytest.raises(ClientDisconnect):
                    await response(
                        {**SCOPE, "asgi": {"version": "3.0", "spec_version": "2.4"}},
                        receive,
                        send,
                    )

                (job,) = _agent_jobs(test_db, JOB_KINDS[kind])
                assert job.status == "cancel_requested"
                assert not agent_artifact_relay.is_registered(job.id)
                assert send_cancel.await_args.args[0].id == job.id
            finally:
                (job,) = _agent_jobs(test_db, JOB_KINDS[kind])
                agent_artifact_relay.unregister(job.id)

    async def test_a_job_that_fails_after_its_upload_does_not_end_the_body(
        self, test_db, kind, borg_version
    ):
        async def rest(relay, job_id, job, db):
            await _uploads_and_reports(relay, job_id, job, db, _fails)

        response, sent, raised, job, send_cancel = await _download(
            test_db, kind, borg_version, rest
        )

        assert response.status_code == 200
        assert _body(sent) == b"part onepart two"
        assert job.status == "failed"
        # the browser must not see a complete download of a failed job
        assert not _ended_cleanly(sent)
        # ended, not crashed: nothing for the error handler to report
        assert raised is None
        send_cancel.assert_not_awaited()

    async def test_a_job_that_completes_ends_the_body(
        self, test_db, kind, borg_version
    ):
        from app.api.archives import _take_back_streamed_agent_job

        async def rest(relay, job_id, job, db):
            await _uploads_and_reports(relay, job_id, job, db, _completes)

        with patch(
            "app.api.archives._take_back_streamed_agent_job",
            wraps=_take_back_streamed_agent_job,
        ) as take_back:
            response, sent, raised, job, send_cancel = await _download(
                test_db, kind, borg_version, rest
            )

        assert raised is None
        assert response.status_code == 200
        assert _body(sent) == b"part onepart two"
        assert job.status == "completed"
        assert _ended_cleanly(sent)
        send_cancel.assert_not_awaited()
        take_back.assert_not_awaited()

    async def test_a_verdict_that_does_not_come_does_not_end_the_body(
        self, test_db, kind, borg_version
    ):
        async def rest(relay, job_id, job, db):
            await _uploads_and_reports(relay, job_id, job, db, None)

        with patch("app.api.archives.AGENT_DOWNLOAD_VERDICT_TIMEOUT", 0.2):
            response, sent, raised, job, send_cancel = await _download(
                test_db, kind, borg_version, rest
            )

        assert raised is None
        assert _body(sent) == b"part onepart two"
        assert not _ended_cleanly(sent)
        # the job that outlived its upload is taken back
        assert job.status == "cancel_requested"
        assert send_cancel.await_args.args[0].id == job.id

    async def test_an_upload_that_breaks_off_does_not_end_the_body(
        self, test_db, kind, borg_version
    ):
        from app.api.archives import _take_back_streamed_agent_job

        async def rest(relay, job_id, job, db):
            await relay.close(job_id, error="connection reset")

        with patch(
            "app.api.archives._take_back_streamed_agent_job",
            wraps=_take_back_streamed_agent_job,
        ) as take_back:
            response, sent, raised, job, send_cancel = await _download(
                test_db, kind, borg_version, rest
            )

        assert raised is None
        assert _body(sent) == b"part one"
        assert not _ended_cleanly(sent)
        assert job.status == "cancel_requested"
        assert send_cancel.await_args.args[0].id == job.id
        take_back.assert_awaited_once_with(test_db, job.id)

    async def test_a_stalled_upload_does_not_end_the_body(
        self, test_db, kind, borg_version
    ):
        async def rest(relay, job_id, job, db):
            pass  # no more bytes

        with patch("app.api.archives.AGENT_ARTIFACT_IDLE_TIMEOUT", 0.05):
            response, sent, raised, job, send_cancel = await _download(
                test_db, kind, borg_version, rest
            )

        assert raised is None
        assert _body(sent) == b"part one"
        assert not _ended_cleanly(sent)
        assert job.status == "cancel_requested"


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [FILE, TAR])
class TestEmptyUpload:
    """An upload without a byte: the verdict comes before the headers."""

    async def test_a_failed_job_answers_with_its_error(self, test_db, kind):
        async def rest(relay, job_id, job, db):
            await relay.close(job_id)
            await asyncio.sleep(0.05)
            _fails(job)
            db.commit()

        with _agent_runs(rest, first_chunk=None) as send_cancel:
            with pytest.raises(HTTPException) as exc_info:
                await _start(test_db, kind, 2)

        assert exc_info.value.status_code == 502
        (job,) = _agent_jobs(test_db, JOB_KINDS[kind])
        assert job.status == "failed"
        send_cancel.assert_not_awaited()

    async def test_a_completed_job_is_an_empty_file(self, test_db, kind):
        async def rest(relay, job_id, job, db):
            await relay.close(job_id)
            await asyncio.sleep(0.05)
            _completes(job)
            db.commit()

        with _agent_runs(rest, first_chunk=None) as send_cancel:
            response = await _start(test_db, kind, 2)
            sent, raised = await _serve(response)

        assert raised is None
        assert response.status_code == 200
        assert response.headers["content-disposition"].startswith("attachment;")
        assert _body(sent) == b""
        assert _ended_cleanly(sent)
        send_cancel.assert_not_awaited()

    async def test_no_verdict_answers_with_a_timeout(self, test_db, kind):
        async def rest(relay, job_id, job, db):
            await relay.close(job_id)

        with (
            _agent_runs(rest, first_chunk=None) as send_cancel,
            patch("app.api.archives.AGENT_DOWNLOAD_VERDICT_TIMEOUT", 0.2),
        ):
            with pytest.raises(HTTPException) as exc_info:
                await _start(test_db, kind, 2)

        assert exc_info.value.status_code == 504
        (job,) = _agent_jobs(test_db, JOB_KINDS[kind])
        assert job.status == "cancel_requested"
        assert send_cancel.await_args.args[0].id == job.id


@contextmanager
def _route(path, endpoint):
    from app.main import app

    app.add_route(path, endpoint)
    route = app.router.routes.pop()
    # ahead of the SPA catch-all, which would otherwise match first
    app.router.routes.insert(0, route)
    try:
        yield app
    finally:
        app.router.routes.remove(route)


@pytest.mark.unit
@pytest.mark.asyncio
class TestThroughTheApp:
    """The app's own middleware must pass an incomplete end on: one that
    ended the body itself would turn it into a finished download."""

    @staticmethod
    def _download_route(raises: BaseException):
        from app.api.archives import _ClosingStreamingResponse

        async def body():
            yield b"part one"
            raise raises

        async def endpoint(request):
            return _ClosingStreamingResponse(
                body(), media_type="application/octet-stream"
            )

        return endpoint

    async def test_an_incomplete_download_reaches_the_client_incomplete(self):
        from app.api.archives import _DownloadIncomplete

        endpoint = self._download_route(_DownloadIncomplete())
        with (
            _route("/__incomplete_download", endpoint) as app,
            patch("app.main.report_exception") as report,
        ):
            sent, raised = await _serve(
                app, {**SCOPE, "path": "/__incomplete_download"}
            )

        assert raised is None
        start = sent[0]
        assert start["status"] == 200
        assert any(name.lower() == b"x-request-id" for name, _ in start["headers"])
        assert _body(sent) == b"part one"
        assert not _ended_cleanly(sent)
        report.assert_not_called()

    async def test_a_body_that_raises_is_not_ended_by_the_app(self):
        endpoint = self._download_route(OSError("disk gone"))
        with (
            _route("/__broken_download", endpoint) as app,
            patch("app.main.report_exception"),
        ):
            sent, raised = await _serve(app, {**SCOPE, "path": "/__broken_download"})

        assert isinstance(raised, OSError)
        assert _body(sent) == b"part one"
        assert not _ended_cleanly(sent)
