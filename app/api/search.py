"""Universal search: a filename search across every repository the user can
view, grouped by repository (spec 2026-09-16-pro-roadmap-search-space-
source-guard, 6.4). The index tables do not depend on the Borg version, so
Borg 1 and Borg 2 repositories are searched alike."""

from fastapi import APIRouter, Depends, Query
from sqlalchemy import case, func
from sqlalchemy.orm import Session

from app.api.archive_index import (
    TEASER_SEARCH_COUNT_CAP,
    TEASER_SEARCH_ROWS,
    group_search_rows,
    matching_paths,
    path_match_clauses,
    rows_for_paths,
)
from app.core.security import get_current_user
from app.database.database import get_db
from app.database.models import Archive, ArchiveChange, Repository, User
from app.services.operations.followups import history_enabled

router = APIRouter()


def _scoped(query, visible):
    """Only the repositories the user may view; None means all of them."""
    if visible is None:
        return query
    return query.filter(Archive.repository_id.in_(visible))


@router.get("")
def universal_search(
    q: str = Query(min_length=1),
    per_repo: int = Query(default=5, ge=1, le=50),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    from app.api.operations import accessible_repository_ids

    visible = accessible_repository_ids(db, current_user)
    pro = history_enabled(db)  # commits; before the archive rows load

    counts = dict(
        _scoped(
            db.query(
                Archive.repository_id, func.count(func.distinct(ArchiveChange.path))
            )
            .join(Archive, Archive.id == ArchiveChange.archive_id)
            .filter(*path_match_clauses(q)),
            visible,
        )
        .group_by(Archive.repository_id)
        .all()
    )
    states = _scoped(
        db.query(
            Archive.repository_id,
            func.sum(case((Archive.history_state == "indexed", 1), else_=0)),
            func.sum(case((Archive.history_state == "pending", 1), else_=0)),
        ),
        visible,
    ).group_by(Archive.repository_id)
    state_by_repo = {rid: (int(i or 0), int(p or 0)) for rid, i, p in states}

    repos = {
        r.id: r
        for r in db.query(Repository).filter(
            Repository.id.in_(set(counts) | set(state_by_repo))
        )
    }
    matched = sorted(
        (repos[rid] for rid in counts if rid in repos),
        key=lambda r: (-counts[r.id], r.name),
    )

    rows_by_repo = {}
    for repo in matched:
        paths, _ = matching_paths(db, repo, q, per_repo if pro else TEASER_SEARCH_ROWS)
        rows_by_repo[repo.id] = group_search_rows(rows_for_paths(db, repo, paths))
    if not pro:
        # The teaser is the most recently seen rows overall, not per
        # repository: the counts make the case, the rows are the feature.
        keep = sorted(
            (
                (row["last_seen"], rid, i)
                for rid, rows in rows_by_repo.items()
                for i, row in enumerate(rows)
            ),
            reverse=True,
        )[:TEASER_SEARCH_ROWS]
        kept = {(rid, i) for _, rid, i in keep}
        rows_by_repo = {
            rid: [row for i, row in enumerate(rows) if (rid, i) in kept]
            for rid, rows in rows_by_repo.items()
        }

    def capped(rid):
        return counts[rid] > TEASER_SEARCH_COUNT_CAP

    def shown(rid):
        return min(counts[rid], TEASER_SEARCH_COUNT_CAP)

    def ref(repo):
        return {"id": repo.id, "name": repo.name}

    return {
        "query": q,
        "detail_locked": not pro,
        "total_matches": sum(shown(r.id) for r in matched),
        "total_capped": any(capped(r.id) for r in matched),
        "repositories": [
            {
                **ref(r),
                "borg_version": r.borg_version,
                "match_count": shown(r.id),
                "match_count_capped": capped(r.id),
                "results": rows_by_repo[r.id],
            }
            for r in matched
        ],
        "not_indexed": [
            ref(repos[rid])
            for rid, (indexed, _) in sorted(state_by_repo.items())
            if indexed == 0 and rid in repos
        ],
        "indexing": [
            ref(repos[rid])
            for rid, (indexed, pending) in sorted(state_by_repo.items())
            if indexed > 0 and pending > 0 and rid in repos
        ],
    }
