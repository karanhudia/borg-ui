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
    path_match_clauses,
)
from app.core.security import get_current_user
from app.database.database import get_db
from app.database.models import Archive, ArchiveChange, Repository, User
from app.services.operations.followups import history_enabled
from app.services.path_search_index import fts_table, index_serves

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
    if use_index and db.get_bind().dialect.name == "sqlite":
        # Driven from the FTS5 table, so matches stream out of the index
        # instead of a subquery that collects every id first.
        fts = fts_table()
        query = (
            db.query(*cols)
            .select_from(fts)
            .join(ArchiveChange, ArchiveChange.id == fts.c.rowid)
            .join(Archive, Archive.id == ArchiveChange.archive_id)
            .filter(
                fts.c.path.like(f"%{q.lower()}%"), ArchiveChange.change != "summary"
            )
        )
    else:
        query = (
            db.query(*cols)
            .select_from(ArchiveChange)
            .join(Archive, Archive.id == ArchiveChange.archive_id)
            .filter(*path_match_clauses(q, db, use_index))
        )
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
    database: a path changed in 10,000 archives costs one row here, not
    10,000. Two queries: count and first/last time per path, then the rows
    at those times, for the archive ids, series and last change."""
    wanted = {(rid, path) for rid, paths in pages.items() for path in paths}
    if not wanted:
        return {rid: [] for rid in pages}

    def scoped(query):
        return query.join(Archive, Archive.id == ArchiveChange.archive_id).filter(
            Archive.repository_id.in_(pages),
            ArchiveChange.change != "summary",
            ArchiveChange.path.in_({path for _, path in wanted}),
        )

    spans = {
        (rid, path): (count, first, last)
        for rid, path, count, first, last in scoped(
            db.query(
                Archive.repository_id,
                ArchiveChange.path,
                func.count(),
                func.min(Archive.start),
                func.max(Archive.start),
            )
        ).group_by(Archive.repository_id, ArchiveChange.path)
        if (rid, path) in wanted
    }
    times = {t for _, first, last in spans.values() for t in (first, last)}
    ends: dict[tuple, list] = {}
    for rid, path, change, aid, start, series in scoped(
        db.query(
            Archive.repository_id,
            ArchiveChange.path,
            ArchiveChange.change,
            Archive.id,
            Archive.start,
            Archive.series,
        )
    ).filter(Archive.start.in_(times)):
        span = spans.get((rid, path))
        if span and start in (span[1], span[2]):
            ends.setdefault((rid, path), []).append((start, aid, change, series))

    by_repo: dict[int, list[dict]] = {rid: [] for rid in pages}
    for rid, paths in pages.items():
        for path in paths:
            if (rid, path) not in spans:
                continue
            count = spans[(rid, path)][0]
            first, last = min(ends[(rid, path)]), max(ends[(rid, path)])
            by_repo[rid].append(
                {
                    "path": path,
                    "first_seen_archive_id": first[1],
                    "first_seen": first[0],
                    "last_seen_archive_id": last[1],
                    "last_seen": last[0],
                    "archive_count": count,
                    "series": first[3],
                    "present_in_latest": last[2] != "removed",
                }
            )
    return by_repo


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
