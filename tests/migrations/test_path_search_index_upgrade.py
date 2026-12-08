"""Upgrade test for revision b6e1c4f9a2d7 (path search index, universal
search phase 1b).

From every release before it, the existing change rows wait for the
background backfill: the state row names them, the index is not ready yet,
and once built a search through the index finds them.
"""

import pytest
from sqlalchemy.orm import Session

from app.database.models import PathSearchIndex
from app.services.path_search_index import build_step, index_serves
from tests.migrations import upgrade_paths
from tests.migrations.conftest import DIALECTS, require_releases

REVISION = "b6e1c4f9a2d7"
RELEASES = upgrade_paths.releases_before(REVISION) or ["no-release-tags"]
CHANGE_ID = 1692
ROWS = {"archive_changes": [{"id": CHANGE_ID, "path": "home/alex/notes-1692.md"}]}


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("release", RELEASES)
def test_existing_changes_wait_for_the_backfill(release, dialect, upgraded_from):
    require_releases()
    db = upgraded_from(release, dialect=dialect, rows=ROWS)

    with Session(db.engine) as session:
        state = session.get(PathSearchIndex, 1)
        assert state.engine == ("pg_trgm" if dialect == "postgresql" else "fts5")
        assert state.target_id >= CHANGE_ID
        assert state.ready is False
        assert not index_serves(session, "notes-1692")

        while not build_step(session):
            pass

        assert index_serves(session, "notes-1692")
