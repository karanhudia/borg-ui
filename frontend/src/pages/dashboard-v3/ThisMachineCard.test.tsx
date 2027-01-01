import { describe, expect, it, vi } from 'vitest'
import { fireEvent, screen, waitForElementToBeRemoved } from '@testing-library/react'
import { renderWithProviders } from '../../test/test-utils'
import { ThisMachineCard, type ThisMachineCardProps } from './ThisMachineCard'
import {
  noRepositoryStatus,
  notSetUpStatus,
  protectedStatus,
  remoteOnlyStatus,
} from './thisMachineFixtures'
import type { ThisMachineStatus } from './useThisMachine'

const NOW = new Date(Date.UTC(2026, 10, 28, 12, 0))

function renderCard(
  status: Partial<ThisMachineStatus> = {},
  props: Partial<ThisMachineCardProps> = {}
) {
  const handlers = {
    browseHref: (archiveId?: number) =>
      archiveId ? `/archives/1/${archiveId}` : '/archives?repo=1',
    onAddDisk: vi.fn(),
    onAddServer: vi.fn(),
    onCopyToCloud: vi.fn(),
    onDismissNudge: vi.fn(),
    onSetUp: vi.fn(),
    onRepoint: vi.fn(),
  }
  renderWithProviders(
    <ThisMachineCard
      status={{ ...protectedStatus, ...status }}
      canManage
      now={NOW}
      {...handlers}
      {...props}
    />
  )
  return handlers
}

const sameDisk = 'Your snapshots are on the same disk as your data.'

describe('ThisMachineCard', () => {
  it.each([
    ['protected', 'Protected'],
    ['running', 'Taking a snapshot'],
    ['warning', 'Needs attention'],
    ['failed', 'Last snapshot failed'],
  ] as const)('shows the %s state', (state, label) => {
    renderCard({ state })
    expect(screen.getByText(label)).toBeInTheDocument()
  })

  it('offers setup to admins when not set up', () => {
    const { onSetUp } = renderCard(notSetUpStatus, {
      estimate: { bytes: 4_500_000_000, complete: true, in_data_volume: false },
    })
    expect(screen.getByText('Protect this machine')).toBeInTheDocument()
    expect(screen.getByText(/About 4\.\d+ GB/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Set up' }))
    expect(onSetUp).toHaveBeenCalled()
  })

  it('hides the setup prompt from non-admins', () => {
    renderCard(notSetUpStatus, { canManage: false })
    expect(screen.queryByText('Protect this machine')).not.toBeInTheDocument()
  })

  it('lists each new database', () => {
    renderCard({ new_databases: ['postgres', 'mariadb'] })
    expect(screen.getByText(/New database found: postgres/)).toBeInTheDocument()
    expect(screen.getByText(/New database found: mariadb/)).toBeInTheDocument()
  })

  it('offers re-point only when the sources are missing', async () => {
    renderCard()
    expect(screen.queryByRole('button', { name: /Re-point/ })).not.toBeInTheDocument()
    const { onRepoint } = renderCard({ sources_missing: true })
    fireEvent.click(screen.getByRole('button', { name: /Re-point This machine/ }))
    expect(
      screen.getByText(/resets the plan's folders and excludes to the defaults/)
    ).toBeInTheDocument()
    expect(onRepoint).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(onRepoint).not.toHaveBeenCalled()
    await waitForElementToBeRemoved(() => screen.queryByRole('dialog'))
    fireEvent.click(screen.getByRole('button', { name: /Re-point This machine/ }))
    fireEvent.click(screen.getByRole('button', { name: 'Re-point and reset' }))
    expect(onRepoint).toHaveBeenCalledTimes(1)
  })

  it('offers the plan repositories when This machine has none of its own', () => {
    const onAdopt = vi.fn()
    renderCard({ ...noRepositoryStatus, off_machine: false }, { onAdopt })
    expect(screen.queryByText('Last snapshot')).not.toBeInTheDocument()
    expect(screen.queryByText(new RegExp(sameDisk))).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Use External disk' }))
    expect(onAdopt).toHaveBeenCalledWith(8)
  })

  it('offers a new repository when none can take its place', () => {
    const { onRepoint } = renderCard(
      { ...noRepositoryStatus, adoptable_repositories: [] },
      { onAdopt: vi.fn() }
    )
    expect(
      screen.getByText(/To use an existing repository, add it to the This machine plan first/)
    ).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Create a new one' }))
    expect(onRepoint).toHaveBeenCalled()
  })

  it('tells non-admins the repository is gone without offering choices', () => {
    renderCard(noRepositoryStatus, { canManage: false, onAdopt: vi.fn() })
    expect(screen.getByText(/own repository was deleted/)).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /^Use / })).not.toBeInTheDocument()
  })

  it('suggests connecting the disk when only the repository is missing', () => {
    renderCard({ sources_missing: true, repository_missing: true })
    expect(screen.getByText(/connect it again/)).toBeInTheDocument()
    expect(screen.queryByText(/folders aren't on this host/)).not.toBeInTheDocument()
  })

  it('shows a plan that only backs up elsewhere as protected', () => {
    const { onRepoint } = renderCard(remoteOnlyStatus)
    expect(screen.getByText('Protected')).toBeInTheDocument()
    expect(screen.getByText('Last snapshot')).toBeInTheDocument()
    expect(screen.queryByText('Space used')).not.toBeInTheDocument()
    expect(screen.queryByText(/own repository was deleted/)).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Add a local copy' }))
    expect(onRepoint).toHaveBeenCalled()
  })

  it('nudges only while every copy is on this disk and not dismissed', () => {
    renderCard({ off_machine: true })
    expect(screen.queryByText(new RegExp(sameDisk))).not.toBeInTheDocument()
  })

  it('shows the nudge and its actions on the same disk', () => {
    const h = renderCard({ off_machine: false })
    expect(screen.getByText(new RegExp(sameDisk))).toBeInTheDocument()
    expect(screen.queryByText(/Borg UI volume is removed/)).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Add a second disk' }))
    fireEvent.click(screen.getByRole('button', { name: 'Add a NAS or server' }))
    fireEvent.click(screen.getByRole('button', { name: 'Copy to cloud' }))
    fireEvent.click(screen.getByRole('button', { name: 'Remind me in 30 days' }))
    expect(h.onAddDisk).toHaveBeenCalled()
    expect(h.onAddServer).toHaveBeenCalled()
    expect(h.onCopyToCloud).toHaveBeenCalled()
    expect(h.onDismissNudge).toHaveBeenCalled()
  })

  it('hides a dismissed nudge until the date passes', () => {
    renderCard({ off_machine: false, nudge_dismissed_until: '2026-12-20T00:00:00' })
    expect(screen.queryByText(new RegExp(sameDisk))).not.toBeInTheDocument()
  })

  it('adds the data volume wording only in the data volume', () => {
    renderCard({ off_machine: false, in_data_volume: true })
    expect(screen.getByText(/or if the Borg UI volume is removed\./)).toBeInTheDocument()
  })

  it('reports skipped folders only when there are some', () => {
    renderCard()
    expect(screen.queryByText(/were skipped/)).not.toBeInTheDocument()
    renderCard({ skipped_paths: ['/root', '/etc/shadow'] })
    expect(
      screen.getByText("2 folders were skipped because Borg UI can't read them.")
    ).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Grant full read access' })).toBeInTheDocument()
  })

  it('opens a snapshot from the timeline', () => {
    renderCard()
    const bars = screen.getAllByRole('link', { name: /^Snapshot / })
    expect(bars).toHaveLength(48)
    expect(bars[47]).toHaveAttribute('href', '/archives/1/147')
  })

  it('counts a restore check with warnings as passed', () => {
    renderCard({
      last_restore_check: {
        status: 'completed_with_warnings',
        finished_at: new Date(NOW.getTime() - 3_600_000).toISOString(),
      },
    })
    expect(screen.getByText(/^Passed /)).toBeInTheDocument()
  })

  it('says when Borg UI settings are not included', () => {
    renderCard({ self_backup_supported: false })
    expect(screen.getByText(/Borg UI settings are not backed up/)).toBeInTheDocument()
  })

  it('asks admins to save a recovery kit when one is due', () => {
    const onSaveKit = vi.fn()
    renderCard({ kit_prompt: true, kit_current: false }, { onSaveKit })
    fireEvent.click(screen.getByRole('button', { name: 'Save recovery kit' }))
    expect(onSaveKit).toHaveBeenCalled()
  })

  it('keeps the kit prompt from non-admins', () => {
    renderCard({ kit_prompt: true }, { canManage: false, onSaveKit: vi.fn() })
    expect(screen.queryByRole('button', { name: 'Save recovery kit' })).not.toBeInTheDocument()
  })

  it('offers admins a Borg UI settings restore', () => {
    const onRestoreSettings = vi.fn()
    renderCard({}, { onRestoreSettings })
    fireEvent.click(screen.getByRole('button', { name: 'Restore Borg UI settings' }))
    expect(onRestoreSettings).toHaveBeenCalled()
  })

  it('keeps the settings restore from non-admins and Postgres installs', () => {
    renderCard({}, { canManage: false, onRestoreSettings: vi.fn() })
    expect(
      screen.queryByRole('button', { name: 'Restore Borg UI settings' })
    ).not.toBeInTheDocument()
  })

  it('says why it needs attention when read-all access is missing', () => {
    renderCard({ state: 'warning', read_all_access: false, skipped_paths: [] })
    expect(screen.getByText(/can't read every file on this machine/)).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Grant full read access' })).toBeInTheDocument()
  })

  it('names skipped folders instead when there are some', () => {
    renderCard({ state: 'warning', read_all_access: false, skipped_paths: ['/root'] })
    expect(screen.getByText(/1 folder was skipped/)).toBeInTheDocument()
    expect(screen.queryByText(/can't read every file on this machine/)).not.toBeInTheDocument()
  })

  it('counts the snapshots and says the bars open them', () => {
    renderCard({ timeline: protectedStatus.timeline.slice(0, 1) })
    expect(screen.getByText('1 snapshot')).toBeInTheDocument()
    expect(screen.getByText('Select a bar to browse it')).toBeInTheDocument()
    expect(screen.queryByText('Last 48 snapshots')).not.toBeInTheDocument()
  })
})
