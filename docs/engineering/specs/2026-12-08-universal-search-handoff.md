# Handoff: universal search (Pro)

**Date:** 2026-12-08
**Status:** Picked, not designed. Next step is brainstorming, then a design section.
**Parent spec:** `docs/engineering/specs/2026-09-16-pro-roadmap-search-space-source-guard.md`, section 1 (the only undesigned Pro item left besides the empty-source guard).

## Why this one

Goal: more Pro subscriptions.

- **It sells at the moment of pain.** Users don't want backups, they want a file back. "Where is `invoice-2024.pdf`, and which archive still has the good version?" is a question every user eventually asks. Today they ask it one repository at a time.
- **Its value grows with fleet size, and so does willingness to pay.** Evidence: a Spanish homelab podcast (Desde el Reloj, 2026-01-02, youtube `_mcHLHKzIqM`) shows a user running Borg UI on 5 Raspberry Pis plus a VPS, all backing up to one TrueNAS. Searching one repo is a convenience; searching 6 hosts and hundreds of archives is a feature.
- **No competitor has it.** Vorta, Pika, borgmatic and Zerobyte have no cross-repo index. It extends the "what is in my backups" line (archive history, space family) that users love.
- **Rejected for now:** fleet overview (agents are Community and central management is Enterprise, so a Pro version would mean re-gating), empty-source guard (invisible until it fires, so it's a weak conversion trigger), Vault (parked after 0 signups).

## Check the data first (30 minutes)

`PlanGate` and the search teaser emit `feature_blocked` events through `useFeatureAnalytics.trackFeatureBlocked` (feature, surface, operation). Before designing, query BigQuery (see `borg-ui-analytics` `docs/STATUS.md`) for the last 60 days:

- `feature_blocked` counts by feature and surface, especially `archive_history` on the search surface.
- Do installs that hit the search teaser convert to paid more often than those that don't? (`v_paid_orders`; manual licences are excluded there on purpose.)

If search-teaser hits are near zero, raise that before building. It might mean discovery is the problem, not the feature.

## What already exists (verified on origin/main e026acb0b)

- **Per-repository filename search:** `GET /api/repositories/{repo_id}/search?q=&limit=` in `app/api/archive_index.py` (`search_paths`, ~line 1185). It runs a case-insensitive `LIKE` over `ArchiveChange.path`, joins `Archive`, and groups by path with first/last seen, archive count, series and `present_in_latest`. The docstring lists FTS5 as a follow-up.
- **Index semantics:** the first archive of a series is a full listing and later archives store changes, so every path is covered once a series is indexed. Indexing runs on every plan for repositories in full index mode; the plan only gates reading the results (`history_enabled`), which is why Community can get a teaser. Repos without an index return nothing and should say so, not show "no results".
- **Gating is already teaser-shaped:** feature key `archive_history` (`app/core/features.py:30`, `frontend/src/core/features.ts:20`). Community gets `TEASER_SEARCH_ROWS = 3` rows plus a `match_count` capped at `TEASER_SEARCH_COUNT_CAP = 500`, with `detail_locked: true`. Reuse this pattern; don't invent a new gate.
- **Authorization:** `_repo(db, user, repo_id, role="viewer")` in the same file. A cross-repo search must only touch repositories the user can view (RBAC, Enterprise).
- **Frontend:** `api.ts:885` `search(repositoryId, q, limit)`, `components/archives/ArchiveSearchField.tsx` (+ story), used in `pages/Archives.tsx`.
- **MCP:** the `search_files` tool in `app/mcp/tools/archives.py` (~line 298) loops over repositories and calls the per-repo route. It should switch to the new endpoint once that exists.

## Proposed v1 scope (confirm in brainstorming)

1. `GET /api/search?q=&limit=`: one query across every repository the user can view. Results grouped by repository, then series, with the same per-path fields as today. Include repos that are not indexed as a separate "not indexed" list, so silence is never mistaken for "not found".
2. A global entry point in the UI (header search or a Search page; this is the main UX question). Results link to the existing file history and the restore flow.
3. **Gating:** Community runs the same query and sees total matches per repository plus the 3 teaser rows. Pro sees everything. Restore stays free everywhere; never gate getting a file back.
4. **Content peek** for small text files (on-demand extract, size cap, text-only), if brainstorming keeps it in v1. Otherwise it's phase 2.
5. Later: search across remote clients/agents, FTS5.

## Open questions for brainstorming

- Entry point and result layout (header box vs page; how to show a path that exists in 4 repos).
- Performance: `LIKE '%q%'` per repo is fine for one repo. Across N repos, is it one query with `repository_id IN (...)`, or FTS5 now? Measure on a large index before choosing.
- Content peek: agent-managed and SSH repos need extraction through the existing borg routing (`app.core.borg_router`). Decide size cap, binary detection, and which permission is required (viewer vs operator).
- Borg 2: v2 lives behind `/api/v2/` with hard separation. Never add `borg_version` branching in v1 files. Decide whether v2 repos are in v1 scope.
- Do counts per repository leak the names of repos the user can't see? (They must not.)

## How to work it

- Superpowers flow: `superpowers:brainstorming`, then write the design as a new section in the parent spec (with a progress table like section 5.1 there), then `superpowers:writing-plans` with plans under `docs/engineering/plans/2026-12-xx-universal-search-phase-<n>-<slug>.md`.
- Use a worktree, branch `feat/universal-search-phase-<n>` from `main`. Use TDD.
- UI: run `ui-ux-pro-max` first. Use shared components (`ResponsiveDialog`, `RichSelect` etc.). Every new or changed component gets a Storybook story, verified light and dark at 400px before pushing.
- Localize all 4 locales (en, de, es, it) for the whole journey. Rerun `scripts/extract_backend_strings.py` if backend error keys are added.
- No em dashes in copy. No real paths in fixtures or stories (the guard script enforces this).
- If a migration is needed (e.g. FTS5), recompute alembic heads against a freshly fetched `origin/main` first.
- If navigation or the sidebar changes, update the user docs in the same PR.
- Review loop: local CodeRabbit, fix, re-review, push only on zero findings.
