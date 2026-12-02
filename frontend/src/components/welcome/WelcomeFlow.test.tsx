import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, screen, waitFor } from '@testing-library/react'
import { renderWithProviders } from '../../test/test-utils'
import { backupPlansAPI, thisMachineAPI } from '../../services/api'
import { QuickStartProvider } from '../quick-start/QuickStartProvider'
import { WelcomeFlow } from './WelcomeFlow'

const perms = vi.hoisted(() => ({ system: true }))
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
  default: ({ open }: { open: boolean }) => (open ? <div>quick-start-open</div> : null),
}))

describe('first start', () => {
  beforeEach(() => {
    vi.restoreAllMocks()
    perms.system = true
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
    expect(screen.queryByText('quick-start-open')).not.toBeInTheDocument()
  })

  it('opens Quick Start directly for people who cannot set up This machine', async () => {
    perms.system = false
    renderWithProviders(
      <QuickStartProvider allowAutoOpen>
        <div />
      </QuickStartProvider>
    )
    expect(await screen.findByText('quick-start-open')).toBeInTheDocument()
    expect(screen.queryByText('Welcome to Borg UI')).not.toBeInTheDocument()
  })

  it('Start fresh sets up, takes the first snapshot, then opens Quick Start', async () => {
    const setup = vi
      .spyOn(thisMachineAPI, 'setup')
      .mockResolvedValue({ data: { plan_id: 7, repository_id: 3 } } as never)
    const run = vi.spyOn(backupPlansAPI, 'run').mockResolvedValue({} as never)
    const onQuickStart = vi.fn()
    const onClose = vi.fn()
    renderWithProviders(<WelcomeFlow open onClose={onClose} onQuickStart={onQuickStart} />)
    expect(await screen.findByText(/About 4\.\d+ GB to start/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Protect this machine' }))
    await waitFor(() => expect(onQuickStart).toHaveBeenCalled())
    expect(setup).toHaveBeenCalled()
    expect(run).toHaveBeenCalledWith(7)
    expect(onClose).toHaveBeenCalled()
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
