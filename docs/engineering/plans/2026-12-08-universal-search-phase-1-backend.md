# Universal search phase 1 (backend) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `GET /api/search?q=&per_repo=` searches the archive index of every repository the user can view, grouped by repository, with Community cut to the teaser; the MCP `search_files` tool can search all repositories.

**Architecture:** A new router `app/api/search.py` reuses the per-repository search helpers in `app/api/archive_index.py`, which this plan generalises without changing the per-repository route's behaviour. Visibility comes from `accessible_repository_ids`. One grouped query counts matches per repository, then each repository with matches loads its page of paths through the existing helpers.

**Tech Stack:** FastAPI, SQLAlchemy, pytest (SQLite in unit tests), PostgreSQL for the timing run.

**Spec:** `docs/engineering/specs/2026-09-16-pro-roadmap-search-space-source-guard.md`, section 6 (6.4 is this phase). Background: `docs/engineering/specs/2026-12-08-universal-search-handoff.md`.

## Global Constraints

- Branch `feat/universal-search-phase-1` in worktree `../borg-ui-universal-search`, from `main`. TDD throughout.
- No edits to `app/api/v2/*` and no `borg_version` branching anywhere. Borg 2 repositories are included because the index tables are version-agnostic.
- Gate with `history_enabled(db)` (feature key `archive_history`), exactly as `search_paths` does. No new feature key. Restore is never gated.
- Reuse `TEASER_SEARCH_ROWS = 3` and `TEASER_SEARCH_COUNT_CAP = 500` from `app/api/archive_index.py`; do not redefine them.
- Only repositories the user can view appear in any list or count.
- New backend error keys, if any, need `scripts/extract_backend_strings.py` rerun.
- No real paths in fixtures (example paths only), no em dashes in comments or copy.
- Do not bump versions. Run `ruff check` and `ruff format` on touched files by hand; push with `--no-verify` only if no frontend file changed (worktree hooks lack node_modules).

## Review Focus

1. A viewer with a grant on one repository must never see another repository's name or count, in `repositories`, `not_indexed` or `indexing` (Task 2 test `test_hidden_repository_never_appears`).
2. A query containing `%`, `_` or `\` matches literally, not as a wildcard (Task 2 test `test_like_wildcards_match_literally`).
3. A repository with archives but none indexed is listed as not indexed even when the query matches nothing anywhere, so "no results" is never silent (Task 2 test `test_not_indexed_listed_without_matches`).
4. A repository with zero archives is in neither `not_indexed` nor `indexing` (Task 2 test `test_empty_repository_is_not_reported`).
5. Community never receives more than 3 rows in total, however many repositories match (Task 2 test `test_community_gets_three_rows_overall`).

---

### Task 1: Generalise the per-repository search helpers

**Files:**
- Modify: `app/api/archive_index.py` (`_search_filter` ~1117, `search_paths` ~1185)
- Test: `tests/unit/test_api_archive_index.py` (existing search tests must stay green)

**Interfaces:**
- Produces:
  - `search_pattern(q: str) -> str`: the lowercased, escaped `%q%` pattern (the body `_search_filter` has today).
  - `path_match_clauses(q: str) -> tuple`: `(ArchiveChange.change != "summary", func.lower(ArchiveChange.path).like(search_pattern(q), escape="\\"))`. `_search_filter` becomes `(Archive.repository_id == repository.id, *path_match_clauses(q))`.
  - `group_search_rows(rows) -> list[dict]`: the grouping loop now inside `search_paths`, taking `rows_for_paths` output and returning the per-path dicts with `present_in_latest` set, `last_change` removed, in the order paths were first seen in `rows` (which is `matching_paths` order).

- [ ] **Step 1: Run the existing search tests to record the baseline.**
  Run: `pytest tests/unit/test_api_archive_index.py -k search -q`. Expected: all pass.
- [ ] **Step 2: Extract the three helpers** and make `search_paths` call `group_search_rows(rows)`. Behaviour is unchanged, so no new test; the existing ones are the check.
- [ ] **Step 3: Run** `pytest tests/unit/test_api_archive_index.py -q`. Expected: all pass.
- [ ] **Step 4: Commit.** `git commit -m "refactor(search): share the archive search helpers"`

### Task 2: `GET /api/search`

**Files:**
- Create: `app/api/search.py`
- Modify: `app/main.py` (import with the other routers; `app.include_router(search.router, prefix="/api/search", tags=["Search"])`)
- Test: create `tests/unit/test_api_search.py` (copy the `_repo`, `_archive`, `_change`, `_pro` helpers' shape from `tests/unit/test_api_archive_index.py:19-100,1428`; do not import private helpers across test modules)

**Interfaces:**
- Consumes: Task 1 helpers; `matching_paths`, `rows_for_paths`, `TEASER_SEARCH_ROWS`, `TEASER_SEARCH_COUNT_CAP` from `app/api/archive_index.py`; `history_enabled` from `app/services/operations/followups.py`; `accessible_repository_ids(db, user) -> Optional[set]` from `app/api/operations.py` (import it lazily inside the handler, as `app/api/dashboard.py:673` does, if a top-level import cycles).
- Produces: route `GET /api/search` with `q: str = Query(min_length=1)`, `per_repo: int = Query(default=5, ge=1, le=50)`, response:
  ```
  {query, detail_locked, total_matches, total_capped,
   repositories: [{id, name, borg_version, match_count, match_count_capped, results: [...]}],
   not_indexed: [{id, name}], indexing: [{id, name}]}
  ```
  `results` entries have exactly the keys `GET /api/repositories/{id}/search` results have.

Algorithm (the parts the tests do not pin):
1. `visible = accessible_repository_ids(db, user)`; `None` means no repository filter.
2. Counts: one query, `ArchiveChange` joined to `Archive`, `*path_match_clauses(q)`, repository filter, `GROUP BY Archive.repository_id`, selecting `count(distinct ArchiveChange.path)`. `match_count = min(n, TEASER_SEARCH_COUNT_CAP)`, `match_count_capped = n > TEASER_SEARCH_COUNT_CAP`. `total_matches` is the sum of the shown counts, `total_capped` true if any repository is capped.
3. Index state: one query on `Archive` with the repository filter, grouped by `repository_id`, counting `history_state == "indexed"` and `history_state == "pending"`. `indexed == 0` (and at least one archive) means `not_indexed`; `indexed > 0 and pending > 0` means `indexing`. Repositories with no archives never appear there.
4. Rows: for each repository with matches, ordered by match count descending (ties by name): Pro takes `matching_paths(db, repo, q, per_repo)` then `group_search_rows(rows_for_paths(...))`. Community takes `matching_paths(db, repo, q, TEASER_SEARCH_ROWS)` per repository, groups them, sorts all rows by `last_seen` descending and keeps 3 overall; each repository's `results` holds only its rows among those 3.
5. `history_enabled(db)` is called before the archive rows load (it commits), as in `search_paths`.

- [ ] **Step 1: Write the failing tests** in `tests/unit/test_api_search.py`, all with `@pytest.mark.unit`:
  - `test_groups_by_repository`: Pro, repos `kitchen` (2 matching paths) and `garage` (1), `GET /api/search?q=invoice` as admin. Assert `[r["name"] for r in body["repositories"]] == ["kitchen", "garage"]`, `kitchen` `match_count == 2`, `total_matches == 3`, `detail_locked is False`, and a result's keys equal those of `GET /api/repositories/{id}/search` for the same path.
  - `test_per_repo_limits_rows_not_counts`: 7 matching paths in one repo, `per_repo=5`. Assert 5 results and `match_count == 7`.
  - `test_count_is_capped`: monkeypatch `app.api.search.TEASER_SEARCH_COUNT_CAP` to 2 (import the constant into `search.py` by name so this works), 3 matching paths. Assert `match_count == 2`, `match_count_capped is True`, `total_capped is True`.
  - `test_not_indexed_listed_without_matches`: repo with only `state="pending"` archives, query matches nothing. Assert `repositories == []` and `not_indexed == [{"id": repo.id, "name": repo.name}]`.
  - `test_indexing_listed`: one `indexed` and one `pending` archive. Assert it is in `indexing`, not in `not_indexed`.
  - `test_empty_repository_is_not_reported`: repo with no archives. Assert absent from all three lists.
  - `test_hidden_repository_never_appears`: `mine` (viewer grant for `test_user` via `UserRepositoryPermission`, pattern at `tests/unit/test_api_operations.py:686-700`) and `hidden` (no grant), both with a matching path and a pending-only third repo `hidden2` without grant. Request with `auth_headers`. Assert only `mine` appears anywhere in the body (check names across all three lists) and `total_matches` counts only `mine`.
  - `test_admin_sees_every_repository`: same data, `admin_headers`. Assert all repositories with matches appear.
  - `test_borg2_repository_included`: one repo with `borg_version=2`, one with 1, both matching. Assert both appear with their `borg_version`.
  - `test_like_wildcards_match_literally`: paths `a%b.txt`, `axb.txt`, `a_c.txt`, `abc.txt`. Assert `q=a%b` returns only `a%b.txt` and `q=a_c` returns only `a_c.txt`.
  - `test_community_gets_three_rows_overall`: Community (no `_pro`), three repos with 2 matching paths each, archives on different days. Assert `detail_locked is True`, the total number of results across repositories is 3, they are the 3 most recently seen, and every repository still has its `match_count == 2`.
  - `test_query_required`: `GET /api/search?q=` returns 422.
- [ ] **Step 2: Run** `pytest tests/unit/test_api_search.py -q`. Expected: FAIL (404, route missing).
- [ ] **Step 3: Implement `universal_search(q, per_repo, current_user, db) -> dict`** in `app/api/search.py` per the algorithm above, and mount the router.
- [ ] **Step 4: Run** `pytest tests/unit/test_api_search.py tests/unit/test_api_archive_index.py -q`. Expected: all pass.
- [ ] **Step 5: Commit.** `git commit -m "feat(search): search every visible repository in one request"`

### Task 3: MCP `search_files` across all repositories

**Files:**
- Modify: `app/mcp/tools/archives.py` (`SearchArgs`, `search_files`, ~287-345)
- Test: `tests/unit/mcp/test_tools_archives.py`; `tests/unit/mcp/test_contract.py` must stay green

**Interfaces:**
- Consumes: `GET /api/search` from Task 2.
- Produces: `SearchArgs.repository: Optional[str]` (default `None`, description "Repository name or id. Leave out to search every repository."). With a repository, behaviour and text are unchanged. Without one, the tool calls `/api/search` with `q` and `per_repo=clamp_limit(args.limit)`.

Output without a repository: first line `'{plural(total, "path")} in {plural(n_repos, "repository")} {_match(total)} "{query}":'` (use `"repositories"` if `plural` needs an explicit plural form), then per repository a blank line, `*{name}*:` and the same `"{path}: first seen ..., last seen ..."` lines as today. If `not_indexed` is non-empty, end with `Not indexed yet, so not searched: {names}.` When `detail_locked`, return the counts per repository and the existing Pro sentence, no paths. When nothing matches, `Nothing in {n} indexed repositories matches "{query}".` plus the not-indexed line. Structured data: the endpoint body.

- [ ] **Step 1: Write the failing tests:** `test_search_files_all_repositories` (`history` fixture, no `repository` argument): assert the first line is `'1 path in 1 repository matches "notes":'` and `"*Photos*:"` and `"home/alex/notes.md: first seen"` are in the text. `test_search_files_all_repositories_locked` (seeded data with Community): assert no path appears and the Pro sentence does. Keep `test_search_files` unchanged.
- [ ] **Step 2: Run** `pytest tests/unit/mcp/test_tools_archives.py -k search -q`. Expected: the two new tests FAIL.
- [ ] **Step 3: Implement**, adding `"GET /api/search"` to the tool's `routes`.
- [ ] **Step 4: Run** `pytest tests/unit/mcp -q`. Expected: all pass (the contract test checks declared routes exist).
- [ ] **Step 5: Commit.** `git commit -m "feat(mcp): search_files searches every repository when none is named"`

### Task 4: Timing on a large index, and close the phase

**Files:**
- Create: `scripts/bench_universal_search.py`
- Modify: the spec, section 6.9 progress row for phase 1

**Interfaces:**
- Consumes: Task 2's route through FastAPI's `TestClient`, or `universal_search` directly with an admin user.

- [ ] **Step 1: Write the script.** Arguments: `--database-url` (default a temp SQLite file), `--repos 10`, `--rows 2000000`. It creates the schema with the app's models, inserts the repositories, 30 indexed archives each and synthetic `archive_changes` rows with generated paths like `home/user<n>/docs/file-<k>.txt` (no real paths), then times 20 runs each of a common term (`file`) and a rare one (one exact file name), printing p50 and p95 per term. Bulk insert with `executemany` in batches of 50,000.
- [ ] **Step 2: Run on SQLite.** `python scripts/bench_universal_search.py`. Record p50/p95.
- [ ] **Step 3: Run on PostgreSQL.** Start a throwaway `postgres:16` container on a free port, run with `--database-url postgresql://...`, record p50/p95, remove the container.
- [ ] **Step 4: Decide.** p95 at or under 2 s on both: record the numbers in the 6.9 phase 1 notes and go on. Over 2 s on either: stop at gate G5 with the numbers and FTS5 options (SQLite FTS5 table vs PostgreSQL `pg_trgm` GIN index), and do not commit a migration.
- [ ] **Step 5: Verify the phase.** `pytest tests/unit -q` (known unrelated failures: the 14 OIDC tests from a local `.env`, see memory), `ruff check app tests scripts/bench_universal_search.py`, `ruff format --check` on touched files. Expected: no new failures.
- [ ] **Step 6: Update 6.9** (status, plan file, commits, timings, deviations) and **commit.** `git commit -m "test(search): time universal search on a large index"`
