import { QueryClient } from '@tanstack/react-query'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { renderWithProviders, screen, userEvent, waitFor } from '../../test/test-utils'
import Archives from '../Archives'
import * as apiModule from '../../services/api'
import { toast } from 'react-hot-toast'

const trackArchive = vi.fn()
const listStoredMock = vi.fn()
const borgGetInfoMock = vi.fn()
const borgDeleteArchiveMock = vi.fn()
const { downloadArchiveFileMock } = vi.hoisted(() => ({ downloadArchiveFileMock: vi.fn() }))

vi.mock('../../components/RepositorySelectorCard', () => ({
  default: ({ onChange }: { onChange: (id: number | string) => void }) => (
    <button onClick={() => onChange('1')}>Select Repo</button>
  ),
}))

vi.mock('../../components/RepositoryStats', () => ({
  default: ({ freeSpaceHref }: { freeSpaceHref?: string }) => <div>Stats {freeSpaceHref}</div>,
}))
vi.mock('../../components/LastRestoreSection', () => ({ default: () => null }))
vi.mock('../../components/LockErrorDialog', () => ({ default: () => null }))

vi.mock('../../components/ArchivesList', () => ({
  default: ({
    onViewArchive,
    onRestoreArchive,
    onMountArchive,
    onDeleteArchive,
  }: {
    onViewArchive: (archive: { id: string; name: string; start: string }) => void
    onRestoreArchive?: (archive: { id: string; name: string; start: string }) => void
    onMountArchive: (archive: { id: string; name: string; start: string }) => void
    onDeleteArchive: (archive: { id: string; name: string; start: string }) => void
  }) => {
    const archive = { id: 'a1', name: 'archive-1', start: '2026-01-01T00:00:00Z' }
    return (
      <div>
        <button onClick={() => onViewArchive(archive)}>View Archive</button>
        {onRestoreArchive && (
          <button onClick={() => onRestoreArchive(archive)}>Restore Archive</button>
        )}
        <button onClick={() => onMountArchive(archive)}>Mount Archive</button>
        <button onClick={() => onDeleteArchive(archive)}>Delete Archive</button>
      </div>
    )
  },
}))

vi.mock('../../components/ArchiveContentsDialog', () => ({
  default: ({
    open,
    onDownloadFile,
  }: {
    open: boolean
    onDownloadFile: (archiveName: string, filePath: string) => void
  }) =>
    open ? (
      <button onClick={() => onDownloadFile('archive-1', '/etc/hosts')}>Download File</button>
    ) : null,
}))

vi.mock('../../components/MountArchiveDialog', () => ({
  default: ({ open, onConfirm }: { open: boolean; onConfirm: () => void }) =>
    open ? <button onClick={onConfirm}>Confirm Mount</button> : null,
}))

vi.mock('../../components/DeleteArchiveDialog', () => ({
  default: ({ open, onConfirm }: { open: boolean; onConfirm: (archiveName: string) => void }) =>
    open ? <button onClick={() => onConfirm('archive-1')}>Confirm Delete Archive</button> : null,
}))

vi.mock('../../components/RestoreWizard', () => ({
  default: ({
    open,
    onRestore,
    initialSelectedPaths,
  }: {
    open: boolean
    initialSelectedPaths?: string[]
    onRestore: (data: {
      restore_strategy: string
      custom_path?: string
      selected_paths: string[]
      destination_type: string
      destination_connection_id: number | null
      restore_layout: string
      path_metadata: Array<{ path: string; type: 'file' | 'directory' }>
      existing_files: 'refuse' | 'continue'
    }) => void
  }) =>
    open ? (
      <>
        <span data-testid="wizard-preselected">{(initialSelectedPaths ?? []).join(',')}</span>
        <button
          onClick={() =>
            onRestore({
              restore_strategy: 'custom',
              custom_path: '/restore/here',
              selected_paths: ['/var/lib/app'],
              destination_type: 'local',
              destination_connection_id: null,
              restore_layout: 'contents_only',
              path_metadata: [{ path: '/var/lib/app', type: 'directory' }],
              existing_files: 'continue',
            })
          }
        >
          Confirm Restore
        </button>
      </>
    ) : null,
}))

const permissionState = vi.hoisted(() => ({ canRestore: true, loading: false }))

vi.mock('../../hooks/usePermissions', () => ({
  usePermissions: () => ({
    canAccess: (repoId: number) => repoId === 1,
    roleFor: (repoId: number) => (repoId === 1 ? 'operator' : null),
    canDo: (_repoId: number, action: string) =>
      action === 'restore' ? permissionState.canRestore && !permissionState.loading : true,
    get isLoading() {
      return permissionState.loading
    },
  }),
}))

vi.mock('../../services/borgApi', () => ({
  BorgApiClient: vi.fn(function MockBorgApiClient() {
    return {
      getInfo: borgGetInfoMock,
      deleteArchive: borgDeleteArchiveMock,
    }
  }),
}))

vi.mock('../../components/archives/SyncStateChip', () => ({ default: () => null }))
vi.mock('../../components/archives/ArchiveSearchField', () => ({ default: () => null }))
vi.mock('../../components/archives/ArchiveSeriesHeatmap', () => ({ default: () => null }))

vi.mock('../../utils/downloadArchiveFile', () => ({
  downloadArchiveFile: downloadArchiveFileMock,
}))

vi.mock('../../services/api', () => ({
  archivesAPI: {
    deleteArchive: vi.fn(),
    downloadFile: vi.fn(),
    listStored: vi.fn(),
    getHeatmap: vi.fn(),
    rebuild: vi.fn(),
  },
  repositoriesAPI: {
    getRepositories: vi.fn(),
    getStorage: vi.fn().mockRejectedValue(new Error('not mocked')),
  },
  mountsAPI: {
    mountBorgArchive: vi.fn(),
  },
  restoreAPI: {
    getRestoreJobs: vi.fn(),
    startRestore: vi.fn(),
  },
}))

vi.mock('../../hooks/useAnalytics', () => ({
  useAnalytics: () => ({
    trackArchive,
    EventAction: {
      FILTER: 'Filter',
      VIEW: 'View',
      START: 'Start',
      MOUNT: 'Mount',
      DELETE: 'Delete',
      DOWNLOAD: 'Download',
    },
  }),
}))

vi.mock('react-router-dom', async (importOriginal) => {
  const actual = (await importOriginal()) as Record<string, unknown>
  return {
    ...actual,
    useLocation: () => ({ state: null, pathname: '/archives' }),
  }
})

vi.mock('react-hot-toast', async () => {
  const actual = await vi.importActual<typeof import('react-hot-toast')>('react-hot-toast')
  return {
    ...actual,
    toast: {
      success: vi.fn(),
      error: vi.fn(),
    },
  }
})

describe('Archives page actions', () => {
  const repository = {
    id: 1,
    name: 'Repo One',
    path: '/repo/one',
    borg_version: 2,
    mode: 'full',
    repository_type: 'local',
  }

  beforeEach(() => {
    vi.clearAllMocks()
    permissionState.canRestore = true
    permissionState.loading = false
    vi.stubGlobal('open', vi.fn())
    // The list actions this suite drives come from the (mocked) list view;
    // force it so the heatmap, which defaults on, doesn't hide them.
    localStorage.setItem('archives-view-mode', 'list')
    vi.mocked(apiModule.repositoriesAPI.getRepositories).mockResolvedValue({
      data: { repositories: [repository] },
    } as never)
    vi.mocked(apiModule.restoreAPI.getRestoreJobs).mockResolvedValue({
      data: { jobs: [] },
    } as never)
    vi.mocked(apiModule.restoreAPI.startRestore).mockResolvedValue({
      data: { job_id: 42 },
    } as never)
    vi.mocked(apiModule.mountsAPI.mountBorgArchive).mockResolvedValue({
      data: { mount_point: '/mnt/archive-1' },
    } as never)
    listStoredMock.mockResolvedValue({
      data: {
        archives: [
          {
            id: 1,
            repository_id: 1,
            borg_id: 'a1',
            name: 'archive-1',
            series: 'default',
            start: '2026-01-01T00:00:00Z',
            end: null,
            duration_seconds: null,
            nfiles: null,
            original_size: null,
            compressed_size: null,
            deduplicated_size: null,
            hostname: null,
            username: null,
            comment: null,
            backup_operation_id: null,
            history_state: 'indexed',
            history_indexed_at: null,
            history_rows: null,
            history_truncated: false,
            first_seen_at: null,
            last_seen_at: null,
          },
        ],
        series: ['default'],
        sync_state: 'fresh',
        last_synced_at: null,
      },
    })
    vi.mocked(apiModule.archivesAPI.listStored).mockImplementation(listStoredMock)
    borgGetInfoMock.mockResolvedValue({ data: { info: {} } })
    borgDeleteArchiveMock.mockResolvedValue({ data: { job_id: 7 } })
    downloadArchiveFileMock.mockResolvedValue(undefined)
  })

  afterEach(() => {
    localStorage.clear()
  })

  it('opens the restore wizard for a search hit handed over in the URL', async () => {
    renderWithProviders(<Archives />, {
      initialRoute: '/archives?repo=1&restore_archive=1&restore_path=home%2Falex%2Fnotes.md',
    })

    expect(await screen.findByTestId('wizard-preselected')).toHaveTextContent('home/alex/notes.md')
    await waitFor(() => {
      const params = new URLSearchParams(window.location.search)
      expect(params.get('restore_archive')).toBeNull()
      expect(params.get('restore_path')).toBeNull()
      expect(params.get('repo')).toBe('1')
    })
  })

  it('keeps a handed-over search hit until permissions have loaded', async () => {
    permissionState.loading = true
    renderWithProviders(<Archives />, {
      initialRoute: '/archives?repo=1&restore_archive=1&restore_path=home%2Falex%2Fnotes.md',
    })

    await waitFor(() => expect(listStoredMock).toHaveBeenCalled())
    await new Promise((resolve) => setTimeout(resolve, 50))
    const params = new URLSearchParams(window.location.search)
    expect(params.get('restore_archive')).toBe('1')
    expect(params.get('restore_path')).toBe('home/alex/notes.md')
  })

  it('says the archive is gone when a handed-over search hit no longer exists', async () => {
    renderWithProviders(<Archives />, {
      initialRoute: '/archives?repo=1&restore_archive=99&restore_path=home%2Falex%2Fnotes.md',
    })

    await waitFor(() => expect(toast.error).toHaveBeenCalled())
    expect(screen.queryByTestId('wizard-preselected')).not.toBeInTheDocument()
  })

  it('hides the archive restore action from a user who cannot restore', async () => {
    permissionState.canRestore = false
    const user = userEvent.setup()

    renderWithProviders(<Archives />)

    await user.click(await screen.findByText('Select Repo'))
    expect(await screen.findByText('Mount Archive')).toBeInTheDocument()
    expect(screen.queryByText('Restore Archive')).not.toBeInTheDocument()
  })

  it('tracks filter/view and calls download, restore, and mount APIs from archive actions', async () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    })
    const user = userEvent.setup()

    renderWithProviders(<Archives />, { queryClient })

    await user.click(await screen.findByText('Select Repo'))

    await waitFor(() => {
      expect(listStoredMock).toHaveBeenCalledTimes(1)
      expect(trackArchive).toHaveBeenCalledWith('Filter', repository, {
        surface: 'archives_page',
      })
    })

    await user.click(screen.getByText('View Archive'))
    await user.click(await screen.findByText('Download File'))

    await waitFor(() => expect(downloadArchiveFileMock).toHaveBeenCalled())
    const downloadCall = downloadArchiveFileMock.mock.calls[0]
    expect(downloadCall[1]).toBe('a1')
    expect(downloadCall[2]).toBe('/etc/hosts')
    expect(trackArchive).toHaveBeenCalledWith('View', repository, {
      surface: 'archive_contents',
      operation: 'open_archive',
      archive_age_bucket: expect.any(String),
    })
    expect(trackArchive).toHaveBeenCalledWith('Download', repository, {
      operation: 'download_archive_file',
      archive_age_bucket: expect.any(String),
    })

    await user.click(screen.getByText('Restore Archive'))
    await user.click(await screen.findByText('Confirm Restore'))

    await waitFor(() => {
      expect(apiModule.restoreAPI.startRestore).toHaveBeenCalledWith(
        '/repo/one',
        // Borg 2 series → restore targets the specific archive by id (aid:).
        'aid:a1',
        ['/var/lib/app'],
        '/restore/here',
        1,
        'local',
        null,
        'contents_only',
        [{ path: '/var/lib/app', type: 'directory' }],
        'continue'
      )
    })
    expect(trackArchive).toHaveBeenCalledWith('View', repository, {
      surface: 'restore_wizard',
      operation: 'select_archive',
      archive_age_bucket: expect.any(String),
    })
    expect(trackArchive).toHaveBeenCalledWith('Start', repository, {
      operation: 'restore',
      destination_type: 'local',
      restore_layout: 'contents_only',
      restore_path_count: 1,
      uses_custom_destination: true,
      archive_age_bucket: expect.any(String),
    })

    await user.click(screen.getByText('Mount Archive'))
    await user.click(await screen.findByText('Confirm Mount'))

    await waitFor(() => {
      expect(apiModule.mountsAPI.mountBorgArchive).toHaveBeenCalledWith({
        repository_id: 1,
        archive_name: 'archive-1',
        // Borg 2 series disambiguation: the id travels with the mount request,
        // and the default mount point carries the start time so archives of
        // one series never share a mount directory.
        archive_id: 'a1',
        mount_point: 'archive-1-2026-01-01T00_00_00',
      })
    })
  })

  it('shows translated backend errors when restore start fails', async () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    })
    const user = userEvent.setup()
    vi.mocked(apiModule.restoreAPI.startRestore).mockRejectedValue({
      response: { data: { detail: 'archives.toasts.restoreFailed' } },
    } as never)

    renderWithProviders(<Archives />, { queryClient })

    await user.click(await screen.findByText('Select Repo'))
    await user.click(screen.getByText('Restore Archive'))
    await user.click(await screen.findByText('Confirm Restore'))

    await waitFor(() => {
      expect(toast.error).toHaveBeenCalledWith('Failed to start restore')
    })
    expect(trackArchive).not.toHaveBeenCalledWith('Start', repository)
  })

  it('requests the stored archives without a live borg info', async () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    })
    const user = userEvent.setup()

    renderWithProviders(<Archives />, { queryClient })

    await user.click(await screen.findByText('Select Repo'))

    await waitFor(() => {
      expect(listStoredMock).toHaveBeenCalledTimes(1)
    })
    expect(borgGetInfoMock).not.toHaveBeenCalled()
  })

  it('offers the prune preview from the storage figures', async () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    })
    const user = userEvent.setup()
    renderWithProviders(<Archives />, { queryClient })
    await user.click(await screen.findByText('Select Repo'))
    // the grid is stubbed here; the tile itself is covered by its own test
    expect(await screen.findByText('Stats /repositories/1/prune-preview')).toBeInTheDocument()
  })

  it('shows translated backend errors when archive deletion fails', async () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    })
    const user = userEvent.setup()
    borgDeleteArchiveMock.mockRejectedValue({
      response: { data: { detail: 'archives.toasts.deleteFailed' } },
    } as never)

    renderWithProviders(<Archives />, { queryClient })

    await user.click(await screen.findByText('Select Repo'))
    await user.click(await screen.findByText('Delete Archive'))
    await user.click(await screen.findByText('Confirm Delete Archive'))

    await waitFor(() => {
      // Borg 2 series: the id is sent (backend wraps it as aid:<hex>), not the
      // ambiguous series name.
      expect(borgDeleteArchiveMock).toHaveBeenCalledWith('a1')
      expect(toast.error).toHaveBeenCalledWith('Failed to delete archive')
    })
    expect(trackArchive).not.toHaveBeenCalledWith('Delete', repository)
  })
})
