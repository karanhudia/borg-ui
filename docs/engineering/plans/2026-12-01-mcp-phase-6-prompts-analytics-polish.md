# MCP Phase 6: Prompts, Analytics, Polish Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task, with superpowers:test-driven-development for every task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Six guided prompts (5.10), MCP usage events in the app and in borg-ui-analytics with a dashboard panel (5.13), and one copy pass over all 98 tools against `app/mcp/STYLE.md` (5.7).

**Architecture:** Prompts are static text templates in `app/mcp/prompts.py`, each with a minimum level, served by the lowlevel `Server`'s `on_list_prompts` / `on_get_prompt` hooks next to the tool hooks in `server.py`. Analytics: the queue, consent, post and flush parts of `app/services/error_reporter.py` move into one sender, `app/services/analytics_sender.py`, which error reports and MCP events both use. MCP events are built in one module, `app/mcp/usage.py`, called from the few places where the facts are known (`on_call_tool`, `confirm.gate`, the `initialize` hook, the connection routes, the plan gate). In borg-ui-analytics the `MCP` category and seven actions join the ingest allowlist, a view extracts the props, and the Journey page gets an MCP panel.

**Tech Stack:** FastAPI, `mcp==2.3.0` lowlevel `Server`, `requests` on one daemon thread, pytest. borg-ui-analytics: TypeScript ingest on Cloud Run, BigQuery views, React dashboard.

**Spec:** `docs/engineering/specs/2026-11-14-mcp-server.md`. Relevant sections: 5.7, 5.10, 5.13, 3 (backend analytics, ingest allowlist). Review focus (8.3) for phase 6 is 5.13 privacy.

## Global Constraints

- Branch `feat/mcp-phase-6` from `origin/main`, worktree `../borg-ui-mcp-6`. borg-ui-analytics commits straight to its `main` (its STATUS.md rule), still only after the gate answer. Nothing is committed, pushed or deployed without the gate answer (8.4).
- No migration, no frontend change in borg-ui. No change to existing v1 route files except the three event calls in `app/api/mcp_connections.py` (an MCP file).
- MCP events never carry arguments, names, paths, hosts, usernames or free text. Every prop value is either a registry tool name, a prompt name, a level label, a bool, or a value from a closed list in `usage.py`. A test enforces this.
- Every event respects the opt-out the error reporter already honours (`_consent()`: any user with `analytics_enabled = False` stops all backend events) and the `settings.error_reporting_enabled` switch (off outside production and in CI). One choke point: the sender.
- Event names exactly: `MCP - ConnectionCreated`, `MCP - ConnectionRevoked`, `MCP - LevelChanged`, `MCP - ClientConnected`, `MCP - ToolCall`, `MCP - Confirmation`, `MCP - PromptUsed`. Plus `Plan - FeatureBlocked` with `feature: "mcp"`, `surface: "mcp"` when the plan gate refuses a call, so the dashboard can count Community installs blocked on `mcp`.
- Client list exactly: `claude-code`, `claude-desktop`, `cursor`, `vscode`, `windsurf`, `other`.
- Prompt names exactly: `health-check`, `set-up-backup`, `restore-a-file`, `free-up-space`, `why-did-it-fail`, `weekly-report`.
- Nothing here may raise into a tool call or block it. Sending happens on the sender's daemon thread.
- Copy follows `app/mcp/STYLE.md`: no em dashes, no exclamation marks, no "successfully", no "please note", English only.
- The ingest allowlist ships and deploys before the borg-ui release that sends the events (spec section 3; memory: redeploy ingest before releases adding categories). No test events in production.
- No real paths, hosts or tokens in tests. Commits end with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.

## Review Focus

1. **An opted-out install sends nothing.** One user with analytics off: a tool call, a confirmation, a prompt, a connection create and a client handshake post nothing. (Task 2 test `test_opt_out_sends_no_mcp_events`.)
2. **A client cannot smuggle text into an event.** A call to a tool name that does not exist (`"photos at /home/alice"`), a prompt name that does not exist, or a client name with a path in it must send `tool: "unknown"`, no event, and `client: "other"`. (Task 2 `test_unknown_tool_name_is_not_sent`, Task 3 `test_client_name_is_normalized`, Task 4 `test_unknown_prompt_sends_nothing`.)
3. **A busy session does not flood.** 500 calls in an hour post at most `TOOL_CALL_HOURLY_CAP` `MCP - ToolCall` events, and the cap never slows the call. (Task 1 `test_hourly_cap_per_event_name`, Task 2 `test_tool_call_events_are_capped`.)
4. **Stateless handshakes repeat.** Ten `initialize` calls from one client on one connection in one UTC day send one `MCP - ClientConnected`; a new day or a second client sends another. (Task 3 `test_client_connected_once_per_day`.)
5. **A prompt never offers what the connection cannot do.** A read connection lists no `set-up-backup`, `restore-a-file` or `free-up-space`; asking for one anyway answers with the level sentence, and a gated install answers with the gate sentence. (Task 4 tests.)

---

### Task 1: One backend analytics sender

**Files:**
- Create: `app/services/analytics_sender.py`
- Modify: `app/services/error_reporter.py` (keep fingerprint, normalize, scrub, flood `_admit`, `_report`, `report_*`; delete the moved parts), `app/main.py`, `app/database/db_upgrade.py`, `app/api/settings.py` (import `flush` / `invalidate_consent_cache` from the sender)
- Test: `tests/unit/test_analytics_sender.py` (new), `tests/unit/test_error_reporter.py` (patch targets move)

**Interfaces:**
- Produces: `analytics_sender.send(name: str, props: dict, *, hourly_cap: Optional[int] = None) -> None`. Builds the envelope (`event_id`, `occurred_at`, `source: "app"`, `name`, `session_key`, `app_version`, `props`) and enqueues it. With `hourly_cap`, drops the event once that many events of the same `name` were sent in the last hour (per process). Never raises. Returns at once when `settings.error_reporting_enabled` is false.
- Produces: `flush(timeout: float = 3.0)`, `invalidate_consent_cache()`, `_consent() -> tuple[bool, Optional[str], Optional[str]]` (allowed, instance_key, plan), `_reset_for_tests()`, `SessionLocal` as the patchable session factory. Moved, behaviour unchanged, except `_consent` also reads the plan (`get_current_plan(db).value`, read only, inside the same try) and `_post` sets `event["plan"]` when known.
- Error reports keep their own flood and hourly cap in `error_reporter._admit` and call `send(EVENT_NAME, props)` with no `hourly_cap`.

- [ ] **Step 1: Write the failing tests** in `tests/unit/test_analytics_sender.py`, reusing the `sent` / `reporter_db` fixture shapes from `test_error_reporter.py` (patch `requests.post` and the sender's `SessionLocal`):
  - `test_send_posts_envelope_with_instance_key_and_plan`: one `send("MCP - ToolCall", {"tool": "get_overview"})`, `flush()`, then the posted body has `name`, `source == "app"`, `instance_key` (sha256 hex of the seeded instance id), `plan` (`"community"` on a fresh DB) and the props.
  - `test_opt_out_blocks_send`: a user with `analytics_enabled=False` gives no post.
  - `test_disabled_setting_sends_nothing`: `settings.error_reporting_enabled = False`, nothing is enqueued.
  - `test_hourly_cap_per_event_name`: with `hourly_cap=3`, five sends of one name post three; a different name still posts.
  - `test_send_never_raises`: `requests.post` raises; `send` and `flush` return normally.
- [ ] **Step 2: Run them.** `pytest tests/unit/test_analytics_sender.py -v` fails on import.
- [ ] **Step 3: Move the queue, worker, `_post`, `_enqueue`, `flush`, consent cache and `_reset_for_tests` into `analytics_sender.py`; add `send` and the per-name cap (a `dict[str, deque[float]]` under the existing lock, same monotonic clock helper `_now`).** `error_reporter._report` builds its props as today and calls `send`. `error_reporter._reset_for_tests` calls the sender's and clears its own flood state. Update the three importers.
- [ ] **Step 4: Point `test_error_reporter.py` at the moved names** (`analytics_sender.SessionLocal`, `analytics_sender._consent`, `analytics_sender._consent_cache`). Assertions stay as they are, except the envelope may now carry `plan`.
- [ ] **Step 5: Run** `pytest tests/unit/test_analytics_sender.py tests/unit/test_error_reporter.py -q` and `pytest tests/unit -q -k "preferences or analytics or error_report"`. Expected: all pass.

### Task 2: MCP usage events and the tool call event

**Files:**
- Create: `app/mcp/usage.py`
- Modify: `app/mcp/server.py` (`on_call_tool` every exit, `_gate` plan branch), `app/mcp/errors.py` (`error_class`)
- Test: `tests/unit/mcp/test_usage.py` (new), `tests/unit/mcp/test_endpoint.py`

**Interfaces:**
- Produces in `usage.py`:
  - `CLIENTS = ("claude-code", "claude-desktop", "cursor", "vscode", "windsurf", "other")`
  - `DURATION_BUCKETS`: `"lt_1s"`, `"1_5s"`, `"5_30s"`, `"30_120s"`, `"gt_120s"`; `duration_bucket(ms: int) -> str`.
  - `TOOL_CALL_HOURLY_CAP = 120`, other MCP events `HOURLY_CAP = 30`.
  - `tool_call(*, tool: str, level: Level, outcome: str, error_class: Optional[str], duration_ms: int) -> None`. `tool` is sent only when it is in `REGISTRY`, else `"unknown"`. `outcome` is one of `activity.OUTCOMES`.
  - `confirmation(*, tool: str, step: str) -> None`, `step` in `("previewed", "confirmed", "expired", "mismatched", "skipped_by_setting")`.
  - `client_connected(*, connection_id: int, client_name: str, level: Level) -> None` and `normalize_client(name: str) -> str` (Task 3 uses them).
  - `prompt_used(*, prompt: str) -> None` (Task 4).
  - `connection_event(action: Literal["ConnectionCreated", "ConnectionRevoked", "LevelChanged"], *, level: str, skip_routine_confirmations: bool) -> None` (Task 3).
  - `feature_blocked() -> None`: `Plan - FeatureBlocked` with `{"feature": "mcp", "surface": "mcp"}`.
  - Each builds a props dict and calls `analytics_sender.send`; none raises (wrap in `try/except Exception: pass`, the error reporter's pattern).
- Produces in `errors.py`: `error_class(exc: Optional[Exception]) -> Optional[str]` returning the journey spec's classes: `httpx.TimeoutException` and the client deadline `timeout`; `ApiError` 400/422 `validation`, 401 `auth`, 403 `permission`, 404 `not_found`, 409 `conflict`, 429 `rate_limited`, 5xx `server`, other 4xx `client`; `resolve.NotFound` `not_found`, `resolve.Ambiguous` and `BadCursor` `validation`; anything else `unknown`; `None` for no exception.
- `on_call_tool` sends exactly one `tool_call` per call on every path after the gate: level denial (`denied_level`, `permission`), rate limit (`error`, `rate_limited`), argument validation (`error`, `validation`), handler result (its outcome, `None` class unless `is_error`, then `unknown`), handler exception (`outcome_for`, `error_class(exc)`). Send it from the event loop thread directly: `send` only enqueues.
- The plan-gate branch of `_gate` calls `usage.feature_blocked()` (capped by `HOURLY_CAP`). The beta-off and admin-off branches send nothing.

- [ ] **Step 1: Write the failing tests.** In `test_usage.py`, patch `analytics_sender.send` with a recorder:
  - `test_duration_buckets`: 0 → `lt_1s`, 999 → `lt_1s`, 1000 → `1_5s`, 30_000 → `30_120s`, 120_000 → `gt_120s`.
  - `test_unknown_tool_name_is_not_sent`: `tool_call(tool="photos at /home/alice", ...)` sends `tool == "unknown"`.
  - `test_props_are_closed`: for every builder, the props keys equal the 5.13 table's columns for that event and every string value is in its closed set (registry names, `CLIENTS`, levels, outcomes, steps, buckets, error classes) or a bool.
  - `test_error_class_maps_statuses`: one assertion per class above.
  In `test_endpoint.py`, through the real `/mcp` with the recorder:
  - `test_tool_call_event_for_ok_call`: `get_overview` at read sends one `MCP - ToolCall` with `outcome == "ok"`, `level == "read"`, `error_class is None`.
  - `test_tool_call_event_for_hidden_tool`: a manage tool on a read connection sends `outcome == "denied_level"`.
  - `test_tool_call_event_for_bad_arguments`: a wrong argument type sends `outcome == "error"`, `error_class == "validation"`.
  - `test_tool_call_events_are_capped`: with `TOOL_CALL_HOURLY_CAP` patched to 2 and the real sender's queue inspected, three calls enqueue two.
  - `test_gated_install_sends_feature_blocked`: on Community, a call sends `Plan - FeatureBlocked` with `feature == "mcp"` and no `MCP - ToolCall`.
  - `test_opt_out_sends_no_mcp_events`: the real sender with `reporter_db`, one user opted out, a tool call: no post after `flush()`. Extend it in Tasks 3 and 4 with a connection create, a handshake and a prompt.
- [ ] **Step 2: Run them.** `pytest tests/unit/mcp/test_usage.py tests/unit/mcp/test_endpoint.py -v` fails on import.
- [ ] **Step 3: Implement `usage.py`, `errors.error_class`, and the calls in `server.py`.** Restructure `on_call_tool` only as far as it needs one `tool_call` per exit.
- [ ] **Step 4: Run** `pytest tests/unit/mcp -q`. Expected: all pass.

### Task 3: Connection, client and confirmation events

**Files:**
- Modify: `app/api/mcp_connections.py` (create, update, delete), `app/mcp/server.py` (`_note_client`), `app/mcp/confirm.py` (`gate`)
- Test: `tests/unit/mcp/test_connections_api.py`, `tests/unit/mcp/test_endpoint.py`, `tests/unit/mcp/test_confirm.py`, `tests/unit/mcp/test_usage.py`

**Interfaces:**
- Consumes: `usage.connection_event`, `usage.client_connected`, `usage.normalize_client`, `usage.confirmation` (Task 2).
- `create_connection` sends `ConnectionCreated` after commit; `delete_connection` sends `ConnectionRevoked` with the row's level and skip read before delete; `update_connection` sends `LevelChanged` only when `access_level` or `skip_routine_confirmations` actually changed, with the new values. Renames send nothing.
- `normalize_client(name)`: lowercase, then first match wins: contains `claude-code` → `claude-code`; `claude-ai` or `claude desktop` → `claude-desktop`; `cursor` → `cursor`; `visual studio code` or `vscode` → `vscode`; `windsurf` → `windsurf`; else `other`. Verify the four real `clientInfo.name` values against each client's current behaviour while implementing and record them in the task's commit message (Open question 2).
- `client_connected` dedupes in memory on `(connection_id, client, utc_date)` before sending. `# ponytail: per process, fine while gunicorn runs one worker (entrypoint.sh); a restart can send a second event that day.` `_note_client` calls it with the connection's effective level.
- `confirm.gate` sends: `skipped_by_setting` on the skip path; `confirmed` when `_claim` returns `None`; `expired` for `EXPIRED`; `mismatched` for `MISMATCH` and `USED`; `previewed` whenever it stores a fresh code (so a mismatch sends `mismatched` then `previewed`).

- [ ] **Step 1: Write the failing tests:**
  - `test_connections_api.py`: `test_create_sends_connection_created` (props `{"level": "read", "skip_routine_confirmations": False}`), `test_revoke_sends_connection_revoked`, `test_level_change_sends_level_changed`, `test_rename_sends_nothing`.
  - `test_usage.py`: `test_client_name_is_normalized` (`"claude-code"`, `"claude-ai"`, `"Cursor"`, `"Visual Studio Code"`, `"windsurf-client"`, `"/home/alice/bin/thing"` → `other`).
  - `test_endpoint.py`: `test_client_connected_once_per_day`: ten `initialize("claude-code")` send one event with `client == "claude-code"`, `level == "read"`; an `initialize("cursor")` sends a second; patching the date to tomorrow sends a third.
  - `test_confirm.py`: `test_gate_sends_confirmation_steps`: preview → `previewed`; confirm → `confirmed`; reuse → `mismatched`, `previewed`; expired → `expired`, `previewed`; skip → `skipped_by_setting`.
- [ ] **Step 2: Run them** and watch them fail on the missing events.
- [ ] **Step 3: Add the calls.**
- [ ] **Step 4: Run** `pytest tests/unit/mcp -q`. Expected: all pass.

### Task 4: Prompts

**Files:**
- Create: `app/mcp/prompts.py`
- Modify: `app/mcp/server.py` (`on_list_prompts`, `on_get_prompt`, pass both to `Server`; one line in `INSTRUCTIONS` naming the prompts), `tests/unit/mcp/conftest.py` (`list_prompts()`, `get_prompt(name, **arguments)` on the test client)
- Test: `tests/unit/mcp/test_prompts.py` (new)

**Interfaces:**
- Produces: `@dataclass(frozen=True) class PromptSpec: name: str; title: str; description: str; level: Level; arguments: tuple[types.PromptArgument, ...]; render: Callable[[dict[str, str]], str]`, a `PROMPTS: dict[str, PromptSpec]`, and `prompts_for(level: Level) -> list[PromptSpec]`.
- The six prompts, their minimum level (the level of the tools the flow needs to finish) and their optional arguments:

| Prompt | Title | Level | Arguments (all optional) |
|---|---|---|---|
| `health-check` | Check my backups | read | none |
| `set-up-backup` | Set up a backup | manage | `what` (what to protect) |
| `restore-a-file` | Restore a file | operate | `file` (a name or part of a path) |
| `free-up-space` | Free up space | operate | `repository` |
| `why-did-it-fail` | Why did it fail? | read | none |
| `weekly-report` | Weekly report | read | none |

- Each `render` returns one user message: the goal, then the tools to use in order (by their registry names), then how to answer, in STYLE.md's voice. The flows follow 5.10 exactly: `health-check` = `get_overview`, `list_problems`, stale repositories and failing checks, a verdict of one or two lines; `set-up-backup` = ask what, where, how often and how long, one question at a time, then `create_backup_plan`, never inventing an answer; `restore-a-file` = `search_files`, `get_file_history`, `preview_restore`, then `restore_files` into a new folder, never over existing files; `free-up-space` = `get_repository_space`, `compare_retention`, `preview_prune`, and only if the connection has the tools `prune_repository` (through its confirmation) then `compact_repository`; `why-did-it-fail` = `list_problems` or `list_activity` to find the latest failure, then `explain_failure`, then a cause the user can act on; `weekly-report` = `list_activity` for the last 7 days, `get_overview`, `get_repository_space`, then what ran, what failed, growth and what to look at. Arguments, when given, are quoted into the message as the user's words (`The user said: "<value>"`), stripped and cut to 200 characters.
- `on_list_prompts` returns `prompts_for(conn.level)` as `types.Prompt(name, title, description, arguments)`. `on_get_prompt` runs `_gate` first; then an unknown name raises the SDK's MCP error with "There is no Borg UI prompt called <name>." (the name is not sent anywhere else), a prompt above the level raises it with the same level sentence tools use (`_level_text` generalized to take a title and level); otherwise it returns `types.GetPromptResult(description=..., messages=[types.PromptMessage(role="user", content=types.TextContent(...))])` and calls `usage.prompt_used(prompt=name)`. Gate refusals raise the MCP error with the gate sentence.

- [ ] **Step 1: Write the failing tests** in `test_prompts.py` through the real endpoint:
  - `test_read_lists_only_read_prompts`: names are `health-check`, `why-did-it-fail`, `weekly-report`.
  - `test_full_lists_all_six`.
  - `test_every_prompt_names_only_registered_tools`: for each prompt, every `snake_case` word in its rendered text that looks like a tool name is in `REGISTRY`, and every tool it names has `level <= prompt.level`, except `prune_repository` and `compact_repository` in `free-up-space`, which the text conditions on.
  - `test_get_prompt_quotes_the_argument`: `restore-a-file` with `file="notes.md"` contains `The user said: "notes.md"`; a 5 000 character argument is cut to 200.
  - `test_prompt_above_level_is_refused`: `set-up-backup` on a read connection errors with "needs manage".
  - `test_gated_install_refuses_prompts`: Community plan errors with the gate sentence.
  - `test_prompt_used_event`: `get_prompt("health-check")` sends `MCP - PromptUsed` with `{"prompt": "health-check"}`.
  - `test_unknown_prompt_sends_nothing`: `get_prompt("photos at /home/alice")` errors and sends no event.
- [ ] **Step 2: Run them.** They fail: no prompts capability.
- [ ] **Step 3: Implement `prompts.py` and the two hooks.** Prompt texts are the one place this plan leaves the exact copy to the implementer, within the flows above and STYLE.md; read them aloud once as a user would see them in Claude Code's `/` menu.
- [ ] **Step 4: Run** `pytest tests/unit/mcp -q`. Expected: all pass.

### Task 5: Copy pass over every tool

**Files:**
- Modify: any `app/mcp/tools/*.py`, `app/mcp/server.py`, `app/mcp/confirm.py`, `app/mcp/errors.py`, `app/mcp/render.py` where the pass finds something
- Create: `tests/unit/mcp/test_copy.py`

**Interfaces:**
- Produces: `test_copy.py` with
  - `test_titles_and_descriptions_follow_style`: for every `ToolSpec` and `PromptSpec`: no `—`, no `!` (except the `why-did-it-fail` title has `?` only), no "successfully", no "please note" (case-insensitive); title under 40 characters and not ending with a period; description one to three sentences, ending with a period, under 400 characters.
  - `test_source_strings_follow_style`: every string literal in `app/mcp/**/*.py` (via `ast`, skipping docstrings) has no `—`, no "successfully", no "please note". `backend_strings.json` is exempt: it mirrors `en.json`.
  - `test_titles_match_the_spec_or_the_ledger`: titles equal the 5.5 table, except an explicit `RENAMED` dict in the test for titles the pass changed on purpose, each with a one-line reason.
- The pass itself: dump every tool's name, level, title and description in one list (a throwaway `python -c` over `REGISTRY`, not committed), then read each tool module's result text against STYLE.md rules 1 to 8. Fix: outcome first, one next step at most, italics for names, no ids in text unless needed, status marks at line start, truncation says how to get more. Keep a short list of what changed for the progress table notes.

- [ ] **Step 1: Write `test_copy.py`.** Run it; record what fails.
- [ ] **Step 2: Do the pass.** Fix what the tests flag and what the read-through finds. Every changed result text gets its tool test updated in the same step.
- [ ] **Step 3: Run** `pytest tests/unit/mcp -q`. Expected: all pass.

### Task 6: Docs

**Files:**
- Modify: `docs/mcp.md` (new "Prompts" section after "Connecting your client": the six prompts, what each does, the level each needs, how they show in Claude Code as `/mcp__borg-ui__<name>` and as a picker elsewhere), `docs/trust.md` (one paragraph under "Usage analytics" on MCP usage events: what is sent, from the server, never arguments or names, same opt-out), `docs/engineering/specs/2026-10-21-analytics-journey-events.md` (an "MCP (server-side)" section with the seven events, their props and closed values, the `Plan - FeatureBlocked` `surface: mcp` row, and an allowlist note: category `MCP`, seven new actions)
- Modify: `docs/engineering/specs/2026-11-14-mcp-server.md` section 3, where it still says two gunicorn workers (phase 1 review note): one worker per `entrypoint.sh`.

- [ ] **Step 1: Write the three docs changes.** Check the Claude Code slash command form against its current docs.
- [ ] **Step 2: Check** every relative link in the changed files resolves to an existing file or heading (there is no docs check script).

### Task 7: borg-ui-analytics: allowlist, view, MCP panel

**Files (repo `~/Documents/Projects/borg-ui-analytics`, a worktree on `origin/main`; the main checkout sits on `codex/monthly-conversion-cohorts`, whose work already landed on `origin/main` as ea51c40, so leave that checkout alone):**
- Modify: `src/catalog.ts` (`'MCP'` in `APP_CATEGORIES`; `'ConnectionCreated'`, `'ConnectionRevoked'`, `'LevelChanged'`, `'ClientConnected'`, `'ToolCall'`, `'Confirmation'`, `'PromptUsed'` in `APP_ACTIONS`), `docs/specs/2026-09-25-analytics-platform-design.md` (the catalog there, per the comment in `catalog.ts`)
- Create: `sql/views/14_v_mcp_events.sql`: `v_mcp_events` over `v_app_events`' source (`v_events`) for `category = 'MCP'` and `Plan - FeatureBlocked` with `feature = 'mcp'`, with `tool`, `level`, `outcome`, `error_class`, `duration_bucket`, `client`, `step`, `prompt`, `skip_routine_confirmations`, `plan` as columns
- Modify: `dashboard/server/queries.ts` (one `mcpUsage(period)` query), the API route in `dashboard/server/main.ts`, `dashboard/src/api.ts`, `dashboard/src/pages/Journey.tsx` (an "AI assistants (MCP)" panel), fixtures in `dashboard/server/fixtures.ts`
- Test: the ingest's `test/` for the catalog (an `MCP - ToolCall` passes, `MCP - Bogus` fails with `unknown_name`), the dashboard's existing query/fixture tests

**Interfaces:**
- Panel contents (5.13): installs using MCP (distinct `instance_key` with any `MCP - ToolCall`), clients (distinct installs per `client` from `ClientConnected`), tools by calls and failure rate (`outcome != 'ok'` share), level mix (distinct installs per `level` from `ToolCall`), confirmation funnel (`previewed`, `confirmed`, `expired`, `mismatched`, `skipped_by_setting` counts), Community installs blocked on `mcp` (distinct installs from `Plan - FeatureBlocked`, `feature = 'mcp'`, by `plan`). Reuse `Panel`, `DataTable`, `KpiTile` and the period control; follow `DESIGN.md`.

- [ ] **Step 1: Write the ingest test** and watch it fail on `unknown_name`.
- [ ] **Step 2: Change `catalog.ts` and the design spec.** Run the ingest tests.
- [ ] **Step 3: Write the view; apply it to `analytics_dev` only** (`node dist/sync/applyViews.js analytics_dev`) and query it once.
- [ ] **Step 4: Add the query, route and panel with fixtures.** Run the dashboard tests and build; screenshot the panel against fixtures in light and dark.
- [ ] **Step 5: Stop.** Deploying ingest and the dashboard and applying the view to prod are G2 questions, asked once borg-ui's side is verified.

### Task 8: Smoke and verification

- [ ] **Step 1:** Extend the MCP integration smoke (`tests/integration/test_mcp_smoke.py`) with `prompts/list` at read and full and one `prompts/get`.
- [ ] **Step 2:** Run the full `tests/unit` plus both MCP integration tests, `ruff check app tests`, `scripts/ci` personal-paths guard, and `python scripts/extract_backend_strings.py --check` (no `backend.*` strings change in this plan; the check proves it).
- [ ] **Step 3:** `superpowers:verification-before-completion`, then set `in review` and stop at G2.

## Not in this phase

- Phases 7 and 8 (MCP Apps cards, OAuth), MCP resources, sampling, elicitation (spec section 7).
- Per-user opt-out for MCP events. The sender keeps today's rule: any user opting out stops every backend event. Stricter than 5.13 asks, one choke point, no new code.
- Prompt arguments with completions (`completion/complete`).
- Translating prompt or tool copy (5.7).

## Open questions

1. Backend usage events ride on `settings.error_reporting_enabled` (env `ERROR_REPORTING_ENABLED`), which is off outside production and in CI. Keeping one switch means someone who turned off error reports by env also turns off MCP usage events. Plan: keep one switch and say so in the config comment. Rename to a general switch instead?
2. The client list relies on `clientInfo.name` values: Claude Code `claude-code`, Claude Desktop `claude-ai` (also through `mcp-remote`, which forwards it), Cursor something with `cursor`, VS Code `Visual Studio Code`, Windsurf something with `windsurf`. Task 3 verifies these where it can; anything unconfirmed lands in `other` until a later release. OK?
3. Prompt levels: `free-up-space` at operate (it can preview a prune but not run one below full), `restore-a-file` at operate, `set-up-backup` at manage. The alternative is listing every prompt at read and letting the text say "ask for a higher level". Plan: filter, matching rule 4 for tools.
4. Dashboard placement: an MCP panel on the Journey page, not a new tab. A tab is the alternative if the panel grows.
