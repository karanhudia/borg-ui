"""MCP over real HTTP with the official client (plan Task 12).

Starts the app under uvicorn on a free port and talks to /mcp with the MCP
Python SDK's Streamable HTTP client: initialize, list tools, call two.
"""

import asyncio
import secrets
import socket
import threading
import time
from datetime import datetime, timezone

import pytest
import uvicorn

from app.core.security import get_password_hash
from app.database.models import ApiToken, LicensingState, User


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def running_app(test_db):
    from app.api.mcp_connections import mcp_settings
    from app.main import app

    mcp_settings(test_db).mcp_beta_enabled = True
    test_db.add(LicensingState(instance_id="t-mcp-smoke", plan="pro", status="active"))
    user = User(username="smoke", password_hash="x", is_active=True, role="admin")
    test_db.add(user)
    test_db.commit()
    tokens = {}
    for level in ("read", "operate", "manage", "full"):
        token = "borgui_" + secrets.token_urlsafe(32)
        test_db.add(
            ApiToken(
                user_id=user.id,
                name=f"smoke {level}",
                token_hash=get_password_hash(token),
                prefix=token[:12],
                created_at=datetime.now(timezone.utc),
                kind="mcp",
                access_level=level,
            )
        )
        tokens[level] = token
    test_db.commit()

    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 30
    while not server.started:
        assert time.monotonic() < deadline, "uvicorn did not start"
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}/mcp", tokens
    server.should_exit = True
    thread.join(timeout=15)


async def _session(url, token, calls=(("get_overview", {}), ("list_repositories", {}))):
    from mcp import ClientSession
    from mcp.client.streamable_http import (
        create_mcp_http_client,
        streamable_http_client,
    )

    http = create_mcp_http_client(headers={"Authorization": f"Bearer {token}"})
    async with http, streamable_http_client(url, http_client=http) as streams:
        read, write = streams[0], streams[1]
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            tools = await session.list_tools()
            results = [await session.call_tool(name, args) for name, args in calls]
            return init, tools, *results


@pytest.mark.integration
def test_official_client_round_trip(running_app):
    url, tokens = running_app
    init, tools, overview, repos = asyncio.run(_session(url, tokens["read"]))
    assert init.server_info.name == "borg-ui"
    assert len(tools.tools) == 36
    assert overview.is_error is False
    assert overview.content[0].text.startswith("No repositories yet.")
    assert repos.content[0].text == "No repositories yet."


@pytest.mark.integration
def test_operate_connection_over_the_official_client(running_app):
    """Phase 3: answers are event streams now; the official client reads them,
    and an operate connection sees and calls the operate tools."""
    url, tokens = running_app
    _, tools, unmount = asyncio.run(
        _session(url, tokens["operate"], calls=(("unmount_archive", {}),))
    )
    names = {tool.name for tool in tools.tools}
    assert len(names) == 56
    assert {"start_backup", "restore_files", "wait_for_job"} <= names
    assert unmount.is_error is False
    assert unmount.content[0].text == "Nothing is mounted."


@pytest.mark.integration
def test_manage_connection_over_the_official_client(running_app):
    """Phase 4: a manage connection sees the manage tools and changes a setting."""
    url, tokens = running_app
    _, tools, cron, settings = asyncio.run(
        _session(
            url,
            tokens["manage"],
            calls=(
                ("check_cron", {"expression": "0 2 * * *"}),
                ("update_settings", {"stats_refresh_interval_minutes": 15}),
            ),
        )
    )
    names = {tool.name for tool in tools.tools}
    assert len(names) == 81
    assert {"create_repository", "create_backup_plan", "update_settings"} <= names
    assert cron.is_error is False
    assert settings.is_error is False, settings.content[0].text
    assert "→ 15" in settings.content[0].text


async def _preview_then_confirm(url, token, name):
    from mcp import ClientSession
    from mcp.client.streamable_http import (
        create_mcp_http_client,
        streamable_http_client,
    )

    http = create_mcp_http_client(headers={"Authorization": f"Bearer {token}"})
    async with http, streamable_http_client(url, http_client=http) as streams:
        async with ClientSession(streams[0], streams[1]) as session:
            await session.initialize()
            tools = await session.list_tools()
            preview = await session.call_tool(name, {})
            code = preview.structured_content["confirmation_code"]
            ran = await session.call_tool(name, {"confirmation_code": code})
            return tools, preview, ran


@pytest.mark.integration
def test_full_connection_previews_then_confirms(running_app):
    """Phase 5: a full connection sees the destructive tools, and one runs only
    on the second call, with the code from the first."""
    url, tokens = running_app
    tools, preview, ran = asyncio.run(
        _preview_then_confirm(url, tokens["full"], "clean_up_logs")
    )
    names = {tool.name for tool in tools.tools}
    assert len(names) == 98
    assert {"prune_repository", "wipe_repository", "delete_user"} <= names
    assert preview.is_error is False
    assert "Nothing was changed yet." in preview.content[0].text
    assert ran.is_error is False, ran.content[0].text
    assert ran.content[0].text.startswith("✓ Cleaned up old job logs.")


async def _prompts(url, token, name=None):
    from mcp import ClientSession
    from mcp.client.streamable_http import (
        create_mcp_http_client,
        streamable_http_client,
    )

    http = create_mcp_http_client(headers={"Authorization": f"Bearer {token}"})
    async with http, streamable_http_client(url, http_client=http) as streams:
        async with ClientSession(streams[0], streams[1]) as session:
            await session.initialize()
            listed = await session.list_prompts()
            got = await session.get_prompt(name) if name else None
            return listed, got


@pytest.mark.integration
def test_prompts_over_the_official_client(running_app):
    """Phase 6: prompts are listed by level and one renders."""
    url, tokens = running_app
    listed, got = asyncio.run(_prompts(url, tokens["read"], "health-check"))
    assert sorted(p.name for p in listed.prompts) == [
        "health-check",
        "weekly-report",
        "why-did-it-fail",
    ]
    assert "get_overview" in got.messages[0].content.text
    listed, _ = asyncio.run(_prompts(url, tokens["full"]))
    assert len(listed.prompts) == 6
