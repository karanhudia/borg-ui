"""Universal search: a filename search across every repository the user can
view, grouped by repository (spec 2026-09-16-pro-roadmap-search-space-
source-guard, 6.4). The index tables do not depend on the Borg version, so
Borg 1 and Borg 2 repositories are searched alike."""

from fastapi import APIRouter, Depends, Query
from sqlalchemy import and_, case, func, or_
from sqlalchemy.orm import Session

from app.api.archive_index import (
    TEASER_SEARCH_COUNT_CAP,
    TEASER_SEARCH_ROWS,
    group_search_rows,
    path_matches,
)
from app.core.security import app_state_repository_ids, get_current_user
from app.database.database import get_db
from app.database.models import Archive, ArchiveChange, Repository, User
from app.services.operations.followups import history_enabled
from app.services.path_search_index import index_serves

router = APIRouter()

# ponytail: one overall budget of matching change rows read per search. A
# term matching millions of rows (`jpg` in a photo repository) stops here and
# reports counts as floors ("500+") and the repositories it never reached as
# not searched; raise it if broad searches undercount
# repositories users care about.
READ_BUDGET = 200_000


def _scoped(query, visible):
    """Only the repositories the user may view; None means all of them."""
    if visible is None:
        return query
    return query.filter(Archive.repository_id.in_(visible))


def _stream_matches(db: Session, q: str, visible, use_index: bool):
    """Every matching change row, in one pass the database can stream (no
    ORDER BY), keeping up to cap + 1 distinct paths per repository. Returns
    {repository_id: {path: [(path, change, archive_id, start, series)]}} and
    whether the read budget ran out. One pass, not one per repository: on a
    large index each pass is a scan, or an index read of every match."""
    cols = (
        Archive.repository_id,
        ArchiveChange.path,
        ArchiveChange.change,
        Archive.id,
        Archive.start,
        Archive.series,
    )
    query = path_matches(db, cols, q, use_index)
    query = _scoped(query, visible)
    keep = TEASER_SEARCH_COUNT_CAP + 1
    found: dict[int, dict[str, list]] = {}
    exhausted = False
    result = db.execute(query.statement, execution_options={"yield_per": 5000})
    try:
        for read, (rid, *row) in enumerate(result, start=1):
            if read > READ_BUDGET:
                exhausted = True
                break
            paths = found.setdefault(rid, {})
            if row[0] in paths:
                paths[row[0]].append(tuple(row))
            elif len(paths) < keep:
                paths[row[0]] = [tuple(row)]
    finally:
        result.close()
    return found, exhausted


def _page_rows(db: Session, pages: dict[int, list[str]]) -> dict[int, list[dict]]:
    """The entries of every repository's page of paths, summed in the
    database: per path, the row count and its first and last rows by
    (start, archive id), so a path changed in 10,000 archives returns two
    rows here, not 10,000 (three when the last change is a removal: the
    newest row before it is the archive a restore reads)."""
    wanted = {(rid, path) for rid, paths in pages.items() for path in paths}
    if not wanted:
        return {rid: [] for rid in pages}
    part = (Archive.repository_id, ArchiveChange.path)
    gone = ArchiveChange.change == "removed"
    ranked = (
        db.query(
            Archive.repository_id.label("rid"),
            ArchiveChange.path.label("path"),
            ArchiveChange.change.label("change"),
            Archive.id.label("aid"),
            Archive.start.label("start"),
            Archive.series.label("series"),
            func.count().over(partition_by=part).label("n"),
            func.row_number()
            .over(partition_by=part, order_by=(Archive.start.asc(), Archive.id.asc()))
            .label("first"),
            func.row_number()
            .over(partition_by=part, order_by=(Archive.start.desc(), Archive.id.desc()))
            .label("last"),
            func.row_number()
            .over(
                partition_by=(*part, gone),
                order_by=(Archive.start.desc(), Archive.id.desc()),
            )
            .label("newest_of_kind"),
        )
        .join(Archive, Archive.id == ArchiveChange.archive_id)
        .filter(
            Archive.repository_id.in_(pages),
            ArchiveChange.change != "summary",
            ArchiveChange.path.in_({path for _, path in wanted}),
        )
        .subquery()
    )
    ends: dict[tuple, dict] = {}
    held = and_(ranked.c.newest_of_kind == 1, ranked.c.change != "removed")
    for row in db.query(ranked).filter(
        or_(ranked.c.first == 1, ranked.c.last == 1, held)
    ):
        key = (row.rid, row.path)
        if key not in wanted:
            continue
        entry = ends.setdefault(
            key, {"path": row.path, "archive_count": row.n, "restore_archive_id": None}
        )
        if row.newest_of_kind == 1 and row.change != "removed":
            entry["restore_archive_id"] = row.aid
        if row.first == 1:
            entry.update(
                first_seen_archive_id=row.aid, first_seen=row.start, series=row.series
            )
        if row.last == 1:
            entry.update(
                last_seen_archive_id=row.aid,
                last_seen=row.start,
                present_in_latest=row.change != "removed",
            )
    return {
        rid: [ends[(rid, path)] for path in paths if (rid, path) in ends]
        for rid, paths in pages.items()
    }


@router.get("")
def universal_search(
    q: str = Query(min_length=1),
    per_repo: int = Query(default=5, ge=1, le=50),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    from app.api.operations import accessible_repository_ids

    visible = accessible_repository_ids(db, current_user)
    if current_user.role != "admin":
        # File listings of archives with Borg UI's own state are for admins.
        hidden = app_state_repository_ids(db)
        if hidden:
            if visible is None:
                visible = {row[0] for row in db.query(Repository.id)}
            visible = set(visible) - hidden
    pro = history_enabled(db)  # commits; before the archive rows load

    use_index = index_serves(db, q)
    found, exhausted = _stream_matches(db, q, visible, use_index)
    counts = {rid: len(paths) for rid, paths in found.items()}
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

    page = per_repo if pro else TEASER_SEARCH_ROWS

    def candidates(rid):
        if pro:
            return sorted(found[rid])
        # The teaser keeps the newest rows overall, so offer each
        # repository's most recently seen paths, not its first ones.
        return sorted(
            found[rid], key=lambda p: max(row[3] for row in found[rid][p]), reverse=True
        )

    pages = {r.id: candidates(r.id)[:page] for r in matched}
    if exhausted:
        # The stream stopped early, so a path's rows may be incomplete:
        # fetch the shown paths' rows exactly, in one query.
        rows_by_repo = _page_rows(db, pages)
    else:
        rows_by_repo = {
            rid: group_search_rows(
                sorted(
                    (row for path in paths for row in found[rid][path]),
                    key=lambda row: (row[0], row[3], row[2]),
                )
            )
            for rid, paths in pages.items()
        }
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
            rid: sorted(
                (row for i, row in enumerate(rows) if (rid, i) in kept),
                key=lambda row: row["last_seen"],
                reverse=True,
            )
            for rid, rows in rows_by_repo.items()
        }

    def capped(rid):
        return exhausted or counts[rid] > TEASER_SEARCH_COUNT_CAP

    def shown(rid):
        return min(counts[rid], TEASER_SEARCH_COUNT_CAP)

    def ref(repo):
        return {"id": repo.id, "name": repo.name}

    return {
        "query": q,
        "detail_locked": not pro,
        "total_matches": sum(shown(r.id) for r in matched),
        "total_capped": any(capped(r.id) for r in matched),
        # Searched, matches or not: the empty state names how many.
        "indexed_repositories": sum(
            1
            for rid, (indexed, _) in state_by_repo.items()
            if indexed > 0 and rid in repos and not (exhausted and rid not in counts)
        ),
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
        # Past the read budget, an indexed repository the read never reached
        # may still match: say so rather than leave it out.
        "not_searched": [
            ref(repos[rid])
            for rid, (indexed, _) in sorted(state_by_repo.items())
            if exhausted and indexed > 0 and rid not in counts and rid in repos
        ],
    }
