import { describe, expect, it, vi } from 'vitest'
import { fireEvent, screen, waitFor } from '@testing-library/react'
import { renderWithProviders } from '../../test/test-utils'
import RestoreJobCard from '../RestoreJobCard'

const entry = {
  original: '/etc/nginx',
  restored: '/etc/nginx.restored-2026-11-20',
  command:
    'sudo cp -a --no-preserve=ownership --remove-destination /etc/nginx.restored-2026-11-20/. /etc/nginx/',
}

const job = {
  id: 12,
  repository: '/local/var/backups/borg-ui',
  archive: 'this-machine-2026-11-20T10:00:00',
  destination: '/',
  status: 'completed_with_warnings',
  started_at: '2026-11-20T10:00:00Z',
  completed_at: '2026-11-20T10:01:00Z',
}

describe('RestoreJobCard side by side', () => {
  it('shows the copy-back command with host paths', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText },
      configurable: true,
    })
    renderWithProviders(<RestoreJobCard job={{ ...job, side_by_side: [entry] }} />)

    expect(screen.getByText(/so they were restored next to the originals/)).toBeInTheDocument()
    expect(screen.getByText(entry.command)).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Copy command' }))
    await waitFor(() => expect(writeText).toHaveBeenCalledWith(entry.command))
  })

  it('tells the user to copy by hand when the clipboard is unavailable', async () => {
    Object.defineProperty(navigator, 'clipboard', { value: undefined, configurable: true })
    renderWithProviders(<RestoreJobCard job={{ ...job, side_by_side: [entry] }} />)
    fireEvent.click(screen.getByRole('button', { name: 'Copy command' }))
    expect(await screen.findByText(/copy it by hand/)).toBeInTheDocument()
  })

  it('warns when the owners could not be read', () => {
    renderWithProviders(
      <RestoreJobCard job={{ ...job, side_by_side: [{ ...entry, owners_unknown: true }] }} />
    )
    expect(screen.getByText(/Check the owners and fix any with chown/)).toBeInTheDocument()
  })

  it('says nothing when everything went back in place', () => {
    renderWithProviders(<RestoreJobCard job={{ ...job, side_by_side: [] }} />)
    expect(screen.queryByText(/next to the originals/)).not.toBeInTheDocument()
  })
})
