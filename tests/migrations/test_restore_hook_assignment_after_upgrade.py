"""Upgrade test for agent restore hook assignment identity (#1646)."""

import pytest
from sqlalchemy.orm import Session

from app.database.models import ScriptExecution
from tests.migrations import upgrade_paths
from tests.migrations.conftest import DIALECTS, require_releases

REVISION = "e5c9a7b2d4f1"
RELEASES = upgrade_paths.releases_before(REVISION) or ["no-release-tags"]
EXECUTION_ID = 1646
ROWS = {"script_executions": [{"id": EXECUTION_ID, "status": "completed"}]}


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("release", RELEASES)
def test_existing_executions_keep_their_verdict_and_gain_nullable_snapshot_columns(
    release, dialect, upgraded_from
):
    require_releases()
    db = upgraded_from(release, dialect=dialect, rows=ROWS)

    with Session(db.engine) as session:
        execution = session.get(ScriptExecution, EXECUTION_ID)
        assert execution.status == "completed"
        assert execution.repository_script_id is None
        assert execution.hook_policy is None
        execution.repository_script_id = 77
        execution.hook_policy = {"continue_on_error": False, "timeout": 300}
        session.commit()
        session.refresh(execution)
        assert execution.repository_script_id == 77
        assert execution.hook_policy == {"continue_on_error": False, "timeout": 300}
