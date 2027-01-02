"""A small HTTP client for the Borg UI API, shared by both drivers."""

from __future__ import annotations

import time
from typing import Iterable, Optional

import requests

TERMINAL_STATUSES = frozenset(
    {"completed", "completed_with_warnings", "failed", "cancelled", "skipped"}
)


class ApiError(RuntimeError):
    """An API call answered with a status the caller did not expect."""

    def __init__(self, message: str, status_code: int):
        super().__init__(message)
        self.status_code = status_code


class Api:
    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()

    def login(self, username: str = "admin", password: str = "borg-ops-admin") -> None:
        response = self.session.post(
            f"{self.base_url}/api/auth/login",
            data={"username": username, "password": password},
            timeout=30,
        )
        if response.status_code != 200:
            raise ApiError(
                f"login failed: {response.status_code} {response.text}",
                response.status_code,
            )
        token = response.json()["access_token"]
        self.session.headers["X-Borg-Authorization"] = f"Bearer {token}"

    def call(
        self,
        method: str,
        path: str,
        *,
        expected: Iterable[int] = (200,),
        timeout: float = 60,
        **kwargs,
    ) -> requests.Response:
        response = self.session.request(
            method, f"{self.base_url}{path}", timeout=timeout, **kwargs
        )
        if response.status_code not in set(expected):
            raise ApiError(
                f"{method} {path} answered {response.status_code}: {response.text}",
                response.status_code,
            )
        return response

    def get(self, path: str, **kwargs) -> dict:
        return self.call("GET", path, **kwargs).json()

    def post(self, path: str, body: Optional[dict] = None, **kwargs) -> dict:
        return self.call("POST", path, json=body, **kwargs).json()

    # Jobs: every job of the five operations is an operation row, whatever
    # the Borg major, so status and cancel need no driver.

    def operation(self, job_id: int) -> dict:
        return self.get(f"/api/operations/{job_id}")

    def wait_for_end(self, job_id: int, timeout: float = 120) -> dict:
        deadline = time.monotonic() + timeout
        while True:
            operation = self.operation(job_id)
            if operation["status"] in TERMINAL_STATUSES:
                return operation
            if time.monotonic() > deadline:
                raise AssertionError(
                    f"job {job_id} still {operation['status']} after {timeout:.0f} s"
                )
            time.sleep(0.25)

    def wait_for_status(self, job_id: int, status: str, timeout: float = 60) -> dict:
        """Until the job reads `status`, whatever it read before."""
        deadline = time.monotonic() + timeout
        while True:
            operation = self.operation(job_id)
            if operation["status"] == status:
                return operation
            if time.monotonic() > deadline:
                raise AssertionError(
                    f"job {job_id} reads {operation['status']}, not {status}, "
                    f"after {timeout:.0f} s"
                )
            time.sleep(0.25)

    def cancel(self, kind: str, job_id: int) -> requests.Response:
        """The cancel the job lists send, for any kind. 409 means the job
        had already ended; the caller decides whether that is allowed."""
        return self.call(
            "POST", f"/api/activity/{kind}/{job_id}/cancel", expected=(200, 409)
        )

    def running_jobs(self, repo_id: int) -> dict:
        return self.get(f"/api/repositories/{repo_id}/running-jobs")

    def backup_jobs(self) -> list[dict]:
        return self.get("/api/backup/jobs", params={"manual_only": "true"})["jobs"]

    def prune_preview(self, repo_id: int, retention: dict) -> dict:
        """What a prune would keep and delete: Borg's dry run."""
        return self.post(f"/api/repositories/{repo_id}/prune/preview", retention)

    def capabilities(self) -> dict:
        """Which Borg majors this server runs. Only these three values leave
        here: the full answer also names the licence and its instance."""
        info = self.get("/api/system/info")
        return {
            "borg_version": info.get("borg_version"),
            "borg2_version": info.get("borg2_version"),
            "borg_v2": bool(info.get("feature_access", {}).get("borg_v2")),
        }
