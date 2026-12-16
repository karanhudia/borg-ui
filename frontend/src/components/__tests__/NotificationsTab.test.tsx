import type { ReactNode } from 'react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, screen, renderWithProviders } from '../../test/test-utils'
import NotificationsTab from '../NotificationsTab'
import {
  notificationsAPI,
  personalNotificationsAPI,
  repositoriesAPI,
  settingsAPI,
} from '../../services/api'

vi.mock('../../services/api', () => ({
  notificationsAPI: {
    list: vi.fn(),
    create: vi.fn(),
    update: vi.fn(),
    delete: vi.fn(),
    test: vi.fn(),
  },
  personalNotificationsAPI: {
    list: vi.fn(),
    create: vi.fn(),
    update: vi.fn(),
    delete: vi.fn(),
    test: vi.fn(),
  },
  settingsAPI: {
    getSystemSettings: vi.fn(),
  },
  repositoriesAPI: {
    list: vi.fn(),
  },
}))

vi.mock('../../hooks/useAnalytics', () => ({
  useAnalytics: () => ({
    trackNotifications: vi.fn(),
    EventAction: {
      CREATE: 'Create',
      EDIT: 'Edit',
      DELETE: 'Delete',
      TEST: 'Test',
      VIEW: 'View',
    },
  }),
}))

vi.mock('../shared/ResponsiveDialog', () => ({
  default: ({
    open,
    children,
    footer,
  }: {
    open: boolean
    children: ReactNode
    footer?: ReactNode
  }) =>
    open ? (
      <div>
        {children}
        {footer}
      </div>
    ) : null,
}))

vi.mock('../PersonalNotificationsSwitch', () => ({
  default: () => <div>PersonalNotificationsSwitch</div>,
}))

vi.mock('../MultiRepositorySelector', () => ({
  default: () => <div>MultiRepositorySelector</div>,
}))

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

describe('NotificationsTab', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(notificationsAPI.list).mockResolvedValue({ data: [] } as never)
    vi.mocked(repositoriesAPI.list).mockResolvedValue({ data: { repositories: [] } } as never)
    vi.mocked(notificationsAPI.create).mockResolvedValue({ data: {} } as never)
    vi.mocked(notificationsAPI.update).mockResolvedValue({ data: {} } as never)
    vi.mocked(personalNotificationsAPI.list).mockResolvedValue({ data: [] } as never)
    vi.mocked(personalNotificationsAPI.create).mockResolvedValue({ data: {} } as never)
    vi.mocked(settingsAPI.getSystemSettings).mockResolvedValue({
      data: { settings: { personal_notifications_enabled: true } },
    } as never)
  })

  it('renders a backup warning toggle in the notification form', async () => {
    renderWithProviders(<NotificationsTab />)

    fireEvent.click(await screen.findByRole('button', { name: /add service/i }))

    expect(await screen.findByLabelText('Warning')).toBeInTheDocument()
    expect(screen.getByLabelText(/stale backup alerts/i)).toBeInTheDocument()
    expect(screen.getByLabelText(/backup reports/i)).toBeInTheDocument()
  })

  it('submits monitoring and report notification toggles', async () => {
    renderWithProviders(<NotificationsTab />)

    fireEvent.click(await screen.findByRole('button', { name: /add service/i }))
    fireEvent.change(screen.getByLabelText(/service name/i), { target: { value: 'Ops Alerts' } })
    fireEvent.change(screen.getByLabelText(/service url/i, { selector: 'input' }), {
      target: { value: 'json://example' },
    })
    fireEvent.click(screen.getByLabelText(/stale backup alerts/i))
    fireEvent.click(screen.getByRole('button', { name: /^add$/i }))

    await vi.waitFor(() => {
      expect(notificationsAPI.create).toHaveBeenCalled()
    })
    expect(vi.mocked(notificationsAPI.create).mock.calls[0][0]).toEqual(
      expect.objectContaining({
        notify_on_stale_backup: false,
        notify_on_backup_report: true,
      })
    )
  })

  it('offers the personal services switch on the instance page', async () => {
    renderWithProviders(<NotificationsTab />)

    expect(await screen.findByText('PersonalNotificationsSwitch')).toBeInTheDocument()
  })

  it('offers a retry instead of the empty state when the list cannot load', async () => {
    vi.mocked(notificationsAPI.list)
      .mockRejectedValueOnce(new Error('offline'))
      .mockResolvedValue({ data: [] } as never)

    renderWithProviders(<NotificationsTab />)

    const retry = await screen.findByRole('button', { name: /retry/i })
    expect(screen.queryByText(/no notification services/i)).not.toBeInTheDocument()
    fireEvent.click(retry)

    expect(await screen.findByText(/no notification services/i)).toBeInTheDocument()
  })

  describe('personal scope', () => {
    it('lists and creates through the personal API', async () => {
      renderWithProviders(<NotificationsTab scope="personal" />)

      expect(await screen.findByText('My notifications')).toBeInTheDocument()
      expect(screen.queryByText('PersonalNotificationsSwitch')).not.toBeInTheDocument()

      fireEvent.click((await screen.findAllByRole('button', { name: /add service/i }))[0])
      fireEvent.change(screen.getByLabelText(/service name/i), { target: { value: 'Mine' } })
      fireEvent.change(screen.getByLabelText(/service url/i, { selector: 'input' }), {
        target: { value: 'ntfy://topic' },
      })
      fireEvent.click(screen.getByRole('button', { name: /^add$/i }))

      await vi.waitFor(() => {
        expect(personalNotificationsAPI.create).toHaveBeenCalled()
      })
      expect(notificationsAPI.create).not.toHaveBeenCalled()
      expect(notificationsAPI.list).not.toHaveBeenCalled()
    })

    it('locks the stale alert and report toggles', async () => {
      renderWithProviders(<NotificationsTab scope="personal" />)

      fireEvent.click((await screen.findAllByRole('button', { name: /add service/i }))[0])

      expect(screen.getByLabelText(/stale backup alerts/i)).toBeDisabled()
      expect(screen.getByLabelText(/backup reports/i)).toBeDisabled()
      expect(screen.getByLabelText(/stale backup alerts/i)).not.toBeChecked()
    })

    it('offers a retry when the settings cannot load', async () => {
      vi.mocked(settingsAPI.getSystemSettings)
        .mockRejectedValueOnce(new Error('offline'))
        .mockResolvedValue({
          data: { settings: { personal_notifications_enabled: true } },
        } as never)

      renderWithProviders(<NotificationsTab scope="personal" />)

      fireEvent.click(await screen.findByRole('button', { name: /retry/i }))

      expect(
        (await screen.findAllByRole('button', { name: /add service/i })).length
      ).toBeGreaterThan(0)
      expect(screen.queryByText(/an administrator has not turned on/i)).not.toBeInTheDocument()
    })

    it('explains the switch is off and hides adding', async () => {
      vi.mocked(settingsAPI.getSystemSettings).mockResolvedValue({
        data: { settings: { personal_notifications_enabled: false } },
      } as never)

      renderWithProviders(<NotificationsTab scope="personal" />)

      expect(await screen.findByText(/an administrator has not turned on/i)).toBeInTheDocument()
      expect(screen.queryByRole('button', { name: /add service/i })).not.toBeInTheDocument()
    })

    it('leaves only delete on existing services while the switch is off', async () => {
      vi.mocked(settingsAPI.getSystemSettings).mockResolvedValue({
        data: { settings: { personal_notifications_enabled: false } },
      } as never)
      vi.mocked(personalNotificationsAPI.list).mockResolvedValue({
        data: [
          {
            id: 1,
            name: 'Old ntfy',
            service_url: 'ntfy://topic',
            enabled: true,
            monitor_all_repositories: true,
            repositories: [],
          },
        ],
      } as never)

      renderWithProviders(<NotificationsTab scope="personal" />)

      expect(await screen.findByRole('button', { name: /delete/i })).toBeInTheDocument()
      expect(screen.queryByRole('button', { name: /edit/i })).not.toBeInTheDocument()
      expect(screen.queryByRole('button', { name: /duplicate/i })).not.toBeInTheDocument()
      expect(screen.queryByRole('button', { name: /test/i })).not.toBeInTheDocument()
    })
  })
})
