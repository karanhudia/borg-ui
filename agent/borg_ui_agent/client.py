from __future__ import annotations

import threading
import time
import uuid
from typing import Any, Optional

import requests

from agent.borg_ui_agent.config import AgentConfig

AGENT_AUTH_HEADER = "X-Borg-Agent-Authorization"

# Bound the wait for the server's response to an artifact upload. The server-side
# relay abandons a stalled stream after ~60s, so a hung server/proxy that neither
# reads nor closes should not pin this worker thread indefinitely.
ARTIFACT_UPLOAD_READ_TIMEOUT_SECONDS = 120


class AgentClientError(RuntimeError):
    def __init__(self, message: str, *, status_code: Optional[int] = None):
        super().__init__(message)
        # The server's HTTP status when it answered, None when it did not.
        self.status_code = status_code


# How the server answered a job report that raised (see report_answer).
UNANSWERED = "unanswered"
RETRY = "retry"
SETTLED = "settled"
REFUSED = "refused"

# The job is gone or already final: the report has nothing left to do.
_SETTLED_STATUS_CODES = frozenset({404, 409})
# Answers that may turn into an acceptance later.
_RETRYABLE_STATUS_CODES = frozenset({401, 403, 408, 429})


def report_answer(exc: BaseException) -> str:
    """What a failed job report means for the outcome it carried.

    - UNANSWERED: no answer at all; the server is away, try again later.
    - RETRY: a 5xx, or an answer that may change (auth, rate limit).
    - SETTLED: the job is gone or already final (404, 409).
    - REFUSED: any other 4xx; the server or a proxy will never take this
      report (a body too large, one it cannot read), so sending it again
      cannot help.
    """
    status_code = getattr(exc, "status_code", None)
    if not isinstance(exc, AgentClientError) or not isinstance(status_code, int):
        return UNANSWERED
    if status_code >= 500 or status_code in _RETRYABLE_STATUS_CODES:
        return RETRY
    if status_code in _SETTLED_STATUS_CODES or status_code < 400:
        return SETTLED
    return REFUSED


class AgentClient:
    def __init__(
        self,
        server_url: str,
        agent_token: Optional[str] = None,
        *,
        session: Optional[requests.Session] = None,
        upload_session: Optional[requests.Session] = None,
        timeout_seconds: int = 30,
        max_report_attempts: int = 3,
        retry_backoff_seconds: float = 0.1,
    ):
        self.server_url = server_url.rstrip("/")
        self.agent_token = agent_token
        self.session = session or requests.Session()
        # A job's worker, its cancel poller and its keepalive share this
        # client; requests.Session is not thread-safe, so its requests are
        # serialized. An artifact upload streams for as long as its command
        # runs and would hold the others (the cancel check among them) for
        # that long: it gets a session of its own, never the shared one (a
        # caller-supplied `session` is the shared one).
        self._session_lock = threading.Lock()
        self.upload_session = upload_session or requests.Session()
        self.timeout_seconds = timeout_seconds
        self.max_report_attempts = max(1, max_report_attempts)
        self.retry_backoff_seconds = max(0.0, retry_backoff_seconds)
        # A retry of a lost claim response must identify the same polling
        # attempt. Separate agent processes never share this nonce.
        self._claim_attempts: dict[int, str] = {}

    @classmethod
    def from_config(
        cls,
        config: AgentConfig,
        *,
        session: Optional[requests.Session] = None,
        upload_session: Optional[requests.Session] = None,
        timeout_seconds: int = 30,
        max_report_attempts: int = 3,
        retry_backoff_seconds: float = 0.1,
    ) -> "AgentClient":
        return cls(
            config.server_url,
            agent_token=config.agent_token,
            session=session,
            upload_session=upload_session,
            timeout_seconds=timeout_seconds,
            max_report_attempts=max_report_attempts,
            retry_backoff_seconds=retry_backoff_seconds,
        )

    def register(
        self,
        *,
        enrollment_token: str,
        name: str,
        hostname: str,
        os_name: str,
        arch: str,
        agent_version: str,
        borg_versions: list[dict[str, Any]],
        capabilities: list[str],
        labels: Optional[dict[str, Any]] = None,
        timezone: Optional[str] = None,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/api/agents/register",
            authenticated=False,
            json={
                "enrollment_token": enrollment_token,
                "name": name,
                "hostname": hostname,
                "os": os_name,
                "arch": arch,
                "agent_version": agent_version,
                "timezone": timezone,
                "borg_versions": borg_versions,
                "capabilities": capabilities,
                "labels": labels or {},
            },
        )

    def heartbeat(
        self,
        *,
        agent_id: str,
        hostname: str,
        agent_version: str,
        borg_versions: list[dict[str, Any]],
        capabilities: list[str],
        running_job_ids: Optional[list[int]] = None,
        last_error: Optional[str] = None,
        timezone: Optional[str] = None,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/api/agents/heartbeat",
            json={
                "agent_id": agent_id,
                "hostname": hostname,
                "agent_version": agent_version,
                "timezone": timezone,
                "borg_versions": borg_versions,
                "capabilities": capabilities,
                "running_job_ids": running_job_ids or [],
                "last_error": last_error,
            },
        )

    def unregister(self) -> dict[str, Any]:
        return self._request("POST", "/api/agents/unregister", json={})

    def poll_jobs(self, *, limit: int = 1) -> dict[str, Any]:
        return self._request("GET", f"/api/agents/jobs/poll?limit={limit}")

    def claim_job(self, job_id: int) -> dict[str, Any]:
        attempt = self._claim_attempts.setdefault(job_id, uuid.uuid4().hex)
        return self._request(
            "POST", f"/api/agents/jobs/{job_id}/claim", json={"claim_attempt": attempt}
        )

    def start_job(self, job_id: int) -> dict[str, Any]:
        started = self._request("POST", f"/api/agents/jobs/{job_id}/start", json={})
        self._claim_attempts.pop(job_id, None)
        return started

    def send_log(
        self,
        job_id: int,
        *,
        sequence: int,
        message: str,
        stream: str = "stdout",
        attempt: Optional[int] = None,
    ) -> dict[str, Any]:
        """`attempt` names the run the line belongs to (the server hands it
        out with the job); a server before it ignores the field."""
        body: dict[str, Any] = {
            "sequence": sequence,
            "stream": stream,
            "message": message,
        }
        if attempt is not None:
            body["attempt"] = attempt
        return self._request("POST", f"/api/agents/jobs/{job_id}/logs", json=body)

    def send_progress(self, job_id: int, progress: dict[str, Any]) -> dict[str, Any]:
        return self._request(
            "POST", f"/api/agents/jobs/{job_id}/progress", json=progress
        )

    def complete_job(self, job_id: int, *, result: dict[str, Any]) -> dict[str, Any]:
        return self._request(
            "POST", f"/api/agents/jobs/{job_id}/complete", json={"result": result}
        )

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
        """`stderr_tail` and `failure_kind` (see `failure_report`) ride with
        the report: the log lines that carry Borg's reason can land after
        it, and a server before them ignores the two fields.
        `deleted_archives`: how many archives a `repository.delete_archives`
        job deleted before it failed."""
        body: dict[str, Any] = {
            "error_message": error_message,
            "return_code": return_code,
        }
        if stderr_tail is not None:
            body["stderr_tail"] = stderr_tail
        if failure_kind is not None:
            body["failure_kind"] = failure_kind
        if deleted_archives is not None:
            body["deleted_archives"] = deleted_archives
        return self._request("POST", f"/api/agents/jobs/{job_id}/fail", json=body)

    def cancel_job(
        self, job_id: int, *, attempt: Optional[int] = None
    ) -> dict[str, Any]:
        body = {"attempt": attempt} if attempt is not None else {}
        return self._request("POST", f"/api/agents/jobs/{job_id}/cancel", json=body)

    def upload_artifact(self, job_id: int, data: Any) -> dict[str, Any]:
        """Stream a job artifact (e.g. an extracted file) to the server.

        `data` is any object requests can stream — a file-like object or a
        bytes iterator — so the file is never buffered whole in memory. The
        server relays it straight to the waiting download client.
        """
        if not self.agent_token:
            raise AgentClientError("Agent token is required for this request")
        headers = {
            AGENT_AUTH_HEADER: f"Bearer {self.agent_token}",
            "Content-Type": "application/octet-stream",
        }
        try:
            response = self.upload_session.post(
                f"{self.server_url}/api/agents/jobs/{job_id}/artifact",
                headers=headers,
                data=data,
                timeout=(self.timeout_seconds, ARTIFACT_UPLOAD_READ_TIMEOUT_SECONDS),
            )
        except requests.RequestException as exc:
            raise AgentClientError(f"artifact upload failed: {exc}") from exc
        if response.status_code >= 400:
            raise AgentClientError(
                f"artifact upload failed with HTTP {response.status_code}: {response.text}"
            )
        if not response.content:
            return {}
        return response.json()

    def _request(
        self,
        method: str,
        path: str,
        *,
        authenticated: bool = True,
        json: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        headers = {}
        if authenticated:
            if not self.agent_token:
                raise AgentClientError("Agent token is required for this request")
            headers[AGENT_AUTH_HEADER] = f"Bearer {self.agent_token}"

        last_error: Optional[BaseException] = None
        response: Optional[requests.Response] = None
        for attempt in range(self.max_report_attempts):
            try:
                with self._session_lock:
                    response = self.session.request(
                        method,
                        f"{self.server_url}{path}",
                        headers=headers,
                        json=json,
                        timeout=self.timeout_seconds,
                    )
            except requests.RequestException as exc:
                last_error = exc
                if attempt < self.max_report_attempts - 1:
                    time.sleep(self.retry_backoff_seconds)
                    continue
                raise AgentClientError(f"{method} {path} failed: {exc}") from exc

            if response.status_code < 500 or attempt == self.max_report_attempts - 1:
                break
            time.sleep(self.retry_backoff_seconds)

        if response is None:
            raise AgentClientError(f"{method} {path} failed: {last_error}")
        if response.status_code >= 400:
            raise AgentClientError(
                f"{method} {path} failed with HTTP {response.status_code}: {response.text}",
                status_code=response.status_code,
            )
        if not response.content:
            return {}
        return response.json()
