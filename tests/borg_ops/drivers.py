"""One driver per Borg major. The scenarios know only `BorgDriver`.

A driver holds what really differs between Borg 1 and Borg 2 in the API:
- the routes that create a repository and start each operation;
- how an archive is addressed (Borg 1: by name; Borg 2: by id, since a
  Borg 2 archive name is a series shared by many archives), also in a
  restore (Borg 2: the `aid:` selector, as the archive pages send it);
- the Borg command that lists the archives;
- where a mount shows an archive's files;
- the files Borg keeps while it holds a lock;
- whether a failed check sends a notification;
- whether the backup of an archive that a prune or delete removed says so;
- whether this server can run the major at all (Borg 2 is a Pro feature).

Everything both majors share (job status, cancel, running jobs) lives in
`client.Api` and is not part of a driver.
"""

from __future__ import annotations

import json
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Sequence

import requests

from tests.borg_ops.client import Api, ApiError

KEEP_ONE = {
    "keep_hourly": 0,
    "keep_daily": 1,
    "keep_weekly": 0,
    "keep_monthly": 0,
    "keep_quarterly": 0,
    "keep_yearly": 0,
}


@dataclass
class Repo:
    id: int
    path: str  # as the server names it: a directory, or an ssh:// URL
    local_path: str  # where it lies on this machine, for its lock files


@dataclass(frozen=True)
class Archive:
    name: str
    ref: str  # what the driver's delete route takes


class BorgDriver(ABC):
    major: int
    list_command: str  # the Borg subcommand `list_archives` has the server run
    # Whether a check that failed sends a notification.
    notifies_of_failed_checks: bool
    # Whether a prune or delete records on the backup jobs that their archive
    # is gone. Borg 2 archives of one series share a name, so none is marked.
    marks_backups_of_removed_archives: bool
    # The field of an archive in the prune preview that holds its `ref`.
    preview_ref: str

    def __init__(self, api: Api):
        self.api = api

    @property
    def name(self) -> str:
        return f"borg{self.major}"

    @abstractmethod
    def unavailable_reason(self) -> Optional[str]:
        """None if this server runs the major, else why not."""

    @abstractmethod
    def create_repository(
        self,
        name: str,
        path: Path,
        sources: list[Path],
        encrypted: bool = False,
        connection_id: Optional[int] = None,
    ) -> Repo:
        """A local repository at `path`, or with `connection_id` one at that
        path on the SSH connection's host. `encrypted`: with a repokey
        encryption and a passphrase, instead of the major's default (Borg 1:
        none; Borg 2: authenticated)."""

    @abstractmethod
    def start_backup(self, repo: Repo) -> int: ...

    @abstractmethod
    def start_check(self, repo: Repo) -> int: ...

    @abstractmethod
    def start_compact(self, repo: Repo) -> int: ...

    @abstractmethod
    def start_prune(self, repo: Repo) -> int:
        """Keep one archive per day: of archives made today, the newest."""

    @abstractmethod
    def start_delete(self, repo: Repo, archive: Archive) -> int: ...

    @abstractmethod
    def restore_selector(self, archive: Archive) -> str:
        """How a restore names `archive`."""

    @abstractmethod
    def mount_fields(self, archive: Archive) -> dict:
        """The fields of a mount request that name `archive`."""

    @abstractmethod
    def mounted_at(self, archive: Archive, whole_repository: bool) -> str:
        """Where below the mount point the files of `archive` are, in a mount
        of that archive or of a repository with more archives."""

    def start_restore(
        self, repo: Repo, archive: Archive, destination: Path, paths: Sequence[str] = ()
    ) -> int:
        """Restore `paths` of `archive` (all of it if none) into `destination`,
        each under its full path in the archive. One route for both majors."""
        return self.api.post(
            "/api/restore/start",
            {
                "repository": repo.path,
                "repository_id": repo.id,
                "archive": self.restore_selector(archive),
                "paths": list(paths),
                "destination": str(destination),
            },
        )["job_id"]

    def start_restore_check(
        self, repo: Repo, paths: Sequence[str] = (), full_archive: bool = False
    ) -> int:
        """Check that the newest archive can be restored: all of it, `paths`
        of it, or with neither the canary files. One route for both majors."""
        return self.api.post(
            f"/api/repositories/{repo.id}/restore-check",
            {"paths": list(paths), "full_archive": full_archive},
        )["job_id"]

    @abstractmethod
    def list_archives(self, repo: Repo) -> list[Archive]: ...

    @abstractmethod
    def lock_holders(self, repo: Repo) -> list[int]:
        """PIDs of the processes the repository's lock entries name."""

    def finish(self) -> None:
        """Called after each test; a driver with requests in flight waits."""


class Borg1Driver(BorgDriver):
    major = 1
    list_command = "list"
    notifies_of_failed_checks = True
    marks_backups_of_removed_archives = True
    preview_ref = "name"

    def unavailable_reason(self) -> Optional[str]:
        if not self.api.capabilities()["borg_version"]:
            return "the server finds no borg binary"
        return None

    PASSPHRASE = "borg1-test-passphrase"

    def create_repository(
        self, name, path, sources, encrypted=False, connection_id=None
    ) -> Repo:
        encryption = {"encryption": "none"}
        if encrypted:
            encryption = {"encryption": "repokey", "passphrase": self.PASSPHRASE}
        body = {
            "name": name,
            "path": str(path),
            **encryption,
            "compression": "lz4",
            "repository_type": "local",
            "source_directories": [str(s) for s in sources],
            "exclude_patterns": [],
        }
        if connection_id is not None:
            body.update(repository_type="ssh", connection_id=connection_id)
        created = self.api.post("/api/repositories/", body, expected=(200, 201))
        repository = created["repository"]
        return Repo(id=repository["id"], path=repository["path"], local_path=str(path))

    def start_backup(self, repo) -> int:
        return self.api.post("/api/backup/start", {"repository": repo.path})["job_id"]

    def start_check(self, repo) -> int:
        return self.api.post(f"/api/repositories/{repo.id}/check", {"max_duration": 0})[
            "job_id"
        ]

    def start_compact(self, repo) -> int:
        return self.api.post(f"/api/repositories/{repo.id}/compact")["job_id"]

    def start_prune(self, repo) -> int:
        return self.api.post(f"/api/repositories/{repo.id}/prune", KEEP_ONE)["job_id"]

    def start_delete(self, repo, archive) -> int:
        return self.api.call(
            "DELETE",
            f"/api/archives/{archive.ref}",
            params={"repository": repo.path},
        ).json()["job_id"]

    def restore_selector(self, archive) -> str:
        return archive.name

    def mount_fields(self, archive) -> dict:
        return {"archive_name": archive.name}

    def mounted_at(self, archive, whole_repository) -> str:
        return archive.name if whole_repository else ""

    def list_archives(self, repo) -> list[Archive]:
        body = self.api.get(f"/api/repositories/{repo.id}/archives/live")
        return [Archive(a["name"], a["name"]) for a in body["archives"]]

    def lock_holders(self, repo) -> list[int]:
        # lock.roster: {"exclusive": [[host, pid, thread]], "shared": [...]}
        try:
            roster = json.loads((Path(repo.local_path) / "lock.roster").read_text())
        except (FileNotFoundError, ValueError):
            return []
        return sorted(entry[1] for entries in roster.values() for entry in entries)


class Borg2Driver(BorgDriver):
    major = 2
    list_command = "repo-list"
    notifies_of_failed_checks = False
    marks_backups_of_removed_archives = False
    preview_ref = "borg_id"
    PASSPHRASE = "borg2-test-passphrase"
    NO_LICENCE = (
        "Borg 2 is a Pro feature and this server has no plan with it: "
        "set BORG_UI_E2E_INSTANCE_ID and BORG_UI_E2E_ENTITLEMENT"
    )

    def __init__(self, api: Api):
        super().__init__(api)
        self._backups: list[dict] = []

    def unavailable_reason(self) -> Optional[str]:
        capabilities = self.api.capabilities()
        if not capabilities["borg2_version"]:
            return "the server finds no borg2 binary"
        if not capabilities["borg_v2"]:
            return self.NO_LICENCE
        return None

    def create_repository(
        self, name, path, sources, encrypted=False, connection_id=None
    ) -> Repo:
        body = {
            "name": name,
            "path": str(path),
            "borg_version": 2,
            "encryption": "repokey-aes-ocb" if encrypted else "authenticated",
            "passphrase": self.PASSPHRASE,
            "compression": "lz4",
            "source_directories": [str(s) for s in sources],
            "exclude_patterns": [],
        }
        if connection_id is not None:
            # The remote host has both majors; `borg` there is Borg 1.
            body.update(connection_id=connection_id, remote_path="borg2")
        created = self.api.post("/api/v2/repositories/", body, expected=(200, 201))
        return Repo(id=created["id"], path=created["path"], local_path=str(path))

    def start_backup(self, repo) -> int:
        """`POST /api/v2/backup/run` answers only once the backup has ended,
        so it runs on a thread, and the job is found in the backup list."""
        known = {job["id"] for job in self._backup_jobs(repo)}
        answer: list[requests.Response | Exception] = []

        def run() -> None:
            # A backup that ends other than completed answers 500: the job's
            # own status is the result, so the answer is only kept. A request
            # that broke off is kept too, for finish() to report.
            try:
                answer.append(
                    self.api.call(
                        "POST",
                        "/api/v2/backup/run",
                        json={"repository_id": repo.id},
                        expected=range(200, 600),
                        timeout=600,
                    )
                )
            except Exception as error:
                answer.append(error)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        backup = {"thread": thread, "answer": answer, "job_id": None}
        self._backups.append(backup)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            # Read before the job list: an answer that was there by then and
            # still no job means the route refused.
            answered = bool(answer)
            new = [j["id"] for j in self._backup_jobs(repo) if j["id"] not in known]
            if new:
                backup["job_id"] = max(new)
                return backup["job_id"]
            if answered:
                # Refused before a job existed, e.g. 409 while the repository
                # is busy: the caller sees it as from any other start route.
                refused = answer[0]
                if isinstance(refused, Exception):
                    raise refused
                raise ApiError(
                    f"POST /api/v2/backup/run answered {refused.status_code} "
                    f"without a job: {refused.text}",
                    refused.status_code,
                )
            time.sleep(0.1)
        raise AssertionError("POST /api/v2/backup/run started no job within 30 s")

    def _backup_jobs(self, repo) -> list[dict]:
        return [
            job for job in self.api.backup_jobs() if job.get("repository") == repo.path
        ]

    def start_check(self, repo) -> int:
        return self.api.post("/api/v2/backup/check", {"repository_id": repo.id})[
            "job_id"
        ]

    def start_compact(self, repo) -> int:
        return self.api.post("/api/v2/backup/compact", {"repository_id": repo.id})[
            "job_id"
        ]

    def start_prune(self, repo) -> int:
        return self.api.post(
            "/api/v2/backup/prune", {"repository_id": repo.id, **KEEP_ONE}
        )["job_id"]

    def start_delete(self, repo, archive) -> int:
        return self.api.call(
            "DELETE",
            f"/api/v2/archives/{archive.ref}",
            params={"repository": str(repo.id)},
        ).json()["job_id"]

    def restore_selector(self, archive) -> str:
        return f"aid:{archive.ref}"

    def mount_fields(self, archive) -> dict:
        return {"archive_name": archive.name, "archive_id": archive.ref}

    def mounted_at(self, archive, whole_repository) -> str:
        # Archives of one series share the name: Borg adds the id's start.
        return f"{archive.name}-{archive.ref[:8]}" if whole_repository else archive.name

    def list_archives(self, repo) -> list[Archive]:
        body = self.api.get(f"/api/v2/repositories/{repo.id}/archives/live")
        return [Archive(a["name"], a["id"]) for a in body["archives"]]

    def lock_holders(self, repo) -> list[int]:
        # locks/<id>: a sealed header, then {"exclusive": …, "processid": pid, …}
        holders = []
        for entry in (Path(repo.local_path) / "locks").glob("*"):
            record = self._lock_record(entry)
            if record is None and entry.exists():
                # Borg writes a lock to a temporary file beside it and renames
                # it: an entry caught half-written is read once more.
                time.sleep(0.2)
                record = self._lock_record(entry)
                assert record is not None or not entry.exists(), (
                    f"lock entry {entry.name} holds no readable record"
                )
            if record is not None:
                holders.append(record["processid"])
        return sorted(holders)

    @staticmethod
    def _lock_record(entry: Path) -> dict | None:
        """The record of one lock entry; None if it is gone or has none."""
        try:
            raw = entry.read_bytes()
        except OSError:
            return None  # released since the directory was listed
        # The header is binary and may hold a "{" itself: the record is the
        # first tail that parses.
        start = raw.find(b"{")
        while start != -1:
            try:
                record = json.loads(raw[start:])
            except ValueError:
                record = None
            if isinstance(record, dict) and "processid" in record:
                return record
            start = raw.find(b"{", start + 1)
        return None

    def finish(self) -> None:
        backups, self._backups = self._backups, []
        for backup in backups:
            backup["thread"].join(timeout=120)
        # The route answers when its job ends, whichever way.
        assert not any(backup["thread"].is_alive() for backup in backups), (
            "POST /api/v2/backup/run did not answer within 120 s of its case"
        )
        for backup in backups:
            answered = backup["answer"][0]
            assert not isinstance(answered, Exception), (
                f"POST /api/v2/backup/run broke off: {answered!r}"
            )
            if backup["job_id"] is None:
                continue
            # 500 is the route's answer to a backup that ended any other way,
            # so only a completed one says what the answer has to be.
            status = self.api.operation(backup["job_id"])["status"]
            if status in ("completed", "completed_with_warnings"):
                code = answered.status_code
                assert code == 200, f"backup {status}, but its request got {code}"


DRIVERS = {1: Borg1Driver, 2: Borg2Driver}
