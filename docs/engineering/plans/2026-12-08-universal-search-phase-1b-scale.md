# Universal search phase 1b (scale) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Filename search stays fast on indexes of tens of millions of rows: a trigram index on `archive_changes.path` (PostgreSQL `pg_trgm`, SQLite FTS5 trigram) built in the background without blocking writers, and match counting that stops at 500+ per repository.

**Architecture:** A migration creates what is cheap (the FTS5 table and its triggers, the `pg_trgm` extension, a one-row state table) and never fails the upgrade when the platform lacks support. A startup background task fills the index in short batches (SQLite) or builds it concurrently (PostgreSQL) and marks it ready. Search asks one function whether the index may serve a term and, if so, filters through it; otherwise it keeps the LIKE scan. Per repository, matches are streamed and reading stops at the cap.

**Tech Stack:** FastAPI, SQLAlchemy, Alembic, SQLite FTS5 (`tokenize='trigram'`, SQLite 3.34+, app image 3.46.1), PostgreSQL `pg_trgm` GIN, pytest.

**Spec:** `docs/engineering/specs/2026-09-16-pro-roadmap-search-space-source-guard.md`, section 6.4a (and 6.4 for the response shape). Phase 1 plan: `docs/engineering/plans/2026-12-08-universal-search-phase-1-backend.md`.

## Global Constraints

- Same branch `feat/universal-search-phase-1`, worktree `../borg-ui-universal-search`. TDD throughout. Venv: `.venv/bin/python` in the worktree.
- Rebase on a freshly fetched `origin/main` before writing the migration, then recompute the alembic head (memory rule; `origin/main` moved after this branch was cut). Head before the rebase: `d4b8e2f6a1c3`.
- The upgrade must never fail or block for minutes because of this feature: no index build inside the migration, no `CREATE EXTENSION` failure propagating.
- No B-tree index on `archive_changes.path` (see the comment at `app/database/models.py:1543`); GIN trigram and FTS5 do not have that entry limit.
- The response shape of `GET /api/search` and `GET /api/repositories/{id}/search` does not change; every existing test in `tests/unit/test_api_search.py`, `tests/unit/test_api_archive_index.py` and `tests/unit/mcp` stays green.
- Count cap: read at most `TEASER_SEARCH_COUNT_CAP + 1` (501) distinct paths per repository; show `500` with `match_count_capped: true`.
- No `borg_version` branching; dialect branching is allowed only in the new service module and the migration.
- No real paths in fixtures, no em dashes.
- Target (6.4a), re-measured in Task 4 at 10M rows on both databases: p95 under 1 s for a specific term, under 2 s for a common term.

## Review Focus

1. A row deleted through `ON DELETE CASCADE` from `archives` (archive deleted, history merge) must leave the FTS index, or stale rowids could point at reused ids (Task 2 test `test_cascade_delete_leaves_fts`).
2. A term with `%`, `_` or `\` must still match literally when the index is ready; on SQLite the FTS `LIKE ... ESCAPE` path silently degrades to a full scan, so such terms take the plain path by design (Task 3 test `test_escape_terms_bypass_index`).
3. Terms shorter than 3 characters return the same results whether or not the index is ready (Task 3 test `test_short_terms_bypass_index`).
4. Search while the backfill is half done must not miss rows: until `ready`, the index is not used at all (Task 3 test `test_index_unused_until_ready`).
5. A PostgreSQL where `CREATE EXTENSION pg_trgm` is refused upgrades cleanly and search works by LIKE (Task 1 test `test_migration_survives_missing_trigram_support`, simulated on SQLite by making the FTS5 create fail; the PostgreSQL case under `BORG_TEST_POSTGRES_URL`).

---

### Task 1: Migration and state table

**Files:**
- Create: `app/database/alembic/versions/<new_rev>_add_archive_change_path_search_index.py` (down_revision = head after the rebase)
- Modify: `app/database/models.py` (model `PathSearchIndex`, table `path_search_index`)
- Test: create `tests/unit/test_path_search_index_migration.py` (pattern: `tests/unit/test_archive_change_path_index_migration.py`, its `_migrate` helper and `BORG_TEST_POSTGRES_URL` skip)

**Interfaces:**
- Produces:
  - Table `path_search_index`, one row `id=1`: `engine` String(16) not null (`"fts5"`, `"pg_trgm"` or `"none"`), `backfill_to` BigInteger null (SQLite: highest `archive_changes.id` already indexed; starts at 0), `target_id` BigInteger null (SQLite: `max(archive_changes.id)` at migration time; rows above it arrive through the triggers), `ready` Boolean not null default false, `ready_at` DateTime null.
  - SQLite objects: virtual table `archive_changes_path_fts` (`fts5(path, content='archive_changes', content_rowid='id', tokenize='trigram')`) and triggers `archive_changes_path_fts_ai`, `_ad`, `_au` (the standard external-content trio from the SQLite FTS5 docs: insert new rowid; on delete insert the `'delete'` command row; on update both). If the table has no rows, `ready=true` at once.
  - PostgreSQL: `CREATE EXTENSION IF NOT EXISTS pg_trgm` inside a savepoint; on failure `engine="none"`, log a warning naming the missing privilege. The GIN index is not created here (Task 2).
  - Downgrade drops the triggers, the FTS table, the PostgreSQL index `ix_archive_changes_path_trgm` if present, and the state table. It does not drop the extension.

- [ ] **Step 1: Rebase and find the head.** `git fetch origin main && git rebase origin/main`, then `DATA_DIR=<scratchpad> .venv/bin/python -c` with `ScriptDirectory.get_heads()` as in the phase 1 session. Expected: one head; use it as `down_revision`.
- [ ] **Step 2: Write the failing tests:**
  - `test_upgrade_creates_fts_and_state` (SQLite, temp file DB): seed 3 `archive_changes` rows at the previous revision, upgrade. Assert the FTS table and the three triggers exist (`sqlite_master`), the state row is `engine="fts5"`, `backfill_to=0`, `target_id` = the max id, `ready is False`.
  - `test_upgrade_on_empty_table_is_ready`: no rows. Assert `ready is True`.
  - `test_downgrade_removes_everything`: upgrade then downgrade to the previous revision. Assert no FTS table, triggers or state table.
  - `test_migration_survives_missing_trigram_support`: monkeypatch the migration's FTS create helper to raise `sqlite3.OperationalError("no such tokenizer: trigram")`. Assert the upgrade succeeds and `engine == "none"`.
  - `@requires_postgres test_postgres_upgrade_enables_pg_trgm`: assert `pg_extension` has `pg_trgm` and the state row is `engine="pg_trgm"`, `ready is False`.
- [ ] **Step 3: Run** `.venv/bin/python -m pytest tests/unit/test_path_search_index_migration.py -q`. Expected: FAIL (revision missing).
- [ ] **Step 4: Implement** the migration (one private helper per dialect, the FTS create in its own function so the test can patch it) and the model.
- [ ] **Step 5: Run** the migration tests and `tests/unit/test_archive_change_path_index_migration.py`. Expected: pass (PostgreSQL ones skipped without the env var).
- [ ] **Step 6: Commit.** `git commit -m "feat(search): add the path search index migration"`

### Task 2: Keeping the index in step and building it in the background

**Files:**
- Create: `app/services/path_search_index.py`
- Modify: `app/main.py` (startup: `task7 = asyncio.create_task(start_path_search_index())`, appended to `app.state.background_tasks`, after the job history retention task, same logging style)
- Test: create `tests/unit/test_path_search_index.py`

**Interfaces:**
- Consumes: Task 1's table, FTS objects and state row.
- Produces:
  - `index_state(db) -> PathSearchIndex | None`
  - `build_step(db, batch: int = 50_000) -> bool`: one unit of work, returns True when the index is ready. SQLite `fts5`: `INSERT INTO archive_changes_path_fts(rowid, path) SELECT id, path FROM archive_changes WHERE id > :from AND id <= :to ORDER BY id LIMIT :batch` with `to = target_id`, advance `backfill_to`, commit; ready when `backfill_to >= target_id`. PostgreSQL `pg_trgm`: on an AUTOCOMMIT connection, `CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_archive_changes_path_trgm ON archive_changes USING gin (lower(path) gin_trgm_ops)`; if an invalid index of that name exists (`pg_index.indisvalid = false`, an interrupted build), drop it concurrently first; ready when valid. `none` or already ready: returns True without work.
  - `async start_path_search_index(initial_delay_seconds: float = 60.0, pause_seconds: float = 0.5) -> None`: after the delay, runs `build_step` in `asyncio.to_thread` with its own session until it returns True, sleeping `pause_seconds` between steps so backups and history indexing get the write lock; logs start, progress every 10 steps (`backfill_to` of `target_id`) and readiness; never dies on an exception (log and retry after 60 s), like `start_job_history_retention`.

- [ ] **Step 1: Write the failing tests.** `test_db` is built with `Base.metadata.create_all` (`tests/fixtures/api.py`), not alembic, so it has the state table but no FTS objects: a fixture in this file calls `create_sqlite_objects(connection)` (exported by `path_search_index.py` and also called by the migration, so both build the same objects) and inserts the state row:
  - `test_trigger_indexes_new_rows`: insert an `ArchiveChange` with path `docs/report-x.pdf`. Assert `SELECT rowid FROM archive_changes_path_fts WHERE path LIKE '%report-x%'` returns its id.
  - `test_trigger_removes_deleted_rows`: delete the row. Assert the FTS query returns nothing.
  - `test_cascade_delete_leaves_fts`: delete the parent `Archive` (with `PRAGMA foreign_keys=ON`, as the app runs). Assert the FTS query returns nothing.
  - `test_build_step_backfills_in_batches`: 5 rows inserted before the FTS objects exist, state `target_id=5, backfill_to=0`. `build_step(db, batch=2)` three times. Assert the first two return False, the third True, all 5 rows are found through the FTS table, and `ready_at` is set.
  - `test_build_step_none_engine_is_noop`: state `engine="none"`. Assert `build_step` returns True and nothing is written.
  - `@requires_postgres test_postgres_build_creates_valid_gin_index`: after `build_step`, `pg_index.indisvalid` is true for `ix_archive_changes_path_trgm` and `EXPLAIN SELECT ... WHERE lower(path) LIKE '%report%'` mentions it (after `ANALYZE`). Also insert a 4,096-character random path (as `LONG_PATH` in the path index migration test) and assert the insert succeeds.
- [ ] **Step 2: Run** `.venv/bin/python -m pytest tests/unit/test_path_search_index.py -q`. Expected: FAIL (module missing).
- [ ] **Step 3: Implement** the module and the startup registration.
- [ ] **Step 4: Run** the module tests, the migration tests and `tests/unit/test_api_archive_index.py`. Expected: pass.
- [ ] **Step 5: Commit.** `git commit -m "feat(search): build the path search index in the background"`

### Task 3: Search through the index, with bounded counts

**Files:**
- Modify: `app/api/archive_index.py` (`path_match_clauses`, `matching_paths`, `search_match_count` callers), `app/api/search.py`, `app/services/path_search_index.py`
- Test: `tests/unit/test_api_search.py`, `tests/unit/test_path_search_index.py`

**Interfaces:**
- Consumes: `index_state` (Task 2).
- Produces:
  - `index_serves(db, q: str) -> bool` in `path_search_index.py`: True only when the state is `ready`, `len(q) >= 3`, and, for `fts5`, `q` contains none of `%`, `_`, `\`.
  - `path_match_clauses(q: str, db: Session | None = None, use_index: bool = False) -> tuple` in `archive_index.py`: unchanged when `use_index` is False (then `db` is unused). When True on SQLite, the LIKE clause becomes `ArchiveChange.id.in_(select(rowid) from archive_changes_path_fts where path LIKE :pattern)` (no ESCAPE, since `index_serves` excluded those characters); on PostgreSQL the clause is unchanged (the GIN index serves `lower(path) LIKE` itself). The dialect is read from `db.get_bind().dialect.name`.
  - Both search routes compute `use_index = index_serves(db, q)` once per request and pass it through `matching_paths` and `search_match_count` (add a keyword `use_index: bool = False` to both).
  - `repo_matches(db, repository_id: int, q: str, use_index: bool, cap: int) -> list[str]` in `search.py`: streams `ArchiveChange.path` for that repository (`.execution_options(yield_per=1000)`), collects distinct paths in a set, stops at `cap + 1`, returns them sorted. `universal_search` calls it once per visible repository that has matching archives, with `cap=TEASER_SEARCH_COUNT_CAP` (read from the module global, so the existing cap test still patches it), takes `count = len(found)` capped for display, and the first `per_repo` (or `TEASER_SEARCH_ROWS`) for the page. Change rows for all pages come from one query (the `_page_rows` helper shape from the reverted rework, recorded in the ledger: one select over `Archive.repository_id.in_(pages)` and `path.in_(all page paths)`, ordered by repository, path, start, id, then filtered to the wanted pairs and grouped with `group_search_rows`). The grouped count query from phase 1 is removed; repositories to visit come from the index-state query (repositories with at least one archive).

- [ ] **Step 1: Write the failing tests:**
  - `test_index_unused_until_ready`: FTS objects present, state `ready=False`, a row inserted only into `archive_changes` before the triggers existed. Assert `GET /api/search?q=<its name>` finds it (served by LIKE).
  - `test_results_identical_with_index`: the `test_groups_by_repository` data, run once with `ready=False` and once after `build_step` to ready. Assert the two response bodies are equal.
  - `test_index_used_when_ready`: ready state; listen to `before_cursor_execute` (as in the ledger's reverted test). Assert a statement containing `archive_changes_path_fts` ran.
  - `test_short_terms_bypass_index` and `test_escape_terms_bypass_index`: ready state; `q="ab"` and `q="a%b"`. Assert no statement touched `archive_changes_path_fts` and results match the LIKE results (`a%b.txt` only for the second).
  - `test_count_stops_reading_at_cap`: monkeypatch `TEASER_SEARCH_COUNT_CAP` to 2, 50 matching paths in one repository. Assert `match_count == 2`, `match_count_capped is True`, and (spy on the streamed rows through a wrapper on `repo_matches`' query, or count fetched rows with the cursor event) fewer than 50 paths were read.
  - `test_per_repo_route_uses_index_when_ready`: `GET /api/repositories/{id}/search` with a ready index runs a statement on `archive_changes_path_fts` and returns the same body as without.
- [ ] **Step 2: Run** `.venv/bin/python -m pytest tests/unit/test_api_search.py tests/unit/test_path_search_index.py -q`. Expected: the new tests FAIL, the old ones pass.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `tests/unit/test_api_search.py tests/unit/test_api_archive_index.py tests/unit/test_path_search_index.py tests/unit/mcp -q`. Expected: all pass.
- [ ] **Step 5: Commit.** `git commit -m "feat(search): use the trigram index and stop counting at 500+"`

### Task 4: Benchmark the indexed search

**Files:**
- Modify: `scripts/bench_universal_search.py`

- [ ] **Step 1:** Create the schema through alembic (`app.database.db_upgrade`) instead of `create_all`, so the FTS objects and triggers exist; insert rows; then run `build_step` until ready, printing the build time; then time. Also print the insert time with triggers on SQLite, compared with the phase 1 run (4 s for 2M rows without triggers), as the write cost the history indexer now pays.
- [ ] **Step 2: Run** on SQLite at 2M and 10M rows, and on a throwaway `postgres:16` container (`docker run --rm -p 127.0.0.1:55433:5432 ...`, removed afterwards) at 2M and 10M. Terms: `file-1` (common), `quarterly-report-unique` (rare), `jpg`-like 3-letter common term `txt`.
- [ ] **Step 3: Judge against the target.** Met: record the table in 6.4a under the existing one. Missed: record it, rule in the ledger, and stop at G5 only if a specific term misses (the common-term target is the one the cap exists for; if it misses by under 2x, record and continue).
- [ ] **Step 4: Commit.** `git commit -m "test(search): time the indexed search"`

### Task 5: Close phase 1 and 1b

- [ ] **Step 1:** `.venv/bin/python -m pytest tests/unit -q -n 4` (known local-only failures: the 14 OIDC tests from a `.env`; none expected in the worktree). Expected: no new failures. `ruff check` and `ruff format --check` on touched files.
- [ ] **Step 2:** If `BORG_TEST_POSTGRES_URL` can be pointed at a throwaway container, run the PostgreSQL-marked tests once and record it.
- [ ] **Step 3:** Update 6.9 (phase 1 done pending review, 1b row: plan file, commits, timings, deviations) and commit.
- [ ] **Step 4:** Final whole-branch review per `superpowers:executing-plans` (phase 1 and 1b together), against 6.2 to 6.6, 6.4a and Appendix B.
