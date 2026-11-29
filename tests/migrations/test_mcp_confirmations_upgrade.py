"""Upgrade test for revision c6e1f9a3b7d2 (mcp_confirmations).

From every release before it, existing tokens keep working, and the new
table starts empty and takes a pending code that is removed with its
connection.
"""

from datetime import datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.database.models import ApiToken, McpConfirmation
from tests.migrations import upgrade_paths
from tests.migrations.conftest import DIALECTS, require_releases

REVISION = "c6e1f9a3b7d2"
RELEASES = upgrade_paths.releases_before(REVISION) or ["no-release-tags"]
USER_ID, TOKEN_ID = 831, 832
ROWS = {
    "users": [
        {
            "id": USER_ID,
            "username": "confirm-upgrade",
            "password_hash": "x",
            "is_active": True,
        }
    ],
    "api_tokens": [
        {
            "id": TOKEN_ID,
            "user_id": USER_ID,
            "name": "laptop",
            "token_hash": "h",
            "prefix": "borgui_fghij",
        }
    ],
}


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("release", RELEASES)
def test_confirmations_start_empty_and_follow_their_connection(
    release, dialect, upgraded_from
):
    require_releases()
    db = upgraded_from(release, dialect=dialect, rows=ROWS)

    with Session(db.engine) as session:
        token = session.get(ApiToken, TOKEN_ID)
        assert token.name == "laptop"
        token.kind, token.access_level = "mcp", "full"
        assert session.query(McpConfirmation).count() == 0
        now = datetime.utcnow()
        session.add(
            McpConfirmation(
                code_hash="a" * 64,
                connection_id=TOKEN_ID,
                tool="delete_schedule",
                args_hash="b" * 64,
                summary="Deleting *Nightly*.",
                expires_at=now + timedelta(minutes=5),
                created_at=now,
            )
        )
        session.commit()
        assert session.query(McpConfirmation).count() == 1
        if dialect == "sqlite":
            session.execute(text("PRAGMA foreign_keys=ON"))
        session.execute(text(f"DELETE FROM api_tokens WHERE id = {TOKEN_ID}"))
        session.commit()
        assert session.query(McpConfirmation).count() == 0
