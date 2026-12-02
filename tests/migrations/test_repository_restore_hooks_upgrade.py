"""Upgrade test for revision d4b8e2f6a1c3 (repository restore hooks, #1518).

From every release before it, a repository keeps its backup hooks and starts
with no restore hooks and the default restore hook settings.
"""

import pytest
from sqlalchemy.orm import Session

from app.database.models import Repository
from tests.migrations import upgrade_paths
from tests.migrations.conftest import DIALECTS, require_releases

REVISION = "d4b8e2f6a1c3"
RELEASES = upgrade_paths.releases_before(REVISION) or ["no-release-tags"]
REPO_ID = 1518
ROWS = {"repositories": [{"id": REPO_ID, "pre_backup_script": "echo hi"}]}


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("release", RELEASES)
def test_repositories_start_without_restore_hooks(release, dialect, upgraded_from):
    require_releases()
    db = upgraded_from(release, dialect=dialect, rows=ROWS)

    with Session(db.engine) as session:
        repo = session.get(Repository, REPO_ID)
        assert repo.pre_backup_script == "echo hi"
        assert repo.pre_restore_script is None
        assert repo.post_restore_script is None
        assert repo.pre_restore_hook_timeout == 300
        assert repo.post_restore_hook_timeout == 300
        assert repo.continue_on_restore_hook_failure is False
