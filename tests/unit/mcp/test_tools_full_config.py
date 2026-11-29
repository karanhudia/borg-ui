"""Full configuration tools (phase 5 plan Task 6): every one previews with
reads only, and only a confirmed call hits its route."""

import pytest

from tests.unit.mcp.full_helpers import changed_nothing, code_of

PLAN = {
    "id": 4,
    "name": "Nightly photos",
    "system_role": None,
    "source_directories": ["/data/example/photos"],
    "repositories": [{"repository_id": 1}],
    "cron_expression": "0 2 * * *",
    "next_run": "2026-11-29T02:00:00Z",
}
SCHEDULE = {"id": 5, "name": "Nightly", "next_run": "2026-11-29T02:00:00Z"}
CONNECTION = {
    "id": 6,
    "host": "backups.example.com",
    "username": "borg",
    "port": 22,
    "host_key_fingerprint": "SHA256:abc",
}
ROUTES = {
    "/api/backup-plans/": {"backup_plans": [PLAN]},
    "/api/schedule/": {"jobs": [SCHEDULE]},
    "/api/scripts": [{"id": 7, "name": "notify", "description": "Ping after"}],
    "/api/notifications": [
        {
            "id": 8,
            "name": "Phone",
            "service_url": "tgram://SECRETTOKEN123/chat",
            "enabled": True,
        }
    ],
    "/api/ssh-keys/connections": {"connections": [CONNECTION]},
    "/api/ssh-keys/": {
        "ssh_keys": [
            {
                "id": 9,
                "name": "main",
                "fingerprint": "SHA256:key",
                "connection_count": 2,
            }
        ]
    },
    "/api/managed-machines/agents": [{"id": 10, "name": "laptop"}],
    "/api/repositories/": {
        "repositories": [{"id": 1, "name": "Photos", "agent_machine_id": 10}]
    },
    "/api/settings/system/logs/storage": {
        "storage": {
            "total_size_bytes": 4096,
            "file_count": 12,
            "retention_days": 30,
            "limit_mb": 500,
        }
    },
    "/api/settings/users": {
        "users": [
            {"id": 1, "username": "admin", "role": "admin"},
            {"id": 11, "username": "robin", "role": "viewer"},
        ]
    },
    "DELETE /api/backup-plans/4": {"message": "ok"},
    "DELETE /api/schedule/5": {"message": "ok"},
    "DELETE /api/scripts/7": None,
    "DELETE /api/notifications/8": None,
    "DELETE /api/ssh-keys/connections/6": {"message": "ok"},
    "DELETE /api/ssh-keys/9": {"message": "ok"},
    "DELETE /api/ssh-keys/connections/6/host-key": {"message": "ok"},
    "DELETE /api/managed-machines/agents/10": None,
    "DELETE /api/settings/users/11": {"message": "ok"},
    "POST /api/settings/system/logs/cleanup": {"deleted_count": 3},
}

CASES = [
    ("delete_backup_plan", {"backup_plan": "Nightly photos"}, "/api/backup-plans/4"),
    ("delete_schedule", {"schedule": "Nightly"}, "/api/schedule/5"),
    ("delete_script", {"script": "notify"}, "/api/scripts/7"),
    ("delete_notification_channel", {"channel": "Phone"}, "/api/notifications/8"),
    (
        "delete_ssh_connection",
        {"ssh_connection": "borg@backups.example.com"},
        "/api/ssh-keys/connections/6",
    ),
    ("delete_ssh_key", {"ssh_key": "main"}, "/api/ssh-keys/9"),
    (
        "forget_host_key",
        {"ssh_connection": "borg@backups.example.com"},
        "/api/ssh-keys/connections/6/host-key",
    ),
    ("remove_agent", {"agent": "laptop"}, "/api/managed-machines/agents/10"),
    ("delete_user", {"user": "robin"}, "/api/settings/users/11"),
]


def routes():
    return {key: value for key, value in ROUTES.items()}


@pytest.mark.unit
@pytest.mark.parametrize(("name", "args", "path"), CASES)
def test_previews_only_with_gets(full, name, args, path):
    result, api = full(name, routes(), **args)

    assert code_of(result)
    assert changed_nothing(api) and not api.posts


@pytest.mark.unit
@pytest.mark.parametrize(("name", "args", "path"), CASES)
def test_confirm_calls_route(full, name, args, path):
    stubbed = routes()
    code = code_of(full(name, stubbed, **args)[0])

    result, api = full(name, stubbed, **args, confirmation_code=code)

    assert [called for called, _ in api.deletes] == [path]
    assert result.outcome == "confirmed" and not result.is_error


@pytest.mark.unit
def test_clean_up_logs_previews_then_posts(full):
    first, api = full("clean_up_logs", routes())
    assert "12 files" in first.text and "30 days" in first.text
    assert changed_nothing(api) and not api.posts

    _, api = full("clean_up_logs", routes(), confirmation_code=code_of(first))

    assert [path for path, _ in api.posts] == ["/api/settings/system/logs/cleanup"]


@pytest.mark.unit
def test_delete_notification_channel_never_shows_url(full):
    result, _ = full("delete_notification_channel", routes(), channel="Phone")

    assert "SECRETTOKEN123" not in result.text
    assert "tgram" in result.text


@pytest.mark.unit
def test_delete_user_refuses_self(full):
    result, api = full("delete_user", routes(), user="admin")

    assert result.is_error and "your own account" in result.text
    assert "confirm-" not in result.text and changed_nothing(api)


@pytest.mark.unit
def test_delete_user_ignores_skip(full):
    result, _ = full("delete_user", routes(), skip=True, user="robin")
    assert code_of(result)


@pytest.mark.unit
def test_system_plan_ignores_skip_and_confirms_system(full):
    stubbed = routes()
    stubbed["/api/backup-plans/"] = {
        "backup_plans": [{**PLAN, "system_role": "this_machine"}]
    }
    first, api = full(
        "delete_backup_plan", stubbed, skip=True, backup_plan="Nightly photos"
    )
    assert "protect this machine" in first.text
    assert changed_nothing(api)

    _, api = full(
        "delete_backup_plan",
        stubbed,
        backup_plan="Nightly photos",
        confirmation_code=code_of(first),
    )
    assert api.deletes == [("/api/backup-plans/4", {"confirm_system": True})]


@pytest.mark.unit
def test_routine_tools_skip_with_setting(full):
    result, api = full("delete_schedule", routes(), skip=True, schedule="Nightly")

    assert [path for path, _ in api.deletes] == ["/api/schedule/5"]
    assert "skips confirmations for routine deletes" in result.text
    assert result.outcome is None


@pytest.mark.unit
def test_remove_agent_names_its_repositories(full):
    result, _ = full("remove_agent", routes(), agent="laptop")
    assert "*Photos*" in result.text


@pytest.mark.unit
def test_forget_host_key_code_is_void_when_the_key_changed(full):
    stubbed = routes()
    args = {"ssh_connection": "borg@backups.example.com"}
    first, _ = full("forget_host_key", stubbed, **args)
    stubbed["/api/ssh-keys/connections"] = {
        "connections": [{**CONNECTION, "host_key_fingerprint": "SHA256:new"}]
    }

    again, api = full(
        "forget_host_key", stubbed, **args, confirmation_code=code_of(first)
    )

    assert again.outcome == "needs_confirmation" and changed_nothing(api)


@pytest.mark.unit
def test_clean_up_logs_code_is_void_when_retention_changed(full):
    stubbed = routes()
    first, _ = full("clean_up_logs", stubbed)
    stubbed["/api/settings/system/logs/storage"] = {
        "storage": {
            **ROUTES["/api/settings/system/logs/storage"]["storage"],
            "retention_days": 1,
        }
    }

    again, api = full("clean_up_logs", stubbed, confirmation_code=code_of(first))

    assert again.outcome == "needs_confirmation" and not api.posts


@pytest.mark.unit
def test_clean_up_logs_reports_partial_failure(full):
    stubbed = routes()
    stubbed["POST /api/settings/system/logs/cleanup"] = {
        "success": False,
        "cleanup_results": {"total_deleted_count": 3, "errors": ["busy.log: denied"]},
    }
    first, _ = full("clean_up_logs", stubbed)

    result, _ = full("clean_up_logs", stubbed, confirmation_code=code_of(first))

    assert result.is_error and "3 files" in result.text and "1 could not" in result.text


@pytest.mark.unit
def test_delete_system_ssh_key_says_connections_lose_it(full):
    stubbed = routes()
    key = stubbed["/api/ssh-keys/"]["ssh_keys"][0]
    stubbed["/api/ssh-keys/"] = {"ssh_keys": [{**key, "is_system_key": True}]}

    result, _ = full("delete_ssh_key", stubbed, ssh_key="main")

    assert "lose" in result.text


@pytest.mark.unit
def test_delete_plan_code_is_void_when_the_plan_changed(full):
    stubbed = routes()
    first, _ = full("delete_backup_plan", stubbed, backup_plan="Nightly photos")
    stubbed["/api/backup-plans/"] = {
        "backup_plans": [{**PLAN, "repositories": [{"repository_id": 2}]}]
    }

    again, api = full(
        "delete_backup_plan",
        stubbed,
        backup_plan="Nightly photos",
        confirmation_code=code_of(first),
    )

    assert again.outcome == "needs_confirmation" and changed_nothing(api)


@pytest.mark.unit
def test_delete_plan_code_survives_a_new_next_run(full):
    stubbed = routes()
    first, _ = full("delete_backup_plan", stubbed, backup_plan="Nightly photos")
    stubbed["/api/backup-plans/"] = {
        "backup_plans": [{**PLAN, "next_run": "2026-11-30T02:00:00Z"}]
    }

    again, api = full(
        "delete_backup_plan",
        stubbed,
        backup_plan="Nightly photos",
        confirmation_code=code_of(first),
    )

    assert again.outcome == "confirmed" and api.deletes
