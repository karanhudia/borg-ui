"""Full repository tools: prune, delete archives, wipe (phase 5 plan Task 3)."""

import pytest

from tests.unit.mcp.full_helpers import changed_nothing, code_of
from tests.unit.mcp.test_tools_stubbed import Turn

REPO = {"id": 1, "name": "Photos", "path": "/data/example/photos", "borg_version": 1}
REPO_V2 = {**REPO, "borg_version": 2}

INDEX = [
    {
        "id": 11,
        "borg_id": "aa11",
        "name": "photos-2026-11-01",
        "start": "2026-11-01T10:00:00Z",
        "original_size": 1000,
    },
    {
        "id": 12,
        "borg_id": "bb22",
        "name": "photos-2026-11-02",
        "start": "2026-11-02T10:00:00Z",
        "original_size": 2000,
    },
]


def prune_answer(deleted_names):
    archives = [
        {"name": n, "verdict": "deleted", "id": n, "start": "2026-11-01T10:00:00Z"}
        for n in deleted_names
    ]
    return {
        "archives": archives,
        "deleted_count": len(archives),
        "kept_count": 5,
        "sizes_available": True,
        "freed_at_least": 4096,
    }


def prune_routes(repo, preview):
    return {
        "/api/repositories/": {"repositories": [repo]},
        f"POST /api/repositories/{repo['id']}/prune/preview": preview,
        f"POST /api/repositories/{repo['id']}/prune": {"job_id": 51},
        "POST /api/v2/backup/prune": {"job_id": 52},
        "/api/activity/recent": [],
    }


FULL_POLICY = {
    "keep_hourly": 0,
    "keep_daily": 14,
    "keep_weekly": 0,
    "keep_monthly": 0,
    "keep_quarterly": 0,
    "keep_yearly": 0,
    "keep_within": None,
}


def post_bodies(api, suffix):
    return [body for path, body in api.posts if path.endswith(suffix)]


@pytest.mark.unit
def test_prune_preview_posts_nothing_destructive(full):
    result, api = full(
        "prune_repository",
        prune_routes(REPO, prune_answer(["a", "b"])),
        repository="Photos",
        keep_daily=14,
    )

    assert code_of(result)
    assert "*Photos*" in result.text and "2 archives" in result.text
    assert changed_nothing(api)


@pytest.mark.unit
def test_prune_confirm_sends_full_policy(full):
    routes = prune_routes(REPO, prune_answer(["a"]))
    code = code_of(
        full("prune_repository", routes, repository="Photos", keep_daily=14)[0]
    )

    result, api = full(
        "prune_repository",
        routes,
        repository="Photos",
        keep_daily=14,
        confirmation_code=code,
    )

    assert result.outcome == "confirmed" and not result.is_error
    assert post_bodies(api, "/prune/preview") == [FULL_POLICY]
    assert post_bodies(api, "/1/prune") == [{**FULL_POLICY, "dry_run": False}]


@pytest.mark.unit
def test_prune_v2_posts_to_the_v2_route(full):
    routes = prune_routes(REPO_V2, prune_answer(["a"]))
    code = code_of(
        full("prune_repository", routes, repository="Photos", keep_daily=14)[0]
    )

    _, api = full(
        "prune_repository",
        routes,
        repository="Photos",
        keep_daily=14,
        confirmation_code=code,
    )

    assert post_bodies(api, "/api/v2/backup/prune") == [
        {"repository_id": 1, **FULL_POLICY}
    ]


@pytest.mark.unit
def test_prune_new_deletion_set_refuses(full):
    routes = prune_routes(
        REPO,
        [Turn(prune_answer(["a"])), Turn(prune_answer(["a", "b"]))],
    )
    code = code_of(
        full("prune_repository", routes, repository="Photos", keep_daily=14)[0]
    )

    result, api = full(
        "prune_repository",
        routes,
        repository="Photos",
        keep_daily=14,
        confirmation_code=code,
    )

    assert code_of(result) != code
    assert changed_nothing(api)


@pytest.mark.unit
def test_prune_nothing_to_delete_has_no_code(full):
    result, api = full(
        "prune_repository",
        prune_routes(REPO, prune_answer([])),
        repository="Photos",
        keep_daily=14,
    )

    assert "Nothing to prune" in result.text
    assert "confirm-" not in result.text and result.outcome is None
    assert changed_nothing(api)


@pytest.mark.unit
def test_prune_needs_a_rule(full):
    result, _ = full(
        "prune_repository", prune_routes(REPO, prune_answer([])), repository="Photos"
    )

    assert result.is_error and "at least one rule" in result.text


def archive_routes(repo):
    return {
        "/api/repositories/": {"repositories": [repo]},
        f"/api/repositories/{repo['id']}/archives": {"archives": INDEX},
        "DELETE /api/archives/photos-2026-11-01": {"job_id": 61},
        "DELETE /api/archives/photos-2026-11-02": {"job_id": 62},
        "DELETE /api/v2/archives/aa11": {"job_id": 63},
        "DELETE /api/v2/archives/bb22": {"job_id": 64},
    }


@pytest.mark.unit
@pytest.mark.parametrize(
    ("repo", "paths"),
    [
        (REPO, ["/api/archives/photos-2026-11-01", "/api/archives/photos-2026-11-02"]),
        (REPO_V2, ["/api/v2/archives/aa11", "/api/v2/archives/bb22"]),
    ],
)
def test_delete_archives_one_call_per_archive(full, repo, paths):
    names = ["photos-2026-11-01", "photos-2026-11-02"]
    routes = archive_routes(repo)
    first, api = full("delete_archives", routes, repository="Photos", archives=names)
    assert changed_nothing(api)
    assert "2.9 KB" in first.text  # total original size, 3000 bytes

    result, api = full(
        "delete_archives",
        routes,
        repository="Photos",
        archives=names,
        confirmation_code=code_of(first),
    )

    assert [path for path, _ in api.deletes] == paths
    assert all(params == {"repository": 1} for _, params in api.deletes)
    assert "61" in result.text or "63" in result.text


@pytest.mark.unit
def test_delete_archives_rejects_prefix(full):
    from app.mcp.resolve import Ambiguous, NotFound

    with pytest.raises((NotFound, Ambiguous)) as caught:
        full(
            "delete_archives",
            archive_routes(REPO),
            repository="Photos",
            archives=["photos-2026-11-0"],
        )
    assert "exact name" in caught.value.text


@pytest.mark.unit
def test_delete_archives_reports_a_refusal_partway(full):
    from app.mcp.client import ApiError

    routes = archive_routes(REPO)
    routes["DELETE /api/archives/photos-2026-11-02"] = ApiError(
        409, "backend.errors.archives.deleteAlreadyQueued"
    )
    names = ["photos-2026-11-01", "photos-2026-11-02"]
    code = code_of(
        full("delete_archives", routes, repository="Photos", archives=names)[0]
    )

    result, _ = full(
        "delete_archives",
        routes,
        repository="Photos",
        archives=names,
        confirmation_code=code,
    )

    assert "*photos-2026-11-01*" in result.text
    assert "did not start" in result.text and "*photos-2026-11-02*" in result.text


def wipe_routes(fingerprints, preview_ids=(71, 72)):
    previews = [
        Turn(
            {
                "id": pid,
                "archive_count": 2,
                "archive_fingerprint": fp,
                "archives": [{"name": "a"}, {"name": "b"}],
                "blocked": False,
                "protected_archives": [],
                "run_compact": True,
            }
        )
        for pid, fp in zip(preview_ids, fingerprints)
    ]
    return {
        "/api/repositories/": {"repositories": [REPO]},
        "POST /api/repositories/1/wipe-preview": previews,
        "POST /api/repositories/1/wipe": {"id": 73, "status": "pending"},
    }


@pytest.mark.unit
def test_wipe_sends_phrase_and_fresh_preview(full):
    routes = wipe_routes(["f1", "f1"])
    first, api = full("wipe_repository", routes, repository="Photos")
    assert changed_nothing(api)

    result, api = full(
        "wipe_repository", routes, repository="Photos", confirmation_code=code_of(first)
    )

    assert post_bodies(api, "/wipe") == [
        {
            "preview_id": 72,
            "preview_fingerprint": "f1",
            "confirmation_phrase": "WIPE Photos",
            "understood": True,
            "run_compact": True,
        }
    ]
    assert result.outcome == "confirmed"


@pytest.mark.unit
def test_wipe_fingerprint_changed_refuses(full):
    routes = wipe_routes(["f1", "f2"])
    code = code_of(full("wipe_repository", routes, repository="Photos")[0])

    result, api = full(
        "wipe_repository", routes, repository="Photos", confirmation_code=code
    )

    assert code_of(result) != code
    assert changed_nothing(api)


@pytest.mark.unit
def test_wipe_ignores_skip_routine(full):
    result, api = full(
        "wipe_repository", wipe_routes(["f1"]), skip=True, repository="Photos"
    )

    assert code_of(result)
    assert changed_nothing(api)


# Task 4: break lock, remove, delete permanently.

SYSTEM_REPO = {**REPO, "system_role": "this_machine"}


def lifecycle_routes(repo, running=()):
    return {
        "/api/repositories/": {"repositories": [repo]},
        "/api/activity/recent": list(running),
        "/api/backup-plans/": {
            "backup_plans": [
                {
                    "id": 4,
                    "name": "Nightly photos",
                    "repositories": [{"repository_id": 1}],
                },
                {"id": 5, "name": "Other", "repositories": [{"repository_id": 2}]},
            ]
        },
        f"POST /api/repositories/{repo['id']}/break-lock": {"success": True},
        f"DELETE /api/repositories/{repo['id']}": {"message": "ok"},
        f"POST /api/repositories/{repo['id']}/permanent-delete": {"message": "ok"},
    }


@pytest.mark.unit
def test_break_lock_refuses_while_a_job_runs(full):
    running = [{"id": 412, "type": "backup", "status": "running", "repository_id": 1}]
    result, api = full(
        "break_repository_lock", lifecycle_routes(REPO, running), repository="Photos"
    )

    assert result.is_error and "412" in result.text
    assert "confirm-" not in result.text
    assert changed_nothing(api)


@pytest.mark.unit
def test_break_lock_confirm_posts(full):
    routes = lifecycle_routes(REPO)
    first, api = full("break_repository_lock", routes, repository="Photos")
    assert changed_nothing(api)

    result, api = full(
        "break_repository_lock",
        routes,
        repository="Photos",
        confirmation_code=code_of(first),
    )

    assert [path for path, _ in api.posts] == ["/api/repositories/1/break-lock"]
    assert result.outcome == "confirmed"


@pytest.mark.unit
def test_remove_keeps_data_wording(full):
    routes = lifecycle_routes(REPO)
    first, api = full("remove_repository", routes, repository="Photos")

    assert "stays" in first.text and "/data/example/photos" in first.text
    assert "*Nightly photos*" in first.text and "*Other*" not in first.text
    assert changed_nothing(api)

    _, api = full(
        "remove_repository",
        routes,
        repository="Photos",
        confirmation_code=code_of(first),
    )
    assert api.deletes == [("/api/repositories/1", {})]


@pytest.mark.unit
def test_permanent_delete_sends_exact_name_phrase(full):
    routes = lifecycle_routes(REPO)
    first, api = full("delete_repository_permanently", routes, repository="Photos")
    assert "cannot be undone" in first.text
    assert changed_nothing(api)

    _, api = full(
        "delete_repository_permanently",
        routes,
        repository="Photos",
        confirmation_code=code_of(first),
    )

    assert post_bodies(api, "/permanent-delete") == [
        {"confirmation_phrase": "Photos", "understood": True}
    ]


@pytest.mark.unit
@pytest.mark.parametrize("name", ["remove_repository", "delete_repository_permanently"])
def test_system_role_repository_warns_and_confirms_system(full, name):
    routes = lifecycle_routes(SYSTEM_REPO)
    first, api = full(name, routes, repository="Photos")
    assert "protect this machine" in first.text
    assert changed_nothing(api)

    _, api = full(name, routes, repository="Photos", confirmation_code=code_of(first))

    sent = [params for _, params in api.deletes] + [
        params for _, params in api.post_params
    ]
    assert {"confirm_system": True} in sent


@pytest.mark.unit
def test_renamed_repository_refuses(full):
    routes = lifecycle_routes(REPO)
    code = code_of(full("remove_repository", routes, repository="Photos")[0])
    routes["/api/repositories/"] = {"repositories": [{**REPO, "id": 9}]}
    routes["DELETE /api/repositories/9"] = {"message": "ok"}

    result, api = full(
        "remove_repository", routes, repository="Photos", confirmation_code=code
    )

    assert code_of(result) != code
    assert changed_nothing(api)
