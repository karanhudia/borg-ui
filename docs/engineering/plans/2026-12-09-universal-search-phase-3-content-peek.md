# Universal search phase 3: content peek Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** From any file history pane, view a small text file at one version, or diff it against the previous version, before restoring.

**Architecture:** No new route. The history response gains `borg_id` per entry so Borg 2 archives can be addressed. The browser fetches the version through the existing download (`BorgApiClient.fetchArchiveFile`), only when the index says it is at most 256 KB, rejects binary content, and renders with Monaco (already installed): a read-only editor for view, `DiffEditor` for compare.

**Tech Stack:** FastAPI (one field), React 19 + MUI, `@monaco-editor/react`, TanStack Query, Vitest, Storybook.

**Spec:** `docs/engineering/specs/2026-09-16-pro-roadmap-search-space-source-guard.md`, section 6.10 (also 6.2, 6.6, Appendix B).

## Global Constraints

- No new permission, no new feature key, restore never gated (6.6, 6.10).
- `PEEK_MAX_BYTES = 256 * 1024`, checked against `size_after` from the index before any fetch.
- Binary: a NUL byte in the first 8 KB, or `new TextDecoder('utf-8', { fatal: true })` throwing.
- No `borg_version` branching in v1 backend files. The frontend picks the archive reference the same way `ArchiveFilesTab.tsx:139` does: Borg 2 `aid:<borg_id>`, Borg 1 the archive name.
- Raw MUI `Dialog` is not allowed: use `shared/ResponsiveDialog`. Monaco stays wrapped in `components/shared/`.
- Copy in en, de, es, it for the whole journey. No em dashes. Example paths only in stories and tests.
- Analytics never carries the path.

## Review Focus

1. A Borg 2 repository with two archives of the same name in different series: the peek must fetch by `aid:<borg_id>`, not by name (a name returns a 0-byte file). Test in Task 2.
2. An entry whose `size_after` is `null` (older index rows) or `change` is `summary`/`removed`: no fetch, the disabled reason shown. Test in Task 2.
3. A file exactly at 256 KB is allowed, one byte over is not. Test in Task 2.
4. A download that fails (agent offline, 404, 5xx with a blob body): the dialog shows the failed state, not an endless spinner. Test in Task 4.
5. A Latin-1 or UTF-16 text file decodes as "binary": acceptable for v1, the copy says "cannot be shown as text", not "binary file" alone. Test in Task 2 (UTF-16 with NULs is binary).

---

### Task 1: History entries carry `borg_id`

**Files:**
- Modify: `app/api/archive_index.py` (the `ascending` list in the `/{repo_id}/history` route, ~line 1040)
- Modify: `frontend/src/types/archives.ts:158` (`HistoryEntry`)
- Test: `tests/unit/test_api_archive_index.py` (next to the history tests at ~line 1476)

**Interfaces:**
- Produces: each history entry has `"borg_id": str`; `HistoryEntry.borg_id: string`.

- [ ] **Step 1: Write the failing test** `test_history_entries_carry_borg_id`: build a repository with one indexed archive (reuse the fixture the test at ~line 1476 uses), GET `/api/repositories/{id}/history?path=...`, assert `entries[0]["borg_id"] == archive.borg_id`.
- [ ] **Step 2: Run** `pytest tests/unit/test_api_archive_index.py -k borg_id -v`. Expected: FAIL with `KeyError: 'borg_id'`.
- [ ] **Step 3: Add** `"borg_id": a.borg_id` to the entry dict, and `borg_id: string` to `HistoryEntry`. Add `borg_id` to every `HistoryEntry` fixture the TypeScript compiler flags (stories, tests, `FileHistoryPreview.tsx`); use hex-looking example values.
- [ ] **Step 4: Run** the test again, then `pytest tests/unit/test_api_archive_index.py -q` and `cd frontend && npm run typecheck`. Expected: all pass.
- [ ] **Step 5: Commit** `feat(history): include the archive's borg id in file history entries`.

### Task 2: Peek helpers

**Files:**
- Create: `frontend/src/components/archives/filePeek.ts`
- Test: `frontend/src/components/archives/__tests__/filePeek.test.ts`

**Interfaces:**
- Consumes: `HistoryEntry` (with `borg_id`), `getBorgVersion` from `utils/repoCapabilities`.
- Produces:
  - `export const PEEK_MAX_BYTES = 256 * 1024`
  - `export type PeekBlock = 'too_large' | 'size_unknown'`
  - `export function peekState(entry: HistoryEntry): 'ok' | PeekBlock | 'none'`: `none` unless `change` is `added` or `modified`; `size_unknown` when `size_after == null`; `too_large` when `size_after > PEEK_MAX_BYTES`.
  - `export function previousVersion(entries: HistoryEntry[], entry: HistoryEntry): HistoryEntry | null`: nearest entry strictly older by `start` (tie: smaller `archive_id`), same `series`, `change` `added` or `modified`, that is itself viewable (spec 6.10; versions over the cap are skipped). If a `removed` entry of the same series lies between them, return `null` (the file was gone, so "previous" would mislead). Implemented as `previousVersions(entries)`, one map per history (PR #1695 review).
  - `export function peekArchiveRef(repository: { borg_version?: number | null }, entry: HistoryEntry): string`: `aid:${entry.borg_id}` for Borg 2, else `entry.archive_name`.
  - `export function decodePeekText(buffer: ArrayBuffer): string | null`: `null` for binary per Global Constraints.

- [ ] **Step 1: Write the failing tests:**
  - `peekState`: `modified` at `262144` → `'ok'`; at `262145` → `'too_large'`; `size_after: null` → `'size_unknown'`; `removed` and `summary` → `'none'`.
  - `previousVersion`: picks the nearest older `modified` in the same series; skips another series' entry; returns `null` for the oldest; returns `null` when a `removed` sits between.
  - `peekArchiveRef`: `{ borg_version: 2 }` → `'aid:ab12…'`; `{ borg_version: 1 }` and `{}` → the name.
  - `decodePeekText`: `'hello\n'` bytes → `'hello\n'`; bytes with a `0x00` → `null`; invalid UTF-8 (`[0xff, 0xfe, 0x41]`) → `null`; UTF-16LE `'hi'` (contains NULs) → `null`; empty buffer → `''`.
- [ ] **Step 2: Run** `cd frontend && npx vitest run src/components/archives/__tests__/filePeek.test.ts`. Expected: FAIL, module not found.
- [ ] **Step 3: Implement** the five exports in `filePeek.ts`.
- [ ] **Step 4: Run** the tests. Expected: PASS.
- [ ] **Step 5: Commit** `feat(peek): eligibility, previous version and decoding helpers`.

### Task 3: Read-only and diff views in the shared editor

**Files:**
- Modify: `frontend/src/components/shared/CodeEditor.tsx` (make `onChange` optional; add `readOnly?: boolean`, passed to Monaco `options.readOnly` and `domReadOnly`)
- Create: `frontend/src/components/shared/CodeDiffView.tsx`
- Test: `frontend/src/components/shared/__tests__/CodeDiffView.test.tsx`
- Story: `frontend/src/components/shared/CodeDiffView.stories.tsx`

**Interfaces:**
- Produces: `CodeEditor` accepts `readOnly` with no `onChange`. `export default function CodeDiffView({ original, modified, path, height }: { original: string; modified: string; path: string; height?: string })`: Monaco `DiffEditor`, read-only, `renderSideBySide` off below the `sm` breakpoint (inline diff on phones), language from Monaco's own detection by passing `originalModelPath`/`modifiedModelPath` built from `path`, theme matching `CodeEditor`'s choice for light and dark.

- [ ] **Step 1: Write the failing test** with `vi.mock('@monaco-editor/react', ...)` exposing `DiffEditor` as a stub that renders its `original`, `modified` and `options` as data attributes: assert both texts reach it, `options.readOnly === true`, and `renderSideBySide === false` when `useMediaQuery` reports a phone (mock as in `ResponsiveDialog.test.tsx`).
- [ ] **Step 2: Run** `npx vitest run src/components/shared/__tests__/CodeDiffView.test.tsx`. Expected: FAIL.
- [ ] **Step 3: Implement** `CodeDiffView` and the `CodeEditor` changes. Existing `CodeEditor` callers must compile unchanged.
- [ ] **Step 4: Run** the test and `npm run typecheck`. Expected: PASS.
- [ ] **Step 5: Story** with a small `docker-compose.yml`-style before and after (example content only).
- [ ] **Step 6: Commit** `feat(shared): read-only code editor and code diff view`.

### Task 4: Peek dialog

**Files:**
- Create: `frontend/src/components/archives/FilePeekDialog.tsx`
- Test: `frontend/src/components/archives/__tests__/FilePeekDialog.test.tsx`
- Story: `frontend/src/components/archives/FilePeekDialog.stories.tsx`
- Modify: `frontend/src/locales/{en,de,es,it}.json` (`archives.files.peek.*`)

**Interfaces:**
- Consumes: Task 2 helpers, Task 3 components, `BorgApiClient.fetchArchiveFile(archiveRef, path)` (blob response), `ResponsiveDialog`.
- Produces: `export default function FilePeekDialog(props: { open: boolean; onClose: () => void; repository: PeekRepository; path: string; entry: HistoryEntry; previous: HistoryEntry | null; onRestore?: (entry: HistoryEntry) => void })` where `export type PeekRepository = Pick<Repository, 'id'> & { borg_version?: number | null; execution_target?: Repository['execution_target'] }` (exported from `filePeek.ts`; widen the `BorgApiClient` constructor parameter to accept it if the type does not fit). `previous` non-null means compare mode.

Behaviour: one `useQuery` per version, key `['file-peek', repository.id, borg_id, path]`, enabled only while `open`, `retry: false`, `staleTime: Infinity` (an archived version never changes). Response blob → `arrayBuffer()` → `decodePeekText`. Title: the path's basename; subtitle: archive date, or "older date → newer date" when comparing. Body states, in this order: loading; failed (`archives.files.peek.failed`); either side binary (`archives.files.peek.notText`); empty file with no compare (`archives.files.peek.empty`); otherwise `CodeEditor readOnly` or `CodeDiffView`. Actions: "Restore this version" when `onRestore` is given (calls it with `entry` and closes), "Close".

English copy (translate for de, es, it):
- `peek.view`: "View"
- `peek.compare`: "Compare with previous"
- `peek.tooLarge`: "Only files up to 256 KB can be viewed"
- `peek.sizeUnknown`: "Size unknown for this version, so it cannot be viewed"
- `peek.notText`: "This file cannot be shown as text"
- `peek.empty`: "This file is empty"
- `peek.failed`: "Could not load this version"
- `peek.restore`: "Restore this version"

- [ ] **Step 1: Write the failing tests** (mock `fetchArchiveFile` and the two shared editors):
  - view mode: fetches once with `peekArchiveRef` and the path, renders the decoded text in the read-only editor.
  - compare mode: fetches both versions, passes older as `original`, newer as `modified`.
  - Borg 2 repository: the fetch gets `aid:<borg_id>`.
  - binary response → "This file cannot be shown as text", no editor.
  - rejected fetch → "Could not load this version", no spinner left.
  - not open → no fetch.
  - "Restore this version" calls `onRestore(entry)` and `onClose`.
- [ ] **Step 2: Run** `npx vitest run src/components/archives/__tests__/FilePeekDialog.test.tsx`. Expected: FAIL.
- [ ] **Step 3: Implement** the dialog and the locale keys in all four files.
- [ ] **Step 4: Run** the tests and `npm run check:locales`. Expected: PASS.
- [ ] **Step 5: Stories**: View, Compare, NotText, Failed, Loading (mock the client as existing archive stories do).
- [ ] **Step 6: Commit** `feat(peek): view and compare dialog for archived file versions`.

### Task 5: Wire it into the history pane, analytics, docs

**Files:**
- Modify: `frontend/src/components/archives/FileHistoryEntryLine.tsx` (optional `onView?: (entry) => void`, `onCompare?: (entry) => void`, `peekBlock?: PeekBlock | null`, `canCompare?: boolean`)
- Modify: `frontend/src/components/archives/FileHistoryPanel.tsx` (optional prop `repository?: PeekRepository`; owns the dialog state)
- Modify: `frontend/src/pages/Search.tsx` (pass `{ id, borg_version }` from the selected search repository into `HistoryPane` and the panel)
- Modify: `frontend/src/components/archives/ArchiveFileDetailsPane.tsx`, `frontend/src/components/archives/ArchiveSearchField.tsx` (pass the repository they already have)
- Modify: `docs/usage-guide.md` (one paragraph after "Search Your Backups", ~line 323)
- Modify: `docs/engineering/specs/2026-10-21-analytics-journey-events.md` (row next to the search one, ~line 146)
- Test: `frontend/src/components/archives/__tests__/FileHistoryPanel.test.tsx`
- Story: update `FileHistoryPanel.stories.tsx` with entries at 2 KB, 300 KB and unknown size.

**Interfaces:**
- Consumes: Tasks 2 and 4.

Behaviour: on each entry line, when `repository` is given and `peekState(entry) !== 'none'`: "View" (disabled with a tooltip carrying `peek.tooLarge` or `peek.sizeUnknown` when blocked; wrap the disabled button in a `span` so the tooltip fires) and "Compare with previous", shown only when `previousVersion` returns an entry and both are `'ok'`. Without `repository`, the line is unchanged (locked preview and other callers stay as they are). Clicking opens `FilePeekDialog` with `onRestore` set to the panel's `onRestoreEntry`. Analytics on open: `trackArchive(EventAction.VIEW, undefined, { surface: 'file_history', mode: 'view' | 'compare' })`.

Docs paragraph (en): "Pick a file in the results to see its versions. For text files up to 256 KB, View shows a version's contents and Compare with previous shows what changed since the version before it, so you can pick the right one before restoring."

- [ ] **Step 1: Write the failing tests** in `FileHistoryPanel.test.tsx`:
  - with `repository`, a 2 KB `modified` entry shows "View"; clicking it opens the dialog (mock `FilePeekDialog` to render its props).
  - a 300 KB entry shows a disabled "View"; hovering shows "Only files up to 256 KB can be viewed".
  - "Compare with previous" appears on the newer of two eligible versions, not on the oldest.
  - without `repository`, no "View" button.
  - opening fires `trackArchive` with `surface: 'file_history'` and `mode`, and no path.
- [ ] **Step 2: Run** `npx vitest run src/components/archives/__tests__/FileHistoryPanel.test.tsx`. Expected: FAIL.
- [ ] **Step 3: Implement** the line, the panel and the three call sites, the docs paragraph and the catalog row.
- [ ] **Step 4: Verify:** `npm run typecheck && npm run lint && npx vitest run && npm run check:locales && npm run format:check`; `ruff check app && pytest tests/unit/test_api_archive_index.py -q`. Expected: all green.
- [ ] **Step 5: Visual check:** Storybook for `FilePeekDialog`, `CodeDiffView` and `FileHistoryPanel`, light, dark and 400px, screenshots before any push.
- [ ] **Step 6: Commit** `feat(peek): view and compare from file history`.
