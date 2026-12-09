"""Upgrade test for revision d4f7b2a9c6e1 (MQTT out of beta).

MQTT only published with both switches on. After the upgrade only
mqtt_enabled counts, so a row with the beta off must not start publishing.
"""

import pytest
from sqlalchemy.orm import Session

from app.database.models import SystemSettings
from tests.migrations import upgrade_paths
from tests.migrations.conftest import DIALECTS, require_releases

REVISION = "d4f7b2a9c6e1"
RELEASES = upgrade_paths.releases_before(REVISION) or ["no-release-tags"]
BETA_OFF = 9411
BETA_ON = 9412
ROWS = {
    "system_settings": [
        {"id": BETA_OFF, "mqtt_enabled": True, "mqtt_beta_enabled": False},
        {"id": BETA_ON, "mqtt_enabled": True, "mqtt_beta_enabled": True},
    ]
}


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("release", RELEASES)
def test_mqtt_stays_off_where_the_beta_was_off(release, dialect, upgraded_from):
    require_releases()
    db = upgraded_from(release, dialect=dialect, rows=ROWS)

    with Session(db.engine) as session:
        assert session.get(SystemSettings, BETA_OFF).mqtt_enabled is False
        assert session.get(SystemSettings, BETA_ON).mqtt_enabled is True
