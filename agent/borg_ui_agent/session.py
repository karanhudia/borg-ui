from __future__ import annotations

import json
import logging
import os
import queue
import socket as socket_module
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse, urlunparse

from agent.borg_ui_agent import __version__
from agent.borg_ui_agent.borg import detect_borg_binaries, detect_platform
from agent.borg_ui_agent.cancel import SELF_CANCELLING_JOB_KINDS
from agent.borg_ui_agent.children import ChildRegistry, install
from agent.borg_ui_agent.client import (
    AGENT_AUTH_HEADER,
    REFUSED,
    RETRY,
    UNANSWERED,
    AgentClient,
    report_answer,
)
from agent.borg_ui_agent.config import AgentConfig
from agent.borg_ui_agent.filesystem import FilesystemBrowseError, browse_filesystem
from agent.borg_ui_agent.outcomes import KeptOutcomes
from agent.borg_ui_agent.runtime import get_capabilities, get_job_handler
from agent.borg_ui_agent.scripts import list_allowed_scripts
from agent.borg_ui_agent.self_upgrade import check_self_upgrade

logger = logging.getLogger(__name__)

# How long an upgrade owns the session after it is requested. Matches
# AGENT_UPGRADE_TIMEOUT_SECONDS on the server, so an endpoint whose reinstall
# never happened starts taking jobs again no earlier than the moment the
# server marks that upgrade failed.
UPGRADE_CLAIM_SECONDS = 600

try:
    from websocket import WebSocketTimeoutException
except Exception:  # pragma: no cover - only used when optional dep is unavailable.
    WebSocketTimeoutException = TimeoutError


# How long the session thread blocks in recv() before it looks at the outbox
# again; also the worst-case delay before a worker's frame reaches the server.
OUTBOX_POLL_SECONDS = 1.0
# How often an idle session emits its application heartbeat + protocol ping.
KEEPALIVE_INTERVAL_SECONDS = 30.0
# How long an outcome the server did not take waits before the next delivery,
# doubling up to the maximum while the server stays away.
OUTCOME_RETRY_INITIAL_SECONDS = 1.0
OUTCOME_RETRY_MAX_SECONDS = 60.0
# How long the server may answer a kept outcome with an error it might lift
# (5xx, 401, 403, 408, 429) before a plain failure takes its place: as long as
# its reaper waits for a silent job (AGENT_JOB_REAP_AFTER). A server that does
# not answer at all is waited for without a limit.
OUTCOME_RETRY_LIMIT_SECONDS = 15 * 60
# How much of a refused report's error ends up in the failure sent instead.
REFUSED_MESSAGE_LIMIT = 500
DELIVERED = "delivered"
# Outbox capacity. Frames are drained once per poll interval, so this only fills
# up if the socket has stopped accepting writes; frames are then dropped rather
# than growing without bound.
OUTBOX_MAX_FRAMES = 1000


def _default_connect(url: str, *, header: list[str], timeout: int):
    from websocket import create_connection

    return create_connection(url, header=header, timeout=timeout)


def _session_url(server_url: str) -> str:
    parsed = urlparse(server_url.rstrip("/"))
    scheme = {"http": "ws", "https": "wss"}.get(parsed.scheme, parsed.scheme)
    path = f"{parsed.path.rstrip('/')}/api/agents/session"
    return urlunparse(
        parsed._replace(scheme=scheme, path=path, params="", query="", fragment="")
    )


def _elapsed_ms(started_at: float) -> int:
    return int(round((time.monotonic() - started_at) * 1000))


def _normalize_tcp_error(exc: Exception) -> tuple[str, str]:
    if isinstance(exc, TimeoutError):
        return "timeout", "Connection timed out"
    if isinstance(exc, ConnectionRefusedError):
        return "connection_refused", "Connection refused"
    if isinstance(exc, OSError):
        return "network_error", str(exc) or exc.__class__.__name__
    return "tcp_check_failed", str(exc) or exc.__class__.__name__


def _open_tcp_connection(host: str, port: int, timeout_seconds: float) -> None:
    connection = socket_module.create_connection((host, port), timeout=timeout_seconds)
    connection.close()


def _send_outcome(
    client: AgentClient, job_id: int, kind: str, body: dict[str, Any]
) -> None:
    """Report a kept job outcome over the REST job API."""
    if kind == "complete":
        client.complete_job(job_id, result=body.get("result") or {})
    elif kind == "fail":
        client.fail_job(job_id, **body)
    elif kind == "cancel":
        if body.get("attempt") is None:
            client.cancel_job(job_id)
        else:
            client.cancel_job(job_id, attempt=body["attempt"])
    elif kind == "refused":
        client.fail_job(job_id, error_message=body["error_message"])
    else:  # pragma: no cover - written by this module only
        raise ValueError(f"unknown outcome kind {kind!r}")


def _deliver_kept_outcome(
    client: AgentClient,
    store: KeptOutcomes,
    job_id: int,
    kind: str,
    body: dict[str, Any],
) -> str:
    """Send an outcome `store` keeps and settle it by the answer. Returns
    DELIVERED, or the report_answer of a report that did not settle it (the
    outcome stays for the next attempt)."""
    try:
        _send_outcome(client, job_id, kind, body)
    except Exception as exc:  # noqa: BLE001 - classified below
        answer = report_answer(exc)
        if answer == UNANSWERED:
            return answer
        reason = "refused the agent's report"
        if answer == RETRY:
            now = time.time()
            if now - store.retrying_since(job_id, now) < OUTCOME_RETRY_LIMIT_SECONDS:
                return answer
            # Kept, the report would keep the job listed, and so active
            # with its repository held, for good.
            answer = REFUSED
            reason = (
                f"did not take the agent's report for "
                f"{OUTCOME_RETRY_LIMIT_SECONDS // 60} minutes"
            )
        if answer == REFUSED and kind in ("complete", "fail"):
            # The server or a proxy will never take this report, yet the
            # job must still end rather than run again: a plain failure
            # takes its place.
            logger.warning(
                "Server %s for job %s; reporting a failure instead: %s",
                reason,
                job_id,
                exc,
            )
            store.keep(
                job_id,
                "refused",
                {
                    "error_message": (f"The server {reason}: {exc}")[
                        :REFUSED_MESSAGE_LIMIT
                    ]
                },
            )
            return REFUSED
        logger.warning("Dropped the outcome of job %s: %s", job_id, exc)
    store.acknowledge(job_id)
    return DELIVERED


def _parse_attempt(value: Any) -> Optional[int]:
    """The attempt the server named for a job, or None (a server before it
    sends none, and a malformed one is not echoed)."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


class SessionCommandClient:
    """Command-scoped client handed to a job handler in a worker thread.

    It deliberately has no socket handle: worker threads never write to the
    WebSocket, they hand frames to the session thread through ``outbox``. See
    the single-writer invariant on :meth:`AgentSessionRuntime.run_session`.
    """

    def __init__(
        self,
        *,
        command_id: str,
        job_id: Optional[int],
        outbox: "queue.Queue[str]",
        closing: Optional[threading.Event] = None,
        artifact_uploader: Optional[Callable[[int, Any], dict[str, Any]]] = None,
        http_client: Optional[AgentClient] = None,
        http_lock: Optional[threading.Lock] = None,
        kept_outcomes: Optional[KeptOutcomes] = None,
        attempt: Optional[int] = None,
        on_outcome_pending: Optional[Callable[[], None]] = None,
    ):
        self.command_id = command_id
        self.job_id = job_id
        self.finished = False
        self.started = False
        # Required, deliberately without a default: a client built without the
        # session's outbox would queue frames nobody drains, i.e. drop them
        # silently. Forgetting it must fail loudly at construction.
        self._outbox = outbox
        self._closing = closing
        self._artifact_uploader = artifact_uploader
        # Terminal job outcomes (result/error/canceled) are delivered over the
        # REST job API, not the WebSocket — see _deliver_terminal. The client
        # wraps one requests.Session shared by all worker threads, so calls are
        # serialized under http_lock.
        self._http_client = http_client
        self._http_lock = http_lock or threading.Lock()
        # Keeps a terminal outcome until the server acknowledges it; the
        # session runtime redelivers what is left (on_outcome_pending).
        self._kept_outcomes = kept_outcomes
        self._on_outcome_pending = on_outcome_pending
        # The run of the job the server dispatched, echoed with every log
        # line so the server can drop a line of an earlier run (#1383).
        self.attempt = attempt

    def upload_artifact(self, job_id: int, data: Any) -> dict[str, Any]:
        """Stream a binary job artifact to the server over HTTP (not the WS)."""
        if self._artifact_uploader is None:
            raise RuntimeError("artifact upload is not available in this session")
        return self._artifact_uploader(job_id, data)

    def start_job(self, job_id: int) -> dict[str, Any]:
        self.started = True
        self._send({"type": "job_started", "job_id": job_id})
        return {"id": job_id, "status": "running"}

    def send_log(
        self,
        job_id: int,
        *,
        sequence: int,
        message: str,
        stream: str = "stdout",
    ) -> dict[str, Any]:
        self._ensure_started(job_id)
        frame: dict[str, Any] = {
            "type": "log",
            "job_id": job_id,
            "sequence": sequence,
            "stream": stream,
            "message": message,
        }
        rest_fields: dict[str, Any] = {}
        if self.attempt is not None:
            frame["attempt"] = self.attempt
            rest_fields["attempt"] = self.attempt
        self._send(
            frame,
            lambda c: c.send_log(
                job_id, sequence=sequence, stream=stream, message=message, **rest_fields
            ),
        )
        return {"accepted": True}

    def send_progress(self, job_id: int, progress: dict[str, Any]) -> dict[str, Any]:
        self._ensure_started(job_id)
        self._send(
            {"type": "progress", "job_id": job_id, **progress},
            lambda c: c.send_progress(job_id, progress),
        )
        return {"id": job_id, "status": "running"}

    def complete_job(self, job_id: int, *, result: dict[str, Any]) -> dict[str, Any]:
        self._ensure_started(job_id)
        self.finished = True
        self._deliver_terminal(
            {"type": "command_result", "job_id": job_id, "result": result},
            job_id,
            "complete",
            {"result": result},
        )
        return {"id": job_id, "status": "completed"}

    def fail_job(
        self,
        job_id: int,
        *,
        error_message: str,
        return_code: Optional[int] = None,
        stderr_tail: Optional[str] = None,
        failure_kind: Optional[str] = None,
        deleted_archives: Optional[int] = None,
    ) -> dict[str, Any]:
        self._ensure_started(job_id)
        self.finished = True
        error: dict[str, Any] = {"message": error_message}
        if return_code is not None:
            error["return_code"] = return_code
        if stderr_tail is not None:
            error["stderr_tail"] = stderr_tail
        if failure_kind is not None:
            error["failure_kind"] = failure_kind
        report: dict[str, Any] = {
            "error_message": error_message,
            "return_code": return_code,
            "stderr_tail": stderr_tail,
            "failure_kind": failure_kind,
        }
        if deleted_archives is not None:
            # only for the job that counts them
            error["deleted_archives"] = deleted_archives
            report["deleted_archives"] = deleted_archives
        self._deliver_terminal(
            {"type": "command_error", "job_id": job_id, "error": error},
            job_id,
            "fail",
            report,
        )
        return {"id": job_id, "status": "failed"}

    def cancel_job(self, job_id: int) -> dict[str, Any]:
        self.finished = True
        attempt = {"attempt": self.attempt} if self.attempt is not None else {}
        self._deliver_terminal(
            {"type": "job_canceled", "job_id": job_id, **attempt},
            job_id,
            "cancel",
            attempt,
        )
        return {"id": job_id, "status": "canceled"}

    def send_result(self, result: dict[str, Any]) -> None:
        self.finished = True
        self._deliver_terminal(
            {"type": "command_result", "job_id": self.job_id, "result": result},
            self.job_id,
            "complete",
            {"result": result},
        )

    def send_error(
        self,
        message: str,
        *,
        code: str = "command_failed",
        return_code: Optional[int] = None,
    ) -> None:
        self.finished = True
        error: dict[str, Any] = {"code": code, "message": message}
        if return_code is not None:
            error["return_code"] = return_code
        self._deliver_terminal(
            {"type": "command_error", "job_id": self.job_id, "error": error},
            self.job_id,
            "fail",
            {"error_message": message, "return_code": return_code},
        )

    def _deliver_terminal(
        self,
        ws_payload: dict[str, Any],
        job_id: Optional[int],
        kind: str,
        body: dict[str, Any],
    ) -> None:
        """Deliver a terminal outcome (result/error/canceled).

        A **persisted** job (``job_id`` set) is reported over the REST job API,
        NOT the WebSocket. A job result can be large (an archive listing is
        hundreds of KB), and REST keeps the socket free for small control frames
        and keepalive. It also survives a session drop: /complete, /fail and
        /cancel are idempotent, so a retry or late delivery is a no-op, whereas a
        WebSocket frame lost with the session orphans the job until the reaper
        cleans it up 15 minutes later. The client wraps one requests.Session
        shared by all worker threads, so calls are serialized under _http_lock.

        The outcome is kept (``kept_outcomes``) before it is sent, and dropped
        only once the server has answered it. Until then the job stays in
        ``running_job_ids``, so a hello or heartbeat does not report it as
        gone and the server does not run it again (#1377); the session
        runtime redelivers it.

        An **ephemeral** command (``job_id`` is None, e.g. an interactive
        filesystem browse) has no job row, so its result is correlated by
        command_id and must come back over the same session that carries the
        pending request. It is queued for the session thread like any other frame.
        """
        if self.job_id is not None and self._http_client is not None:
            if job_id is None:
                job_id = self.job_id
            store = self._kept_outcomes
            if store is None:
                with self._http_lock:
                    try:
                        _send_outcome(self._http_client, job_id, kind, body)
                    except Exception:
                        logger.warning(
                            "Failed to deliver terminal job outcome over REST "
                            "for job %s",
                            job_id,
                            exc_info=True,
                        )
                return
            store.keep(job_id, kind, body)
            with self._http_lock:
                answer = _deliver_kept_outcome(
                    self._http_client, store, job_id, kind, body
                )
            if answer != DELIVERED:
                logger.warning(
                    "Server did not take the outcome of job %s (%s); kept for "
                    "redelivery",
                    job_id,
                    answer,
                )
                if self._on_outcome_pending is not None:
                    self._on_outcome_pending()
            return
        self.enqueue(ws_payload)

    def _send(
        self,
        payload: dict[str, Any],
        http_call: Optional[Callable[[AgentClient], Any]] = None,
    ) -> None:
        """Best-effort telemetry send (job_started/progress/log). Losing one
        is harmless; terminal results go through _deliver_terminal instead.
        Once the session is closing nothing queued here is delivered, but the
        worker runs on and its keepalive must still reach the server (the
        reaper fails a job without activity), so a frame the outbox refuses
        goes over REST when `http_call` names its request."""
        if self.enqueue(payload) or http_call is None:
            return
        if self.job_id is None or self._http_client is None:
            return
        with self._http_lock:
            try:
                http_call(self._http_client)
            except Exception:  # noqa: BLE001 - best effort, the next one is due
                logger.debug(
                    "Dropped a %s frame for job %s after the session closed",
                    payload.get("type"),
                    self.job_id,
                    exc_info=True,
                )

    def enqueue(self, payload: dict[str, Any]) -> bool:
        """Hand one frame to the session thread, which owns the socket.

        Returns False when the frame was not queued: the session is already
        closing (nothing queued now can still be delivered), or the outbox is
        full because the socket has stopped draining.
        """
        if self._closing is not None and self._closing.is_set():
            return False
        message = json.dumps({"command_id": self.command_id, **payload})
        try:
            self._outbox.put_nowait(message)
        except queue.Full:
            logger.warning(
                "Agent session outbox is full; dropping %s frame for command %s",
                payload.get("type"),
                self.command_id,
            )
            return False
        return True

    def _ensure_started(self, job_id: int) -> None:
        if not self.started:
            self.start_job(job_id)


class AgentSessionRuntime:
    def __init__(
        self,
        config: AgentConfig,
        *,
        connect: Optional[Callable[..., Any]] = None,
        sleep: Callable[[float], None] = time.sleep,
        timeout_seconds: int = 30,
        http_client: Optional[AgentClient] = None,
        children_dir: Optional[Path] = None,
        outcome_retry_seconds: tuple[float, float] = (
            OUTCOME_RETRY_INITIAL_SECONDS,
            OUTCOME_RETRY_MAX_SECONDS,
        ),
    ):
        self.config = config
        self.connect = connect or _default_connect
        self.sleep = sleep
        self.timeout_seconds = timeout_seconds
        # HTTP client used to stream binary artifacts (e.g. extracted files) to
        # the server out-of-band, so they never go through the WebSocket.
        self._artifact_client = AgentClient.from_config(config)
        # REST client used to re-deliver terminal job frames if the WebSocket
        # drops mid-command (see SessionCommandClient._deliver_terminal).
        self._http_client = http_client or AgentClient.from_config(config)
        # Serializes REST terminal deliveries across worker threads (the client
        # wraps one requests.Session).
        self._http_lock = threading.Lock()
        self._registry_lock = threading.Lock()
        self._cancel_events: dict[int, threading.Event] = {}
        self._pending_cancels: set[int] = set()
        # Jobs whose worker ends its process on cancel and reports `canceled`
        # itself (SELF_CANCELLING_JOB_KINDS); see the cancel command.
        self._self_cancelling_jobs: set[int] = set()
        # Deadline (monotonic) while an upgrade is being requested, held
        # through the restart it causes so a job dispatched after the busy
        # check cannot start under an agent that is about to die. Guarded by
        # _registry_lock, the same lock the cancel registry uses, so the check
        # and the reservation are one atomic step.
        self._upgrading_until: Optional[float] = None
        # Outcomes the server has not acknowledged yet (see outcomes).
        self._kept_outcomes = KeptOutcomes()
        # The children this process starts, so the next agent process can
        # end what a crash leaves running (see children).
        self._children = ChildRegistry(children_dir)
        self._leftovers_ended = False
        self._outcome_retry_seconds = outcome_retry_seconds
        self._outcome_wake = threading.Event()
        self._outcome_thread: Optional[threading.Thread] = None

    def run_forever(
        self,
        *,
        max_iterations: Optional[int] = None,
        initial_backoff_seconds: float = 1,
        max_backoff_seconds: float = 60,
    ) -> None:
        iterations = 0
        backoff_seconds = initial_backoff_seconds
        while True:
            started_at = time.monotonic()
            healthy_session = False
            try:
                self.run_session()
                healthy_session = True
            except Exception as exc:
                logger.warning("Agent session connection failed: %s", exc)
            if healthy_session or time.monotonic() - started_at >= max_backoff_seconds:
                backoff_seconds = initial_backoff_seconds
            iterations += 1
            self.sleep(backoff_seconds)
            if max_iterations is not None and iterations >= max_iterations:
                return
            backoff_seconds = min(backoff_seconds * 2, max_backoff_seconds)

    def run_session(self, *, max_messages: Optional[int] = None) -> None:
        """Open a session and dispatch each server command to a worker thread.

        **Single-writer invariant: this thread is the only one that ever touches
        the socket.** Worker threads hand outgoing frames to ``outbox`` and this
        loop drains them between ``recv()`` calls. The socket may be a TLS
        connection (``wss://``), and an ``ssl.SSLSocket`` is not thread-safe:
        websocket-client guards send and recv with two *different* locks, so a
        worker sending while this loop reads corrupts the OpenSSL state and the
        session dies mid-write. A single lock over both is not an option either —
        the blocking ``recv()`` would lock every sender out.

        The loop also stays in ``recv()`` while a job runs, so websocket-client
        keeps auto-ponging the server's keepalive pings and the session survives
        long backups and checks.
        """
        self._prepare_hello()
        socket = self.connect(
            _session_url(self.config.server_url),
            header=[f"{AGENT_AUTH_HEADER}: Bearer {self.config.agent_token}"],
            timeout=self.timeout_seconds,
        )
        # The connect timeout covers the TCP/TLS handshake; once established the
        # loop wants a short recv timeout so queued frames are not held back.
        self._set_socket_timeout(socket, OUTBOX_POLL_SECONDS)
        outbox: "queue.Queue[str]" = queue.Queue(maxsize=OUTBOX_MAX_FRAMES)
        workers: list[threading.Thread] = []
        # Per-session guard: once set, in-flight workers stop queueing frames
        # that this loop will never get to deliver.
        closing = threading.Event()
        clean_exit = False
        try:
            self._send_hello(socket)
            handled = 0
            last_keepalive_at = None
            while max_messages is None or handled < max_messages:
                self._flush_outbox(socket, outbox)
                try:
                    raw_message = socket.recv()
                except (TimeoutError, WebSocketTimeoutException):
                    now = time.monotonic()
                    if (
                        last_keepalive_at is None
                        or now - last_keepalive_at >= KEEPALIVE_INTERVAL_SECONDS
                    ):
                        last_keepalive_at = now
                        self._send_keepalive(socket)
                    continue
                message = json.loads(raw_message)
                if isinstance(message, dict) and message.get("type") == "command":
                    # Register before the worker thread exists: a session that
                    # drops before _handle_command registers leaves the worker
                    # unsignalable and absent from hello, and the server
                    # redispatches a job still running here. See
                    # _job_id_for_dispatch for why only some messages register.
                    job_id = self._job_id_for_dispatch(message)
                    cancel_event = (
                        self._register_cancel(
                            job_id, command=str(message.get("command") or "")
                        )
                        if job_id is not None
                        else None
                    )
                    try:
                        worker = threading.Thread(
                            target=self._handle_command,
                            args=(outbox, message, closing),
                            kwargs={"cancel_event": cancel_event},
                            daemon=True,
                        )
                        worker.start()
                    except Exception:
                        # The thread never ran, so nothing will ever reach
                        # _handle_command's finally to unregister this id --
                        # do it here or it leaks in _cancel_events (and hello)
                        # permanently.
                        if job_id is not None:
                            self._unregister_cancel(job_id)
                        raise
                    workers.append(worker)
                    workers = [w for w in workers if w.is_alive()]
                handled += 1
            clean_exit = True
        finally:
            if clean_exit:
                # Orderly shutdown (e.g. max_messages reached): let in-flight jobs
                # finish, then flush what they queued before the socket closes.
                for worker in workers:
                    worker.join()
                try:
                    self._flush_outbox(socket, outbox)
                except Exception:
                    pass
            else:
                # The session dropped. Suppress any further frames and return
                # *without* joining -- so run_forever reconnects right away
                # instead of blocking on a possibly-slow job. The workers keep
                # running: a dropped socket is not a cancel, their verdicts go
                # over REST, and the next hello reports them as running. Setting
                # their cancel events here would make the cancel poller end a
                # silent Borg (a long check) on every proxy hiccup.
                closing.set()
            try:
                socket.close()
            except Exception:
                pass

    @contextmanager
    def _writing(self, socket):
        """Raise the socket timeout to the full session timeout for the duration
        of a write, then drop back to the recv poll interval.

        ``settimeout`` bounds writes as well as reads, so every write has to run
        under it: a frame can be hundreds of KB, and on a slow link the poll
        interval would abort it. Wrap *all* writes, not just the large ones —
        a one-second budget is a session-killer wherever it applies.
        """
        self._set_socket_timeout(socket, self.timeout_seconds)
        try:
            yield
        finally:
            self._set_socket_timeout(socket, OUTBOX_POLL_SECONDS)

    def _prepare_hello(self) -> None:
        """Before a hello: on the first one, end the process groups a dead
        agent process left running, so the server does not start a job
        again next to its old hook; then try to deliver every kept outcome,
        so the hello finds those jobs finished. One left over is listed."""
        if not self._leftovers_ended:
            self._leftovers_ended = True
            install(self._children)
            try:
                self._children.end_leftovers()
            except Exception:  # noqa: BLE001 - must not keep the agent offline
                logger.warning("Could not end leftover processes", exc_info=True)
        if self._deliver_pending_outcomes():
            self._wake_outcome_delivery()

    def _deliver_pending_outcomes(self) -> int:
        """Send every kept outcome once; returns how many are still kept.
        Stops when the server does not answer at all (it is away); a job
        whose report it answered with an error does not hold up the next."""
        for job_id, kind, body in self._kept_outcomes.pending():
            with self._http_lock:
                answer = _deliver_kept_outcome(
                    self._http_client, self._kept_outcomes, job_id, kind, body
                )
            if answer == UNANSWERED:
                break
        return len(self._kept_outcomes.pending())

    def _wake_outcome_delivery(self) -> None:
        """Make sure the delivery thread runs and looks at the kept outcomes."""
        with self._registry_lock:
            if self._outcome_thread is None or not self._outcome_thread.is_alive():
                self._outcome_thread = threading.Thread(
                    target=self._outcome_delivery_loop,
                    name="borg-ui-agent-outcomes",
                    daemon=True,
                )
                self._outcome_thread.start()
        self._outcome_wake.set()

    def _outcome_delivery_loop(self) -> None:
        """Redeliver kept outcomes with a growing delay until the server has
        them all, then wait until a delivery fails again."""
        initial, maximum = self._outcome_retry_seconds
        delay = initial
        pause = threading.Event()
        while True:
            if not self._kept_outcomes.pending():
                self._outcome_wake.wait()
                delay = initial
            self._outcome_wake.clear()
            pause.wait(delay)
            try:
                remaining = self._deliver_pending_outcomes()
            except Exception:  # noqa: BLE001 - the thread must outlive a bug
                logger.warning("Outcome delivery failed", exc_info=True)
                remaining = 1
            delay = min(delay * 2, maximum) if remaining else initial

    def _flush_outbox(self, socket, outbox: "queue.Queue[str]") -> None:
        """Write every queued worker frame. Session thread only — see the
        single-writer invariant on run_session. A failing write propagates so
        the loop tears the session down and run_forever reconnects."""
        try:
            message = outbox.get_nowait()
        except queue.Empty:
            return
        with self._writing(socket):
            while True:
                socket.send(message)
                try:
                    message = outbox.get_nowait()
                except queue.Empty:
                    return

    @staticmethod
    def _set_socket_timeout(socket, timeout_seconds: float) -> None:
        settimeout = getattr(socket, "settimeout", None)
        if callable(settimeout):
            settimeout(timeout_seconds)

    def _send_keepalive(self, socket) -> None:
        """Keep an idle session alive. The protocol ping keeps the socket open
        but never reaches application code, so it cannot refresh the server's
        last_seen_at — send an application-level heartbeat too, otherwise an
        idle-but-healthy agent looks stale."""
        with self._writing(socket):
            try:
                # The jobs this process runs, as in the hello: the server
                # settles a job that has left the list (0.1.21).
                socket.send(
                    json.dumps(
                        {
                            "type": "heartbeat",
                            "running_job_ids": self._running_job_ids(),
                        }
                    )
                )
            except Exception:
                pass
            ping = getattr(socket, "ping", None)
            if callable(ping):
                ping()

    def _send_hello(self, socket) -> None:
        """Announce this agent (id, host, borg versions, capabilities) to the server."""
        machine = detect_platform()
        borg_versions = [binary.to_api_payload() for binary in detect_borg_binaries()]
        message = json.dumps(
            {
                "type": "hello",
                "agent_id": self.config.agent_id,
                "hostname": machine["hostname"],
                "agent_version": __version__,
                "timezone": machine.get("timezone"),
                "borg_versions": borg_versions,
                "capabilities": get_capabilities(),
                # The server treats this as authoritative: on this path it
                # requeues-and-redispatches any "claimed"/undelivered job absent
                # from the list, regardless of age (see
                # ignore_age_for_undelivered in app/api/agents.py). _cancel_events
                # lives on this instance, not the session, so a worker whose
                # cancellation is still cooperative-pending survives a dropped
                # socket and keeps running here. Reporting an empty list on
                # reconnect would tell the server "I have nothing," and it would
                # requeue and redispatch a job this agent is still executing —
                # double-running a durable operation. A job whose outcome the
                # server has not acknowledged is listed for the same reason.
                "running_job_ids": self._running_job_ids(),
            }
        )
        with self._writing(socket):
            socket.send(message)

    def _running_job_ids(self) -> list[int]:
        """Snapshot of the jobs this agent must not be asked to run again:
        those with a live worker on this agent instance right now (registered
        in _register_cancel, cleared in _unregister_cancel's finally) and
        those whose outcome the server has not acknowledged. Taken under
        _registry_lock; the lock is released before this returns so hello's
        I/O never runs while holding it."""
        with self._registry_lock:
            running = set(self._cancel_events.keys())
        return sorted(running | self._kept_outcomes.job_ids())

    @staticmethod
    def _job_id_for_dispatch(message: dict[str, Any]) -> Optional[int]:
        """Return the job id if, and only if, this message will reach a job
        handler in _handle_command below -- i.e. it survives every one of
        that method's early returns. Used by the session loop to register the
        cancel event before the worker thread starts (see the register-before-
        start comment in run_session); kept in lockstep with _handle_command's
        own dispatch conditions on purpose, since a mismatch would either miss
        the registration (the race this exists to close) or register an id
        that nothing ever unregisters (a permanent phantom in hello)."""
        command = str(message.get("command") or "")
        if command in (
            "filesystem.browse",
            "diagnostics.run",
            "agent.repository_defaults",
            "agent.list_scripts",
            "agent.upgrade",
            "cancel",
        ):
            return None
        raw_job_id = message.get("job_id")
        # Cast defensively: this runs on the session thread, so an unparseable
        # job_id raised here would unwind the whole session. Inside
        # _handle_command -- a daemon worker -- the same bad value only kills
        # that one command. Returning None keeps it out of the registry and
        # leaves _handle_command to fail it exactly as it did before.
        # OverflowError is not hypothetical: json.loads turns 1e400 into
        # float("inf"), and int(inf) raises it rather than ValueError.
        try:
            job_id = int(raw_job_id) if raw_job_id is not None else None
        except (TypeError, ValueError, OverflowError):
            return None
        if job_id is None or get_job_handler(command) is None:
            return None
        return job_id

    def _handle_command(
        self,
        outbox: "queue.Queue[str]",
        message: dict[str, Any],
        closing: Optional[threading.Event] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> None:
        """Handle one server command (runs in a worker thread): ack it, then run
        the matching handler with cooperative cancellation wired in. Outgoing
        frames go to ``outbox`` for the session thread to write; ``closing``
        suppresses them once the owning session has been torn down.

        ``cancel_event`` is the event the session loop already registered for
        this job via _job_id_for_dispatch/_register_cancel, closing the
        register-before-start race (see run_session). It defaults to None so
        direct callers (tests, or any future caller that predates this) keep
        working: this method then falls back to registering it itself, same
        as before this fix."""
        command_id = str(message.get("command_id") or "")
        command = str(message.get("command") or "")
        raw_job_id = message.get("job_id")
        job_id = int(raw_job_id) if raw_job_id is not None else None
        payload = (
            message.get("payload") if isinstance(message.get("payload"), dict) else {}
        )
        attempt = _parse_attempt(message.get("attempt"))
        client = SessionCommandClient(
            command_id=command_id,
            job_id=job_id,
            outbox=outbox,
            closing=closing,
            artifact_uploader=self._artifact_client.upload_artifact,
            http_client=self._http_client,
            http_lock=self._http_lock,
            kept_outcomes=self._kept_outcomes,
            attempt=attempt,
            on_outcome_pending=self._wake_outcome_delivery,
        )

        client.enqueue({"type": "command_ack", "job_id": job_id})

        if command == "filesystem.browse":
            self._handle_filesystem_browse(client, payload)
            return

        if command == "diagnostics.run":
            self._handle_diagnostics(client, payload)
            return

        if command == "agent.repository_defaults":
            self._handle_repository_defaults(client, payload)
            return

        if command == "agent.list_scripts":
            self._handle_list_scripts(client, payload)
            return

        if command == "agent.upgrade":
            self._handle_upgrade(client)
            return

        if command == "cancel":
            # Signal the worker running this job so it actually stops. A worker
            # of a kind that ends its process on cancel emits its own
            # job_canceled once the process has ended, which is when the
            # server may release the repository to other work. For any other
            # job, or when no worker runs it, the cancel is recorded here via
            # the cancel path (idempotent /cancel) so the outcome is captured. NOT
            # send_result — that routes through complete_job and would wrongly
            # finalize the target job as completed. The server dispatches cancel
            # fire-and-forget (wait_for_result=False), so no response is expected.
            # A job whose outcome is kept for redelivery has finished: a
            # canceled report would take the place of its real outcome.
            if (
                job_id is not None
                and not self._signal_cancel(job_id)
                and not self._kept_outcomes.has(job_id)
            ):
                client.cancel_job(job_id)
            return

        handler = get_job_handler(command)
        if handler is None or job_id is None:
            client.send_error(
                f"Unsupported agent session command: {command}",
                code="unsupported_command",
            )
            return

        if self._upgrade_claimed():
            # Refusing is what makes the upgrade's busy check hold: this
            # process is about to be restarted, so a job started here would be
            # orphaned by it. Failing now lets the server retry the job against
            # the upgraded agent instead of waiting for the reaper.
            #
            # The session loop registered this id before starting the worker,
            # and the unregister below is in a finally this return skips, so
            # drop it here or hello reports a job that is not running.
            self._unregister_cancel(job_id)
            client.send_error(
                "Agent is upgrading and cannot start new jobs",
                code="upgrade_in_progress",
            )
            return

        # Normally already registered by the session loop before this thread
        # even started (see _job_id_for_dispatch); only register here when a
        # caller invoked this method directly without doing that (e.g. a test).
        if cancel_event is None:
            cancel_event = self._register_cancel(job_id, command=command)
        # The outcome is reported before the worker leaves the registry
        # (finally): between the two the job would be in neither list.
        try:
            result = handler(
                {"id": job_id, "type": command, "payload": payload},
                client,
                should_cancel=cancel_event.is_set,
            )
            if client.finished:
                return
            status = getattr(result, "status", "")
            message_text = getattr(result, "message", "") or f"{command} finished"
            return_code = getattr(result, "return_code", None)
            if status == "completed":
                client.complete_job(job_id, result={"message": message_text})
            elif status == "canceled":
                client.cancel_job(job_id)
            else:
                client.fail_job(
                    job_id,
                    error_message=message_text,
                    return_code=return_code,
                )
        except Exception as exc:
            logger.exception("Agent session command failed", extra={"command": command})
            client.send_error(f"{command} failed: {exc}")
        finally:
            self._unregister_cancel(job_id)
            self._children.forget_ended()

    def _upgrade_claimed(self) -> bool:
        """Whether an upgrade currently owns this session."""
        with self._registry_lock:
            return (
                self._upgrading_until is not None
                and time.monotonic() < self._upgrading_until
            )

    def _reserve_for_upgrade(self) -> list[int]:
        """Claim this session for an upgrade, or report what is running.

        The check and the claim happen under one lock hold, so a job that
        registers concurrently either lands before the claim (and is reported
        here, refusing the upgrade) or after it (and is refused by the
        dispatch guard in _handle_command). Nothing slips between them.

        Returns the running job ids when the upgrade must be refused, and an
        empty list when the claim succeeded. A second upgrade request arriving
        while one is already claimed is refused too, with an empty id list.

        The claim carries a deadline because the reinstall is not guaranteed
        to happen: the root helper refuses a non-https server, a checksum that
        does not match, or a config that names a different server, and in each
        case it aborts with this process still running. A claim without an
        expiry would leave such an endpoint refusing every job until someone
        restarted it by hand, which is worse than the orphaned job the claim
        exists to prevent. The deadline matches the server's own upgrade
        timeout, so the agent starts accepting work again no earlier than the
        moment the server gives up on the upgrade.
        """
        with self._registry_lock:
            running = sorted(self._cancel_events.keys())
            if running:
                return running
            if (
                self._upgrading_until is not None
                and time.monotonic() < self._upgrading_until
            ):
                return [-1]
            self._upgrading_until = time.monotonic() + UPGRADE_CLAIM_SECONDS
            return []

    def _release_upgrade(self) -> None:
        """Undo the claim when the upgrade never actually starts. On success it
        is left to expire: the restart normally gets there first."""
        with self._registry_lock:
            self._upgrading_until = None

    def _register_cancel(self, job_id: int, *, command: str = "") -> threading.Event:
        """Register a cancel Event for ``job_id`` — already set if a cancel for it
        arrived before the worker thread got here (start-up race). ``command``
        is the job kind; see _signal_cancel."""
        event = threading.Event()
        with self._registry_lock:
            if job_id in self._pending_cancels:
                self._pending_cancels.discard(job_id)
                event.set()
            self._cancel_events[job_id] = event
            if command in SELF_CANCELLING_JOB_KINDS:
                self._self_cancelling_jobs.add(job_id)
        return event

    def _signal_cancel(self, job_id: int) -> bool:
        """Request cancellation of ``job_id``; if its worker hasn't registered
        yet, remember the request so it isn't lost. True when a registered
        worker was signalled that reports the cancel itself."""
        with self._registry_lock:
            event = self._cancel_events.get(job_id)
            if event is not None:
                event.set()
                return job_id in self._self_cancelling_jobs
            self._pending_cancels.add(job_id)
            return False

    def _unregister_cancel(self, job_id: int) -> None:
        """Drop the cancel Event (and any pending flag) for a finished job."""
        with self._registry_lock:
            self._cancel_events.pop(job_id, None)
            self._pending_cancels.discard(job_id)
            self._self_cancelling_jobs.discard(job_id)

    def _handle_repository_defaults(
        self, client: SessionCommandClient, payload: dict[str, Any]
    ) -> None:
        """Report the agent's own environment-configured repository target
        (``$BORG_REPO`` / ``$BORG_REMOTE_PATH``) so the UI can pre-fill the
        repository form, plus whether a ``$BORG_PASSPHRASE`` is set — a boolean,
        never the passphrase value itself."""
        client.send_result(
            {
                "repo": os.environ.get("BORG_REPO"),
                "remote_path": os.environ.get("BORG_REMOTE_PATH"),
                "has_passphrase": bool(os.environ.get("BORG_PASSPHRASE")),
            }
        )

    def _handle_filesystem_browse(
        self, client: SessionCommandClient, payload: dict[str, Any]
    ) -> None:
        path = str(payload.get("path") or "/")
        include_hidden = bool(payload.get("include_hidden", False))
        max_items = int(payload.get("max_items") or 0)
        try:
            result = browse_filesystem(path, include_hidden=include_hidden)
        except FilesystemBrowseError as exc:
            client.send_result(exc.to_result())
            return
        except Exception as exc:
            client.send_error(f"Filesystem browse failed: {exc}")
            return

        items = result.get("items")
        if max_items > 0 and isinstance(items, list) and len(items) > max_items:
            result = {
                **result,
                "items": items[:max_items],
                "items_truncated": True,
            }
        client.send_result(result)

    def _handle_list_scripts(
        self, client: SessionCommandClient, payload: dict[str, Any]
    ) -> None:
        """Report the scripts the agent publishes (its allow-list) so the UI can
        offer them for pre/post-backup hooks. Never exposes paths — names only."""
        try:
            scripts = list_allowed_scripts()
        except Exception as exc:  # defensive: listing must never drop the session
            client.send_error(f"Listing agent scripts failed: {exc}")
            return
        client.send_result({"scripts": scripts})

    def _handle_upgrade(self, client: SessionCommandClient) -> None:
        """Ask this endpoint to reinstall itself.

        The whole action is creating one empty file that nothing reads: a
        systemd .path unit watches it and starts the root helper, which takes
        no arguments and reads every parameter from a root-owned config. The
        agent therefore names no version and passes no argv.

        Readiness is re-checked rather than trusted. The capability was
        reported at connect time and the endpoint may have been changed since.
        """
        # Claiming rather than sampling: an upgrade restarts this process, and
        # a job dispatched between a bare check and that restart would be
        # orphaned by it. The claim closes the window, and is held through the
        # restart on purpose.
        running = self._reserve_for_upgrade()
        if running:
            # An upgrade restarts this process, which would orphan whatever
            # job is running under it.
            client.send_error(f"Agent is running jobs {running}", code="upgrade_busy")
            return

        readiness = check_self_upgrade()
        if not readiness.supported or readiness.trigger is None:
            self._release_upgrade()
            client.send_error(
                f"Endpoint cannot upgrade itself: {readiness.reason}",
                code="upgrade_unsupported",
            )
            return

        try:
            readiness.trigger.touch()
        except OSError as exc:
            self._release_upgrade()
            client.send_error(
                f"Could not request upgrade: {exc}", code="upgrade_failed"
            )
            return

        logger.info("Upgrade requested via %s", readiness.trigger)
        client.send_result({"success": True, "trigger": str(readiness.trigger)})

    def _handle_diagnostics(
        self, client: SessionCommandClient, payload: dict[str, Any]
    ) -> None:
        started_at = time.monotonic()
        result: dict[str, Any] = {"success": True}
        target = (
            payload.get("target") if isinstance(payload.get("target"), dict) else None
        )

        if target is not None:
            host = str(target.get("host") or "")
            port = int(target.get("port") or 0)
            timeout_seconds = float(target.get("timeout_seconds") or 3.0)
            tcp_started_at = time.monotonic()
            tcp_result: dict[str, Any] = {
                "target": {
                    "host": host,
                    "port": port,
                    "timeout_seconds": timeout_seconds,
                }
            }
            try:
                _open_tcp_connection(host, port, timeout_seconds)
            except Exception as exc:
                error_code, message = _normalize_tcp_error(exc)
                tcp_result.update(
                    {
                        "status": "failed",
                        "elapsed_ms": _elapsed_ms(tcp_started_at),
                        "error": error_code,
                        "message": message,
                    }
                )
            else:
                tcp_result.update(
                    {
                        "status": "success",
                        "elapsed_ms": _elapsed_ms(tcp_started_at),
                    }
                )
            result["tcp"] = tcp_result

        result["session"] = {"status": "success", "elapsed_ms": _elapsed_ms(started_at)}
        client.send_result(result)
