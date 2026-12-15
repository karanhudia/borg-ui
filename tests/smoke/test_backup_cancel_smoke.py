#!/usr/bin/env python3
"""Black-box smoke coverage for manual backup cancellation."""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests.smoke.live_helpers import SmokeClient, SmokeFailure


def main() -> int:
    parser = argparse.ArgumentParser(description="Run backup cancel smoke test")
    parser.add_argument("--url", default="http://localhost:8082")
    args = parser.parse_args()

    client = SmokeClient(args.url)
    try:
        client.authenticate()

        source_root = client.prepare_source_tree(
            "cancel-source",
            {"notes/readme.txt": "cancel smoke\n"},
        )
        client.write_incompressible_file(source_root / "large.bin", size_mb=96)

        repo_id, repo_path = client.create_repository(
            name="Cancel Smoke Repo",
            repo_path=client.temp_dir / "cancel-repo",
            source_dirs=[source_root],
        )

        job_id = client.start_backup(repo_path)
        client.wait_for_running("/api/backup/status", job_id, timeout=45)

        cancel_response = client.request_ok("POST", f"/api/backup/cancel/{job_id}")
        payload = cancel_response.json()
        if "cancel" not in str(payload).lower():
            raise SmokeFailure(f"Unexpected cancel response: {payload}")

        # A Borg that finished before the cancel reached it, with or without
        # a warning, keeps its archive, and the job says so (#1727).
        finished = {"completed", "completed_with_warnings"}
        client.wait_for_job(
            "/api/backup/status",
            job_id,
            expected={"cancelled"} | finished,
            timeout=60,
        )
        # The route's "cancelled" is provisional: the backup service still
        # writes Borg's verdict once Borg exits, so poll until the status
        # and the archives agree on three polls in a row. ponytail: no API
        # says when a server backup has settled, so a stable window stands in.
        deadline = time.time() + 30
        stable = 0
        while True:
            status = client.request_ok("GET", f"/api/backup/status/{job_id}").json()[
                "status"
            ]
            archives = client.list_archives(repo_path)
            if (status == "cancelled" and not archives) or (
                status in finished and len(archives) == 1
            ):
                stable += 1
                if stable == 3:
                    break
            else:
                stable = 0
            if time.time() > deadline:
                raise SmokeFailure(
                    f"Cancelled backup ended {status} with archives {archives}"
                )
            time.sleep(1)

        running_jobs = client.request_ok(
            "GET", f"/api/repositories/{repo_id}/running-jobs"
        ).json()
        if running_jobs.get("has_running_jobs"):
            raise SmokeFailure(
                f"Repository should not report running jobs after cancel: {running_jobs}"
            )

        client.log("Backup cancel smoke passed")
        return 0
    finally:
        client.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
