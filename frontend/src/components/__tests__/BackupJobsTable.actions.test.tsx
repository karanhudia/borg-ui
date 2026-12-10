import { beforeEach, describe, expect, it, vi } from 'vitest'
import { within } from '@testing-library/react'
import { renderWithProviders, screen, userEvent, waitFor } from '../../test/test-utils'
import BackupJobsTable from '../BackupJobsTable'
import { QueryClient } from '@tanstack/react-query'

const { toastSuccess, toastError, startDownloadMock, repositoriesListMock } = vi.hoisted(() => ({
  toastSuccess: vi.fn(),
  toastError: vi.fn(),
  startDownloadMock: vi.fn(async (path: string, _params: object, open: (url: string) => void) =>
    open(`https://example.test${path}`)
  ),
  repositoriesListMock: vi.fn(),
}))
const { cancelJobMock, deleteJobMock } = vi.hoisted(() => ({
  cancelJobMock: vi.fn(),
  deleteJobMock: vi.fn(),
}))
const { downloadArchiveFileMock } = vi.hoisted(() => ({ downloadArchiveFileMock: vi.fn() }))

vi.mock('react-hot-toast', async () => {
  const actual = await vi.importActual<typeof import('react-hot-toast')>('react-hot-toast')
  return {
    ...actual,
    toast: {
      loading: vi.fn(() => 'toast-id'),
      success: toastSuccess,
      error: toastError,
    },
  }
})

vi.mock('../DataTable', () => ({
  default: ({
    data,
    actions,
  }: {
    data: Array<Record<string, unknown>>
    actions?: Array<{
      label: string
      onClick: (row: Record<string, unknown>) => void
      show?: (row: Record<string, unknown>) => boolean
      disabled?: (row: Record<string, unknown>) => boolean
      tooltip?: string | ((row: Record<string, unknown>) => string)
    }>
  }) => (
    <div>
      {data.map((row) => (
        <div key={String(row.id)}>
          <span>{String(row.id)}</span>
          {actions
            ?.filter((action) => (action.show ? action.show(row) : true))
            .map((action) => {
              const tooltip =
                typeof action.tooltip === 'function'
                  ? action.tooltip(row)
                  : action.tooltip || action.label
              return (
                <button
                  key={`${row.id}-${action.label}`}
                  aria-label={action.label}
                  title={tooltip}
                  disabled={action.disabled?.(row) ?? false}
                  onClick={() => action.onClick(row)}
                >
                  {action.label}
                </button>
              )
            })}
        </div>
      ))}
    </div>
  ),
}))

vi.mock('../StatusBadge', () => ({
  default: ({ status }: { status: string }) => <span>{status}</span>,
}))
vi.mock('../RepositoryCell', () => ({
  default: ({ repositoryPath }: { repositoryPath: string }) => <span>{repositoryPath}</span>,
}))
vi.mock('../ErrorDetailsDialog', () => ({ default: () => null }))
vi.mock('../LogViewerDialog', () => ({ default: () => null }))
vi.mock('../LockErrorDialog', () => ({
  default: ({
    open,
    repositoryId,
    repositoryName,
    onLockBroken,
  }: {
    open: boolean
    repositoryId: number
    repositoryName: string
    onLockBroken?: () => void
  }) =>
    open ? (
      <div>
        Break lock for {repositoryName} ({repositoryId})
        <button onClick={onLockBroken}>Lock Broken</button>
      </div>
    ) : null,
}))
vi.mock('../CancelJobDialog', () => ({
  default: ({
    open,
    onConfirm,
    onClose,
    jobId,
  }: {
    open: boolean
    onConfirm: () => void
    onClose: () => void
    jobId?: number
  }) =>
    open ? (
      <div>
        <span>Cancel job {jobId}</span>
        <button onClick={onConfirm}>Confirm Cancel</button>
        <button onClick={onClose}>Close Cancel</button>
      </div>
    ) : null,
}))
vi.mock('../DeleteJobDialog', () => ({
  default: ({
    open,
    onConfirm,
    onClose,
    jobId,
  }: {
    open: boolean
    onConfirm: () => void
    onClose: () => void
    jobId?: number
  }) =>
    open ? (
      <div>
        <span>Delete job {jobId}</span>
        <button onClick={onConfirm}>Confirm Delete</button>
        <button onClick={onClose}>Close Delete</button>
      </div>
    ) : null,
}))

vi.mock('../ArchiveContentsDialog', () => ({
  default: ({
    open,
    archive,
    onDownloadFile,
  }: {
    open: boolean
    archive: { id: string; name: string } | null
    onDownloadFile?: (archiveName: string, filePath: string) => void
  }) =>
    open ? (
      <div>
        <span data-testid="archive-id">{archive?.id}</span>
        <button onClick={() => onDownloadFile?.('archive-77', '/srv/notes.txt')}>
          Download File
        </button>
      </div>
    ) : null,
}))

vi.mock('../../services/api', () => ({
  repositoriesAPI: {
    list: repositoriesListMock,
  },
  activityAPI: {
    cancelJob: cancelJobMock,
    deleteJob: deleteJobMock,
  },
}))

vi.mock('../../utils/downloadArchiveFile', () => ({
  downloadArchiveFile: downloadArchiveFileMock,
}))

vi.mock('../../utils/downloadUrl', () => ({
  startDownload: startDownloadMock,
}))

describe('BackupJobsTable action internals', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    localStorage.clear()
    localStorage.setItem('access_token', 'token-123')
    repositoriesListMock.mockResolvedValue({
      data: {
        repositories: [
          {
            id: 77,
            name: 'Repo 77',
            path: '/backup/repo77',
            borg_version: 2,
          },
          {
            id: 78,
            name: 'Repo 78',
            path: '/backup/repo78',
            borg_version: 1,
          },
        ],
      },
    })
  })

  it('downloads logs through the generated activity URL when no custom callback is provided', async () => {
    const user = userEvent.setup()
    const originalCreateElement = document.createElement.bind(document)
    const anchor = originalCreateElement('a')
    const clickSpy = vi.spyOn(anchor, 'click').mockImplementation(() => {})
    const createElementSpy = vi.spyOn(document, 'createElement').mockImplementation((tagName) => {
      if (tagName === 'a') {
        return anchor
      }
      return originalCreateElement(tagName)
    })
    const appendSpy = vi.spyOn(document.body, 'appendChild')
    const removeSpy = vi.spyOn(document.body, 'removeChild')

    renderWithProviders(
      <BackupJobsTable
        jobs={[
          {
            id: 10,
            repository: '/backup/repo10',
            repository_path: '/backup/repo10',
            type: 'backup',
            status: 'completed',
            started_at: '2026-04-01T10:00:00Z',
            completed_at: '2026-04-01T10:10:00Z',
            has_logs: true,
          },
        ]}
        actions={{ downloadLogs: true }}
      />
    )

    await user.click(screen.getByRole('button', { name: /download logs/i }))

    expect(startDownloadMock).toHaveBeenCalledWith(
      '/activity/backup/10/logs/download',
      {},
      expect.any(Function)
    )
    await waitFor(() =>
      expect(anchor.href).toBe('https://example.test/activity/backup/10/logs/download')
    )
    expect(anchor.download).toBe('backup-10-logs.txt')
    expect(clickSpy).toHaveBeenCalled()
    expect(appendSpy).toHaveBeenCalled()
    expect(removeSpy).toHaveBeenCalled()
    expect(toastSuccess).toHaveBeenCalled()

    createElementSpy.mockRestore()
    appendSpy.mockRestore()
    removeSpy.mockRestore()
    clickSpy.mockRestore()
  })

  it('downloads archive files from the finished backup archive modal', async () => {
    const user = userEvent.setup()

    renderWithProviders(
      <BackupJobsTable
        jobs={[
          {
            id: 11,
            repository: '/backup/repo77',
            repository_path: '/backup/repo77',
            type: 'backup',
            status: 'completed',
            started_at: '2026-04-01T10:00:00Z',
            archive_name: 'archive-77',
            archive_borg_id: 'aaaa7777aaaa7777',
          },
        ]}
        actions={{ viewArchive: true }}
      />
    )

    await user.click(await screen.findByRole('button', { name: /view archive/i }))
    await user.click(await screen.findByRole('button', { name: /download file/i }))

    await waitFor(() => expect(downloadArchiveFileMock).toHaveBeenCalled())
    const downloadCall = downloadArchiveFileMock.mock.calls[0]
    expect(downloadCall[1]).toBe('aaaa7777aaaa7777')
    expect(downloadCall[2]).toBe('/srv/notes.txt')
  })

  it('opens the archive by its borg id, not its name', async () => {
    // A Borg 2 series repeats names, so the client addresses the archive by
    // id (aid:<id>); the name is never a valid id.
    const user = userEvent.setup()

    renderWithProviders(
      <BackupJobsTable
        jobs={[
          {
            id: 13,
            repository: '/backup/repo77',
            repository_path: '/backup/repo77',
            type: 'backup',
            status: 'completed',
            started_at: '2026-04-01T10:00:00Z',
            archive_name: 'daily',
            archive_borg_id: 'bbbb2222bbbb2222',
          },
        ]}
        actions={{ viewArchive: true }}
      />
    )

    await user.click(await screen.findByRole('button', { name: /view archive/i }))
    expect(await screen.findByTestId('archive-id')).toHaveTextContent('bbbb2222bbbb2222')
  })

  it('downloads from a Borg 2 archive by its borg id', async () => {
    const user = userEvent.setup()

    renderWithProviders(
      <BackupJobsTable
        jobs={[
          {
            id: 15,
            repository: '/backup/repo77',
            repository_path: '/backup/repo77',
            type: 'backup',
            status: 'completed',
            started_at: '2026-04-01T10:00:00Z',
            archive_name: 'daily',
            archive_borg_id: 'bbbb2222bbbb2222',
          },
        ]}
        actions={{ viewArchive: true }}
      />
    )

    await user.click(await screen.findByRole('button', { name: /view archive/i }))
    await user.click(await screen.findByRole('button', { name: /download file/i }))

    await waitFor(() => expect(downloadArchiveFileMock).toHaveBeenCalled())
    expect(downloadArchiveFileMock.mock.calls[0][1]).toBe('bbbb2222bbbb2222')
  })

  it('disables the shortcut for a Borg 2 backup whose archive is not indexed yet', async () => {
    renderWithProviders(
      <BackupJobsTable
        jobs={[
          {
            id: 14,
            repository: '/backup/repo77',
            repository_path: '/backup/repo77',
            type: 'backup',
            status: 'completed',
            started_at: '2026-04-01T10:00:00Z',
            archive_name: 'daily',
          },
        ]}
        actions={{ viewArchive: true }}
      />
    )

    const button = await screen.findByRole('button', { name: /view archive/i })
    await waitFor(() => expect(button).toBeDisabled())
    expect(button).toHaveAttribute('title', expect.stringMatching(/not indexed yet/i))
    expect(button).toBeDisabled()
    expect(screen.queryByTestId('archive-id')).not.toBeInTheDocument()
  })

  it('opens a Borg 1 archive by name when there is no stored row', async () => {
    const user = userEvent.setup()

    renderWithProviders(
      <BackupJobsTable
        jobs={[
          {
            id: 16,
            repository: '/backup/repo78',
            repository_path: '/backup/repo78',
            type: 'backup',
            status: 'completed',
            started_at: '2026-04-01T10:00:00Z',
            archive_name: 'nightly',
          },
        ]}
        actions={{ viewArchive: true }}
      />
    )

    await user.click(await screen.findByRole('button', { name: /view archive/i }))
    expect(await screen.findByTestId('archive-id')).toHaveTextContent('')
  })

  it('confirms and calls retry for failed manual backup jobs', async () => {
    const user = userEvent.setup()
    const onRetryJob = vi.fn()

    renderWithProviders(
      <BackupJobsTable
        jobs={[
          {
            id: 12,
            repository: '/backup/retryable',
            repository_path: '/backup/retryable',
            repository_id: 12,
            type: 'backup',
            status: 'failed',
            started_at: '2026-04-01T10:00:00Z',
            completed_at: '2026-04-01T10:05:00Z',
          },
        ]}
        actions={{ retry: true }}
        canRetryJob={() => true}
        onRetryJob={onRetryJob}
      />
    )

    await user.click(screen.getByRole('button', { name: /retry backup job/i }))

    const dialog = screen.getByRole('dialog')
    expect(within(dialog).getByText('Retry backup job #12?')).toBeInTheDocument()
    await user.click(within(dialog).getByRole('button', { name: /retry backup job/i }))

    expect(onRetryJob).toHaveBeenCalledWith(expect.objectContaining({ id: 12 }))
  })

  it('does not show retry for active backup jobs', () => {
    renderWithProviders(
      <BackupJobsTable
        jobs={[
          {
            id: 13,
            repository: '/backup/running',
            repository_path: '/backup/running',
            repository_id: 13,
            type: 'backup',
            status: 'running',
            started_at: '2026-04-01T10:00:00Z',
          },
        ]}
        actions={{ retry: true }}
        canRetryJob={() => true}
        onRetryJob={vi.fn()}
      />
    )

    expect(screen.queryByRole('button', { name: /retry/i })).not.toBeInTheDocument()
  })

  it('disables retry for destructive terminal jobs with a clear tooltip', () => {
    renderWithProviders(
      <BackupJobsTable
        jobs={[
          {
            id: 14,
            repository: '/backup/prune',
            repository_path: '/backup/prune',
            repository_id: 14,
            type: 'prune',
            status: 'failed',
            started_at: '2026-04-01T10:00:00Z',
            completed_at: '2026-04-01T10:05:00Z',
          },
        ]}
        actions={{ retry: true }}
        canRetryJob={() => true}
        onRetryJob={vi.fn()}
      />
    )

    const retryButton = screen.getByRole('button', { name: /retry backup job/i })
    expect(retryButton).toBeDisabled()
    expect(retryButton).toHaveAttribute(
      'title',
      'Prune jobs are not safe to retry from this table.'
    )
  })

  it('disables retry for terminal backup jobs without operator permission', () => {
    renderWithProviders(
      <BackupJobsTable
        jobs={[
          {
            id: 15,
            repository: '/backup/no-permission',
            repository_path: '/backup/no-permission',
            repository_id: 15,
            type: 'backup',
            status: 'cancelled',
            started_at: '2026-04-01T10:00:00Z',
            completed_at: '2026-04-01T10:05:00Z',
          },
        ]}
        actions={{ retry: true }}
        canRetryJob={() => false}
        onRetryJob={vi.fn()}
      />
    )

    const retryButton = screen.getByRole('button', { name: /retry backup job/i })
    expect(retryButton).toBeDisabled()
    expect(retryButton).toHaveAttribute(
      'title',
      'Operator access is required to retry this backup job.'
    )
  })

  it('cancels running jobs through the activity API when using the built-in handler', async () => {
    const user = userEvent.setup()

    renderWithProviders(
      <BackupJobsTable
        jobs={[
          {
            id: 20,
            repository: '/backup/repo20',
            repository_path: '/backup/repo20',
            type: 'restore',
            status: 'running',
            started_at: '2026-04-01T11:00:00Z',
          },
        ]}
        actions={{ cancel: true }}
      />
    )

    await user.click(screen.getByRole('button', { name: /^cancel$/i }))
    await user.click(screen.getByRole('button', { name: /confirm cancel/i }))

    await waitFor(() => {
      expect(cancelJobMock).toHaveBeenCalledWith('restore', 20)
    })
    expect(toastSuccess).toHaveBeenCalled()
  })

  it('shows an error toast when built-in job cancellation fails', async () => {
    const user = userEvent.setup()
    cancelJobMock.mockRejectedValueOnce(new Error('cancel failed'))

    renderWithProviders(
      <BackupJobsTable
        jobs={[
          {
            id: 21,
            repository: '/backup/repo21',
            repository_path: '/backup/repo21',
            type: 'backup',
            status: 'running',
            started_at: '2026-04-01T11:00:00Z',
          },
        ]}
        actions={{ cancel: true }}
      />
    )

    await user.click(screen.getByRole('button', { name: /^cancel$/i }))
    await user.click(screen.getByRole('button', { name: /confirm cancel/i }))

    await waitFor(() => {
      expect(toastError).toHaveBeenCalledWith('Failed to cancel job')
    })
  })

  it('rolls back optimistic cache updates when built-in delete fails', async () => {
    const user = userEvent.setup()
    const queryClient = new QueryClient({
      defaultOptions: {
        queries: { retry: false, gcTime: Infinity },
        mutations: { retry: false },
      },
    })
    const initialManualJobs = [
      {
        id: 40,
        repository: '/backup/repo40',
        repository_path: '/backup/repo40',
        type: 'backup',
        status: 'completed',
        started_at: '2026-04-01T10:00:00Z',
      },
      {
        id: 41,
        repository: '/backup/repo41',
        repository_path: '/backup/repo41',
        type: 'backup',
        status: 'completed',
        started_at: '2026-04-01T10:05:00Z',
      },
    ]
    const initialActivityData = {
      jobs: [
        {
          id: 40,
          repository: '/backup/repo40',
          repository_path: '/backup/repo40',
          type: 'backup',
          status: 'completed',
          started_at: '2026-04-01T10:00:00Z',
        },
      ],
    }

    queryClient.setQueryData(['backup-status-manual'], initialManualJobs)
    queryClient.setQueryData(['activity'], initialActivityData)
    deleteJobMock.mockRejectedValueOnce(new Error('Delete failed from API'))

    renderWithProviders(
      <BackupJobsTable
        jobs={[
          {
            id: 40,
            repository: '/backup/repo40',
            repository_path: '/backup/repo40',
            type: 'backup',
            status: 'completed',
            started_at: '2026-04-01T10:00:00Z',
          },
        ]}
        canDeleteJobs={true}
        canBreakLocks={true}
        actions={{ delete: true }}
      />,
      { queryClient }
    )

    await user.click(screen.getByRole('button', { name: /^delete$/i }))
    await user.click(screen.getByRole('button', { name: /confirm delete/i }))

    await waitFor(() => {
      expect(deleteJobMock).toHaveBeenCalledWith('backup', 40)
    })
    await waitFor(() => {
      expect(toastError).toHaveBeenCalledWith('Delete failed from API')
    })
    expect(queryClient.getQueryData(['backup-status-manual'])).toEqual(initialManualJobs)
    expect(queryClient.getQueryData(['activity'])).toEqual(initialActivityData)
  })

  it('keeps a row from being deleted twice while its delete is out', async () => {
    const user = userEvent.setup()
    let failDelete: (error: Error) => void = () => {}
    deleteJobMock.mockReturnValueOnce(
      new Promise((_, reject) => {
        failDelete = reject
      })
    )
    const jobs = [
      {
        id: 40,
        repository: '/backup/repo40',
        repository_path: '/backup/repo40',
        type: 'backup',
        status: 'completed',
        started_at: '2026-04-01T10:00:00Z',
      },
      {
        id: 40,
        repository: '/backup/repo40',
        repository_path: '/backup/repo40',
        type: 'check',
        status: 'completed',
        started_at: '2026-04-01T10:05:00Z',
      },
    ]

    renderWithProviders(
      <BackupJobsTable jobs={jobs} canDeleteJobs={true} actions={{ delete: true }} />
    )

    const [backupDelete, checkDelete] = screen.getAllByRole('button', { name: /^delete$/i })
    await user.click(backupDelete)
    await user.click(screen.getByRole('button', { name: /confirm delete/i }))

    // The row is still listed (a poll can bring it back while the request
    // is out); its Delete waits, another type's row with the same id does not.
    await waitFor(() => expect(backupDelete).toBeDisabled())
    expect(backupDelete).toHaveAttribute('title', 'Deleting...')
    expect(checkDelete).toBeEnabled()
    await user.click(backupDelete)
    expect(screen.queryByRole('button', { name: /confirm delete/i })).not.toBeInTheDocument()
    expect(deleteJobMock).toHaveBeenCalledTimes(1)

    failDelete(new Error('Delete failed from API'))
    await waitFor(() => expect(backupDelete).toBeEnabled())
    expect(backupDelete).toHaveAttribute('title', 'Delete')
  })

  it('shares a pending delete with every table on the same query client', async () => {
    // Two pages in turn, or a page left and opened again while the delete is
    // out: each mounts its own table, all of them share one cache.
    const user = userEvent.setup()
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    })
    let failDelete: (error: Error) => void = () => {}
    deleteJobMock.mockReturnValueOnce(
      new Promise((_, reject) => {
        failDelete = reject
      })
    )
    const job = {
      id: 40,
      repository: '/backup/repo40',
      repository_path: '/backup/repo40',
      type: 'backup',
      status: 'completed',
      started_at: '2026-04-01T10:00:00Z',
    }

    renderWithProviders(
      <>
        <BackupJobsTable jobs={[job]} canDeleteJobs={true} actions={{ delete: true }} />
        <BackupJobsTable jobs={[job]} canDeleteJobs={true} actions={{ delete: true }} />
      </>,
      { queryClient }
    )

    const [first, second] = screen.getAllByRole('button', { name: /^delete$/i })
    await user.click(first)
    await user.click(screen.getByRole('button', { name: /confirm delete/i }))

    await waitFor(() => expect(second).toBeDisabled())
    expect(first).toBeDisabled()
    expect(deleteJobMock).toHaveBeenCalledTimes(1)

    failDelete(new Error('Delete failed from API'))
    await waitFor(() => expect(second).toBeEnabled())
    expect(first).toBeEnabled()
  })

  it('resolves break-lock repository details from the fetched repository list', async () => {
    const user = userEvent.setup()

    renderWithProviders(
      <BackupJobsTable
        jobs={[
          {
            id: 30,
            repository: '/backup/repo77',
            repository_path: '/backup/repo77',
            type: 'backup',
            status: 'failed',
            started_at: '2026-04-01T12:00:00Z',
            completed_at: '2026-04-01T12:05:00Z',
            error_message: 'LOCK_ERROR::/backup/repo77\n[Exit Code 73] lock failure',
          },
        ]}
        canDeleteJobs={true}
        canBreakLocks={true}
        actions={{ breakLock: true }}
      />
    )

    await user.click(await screen.findByRole('button', { name: /break lock/i }))

    expect(await screen.findByText(/Break lock for Repo 77 \(77\)/i)).toBeInTheDocument()
  })

  it('shows an error when a lock error references a repository that is not in the fetched list', async () => {
    const user = userEvent.setup()
    repositoriesListMock.mockResolvedValue({
      data: {
        repositories: [],
      },
    })

    renderWithProviders(
      <BackupJobsTable
        jobs={[
          {
            id: 31,
            repository: '/backup/missing',
            repository_path: '/backup/missing',
            type: 'backup',
            status: 'failed',
            started_at: '2026-04-01T12:00:00Z',
            completed_at: '2026-04-01T12:05:00Z',
            error_message: 'LOCK_ERROR::/backup/missing\n[Exit Code 73] lock failure',
          },
        ]}
        canDeleteJobs={true}
        canBreakLocks={true}
        actions={{ breakLock: true }}
      />
    )

    await user.click(await screen.findByRole('button', { name: /break lock/i }))

    expect(toastError).toHaveBeenCalledWith('Repository not found')
  })

  it('invalidates backup-related queries after a lock is marked as broken', async () => {
    const user = userEvent.setup()
    const queryClient = new QueryClient({
      defaultOptions: {
        queries: { retry: false, gcTime: Infinity },
        mutations: { retry: false },
      },
    })
    const invalidateSpy = vi.spyOn(queryClient, 'invalidateQueries')

    renderWithProviders(
      <BackupJobsTable
        jobs={[
          {
            id: 32,
            repository: '/backup/repo77',
            repository_path: '/backup/repo77',
            type: 'backup',
            status: 'failed',
            started_at: '2026-04-01T12:00:00Z',
            completed_at: '2026-04-01T12:05:00Z',
            error_message: 'LOCK_ERROR::/backup/repo77\n[Exit Code 73] lock failure',
          },
        ]}
        canDeleteJobs={true}
        canBreakLocks={true}
        actions={{ breakLock: true }}
      />,
      { queryClient }
    )

    await user.click(await screen.findByRole('button', { name: /break lock/i }))
    await user.click(await screen.findByRole('button', { name: /lock broken/i }))

    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['activity'] })
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['backup-status'] })
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['backup-status-manual'] })
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['backup-status-scheduled'] })
  })
})
