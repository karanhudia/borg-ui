"""Upgrade test for revision e3a8c1f6b2d9
(system_settings.backup_reports_include_restore_checks).

From every release before it, the settings row starts with the restore-check
section of the backup report on.
"""

import pytest
from sqlalchemy.orm import Session

from app.database.models import SystemSettings
from tests.migrations import upgrade_paths
from tests.migrations.conftest import DIALECTS, require_releases

REVISION = "e3a8c1f6b2d9"
RELEASES = upgrade_paths.releases_before(REVISION) or ["no-release-tags"]
SETTINGS_ID = 822
ROWS = {"system_settings": [{"id": SETTINGS_ID}]}


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("release", RELEASES)
def test_settings_start_with_restore_checks_in_the_report(
    release, dialect, upgraded_from
):
    require_releases()
    db = upgraded_from(release, dialect=dialect, rows=ROWS)

    with Session(db.engine) as session:
        settings = session.get(SystemSettings, SETTINGS_ID)
        assert settings.backup_reports_include_restore_checks is True
