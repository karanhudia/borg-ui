"""Time GET /api/search on a synthetic archive index (spec 2026-09-16-pro-
roadmap-search-space-source-guard, 6.4 step 8).

Builds a throwaway database, never the app's own:

    python scripts/bench_universal_search.py
    python scripts/bench_universal_search.py --database-url postgresql://u:p@localhost:5433/bench

Prints p50 and p95 per search term. Paths are generated, not real.
"""

import argparse
import atexit
import os
import shutil
import statistics
import sys
import tempfile
import time
from datetime import datetime, timedelta
from types import SimpleNamespace


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--database-url")
    parser.add_argument("--repos", type=int, default=10)
    parser.add_argument("--archives", type=int, default=30)
    parser.add_argument("--rows", type=int, default=2_000_000)
    parser.add_argument("--runs", type=int, default=20)
    parser.add_argument(
        "--no-index", action="store_true", help="time without the trigram index"
    )
    parser.add_argument(
        "--wipe-database",
        action="store_true",
        help="allow dropping schema public of the PostgreSQL --database-url",
    )
    args = parser.parse_args()
    if (
        args.database_url
        and args.database_url.startswith("postgresql")
        and not args.wipe_database
    ):
        parser.error(
            "the benchmark drops schema public; use a throwaway database and pass --wipe-database"
        )

    tmp = tempfile.mkdtemp(prefix="bench-search-")
    atexit.register(shutil.rmtree, tmp, True)  # the SQLite index runs to gigabytes
    # Set before any app import: the app reads its database at import time.
    os.environ["DATA_DIR"] = tmp
    os.environ["DATABASE_URL"] = args.database_url or f"sqlite:///{tmp}/bench.db"
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

    from sqlalchemy import text

    from app.api.search import universal_search
    from app.database.database import SessionLocal, engine
    from app.database.db_upgrade import _upgrade_to_head
    from app.database.models import (
        Archive,
        ArchiveChange,
        LicensingState,
        PathSearchIndex,
        Repository,
    )
    from app.services import path_search_index

    if engine.dialect.name == "postgresql":
        with engine.begin() as conn:
            conn.execute(text("DROP SCHEMA public CASCADE"))
            conn.execute(text("CREATE SCHEMA public"))
    # The real migrations, so the trigram index objects and triggers exist.
    _upgrade_to_head(os.environ["DATABASE_URL"])
    db = SessionLocal()
    db.add(LicensingState(instance_id="bench", plan="pro", status="active"))
    archive_ids = []
    for r in range(args.repos):
        repo = Repository(name=f"repo-{r}", path=f"/bench/repo-{r}", encryption="none")
        db.add(repo)
        db.flush()
        for a in range(args.archives):
            archive = Archive(
                repository_id=repo.id,
                borg_id=f"r{r}-a{a}",
                name=f"r{r}-a{a}",
                series="daily",
                start=datetime(2026, 1, 1) + timedelta(days=a),
                history_state="indexed",
            )
            db.add(archive)
            db.flush()
            archive_ids.append(archive.id)
    db.commit()

    started = time.monotonic()
    per_archive = args.rows // len(archive_ids)
    table = ArchiveChange.__table__
    batch = []
    with engine.begin() as conn:
        for n, archive_id in enumerate(archive_ids):
            for k in range(per_archive):
                batch.append(
                    {
                        "archive_id": archive_id,
                        "path": f"home/alex/docs/p{n % 7}/{k % 40}/file-{n}-{k}.txt",
                        "change": "added" if k % 3 else "modified",
                        "mode_changed": False,
                        "owner_changed": False,
                    }
                )
                if len(batch) >= 50_000:
                    conn.execute(table.insert(), batch)
                    batch = []
        batch.append(
            {
                "archive_id": archive_ids[-1],
                "path": "home/alex/docs/quarterly-report-unique.txt",
                "change": "added",
                "mode_changed": False,
                "owner_changed": False,
            }
        )
        conn.execute(table.insert(), batch)
    print(
        f"{args.rows:,} rows across {args.repos} repositories inserted in "
        f"{time.monotonic() - started:.0f}s ({engine.dialect.name}; on SQLite"
        " this includes the FTS triggers)"
    )

    state = db.get(PathSearchIndex, 1)
    if args.no_index:
        state.ready = False
        db.commit()
    else:
        if engine.dialect.name == "sqlite":
            # Time the upgrade path: an existing table filled in batches.
            fts = path_search_index.FTS_TABLE
            db.execute(text(f"INSERT INTO {fts}({fts}) VALUES ('delete-all')"))
            state.backfill_to = 0
            state.target_id = db.execute(
                text("SELECT MAX(id) FROM archive_changes")
            ).scalar()
            state.ready = False
            db.commit()
        started = time.monotonic()
        steps = 0
        while not path_search_index.build_step(db):
            steps += 1
        if engine.dialect.name == "postgresql":
            with engine.begin() as conn:
                conn.execute(text("ANALYZE archive_changes"))
        print(f"index built in {time.monotonic() - started:.0f}s ({steps} steps)")

    admin = SimpleNamespace(role="admin", id=0)
    for term in ("file-1", "txt", "quarterly-report-unique"):
        times = []
        for _ in range(args.runs):
            t = time.monotonic()
            universal_search(q=term, per_repo=5, current_user=admin, db=db)
            times.append(time.monotonic() - t)
            db.rollback()
        times.sort()
        p95 = times[max(0, int(len(times) * 0.95) - 1)]
        print(f"{term!r}: p50 {statistics.median(times):.3f}s  p95 {p95:.3f}s")
    db.close()


if __name__ == "__main__":
    main()
