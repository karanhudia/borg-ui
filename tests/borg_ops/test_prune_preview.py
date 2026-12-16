"""The prune preview on both Borg majors: what Borg's dry run says about every
archive reaches the answer, and nothing is removed.

The case is named `<major>-prune-preview`, e.g. `borg1-prune-preview`.
"""

from __future__ import annotations

from tests.borg_ops.drivers import KEEP_ONE
from tests.borg_ops.scenarios import assert_backups_marked, make_archives, when_free

CASE_AXES = {"course": ("prune-preview",)}


def test_prune_preview(driver, api, make_repo, course):
    repo = make_repo()
    newest = make_archives(driver, api, repo, 3)
    archives = driver.list_archives(repo)

    preview = when_free(lambda: api.prune_preview(repo.id, KEEP_ONE))

    verdicts = sorted(
        (a[driver.preview_ref], a["verdict"]) for a in preview["archives"]
    )
    # one per day: of archives made today, the newest stays
    assert verdicts == sorted(
        (a.ref, "kept" if a.ref == newest else "deleted") for a in archives
    )
    assert driver.list_archives(repo) == archives
    assert_backups_marked(driver, api, repo, removed=[])
