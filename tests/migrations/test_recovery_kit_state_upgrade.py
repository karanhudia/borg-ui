"""Upgrade test for revision d7f2b4e8a1c3 (recovery kit state).

From every release before it, the settings row keeps its values and no
recovery kit counts as saved.
"""

import pytest
from sqlalchemy.orm import Session

from app.database.models import SystemSettings
from tests.migrations import upgrade_paths
from tests.migrations.conftest import DIALECTS, require_releases

REVISION = "d7f2b4e8a1c3"
RELEASES = upgrade_paths.releases_before(REVISION) or ["no-release-tags"]
SETTINGS_ID = 7312
ROWS = {"system_settings": [{"id": SETTINGS_ID, "max_concurrent_backups": 2}]}


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("release", RELEASES)
def test_no_kit_counts_as_saved(release, dialect, upgraded_from):
    require_releases()
    db = upgraded_from(release, dialect=dialect, rows=ROWS)

    with Session(db.engine) as session:
        settings = session.get(SystemSettings, SETTINGS_ID)
        assert settings.max_concurrent_backups == 2
        assert settings.recovery_kit_fingerprint is None
        assert settings.recovery_kit_downloaded_at is None
