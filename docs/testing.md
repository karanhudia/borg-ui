---
title: Testing
nav_order: 11
description: "Local and CI checks for Borg UI"
permalink: /testing
---

# Testing

Run checks that match the area you changed.

## Docs

```bash
cd docs
npm ci
npm run build
```

## Frontend

```bash
cd frontend
npm install
npm run typecheck
npm run lint
npm run format:check
npm test
npm run build
```

### Storybook Visual Regression

Storybook visual snapshots are handled by a two-stage GitHub Actions workflow.
The unprivileged `Capture Storybook Visual Snapshots` workflow runs automatically
for frontend changes in both same-repository and fork pull requests. Its
screenshots are passed as an artifact to `GitHub Pages Visual Regression`, which
runs only trusted `main` code to publish the report, update the state branch,
and update the PR description. The publisher also runs on `main` pushes that
touch frontend source, stories, Storybook config, frontend scripts, or frontend
package metadata.

The workflow builds Storybook, captures screenshots with Playwright, compares
them against the baseline stored on the `visual-regression-state` branch, and
publishes a static report under `/visual/reports/pr-<number>/` on GitHub Pages.
For PR reports, tiny pixel drift below 0.1% is treated as unchanged unless the
workflow can map that screenshot to a Storybook file touched by the PR; touched
stories still appear even when their visual diff is small.
The PR description is updated with the report link plus changed, added, and
removed screenshot lists. Merging to `main` refreshes the baseline under
`/visual/baseline/` for future PRs. When a pull request is closed or merged, its
`/visual/reports/pr-<number>/` report directory is removed from GitHub Pages.

For local proof runs:

```bash
cd frontend
npm run snapshots
```

Capture uses two isolated browser workers by default and still covers every
story at desktop and mobile sizes. Set `STORYBOOK_SNAPSHOT_WORKERS=1` for a
serial diagnostic run, or an integer up to 16 to tune available CPU/memory.
Keep readiness checks enabled when changing capture scheduling.
`STORYBOOK_SNAPSHOT_SHARD=index/total` (for example `2/3`) captures one
round-robin share of the stories; pull request CI runs three shards and
merges them.

Do not commit generated PNGs from `frontend/visual-screenshots/` or
`frontend/storybook-snapshots/`.

## Backend

```bash
ruff check app tests
ruff format --check app tests
pytest
```

### PR CI selection and timing

`Tests` always starts and always reports `CI / Summary`. Only a PR whose complete
git diff contains exclusively `frontend/src/`, `frontend/.storybook/`,
`frontend/scripts/`, or `frontend/public/` changes may skip backend-only lanes.
Renames, dependency manifests, frontend/root configuration, CI, docs, backend,
and unrecognized paths select the full suite. Missing diff metadata also selects
the full suite. Push, nightly, and manual runs always run the full suite.

Frontend quality, unit coverage, builds, and the Python contract guards remain
required on every PR. The contract guards cover frontend/backend Borg routing
and security allowlist applicability; include new Python checks that read
frontend sources in the preparation job's contract guard step. Preparation also
resolves the runtime image and runs backend lint when the full suite is selected.
All three smoke suites
keep both Borg variants on every PR. An unexpected skip, cancellation, failure,
or missing job fails the summary. Security checks retain their existing scope.
Lint or contract failures remain fatal, while independent backend and smoke
tests continue when their required routing outputs and build assets are available.
Coverage combination still requires successful preparation and unit shards.

Backend unit tests use six deterministic file shards balanced by historical
runtime. All shards download the same per-run timing baseline. Missing, invalid,
or stale history falls back to collected test counts, with no tests excluded.
JUnit reports include setup, call, and teardown; `--durations=50` identifies slow
fixtures and tests. Only a fully successful `main` push saves shared history, so
the first run after introducing this feature uses count balancing. Subsequent
PRs can use the resulting measurements.

Coverage combination requires exactly six nonempty JUnit reports and six coverage
data files. Codecov uploads run directly on the frontend test and backend coverage
combination runners. Migration tests use two complete-file shards; each owns a
separate runner and PostgreSQL service, and retains both database variants.
Their assignment depends on file paths rather than parameter counts, so a new
release tag appearing between runner checkouts cannot move files between shards.

Security path checks, npm audit, pip-audit, filesystem scanning, reports, and the
summary share one runner. Every required gate must succeed; a failed gate still
allows the remaining scans and reports to run. Docker image scanning retains its
push, scheduled, and manual scope.
The audit job disables npm installation lifecycle hooks, preserving the locked
dependency tree while preventing hooks from modifying inputs to later scans.

Unit, integration, and migration JUnit reports are available as workflow
artifacts. To profile locally:

```bash
pytest tests/unit --durations=50 --junitxml=test-results/unit.xml -o junit_family=xunit1
python scripts/ci/pytest_durations.py test-results/unit.xml --output test-results/durations.json
```

API tests build one empty SQLite schema per pytest process and copy its closed
database file into a unique temporary file for each test. Every copy gets a fresh
engine/session, WAL mode and real foreign-key enforcement. Committed data, pending
writes and schema changes stay in that test's file; the template remains empty.
Non-API database fixtures and migration/upgrade tests build their schemas normally.

The shared fixed test-user credentials reuse three real bcrypt hashes per session
(viewer, admin and operator);
users and databases are still recreated per test. Password-security tests call
the production hashing code directly and retain the actual work factor.
The API fixture rolls back uncommitted test writes before real client shutdown,
so its shared SQLite session cannot block runner lease release. Shutdown still
waits for task cleanup; committed records remain available.

That session is shared by every request of a test, so requests running at the same
time must not use it. A test of concurrent requests also takes the `session_per_request`
fixture, which gives each request its own session, as production does.

New pushes cancel obsolete PR test, security, and screenshot-capture runs. The
trusted visual publisher keeps its separate serialization and permissions.

## Smoke Tests

Smoke tests need a running Borg UI instance.

The default password only lets a login replace it, so set `INITIAL_ADMIN_PASSWORD`
of the service in `docker-compose.yml` before its first start, and give the tests
the same value:

```bash
docker compose up -d --build
INITIAL_ADMIN_PASSWORD=your-secure-password python3 tests/smoke/run_core_smoke.py --url http://localhost:8081
```

Run broader suites when touching backup, restore, repository, archive, SSH, or scheduling behavior.

Some smoke tests require host capabilities or external setup:

- FUSE archive mounting tests require FUSE support.
- Remote SSH tests require SSH test configuration.
- OIDC tests require an OIDC test setup.

## What To Run

| Change              | Minimum check                        |
| ------------------- | ------------------------------------ |
| Docs only           | `cd docs && npm run build`           |
| Frontend UI         | frontend typecheck, lint, tests      |
| Backend API         | backend lint and relevant pytest     |
| Backup/restore core | relevant unit tests plus smoke tests |
| Docker/runtime      | build image and run smoke tests      |
