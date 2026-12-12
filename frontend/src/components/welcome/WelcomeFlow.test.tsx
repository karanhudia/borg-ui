import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, screen, waitFor } from '@testing-library/react'
import { renderWithProviders } from '../../test/test-utils'
import { notSetUpStatus } from '../../pages/dashboard-v3/thisMachineFixtures'
import { backupPlansAPI, thisMachineAPI } from '../../services/api'
import { QuickStartProvider } from '../quick-start/QuickStartProvider'
import { WelcomeFlow } from './WelcomeFlow'

const perms = vi.hoisted(() => ({ system: true }))
const { trackEventMock } = vi.hoisted(() => ({ trackEventMock: vi.fn() }))
vi.mock('../../utils/analytics', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../utils/analytics')>()),
  trackEvent: trackEventMock,
}))
const tracked = (category: string, action: string) =>
  trackEventMock.mock.calls.filter(([c, a]) => c === category && a === action).map(([, , p]) => p)
vi.mock('../../hooks/useAuth', () => ({
  useAuth: () => ({
    hasGlobalPermission: (p: string) => (p === 'settings.system.manage' ? perms.system : true),
  }),
}))
// Fires as soon as it is enabled: an empty install on the dashboard.
vi.mock('../quick-start/useQuickStartAutoOpen', () => ({
  useQuickStartAutoOpen: ({ enabled, onOpen }: { enabled: boolean; onOpen: () => void }) => {
    if (enabled) queueMicrotask(onOpen)
    return { pending: false }
  },
}))
vi.mock('../quick-start/QuickStartDialog', () => ({
  default: ({ open, trigger }: { open: boolean; trigger: string }) =>
    open ? <div>quick-start-open:{trigger}</div> : null,
}))

describe('first start', () => {
  beforeEach(() => {
    vi.restoreAllMocks()
    trackEventMock.mockClear()
    perms.system = true
    vi.spyOn(thisMachineAPI, 'status').mockResolvedValue({ data: notSetUpStatus } as never)
    vi.spyOn(thisMachineAPI, 'estimate').mockResolvedValue({
      data: { bytes: 4_500_000_000, complete: true, in_data_volume: false },
    } as never)
  })

  it('asks admins to start fresh or restore instead of opening Quick Start', async () => {
    renderWithProviders(
      <QuickStartProvider allowAutoOpen>
        <div />
      </QuickStartProvider>
    )
    expect(await screen.findByText('Welcome to Borg UI')).toBeInTheDocument()
    expect(screen.queryByText(/quick-start-open/)).not.toBeInTheDocument()
  })

  it('opens Quick Start directly for people who cannot set up This machine', async () => {
    perms.system = false
    renderWithProviders(
      <QuickStartProvider allowAutoOpen>
        <div />
      </QuickStartProvider>
    )
    expect(await screen.findByText('quick-start-open:auto')).toBeInTheDocument()
    expect(screen.queryByText('Welcome to Borg UI')).not.toBeInTheDocument()
  })

  it('opens Quick Start for admins when This machine is off', async () => {
    vi.spyOn(thisMachineAPI, 'status').mockResolvedValue({
      data: { ...notSetUpStatus, enabled: false },
    } as never)
    renderWithProviders(
      <QuickStartProvider allowAutoOpen>
        <div />
      </QuickStartProvider>
    )
    expect(await screen.findByText('quick-start-open:auto')).toBeInTheDocument()
    expect(screen.queryByText('Welcome to Borg UI')).not.toBeInTheDocument()
  })

  it('opens nothing for admins until the This machine status is known', async () => {
    let answer: (value: unknown) => void = () => {}
    vi.spyOn(thisMachineAPI, 'status').mockReturnValue(
      new Promise((resolve) => (answer = resolve)) as never
    )
    renderWithProviders(
      <QuickStartProvider allowAutoOpen>
        <div />
      </QuickStartProvider>
    )
    await new Promise((resolve) => setTimeout(resolve, 0))
    expect(screen.queryByText(/quick-start-open/)).not.toBeInTheDocument()
    expect(screen.queryByText('Welcome to Borg UI')).not.toBeInTheDocument()
    answer({ data: notSetUpStatus })
    expect(await screen.findByText('Welcome to Borg UI')).toBeInTheDocument()
  })

  it('welcomes admins when an older server does not report enabled', async () => {
    const older = { ...notSetUpStatus, enabled: undefined }
    vi.spyOn(thisMachineAPI, 'status').mockResolvedValue({ data: older } as never)
    renderWithProviders(
      <QuickStartProvider allowAutoOpen>
        <div />
      </QuickStartProvider>
    )
    expect(await screen.findByText('Welcome to Borg UI')).toBeInTheDocument()
    expect(screen.queryByText(/quick-start-open/)).not.toBeInTheDocument()
  })

  it('still welcomes admins when the This machine status cannot be read', async () => {
    vi.spyOn(thisMachineAPI, 'status').mockRejectedValue(new Error('offline'))
    renderWithProviders(
      <QuickStartProvider allowAutoOpen>
        <div />
      </QuickStartProvider>
    )
    expect(await screen.findByText('Welcome to Borg UI')).toBeInTheDocument()
    expect(screen.queryByText(/quick-start-open/)).not.toBeInTheDocument()
  })

  const mockSetup = () => {
    const setup = vi
      .spyOn(thisMachineAPI, 'setup')
      .mockResolvedValue({ data: { plan_id: 7, repository_id: 3 } } as never)
    const run = vi.spyOn(backupPlansAPI, 'run').mockResolvedValue({} as never)
    return { setup, run }
  }

  it('Start fresh sets up, takes the first snapshot, then says it is done', async () => {
    const { setup, run } = mockSetup()
    const onQuickStart = vi.fn()
    const onClose = vi.fn()
    renderWithProviders(<WelcomeFlow open onClose={onClose} onQuickStart={onQuickStart} />)
    expect(await screen.findByText(/About 4\.\d+ GB to start/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Protect this machine' }))
    expect(await screen.findByText('This machine is protected')).toBeInTheDocument()
    expect(screen.getByRole('status')).toHaveTextContent('The first snapshot is running')
    expect(setup).toHaveBeenCalled()
    expect(run).toHaveBeenCalledWith(7)
    // Quick Start is the user's choice now, not the next screen.
    expect(onQuickStart).not.toHaveBeenCalled()
    expect(onClose).not.toHaveBeenCalled()
    expect(tracked('This Machine', 'Complete')).toEqual([
      { operation: 'setup', surface: 'welcome', first_run: 'started' },
    ])
  })

  it('opens Quick Start only when asked, from the done step', async () => {
    mockSetup()
    const onQuickStart = vi.fn()
    const onClose = vi.fn()
    renderWithProviders(<WelcomeFlow open onClose={onClose} onQuickStart={onQuickStart} />)
    fireEvent.click(await screen.findByRole('button', { name: 'Protect this machine' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Back up something else' }))
    expect(onQuickStart).toHaveBeenCalled()
    expect(onClose).toHaveBeenCalled()
  })

  it('Done closes without Quick Start and is not counted as an abandon', async () => {
    mockSetup()
    const onQuickStart = vi.fn()
    const onClose = vi.fn()
    renderWithProviders(<WelcomeFlow open onClose={onClose} onQuickStart={onQuickStart} />)
    fireEvent.click(await screen.findByRole('button', { name: 'Protect this machine' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Done' }))
    expect(onClose).toHaveBeenCalled()
    expect(onQuickStart).not.toHaveBeenCalled()
    expect(tracked('Wizard', 'Cancel')).toEqual([])
    await waitFor(() =>
      expect(tracked('Wizard', 'View')).toContainEqual({ wizard: 'welcome', step: 'done' })
    )
  })

  it('still finishes when the first snapshot cannot start', async () => {
    vi.spyOn(thisMachineAPI, 'setup').mockResolvedValue({
      data: { plan_id: 7, repository_id: 3 },
    } as never)
    vi.spyOn(backupPlansAPI, 'run').mockRejectedValue(new Error('busy'))
    renderWithProviders(<WelcomeFlow open onClose={vi.fn()} onQuickStart={vi.fn()} />)
    fireEvent.click(await screen.findByRole('button', { name: 'Protect this machine' }))
    expect(await screen.findByRole('status')).toHaveTextContent('could not start right now')
    expect(tracked('This Machine', 'Complete')).toEqual([
      { operation: 'setup', surface: 'welcome', first_run: 'not_started' },
    ])
  })

  it('counts a run that was already under way as started', async () => {
    vi.spyOn(thisMachineAPI, 'setup').mockResolvedValue({
      data: { plan_id: 7, repository_id: 3 },
    } as never)
    vi.spyOn(backupPlansAPI, 'run').mockRejectedValue({
      isAxiosError: true,
      response: {
        status: 409,
        data: { detail: { key: 'backend.errors.backupPlans.runAlreadyActive' } },
      },
    })
    renderWithProviders(<WelcomeFlow open onClose={vi.fn()} onQuickStart={vi.fn()} />)
    fireEvent.click(await screen.findByRole('button', { name: 'Protect this machine' }))
    expect(await screen.findByRole('status')).toHaveTextContent('The first snapshot is running')
  })

  it('reports a failed setup with its class and stays on the choice', async () => {
    vi.spyOn(thisMachineAPI, 'setup').mockRejectedValue({
      isAxiosError: true,
      response: { status: 409, data: { detail: { key: 'backend.errors.thisMachine.nameTaken' } } },
    })
    renderWithProviders(<WelcomeFlow open onClose={vi.fn()} onQuickStart={vi.fn()} />)
    fireEvent.click(await screen.findByRole('button', { name: 'Protect this machine' }))
    expect(await screen.findByRole('alert')).toBeInTheDocument()
    expect(tracked('This Machine', 'Fail')).toEqual([
      {
        operation: 'setup',
        surface: 'welcome',
        error_class: 'conflict',
        error_key: 'thisMachine.nameTaken',
      },
    ])
  })

  it('Not now is an abandon of the welcome on the choice step', async () => {
    renderWithProviders(<WelcomeFlow open onClose={vi.fn()} onQuickStart={vi.fn()} />)
    fireEvent.click(await screen.findByRole('button', { name: 'Not now' }))
    expect(tracked('Wizard', 'Cancel')).toEqual([{ wizard: 'welcome', step: 'choose' }])
  })

  it('tells Quick Start it was opened from the welcome', async () => {
    mockSetup()
    renderWithProviders(
      <QuickStartProvider allowAutoOpen>
        <div />
      </QuickStartProvider>
    )
    fireEvent.click(await screen.findByRole('button', { name: 'Protect this machine' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Back up something else' }))
    expect(await screen.findByText('quick-start-open:welcome')).toBeInTheDocument()
  })

  it('Restore opens the Borg UI restore wizard', async () => {
    renderWithProviders(<WelcomeFlow open onClose={vi.fn()} onQuickStart={vi.fn()} />)
    fireEvent.click(await screen.findByRole('radio', { name: /Restore from a Borg UI backup/ }))
    fireEvent.click(screen.getByRole('button', { name: 'Continue' }))
    expect(await screen.findByText('Choose kit file')).toBeInTheDocument()
  })

  it('cannot be skipped while it sets up', async () => {
    vi.spyOn(thisMachineAPI, 'setup').mockReturnValue(new Promise(() => {}) as never)
    const onClose = vi.fn()
    renderWithProviders(<WelcomeFlow open onClose={onClose} onQuickStart={vi.fn()} />)
    fireEvent.click(await screen.findByRole('button', { name: 'Protect this machine' }))
    expect(await screen.findByRole('button', { name: 'Not now' })).toBeDisabled()
    expect(onClose).not.toHaveBeenCalled()
  })
})
