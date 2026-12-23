import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, screen, renderWithProviders } from '../../test/test-utils'
import PersonalNotificationsSwitch from '../PersonalNotificationsSwitch'
import { settingsAPI } from '../../services/api'

vi.mock('../../services/api', () => ({
  settingsAPI: {
    getSystemSettings: vi.fn(),
    updateSystemSettings: vi.fn(),
  },
}))

vi.mock('react-hot-toast', async () => {
  const actual = await vi.importActual<typeof import('react-hot-toast')>('react-hot-toast')
  return { ...actual, toast: { success: vi.fn(), error: vi.fn() } }
})

describe('PersonalNotificationsSwitch', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(settingsAPI.getSystemSettings).mockResolvedValue({
      data: { settings: { personal_notifications_enabled: false } },
    } as never)
    vi.mocked(settingsAPI.updateSystemSettings).mockResolvedValue({ data: {} } as never)
  })

  it('turns personal services on', async () => {
    renderWithProviders(<PersonalNotificationsSwitch />)

    const toggle = await screen.findByLabelText(/let users add their own/i)
    await vi.waitFor(() => expect(toggle).toBeEnabled())
    expect(toggle).not.toBeChecked()
    fireEvent.click(toggle)

    await vi.waitFor(() => {
      expect(settingsAPI.updateSystemSettings).toHaveBeenCalledWith({
        personal_notifications_enabled: true,
      })
    })
  })

  it('offers a retry when the settings cannot load', async () => {
    vi.mocked(settingsAPI.getSystemSettings).mockRejectedValueOnce(new Error('offline'))

    renderWithProviders(<PersonalNotificationsSwitch />)

    fireEvent.click(await screen.findByRole('button', { name: /retry/i }))

    await vi.waitFor(() => expect(screen.getByLabelText(/let users add their own/i)).toBeEnabled())
  })

  it('keeps the saved value when the refetch after saving fails', async () => {
    renderWithProviders(<PersonalNotificationsSwitch />)
    const toggle = await screen.findByLabelText(/let users add their own/i)
    await vi.waitFor(() => expect(toggle).toBeEnabled())

    vi.mocked(settingsAPI.getSystemSettings).mockRejectedValue(new Error('offline'))
    fireEvent.click(toggle)

    await vi.waitFor(() => expect(settingsAPI.updateSystemSettings).toHaveBeenCalled())
    await vi.waitFor(() => expect(settingsAPI.getSystemSettings).toHaveBeenCalledTimes(2))
    await vi.waitFor(() => expect(toggle).toBeEnabled())
    expect(toggle).toBeChecked()
  })
})
