"""Upgrade test for revision c6e1a9d3f7b2 (This machine nudge snooze).

From every release before it, the settings row keeps its values and the
off-machine nudge starts not dismissed.
"""

import pytest
from sqlalchemy.orm import Session

from app.database.models import SystemSettings
from tests.migrations import upgrade_paths
from tests.migrations.conftest import DIALECTS, require_releases

REVISION = "c6e1a9d3f7b2"
RELEASES = upgrade_paths.releases_before(REVISION) or ["no-release-tags"]
SETTINGS_ID = 7311
ROWS = {"system_settings": [{"id": SETTINGS_ID, "max_concurrent_backups": 2}]}


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("release", RELEASES)
def test_nudge_starts_not_dismissed(release, dialect, upgraded_from):
    require_releases()
    db = upgraded_from(release, dialect=dialect, rows=ROWS)

    with Session(db.engine) as session:
        settings = session.get(SystemSettings, SETTINGS_ID)
        assert settings.max_concurrent_backups == 2
        assert settings.this_machine_nudge_dismissed_until is None
