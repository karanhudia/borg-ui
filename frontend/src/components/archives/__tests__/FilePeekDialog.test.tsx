import { describe, it, expect, vi, beforeEach } from 'vitest'
import { screen, fireEvent, waitFor } from '@testing-library/react'
import { renderWithProviders } from '../../../test/test-utils'
import FilePeekDialog from '../FilePeekDialog'
import type { HistoryEntry } from '../../../types/archives'

const fetchArchiveFile = vi.fn()
const mockTrackArchive = vi.fn()

vi.mock('../../../hooks/useAnalytics', () => ({
  useAnalytics: () => ({ trackArchive: mockTrackArchive, EventAction: { VIEW: 'View' } }),
}))

vi.mock('../../../services/borgApi/client', () => ({
  BorgApiClient: vi.fn(function () {
    return { fetchArchiveFile }
  }),
}))

vi.mock('../../shared/CodeEditor', () => ({
  default: ({ value, readOnly, path }: { value: string; readOnly?: boolean; path?: string }) => (
    <pre data-testid="editor" data-readonly={String(readOnly)} data-path={path}>
      {value}
    </pre>
  ),
}))

vi.mock('../../shared/CodeDiffView', () => ({
  default: ({ original, modified }: { original: string; modified: string }) => (
    <div data-testid="diff" data-original={original} data-modified={modified} />
  ),
}))

const path = 'example/app/compose.yml'

function entry(overrides: Partial<HistoryEntry> = {}): HistoryEntry {
  return {
    archive_id: 2,
    archive_name: 'nightly-2026-09-02',
    borg_id: 'ab12cd',
    series: 'nightly',
    start: '2026-09-02T02:00:00Z',
    change: 'modified',
    size_before: 10,
    size_after: 12,
    mode_changed: false,
    owner_changed: false,
    ...overrides,
  }
}

const previous = entry({
  archive_id: 1,
  archive_name: 'nightly-2026-09-01',
  borg_id: 'ef34',
  start: '2026-09-01T02:00:00Z',
  change: 'added',
})

const blob = (text: string | number[]) => ({
  data: new Blob([typeof text === 'string' ? text : new Uint8Array(text)]),
})

function renderDialog(props: Partial<React.ComponentProps<typeof FilePeekDialog>> = {}): {
  onClose: ReturnType<typeof vi.fn>
  onRestore: ReturnType<typeof vi.fn>
} {
  const onClose = vi.fn()
  const onRestore = vi.fn()
  renderWithProviders(
    <FilePeekDialog
      open
      onClose={onClose}
      repository={{ id: 7, borg_version: 1 }}
      path={path}
      entry={entry()}
      previous={null}
      onRestore={onRestore}
      {...props}
    />
  )
  return { onClose, onRestore }
}

describe('FilePeekDialog', () => {
  beforeEach(() => {
    fetchArchiveFile.mockReset()
    mockTrackArchive.mockReset()
  })

  it('reports a version whose bytes outgrew the cap the index allowed', async () => {
    fetchArchiveFile.mockResolvedValue(blob('x'.repeat(256 * 1024 + 1)))
    renderDialog()
    await screen.findByText('Only files up to 256 KB can be viewed')
    expect(mockTrackArchive).toHaveBeenCalledTimes(1)
    expect(mockTrackArchive).toHaveBeenCalledWith('View', undefined, {
      surface: 'archive_file_history',
      outcome: 'over_cap',
    })
  })

  it('reports a version that failed to load, never the path', async () => {
    fetchArchiveFile.mockRejectedValue(new Error('agent offline'))
    renderDialog()
    await screen.findByText('Could not load this version')
    expect(mockTrackArchive).toHaveBeenCalledWith('View', undefined, {
      surface: 'archive_file_history',
      outcome: 'failed',
    })
    expect(JSON.stringify(mockTrackArchive.mock.calls)).not.toContain('compose')
  })

  it('reports nothing when the version loads', async () => {
    fetchArchiveFile.mockResolvedValue(blob('a: 1'))
    renderDialog()
    await screen.findByTestId('editor')
    expect(mockTrackArchive).not.toHaveBeenCalled()
  })

  it('shows one version as read-only text', async () => {
    fetchArchiveFile.mockResolvedValue(blob('image: web:1.5\n'))
    renderDialog()
    expect(await screen.findByTestId('editor')).toHaveTextContent('image: web:1.5')
    expect(screen.getByTestId('editor').dataset.readonly).toBe('true')
    expect(fetchArchiveFile).toHaveBeenCalledTimes(1)
    expect(fetchArchiveFile).toHaveBeenCalledWith('nightly-2026-09-02', path, expect.anything())
  })

  it('lets the editor pick the language from the file name', async () => {
    fetchArchiveFile.mockResolvedValue(blob('a: 1'))
    renderDialog()
    expect((await screen.findByTestId('editor')).dataset.path).toMatch(/compose\.yml$/)
  })

  it('compares the previous version (left) with this one (right)', async () => {
    fetchArchiveFile.mockImplementation((ref: string) =>
      Promise.resolve(blob(ref === 'nightly-2026-09-01' ? 'old\n' : 'new\n'))
    )
    renderDialog({ previous })
    const diff = await screen.findByTestId('diff')
    expect(diff.dataset.original).toBe('old\n')
    expect(diff.dataset.modified).toBe('new\n')
  })

  it('fetches a Borg 2 version by archive id', async () => {
    fetchArchiveFile.mockResolvedValue(blob('x'))
    renderDialog({ repository: { id: 7, borg_version: 2 } })
    await screen.findByTestId('editor')
    expect(fetchArchiveFile).toHaveBeenCalledWith('aid:ab12cd', path, expect.anything())
  })

  it('says a binary file cannot be shown', async () => {
    fetchArchiveFile.mockResolvedValue(blob([0x50, 0x4b, 0x00, 0x01]))
    renderDialog()
    expect(await screen.findByText('This file cannot be shown as text')).toBeInTheDocument()
    expect(screen.queryByTestId('editor')).not.toBeInTheDocument()
  })

  it('says when a version could not be loaded', async () => {
    fetchArchiveFile.mockRejectedValue(new Error('agent offline'))
    renderDialog()
    expect(await screen.findByText('Could not load this version')).toBeInTheDocument()
    expect(screen.queryByRole('progressbar')).not.toBeInTheDocument()
  })

  it('says when the file is empty', async () => {
    fetchArchiveFile.mockResolvedValue(blob(''))
    renderDialog()
    expect(await screen.findByText('This file is empty')).toBeInTheDocument()
  })

  it('stops a download that outgrows the cap, whatever the index said', async () => {
    let signal: AbortSignal | undefined
    fetchArchiveFile.mockImplementation(
      (
        _ref: string,
        _path: string,
        options: {
          signal: AbortSignal
          onDownloadProgress: (event: { loaded: number; total?: number }) => void
        }
      ) => {
        signal = options.signal
        options.onDownloadProgress({ loaded: 300 * 1024 })
        return options.signal.aborted
          ? Promise.reject(Object.assign(new Error('canceled'), { name: 'CanceledError' }))
          : Promise.resolve(blob('never'))
      }
    )
    renderDialog()
    expect(await screen.findByText('Only files up to 256 KB can be viewed')).toBeInTheDocument()
    expect(signal?.aborted).toBe(true)
    expect(screen.queryByTestId('editor')).not.toBeInTheDocument()
  })

  it('refuses a downloaded body over the cap', async () => {
    fetchArchiveFile.mockResolvedValue(blob('x'.repeat(256 * 1024 + 1)))
    renderDialog()
    expect(await screen.findByText('Only files up to 256 KB can be viewed')).toBeInTheDocument()
  })

  it('fetches nothing while closed', () => {
    renderDialog({ open: false })
    expect(fetchArchiveFile).not.toHaveBeenCalled()
  })

  it('hands the version to restore and closes', async () => {
    fetchArchiveFile.mockResolvedValue(blob('x'))
    const { onClose, onRestore } = renderDialog()
    await screen.findByTestId('editor')
    fireEvent.click(screen.getByRole('button', { name: 'Restore this version' }))
    await waitFor(() => expect(onRestore).toHaveBeenCalledWith(entry()))
    expect(onClose).toHaveBeenCalled()
  })
})
