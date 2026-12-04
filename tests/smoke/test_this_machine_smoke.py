#!/usr/bin/env python3
"""Black-box smoke coverage for This machine: protect, self-backup, recovery
kit and restore inspection, against a running Borg UI.

The restore itself restarts Borg UI (it exits so Docker or systemd starts it
again with the restored state), which this harness cannot bring back, so the
run stops at the last step before staging. docs/engineering/handoffs covers
the full restore by hand.
"""

from __future__ import annotations

import argparse
import base64
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests.smoke.live_helpers import SmokeClient, SmokeFailure

WRONG_CODE = "AAAA-AAAA-AAAA-AAAA-AAAA-AAAA"


def _expect(condition: bool, message: str) -> None:
    if not condition:
        raise SmokeFailure(message)


def _error_key(response) -> str:
    try:
        return response.json()["detail"]["key"]
    except (ValueError, KeyError, TypeError):
        return ""


def _wait_for_snapshot(client: SmokeClient, timeout: float = 240) -> dict:
    deadline = time.time() + timeout
    status: dict = {}
    while time.time() < deadline:
        status = client.request_ok("GET", "/api/this-machine").json()
        if status["state"] != "running" and status["last_snapshot_at"]:
            return status
        time.sleep(1)
    raise SmokeFailure(f"This machine snapshot did not finish: {status}")


def _narrow_sources(client: SmokeClient, plan_id: int) -> None:
    """Back up only the host's etc folder. Where Borg UI runs natively (CI)
    the host is the whole runner, which takes far longer than a smoke can
    wait; the self-backup the restore needs is added at run time anyway.
    Without a host (Docker with no host mount) the plan already backs up
    only Borg UI's own self-backup folder, so it is left as it is."""
    plan = client.request_ok("GET", f"/api/backup-plans/{plan_id}").json()
    etc = [path for path in plan["source_directories"] if path.endswith("/etc")]
    if not etc:
        return
    # The host root's etc is the shortest one (not <host>/usr/local/etc).
    sources = [min(etc, key=len)]
    plan["source_directories"] = sources
    plan["source_locations"] = [{"source_type": "local", "paths": sources}]
    client.request_ok("PUT", f"/api/backup-plans/{plan_id}", json=plan)


def main() -> int:
    parser = argparse.ArgumentParser(description="Run This machine smoke test")
    parser.add_argument("--url", default="http://localhost:8082")
    args = parser.parse_args()

    client = SmokeClient(args.url)
    plan_id = repository_id = None
    try:
        client.authenticate()

        if client.request_ok("GET", "/api/this-machine").json()["configured"]:
            # Setup would hand back the existing plan and repository, and the
            # clean-up below would delete them. Leave a real setup alone.
            client.log("This machine is already set up here; skipping")
            return 0

        estimate = client.request_ok("GET", "/api/this-machine/estimate").json()
        _expect("bytes" in estimate, f"estimate has no size: {estimate}")

        setup = client.request_ok(
            "POST", "/api/this-machine/setup", expected=(200, 201)
        ).json()
        # Clean up only what this call made: a plan or repository that was
        # already there (a partial setup, or another client racing the check
        # above) belongs to someone else.
        if setup["created_plan"]:
            plan_id = setup["plan_id"]
        if setup["created_repository"]:
            repository_id = setup["repository_id"]
        if plan_id is None or repository_id is None:
            client.log("This machine was partly set up already; skipping")
            return 0
        again = client.request_ok(
            "POST", "/api/this-machine/setup", expected=(200, 201)
        ).json()
        _expect(
            (again["plan_id"], again["repository_id"]) == (plan_id, repository_id)
            and not (again["created_plan"] or again["created_repository"]),
            f"setup is not idempotent: {setup} then {again}",
        )
        client.log(f"This machine set up (plan {plan_id}, repository {repository_id})")

        _narrow_sources(client, plan_id)

        client.request_ok(
            "POST", f"/api/backup-plans/{plan_id}/run", expected=(200, 201, 202)
        )
        status = _wait_for_snapshot(client)
        # Without the read-all capability (no cap_add) the card warns by
        # design; the snapshot itself must still have succeeded.
        _expect(
            status["state"] == "protected"
            or (status["state"] == "warning" and not status["read_all_access"]),
            f"not protected after a run: {status}",
        )
        _expect(
            status["self_backup_included_last_run"],
            f"Borg UI's settings missing from the snapshot: {status}",
        )
        client.log(f"Snapshot taken at {status['last_snapshot_at']}")

        kit = client.request_ok("POST", "/api/this-machine/recovery-kit").json()
        _expect(
            kit["filename"].startswith("borg-ui-recovery-kit-")
            and kit["filename"].endswith(".borgkit"),
            f"unexpected kit filename: {kit['filename']}",
        )
        client.request_ok(
            "POST",
            "/api/this-machine/recovery-kit/saved",
            json={"fingerprint": kit["fingerprint"]},
        )
        kit_bytes = base64.b64decode(kit["kit_b64"])
        client.log("Recovery kit downloaded and recorded")

        def inspect(**form):
            files = {"kit": ("kit.borgkit", kit_bytes)} if "code" in form else None
            return client.request(
                "POST", "/api/this-machine/restore/inspect", data=form, files=files
            )

        wrong = inspect(code=WRONG_CODE)
        _expect(
            wrong.status_code == 400
            and _error_key(wrong) == "backend.errors.thisMachine.kitCodeMismatch",
            f"wrong code not refused as a mismatch: {wrong.status_code} {wrong.text}",
        )

        for label, form in (
            ("kit", {"code": kit["code"]}),
            ("this machine", {"this_machine": "true"}),
        ):
            response = inspect(**form)
            _expect(
                response.status_code == 200,
                f"inspect ({label}) failed: {response.status_code} {response.text}",
            )
            archives = response.json()
            _expect(archives, f"inspect ({label}) found no snapshot")
            newest = archives[0]
            _expect(newest["compatible"], f"newest snapshot not restorable: {newest}")
            _expect(
                newest["manifest"].get("borg_ui_self_backup") == 1,
                f"snapshot lacks the restore marker: {newest}",
            )
            client.log(f"Inspect via {label}: {len(archives)} snapshot(s)")

        # A stale list is refused before anything is staged or restarted.
        stale = client.request(
            "POST",
            "/api/this-machine/restore",
            data={
                "this_machine": "true",
                "archive": newest["archive"],
                "repository_index": "0",
                "repository_path": "/not/the/listed/repository",
            },
        )
        _expect(
            stale.status_code == 409
            and _error_key(stale) == "backend.errors.thisMachine.restoreSourceChanged",
            f"stale restore not refused: {stale.status_code} {stale.text}",
        )

        client.log("This machine smoke passed")
        return 0
    finally:
        # Only what this run's setup call created; the system plan and
        # repository need the confirmation. Both
        # are tried, and a failed delete fails the run.
        failures = []
        if plan_id is not None:
            response = client.request(
                "DELETE", f"/api/backup-plans/{plan_id}?confirm_system=true"
            )
            if response.status_code not in (200, 204):
                failures.append(f"plan: {response.status_code} {response.text}")
        if repository_id is not None:
            # With its files: a repository left on disk makes the next
            # setup on this server find one it cannot open.
            body = client.request("GET", f"/api/repositories/{repository_id}").json()
            name = (body.get("repository") or body).get("name", "")
            response = client.request(
                "POST",
                f"/api/repositories/{repository_id}/permanent-delete?confirm_system=true",
                json={"confirmation_phrase": name, "understood": True},
            )
            if response.status_code not in (200, 202, 204):
                failures.append(f"repository: {response.status_code} {response.text}")
        client.cleanup()
        if failures:
            raise SmokeFailure(f"This machine clean-up failed: {failures}")


if __name__ == "__main__":
    raise SystemExit(main())
