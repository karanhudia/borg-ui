import { fireEvent, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { renderWithProviders } from '../../test/test-utils'
import Repositories from '../Repositories'
import { backupPlansAPI, repositoriesAPI } from '../../services/api'
import type { OperationItem } from '../../types/operations'
import { toast } from 'react-hot-toast'

const { mockCheckRepository, mockGetInfo } = vi.hoisted(() => ({
  mockCheckRepository: vi.fn(),
  mockGetInfo: vi.fn(),
}))

const mockRepository = {
  id: 1,
  name: 'Broken Repo',
  path: '/repo/broken',
  encryption: 'repokey',
  compression: 'lz4',
  source_directories: [],
  exclude_patterns: [],
  last_backup: null,
  last_check: null,
  last_compact: null,
  total_size: null,
  archive_count: 0,
  created_at: '2026-01-01T00:00:00Z',
  updated_at: null,
  mode: 'full',
}

const buildCheckJob = (
  overrides: Partial<{
    id: number
    repository_id: number
    status: string
    started_at: string
    completed_at: string
    error_message: string | null
    progress: number
    progress_message: string
    scheduled_check: boolean
  }> = {}
) => ({
  id: 23,
  repository_id: 1,
  status: 'failed',
  started_at: '2026-01-01T00:00:00Z',
  completed_at: '2026-01-01T00:00:05Z',
  error_message: 'Repository is not initialized',
  progress: 100,
  progress_message: 'Check failed',
  scheduled_check: false,
  ...overrides,
})

const mockLatestCheckJob = (job: ReturnType<typeof buildCheckJob>) => {
  vi.mocked(repositoriesAPI.getRepositoryCheckJobs).mockResolvedValue({
    data: { jobs: [job] },
  } as Awaited<ReturnType<typeof repositoriesAPI.getRepositoryCheckJobs>>)
}

vi.mock('react-hot-toast', () => {
  const toastMock = Object.assign(vi.fn(), {
    success: vi.fn(),
    error: vi.fn(),
  })

  return {
    toast: toastMock,
    Toaster: () => null,
  }
})

vi.mock('../../hooks/useAuth', () => ({
  useAuth: () => ({
    hasGlobalPermission: () => true,
  }),
}))

vi.mock('../../hooks/usePermissions', () => ({
  usePermissions: () => ({
    canDo: () => true,
  }),
}))

vi.mock('../../hooks/useLockBreakPermissions', () => ({
  useLockBreakPermissions: () => ({
    canBreakLock: () => true,
    lockBreakingEnabled: true,
  }),
}))

vi.mock('../../context/AppContext', () => ({
  useAppState: () => ({
    refetch: vi.fn(),
  }),
}))

vi.mock('../../hooks/useAnalytics', () => ({
  useAnalytics: () => ({
    trackMaintenance: vi.fn(),
    trackRepository: vi.fn(),
    EventAction: {
      START: 'Start',
      COMPLETE: 'Complete',
      FAIL: 'Fail',
      SEARCH: 'Search',
      FILTER: 'Filter',
      DELETE: 'Delete',
    },
  }),
}))

vi.mock('../../services/api', () => ({
  repositoriesAPI: {
    getRepositories: vi.fn(),
    getStorage: vi.fn(),
    getRepositoryCheckJobs: vi.fn(),
    permanentlyDeleteRepository: vi.fn(),
    updateRepository: vi.fn(),
  },
  backupPlansAPI: {
    list: vi.fn(),
    get: vi.fn(),
    createFromRepository: vi.fn(),
  },
}))

const operationEventHandlers: { onUpdated: ((op: OperationItem) => void) | null } = {
  onUpdated: null,
}

vi.mock('../../hooks/useOperationEvents', () => ({
  useOperationEvents: (onUpdated: (op: OperationItem) => void) => {
    operationEventHandlers.onUpdated = onUpdated
  },
}))

vi.mock('../../services/borgApi', () => ({
  BorgApiClient: vi.fn(function BorgApiClientMock() {
    return {
      checkRepository: mockCheckRepository,
      getInfo: mockGetInfo,
    }
  }),
}))

vi.mock('../../components/CheckWarningDialog', () => ({
  default: ({
    open,
    onConfirm,
  }: {
    open: boolean
    onConfirm: (options: { maxDuration: number; checkExtraFlags: string }) => void
  }) =>
    open ? (
      <button type="button" onClick={() => onConfirm({ maxDuration: 3600, checkExtraFlags: '' })}>
        confirm check
      </button>
    ) : null,
}))

vi.mock('../../components/CompactWarningDialog', () => ({
  default: () => null,
}))

vi.mock('../../components/RepositoryWizard', () => ({
  default: ({
    open,
    onClose,
    onSubmit,
    submitError,
  }: {
    open: boolean
    onClose: () => void
    onSubmit: (data: object) => void
    submitError?: string | null
  }) =>
    open ? (
      <div data-testid="wizard">
        <button type="button" onClick={() => onSubmit({})}>
          save wizard
        </button>
        <button type="button" onClick={onClose}>
          dismiss wizard
        </button>
        {submitError ? <p>{submitError}</p> : null}
      </div>
    ) : null,
}))

vi.mock('../../components/PruneRepositoryDialog', () => ({
  default: () => null,
}))

vi.mock('../../components/RepositoryWipeDialog', () => ({
  default: () => null,
}))

vi.mock('../../components/RepositoryInfoDialog', () => ({
  default: ({
    open,
    repository,
    storage,
    indexPendingKinds,
    onRunRecoveryCheck,
    canRunRecoveryCheck,
    onRefresh,
    refreshFailed,
  }: {
    open: boolean
    repository: typeof mockRepository | null
    storage?: { size_bytes: number | null } | null
    indexPendingKinds?: string[] | null
    onRunRecoveryCheck?: (repository: typeof mockRepository) => void
    canRunRecoveryCheck?: boolean
    onRefresh?: () => void
    refreshFailed?: boolean
  }) =>
    open && repository ? (
      <div>
        <span>{repository.name} info dialog</span>
        <span data-testid="dialog-storage">
          {storage === undefined ? 'undefined' : storage === null ? 'null' : storage.size_bytes}
        </span>
        <span data-testid="dialog-pending">{(indexPendingKinds ?? []).join(',')}</span>
        <span data-testid="dialog-archives">{repository.archive_count}</span>
        <span data-testid="dialog-refresh-failed">{String(refreshFailed)}</span>
        <button type="button" onClick={onRefresh}>
          refresh info
        </button>
        {onRunRecoveryCheck ? (
          <button
            type="button"
            disabled={!canRunRecoveryCheck}
            onClick={() => onRunRecoveryCheck(repository)}
          >
            Run guided check
          </button>
        ) : null}
      </div>
    ) : null,
}))

vi.mock('../repositories-page/CreateBackupPlanDialog', () => ({
  CreateBackupPlanDialog: () => null,
}))

vi.mock('../repositories-page/RepositoriesHeader', () => ({
  RepositoriesHeader: () => null,
}))

vi.mock('../repositories-page/RepositoriesToolbar', () => ({
  RepositoriesToolbar: () => null,
}))

vi.mock('../repositories-page/RepositoryGroups', () => ({
  RepositoryGroups: ({
    repositories,
    canBreakLock,
    onCheck,
    onViewInfo,
    onBreakLock,
    onPermanentDelete,
    canPermanentDeleteRepository,
    onJobCompleted,
    onEdit,
  }: {
    repositories: Array<typeof mockRepository>
    canBreakLock: (repository: typeof mockRepository) => boolean
    canPermanentDeleteRepository: (repository: typeof mockRepository) => boolean
    onCheck: (repository: typeof mockRepository) => void
    onViewInfo: (repository: typeof mockRepository) => void
    onBreakLock: (repository: typeof mockRepository) => void
    onPermanentDelete: (repository: typeof mockRepository) => void
    onJobCompleted: (repositoryId: number) => void
    onEdit: (repository: typeof mockRepository) => void
  }) => {
    if (repositories.length === 0) {
      return <div>loading repositories</div>
    }

    return (
      <div data-testid="repository-list">
        <span>{repositories[0].name}</span>
        <button type="button" onClick={() => onCheck(repositories[0])}>
          start check
        </button>
        <button type="button" onClick={() => onViewInfo(repositories[0])}>
          view info
        </button>
        {canBreakLock(repositories[0]) ? (
          <button type="button" onClick={() => onBreakLock(repositories[0])}>
            break lock
          </button>
        ) : null}
        {canPermanentDeleteRepository(repositories[0]) ? (
          <button type="button" onClick={() => onPermanentDelete(repositories[0])}>
            permanent delete
          </button>
        ) : null}
        <button type="button" onClick={() => onJobCompleted(1)}>
          complete check
        </button>
        <button type="button" onClick={() => onEdit(repositories[0])}>
          edit repository
        </button>
      </div>
    )
  },
}))

describe('Repositories', () => {
  beforeEach(() => {
    mockGetInfo.mockResolvedValue({ data: { info: null } })
    vi.clearAllMocks()
    vi.mocked(repositoriesAPI.getRepositories).mockResolvedValue({
      data: { repositories: [mockRepository] },
    } as Awaited<ReturnType<typeof repositoriesAPI.getRepositories>>)
    vi.mocked(backupPlansAPI.list).mockResolvedValue({
      data: { backup_plans: [] },
    } as Awaited<ReturnType<typeof backupPlansAPI.list>>)
    mockLatestCheckJob(buildCheckJob())
    mockCheckRepository.mockResolvedValue({ data: { job_id: 23 } })
    vi.mocked(repositoriesAPI.getStorage).mockResolvedValue({
      data: { repository_id: 1, storage: { size_bytes: 4096 }, index_pending_kinds: ['stats'] },
    } as never)
    vi.mocked(repositoriesAPI.permanentlyDeleteRepository).mockResolvedValue({
      data: { success: true },
    } as Awaited<ReturnType<typeof repositoriesAPI.permanentlyDeleteRepository>>)
  })

  async function runManualCheckToCompletion() {
    renderWithProviders(<Repositories />)

    fireEvent.click(await screen.findByRole('button', { name: 'start check' }))
    fireEvent.click(screen.getByRole('button', { name: 'confirm check' }))

    await waitFor(() => {
      expect(mockCheckRepository).toHaveBeenCalledWith({
        maxDuration: 3600,
        checkExtraFlags: '',
      })
    })

    fireEvent.click(screen.getByRole('button', { name: 'complete check' }))
  }

  describe('list refresh from operation events', () => {
    const event = (overrides: Partial<OperationItem>) =>
      ({
        id: 1,
        kind: 'stats',
        category: 'index',
        status: 'completed',
        ...overrides,
      }) as OperationItem

    async function renderAndSettle() {
      vi.useFakeTimers({ shouldAdvanceTime: true })
      renderWithProviders(<Repositories />)
      await screen.findByText('Broken Repo')
      await waitFor(() => expect(repositoriesAPI.getRepositories).toHaveBeenCalledTimes(1))
    }

    afterEach(() => {
      vi.useRealTimers()
    })

    it("ignores events that do not move the cards' last-run entries", async () => {
      await renderAndSettle()

      operationEventHandlers.onUpdated?.(event({ kind: 'backup', category: 'backup' }))
      operationEventHandlers.onUpdated?.(event({ kind: 'check', category: 'maintenance' }))
      operationEventHandlers.onUpdated?.(
        event({ kind: 'prune', category: 'maintenance', params: { dry_run: true } })
      )
      await vi.advanceTimersByTimeAsync(5000)

      expect(repositoriesAPI.getRepositories).toHaveBeenCalledTimes(1)
    })

    it('refetches when index work ends in failure, so "indexing" placeholders clear', async () => {
      await renderAndSettle()

      operationEventHandlers.onUpdated?.(event({ kind: 'archive_sync', status: 'failed' }))
      await vi.advanceTimersByTimeAsync(2500)

      await waitFor(() => expect(repositoriesAPI.getRepositories).toHaveBeenCalledTimes(2))
    })

    it('does not refetch for a stage starting or a history stage queued', async () => {
      await renderAndSettle()

      operationEventHandlers.onUpdated?.(event({ kind: 'archive_sync', status: 'running' }))
      operationEventHandlers.onUpdated?.(event({ kind: 'history_index', status: 'queued' }))
      operationEventHandlers.onUpdated?.(event({ kind: 'history_index', status: 'failed' }))
      await vi.advanceTimersByTimeAsync(2500)

      expect(repositoriesAPI.getRepositories).toHaveBeenCalledTimes(1)
    })

    it('refetches when a history stage ends well, which moves the last index', async () => {
      await renderAndSettle()

      operationEventHandlers.onUpdated?.(event({ kind: 'history_merge', status: 'completed' }))
      await vi.advanceTimersByTimeAsync(2500)

      await waitFor(() => expect(repositoriesAPI.getRepositories).toHaveBeenCalledTimes(2))
    })

    it('refetches when index work is queued, so "indexing" placeholders appear', async () => {
      await renderAndSettle()

      operationEventHandlers.onUpdated?.(event({ kind: 'archive_sync', status: 'queued' }))
      await vi.advanceTimersByTimeAsync(2500)

      await waitFor(() => expect(repositoriesAPI.getRepositories).toHaveBeenCalledTimes(2))
    })

    it('refetches once per burst of finished index and prune operations', async () => {
      await renderAndSettle()

      operationEventHandlers.onUpdated?.(event({}))
      await vi.advanceTimersByTimeAsync(500)
      operationEventHandlers.onUpdated?.(event({ id: 2, kind: 'archive_sync' }))
      await vi.advanceTimersByTimeAsync(500)
      operationEventHandlers.onUpdated?.(event({ id: 3, kind: 'prune', category: 'maintenance' }))
      await vi.advanceTimersByTimeAsync(1500)
      expect(repositoriesAPI.getRepositories).toHaveBeenCalledTimes(1)

      await vi.advanceTimersByTimeAsync(1000)
      await waitFor(() => expect(repositoriesAPI.getRepositories).toHaveBeenCalledTimes(2))
    })

    it('refetches at most once per minimum interval when completions are spaced out', async () => {
      await renderAndSettle()

      operationEventHandlers.onUpdated?.(event({ status: 'completed_with_warnings' }))
      await vi.advanceTimersByTimeAsync(2100)
      await waitFor(() => expect(repositoriesAPI.getRepositories).toHaveBeenCalledTimes(2))

      // completions 3 s apart, each wider than the debounce
      for (let i = 0; i < 3; i += 1) {
        await vi.advanceTimersByTimeAsync(3000)
        operationEventHandlers.onUpdated?.(event({ id: 10 + i }))
      }
      expect(repositoriesAPI.getRepositories).toHaveBeenCalledTimes(2)

      await vi.advanceTimersByTimeAsync(3000)
      await waitFor(() => expect(repositoriesAPI.getRepositories).toHaveBeenCalledTimes(3))
    })

    it('still refetches during a burst that never pauses', async () => {
      await renderAndSettle()

      for (let i = 0; i < 12; i += 1) {
        operationEventHandlers.onUpdated?.(event({ id: i }))
        await vi.advanceTimersByTimeAsync(1000)
      }

      await waitFor(() => expect(repositoriesAPI.getRepositories).toHaveBeenCalledTimes(2))
    })
  })

  it('announces stored error details when a manual check job fails after the spinner stops', async () => {
    await runManualCheckToCompletion()

    await waitFor(() => {
      expect(toast.error).toHaveBeenCalledWith(
        expect.stringContaining('Repository is not initialized')
      )
    })
  })

  it('announces success when a manual check job completes cleanly', async () => {
    mockLatestCheckJob(buildCheckJob({ status: 'completed', error_message: null }))

    await runManualCheckToCompletion()

    await waitFor(() => {
      expect(toast.success).toHaveBeenCalledWith('Check completed')
    })
  })

  it('announces warnings when a manual check job completes with warnings', async () => {
    mockLatestCheckJob(buildCheckJob({ status: 'completed_with_warnings', error_message: null }))

    await runManualCheckToCompletion()

    await waitFor(() => {
      expect(toast).toHaveBeenCalledWith('Check completed with warnings', { icon: '!' })
    })
  })

  it('announces a fallback error when a failed manual check has no stored message', async () => {
    mockLatestCheckJob(buildCheckJob({ error_message: null }))

    await runManualCheckToCompletion()

    await waitFor(() => {
      expect(toast.error).toHaveBeenCalledWith('Check failed: Check failed')
    })
  })

  it('still announces completion when the check job summary lookup fails', async () => {
    vi.mocked(repositoriesAPI.getRepositoryCheckJobs).mockRejectedValue(new Error('lookup failed'))

    await runManualCheckToCompletion()

    await waitFor(() => {
      expect(toast.success).toHaveBeenCalledWith('Check completed')
    })
  })

  it('opens the existing check confirmation from the repository info recovery action', async () => {
    renderWithProviders(<Repositories />)

    fireEvent.click(await screen.findByRole('button', { name: 'view info' }))
    expect(await screen.findByText('Broken Repo info dialog')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: 'Run guided check' }))

    expect(screen.getByRole('button', { name: 'confirm check' })).toBeInTheDocument()
  })

  it('opens the lock dialog from the repository break lock action', async () => {
    renderWithProviders(<Repositories />)

    fireEvent.click(await screen.findByRole('button', { name: 'break lock' }))

    expect(await screen.findByRole('heading', { name: 'Repository Locked' })).toBeInTheDocument()
    expect(
      screen.getByText('Broken Repo is locked by another process or has a stale lock.')
    ).toBeInTheDocument()
  })

  it('keeps a save failure from a dismissed wizard out of the next one', async () => {
    let fail: (error: unknown) => void = () => {}
    vi.mocked(repositoriesAPI.updateRepository).mockReturnValue(
      new Promise((_, reject) => {
        fail = reject
      }) as never
    )
    renderWithProviders(<Repositories />)

    fireEvent.click(await screen.findByRole('button', { name: 'edit repository' }))
    fireEvent.click(screen.getByRole('button', { name: 'save wizard' }))
    fireEvent.click(screen.getByRole('button', { name: 'dismiss wizard' }))
    fireEvent.click(screen.getByRole('button', { name: 'edit repository' }))
    fail({ response: { data: { detail: 'first save failed' } } })

    await waitFor(() => expect(vi.mocked(toast.error)).toHaveBeenCalled())
    expect(screen.getByTestId('wizard')).toBeInTheDocument()
    expect(screen.queryByText(/first save failed|wizardFailed/)).not.toBeInTheDocument()
  })

  it('permanently deletes a repository after typed confirmation and removes it from the list', async () => {
    const user = userEvent.setup()
    vi.mocked(repositoriesAPI.getRepositories)
      .mockResolvedValueOnce({
        data: { repositories: [mockRepository] },
      } as Awaited<ReturnType<typeof repositoriesAPI.getRepositories>>)
      .mockResolvedValue({
        data: { repositories: [] },
      } as Awaited<ReturnType<typeof repositoriesAPI.getRepositories>>)
    renderWithProviders(<Repositories />)

    expect(await screen.findByText('Broken Repo')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'permanent delete' }))

    expect(
      await screen.findByRole('heading', { name: 'Permanently delete repository files' })
    ).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Permanently delete files' })).toBeDisabled()

    await user.type(screen.getByLabelText('Type repository name to confirm'), 'Broken Repo')
    await user.click(screen.getByRole('button', { name: 'Permanently delete files' }))

    await waitFor(() => {
      expect(repositoriesAPI.permanentlyDeleteRepository).toHaveBeenCalledWith(
        1,
        { confirmation_phrase: 'Broken Repo', understood: true },
        false
      )
    })
    await waitFor(() => {
      expect(screen.queryByText('Broken Repo')).not.toBeInTheDocument()
    })
    expect(toast.success).toHaveBeenCalledWith('Repository permanently deleted')
  })

  it('keeps the repository visible when permanent deletion fails', async () => {
    const user = userEvent.setup()
    vi.mocked(repositoriesAPI.permanentlyDeleteRepository).mockRejectedValue({
      response: { data: { detail: 'permission denied' } },
    })
    renderWithProviders(<Repositories />)

    expect(await screen.findByText('Broken Repo')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'permanent delete' }))
    await user.type(screen.getByLabelText('Type repository name to confirm'), 'Broken Repo')
    await user.click(screen.getByRole('button', { name: 'Permanently delete files' }))

    await waitFor(() => {
      expect(toast.error).toHaveBeenCalledWith('permission denied')
    })
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(
      within(screen.getByTestId('repository-list')).getByText('Broken Repo')
    ).toBeInTheDocument()
  })

  describe('info dialog refresh', () => {
    it('runs no live info on open, and refetches the list and figures after a refresh', async () => {
      renderWithProviders(<Repositories />)
      fireEvent.click(await screen.findByRole('button', { name: 'view info' }))
      await waitFor(() => expect(repositoriesAPI.getStorage).toHaveBeenCalledWith(1))
      expect(mockGetInfo).not.toHaveBeenCalled()
      const listCalls = vi.mocked(repositoriesAPI.getRepositories).mock.calls.length

      fireEvent.click(screen.getByRole('button', { name: 'refresh info' }))

      await waitFor(() => expect(mockGetInfo).toHaveBeenCalledTimes(1))
      await waitFor(() =>
        expect(vi.mocked(repositoriesAPI.getRepositories).mock.calls.length).toBeGreaterThan(
          listCalls
        )
      )
      expect(screen.getByTestId('dialog-refresh-failed')).toHaveTextContent('false')
    })

    it('tells the dialog when the refresh failed', async () => {
      mockGetInfo.mockRejectedValueOnce({ response: { status: 500, data: {} } })
      renderWithProviders(<Repositories />)
      fireEvent.click(await screen.findByRole('button', { name: 'view info' }))
      fireEvent.click(await screen.findByRole('button', { name: 'refresh info' }))

      await waitFor(() =>
        expect(screen.getByTestId('dialog-refresh-failed')).toHaveTextContent('true')
      )
    })
  })

  describe('info dialog storage figures', () => {
    it('hands the dialog the detail storage and pending kinds, refreshed when index work ends', async () => {
      renderWithProviders(<Repositories />)
      fireEvent.click(await screen.findByRole('button', { name: 'view info' }))

      await waitFor(() => expect(screen.getByTestId('dialog-storage')).toHaveTextContent('4096'))
      expect(screen.getByTestId('dialog-pending')).toHaveTextContent('stats')
      expect(repositoriesAPI.getStorage).toHaveBeenCalledWith(1)

      vi.mocked(repositoriesAPI.getStorage).mockResolvedValue({
        data: { repository_id: 1, storage: { size_bytes: 8192 }, index_pending_kinds: [] },
      } as never)
      operationEventHandlers.onUpdated?.({
        id: 9,
        kind: 'stats',
        category: 'index',
        status: 'failed',
        repository_id: 1,
      } as OperationItem)

      await waitFor(() => expect(screen.getByTestId('dialog-storage')).toHaveTextContent('8192'), {
        timeout: 4000,
      })
      expect(screen.getByTestId('dialog-pending')).toHaveTextContent('')
    })

    it('hands the dialog the list row as refetched, so its archive count moves too', async () => {
      renderWithProviders(<Repositories />)
      fireEvent.click(await screen.findByRole('button', { name: 'view info' }))
      await waitFor(() => expect(screen.getByTestId('dialog-archives')).toHaveTextContent('0'))

      vi.mocked(repositoriesAPI.getRepositories).mockResolvedValue({
        data: { repositories: [{ ...mockRepository, archive_count: 5 }] },
      } as Awaited<ReturnType<typeof repositoriesAPI.getRepositories>>)
      operationEventHandlers.onUpdated?.({
        id: 41,
        kind: 'archive_sync',
        category: 'index',
        status: 'completed',
        repository_id: 1,
      } as OperationItem)

      await waitFor(() => expect(screen.getByTestId('dialog-archives')).toHaveTextContent('5'), {
        timeout: 4000,
      })
    })

    it('refreshes the open dialog when a history stage ends, which moves no card', async () => {
      renderWithProviders(<Repositories />)
      fireEvent.click(await screen.findByRole('button', { name: 'view info' }))
      await waitFor(() => expect(screen.getByTestId('dialog-pending')).toHaveTextContent('stats'))

      vi.mocked(repositoriesAPI.getStorage).mockResolvedValue({
        data: { repository_id: 1, storage: { size_bytes: 4096 }, index_pending_kinds: [] },
      } as never)
      operationEventHandlers.onUpdated?.({
        id: 51,
        kind: 'history_merge',
        category: 'index',
        status: 'completed',
        repository_id: 1,
      } as OperationItem)

      await waitFor(
        () => expect(screen.getByTestId('dialog-pending')).not.toHaveTextContent('stats'),
        { timeout: 4000 }
      )
    })

    it('refreshes the open dialog even when another repository ends a burst', async () => {
      renderWithProviders(<Repositories />)
      fireEvent.click(await screen.findByRole('button', { name: 'view info' }))
      await waitFor(() => expect(screen.getByTestId('dialog-storage')).toHaveTextContent('4096'))

      vi.mocked(repositoriesAPI.getStorage).mockResolvedValue({
        data: { repository_id: 1, storage: { size_bytes: 8192 }, index_pending_kinds: [] },
      } as never)
      operationEventHandlers.onUpdated?.({
        id: 31,
        kind: 'stats',
        category: 'index',
        status: 'completed',
        repository_id: 1,
      } as OperationItem)
      // repository 2's event lands inside repository 1's debounce window
      operationEventHandlers.onUpdated?.({
        id: 32,
        kind: 'stats',
        category: 'index',
        status: 'completed',
        repository_id: 2,
      } as OperationItem)

      await waitFor(() => expect(screen.getByTestId('dialog-storage')).toHaveTextContent('8192'), {
        timeout: 4000,
      })
    })

    it('keeps an explicit null from the detail instead of the list row', async () => {
      vi.mocked(repositoriesAPI.getRepositories).mockResolvedValue({
        data: { repositories: [{ ...mockRepository, storage: { size_bytes: 1 } }] },
      } as Awaited<ReturnType<typeof repositoriesAPI.getRepositories>>)
      vi.mocked(repositoriesAPI.getStorage).mockResolvedValue({
        data: { repository_id: 1, storage: null, index_pending_kinds: [] },
      } as never)
      renderWithProviders(<Repositories />)
      fireEvent.click(await screen.findByRole('button', { name: 'view info' }))

      await waitFor(() => expect(screen.getByTestId('dialog-storage')).toHaveTextContent('null'))
    })
  })
})
