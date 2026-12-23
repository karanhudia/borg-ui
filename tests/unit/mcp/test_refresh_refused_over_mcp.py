"""An MCP connection's in-process credential cannot become a session token."""

import pytest

from app.core.security import MCP_INTERNAL_HEADER, create_mcp_internal_token


@pytest.mark.unit
def test_mcp_internal_credential_cannot_refresh(
    test_client, admin_headers, admin_user, create_connection
):
    row, _ = create_connection(admin_headers, level="full")
    headers = {MCP_INTERNAL_HEADER: create_mcp_internal_token(admin_user.id, row["id"])}
    response = test_client.post("/api/auth/refresh", headers=headers)
    assert response.status_code == 403
    assert "access_token" not in response.text
