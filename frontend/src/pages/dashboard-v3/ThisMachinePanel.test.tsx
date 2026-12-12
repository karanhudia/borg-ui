import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen } from '@testing-library/react'
import { QueryClient } from '@tanstack/react-query'
import { renderWithProviders } from '../../test/test-utils'
import { thisMachineAPI } from '../../services/api'
import { notSetUpStatus, protectedStatus } from './thisMachineFixtures'
import { ThisMachinePanel } from './ThisMachinePanel'

vi.mock('../../hooks/useAuth', () => ({
  useAuth: () => ({ hasGlobalPermission: () => true }),
}))

describe('ThisMachinePanel', () => {
  beforeEach(() => {
    vi.restoreAllMocks()
  })

  it('shows the card when This machine is enabled', async () => {
    vi.spyOn(thisMachineAPI, 'status').mockResolvedValue({ data: protectedStatus } as never)
    renderWithProviders(<ThisMachinePanel />)
    expect(await screen.findByText('This machine')).toBeInTheDocument()
  })

  it('shows the card for an older server that does not report enabled', async () => {
    const older = { ...protectedStatus, enabled: undefined }
    vi.spyOn(thisMachineAPI, 'status').mockResolvedValue({ data: older } as never)
    renderWithProviders(<ThisMachinePanel />)
    expect(await screen.findByText('This machine')).toBeInTheDocument()
  })

  // Renders the panel and waits until the status has arrived.
  const renderSettled = async () => {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    renderWithProviders(<ThisMachinePanel />, { queryClient })
    await vi.waitFor(() => expect(queryClient.getQueryData(['this-machine'])).toBeDefined())
    await new Promise((resolve) => setTimeout(resolve, 0))
  }

  it('renders nothing when This machine is off, even with a plan', async () => {
    vi.spyOn(thisMachineAPI, 'status').mockResolvedValue({
      data: { ...protectedStatus, enabled: false },
    } as never)
    await renderSettled()
    expect(screen.queryByText('This machine')).not.toBeInTheDocument()
  })

  it('offers no setup and estimates nothing when This machine is off', async () => {
    vi.spyOn(thisMachineAPI, 'status').mockResolvedValue({
      data: { ...notSetUpStatus, enabled: false },
    } as never)
    const estimate = vi
      .spyOn(thisMachineAPI, 'estimate')
      .mockResolvedValue({ data: { bytes: 1, complete: true, in_data_volume: false } } as never)
    await renderSettled()
    expect(screen.queryByText('Protect this machine')).not.toBeInTheDocument()
    expect(estimate).not.toHaveBeenCalled()
  })
})
