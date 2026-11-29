import { render, screen, fireEvent, waitFor } from '@testing-library/react'
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import Dashboard from '../DashboardV3'
import { formatDateTimeFull } from '../../utils/dateUtils'
import {
  createRemoteBackendClient,
  resetRemoteBackendStateForTests,
} from '../../services/remoteBackends/storage'

// ─── Mocks ────────────────────────────────────────────────────────────────────

const mockNavigate = vi.fn()
const { getOverviewMock, listRemotesMock } = vi.hoisted(() => ({
  getOverviewMock: vi.fn(),
  listRemotesMock: vi.fn(),
}))

vi.mock('react-router-dom', () => ({
  useNavigate: () => mockNavigate,
}))

vi.mock('../../context/ThemeContext', () => ({
  useTheme: () => ({ mode: 'dark', effectiveMode: 'dark' }),
}))

vi.mock('../../utils/basePath', () => ({
  BASE_PATH: '',
}))

// Covered by its own tests; it needs auth and its own endpoint.
vi.mock('../dashboard-v3/ThisMachinePanel', () => ({
  ThisMachinePanel: () => null,
}))

vi.mock('../../services/api', () => ({
  dashboardAPI: {
    getOverview: getOverviewMock,
  },
  rcloneAPI: {
    listRemotes: listRemotesMock,
  },
}))

// ─── Helpers ──────────────────────────────────────────────────────────────────

const createQueryClient = () => new QueryClient({ defaultOptions: { queries: { retry: false } } })

function renderDashboard() {
  return render(
    <QueryClientProvider client={createQueryClient()}>
      <Dashboard />
    </QueryClientProvider>
  )
}

function mockFetchSuccess(data: unknown) {
  getOverviewMock.mockResolvedValueOnce({ data })
}

function mockFetchError() {
  getOverviewMock.mockRejectedValueOnce(new Error('Failed'))
}

function makeOverview(overrides: Record<string, unknown> = {}) {
  return {
    summary: {
      total_repositories: 2,
      local_repositories: 1,
      ssh_repositories: 1,
      active_schedules: 1,
      total_schedules: 2,
      active_backup_plans: 1,
      total_backup_plans: 2,
      active_automations: 2,
      total_automations: 4,
      success_rate_30d: 83.3,
      successful_jobs_30d: 5,
      failed_jobs_30d: 1,
      total_jobs_30d: 6,
    },
    storage: {
      total_size: '10.5 GB',
      total_size_bytes: 11274289152,
      total_archives: 24,
      average_dedup_ratio: 2.5,
      breakdown: [
        { name: 'my-server', size: '6 GB', size_bytes: 6442450944, percentage: 57 },
        { name: 'backup-nas', size: '4.5 GB', size_bytes: 4831838208, percentage: 43 },
      ],
    },
    repository_health: [
      {
        id: 1,
        name: 'my-server',
        type: 'local',
        mode: 'full' as const,
        last_backup: '2026-03-30T10:00:00+00:00',
        last_check: '2026-03-29T10:00:00+00:00',
        last_compact: null,
        last_restore_check: '2026-03-28T10:00:00+00:00',
        archive_count: 14,
        total_size: '6 GB',
        health_status: 'healthy' as const,
        warnings: [],
        next_run: '2026-03-31T10:00:00+00:00',
        has_schedule: true,
        schedule_enabled: true,
        schedule_name: 'Daily',
        backup_plan_count: 1,
        backup_plan_scheduled_count: 1,
        backup_plan_names: ['Nightly Documents'],
        backup_plan_next_run: '2026-03-31T09:00:00+00:00',
        restore_check_configured: true,
        latest_restore_check_status: 'completed',
        latest_restore_check_error: null,
        dimension_health: {
          backup: 'healthy' as const,
          check: 'healthy' as const,
          compact: 'warning' as const,
          restore: 'healthy' as const,
        },
      },
      {
        id: 2,
        name: 'backup-nas',
        type: 'ssh',
        mode: 'observe' as const,
        last_backup: null,
        last_check: null,
        last_compact: null,
        last_restore_check: null,
        archive_count: 0,
        total_size: '0 B',
        health_status: 'critical' as const,
        warnings: ['No archives detected'],
        next_run: null,
        has_schedule: false,
        schedule_enabled: false,
        schedule_name: null,
        backup_plan_count: 0,
        backup_plan_scheduled_count: 0,
        backup_plan_names: [],
        backup_plan_next_run: null,
        restore_check_configured: false,
        latest_restore_check_status: null,
        latest_restore_check_error: null,
        dimension_health: {
          backup: 'critical' as const,
          check: 'unknown' as const,
          compact: 'critical' as const,
          restore: 'unknown' as const,
        },
      },
    ],
    upcoming_tasks: [],
    activity_timeline: [
      { date: '2026-03-30', type: 'backup', total: 1, failed: 0 },
      { date: '2026-03-29', type: 'backup', total: 1, failed: 1 },
    ],
    current_failures: [
      {
        id: 2,
        type: 'backup',
        status: 'failed',
        repository: 'backup-nas',
        timestamp: '2026-03-29T08:00:00+00:00',
        message: 'Backup failed',
        error: 'Connection refused',
      },
    ],
    system_metrics: {
      cpu_usage: 12,
      cpu_count: 4,
      memory_usage: 45,
      memory_total: 8589934592,
      memory_available: 4724464435,
      disk_usage: 68,
      disk_total: 107374182400,
      disk_free: 34359738368,
    },
    ...overrides,
  }
}

beforeEach(() => {
  vi.clearAllMocks()
  getOverviewMock.mockResolvedValue({ data: makeOverview() })
  listRemotesMock.mockResolvedValue({ data: { remotes: [] } })
  // Default: suppress localStorage access
  vi.stubGlobal('localStorage', {
    getItem: () => 'test-token',
    removeItem: vi.fn(),
    setItem: vi.fn(),
  })
  resetRemoteBackendStateForTests()
})

// ─── Tests ────────────────────────────────────────────────────────────────────

describe('DashboardV3', () => {
  describe('API calls', () => {
    it('fetches overview through the shared dashboard API on mount', async () => {
      renderDashboard()
      await waitFor(() => screen.getAllByText('my-server'))
      expect(getOverviewMock).toHaveBeenCalledTimes(1)
    })

    it('renders overview data returned by the shared API', async () => {
      getOverviewMock.mockResolvedValueOnce({ data: makeOverview() })
      renderDashboard()
      await waitFor(() => screen.getAllByText('my-server'))
      expect(screen.getAllByText('backup-nas').length).toBeGreaterThan(0)
    })

    it('fetches exactly once on initial render', async () => {
      renderDashboard()
      await waitFor(() => screen.getAllByText('my-server'))
      expect(getOverviewMock).toHaveBeenCalledTimes(1)
    })
  })

  describe('loading and error states', () => {
    it('shows loading skeletons before data arrives', () => {
      getOverviewMock.mockReturnValueOnce(new Promise(() => {}) as never)
      renderDashboard()
      expect(document.querySelectorAll('.MuiSkeleton-root').length).toBeGreaterThan(0)
    })

    it('shows error alert when fetch fails', async () => {
      mockFetchError()
      renderDashboard()
      await waitFor(() => expect(screen.getByRole('alert')).toBeInTheDocument())
    })
  })

  describe('system status banner', () => {
    it('shows "All systems nominal" when no repos are critical or warning', async () => {
      const data = makeOverview({
        repository_health: [
          {
            ...makeOverview().repository_health[0],
            health_status: 'healthy',
            dimension_health: {
              backup: 'healthy',
              check: 'healthy',
              compact: 'healthy',
              restore: 'healthy',
            },
          },
        ],
      })
      mockFetchSuccess(data)
      renderDashboard()
      await waitFor(() => expect(screen.getByText('All systems nominal')).toBeInTheDocument())
    })

    it('shows critical count when repos are critical', async () => {
      mockFetchSuccess(makeOverview())
      renderDashboard()
      // "1 critical" appears in both the status banner and the chips row
      await waitFor(() => expect(screen.getAllByText('1 critical').length).toBeGreaterThan(0))
    })
  })

  describe('quick stats bar', () => {
    it('renders total repository count', async () => {
      mockFetchSuccess(makeOverview())
      renderDashboard()
      await waitFor(() => expect(screen.getByText('2')).toBeInTheDocument())
    })

    it('renders storage total', async () => {
      mockFetchSuccess(makeOverview())
      renderDashboard()
      await waitFor(() => expect(screen.getAllByText('10.5 GB').length).toBeGreaterThan(0))
    })

    it('renders automation ratio including backup plans and legacy schedules', async () => {
      mockFetchSuccess(makeOverview())
      renderDashboard()
      await waitFor(() => expect(screen.getByText('2/4')).toBeInTheDocument())
    })

    it('shows "Never" when no repository has a past backup', async () => {
      const data = makeOverview({
        repository_health: makeOverview().repository_health.map((r) => ({
          ...r,
          last_backup: null,
        })),
      })
      mockFetchSuccess(data)
      renderDashboard()
      await waitFor(() => expect(screen.getAllByText('Never').length).toBeGreaterThan(0))
    })
  })

  describe('success donut', () => {
    it('shows success rate percentage', async () => {
      mockFetchSuccess(makeOverview())
      renderDashboard()
      await waitFor(() => expect(screen.getByText('83%')).toBeInTheDocument())
    })

    it('shows passed and failed counts', async () => {
      mockFetchSuccess(makeOverview())
      renderDashboard()
      await waitFor(() => {
        expect(screen.getByText('5')).toBeInTheDocument()
        expect(screen.getByText('1')).toBeInTheDocument()
      })
    })

    it('shows job ratio label', async () => {
      mockFetchSuccess(makeOverview())
      renderDashboard()
      await waitFor(() => expect(screen.getByText('5/6')).toBeInTheDocument())
    })
  })

  describe('resources card', () => {
    it('keeps peer resource gauges in one stable three-column row', async () => {
      mockFetchSuccess(makeOverview())
      renderDashboard()

      await waitFor(() => expect(screen.getByText('Resources')).toBeInTheDocument())

      expect(screen.getByTestId('dashboard-resource-gauge-grid')).toHaveStyle({
        gridTemplateColumns: 'repeat(3, minmax(0, 1fr))',
      })
      expect(screen.getByText('3.6/8.0G')).toBeInTheDocument()
      expect(screen.getByText('68/100G')).toBeInTheDocument()
    })
  })

  describe('repository health grid', () => {
    it('renders a card for each repository', async () => {
      mockFetchSuccess(makeOverview())
      renderDashboard()
      // names appear in both the health grid and the storage legend
      await waitFor(() => {
        expect(screen.getAllByText('my-server').length).toBeGreaterThan(0)
        expect(screen.getAllByText('backup-nas').length).toBeGreaterThan(0)
      })
    })

    it('uses two-column dense packing for mixed warning and healthy repositories', async () => {
      const [firstRepo] = makeOverview().repository_health
      const healthyDimensions = {
        backup: 'healthy' as const,
        check: 'healthy' as const,
        compact: 'healthy' as const,
        restore: 'healthy' as const,
      }
      const repositoryHealth = [
        {
          ...firstRepo,
          id: 1,
          name: 'Immich Onsite',
          health_status: 'warning' as const,
          dimension_health: {
            ...firstRepo.dimension_health,
            check: 'warning' as const,
            restore: 'warning' as const,
          },
        },
        {
          ...firstRepo,
          id: 2,
          name: 'Databases Backup',
          health_status: 'healthy' as const,
          archive_count: 1,
          total_size: '20.97 MB',
          dimension_health: healthyDimensions,
        },
        {
          ...firstRepo,
          id: 3,
          name: 'Immich Backup',
          type: 'ssh' as const,
          health_status: 'healthy' as const,
          archive_count: 4,
          total_size: '821.73 GB',
          dimension_health: healthyDimensions,
        },
      ]

      mockFetchSuccess(makeOverview({ repository_health: repositoryHealth }))
      renderDashboard()

      await waitFor(() => expect(screen.getByText('Repository Health')).toBeInTheDocument())

      const grid = screen.getByTestId('dashboard-repository-health-grid')
      expect(grid).toHaveAttribute('data-layout', 'two-column-dense')
      expect(grid).toHaveStyle('--repository-health-grid-columns: minmax(0, 1fr) minmax(0, 1fr)')
      expect(screen.getByTestId('dashboard-repository-health-card-1')).toHaveStyle({
        gridRow: 'span 2',
      })
      expect(screen.getByTestId('dashboard-repository-health-card-2')).toHaveStyle({
        gridRow: 'span 1',
      })
      expect(screen.getByTestId('dashboard-repository-health-card-3')).toHaveStyle({
        gridRow: 'span 1',
      })
    })

    it('shows "No repositories" when list is empty', async () => {
      mockFetchSuccess(makeOverview({ repository_health: [] }))
      renderDashboard()
      await waitFor(() => expect(screen.getByText('No repositories')).toBeInTheDocument())
    })

    it('clicking a repo card navigates to /repositories', async () => {
      mockFetchSuccess(makeOverview())
      renderDashboard()
      await waitFor(() => screen.getAllByText('my-server'))
      // 'my-server' appears in both the storage legend (index 0) and the health grid card (index 1)
      fireEvent.click(screen.getAllByText('my-server')[1])
      expect(mockNavigate).toHaveBeenCalledWith('/repositories')
    })

    it('omits the schedule badge for repos without a schedule', async () => {
      mockFetchSuccess(makeOverview())
      renderDashboard()
      // Wait for the dashboard to settle (the no-schedule repo's name renders in the grid).
      await waitFor(() => expect(screen.getAllByText('backup-nas').length).toBeGreaterThan(0))
      // The no-schedule repo (backup-nas) should render no "manual" label; absence of
      // a schedule pill is what conveys "manual" now.
      expect(screen.queryByText('manual')).not.toBeInTheDocument()
    })

    it('shows "paused" badge for repos with a disabled schedule', async () => {
      const data = makeOverview({
        repository_health: makeOverview().repository_health.map((r, i) =>
          i === 0
            ? {
                ...r,
                has_schedule: true,
                schedule_enabled: false,
                backup_plan_count: 0,
                backup_plan_scheduled_count: 0,
                backup_plan_names: [],
                backup_plan_next_run: null,
              }
            : r
        ),
      })
      mockFetchSuccess(data)
      renderDashboard()
      await waitFor(() => expect(screen.getByText('paused')).toBeInTheDocument())
    })

    it('shows observe-only badge and monitoring dimensions for observe repositories', async () => {
      mockFetchSuccess(makeOverview())
      renderDashboard()
      await waitFor(() => expect(screen.getAllByText('Observe Only').length).toBeGreaterThan(0))
      expect(screen.getByText('FRESH')).toBeInTheDocument()
      expect(screen.getByText('ARCHIVES')).toBeInTheDocument()
      expect(screen.getAllByText('RESTORE').length).toBeGreaterThan(0)
    })

    it('shows restore check status for observe repositories', async () => {
      const observeRepo = {
        ...makeOverview().repository_health[1],
        restore_check_configured: true,
        latest_restore_check_status: 'failed',
        latest_restore_check_error: 'Probe path missing',
        dimension_health: {
          ...makeOverview().repository_health[1].dimension_health,
          restore: 'critical',
        },
      }
      mockFetchSuccess(makeOverview({ repository_health: [observeRepo] }))
      renderDashboard()

      await waitFor(() => expect(screen.getByText('Observe Only')).toBeInTheDocument())
      expect(screen.getByText('RESTORE')).toBeInTheDocument()
      expect(screen.getByText('Failed')).toBeInTheDocument()
    })

    it('shows restore verification as a health dimension for full repositories', async () => {
      // Healthy repos collapse to a compact row without the dimension footer,
      // so promote my-server to warning to exercise the full-card RESTORE cell.
      const data = makeOverview({
        repository_health: makeOverview().repository_health.map((r, i) =>
          i === 0
            ? {
                ...r,
                health_status: 'warning' as const,
                dimension_health: { ...r.dimension_health, restore: 'warning' as const },
              }
            : r
        ),
      })
      mockFetchSuccess(data)
      renderDashboard()
      await waitFor(() => screen.getAllByText('my-server'))

      expect(screen.getAllByText('RESTORE').length).toBeGreaterThan(0)
      expect(
        screen.getAllByLabelText(formatDateTimeFull('2026-03-28T10:00:00+00:00')).length
      ).toBeGreaterThan(0)
    })

    it('shows canary setup-needed restore checks as needs backup', async () => {
      const data = makeOverview({
        repository_health: makeOverview().repository_health.map((r, i) =>
          i === 0
            ? {
                ...r,
                // Healthy repos collapse to a compact row without the dim grid;
                // a warning restore dimension implies the rollup is at least warning.
                health_status: 'warning' as const,
                last_restore_check: null,
                latest_restore_check_status: 'needs_backup',
                latest_restore_check_error: 'Run a backup, then run this restore check again.',
                dimension_health: {
                  ...r.dimension_health,
                  restore: 'warning',
                },
              }
            : r
        ),
      })
      mockFetchSuccess(data)
      renderDashboard()

      await waitFor(() => expect(screen.getByText('Behind')).toBeInTheDocument())
    })

    it('shows backup plan coverage on repository cards', async () => {
      // The compact healthy card omits the plan chip and plan name; promote
      // my-server to warning so the full card (with plan coverage) renders.
      const data = makeOverview({
        repository_health: makeOverview().repository_health.map((r, i) =>
          i === 0 ? { ...r, health_status: 'warning' as const } : r
        ),
      })
      mockFetchSuccess(data)
      renderDashboard()
      await waitFor(() => expect(screen.getByText('Nightly Documents')).toBeInTheDocument())
      expect(screen.getByText('1 plan')).toBeInTheDocument()
    })

    it('adds full timestamp tooltips to relative health times', async () => {
      // Tooltips live in the full card's dimension grid; the compact healthy
      // card has no per-dimension tooltips. Promote my-server to warning so
      // its last_backup and last_check times render with the title attribute.
      const data = makeOverview({
        repository_health: makeOverview().repository_health.map((r, i) =>
          i === 0 ? { ...r, health_status: 'warning' as const } : r
        ),
      })
      mockFetchSuccess(data)
      renderDashboard()
      await waitFor(() => screen.getAllByText('my-server'))

      expect(
        screen.getAllByLabelText(formatDateTimeFull('2026-03-30T10:00:00+00:00')).length
      ).toBeGreaterThan(0)
      expect(
        screen.getAllByLabelText(formatDateTimeFull('2026-03-29T10:00:00+00:00')).length
      ).toBeGreaterThan(0)
    })
  })

  describe('storage panel', () => {
    it('shows storage total in bottom storage panel', async () => {
      mockFetchSuccess(makeOverview())
      renderDashboard()
      await waitFor(() => expect(screen.getAllByText('10.5 GB').length).toBeGreaterThan(0))
    })

    it('shows dedup ratio', async () => {
      mockFetchSuccess(makeOverview())
      renderDashboard()
      await waitFor(() => expect(screen.getByText('2.50×')).toBeInTheDocument())
    })

    it('shows repo names in storage legend', async () => {
      mockFetchSuccess(makeOverview())
      renderDashboard()
      await waitFor(() => {
        expect(screen.getAllByText('my-server').length).toBeGreaterThan(0)
        expect(screen.getAllByText('backup-nas').length).toBeGreaterThan(0)
      })
    })

    it('hides dedup ratio when null', async () => {
      const data = makeOverview({
        storage: { ...makeOverview().storage, average_dedup_ratio: null },
      })
      mockFetchSuccess(data)
      renderDashboard()
      await waitFor(() => screen.getAllByText('my-server'))
      expect(screen.queryByText(/Dedup ratio/)).not.toBeInTheDocument()
    })
  })

  describe('activity section', () => {
    it('shows "No activity recorded yet" when the timeline is empty', async () => {
      mockFetchSuccess(makeOverview({ activity_timeline: [], current_failures: [] }))
      renderDashboard()
      await waitFor(() => expect(screen.getByText('No activity recorded yet')).toBeInTheDocument())
    })

    it('shows recent failures section when the server reports failures', async () => {
      mockFetchSuccess(makeOverview())
      renderDashboard()
      await waitFor(() => expect(screen.getByText('Recent failures')).toBeInTheDocument())
    })

    it('shows failed repo name in recent failures', async () => {
      mockFetchSuccess(makeOverview())
      renderDashboard()
      await waitFor(() => {
        const failures = screen.getByText('Recent failures')
        expect(failures).toBeInTheDocument()
        expect(screen.getAllByText('backup-nas').length).toBeGreaterThan(0)
      })
    })

    it('hides recent failures section when no failures', async () => {
      const data = makeOverview({ current_failures: [] })
      mockFetchSuccess(data)
      renderDashboard()
      await waitFor(() => screen.getAllByText('my-server'))
      expect(screen.queryByText('Recent failures')).not.toBeInTheDocument()
    })

    it("derives the timeline and the failures from an older backend's feed", async () => {
      const data = makeOverview() as Record<string, unknown>
      delete data.activity_timeline
      delete data.current_failures
      data.activity_feed = [
        {
          id: 11,
          type: 'backup',
          status: 'completed',
          repository: 'backup-nas',
          timestamp: '2026-03-30T11:00:00+00:00',
          message: 'Backup completed',
          error: null,
        },
        {
          id: 10,
          type: 'backup',
          status: 'failed',
          repository: 'backup-nas',
          timestamp: '2026-03-30T10:00:00+00:00',
          message: 'Backup failed',
          error: 'Disk full before cleanup',
        },
        {
          id: 12,
          type: 'check',
          status: 'failed',
          repository: 'backup-nas',
          timestamp: '2026-03-30T09:00:00+00:00',
          message: 'Check failed',
          error: 'Repository check still failing',
        },
      ]
      mockFetchSuccess(data)
      renderDashboard()
      await waitFor(() => expect(screen.getByText('Recent failures')).toBeInTheDocument())
      // the later completed backup resolves the failed one, the check stays
      expect(screen.queryByText('Disk full before cleanup')).not.toBeInTheDocument()
      expect(screen.getByText('Repository check still failing')).toBeInTheDocument()
      expect(screen.queryByText('No activity recorded yet')).not.toBeInTheDocument()
    })

    it('asks for the timeline in the viewer time zone', async () => {
      mockFetchSuccess(makeOverview())
      renderDashboard()
      await waitFor(() => expect(getOverviewMock).toHaveBeenCalled())
      expect(getOverviewMock).toHaveBeenCalledWith(Intl.DateTimeFormat().resolvedOptions().timeZone)
    })
  })

  describe('upcoming automation panel', () => {
    it('renders scheduled backup plans from upcoming tasks', async () => {
      mockFetchSuccess(
        makeOverview({
          upcoming_tasks: [
            {
              id: 7,
              type: 'backup_plan',
              name: 'Nightly Documents',
              repositories: ['my-server', 'backup-nas'],
              cron: '0 3 * * *',
              timezone: 'UTC',
              next_run: '2026-03-31T03:00:00+00:00',
            },
          ],
        })
      )

      renderDashboard()

      await waitFor(() => expect(screen.getByText('Upcoming backups')).toBeInTheDocument())
      expect(screen.getByText('Backup Plan')).toBeInTheDocument()
      expect(screen.getAllByText('Nightly Documents').length).toBeGreaterThan(0)
      expect(screen.getByText('2 repositories')).toBeInTheDocument()
    })
  })

  describe('operations launchpad', () => {
    it('summarizes newer Borg UI capabilities and routes actions to existing workflows', async () => {
      listRemotesMock.mockResolvedValueOnce({
        data: {
          remotes: [
            { id: 10, name: 'prod-s3', provider: 's3' },
            { id: 11, name: 'archive-b2', provider: 'b2' },
          ],
        },
      })
      vi.stubGlobal('localStorage', {
        getItem: (key: string) => {
          return key === 'borg_ui_active_backend_target' ? null : 'test-token'
        },
      })
      createRemoteBackendClient({
        name: 'Offsite client',
        backendUrl: 'https://offsite.example.com',
      })
      mockFetchSuccess(makeOverview())
      renderDashboard()

      await waitFor(() => screen.getAllByText('my-server'))
      expect(screen.getByText('Operations launchpad')).toBeInTheDocument()
      expect(screen.getByText('Backup plans')).toBeInTheDocument()
      expect(screen.getByText('2 plans')).toBeInTheDocument()
      await waitFor(() => expect(screen.getByText('Cloud storage')).toBeInTheDocument())
      expect(screen.getByText('2 remotes')).toBeInTheDocument()
      expect(screen.getByText('Remote clients')).toBeInTheDocument()
      expect(screen.getByText('1 client')).toBeInTheDocument()
      expect(screen.getByText('Restore verification')).toBeInTheDocument()
      expect(screen.getByText('1/2 covered')).toBeInTheDocument()

      fireEvent.click(screen.getByRole('button', { name: /open backup plans/i }))
      expect(mockNavigate).toHaveBeenCalledWith('/backup-plans')

      fireEvent.click(screen.getByRole('button', { name: /open cloud storage/i }))
      expect(mockNavigate).toHaveBeenCalledWith('/cloud-storage')

      fireEvent.click(screen.getByRole('button', { name: /open remote clients/i }))
      expect(mockNavigate).toHaveBeenCalledWith('/remote-clients')

      fireEvent.click(screen.getByRole('button', { name: /open restore verification/i }))
      expect(mockNavigate).toHaveBeenCalledWith('/schedule/restore-checks')
    })
  })

  describe('refresh button', () => {
    it('triggers a new fetch when clicked', async () => {
      getOverviewMock.mockResolvedValue({ data: makeOverview() })
      renderDashboard()
      await waitFor(() => screen.getAllByText('my-server'))

      const callsBefore = getOverviewMock.mock.calls.length
      fireEvent.click(screen.getByText('Refresh'))
      await waitFor(() => expect(getOverviewMock.mock.calls.length).toBeGreaterThan(callsBefore))
    })
  })
})
