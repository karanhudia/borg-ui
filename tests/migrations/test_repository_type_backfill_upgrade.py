"""Upgrade test for revision c1f7a3d9e5b2 (repository type backfill).

The v1 create and import stored an SSH repository as `local`. After the
upgrade a row with an SSH connection is `ssh`; every other row keeps its type.
"""

import pytest
from sqlalchemy.orm import Session

from app.database.models import Repository
from tests.migrations import upgrade_paths
from tests.migrations.conftest import DIALECTS, require_releases

REVISION = "c1f7a3d9e5b2"
RELEASES = upgrade_paths.releases_before(REVISION) or ["no-release-tags"]
CONNECTION = 9500
AGENT_ROW = 9507
SSH = {"connection_id": CONNECTION, "executor_type": "server"}
LOCAL = {"connection_id": None, "executor_type": "server"}
AGENT = {"connection_id": CONNECTION, "executor_type": "agent"}
# id: (columns, stored type, type after the upgrade)
CASES = {
    9501: (SSH, "local", "ssh"),
    9502: (SSH, None, "ssh"),
    9503: (SSH, "ssh", "ssh"),
    9504: (SSH, "sftp", "sftp"),
    9505: (SSH, "rclone", "rclone"),
    9506: (LOCAL, "local", "local"),
    AGENT_ROW: (AGENT, "local", "local"),
}
ROWS = {
    "ssh_connections": [{"id": CONNECTION}],
    "repositories": [
        {"id": id, "repository_type": stored, **columns}
        for id, (columns, stored, _) in CASES.items()
    ],
}


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("release", RELEASES)
def test_only_ssh_rows_stored_as_local_change(release, dialect, upgraded_from):
    require_releases()
    db = upgraded_from(release, dialect=dialect, rows=ROWS)

    expected = {id: after for id, (_, _, after) in CASES.items()}
    with Session(db.engine) as session:
        rows = {id: session.get(Repository, id) for id in CASES}
        if rows[AGENT_ROW].executor_type != "agent":
            # A release from before agent repositories: the row is a server one.
            expected[AGENT_ROW] = "ssh"
        types = {id: row.repository_type for id, row in rows.items()}
    assert types == expected
