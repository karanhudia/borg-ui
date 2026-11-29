# Plan Scripts on the Source Host Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let a backup plan's plan-level pre/post library scripts run on the plan's single remote SSH source host instead of the Borg UI container.

**Architecture:** New `execution_target` column on `backup_plan_scripts` (`"server"` default, `"source"`). One shared helper resolves "the plan's single remote SSH connection" from `source_locations`; the API validates against it and the plan runner uses it to route the hook through the existing `_execute_remote_source_script`. The wizard Scripts step adds a small "Run on" select, and the payload builder drops `"source"` back to `"server"` when the plan no longer has a single host.

**Tech Stack:** FastAPI, SQLAlchemy, Alembic, pytest; React, MUI, Storybook, vitest, i18n JSON (en/de/es/it).

**Spec:** `docs/engineering/specs/2026-11-29-plan-scripts-on-source-host.md`

## Global Constraints

- Values are exactly `"server"` and `"source"`; default `"server"`, column not null.
- No em dashes in UI copy, i18n strings, comments.
- Agent hooks (`agent_script_name` set) never accept `"source"`.
- `"source"` is valid only when the plan has at least one `remote` location and every remote location shares one `source_ssh_connection_id`.
- A `"source"` hook that cannot resolve its connection at run time fails; it never falls back to the container.
- UI changes ship with a Storybook story; no committed snapshot PNGs.
- Recompute the alembic head against fetched `origin/main` right before writing the migration.

## Review Focus

- Plan saved with `"source"`, then the SSH connection is deleted: run fails the hook with a clear message (Task 2 test).
- Plan with a local path plus one remote host: `"source"` is allowed and runs on that host (Task 1 helper test).
- Plan with two remote hosts: API rejects `"source"` with 422 (Task 1 API test).
- Existing plans without the field: read back as `"server"` and run locally unchanged (Task 1 migration default + existing tests).
- User picks "source host" then removes the remote source in the wizard: saved payload carries `"server"` (Task 3 payload test).

---

### Task 1: Model, migration, shared helper, API

**Files:**
- Modify: `app/database/models.py` (class `BackupPlanScript`, near line 1055)
- Create: `app/database/alembic/versions/<rev>_add_plan_script_execution_target.py`
- Modify: `app/utils/source_locations.py`
- Modify: `app/api/backup_plans.py` (`BackupPlanScriptPayload` ~128, `_serialize_script_hook` ~470-510, `_serialize_legacy_script_hook` ~520, `_validate_script_hooks` ~1025, `_replace_script_hooks` ~1120)
- Test: `tests/unit/test_source_locations.py` (create if absent), `tests/unit/test_api_backup_plans.py`

**Interfaces:**
- Produces: `single_remote_connection_id(source_locations: list[dict]) -> Optional[int]` in `app/utils/source_locations.py`. Returns the one distinct `source_ssh_connection_id` across locations with `source_type == "remote"`, else `None` (no remote locations or more than one distinct id).
- Produces: `PLAN_SCRIPT_EXECUTION_TARGETS = ("server", "source")` in `app/api/backup_plans.py`.
- Produces: column `BackupPlanScript.execution_target = Column(String(20), nullable=False, default="server", server_default="server")`.
- Produces: API payload/response field `execution_target: str` on script hooks (response always includes it; legacy hooks serialize `"server"`).

- [ ] **Step 1: Write failing helper tests**

```python
def test_single_remote_connection_id_one_host_with_local():
    locs = [{"source_type": "local", "paths": ["/a"]},
            {"source_type": "remote", "source_ssh_connection_id": 7, "paths": ["/b"]},
            {"source_type": "remote", "source_ssh_connection_id": 7, "paths": ["/c"]}]
    assert single_remote_connection_id(locs) == 7

def test_single_remote_connection_id_two_hosts():
    locs = [{"source_type": "remote", "source_ssh_connection_id": 7},
            {"source_type": "remote", "source_ssh_connection_id": 8}]
    assert single_remote_connection_id(locs) is None

def test_single_remote_connection_id_no_remote():
    assert single_remote_connection_id([{"source_type": "local"}]) is None
    assert single_remote_connection_id([]) is None
```

- [ ] **Step 2: Write failing API tests** in `TestBackupPlan...` class that already covers `custom_run_on` (~line 860):
  - `test_script_hook_execution_target_round_trips`: create a plan with one remote location on connection C and a library hook `execution_target="source"`; GET returns `"source"`; a hook without the field returns `"server"`.
  - `test_script_hook_source_target_rejected_for_two_hosts`: two remote locations on different connections, hook `"source"`, expect 422 with `detail["key"] == "backend.errors.scripts.sourceTargetNeedsSingleHost"`.
  - `test_script_hook_source_target_rejected_for_local_plan`: local-only plan, same 422 key.
  - `test_script_hook_source_target_rejected_for_agent_hook`: hook with `agent_script_name` and `"source"`, 422 key `backend.errors.scripts.sourceTargetNotForAgentScripts`.
  - `test_script_hook_invalid_execution_target`: `"elsewhere"` returns 422 key `backend.errors.scripts.invalidExecutionTarget`.

- [ ] **Step 3: Run to see them fail**

Run: `pytest tests/unit/test_source_locations.py tests/unit/test_api_backup_plans.py -k "single_remote or execution_target or source_target" -v`
Expected: FAIL (ImportError / missing field).

- [ ] **Step 4: Implement**
  - Helper in `source_locations.py`.
  - Column on model; migration adds it with `server_default="server"` via `batch_alter_table` (SQLite), downgrade drops it.
  - `BackupPlanScriptPayload.execution_target: str = "server"`.
  - `_validate_script_hooks`: reject unknown target; reject `"source"` on agent hooks; reject `"source"` when `single_remote_connection_id(payload.source_locations or [])` is `None`. Validation runs after `payload.source_locations` is normalized (call site ~1508 is after ~1404; confirm).
  - Serialize `execution_target` in both serializers (agent branch returns `"server"`), persist it in `_replace_script_hooks`.
  - Add the three error keys to `backend.errors.scripts` in every backend locale file that holds `invalidRunCondition` (grep for it).

- [ ] **Step 5: Run tests to pass**

Run: `pytest tests/unit/test_source_locations.py tests/unit/test_api_backup_plans.py -v`
Expected: PASS, no regressions.

- [ ] **Step 6: Commit** `feat(backup-plans): store where a plan script runs`

---

### Task 2: Run "source" hooks on the source host

**Files:**
- Modify: `app/services/backup_plan_execution_service.py` (`_plan_script_hooks` ~518, `_legacy_plan_script_hooks` ~478, `_execute_plan_script_hooks` ~2417, `_execute_plan_script` ~2694 and its connection resolution ~2760-2790)
- Test: `tests/unit/test_api_backup_plans.py` (next to `test_remote_database_plan_script_runs_on_source_connection`, ~5913)

**Interfaces:**
- Consumes: `single_remote_connection_id` from Task 1; `BackupPlanScript.execution_target`.
- Produces: hook dicts carry `"execution_target"`; `_execute_plan_script(..., execution_target: str = "server")`.

- [ ] **Step 1: Write failing tests** (copy the fixture style of `test_remote_database_plan_script_runs_on_source_connection`; add a `BackupPlanScript` row directly instead of `pre_backup_script_id`):
  - `test_plan_script_with_source_target_runs_on_source_host`: plain remote file location (no database/container/app) on connection C, pre hook `execution_target="source"`. Assert `execute_script` not called, one remote call with `source_connection.id == C.id`, and `env["BORG_UI_SOURCE_HOST"] == C.host`.
  - `test_plan_script_with_server_target_stays_local_for_remote_source`: same plan, `"server"`. Assert remote mock not called, `execute_script` called once.
  - `test_plan_script_source_target_fails_when_host_unresolvable`: `"source"` hook but `source_locations` now holds two remote ids (simulates a plan changed outside the API). Assert neither mock called, run fails before backups, the `ScriptExecution` row is `failed` with an error message containing `"source host"`.

- [ ] **Step 2: Run to fail**

Run: `pytest tests/unit/test_api_backup_plans.py -k "source_target or server_target" -v`
Expected: FAIL.

- [ ] **Step 3: Implement**
  - Both hook builders add `"execution_target"` (legacy: `"server"`, explicit: `hook.execution_target or "server"`).
  - `_execute_plan_script_hooks` passes `execution_target` in `kwargs` for non-legacy hooks.
  - In `_execute_plan_script`, when `execution_target == "source"`: resolve `single_remote_connection_id(context.source_locations)`, load the `SSHConnection`; if either is missing, finish the execution as failed with message `"Plan script is set to run on the source host, but the plan has no single remote source host"` and return `(False, message)`. Otherwise use that connection and take the existing remote branch (the `if (database_remote... ) and source_connection:` condition gains `or execution_target == "source"`).

- [ ] **Step 4: Run to pass**

Run: `pytest tests/unit/test_api_backup_plans.py tests/unit/test_backup_plan_execution_ssh.py tests/unit/test_plan_post_hooks_on_failure_paths.py -v`
Expected: PASS.

- [ ] **Step 5: Commit** `feat(backup-plans): run plan scripts on the source host when asked`

---

### Task 3: Wizard "Run on" control, review line, story, docs

**Files:**
- Modify: `frontend/src/types/index.ts` (`BackupPlanScriptHook`, ~369)
- Create: `frontend/src/utils/planSourceHost.ts` + `planSourceHost.test.ts`
- Modify: `frontend/src/utils/backupPlanPayload.ts` (~431, where `script_hooks` is built)
- Create: `frontend/src/pages/backup-plans/wizard-step/ScriptRunTargetSelect.tsx` + `.stories.tsx`
- Modify: `frontend/src/pages/backup-plans/wizard-step/ScriptsStep.tsx` (props ~114; library hook row next to the run-condition control ~588)
- Modify: `frontend/src/pages/backup-plans/BackupPlanWizardStep.tsx` (~100, pass `sshConnections`)
- Modify: `frontend/src/pages/backup-plans/wizard-step/ReviewStep.tsx` (`hookLabel` ~67)
- Modify: `frontend/src/pages/backup-plans/wizard-step/ScriptsStep.stories.tsx` (add a remote single-host story)
- Modify: `frontend/src/locales/{en,de,es,it}.json` under `backupPlans.wizard.scripts`
- Modify: `docs/script-parameters.md` (new "Where scripts run" section after "Reserved Variables")
- Test: `frontend/src/utils/planSourceHost.test.ts`, payload test next to existing `backupPlanPayload` tests

**Interfaces:**
- Consumes: API field `execution_target` from Task 1.
- Produces: `type BackupPlanScriptExecutionTarget = 'server' | 'source'`; `execution_target?: BackupPlanScriptExecutionTarget | null` on `BackupPlanScriptHook`.
- Produces: `planSourceHostConnectionId(locations: SourceLocation[] | null | undefined): number | null` (TS mirror of the backend helper, same rules).
- Produces: `ScriptRunTargetSelect({ value, hostLabel, onChange, t })`: MUI `TextField select` (size small) labelled `t('backupPlans.wizard.scripts.runOn')`, options "Borg UI server" and the host label.

- [ ] **Step 1: Write failing tests**
  - `planSourceHost.test.ts`: same three cases as the Python helper tests (one host + local -> id; two hosts -> null; none -> null).
  - Payload test: a hook with `execution_target: 'source'` and locations with two remote hosts serializes `execution_target: 'server'`; with one host it stays `'source'`.

- [ ] **Step 2: Run to fail**

Run: `cd frontend && npx vitest run src/utils/planSourceHost.test.ts src/utils/backupPlanPayload.test.ts`
Expected: FAIL.

- [ ] **Step 3: Implement**
  - Helper, type, payload coercion (single choke point; no wizard effect needed).
  - `ScriptRunTargetSelect` component; render it in the library-script row of `ScriptsStep` only when `planSourceHostConnectionId(wizardState.sourceLocations)` is not null and the hook is not an agent script. Host label: connection `name`, else `username@host`.
  - `ReviewStep.hookLabel` appends ` (on <host>)` via `t('backupPlans.wizard.scripts.runsOnHost', { host })` when target is `"source"`.
  - i18n keys in all four locales: `runOn` ("Run on"), `runOnServer` ("Borg UI server"), `runsOnHost` ("on {{host}}"), `runOnHelp` ("Runs over this plan's SSH connection."). Translate for de/es/it.
  - Stories: `ScriptRunTargetSelect.stories.tsx` (server and source values); `ScriptsStep.stories.tsx` new story with one remote location and a hook set to `"source"`.
  - Docs section: default is the Borg UI server; "Source host" runs over the plan's SSH connection; only offered for plans with one remote host; not for agent plans; `BORG_UI_SOURCE_*` still injected.

- [ ] **Step 4: Run tests, lint, typecheck**

Run: `cd frontend && npx vitest run src/utils src/pages/backup-plans && npm run lint && npx tsc --noEmit`
Expected: PASS, no errors.

- [ ] **Step 5: Visual check** of the new stories in Storybook, light and dark (fnm Node 24), screenshot to scratchpad.

- [ ] **Step 6: Commit** `feat(backup-plans): choose where a plan script runs in the wizard`
