"""Upgrade test for revision c3e9a1f5b7d2 (backup_plan_scripts.execution_target).

From every release before it, plan script hooks keep running where they did:
on the Borg UI server, or on the source host when they followed a remote
database source that runs its scripts there.
"""

import json

import pytest
from sqlalchemy.orm import Session

from app.database.models import BackupPlanScript
from tests.migrations import upgrade_paths
from tests.migrations.conftest import DIALECTS, require_releases

REVISION = "c3e9a1f5b7d2"
RELEASES = upgrade_paths.releases_before(REVISION) or ["no-release-tags"]
SERVER_PLAN_ID = 731
SERVER_HOOK_ID = 731
DATABASE_PLAN_ID = 732
DATABASE_HOOK_ID = 732
REMOTE_DATABASE = [
    {
        "source_type": "remote",
        "source_ssh_connection_id": 5,
        "paths": ["/srv/db-dumps"],
        "database": {"template_id": "sqlite", "script_execution_target": "source"},
    }
]
ROWS = {
    "backup_plans": [
        {"id": SERVER_PLAN_ID, "source_locations": "[]"},
        {"id": DATABASE_PLAN_ID, "source_locations": json.dumps(REMOTE_DATABASE)},
    ],
    "backup_plan_scripts": [
        {
            "id": SERVER_HOOK_ID,
            "backup_plan_id": SERVER_PLAN_ID,
            "hook_type": "pre-backup",
        },
        {
            "id": DATABASE_HOOK_ID,
            "backup_plan_id": DATABASE_PLAN_ID,
            "hook_type": "pre-backup",
        },
    ],
}


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("release", RELEASES)
def test_plan_scripts_keep_running_where_they_did(release, dialect, upgraded_from):
    require_releases()
    db = upgraded_from(release, dialect=dialect, rows=ROWS)

    with Session(db.engine) as session:
        assert session.get(BackupPlanScript, SERVER_HOOK_ID).execution_target == (
            "server"
        )
        assert session.get(BackupPlanScript, DATABASE_HOOK_ID).execution_target == (
            "source"
        )
