"""A streamed folder download whose client goes away."""

import asyncio

import anyio
import pytest
from starlette.requests import ClientDisconnect

# How the server learns that its client is gone: from a failed send (ASGI
# 2.4), before or after the body began, or from the receive channel, which
# cancels the response (before 2.4) while it sends or while it waits for Borg.
WAYS_TO_LEAVE = ["before_the_body", "send_fails", "while_sending", "while_reading"]

# The request is cancelled while it still waits for Borg's first bytes: no
# response exists yet.
BEFORE_THE_FIRST_BYTES = "before_the_first_bytes"


class AbandonedTarDownload:
    """Borg's tar stream and the client of its download, which takes the
    first chunk at most and then leaves."""

    return_code = None
    stderr = ""

    def __init__(self, leaves: str):
        self.leaves = leaves
        self.killed = False
        self.body_chunks = []
        self._server_waits = asyncio.Event()

    def __aiter__(self):
        async def chunks():
            if self.leaves == BEFORE_THE_FIRST_BYTES:
                self._server_waits.set()
                await asyncio.Event().wait()  # Borg has sent nothing yet
            yield b"first"
            if self.leaves == "while_reading":
                self._server_waits.set()
                await asyncio.Event().wait()  # Borg has no more bytes yet
            while True:
                yield b"more"

        return chunks()

    async def close(self):
        self.killed = True
        await asyncio.sleep(0.01)  # the wait for the killed process

    async def _send(self, message):
        if message["type"] != "http.response.body":
            if self.leaves == "before_the_body":
                raise OSError("connection reset")
            return
        if self.body_chunks and self.leaves == "send_fails":
            raise OSError("connection reset")
        if self.body_chunks and self.leaves == "while_sending":
            self._server_waits.set()
            await asyncio.Event().wait()  # the client reads no more
        self.body_chunks.append(message["body"])

    async def _receive(self):
        await self._server_waits.wait()
        return {"type": "http.disconnect"}

    async def cancel(self, wait_for_first_bytes) -> None:
        """Run the wait for Borg's first bytes and cancel it the way a
        request's task group does: every later wait is cancelled as well."""
        async with anyio.create_task_group() as request:

            async def cancel_once_it_waits():
                await self._server_waits.wait()
                request.cancel_scope.cancel()

            request.start_soon(cancel_once_it_waits)
            await wait_for_first_bytes()

    async def serve(self, response) -> None:
        """Run the response until its client is gone."""
        send_raises = self.leaves in ("before_the_body", "send_fails")
        spec_version = "2.4" if send_raises else "2.3"
        scope = {"type": "http", "asgi": {"spec_version": spec_version}}
        if send_raises:
            with pytest.raises(ClientDisconnect):
                await response(scope, self._receive, self._send)
        else:
            await response(scope, self._receive, self._send)
        expected = [] if self.leaves == "before_the_body" else [b"first"]
        assert self.body_chunks == expected
