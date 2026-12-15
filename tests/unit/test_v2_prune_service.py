from datetime import datetime
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.orm import sessionmaker

from app.core.borg2 import borg2
from app.database.models import Repository
from app.services.v2.prune_service import PruneV2Service
from app.services.operations.job_facade import resolve_maintenance_job
from tests.utils.operations import seed_job_operation


@pytest.mark.unit
@pytest.mark.asyncio
async def test_execute_prune_marks_job_complete_and_updates_repo(db_engine):
    testing_session_local = sessionmaker(bind=db_engine)
    session = testing_session_local()
    repo = Repository(
        name="V2 Repo",
        path="/tmp/v2-repo",
        encryption="repokey-aes-ocb",
        repository_type="local",
        borg_version=2,
    )
    session.add(repo)
    session.commit()
    session.refresh(repo)

    job = seed_job_operation(
        session,
        "prune",
        repository_id=repo.id,
        repository_path=repo.path,
        status="pending",
    )
    session.commit()
    session.refresh(job)
    repo_id = repo.id
    job_id = job.id
    session.close()

    service = PruneV2Service()

    class FakeProcess:
        def __init__(self, returncode, stdout=b"", stderr=b""):
            self.returncode = returncode
            self.pid = 123
            self._stdout = stdout
            self._stderr = stderr

        async def communicate(self):
            return self._stdout, self._stderr

    with (
        patch("app.services.v2.prune_service.SessionLocal", testing_session_local),
        patch("app.services.v2.prune_service._get_borg2_binary", return_value="borg2"),
        patch(
            "app.services.v2.prune_service.build_repository_borg_env",
            return_value=({}, None),
        ),
        patch(
            "app.services.v2.prune_service.asyncio.create_subprocess_exec",
            new=AsyncMock(return_value=FakeProcess(0, stdout=b"pruned")),
        ) as create_subprocess,
    ):
        await service.execute_prune(
            job_id, repo_id, 0, 7, 4, 6, 0, 1, dry_run=False, match_archives="id:nas"
        )

    # a plan-scoped prune (issue #1549) reaches Borg as -a
    create_subprocess.assert_awaited_once()
    cmd = list(create_subprocess.await_args.args)
    assert cmd[cmd.index("-a") + 1] == "id:nas"

    verification = testing_session_local()
    refreshed_job = resolve_maintenance_job(verification, job_id, "prune")

    assert refreshed_job.status == "completed"
    assert refreshed_job.completed_at is not None
    assert refreshed_job.has_logs is True
    verification.close()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_execute_prune_marks_job_failed_on_borg_error(db_engine):
    testing_session_local = sessionmaker(bind=db_engine)
    session = testing_session_local()
    repo = Repository(
        name="V2 Repo",
        path="/tmp/v2-repo",
        encryption="repokey-aes-ocb",
        repository_type="local",
        borg_version=2,
    )
    session.add(repo)
    session.commit()
    session.refresh(repo)

    job = seed_job_operation(
        session,
        "prune",
        repository_id=repo.id,
        repository_path=repo.path,
        status="pending",
    )
    session.commit()
    session.refresh(job)
    repo_id = repo.id
    job_id = job.id
    session.close()

    service = PruneV2Service()

    class FakeProcess:
        def __init__(self, returncode, stdout=b"", stderr=b""):
            self.returncode = returncode
            self.pid = 123
            self._stdout = stdout
            self._stderr = stderr

        async def communicate(self):
            return self._stdout, self._stderr

    with (
        patch("app.services.v2.prune_service.SessionLocal", testing_session_local),
        patch("app.services.v2.prune_service._get_borg2_binary", return_value="borg2"),
        patch(
            "app.services.v2.prune_service.build_repository_borg_env",
            return_value=({}, None),
        ),
        patch(
            "app.services.v2.prune_service.asyncio.create_subprocess_exec",
            new=AsyncMock(return_value=FakeProcess(2, stderr=b"boom")),
        ),
    ):
        await service.execute_prune(job_id, repo_id, 0, 7, 4, 6, 0, 1, dry_run=True)

    verification = testing_session_local()
    refreshed_job = resolve_maintenance_job(verification, job_id, "prune")

    assert refreshed_job.status == "failed"
    assert refreshed_job.error_message == "boom"
    assert isinstance(refreshed_job.completed_at, datetime)
    verification.close()


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("returncode", [1, 107])
async def test_execute_prune_records_warning_exit_as_completed_with_warnings(
    db_engine, returncode
):
    # Borg's warning exit codes (legacy 1, modern 100-127) mean the prune ran
    # to completion, as for the Borg 1 prune and the other Borg 2 services.
    testing_session_local = sessionmaker(bind=db_engine)
    session = testing_session_local()
    repo = Repository(
        name="V2 Repo",
        path="/tmp/v2-repo",
        encryption="repokey-aes-ocb",
        repository_type="local",
        borg_version=2,
    )
    session.add(repo)
    session.commit()
    session.refresh(repo)

    job = seed_job_operation(
        session,
        "prune",
        repository_id=repo.id,
        repository_path=repo.path,
        status="pending",
    )
    session.commit()
    session.refresh(job)
    repo_id = repo.id
    job_id = job.id
    session.close()

    service = PruneV2Service()

    class FakeProcess:
        def __init__(self, returncode, stdout=b"", stderr=b""):
            self.returncode = returncode
            self.pid = 123
            self._stdout = stdout
            self._stderr = stderr

        async def communicate(self):
            return self._stdout, self._stderr

    with (
        patch("app.services.v2.prune_service.SessionLocal", testing_session_local),
        patch("app.services.v2.prune_service._get_borg2_binary", return_value="borg2"),
        patch(
            "app.services.v2.prune_service.build_repository_borg_env",
            return_value=({}, None),
        ),
        patch(
            "app.services.v2.prune_service.asyncio.create_subprocess_exec",
            new=AsyncMock(return_value=FakeProcess(returncode, stderr=b"some warning")),
        ),
    ):
        await service.execute_prune(job_id, repo_id, 0, 7, 4, 6, 0, 1, dry_run=False)

    verification = testing_session_local()
    refreshed_job = resolve_maintenance_job(verification, job_id, "prune")

    expected_message = f"Prune completed with warnings (exit code {returncode})"
    assert refreshed_job.status == "completed_with_warnings"
    assert refreshed_job.progress == 100
    assert refreshed_job.progress_message == expected_message
    assert refreshed_job.error_message == expected_message
    assert isinstance(refreshed_job.completed_at, datetime)
    assert refreshed_job.has_logs is True
    verification.close()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_borg2_prune_command_omits_stats_flag():
    with patch(
        "app.core.borg2.borg2._run",
        new=AsyncMock(return_value={"success": True, "stdout": "", "stderr": ""}),
    ) as mock_run:
        await borg2.prune_archives(
            repository="/tmp/v2-repo",
            keep_daily=7,
            keep_weekly=4,
            keep_monthly=6,
            keep_yearly=1,
            dry_run=False,
        )

    cmd = mock_run.await_args.args[0]
    assert cmd[:3] == [borg2.borg_cmd, "-r", "/tmp/v2-repo"]
    assert "prune" in cmd
    assert "--stats" not in cmd
    assert "--list" in cmd


@pytest.mark.unit
@pytest.mark.asyncio
async def test_borg2_prune_command_sends_keep_within_as_keep():
    """Borg 2 has no --keep-within; --keep takes the same interval. The
    field is still called keep_within everywhere above the command builder."""
    with patch(
        "app.core.borg2.borg2._run",
        new=AsyncMock(return_value={"success": True, "stdout": "", "stderr": ""}),
    ) as mock_run:
        await borg2.prune_archives(
            repository="/tmp/v2-repo",
            keep_daily=7,
            keep_within="1d",
            dry_run=True,
        )

    cmd = list(mock_run.await_args.args[0])
    assert cmd[cmd.index("--keep") + 1] == "1d"
    assert not [arg for arg in cmd if str(arg).startswith("--keep-within")]
