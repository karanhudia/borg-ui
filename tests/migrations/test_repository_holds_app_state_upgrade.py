"""Upgrade test for revision e1b7c3a9d5f4 (repositories.holds_app_state).

From every release before it, the repositories the system plan has used are
marked as holding Borg UI's own state, and no other repository is.
"""

import pytest
from sqlalchemy.orm import Session

from app.database.models import Repository
from tests.migrations import upgrade_paths
from tests.migrations.conftest import DIALECTS, require_releases

REVISION = "e1b7c3a9d5f4"
RELEASES = upgrade_paths.releases_before(REVISION) or ["no-release-tags"]
# The system plan came with v2.4.11.
WITH_SYSTEM_PLAN = [
    release
    for release in RELEASES
    if release.startswith("v")
    and tuple(int(part) for part in release[1:].split(".")[:3]) >= (2, 4, 11)
] or ["no-release-tags"]
PLAIN, SYSTEM, LINKED, WRITTEN = 831, 832, 833, 834
ORPHANED = 837
PLAN, RUN = 835, 836


def _repository(key: int, name: str, system_role: str | None = None) -> dict:
    return {
        "id": key,
        "name": name,
        "path": f"/data/example/{name}",
        "system_role": system_role,
    }


def _backup(key: int, repository_id: int, read_all: bool) -> dict:
    return {
        "id": key,
        "repository_id": repository_id,
        "kind": "backup",
        "category": "backup",
        "status": "completed",
        "run_id": f"run-{key}",
        "params": {"read_all": read_all},
    }


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("release", RELEASES)
def test_ordinary_repositories_are_not_marked(release, dialect, upgraded_from):
    require_releases()
    db = upgraded_from(
        release,
        dialect=dialect,
        rows={"repositories": [_repository(PLAIN, "plain")]},
    )

    with Session(db.engine) as session:
        repo = session.get(Repository, PLAIN)
        assert repo.holds_app_state is False
        assert repo.name == "plain"


@pytest.mark.parametrize("dialect", DIALECTS)
@pytest.mark.parametrize("release", WITH_SYSTEM_PLAN)
def test_repositories_of_the_system_plan_are_marked(release, dialect, upgraded_from):
    require_releases()
    db = upgraded_from(
        release,
        dialect=dialect,
        rows={
            "repositories": [
                _repository(PLAIN, "plain"),
                _repository(SYSTEM, "system", system_role="this_machine"),
                _repository(LINKED, "linked"),
                _repository(WRITTEN, "written"),
                _repository(ORPHANED, "orphaned"),
            ],
            "backup_plans": [
                {"id": PLAN, "name": "This machine", "system_role": "this_machine"}
            ],
            "backup_plan_repositories": [
                {"backup_plan_id": PLAN, "repository_id": LINKED}
            ],
            "backup_plan_runs": [{"id": RUN, "backup_plan_id": PLAN}],
            "backup_plan_run_repositories": [
                {"backup_plan_run_id": RUN, "repository_id": WRITTEN}
            ],
            # The plan that made the first one is deleted.
            "operations": [
                _backup(841, ORPHANED, read_all=True),
                _backup(842, PLAIN, read_all=False),
            ],
        },
    )

    with Session(db.engine) as session:
        marked = {
            key: session.get(Repository, key).holds_app_state
            for key in (PLAIN, SYSTEM, LINKED, WRITTEN, ORPHANED)
        }
    # A link alone sets no flag: while it exists, the link itself counts.
    assert marked == {
        PLAIN: False,
        SYSTEM: True,
        LINKED: False,
        WRITTEN: True,
        ORPHANED: True,
    }
