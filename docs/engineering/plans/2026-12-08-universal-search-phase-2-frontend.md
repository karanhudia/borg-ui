# Universal Search Phase 2 (Frontend) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A header search field (⌘K / Ctrl+K) that opens `/search?q=`, and a results page grouped by repository with the file's history and restore beside it.

**Architecture:** `GET /api/search` (phase 1) feeds a `/search` page built from small components. The selected file's history is the existing `FileHistoryPanel`; restore hands off to the Archives page through URL parameters so the existing wizard and mutation run unchanged.

**Tech Stack:** React 18, MUI, react-query, react-router, react-i18next, Vitest + Testing Library, Storybook.

**Spec:** `docs/engineering/specs/2026-09-16-pro-roadmap-search-space-source-guard.md`, section 6.5 (frontend), 6.6 (gating), 6.4 item 5 (response, including `not_searched`).

## Global Constraints

- Copy in en, de, es, it; no em dashes anywhere.
- Stories and tests use example paths only (`home/alex/...`, `docs/invoice-2024.pdf`); the `no-personal-paths` guard runs in pre-commit.
- Shared primitives: `ResponsiveDialog` (never raw `Dialog`), `SearchBox`, `UpgradePrompt`. No heavy left accent borders.
- Every new or changed component gets a story showing the changed state.
- Analytics: `trackArchive(EventAction.SEARCH, undefined, { surface: 'universal_search', plan, result_bucket })`, bucket one of `0`, `1-10`, `11-100`, `100+`. Never the query text.
- Route `/search` sits behind `ProtectedRoute requiredTab="archives"`.

## Review Focus

1. A Community user: 3 rows overall, counts per repository, one upgrade prompt, restore still works on the 3 rows, "Show all" never shown.
2. Capped counts render as lower bounds (`N+`) and `not_searched` repositories are named, never silently missing.
3. No matches anywhere: "No matches in N indexed repositories" plus the not-indexed list, never a bare empty state.
4. Restore from `/search` lands in the Archives wizard with that archive and path selected, and the parameters are cleared so a refresh does not reopen it.
5. 400px: the list fills the screen and a file's history opens full screen with a working back.

---

### Task 1: API client, row component, restore hand-off

**Files:**
- Modify: `frontend/src/types/archives.ts`, `frontend/src/services/api.ts`
- Create: `frontend/src/components/archives/SearchResultRow.tsx` (+ story), extracted from `ArchiveSearchField.tsx`'s `ResultRow`
- Modify: `frontend/src/components/archives/ArchiveSearchField.tsx` (use the extracted row)
- Modify: `frontend/src/pages/Archives.tsx`
- Test: `frontend/src/pages/__tests__/Archives.searchRestore.test.tsx`

**Interfaces (produces):**
- `UniversalSearchResponse { query, detail_locked, total_matches, total_capped, repositories: UniversalSearchRepository[], not_indexed, indexing, not_searched: RepositoryRef[], indexed_repositories: number }`, `UniversalSearchRepository { id, name, borg_version, match_count, match_count_capped, results: SearchResult[] }`; `SearchResult.present_in_latest?: boolean`.
- `searchAPI.all(q: string, perRepo?: number)` → `GET /search`.
- `SearchResultRow({ result, present, selected, onSelect })`, unchanged look.
- `restoreSearchHitUrl(repositoryId, archiveId, path)` → `/archives?repo=<id>&restore_archive=<aid>&restore_path=<path>` in `frontend/src/utils/restorePaths.ts`.

- [ ] Test first: Archives opened with `restore_archive` and `restore_path` opens the restore wizard on that archive with the path preselected once the stored archive list loads, then drops both parameters (keeps `repo`). Unknown archive id: the existing `archiveUnavailable` toast.
- [ ] Implement: an effect in `Archives.tsx` that calls the existing `handleRestoreSearchHit` once `storedArchives` is loaded, then `setSearchParams` without the two keys.
- [ ] Existing `ArchiveSearchField` tests stay green after the extraction.

### Task 2: Results page

**Files:**
- Create: `frontend/src/components/search/RepositoryResultSection.tsx`, `SearchIndexStateNotes.tsx`, `SearchTeaserCounts.tsx`, each with a story
- Create: `frontend/src/pages/Search.tsx` (+ `Search.stories.tsx`), route in `frontend/src/App.tsx`
- Test: `frontend/src/pages/__tests__/Search.test.tsx`

**Behaviour:**
- `q` comes from the URL; the page's own `SearchBox` form submits to `/search?q=`. Empty `q`: a hint and the index state lists, no request.
- Summary line: "N matches in M repositories", `N+` when `total_capped`.
- Sections: header button (name, count chip, `aria-expanded`), first expanded. Rows via `SearchResultRow` with `present = result.present_in_latest !== false`. Pro and `match_count > results.length`: "Show all N" loads `archivesAPI.search(repoId, q, 200)` into that section.
- Right pane (md and up): path, then `FileHistoryPanel` with `onRestoreEntry` navigating to `restoreSearchHitUrl` when `permissions.canDo(repoId, 'restore')`. Below md: the same pane inside `ResponsiveDialog` (full screen), closing returns to the list.
- `SearchIndexStateNotes`: not indexed, still indexing, not searched (budget), one line of explanation each.
- No matches: "No matches in N indexed repositories" (N = the response's `indexed_repositories`, which leaves out repositories the read budget never reached) plus a tip to try part of the name, plus the notes.
- Community (`detail_locked`): `SearchTeaserCounts` strip of per-repository counts, the 3 rows, one `UpgradePrompt` (`feature="archive_history"`, `surface="universal_search"`, compact). No "Show all".
- Analytics: one `Archive - Search` event per distinct submitted term once its response arrives.

- [ ] Tests first: grouping and counts, `500+`, Community teaser (rows, counts, prompt, no Show all), no-match copy with notes, Show all fetch, restore navigation target, analytics payload without the query.
- [ ] Implement until green.

### Task 3: Header field

**Files:**
- Create: `frontend/src/components/search/HeaderSearchField.tsx` (+ story), placed in `AppHeader.tsx` before the spacer's right-hand items
- Test: `frontend/src/components/search/__tests__/HeaderSearchField.test.tsx`

- [ ] Tests first: Enter navigates to `/search?q=<encoded>`; ⌘K and Ctrl+K focus it; blank Enter does nothing; below `sm` an icon button (aria-label) opens the field.
- [ ] Implement; shown only when the user has the archives tab.

### Task 4: Copy, docs, verification

- [ ] `search.*` keys in en, de, es, it, all used keys present in every locale (locale parity test).
- [ ] `docs/usage-guide.md`: "Search Your Backups" next to Browse Archives; `docs/navigation.md` if it lists header controls.
- [ ] Analytics catalog: confirm `Archive - Search` exists in `docs/engineering/specs/2026-10-21-analytics-journey-events.md`; add `universal_search` surface there.
- [ ] `npm run typecheck`, `npm run lint`, `npx vitest run` for touched areas, Storybook screenshots light, dark and 400px.
