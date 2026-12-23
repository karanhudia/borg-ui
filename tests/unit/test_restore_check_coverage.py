from datetime import datetime, timedelta, timezone

import pytest

from app.database.models import Repository, SystemSettings, UserRepositoryPermission
from app.services.restore_check_coverage import restore_check_coverage
from tests.utils.operations import seed_job_operation

NOW = datetime(2026, 5, 20, 8, 30, tzinfo=timezone.utc)
NAIVE_NOW = NOW.replace(tzinfo=None)


def _check(db, path, status, completed_at):
    seed_job_operation(
        db,
        "restore_check",
        repository=path,
        status=status,
        started_at=completed_at - timedelta(minutes=5),
        completed_at=completed_at,
    )


def _repo(name, **columns):
    return Repository(name=name, path=f"/repos/{name}", encryption="none", **columns)


def _rows(db):
    repos = db.query(Repository).order_by(Repository.name).all()
    return {
        r["repository_name"]: r
        for r in restore_check_coverage(db, repos, NOW)["repositories"]
    }


@pytest.mark.unit
def test_coverage_statuses_and_counts(db_session):
    db_session.add_all(
        [
            _repo(
                "docs",
                last_restore_check=NAIVE_NOW - timedelta(days=1),
                restore_check_cron_expression="0 3 * * *",
                restore_check_schedule_enabled=True,
                restore_check_timezone="Europe/Berlin",
                next_scheduled_restore_check=NAIVE_NOW + timedelta(hours=18),
            ),
            # last pass long ago, history pruned
            _repo(
                "pruned",
                last_restore_check=NAIVE_NOW - timedelta(days=200),
                restore_check_cron_expression="0 3 * * 0",
                restore_check_schedule_enabled=False,
                next_scheduled_restore_check=NAIVE_NOW + timedelta(days=2),
            ),
            # passed in the window, but the newest verdict failed
            _repo("ledger", last_restore_check=NAIVE_NOW - timedelta(days=3)),
            _repo("unchecked"),
        ]
    )
    db_session.commit()
    _check(db_session, "/repos/docs", "completed", NOW - timedelta(days=1))
    _check(
        db_session, "/repos/docs", "completed_with_warnings", NOW - timedelta(days=2)
    )
    _check(db_session, "/repos/docs", "completed", NOW - timedelta(days=31))
    _check(db_session, "/repos/ledger", "completed", NOW - timedelta(days=3))
    _check(db_session, "/repos/ledger", "failed", NOW - timedelta(hours=3))
    # cancelled is no verdict: the latest verdict stays the failure
    _check(db_session, "/repos/ledger", "cancelled", NOW - timedelta(hours=1))
    db_session.commit()

    rows = _rows(db_session)

    docs = rows["docs"]
    assert docs["status"] == "verified"
    assert docs["passed_30d"] == 2 and docs["failed_30d"] == 0
    assert docs["schedule"] == {
        "cron_expression": "0 3 * * *",
        "timezone": "Europe/Berlin",
        "enabled": True,
        "mode": "canary",
    }
    assert docs["next_run"] == "2026-05-21T02:30:00+00:00"
    assert docs["last_verdict"]["status"] == "completed"
    assert docs["last_verdict"]["completed_at"] == "2026-05-19T08:30:00+00:00"

    pruned = rows["pruned"]
    assert pruned["status"] == "stale"
    assert pruned["last_verdict"] is None
    assert pruned["schedule"]["enabled"] is False
    assert pruned["next_run"] is None  # paused schedules do not run

    ledger = rows["ledger"]
    assert ledger["status"] == "failing"
    assert ledger["passed_30d"] == 1 and ledger["failed_30d"] == 1
    assert ledger["last_verdict"]["status"] == "failed"
    assert ledger["schedule"] is None

    assert rows["unchecked"]["status"] == "never_verified"
    assert rows["unchecked"]["last_passed_at"] is None


@pytest.mark.unit
def test_coverage_summary_and_retention_note(db_session):
    db_session.add_all(
        [
            SystemSettings(cleanup_retention_days=7),
            _repo("a", last_restore_check=NAIVE_NOW - timedelta(days=1)),
            _repo("b"),
        ]
    )
    db_session.commit()

    result = restore_check_coverage(db_session, db_session.query(Repository).all(), NOW)

    assert result["window_days"] == 30
    assert result["window_start"] == "2026-04-20T08:30:00+00:00"
    assert result["retention_days"] == 7
    assert result["retention_shorter_than_window"] is True
    assert result["summary"] == {
        "total": 2,
        "verified": 1,
        "failing": 0,
        "stale": 0,
        "never_verified": 1,
    }


@pytest.mark.unit
def test_coverage_endpoint_is_scoped_to_viewable_repositories(
    test_client, test_db, test_user, auth_headers, admin_headers
):
    mine = _repo("mine")
    other = _repo("other")
    test_db.add_all([mine, other])
    test_db.commit()

    url = "/api/repositories/restore-check-coverage"
    # a user with no grant sees nothing
    body = test_client.get(url, headers=auth_headers).json()
    assert body["repositories"] == []

    test_db.add(
        UserRepositoryPermission(
            user_id=test_user.id, repository_id=mine.id, role="viewer"
        )
    )
    test_db.commit()
    names = [
        r["repository_name"]
        for r in test_client.get(url, headers=auth_headers).json()["repositories"]
    ]
    assert names == ["mine"]

    names = [
        r["repository_name"]
        for r in test_client.get(url, headers=admin_headers).json()["repositories"]
    ]
    assert sorted(names) == ["mine", "other"]


@pytest.mark.unit
def test_coverage_endpoint_requires_auth(test_client):
    assert (
        test_client.get("/api/repositories/restore-check-coverage").status_code == 401
    )


@pytest.mark.unit
def test_coverage_takes_a_pass_newer_than_the_loaded_repository(db_session):
    # the repository was loaded before the check finished and updated it
    db_session.add(_repo("docs"))
    db_session.commit()
    _check(db_session, "/repos/docs", "completed", NOW - timedelta(hours=1))
    db_session.commit()

    row = _rows(db_session)["docs"]

    assert row["status"] == "verified"
    assert row["last_passed_at"] == "2026-05-20T07:30:00+00:00"


@pytest.mark.unit
def test_coverage_takes_a_newer_pass_behind_a_newest_failure(db_session):
    # pass then failure, both after the repository was loaded
    db_session.add(_repo("docs"))
    db_session.commit()
    _check(db_session, "/repos/docs", "completed", NOW - timedelta(hours=2))
    _check(db_session, "/repos/docs", "failed", NOW - timedelta(hours=1))
    db_session.commit()

    row = _rows(db_session)["docs"]

    assert row["status"] == "failing"
    assert row["last_passed_at"] == "2026-05-20T06:30:00+00:00"


@pytest.mark.unit
def test_coverage_newer_durable_pass_beats_an_older_failure(db_session):
    # the pass's operation was deleted; last_restore_check still has it
    db_session.add(_repo("docs", last_restore_check=NAIVE_NOW - timedelta(hours=1)))
    db_session.commit()
    _check(db_session, "/repos/docs", "failed", NOW - timedelta(days=2))
    db_session.commit()

    assert _rows(db_session)["docs"]["status"] == "verified"


@pytest.mark.unit
def test_last_pass_includes_a_passing_verdict_missed_by_the_pass_query():
    from types import SimpleNamespace

    from app.services.restore_check_coverage import _last_pass

    # the pass finished after the pass query ran, before the verdict query
    verdict = SimpleNamespace(status="completed", completed_at=NAIVE_NOW)
    repo = SimpleNamespace(last_restore_check=None)

    assert _last_pass(repo, None, verdict) == NAIVE_NOW
    assert (
        _last_pass(repo, None, SimpleNamespace(status="failed", completed_at=NAIVE_NOW))
        is None
    )


@pytest.mark.unit
def test_coverage_counts_stop_at_the_report_time(db_session):
    db_session.add(_repo("docs"))
    db_session.commit()
    _check(db_session, "/repos/docs", "completed", NOW - timedelta(hours=1))
    # stamped by an agent whose clock runs ahead
    _check(db_session, "/repos/docs", "completed", NOW + timedelta(minutes=5))
    db_session.commit()

    assert _rows(db_session)["docs"]["passed_30d"] == 1


CSV_URL = "/api/settings/backup-reports/restore-checks.csv"


def _set_plan(db, plan):
    from app.database.models import LicensingState

    state = db.query(LicensingState).first()
    if state is None:
        state = LicensingState(instance_id="test-instance-restore-csv")
        db.add(state)
    state.plan = plan
    state.status = "active"
    state.is_trial = False
    db.commit()


@pytest.mark.unit
def test_restore_check_csv_rows(db_session):
    import csv
    import io

    from app.services.restore_check_coverage import restore_check_coverage_csv

    db_session.add_all(
        [
            _repo(
                "docs",
                last_restore_check=NAIVE_NOW - timedelta(days=1),
                restore_check_cron_expression="0 3 * * *",
                restore_check_schedule_enabled=True,
                next_scheduled_restore_check=NAIVE_NOW + timedelta(hours=18),
            ),
            # a name a spreadsheet would run as a formula
            _repo("=HYPERLINK(1)"),
            # a carriage return must not split the record
            _repo("notes\rlog"),
            SystemSettings(cleanup_retention_days=7),
        ]
    )
    db_session.commit()
    _check(db_session, "/repos/docs", "completed", NOW - timedelta(days=1))
    db_session.commit()

    repos = db_session.query(Repository).all()
    text = restore_check_coverage_csv(db_session, repos, NOW)
    rows = list(csv.DictReader(io.StringIO(text, newline="")))

    # RFC 4180: CRLF records, a cell holding a CR quoted
    assert text.endswith("\r\n")
    assert '"notes\rlog"' in text

    assert [r["repository"] for r in rows] == ["'=HYPERLINK(1)", "docs", "notes\rlog"]
    docs = rows[1]
    assert docs["status"] == "verified"
    assert docs["schedule"] == "0 3 * * *"
    assert docs["schedule_timezone"] == "UTC"
    assert docs["schedule_enabled"] == "yes"
    assert docs["check_mode"] == "canary"
    assert docs["last_verdict"] == "completed"
    assert docs["last_verdict_at"] == "2026-05-19T08:30:00+00:00"
    assert docs["last_passed_at"] == "2026-05-19T08:30:00+00:00"
    assert docs["next_run"] == "2026-05-21T02:30:00+00:00"
    assert docs["passed_30d"] == "1" and docs["failed_30d"] == "0"
    assert docs["window_start"] == "2026-04-20T08:30:00+00:00"
    assert docs["generated_at"] == "2026-05-20T08:30:00+00:00"
    assert docs["history_retention_days"] == "7"
    assert docs["history_shorter_than_window"] == "yes"
    unscheduled = rows[0]
    assert unscheduled["status"] == "never_verified"
    assert unscheduled["schedule"] == "" and unscheduled["schedule_enabled"] == "no"


@pytest.mark.unit
def test_restore_check_csv_endpoint(test_client, test_db, admin_headers):
    _set_plan(test_db, "pro")
    test_db.add(_repo("docs"))
    test_db.commit()

    response = test_client.get(CSV_URL, headers=admin_headers)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert (
        'attachment; filename="restore-verification-'
        in response.headers["content-disposition"]
    )
    assert response.text.splitlines()[0].startswith("repository,repository_path,status")
    assert "docs,/repos/docs,never_verified" in response.text


@pytest.mark.unit
def test_restore_check_csv_requires_pro(test_client, test_db, admin_headers):
    _set_plan(test_db, "community")
    response = test_client.get(CSV_URL, headers=admin_headers)
    assert response.status_code == 403
    assert response.json()["detail"]["feature"] == "backup_reports"


@pytest.mark.unit
@pytest.mark.parametrize("headers_fixture", ["auth_headers", "operator_headers"])
def test_restore_check_csv_requires_admin(test_client, request, headers_fixture):
    response = test_client.get(
        CSV_URL, headers=request.getfixturevalue(headers_fixture)
    )
    assert response.status_code == 403
    assert response.json()["detail"] == {
        "key": "backend.errors.settings.adminAccessRequired"
    }


@pytest.mark.unit
@pytest.mark.parametrize(
    "execution_mode, params, expected",
    [
        ("agent", {"agent_id": 4, "agent_name": "laptop"}, ("agent", "laptop")),
        # an inline post-backup check recorded the mode, not the agent
        ("agent", {}, ("agent", None)),
        ("server", {}, ("host", None)),
        (None, {}, ("unknown", None)),
        # copied from the legacy tables: `server` whatever ran it
        ("server", {"legacy_id": 9}, ("unknown", None)),
        ("agent", None, ("agent", None)),
    ],
)
def test_restore_check_ran_on(execution_mode, params, expected):
    from app.services.backup_monitoring_service import restore_check_ran_on

    assert restore_check_ran_on(execution_mode, params) == expected


@pytest.mark.unit
def test_coverage_and_csv_say_where_the_last_verdict_ran(db_session):
    import csv
    import io

    from app.services.restore_check_coverage import restore_check_coverage_csv

    db_session.add_all([_repo("laptop"), _repo("nas"), _repo("old")])
    db_session.commit()
    for path, mode, params in (
        ("/repos/laptop", "agent", {"agent_id": 3, "agent_name": "=laptop-agent"}),
        ("/repos/nas", "server", {}),
        ("/repos/old", None, {}),
    ):
        seed_job_operation(
            db_session,
            "restore_check",
            repository=path,
            status="completed",
            started_at=NAIVE_NOW - timedelta(hours=2),
            completed_at=NAIVE_NOW - timedelta(hours=1),
            execution_mode=mode,
            params=params,
        )
    db_session.commit()

    rows = _rows(db_session)
    assert rows["laptop"]["last_verdict"]["ran_on"] == "agent"
    assert rows["laptop"]["last_verdict"]["agent"] == "=laptop-agent"
    assert rows["nas"]["last_verdict"]["ran_on"] == "host"
    assert rows["nas"]["last_verdict"]["agent"] is None
    assert rows["old"]["last_verdict"]["ran_on"] == "unknown"

    repos = db_session.query(Repository).all()
    text = restore_check_coverage_csv(db_session, repos, NOW)
    header = text.split("\r\n", 1)[0].split(",")
    assert header.index("ran_on") == header.index("last_verdict_at") + 1
    assert header.index("agent") == header.index("ran_on") + 1
    by_name = {
        r["repository"]: r for r in csv.DictReader(io.StringIO(text, newline=""))
    }
    # an agent name is user input: escaped like a repository name
    assert (by_name["laptop"]["ran_on"], by_name["laptop"]["agent"]) == (
        "agent",
        "'=laptop-agent",
    )
    assert (by_name["nas"]["ran_on"], by_name["nas"]["agent"]) == ("host", "")
    assert by_name["old"]["ran_on"] == "unknown"


@pytest.mark.unit
def test_restore_check_history_says_where_each_check_ran(
    test_client, test_db, admin_headers
):
    repo = _repo("laptop")
    test_db.add(repo)
    test_db.commit()
    seed_job_operation(
        test_db,
        "restore_check",
        repository_id=repo.id,
        status="completed",
        started_at=NAIVE_NOW - timedelta(hours=2),
        completed_at=NAIVE_NOW - timedelta(hours=1),
        execution_mode="agent",
        params={"agent_id": 3, "agent_name": "laptop-agent"},
    )
    test_db.commit()

    jobs = test_client.get(
        f"/api/repositories/{repo.id}/restore-check-jobs", headers=admin_headers
    ).json()["jobs"]
    assert [(j["ran_on"], j["agent"]) for j in jobs] == [("agent", "laptop-agent")]
