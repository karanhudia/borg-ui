"""Guard for #1177: an ``async def`` route handler runs on the event loop.

A handler that never awaits gains nothing from being a coroutine, and any
database or file work in it blocks every other request. Such handlers should be
plain ``def`` so FastAPI runs them in its threadpool. The handlers below are
still await-less on purpose; new ones fail this test. When one of them is
converted, drop it from the list.
"""

import ast
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[2] / "app"
ROUTE_DECORATORS = {"get", "post", "put", "patch", "delete", "websocket", "api_route"}

STILL_ASYNC = {
    # No blocking work at all: nothing to gain in a thread.
    "main.py:health_check",
    "main.py:api_info",
    "main.py:root",
    "main.py:catch_all",
    "api/events.py:stream_events",
    "api/repositories.py:cancel_repository_wipe_preview",
    # Check-then-insert or uniqueness checks: concurrent requests would race.
    "api/backup_plans.py:create_backup_plan",
    "api/backup_plans.py:create_backup_plan_from_repository",
    "api/notifications.py:create_notification_setting",
    "api/packages.py:create_package",
    "api/permissions.py:assign_permission",
    "api/remote_clients.py:create_remote_client",
    "api/schedule.py:create_scheduled_job",
    "api/schedule.py:duplicate_scheduled_job",
    "api/schedule.py:update_scheduled_job",
    "api/scripts_library.py:create_script",
    "api/scripts_library.py:assign_script_to_repository",
    "api/settings.py:update_profile",
    "api/system.py:import_system_entitlement",
    # Unlinks and deletes rows across tables; races the job starters.
    "api/repositories.py:delete_repository",
    # Auth, sessions and users.
    "api/auth.py:exchange_oidc_login",
    "api/auth.py:unlink_oidc_account",
    "api/auth.py:complete_login_with_totp",
    "api/auth.py:refresh_token",
    "api/auth.py:enable_totp",
    "api/auth.py:finish_passkey_registration",
    "api/auth.py:delete_passkey",
    "api/auth.py:begin_passkey_authentication",
    "api/auth.py:finish_passkey_authentication",
    "api/auth.py:update_user",
    "api/auth.py:delete_user",
    "api/auth.py:skip_password_setup",
    "api/settings.py:update_user",
    "api/settings.py:delete_user",
    "api/settings.py:get_system_settings",
    # Shared global state (cache backend).
    "api/settings.py:update_cache_settings",
    # Read-modify-write on shared files or deleting files: need a lock first.
    "api/activity.py:delete_job",
    "api/rclone.py:update_oauth_credentials",
    "api/rclone.py:create_remote",
    "api/rclone.py:update_remote",
    "api/rclone.py:delete_remote",
    "api/scripts_library.py:update_script",
    "api/scripts_library.py:delete_script",
    "api/scripts_library.py:update_repository_script_assignment",
    "api/scripts_library.py:remove_script_from_repository",
    "api/scripts_library.py:cleanup_orphaned_script_associations",
    "api/ssh_keys.py:cleanup_ssh_connection_hosts",
    "api/ssh_keys.py:forget_connection_host_key",
    "api/ssh_keys.py:delete_ssh_key",
}


def _is_route_decorator(node: ast.expr) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in ROUTE_DECORATORS
    )


def _awaits(fn: ast.AsyncFunctionDef) -> bool:
    stack = list(fn.body)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.Await, ast.AsyncFor, ast.AsyncWith)):
            return True
        if isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)
        ):
            continue
        stack.extend(ast.iter_child_nodes(node))
    return False


def _awaitless_async_routes() -> set[str]:
    found = set()
    for path in APP_DIR.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.AsyncFunctionDef)
                and any(_is_route_decorator(d) for d in node.decorator_list)
                and not _awaits(node)
            ):
                found.add(f"{path.relative_to(APP_DIR).as_posix()}:{node.name}")
    return found


def test_no_new_awaitless_async_route_handlers():
    new = _awaitless_async_routes() - STILL_ASYNC
    assert not new, (
        "These async route handlers never await, so their work blocks the event "
        f"loop. Make them plain def (see #1177): {sorted(new)}"
    )


def test_still_async_list_has_no_stale_entries():
    stale = STILL_ASYNC - _awaitless_async_routes()
    assert not stale, f"Converted or removed, drop from STILL_ASYNC: {sorted(stale)}"


def test_detects_an_awaitless_async_handler():
    tree = ast.parse(
        "@router.get('/x')\n"
        "async def h():\n"
        "    async def inner():\n"
        "        await thing()\n"
        "    return 1\n"
    )
    fn = tree.body[0]
    assert _is_route_decorator(fn.decorator_list[0])
    assert not _awaits(fn)
