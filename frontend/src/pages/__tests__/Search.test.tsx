import { beforeEach, describe, expect, it, vi } from 'vitest'
import { renderWithProviders, screen, userEvent, waitFor } from '../../test/test-utils'
import Search from '../Search'
import * as apiModule from '../../services/api'
import type { SearchResult, UniversalSearchResponse } from '../../types/archives'

const trackArchive = vi.fn()

vi.mock('../../services/api', () => ({
  searchAPI: { all: vi.fn() },
  archivesAPI: { search: vi.fn() },
}))

vi.mock('../../hooks/useAnalytics', () => ({
  useAnalytics: () => ({ trackArchive, EventAction: { SEARCH: 'Search' } }),
}))

vi.mock('../../hooks/usePlan', () => ({
  usePlan: () => ({ plan: 'pro' }),
}))

const permissionState = vi.hoisted(() => ({ canRestore: true }))
vi.mock('../../hooks/usePermissions', () => ({
  usePermissions: () => ({
    canDo: (_id: number, action: string) => action !== 'restore' || permissionState.canRestore,
  }),
}))

vi.mock('../../components/archives/FileHistoryPanel', () => ({
  default: ({
    path,
    onRestoreEntry,
  }: {
    path: string
    onRestoreEntry?: (entry: { archive_id: number }) => void
  }) => (
    <div data-testid="history">
      {path}
      {onRestoreEntry && (
        <button onClick={() => onRestoreEntry({ archive_id: 7 })}>Restore version</button>
      )}
    </div>
  ),
}))

vi.mock('../../components/UpgradePrompt', () => ({
  default: ({ surface }: { surface: string }) => <div>Upgrade prompt {surface}</div>,
}))

function row(path: string, extra: Partial<SearchResult> = {}): SearchResult {
  return {
    path,
    first_seen_archive_id: 1,
    first_seen: '2026-09-01T02:00:00Z',
    last_seen_archive_id: 3,
    last_seen: '2026-09-03T02:00:00Z',
    archive_count: 3,
    series: 'daily',
    present_in_latest: true,
    restore_archive_id: 3,
    ...extra,
  }
}

function response(extra: Partial<UniversalSearchResponse> = {}): UniversalSearchResponse {
  return {
    query: 'invoice',
    detail_locked: false,
    total_matches: 8,
    total_capped: false,
    indexed_repositories: 3,
    repositories: [
      {
        id: 1,
        name: 'Kitchen',
        borg_version: 1,
        match_count: 6,
        match_count_capped: false,
        results: [row('docs/invoice-2024.pdf'), row('docs/invoice-2023.pdf')],
      },
      {
        id: 2,
        name: 'Garage',
        borg_version: 2,
        match_count: 2,
        match_count_capped: false,
        results: [row('scans/invoice-old.pdf', { present_in_latest: false })],
      },
    ],
    not_indexed: [{ id: 3, name: 'Attic' }],
    indexing: [],
    not_searched: [],
    ...extra,
  }
}

function serve(body: UniversalSearchResponse) {
  vi.mocked(apiModule.searchAPI.all).mockResolvedValue({ data: body } as never)
}

describe('Search page', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    permissionState.canRestore = true
  })

  it('groups matches by repository, the first one open', async () => {
    serve(response())
    renderWithProviders(<Search />, { initialRoute: '/search?q=invoice' })

    expect(await screen.findByTestId('search-result-docs/invoice-2024.pdf')).toBeInTheDocument()
    expect(screen.getByText('8 matches in 2 repositories')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /Kitchen/ })).toHaveAttribute('aria-expanded', 'true')
    expect(screen.getByRole('button', { name: /Garage/ })).toHaveAttribute('aria-expanded', 'false')
    expect(apiModule.searchAPI.all).toHaveBeenCalledWith('invoice', 5)
  })

  it('reads capped counts as floors and names repositories it never reached', async () => {
    serve(
      response({
        total_matches: 500,
        total_capped: true,
        not_searched: [{ id: 4, name: 'Photos' }],
      })
    )
    renderWithProviders(<Search />, { initialRoute: '/search?q=invoice' })

    expect(await screen.findByText('500+ matches in 2 repositories')).toBeInTheDocument()
    expect(screen.getByText(/Photos/)).toBeInTheDocument()
  })

  it('says how many repositories it searched when nothing matches', async () => {
    serve(response({ total_matches: 0, repositories: [] }))
    renderWithProviders(<Search />, { initialRoute: '/search?q=invoice' })

    expect(await screen.findByText('No matches in 3 indexed repositories')).toBeInTheDocument()
    expect(screen.getByText(/Attic/)).toBeInTheDocument()
  })

  it('loads the rest of a repository on Show all', async () => {
    serve(response())
    vi.mocked(apiModule.archivesAPI.search).mockResolvedValue({
      data: { query: 'invoice', results: [row('docs/a-invoice.pdf')], truncated: false },
    } as never)
    const user = userEvent.setup()
    renderWithProviders(<Search />, { initialRoute: '/search?q=invoice' })

    await user.click(await screen.findByRole('button', { name: 'Show all 6' }))

    expect(await screen.findByTestId('search-result-docs/a-invoice.pdf')).toBeInTheDocument()
    expect(apiModule.archivesAPI.search).toHaveBeenCalledWith(1, 'invoice', 200)
  })

  it('offers Show all when a capped count equals the rows shown', async () => {
    const base = response()
    serve({
      ...base,
      repositories: [
        { ...base.repositories[0], match_count: 2, match_count_capped: true },
        ...base.repositories.slice(1),
      ],
    })
    renderWithProviders(<Search />, { initialRoute: '/search?q=invoice' })

    expect(await screen.findByRole('button', { name: 'Show all 2+' })).toBeInTheDocument()
  })

  it('offers a retry when Show all fails, keeping the first rows', async () => {
    serve(response())
    vi.mocked(apiModule.archivesAPI.search)
      .mockRejectedValueOnce(new Error('boom'))
      .mockResolvedValueOnce({
        data: { query: 'invoice', results: [row('docs/a-invoice.pdf')], truncated: false },
      } as never)
    const user = userEvent.setup()
    renderWithProviders(<Search />, { initialRoute: '/search?q=invoice' })

    await user.click(await screen.findByRole('button', { name: 'Show all 6' }))

    expect(await screen.findByText('Could not load every match.')).toBeInTheDocument()
    expect(screen.getByTestId('search-result-docs/invoice-2024.pdf')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Try again' }))
    expect(await screen.findByTestId('search-result-docs/a-invoice.pdf')).toBeInTheDocument()
  })

  it('lets Community restore the newest version of a teaser row', async () => {
    serve(response({ detail_locked: true }))
    const user = userEvent.setup()
    renderWithProviders(<Search />, { initialRoute: '/search?q=invoice' })

    await user.click(await screen.findByTestId('search-result-docs/invoice-2024.pdf'))
    await user.click(await screen.findByRole('button', { name: 'Restore newest version' }))

    await waitFor(() => {
      const params = new URLSearchParams(window.location.search)
      expect(window.location.pathname).toBe('/archives')
      expect(params.get('restore_archive')).toBe('3')
      expect(params.get('restore_path')).toBe('docs/invoice-2024.pdf')
    })
  })

  it('restores a removed file from the last archive that held it', async () => {
    const base = response({ detail_locked: true })
    serve({
      ...base,
      repositories: [
        {
          ...base.repositories[0],
          results: [
            row('docs/invoice-old.pdf', { present_in_latest: false, restore_archive_id: 2 }),
          ],
        },
      ],
    })
    const user = userEvent.setup()
    renderWithProviders(<Search />, { initialRoute: '/search?q=invoice' })

    await user.click(await screen.findByTestId('search-result-docs/invoice-old.pdf'))
    await user.click(await screen.findByRole('button', { name: 'Restore newest version' }))

    await waitFor(() =>
      expect(new URLSearchParams(window.location.search).get('restore_archive')).toBe('2')
    )
  })

  it('offers Pro no extra restore button beside the history', async () => {
    serve(response())
    const user = userEvent.setup()
    renderWithProviders(<Search />, { initialRoute: '/search?q=invoice' })

    await user.click(await screen.findByTestId('search-result-docs/invoice-2024.pdf'))
    expect(await screen.findByTestId('history')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Restore newest version' })).not.toBeInTheDocument()
  })

  it('lets Community fold a repository section', async () => {
    serve(response({ detail_locked: true }))
    const user = userEvent.setup()
    renderWithProviders(<Search />, { initialRoute: '/search?q=invoice' })

    const header = await screen.findByRole('button', { name: /Kitchen/, expanded: true })
    await user.click(header)

    expect(header).toHaveAttribute('aria-expanded', 'false')
  })

  it('shows Community the teaser: counts, rows, one prompt, no Show all', async () => {
    serve(response({ detail_locked: true }))
    renderWithProviders(<Search />, { initialRoute: '/search?q=invoice' })

    expect(await screen.findByText('Upgrade prompt universal_search')).toBeInTheDocument()
    expect(screen.getByText('Kitchen · 6')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /Show all/ })).not.toBeInTheDocument()
  })

  it('hands a restore to the Archives wizard', async () => {
    serve(response())
    const user = userEvent.setup()
    renderWithProviders(<Search />, { initialRoute: '/search?q=invoice' })

    await user.click(await screen.findByTestId('search-result-docs/invoice-2024.pdf'))
    await user.click(await screen.findByRole('button', { name: 'Restore version' }))

    await waitFor(() => {
      expect(window.location.pathname).toBe('/archives')
      const params = new URLSearchParams(window.location.search)
      expect(params.get('repo')).toBe('1')
      expect(params.get('restore_archive')).toBe('7')
      expect(params.get('restore_path')).toBe('docs/invoice-2024.pdf')
    })
  })

  it('offers no restore to a user who cannot restore', async () => {
    permissionState.canRestore = false
    serve(response())
    const user = userEvent.setup()
    renderWithProviders(<Search />, { initialRoute: '/search?q=invoice' })

    await user.click(await screen.findByTestId('search-result-docs/invoice-2024.pdf'))

    expect(await screen.findByTestId('history')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Restore version' })).not.toBeInTheDocument()
  })

  it('tracks the search with a bucketed count and never the query', async () => {
    serve(response())
    renderWithProviders(<Search />, { initialRoute: '/search?q=invoice' })

    await waitFor(() =>
      expect(trackArchive).toHaveBeenCalledWith('Search', undefined, {
        surface: 'universal_search',
        plan: 'pro',
        result_bucket: '1-10',
      })
    )
    expect(JSON.stringify(trackArchive.mock.calls)).not.toContain('invoice')
  })

  it('tracks each distinct term once, even when the user comes back to it', async () => {
    vi.mocked(apiModule.searchAPI.all).mockImplementation(
      (q: string) => Promise.resolve({ data: response({ query: q }) }) as never
    )
    const user = userEvent.setup()
    renderWithProviders(<Search />, { initialRoute: '/search?q=invoice' })
    await waitFor(() => expect(trackArchive).toHaveBeenCalledTimes(1))

    for (const term of ['tax', 'invoice']) {
      const box = screen.getAllByRole('textbox')[0]
      await user.clear(box)
      await user.type(box, `${term}{Enter}`)
      await waitFor(() => expect(new URLSearchParams(window.location.search).get('q')).toBe(term))
      await screen.findAllByText('Kitchen')
    }

    await waitFor(() => expect(apiModule.searchAPI.all).toHaveBeenCalledWith('invoice', 5))
    expect(trackArchive).toHaveBeenCalledTimes(2)
  })

  it('asks for a term and sends nothing without one', async () => {
    renderWithProviders(<Search />, { initialRoute: '/search' })

    expect(await screen.findByText(/Search every backup/)).toBeInTheDocument()
    expect(apiModule.searchAPI.all).not.toHaveBeenCalled()
  })
})
