"""Upgrade test for revision c3e9a1f5b7d2 (backup_plan_scripts.execution_target).

From every release before it, plan script hooks keep running where they always
did: on the Borg UI server.
"""

import pytest
from sqlalchemy.orm import Session

from app.database.models import BackupPlanScript
from tests.migrations import upgrade_paths
from tests.migrations.conftest import DIALECTS, require_releases

REVISION = "c3e9a1f5b7d2"
RELEASES = upgrade_paths.releases_before(REVISION) or ["no-release-tags"]
HOOK_ID = 731
ROWS = {"backup_plan_scripts": [{"id": HOOK_ID, "hook_type": "pre-backup"}]}


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("release", RELEASES)
def test_existing_plan_scripts_run_on_the_server(release, dialect, upgraded_from):
    require_releases()
    db = upgraded_from(release, dialect=dialect, rows=ROWS)

    with Session(db.engine) as session:
        hook = session.get(BackupPlanScript, HOOK_ID)
        assert hook.execution_target == "server"
        assert hook.hook_type == "pre-backup"
