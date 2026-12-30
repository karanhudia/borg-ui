"""The security stack upgrades the latest public notifications schema."""

import pytest
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, select, text
from sqlalchemy.orm import Session

from app.database.db_upgrade import _alembic_config
from app.database.models import NotificationSettings, SystemSettings, User
from tests.migrations.conftest import DIALECTS, require_releases

REVISION = "a7c9e1f3b5d2"


@pytest.mark.parametrize("dialect", DIALECTS)
def test_security_stack_upgrades_2_4_13_and_preserves_personal_notifications(
    dialect, upgraded_from
):
    require_releases()
    db = upgraded_from(
        "v2.4.13",
        dialect=dialect,
        rows={
            "users": [{"id": 7391, "username": "security-upgrade-user"}],
            "notification_settings": [{"id": 7392, "owner_user_id": 7391}],
            "system_settings": [{"id": 7393, "personal_notifications_enabled": True}],
        },
    )
    inspector = inspect(db.engine)
    assert inspector.has_table("login_sessions")
    assert "browser_binding_hash" in {
        c["name"] for c in inspector.get_columns("oidc_login_states")
    }
    with Session(db.engine) as session:
        assert session.get(User, 7391).sessions_revoked_at is None
        assert session.get(NotificationSettings, 7392).owner_user_id == 7391
        assert session.get(SystemSettings, 7393).personal_notifications_enabled
        assert session.scalars(
            text("SELECT version_num FROM alembic_version")
        ).all() == [
            ScriptDirectory.from_config(_alembic_config("sqlite://")).get_current_head()
        ]
        assert (
            session.scalar(select(User.username).where(User.id == 7391))
            == "security-upgrade-user"
        )
