"""Guards across every Full tool, through the real /mcp endpoint (phase 5
plan Task 7)."""

import pytest

from app.database.models import McpActivity, SystemSettings
from app.mcp import tools  # noqa: F401  registers the tools
from app.mcp.levels import Level
from app.mcp.registry import REGISTRY
from tests.unit.mcp.test_registry import SPEC_CONFIRM


def _full_names():
    return {name for name, spec in REGISTRY.items() if spec.level == Level.FULL}


@pytest.mark.unit
def test_full_tools_match_the_spec_table():
    assert _full_names() == set(SPEC_CONFIRM)


@pytest.mark.unit
@pytest.mark.parametrize("level", ["read", "operate", "manage"])
def test_levels_below_full_see_and_run_no_full_tool(
    mcp, create_connection, admin_headers, level
):
    _, token = create_connection(admin_headers, name=f"{level} laptop", level=level)
    session = mcp(token)

    listed = {tool["name"] for tool in session.list_tools()}
    assert not listed & _full_names()
    refused = session.call("clean_up_logs")
    assert refused["is_error"] and "needs full" in refused["text"]


@pytest.mark.unit
def test_admin_cap_hides_full_tools(mcp, create_connection, admin_headers, test_db):
    _, token = create_connection(admin_headers, name="capped", level="full")
    settings = test_db.query(SystemSettings).first()
    settings.mcp_max_access_level = "manage"
    test_db.commit()

    session = mcp(token)
    assert not {t["name"] for t in session.list_tools()} & _full_names()
    assert session.call("clean_up_logs")["is_error"]


@pytest.mark.unit
def test_full_tools_carry_destructive_hints(mcp, create_connection, admin_headers):
    _, token = create_connection(admin_headers, name="full", level="full")
    listed = {t["name"]: t for t in mcp(token).list_tools()}

    for name in SPEC_CONFIRM:
        hints = listed[name]["annotations"]
        assert hints["destructiveHint"] is True and hints["readOnlyHint"] is False
        assert "confirmation_code" in listed[name]["inputSchema"]["properties"]


@pytest.mark.unit
def test_activity_records_needs_confirmation_and_confirmed(
    mcp, create_connection, admin_headers, test_db
):
    row, token = create_connection(admin_headers, name="full", level="full")
    session = mcp(token)

    preview = session.call("clean_up_logs")
    assert not preview["is_error"], preview["text"]
    code = preview["data"]["confirmation_code"]
    ran = session.call("clean_up_logs", confirmation_code=code)
    assert not ran["is_error"], ran["text"]

    test_db.expire_all()
    rows = (
        test_db.query(McpActivity)
        .filter(McpActivity.connection_id == row["id"])
        .order_by(McpActivity.id)
        .all()
    )
    assert [r.outcome for r in rows] == ["needs_confirmation", "confirmed"]


@pytest.mark.unit
def test_skip_setting_reaches_the_tools(mcp, create_connection, admin_headers):
    _, token = create_connection(
        admin_headers, name="skipper", level="full", skip_routine_confirmations=True
    )

    ran = mcp(token).call("clean_up_logs")

    assert not ran["is_error"], ran["text"]
    assert "skips confirmations for routine deletes" in ran["text"]


@pytest.mark.unit
def test_skip_setting_under_a_cap_is_off(
    test_client, create_connection, admin_headers, test_db
):
    import asyncio

    from app.mcp import auth

    _, token = create_connection(
        admin_headers, name="skipper", level="full", skip_routine_confirmations=True
    )
    test_db.query(SystemSettings).first().mcp_max_access_level = "manage"
    test_db.commit()

    conn = asyncio.run(auth.authenticate(test_client.app, token))
    assert conn.level == Level.MANAGE and conn.skip_routine is False


@pytest.mark.unit
def test_available_levels_offer_full(test_client, admin_headers, monkeypatch, pro_plan):
    from app.mcp import registry

    monkeypatch.setattr("app.api.mcp_connections.top_level", registry.top_level)

    config = test_client.get("/api/settings/mcp/config", headers=admin_headers)

    assert config.status_code == 200, config.text
    assert config.json()["available_levels"][-1] == "full"


@pytest.mark.unit
def test_instructions_teach_preview_and_confirm():
    from app.mcp.server import INSTRUCTIONS

    assert "confirmation code" in INSTRUCTIONS
    assert "Never confirm on your own" in INSTRUCTIONS


@pytest.mark.unit
def test_instructions_warn_that_skip_runs_on_the_first_call():
    from app.mcp.server import INSTRUCTIONS

    assert "skip routine confirmations" in INSTRUCTIONS
    assert "on the first call" in INSTRUCTIONS
