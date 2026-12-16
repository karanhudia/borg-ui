"""Upgrade test for revision e3a9c4f1b7d2 (personal notification services).

The revision rebuilds notification_settings and system_settings on SQLite.
From every release before it, services stay instance services with their
repository filter, and the personal switch starts off.
"""

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database.models import (
    NotificationSettings,
    SystemSettings,
    repository_notifications,
)
from tests.migrations import upgrade_paths
from tests.migrations.conftest import DIALECTS, require_releases

REVISION = "e3a9c4f1b7d2"
RELEASES = upgrade_paths.releases_before(REVISION) or ["no-release-tags"]

SETTING = 1395
SETTINGS_ID = 1396
ROWS = {
    "repositories": [{"id": 1397}],
    "notification_settings": [{"id": SETTING, "monitor_all_repositories": False}],
    "repository_notifications": [
        {"notification_setting_id": SETTING, "repository_id": 1397}
    ],
    "system_settings": [{"id": SETTINGS_ID}],
}


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("release", RELEASES)
def test_services_stay_instance_services_and_switch_starts_off(
    release, dialect, upgraded_from
):
    require_releases()
    db = upgraded_from(release, dialect=dialect, rows=ROWS)

    with Session(db.engine) as session:
        assert session.get(NotificationSettings, SETTING).owner_user_id is None
        linked = session.scalars(
            select(repository_notifications.c.repository_id).where(
                repository_notifications.c.notification_setting_id == SETTING
            )
        ).all()
        assert linked == [1397]
        settings = session.get(SystemSettings, SETTINGS_ID)
        assert settings.personal_notifications_enabled is False
