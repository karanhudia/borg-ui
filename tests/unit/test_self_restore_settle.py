"""After a restore, the run that made the restored archive is not an
interrupted backup: the archive exists, Borg UI came back from it."""

import json
from datetime import datetime

import pytest

from app.database.models import (
    BackupPlan,
    BackupPlanRun,
    BackupPlanRunRepository,
    Operation,
    Repository,
)
from app.services import self_restore as sr

ARCHIVE = "this-machine-2026-12-02T06:37:35.750"


def _restored_state(test_db, other_repo=False):
    """What the restored database holds: the snapshot was taken mid-run."""
    repo = Repository(name="This machine (local)", path="/local/var/backups/borg-ui")
    plan = BackupPlan(
        name="This machine", system_role="this_machine", source_directories="[]"
    )
    test_db.add_all([repo, plan])
    test_db.commit()
    run = BackupPlanRun(backup_plan_id=plan.id, trigger="schedule", status="running")
    test_db.add(run)
    test_db.commit()
    rows = []
    targets = [repo]
    if other_repo:
        nas = Repository(name="NAS", path="ssh://u@nas/b")
        test_db.add(nas)
        test_db.commit()
        targets.append(nas)
    for target in targets:
        op = Operation(
            repository_id=target.id,
            kind="backup",
            category="backup",
            status="running",
            run_id="r",
            backup_plan_run_id=run.id,
            params={"archive_name": ARCHIVE},
        )
        test_db.add(op)
        test_db.commit()
        row = BackupPlanRunRepository(
            backup_plan_run_id=run.id,
            repository_id=target.id,
            backup_operation_id=op.id,
            status="running",
        )
        test_db.add(row)
        test_db.commit()
        rows.append((op, row))
    return repo, run, rows


def _report(data_dir, **extra):
    body = {
        "archive": ARCHIVE,
        "at": "2026-12-02T06:38:18+00:00",
        "repository_path": "/local/var/backups/borg-ui",
        "archive_created_at": "2026-12-02T06:37:36",
        **extra,
    }
    (data_dir / "restore-applied.json").write_text(json.dumps(body))


@pytest.mark.unit
def test_the_restored_run_is_completed(test_db, tmp_path):
    repo, run, [(op, row)] = _restored_state(test_db)
    _report(tmp_path)
    assert sr.settle_restored_run(test_db, tmp_path) == 1
    test_db.expire_all()
    assert op.status == "completed" and row.status == "completed"
    assert run.status == "completed" and run.completed_at is not None
    assert repo.last_backup == datetime(2026, 12, 2, 6, 37, 36)
    # Once only.
    assert (
        json.loads((tmp_path / "restore-applied.json").read_text())["settled"] is True
    )
    assert sr.settle_restored_run(test_db, tmp_path) == 0


@pytest.mark.unit
def test_other_repositories_of_the_run_stay_interrupted(test_db, tmp_path):
    """Only the copy Borg UI came back from is known to be complete."""
    repo, run, [(op, row), (nas_op, nas_row)] = _restored_state(
        test_db, other_repo=True
    )
    _report(tmp_path)
    assert sr.settle_restored_run(test_db, tmp_path) == 1
    test_db.expire_all()
    assert op.status == "completed"
    assert nas_op.status == "running" and nas_row.status == "running"
    # The run is left for the normal recovery to finish (partial).
    assert run.status == "running"


@pytest.mark.unit
def test_nothing_to_settle_without_a_restore(test_db, tmp_path):
    _restored_state(test_db)
    assert sr.settle_restored_run(test_db, tmp_path) == 0
    _report(tmp_path, archive="another-archive")
    assert sr.settle_restored_run(test_db, tmp_path) == 0


@pytest.mark.unit
def test_startup_settles_before_failing_interrupted_work(monkeypatch):
    import app.main as main

    order = []
    monkeypatch.setattr(
        sr, "settle_restored_run_at_startup", lambda: order.append("settle")
    )
    import app.utils.process_utils as pu

    def cleanup(*a, **k):
        order.append("cleanup")
        return []

    monkeypatch.setattr(pu, "cleanup_orphaned_jobs", cleanup)
    main._recover_interrupted_work()
    assert order[:2] == ["settle", "cleanup"]


@pytest.mark.unit
def test_an_equivalent_local_path_still_matches(test_db, tmp_path):
    repo, run, [(op, row)] = _restored_state(test_db)
    _report(tmp_path, repository_path="/local/var/./backups/borg-ui/")
    assert sr.settle_restored_run(test_db, tmp_path) == 1
