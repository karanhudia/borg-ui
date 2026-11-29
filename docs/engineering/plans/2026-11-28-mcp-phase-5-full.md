# MCP Phase 5: Full Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task, with superpowers:test-driven-development for every task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A connection at `full` can do the destructive work of 5.5's Full table: prune, delete archives, plans, schedules, scripts, channels, SSH connections and keys, host keys, agents, logs and users, restore over existing files, break a lock, remove, delete and wipe a repository. Every one of them goes through preview then confirm (5.6).

**Architecture:** Same shape as phases 1, 3 and 4: handlers in `app/mcp/tools/<domain>.py` resolve names, call the app's own REST routes through `InternalClient`, and shape a `ToolResult`. The new piece is `app/mcp/confirm.py` with a `mcp_confirmations` table. Each Full tool computes its preview on every call. Without a valid code, it stores a hashed single-use code bound to the connection, tool, canonical arguments and what the preview found, and answers with the summary and the code. With a valid code it runs. Registering the first `full` tool raises `top_level()`, so the phase 2 settings UI offers Full and its "Skip routine confirmations" switch with no frontend change.

**Tech Stack:** FastAPI, SQLAlchemy and alembic, `mcp==2.3.0`, httpx ASGITransport, pytest.

**Spec:** `docs/engineering/specs/2026-11-14-mcp-server.md`. Relevant sections: 5.2 (levels, rule 4), 5.4, the Full table in 5.5, 5.6, 5.7, 5.11, 5.14. Review focus (8.3) for phase 5 is 5.6.

## Global Constraints

- Branch `feat/mcp-phase-5` from `origin/main`, worktree `../borg-ui-mcp-5`. Nothing is committed or pushed without the gate answer (8.4).
- Tools call REST routes only, never services or Borg. Borg 1/2 branching lives only in `app/mcp/borg_routes.py`, mirroring `frontend/src/services/borgApi/client.ts`. No change to existing route files in this phase.
- Every Full tool declares `level=Level.FULL`, `read_only=False`, `destructive=True`, `idempotent=False`, and `confirm="always"` (spec code C) or `confirm="routine"` (spec code c), exactly as the 5.5 table says.
- Nothing changes on a call that is not confirmed: a preview call may only call GET routes and the app's own preview routes (`prune/preview`, `wipe-preview`, `restore/preview`). A test asserts this per tool.
- A code is single-use, valid 5 minutes, bound to connection, tool, canonical arguments (without the code) and the preview binding. A mismatch or expiry answers with a fresh preview and a fresh code, never runs.
- `skip_routine_confirmations` lets `routine` tools run on the first call and says so in the answer. It never applies to `always` tools (5.6).
- Copy follows `app/mcp/STYLE.md`. Preview text leads with what would happen, names the target in italics with its full name, says "Nothing was changed yet.", and tells the model to show this to the user and ask before confirming.
- Every result leaves through `render.finish`. No real paths, hosts or tokens in tests (`/data/example`, `backups.example.com`).
- The migration's `down_revision` is computed against freshly fetched `origin/main` heads on the day it is written. It gets an upgrade test in `tests/migrations` and a weight in `scripts/ci/migration-weights.json`.
- Commits end with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.

## Review Focus

1. **A changed target is not the confirmed target.** Between preview and confirm, a new archive lands, the repository is renamed and another takes its name, or the wipe fingerprint changes. The confirm call must refuse and show a fresh preview, because the binding covers resolved ids and what the preview found, not just the words the model typed. (Task 1 and Task 3 tests.)
2. **A code cannot cross over.** A code from `delete_schedule` does not confirm `delete_backup_plan`. A code from one connection does not work on another, even for the same user. A code works only once, even when two confirm calls race. (Task 1 tests.)
3. **Partial retention means exactly that.** `prune_repository` with only `keep_daily=14` prunes with every other unit 0. The prune routes default missing units to 7d/4w/6m/1y, so the tool must send every field explicitly to both the preview and the prune. (Task 3 test.)
4. **Skip never covers the big ones.** With `skip_routine_confirmations` on, `wipe_repository`, `delete_repository_permanently`, `remove_repository`, `restore_files_overwrite`, `break_repository_lock`, `delete_user` and any target with a `system_role` still confirm. (Task 1 registry test, Task 4 test.)
5. **A typo never deletes the wrong thing.** Full tools resolve by id or exact name (case-insensitive), never by prefix. "pho" asks which repository instead of picking *Photos* (Open question 1). (Task 2 test.)

---

### Task 1: Confirmation store and gate

**Files:**
- Create: `app/database/alembic/versions/<rev>_add_mcp_confirmations.py`
- Modify: `app/database/models.py` (`McpConfirmation`)
- Create: `app/mcp/confirm.py`
- Modify: `app/mcp/registry.py` (`ToolSpec.confirm`), `app/mcp/context.py` (`ConnectionContext.skip_routine`), `app/mcp/auth.py` (fill it), `app/mcp/render.py` (`ToolResult.outcome`), `app/mcp/activity.py` (`OUTCOMES`), `app/mcp/server.py` (use `result.outcome`)
- Modify: `scripts/ci/migration-weights.json`
- Test: `tests/unit/mcp/test_confirm.py`, `tests/migrations/test_upgrade_paths.py` (or the per-migration pattern it uses), `tests/unit/mcp/test_registry.py`

**Interfaces:**
- Produces: table `mcp_confirmations`: `id`, `code_hash` (sha256 hex, unique), `connection_id` (FK `api_tokens.id`, `ON DELETE CASCADE`), `tool` (64), `args_hash` (sha256 hex), `summary` (text, redacted), `expires_at`, `used_at` (nullable), `created_at`.
- Produces: `ToolSpec.confirm: Literal["always", "routine"] | None = None`, and the `tool(...)` decorator takes `confirm=`.
- Produces: `ConnectionContext.skip_routine: bool`. True only when the row's `skip_routine_confirmations` is set and the effective level is `FULL`.
- Produces: `ToolResult.outcome: Optional[str] = None`. `on_call_tool` records it when set, else `ok` or `error` as today. `OUTCOMES` gains `needs_confirmation` and `confirmed` (5.11).
- Produces: `class Confirmable(BaseModel)` with `confirmation_code: Optional[str] = Field(None, description="The code from the preview, after the user agreed. Leave it out to see the preview.")` and `model_config = ConfigDict(extra="forbid")`. Every Full input model extends it.
- Produces: `async def gate(ctx: ToolContext, *, tool: str, args: Confirmable, binding: dict, summary: str, routine: bool) -> Optional[ToolResult]`. It returns `None` when the call may run, or the preview `ToolResult` to answer with. When it returns `None`, it sets `ctx.confirm_note` (new `ToolContext` field, `Optional[str]`) to the line the tool appends: `""` after a code, or `"Done without asking first: this connection skips confirmations for routine deletes."` when skipped.
- Produces: `CODE_TTL = timedelta(minutes=5)`. Code format `confirm-XXXX`, 4 characters from `ABCDEFGHJKMNPQRSTUVWXYZ23456789` via `secrets`.

- [ ] **Step 1: Write the failing tests** in `tests/unit/mcp/test_confirm.py`, against the real DB fixture from `conftest.py`:
  - `test_first_call_previews_and_changes_nothing`: `gate` with no code returns a result with `outcome == "needs_confirmation"`, text containing the summary, `confirm-` and "ask", and exactly one row in `mcp_confirmations`.
  - `test_matching_code_runs_once`: the second call with the returned code returns `None` and marks `used_at`. A third call with the same code returns a fresh preview with a new code.
  - `test_args_mismatch_refuses`: the same code with one argument changed returns a fresh preview whose text starts "That confirmation was for something else", and the old row is still unused.
  - `test_binding_mismatch_refuses`: same args, a different `binding` (for example `{"archives": ["a1", "a2"]}` against `["a1"]`): refused with a fresh preview.
  - `test_other_tool_or_connection_refuses`: a code minted for (`delete_schedule`, connection 1) fails for (`delete_backup_plan`, 1) and for (`delete_schedule`, connection 2).
  - `test_expired_code_refuses`: with `expires_at` in the past, the answer starts "That confirmation expired" and carries a new code.
  - `test_routine_skip_runs_at_once`: `skip_routine=True` and `routine=True` returns `None` on the first call with no row written, and `ctx.confirm_note` names the setting.
  - `test_skip_ignored_for_always`: `skip_routine=True` and `routine=False` still previews.
  - `test_code_is_single_use_under_race`: two threads confirm the same code at once, and exactly one gets `None`. Claim the code with `UPDATE ... SET used_at=now WHERE id=:id AND used_at IS NULL` and check `rowcount == 1`.
  - `test_args_hash_ignores_key_order_and_code`: two models with equal values give one hash. The hash is built from `json.dumps(args.model_dump(exclude={"confirmation_code"}, mode="json"), sort_keys=True)` plus `json.dumps(binding, sort_keys=True, default=str)`.
  - `test_expired_rows_pruned_on_write`: rows that expired more than a day ago are gone after the next `gate` write. Same pattern as `activity.prune`, at most once an hour per process.
  - `test_code_never_stored_plain`: no column holds `confirm-XXXX`.
- [ ] **Step 2: Run them.** `pytest tests/unit/mcp/test_confirm.py -v` fails on import.
- [ ] **Step 3: Write the model and the migration.** Use plain `op.create_table`. Run the upgrade-path suite and add the weight. Recompute heads against `git fetch && alembic heads` on `origin/main` first.
- [ ] **Step 4: Implement `confirm.py`, `Confirmable`, `ToolSpec.confirm`, `ConnectionContext.skip_routine`, `ToolResult.outcome` and `ToolContext.confirm_note`.** All DB work runs through `to_thread.run_sync` with `session_scope(ctx.api.app)`. The preview text is composed once in `gate`:

  ```
  {summary}

  Nothing was changed yet. Show this to the user and ask before going on. To go ahead, call {tool} again with the same arguments and confirmation_code "{code}" (valid 5 minutes).
  ```
- [ ] **Step 5: Add `test_full_tools_declare_confirm_as_the_spec_says`** to `test_registry.py`. It holds a constant `SPEC_CONFIRM = {"prune_repository": "routine", ..., "delete_user": "always"}` copied from 5.5. It asserts that every `FULL` tool is in it with that value, that its input model subclasses `Confirmable`, and that no tool below `FULL` sets `confirm`.
- [ ] **Step 6: Run the MCP suite** with `pytest tests/unit/mcp tests/migrations -q`. Expect all to pass. `test_registry` passes with an empty Full set until Task 3.

### Task 2: Exact resolution and a DELETE verb

**Files:**
- Modify: `app/mcp/resolve.py` (`pick(..., exact: bool = False)`, and `exact` passed through every resolver: `repository`, `archive`, `backup_plan`, `schedule`, `ssh_connection`, `agent`)
- Modify: `app/mcp/client.py` (`InternalClient.delete(path, /, **params)`), `tests/unit/mcp/test_tools_stubbed.py` (`StubApi.delete`)
- Test: `tests/unit/mcp/test_resolve.py`

**Interfaces:**
- Produces: `pick(kind, ref, items, *, name_of=..., exact=False)`. With `exact=True`, the prefix step is skipped. A miss then says `I could not find a repository called "pho". Full access needs the exact name. Did you mean *Photos*?`, with the suggestions computed as today.
- Produces: `resolve.<kind>(ctx, ref, *, exact=False)`. Full tools always pass `exact=True`.
- Produces: `InternalClient.delete`, same shape as `get`.

- [ ] **Step 1: Failing tests.** `test_exact_skips_prefix` checks that items *Photos* and *Documents* with `pick("repository", "pho", items, exact=True)` raise `NotFound` whose text contains "exact name" and "*Photos*". `test_exact_accepts_case_insensitive_name` checks that "photos" finds *Photos*. `test_exact_accepts_id` checks that "7" finds id 7.
- [ ] **Step 2: Run, implement, run.** Expect `pytest tests/unit/mcp/test_resolve.py -v` to pass.

### Task 3: Repository Full tools (prune, delete archives, wipe)

**Files:**
- Create: `app/mcp/tools/full_repositories.py`. Register it in `app/mcp/tools/__init__.py`.
- Modify: `app/mcp/borg_routes.py` (`repository_prune`, `archive_delete`)
- Modify: `app/mcp/tools/repositories.py`: extract the preview call and text from `preview_prune` into `async def prune_preview(ctx, repo, rules) -> tuple[str, dict]` so both tools share it.
- Test: `tests/unit/mcp/test_tools_full_repositories.py`, `tests/unit/mcp/test_borg_routes.py`

**Interfaces:**
- Consumes: `confirm.gate`, `Confirmable`, `resolve.*(exact=True)`, `InternalClient.delete`, `operate.started`, `jobs.estimate`.
- Produces in `borg_routes`:
  - `repository_prune(repo, rules: dict) -> tuple[str, dict]`. For v2 local it returns `/api/v2/backup/prune` with `{"repository_id": id, **rules}`. Otherwise it returns `/api/repositories/{id}/prune` with `{**rules, "dry_run": False}`.
  - `archive_delete(repo, archive) -> tuple[str, dict]`. It returns `/api{v}/archives/{selector}` with `{"repository": <what client.ts sends>}`. The v1 selector is the name for Borg 1 and the Borg id for Borg 2, as `archive_info` does.
  - The Step 1 test pins both routes against the real app, through the stubbed `StubApi`'s route table.
- Produces: `full_retention(args) -> dict`. Every field in `RETENTION_FIELDS` is present, given values as passed, and the rest `0` (`keep_within` becomes `""`).

Tools (routine = c, always = C):

| Tool | Confirm | Preview | Binding | Runs |
|---|---|---|---|---|
| `prune_repository` | routine | `prune_preview` with `full_retention`. At least one rule, else the same error as `preview_prune`. Zero archives to delete answers "Nothing to prune", with no code. | `repo id`, sorted ids of archives with verdict `deleted` | `repository_prune`, answers with `started(...)` and the estimate |
| `delete_archives` | routine | `archives: list[str]` (1 to 50, names, ids or "latest"), each resolved with `exact=True`. Lists name, date and original size (index row), plus the total. | `repo id`, sorted Borg ids | one `archive_delete` per archive, in order (the route queues them). The answer lists each job. A refusal partway lists what started and what did not. |
| `wipe_repository` | always | `POST /api/repositories/{id}/wipe-preview` with `{"run_compact": args.compact}` (default true). Summary: archives that would go, protected ones kept if the preview says so, compact after. | `repo id`, `preview_fingerprint` | `POST .../wipe` with the new preview's `preview_id`, its `preview_fingerprint`, `confirmation_phrase=f"WIPE {repo['name']}"`, `understood=True`, `run_compact` |

- [ ] **Step 1: Failing tests** in `test_tools_full_repositories.py`, using the `StubApi` pattern from `test_tools_stubbed.py`, which records calls:
  - `test_prune_preview_posts_nothing_destructive`: the first call made only GET calls and `prune/preview`, the answer has a code, and no `/prune` POST happened.
  - `test_prune_confirm_sends_full_policy`: on confirm, the prune body is `{"keep_daily": 14, "keep_hourly": 0, "keep_weekly": 0, "keep_monthly": 0, "keep_quarterly": 0, "keep_yearly": 0, "keep_within": "", "dry_run": False}` for v1. The v2 variant posts to `/api/v2/backup/prune`.
  - `test_prune_new_deletion_set_refuses`: the stub's preview answers a different deleted set on the confirm call, so the tool previews again with a new code and posts no prune.
  - `test_prune_nothing_to_delete_has_no_code`.
  - `test_delete_archives_one_call_per_archive` covers v1 by name and v2 by Borg id.
  - `test_delete_archives_rejects_prefix`: "2026-11" does not pick an archive, and the answer asks for the exact name.
  - `test_wipe_sends_phrase_and_fresh_preview`: on confirm, the wipe body carries the second preview's id and the phrase `WIPE Photos`.
  - `test_wipe_fingerprint_changed_refuses`.
  - `test_wipe_ignores_skip_routine`: a `skip_routine` connection still gets a code.
- [ ] **Step 2: Run.** All fail.
- [ ] **Step 3: Implement.** Each handler sets `ctx.target` through the resolver, builds `summary` and `binding`, calls `gate`, and on `None` runs and appends `ctx.confirm_note`. A successful run returns `outcome="confirmed"` when a code was used.
- [ ] **Step 4: Run** `pytest tests/unit/mcp -q`. Expect all to pass. `preview_prune`'s own tests stay green after the extraction.

### Task 4: Repository lifecycle Full tools (lock, remove, delete permanently)

**Files:**
- Modify: `app/mcp/tools/full_repositories.py`
- Test: `tests/unit/mcp/test_tools_full_repositories.py`

| Tool | Confirm | Preview | Binding | Runs |
|---|---|---|---|---|
| `break_repository_lock` | always | Repository name and path, plus the running jobs on it from the same source `list_running_jobs` uses. If Borg UI shows a job running on it, the tool refuses outright: "*Photos* has a backup running (job 412). Breaking the lock now could damage the repository. Cancel or wait for it first." There is no code in that case (Open question 2). | `repo id` | `POST /api/repositories/{id}/break-lock`. A `lockBreakingDisabled` refusal renders through `errors.py` as today. |
| `remove_repository` | always | "Removes *X* from Borg UI. The data at {path} stays, and you can connect it again later." The summary also gives the archive count and the backup plans that use it (`GET /api/backup-plans/`, filtered by repository id). | `repo id`, `repo path` | `DELETE /api/repositories/{id}` |
| `delete_repository_permanently` | always | Path, archive count, size on disk if known, and "This deletes the repository's files. It cannot be undone." | `repo id`, `repo path` | `POST /api/repositories/{id}/permanent-delete` with `{"confirmation_phrase": repo["name"], "understood": True}` |

- [ ] **Step 1: Failing tests.**
  - `test_break_lock_refuses_while_a_job_runs`
  - `test_break_lock_confirm_posts`
  - `test_remove_keeps_data_wording`, which asserts the summary says the data stays.
  - `test_permanent_delete_sends_exact_name_phrase`
  - `test_system_role_repository_warns_and_confirms_system`: for a repository with `system_role`, the summary carries "Borg UI uses this repository to protect this machine." On confirm, the route is called with `confirm_system=true`, and without a confirmed code it never is. Covers both remove and permanent delete.
  - `test_renamed_repository_refuses`: the code was minted for id 3 named *Photos*. By the confirm call, *Photos* is id 9, so the binding differs and the tool previews again.
- [ ] **Step 2: Run, implement, run.** Expect `pytest tests/unit/mcp -q` to pass.

### Task 5: Overwriting restore

**Files:**
- Modify: `app/mcp/tools/restore.py` (`restore_files_overwrite`, sharing `_target`, `_listing`, `_path_metadata` and the destination guards with `restore_files`)
- Test: `tests/unit/mcp/test_tools_restore.py`, `tests/integration/test_mcp_real_borg.py`

**Interfaces:**
- `class RestoreOverwriteArgs(RestoreArgs, Confirmable)`.
- Preview: the `preview_restore` entries (first 50), the destination, and how many entries the destination already holds (from `_listing`). The summary says: "Restoring {paths} from *{archive}* into {destination} would overwrite files with the same names there. Files that are not in the archive stay."
- Binding: `repo id`, the archive's Borg id, the normalized destination, the destination connection id.
- Runs: the same POST as `restore_files`, with `"existing_files": "continue"`. `confirm="always"`.

- [ ] **Step 1: Failing unit tests.**
  - `test_overwrite_previews_then_posts_continue`
  - `test_overwrite_keeps_restore_files_guards`: `/` and `/local` with SSH are refused, and so is an agent repository with an SSH destination.
  - `test_restore_files_still_refuses_full_folder`, a regression test for the operate tool.
- [ ] **Step 2: Failing integration test** in `test_mcp_real_borg.py`, Borg 1: `test_overwrite_restore_replaces_a_changed_file`. Back up a file containing "one", change it to "two" on disk, then run `restore_files_overwrite` (preview, then confirm). The file reads "one". Confirm that `existing_files="continue"` really overwrites for Borg 1. If it does not, stop at gate G4.
- [ ] **Step 3: Implement, run both.** Expect `pytest tests/unit/mcp/test_tools_restore.py tests/integration/test_mcp_real_borg.py -v` to pass.

### Task 6: Configuration Full tools

**Files:**
- Create: `app/mcp/tools/full_config.py`. Register it in `__init__.py`.
- Test: `tests/unit/mcp/test_tools_full_config.py`

All of these are `routine` except `delete_user`. Each preview reads only GET routes. Each target resolves with `exact=True`.

| Tool | Resolve / preview | Runs |
|---|---|---|
| `delete_backup_plan` | `resolve.backup_plan`. Summary: sources count, repositories, schedule. "Archives already made stay." A `system_role` plan makes it `always` for this call (Open question 3) and warns as in Task 4. | `DELETE /api/backup-plans/{id}` (+ `confirm_system=true` for a system plan) |
| `delete_schedule` | `resolve.schedule`. Summary: what it runs and its next run. | `DELETE /api/schedule/{id}` |
| `delete_script` | Scripts from `GET /api/scripts`, plus where each is attached (the route's own list fields). | `DELETE /api/scripts/{id}` |
| `delete_notification_channel` | Channels from `GET /api/notifications` (name and service only, never the URL). | `DELETE /api/notifications/{id}` |
| `delete_ssh_connection` | `resolve.ssh_connection`. Summary: repositories and plans that use it. | `DELETE /api/ssh-keys/connections/{id}` |
| `delete_ssh_key` | Keys from `GET /api/ssh-keys` (name and fingerprint), plus the connections that use the key. | `DELETE /api/ssh-keys/{id}` |
| `forget_host_key` | `resolve.ssh_connection`, plus `GET .../connections/{id}/host-key` for each stored fingerprint. "The next connection will ask you to trust the key again." | `DELETE /api/ssh-keys/connections/{id}/host-key` |
| `remove_agent` | `resolve.agent`. Summary: repositories that run on it. | `DELETE /api/managed-machines/agents/{id}` |
| `clean_up_logs` | No target. `GET /api/settings/system/logs/storage`: current size and file count, plus the retention days and size cap it applies. | `POST /api/settings/system/logs/cleanup` |
| `delete_user` | Users from `GET /api/settings/users` by username, exact. Refuses the connection's own user before any preview ("You cannot delete your own account over MCP."). `always`. | `DELETE /api/settings/users/{id}` |

Binding for each tool is the resolved id. `clean_up_logs` binds `{}`. Route paths above are from `frontend/src/services/api.ts`. Read each route before writing its test, and pin any query parameter it needs.

- [ ] **Step 1: Failing tests**, one pair per tool: `test_<tool>_previews_only_with_gets` and `test_<tool>_confirm_calls_route`. Also:
  - `test_delete_notification_channel_never_shows_url`, with a URL in the stub data;
  - `test_delete_user_refuses_self`;
  - `test_system_plan_ignores_skip`;
  - `test_routine_tools_skip_with_setting`: one representative tool, `delete_schedule`, runs on the first call when `skip_routine` is set, and its text has the note.
- [ ] **Step 2: Run, implement, run.** Expect `pytest tests/unit/mcp -q` to pass.

### Task 7: Guards across all Full tools

**Files:**
- Modify: `tests/unit/mcp/test_contract.py`, `tests/unit/mcp/test_redaction_scan.py`, `tests/unit/mcp/test_endpoint.py`
- Modify: `app/mcp/server.py` (`INSTRUCTIONS`), `app/mcp/STYLE.md` (one preview example, one confirmed example)

- [ ] **Step 1: Failing tests.**
  - `test_full_preview_calls_only_reads`: for every `FULL` tool, the handler runs against the stub with fixture data and no code, and every recorded call is a GET or one of the three preview routes.
  - `test_every_full_tool_previews_without_error`: with fixture data, each tool's first call returns `outcome == "needs_confirmation"`, except `clean_up_logs`, which also previews.
  - Extend the redaction scan to the Full tools' preview and confirm outputs.
  - `test_level_matrix_full`: an `operate` and a `manage` connection list no Full tool and get the level refusal when they call one. A `full` connection under an admin cap of `manage` does the same (5.2 rule 3).
  - `test_activity_records_needs_confirmation_and_confirmed`: through the endpoint, a preview then a confirm leaves two rows with those outcomes and no arguments.
  - `test_available_levels_offer_full`: `GET /api/settings/mcp/config` now includes `full`.
- [ ] **Step 2: Run, fix, run.**
- [ ] **Step 3: Add to `INSTRUCTIONS`:** "At full access, destructive tools answer first with a preview and a confirmation code. Show the preview to the user in your own words and ask. Call again with the code only after the user says yes. Never confirm on your own, and never reuse a code for different arguments."

### Task 8: Docs, smoke and verification

**Files:**
- Modify: `docs/mcp.md` (Full is available, the preview and confirm flow, what "routine" covers, what always asks, an example exchange)
- Modify: `tests/integration/test_mcp_smoke.py` (a `full` connection lists the Full tools; one `delete_schedule` preview then confirm over HTTP)
- Modify: `docs/engineering/specs/2026-11-14-mcp-server.md` (8.1: phase 4 done, phase 5 row)

- [ ] **Step 1:** Update the docs. Remove "Full arrives in a later update".
- [ ] **Step 2:** Run the smoke test: `pytest tests/integration/test_mcp_smoke.py -v` passes.
- [ ] **Step 3: Full verification.**
  - `pytest tests/unit -q -n 4`, plus both MCP integration tests;
  - `ruff check` and `ruff format --check` on changed files;
  - the personal-paths guard;
  - `pytest tests/migrations -q`.

  Record the counts in 8.1.
- [ ] **Step 4:** Gate G2, then one commit.

## Not in this phase

- A frontend change. The phase 2 dialog already shows Full and the skip switch whenever `available_levels` includes `full`. The existing `McpConnectionDialog` stories cover the switch.
- Prompts, analytics events and the copy pass (phase 6).
- The spec 5.14 manual pass in Claude Code and Claude Desktop after phases 2, 4 and 5. This is still owed and needs the owner's client config. It runs after merge on a throwaway data dir.

## Open questions

1. **Exact names for Full tools.** Spec 5.4 says names resolve by "unique prefix". For destructive tools, and especially routine ones that skip confirmation, I propose id or exact (case-insensitive) name only, with suggestions on a miss. The spec's prefix rule stays for every other level.
2. **Break lock while a job runs.** The plan refuses `break_repository_lock` when Borg UI shows a running job on that repository, with no code at all. The alternative is to warn and still allow it after confirm. A stale job row would then not block a real fix.
3. **System-role targets.** The this-machine feature (#1587) postdates the spec. I propose that deleting or removing a repository or plan with a `system_role` always confirms, ignoring the skip setting, and sends `confirm_system=true` only after the code. That puts it in the C class for those targets.
4. **What the code binds to.** The spec binds the code to the canonical arguments. The plan also binds it to what the preview found: resolved ids, the prune deletion set, the wipe fingerprint, the restore archive id. A confirm after the world changed then previews again instead of acting on a stale summary. The cost is an occasional second preview, for example when a backup lands in the 5-minute window and changes what a prune would delete.
5. **Expired codes pruned on write, not daily.** Spec 5.6 says daily. As with the activity log in phase 1, there is no single daily job to hook into, so rows that expired over a day ago are pruned on write, at most once an hour per process.
